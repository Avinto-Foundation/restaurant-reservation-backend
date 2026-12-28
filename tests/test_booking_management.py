"""Guests look at, change and cancel their bookings."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from bookings import guest_actions
from bookings.changes import NEXT_STATUS, Actor, ActorKind, BookingConflict, change
from bookings.links import make_token
from bookings.models import Booking, BookingEvent
from bookings.refunds import refund_percent
from payments.models import Payment

from test_bookings import (  # noqa: F401 (some are fixtures)
    CONTACT,
    MONDAY,
    checkout,
    client_for,
    clock,
    guest,
    held,
    hold,
    make_restaurant,
    make_table,
    make_user,
    restaurant,
    states,
    table,
    together,
)

pytestmark = pytest.mark.django_db

MY = '/api/v1/my/bookings/'
Status = Booking.Status


def book(restaurant, table, user, paid=None, **changes):
    """A confirmed booking for Monday 19:00, ten hours from now.

    "paid" saves the result of a payment directly. The tests of payments
    themselves are in test_payments.py.
    """
    booking = held(restaurant, table, client=client_for(user), **changes)
    if paid:
        Booking.objects.filter(reference=booking['reference']).update(
            deposit=0
        )
    response = checkout(booking, user)
    assert response.status_code == 200, response.data
    if paid:
        Booking.objects.filter(reference=booking['reference']).update(
            deposit=Decimal(paid)
        )
        Payment.objects.create(
            booking=Booking.objects.get(reference=booking['reference']),
            provider='stripe',
            amount=Decimal(paid),
            currency='NPR',
            status='paid',
            counts=True,
            provider_payment_id='pi_1',
        )
    return Booking.objects.get(reference=booking['reference'])


def mine(booking, action='', user=None, **data):
    return send(f'{MY}{booking.reference}/', action, user or booking.user, data)


def by_link(booking, action='', **data):
    return send(link_url(make_token(booking)), action, None, data)


def link_url(token):
    return f'/api/v1/booking-links/{token}/'


def send(url, action, user, data):
    client = client_for(user)
    if action in ('', 'cancel-preview'):
        return client.get(url + (f'{action}/' if action else ''))
    return client.post(f'{url}{action}/', data, format='json')


def row(booking):
    return Booking.objects.filter(pk=booking.pk).values().get()


# Looking


def test_guests_see_only_their_own_bookings(restaurant, table, guest):
    booking = book(restaurant, table, guest)
    other = book(restaurant, table, make_user(), time='12:00')
    held(restaurant, table, '15:00', client=client_for(guest))  # Only a hold.

    answer = client_for(guest).get(MY).json()
    assert [b['reference'] for b in answer['results']] == [booking.reference]
    assert mine(booking).json()['version'] == booking.version
    assert mine(other, user=guest).status_code == 404
    assert client_for().get(MY).status_code == 401


@pytest.mark.parametrize(
    'action, data',
    [
        ('', {}),
        ('change-preview', {'party_size': 3}),
        ('change', {'party_size': 3, 'version': 2, 'max_refund_percent': 50}),
        ('cancel-preview', {}),
        ('cancel', {'version': 2, 'refund_amount': 0}),
    ],
)
def test_another_guest_cannot_do_anything(
    restaurant, table, guest, action, data
):
    booking = book(restaurant, table, guest)
    before = row(booking)
    assert mine(booking, action, user=make_user(), **data).status_code == 404
    url = f'{MY}{booking.reference}/'
    assert send(url, action, None, data).status_code == 401
    assert row(booking) == before


# The secure link


def test_the_link_opens_one_booking_without_login(restaurant, table, guest):
    booking = book(restaurant, table, guest)
    other = book(restaurant, table, make_user(), time='12:00')
    assert by_link(booking).json()['reference'] == booking.reference
    assert by_link(other).json()['reference'] == other.reference


def test_a_changed_or_invalid_link_opens_nothing(restaurant, table, guest):
    booking = book(restaurant, table, guest)
    other = book(restaurant, table, make_user(), time='12:00')
    reference, signature = make_token(booking).split('.')
    last = 'A' if signature[0] != 'A' else 'B'
    for token in (
        f'{other.reference}.{signature}',  # Somebody else's booking.
        f'{reference}.{last}{signature[1:]}',
        f'{reference}.',
        reference,
        'nonsense',
    ):
        for action in ('', 'cancel-preview', 'cancel', 'change'):
            data = {'version': 2, 'refund_amount': 0, 'max_refund_percent': 50}
            response = send(link_url(token), action, None, data)
            assert response.status_code == 404, (token, action)
    assert Booking.objects.filter(status=Status.CONFIRMED).count() == 2


def test_a_token_for_another_purpose_is_no_link(restaurant, table, guest):
    from django.core import signing

    booking = book(restaurant, table, guest)
    token = signing.Signer(sep='.', salt='other').sign(booking.reference)
    assert client_for().get(link_url(token)).status_code == 404


def test_a_link_stops_30_days_after_the_visit(
    restaurant, table, guest, clock
):
    booking = book(restaurant, table, guest)
    clock.time = booking.ends_at + timedelta(days=30, seconds=-1)
    assert by_link(booking).status_code == 200
    clock.move(seconds=1)
    assert by_link(booking).status_code == 404


def test_change_and_cancel_through_the_link(restaurant, table, guest):
    booking = book(restaurant, table, guest)
    changed = by_link(
        booking,
        'change',
        party_size=3,
        version=booking.version,
        max_refund_percent=50,
    )
    assert changed.status_code == 200, changed.data
    assert changed.json()['party_size'] == 3
    cancelled = by_link(
        booking,
        'cancel',
        version=changed.json()['version'],
        refund_amount='0.00',
    )
    assert cancelled.json()['status'] == 'cancelled'
    kinds = set(
        BookingEvent.objects.filter(
            action__in=['changed', 'cancelled']
        ).values_list('actor_kind', flat=True)
    )
    assert kinds == {'link'}


# Refunds


@pytest.mark.parametrize(
    'left, percent',
    [
        (timedelta(hours=24, seconds=1), 100),
        (timedelta(hours=24), 50),
        (timedelta(hours=24, seconds=-1), 50),
        (timedelta(hours=4, seconds=1), 50),
        (timedelta(hours=4), 50),
        (timedelta(hours=4, seconds=-1), 0),
        (timedelta(seconds=1), 0),
    ],
)
def test_refund_limits(restaurant, table, guest, clock, left, percent):
    booking = book(restaurant, table, guest, paid='500.00', date='2027-03-03')
    clock.time = booking.starts_at - left
    preview = mine(booking, 'cancel-preview').json()
    amount = f'{5 * percent}.00'
    assert preview['refund_percent'] == percent
    assert preview['refund_amount'] == amount
    assert preview['deposit_paid'] == '500.00'
    assert row(booking)['status'] == 'confirmed'  # Only a preview.

    response = mine(
        booking, 'cancel', version=preview['version'], refund_amount=amount
    )
    assert response.status_code == 200, response.data
    assert response.json()['refund_due'] == amount
    assert response.json()['status'] == 'cancelled'


def test_the_restaurants_own_hours_count(guest, clock):
    restaurant = make_restaurant(full_refund_hours=48, half_refund_hours=10)
    booking = book(
        restaurant, make_table(restaurant), guest, paid='99.99', date='2027-03-05'
    )
    # New rules count for new bookings only.
    restaurant.full_refund_hours = restaurant.half_refund_hours = 1
    restaurant.save()
    clock.time = booking.starts_at - timedelta(hours=48)
    assert mine(booking, 'cancel-preview').json()['refund_amount'] == '50.00'
    clock.move(hours=39)
    assert mine(booking, 'cancel-preview').json()['refund_amount'] == '0.00'


def test_a_refund_that_dropped_must_be_confirmed_again(
    restaurant, table, guest, clock
):
    booking = book(restaurant, table, guest, paid='500', date='2027-03-03')
    clock.time = booking.starts_at - timedelta(hours=24, seconds=1)
    preview = mine(booking, 'cancel-preview').json()
    clock.move(seconds=1)
    data = {'version': preview['version'], 'refund_amount': '500.00'}
    response = mine(booking, 'cancel', **data)
    assert response.status_code == 409
    assert response.json()['code'] == 'refund_changed'
    assert response.json()['preview']['refund_amount'] == '250.00'
    assert row(booking)['status'] == 'confirmed'


def test_an_unpaid_booking_has_no_refund(restaurant, guest):
    table = make_table(restaurant, deposit=500)
    booking = book(restaurant, table, guest)
    assert booking.status == 'pending_payment'
    preview = mine(booking, 'cancel-preview').json()
    assert preview['refund_amount'] == '0.00'
    assert (
        mine(booking, 'cancel', version=2, refund_amount=0).status_code == 200
    )


def test_a_started_booking_cannot_be_cancelled_or_changed(
    restaurant, table, guest, clock
):
    booking = book(restaurant, table, guest)
    clock.time = booking.starts_at
    for response in (
        mine(booking, 'cancel-preview'),
        mine(booking, 'cancel', version=2, refund_amount=0),
        mine(booking, 'change-preview', party_size=3),
    ):
        assert response.status_code == 409
        assert response.json()['code'] == 'already_started'


# Moving never increases the refund


def move(booking, user=None, **wanted):
    """Preview a change, then confirm exactly what the preview showed."""
    preview = mine(booking, 'change-preview', **wanted)
    assert preview.status_code == 200, preview.data
    terms = {
        key: preview.json()[key] for key in ('version', 'max_refund_percent')
    }
    response = mine(booking, 'change', **terms, **wanted)
    assert response.status_code == 200, response.data
    return preview.json(), response.json()


@pytest.mark.parametrize(
    'left, limit', [(25, 100), (24, 50), (5, 50), (4, 50), (3, 0)]
)
def test_moving_never_increases_the_refund(
    restaurant, table, guest, clock, left, limit
):
    booking = book(restaurant, table, guest, paid='500', date='2027-03-03')
    clock.time = booking.starts_at - timedelta(hours=left)
    preview, changed = move(booking, date='2027-03-20')
    # The guest saw the limit before the change.
    assert preview['max_refund_percent'] == limit
    if limit == 50:
        assert 'at most 50%' in preview['refund_message']
    elif limit == 0:
        assert 'no refund' in preview['refund_message']
    assert changed['max_refund_percent'] == limit
    assert changed['deposit'] == '500.00'
    # Now there are weeks left, but the refund is not back.
    amount = mine(booking, 'cancel-preview').json()['refund_amount']
    assert amount == f'{5 * limit}.00'


def test_the_lower_of_the_limit_and_the_normal_rule_counts(
    restaurant, table, guest, clock
):
    booking = book(restaurant, table, guest, paid='500', date='2027-03-03')
    clock.time = booking.starts_at - timedelta(hours=5)
    move(booking, date='2027-03-20')
    # A second change with weeks left does not raise it again.
    _, changed = move(booking, party_size=3)
    assert changed['max_refund_percent'] == 50
    booking.refresh_from_db()
    clock.time = booking.starts_at - timedelta(hours=3)
    assert mine(booking, 'cancel-preview').json()['refund_amount'] == '0.00'


def test_a_lower_limit_must_be_confirmed_again(
    restaurant, table, guest, clock
):
    booking = book(restaurant, table, guest, paid='500', date='2027-03-03')
    before = row(booking)
    clock.time = booking.starts_at - timedelta(hours=24)
    response = mine(
        booking, 'change', party_size=3, version=2, max_refund_percent=100
    )
    assert response.status_code == 409
    assert response.json()['code'] == 'refund_changed'
    assert response.json()['preview']['max_refund_percent'] == 50
    assert row(booking) == before


# Changing


def test_change_time_party_size_and_table(restaurant, guest):
    make_table(restaurant, 1)
    big = make_table(restaurant, 2, max_guests=8, deposit=900)
    booking = book(restaurant, 'any', guest, paid='500', date='2027-03-03')
    preview, changed = move(
        booking, date='2027-03-04', time='20:00', party_size=6, table=str(big.pk)
    )
    assert preview['table']['number'] == 2
    assert preview['deposit'] == changed['deposit'] == '500.00'
    assert changed['starts_at'] == '2027-03-04T20:00:00+05:45'
    assert changed['ends_at'] == '2027-03-04T22:00:00+05:45'
    assert (changed['party_size'], changed['table_number']) == (6, 2)
    assert changed['version'] == booking.version + 1
    assert states(restaurant, day='2027-03-03')[1] == 'available'
    assert states(restaurant, day='2027-03-04', at='20:00')[2] == 'booked'


def test_a_booking_can_move_over_its_own_old_time(restaurant, table, guest):
    booking = book(restaurant, table, guest)
    _, changed = move(booking, time='19:30')
    assert changed['starts_at'] == '2027-03-01T19:30:00+05:45'
    _, changed = move(booking, time='18:00', table='any')
    assert changed['starts_at'] == '2027-03-01T18:00:00+05:45'


def test_a_failed_change_leaves_everything_as_it_was(restaurant, guest):
    first, second, third = (make_table(restaurant, n) for n in (1, 2, 3))
    booking = book(restaurant, first, guest)
    book(restaurant, second, make_user())
    before = row(booking)
    events = BookingEvent.objects.count()

    def attempt(**wanted):
        return mine(
            booking, 'change', version=2, max_refund_percent=50, **wanted
        )

    taken = attempt(table=str(second.pk))
    assert taken.status_code == 409
    assert taken.json()['code'] == 'table_taken'
    assert {t['number'] for t in taken.json()['alternatives']} == {1, 3}
    assert attempt(time='19:07').status_code == 400
    assert attempt(party_size=9).status_code == 400
    assert attempt(table=str(make_table(make_restaurant()).pk)).status_code == 400
    assert attempt().status_code == 400  # It changes nothing.
    assert row(booking) == before
    assert BookingEvent.objects.count() == events


def test_the_database_refuses_a_change_behind_our_back(
    monkeypatch, restaurant, guest
):
    first, second = make_table(restaurant, 1), make_table(restaurant, 2)
    booking = book(restaurant, first, guest)
    book(restaurant, second, make_user())
    before = row(booking)
    monkeypatch.setattr(guest_actions, 'check_free', lambda *args: None)
    response = mine(
        booking,
        'change',
        table=str(second.pk),
        version=2,
        max_refund_percent=50,
    )
    assert response.status_code == 409
    assert response.json()['code'] == 'table_taken'
    assert row(booking) == before


@pytest.mark.parametrize(
    'action, data',
    [
        ('change', {'party_size': 3, 'max_refund_percent': 50}),
        ('cancel', {'refund_amount': 0}),
    ],
)
def test_old_information_gives_409_and_the_latest_state(
    restaurant, table, guest, action, data
):
    booking = book(restaurant, table, guest)
    move(booking, party_size=4)
    before = row(booking)
    response = mine(booking, action, version=booking.version, **data)
    assert response.status_code == 409
    assert response.json()['code'] == 'stale'
    assert response.json()['booking']['party_size'] == 4
    assert response.json()['booking']['version'] == booking.version + 1
    assert row(booking) == before
    assert mine(booking, action, **data).status_code == 400  # No version.


@pytest.mark.django_db(transaction=True)
def test_two_bookings_race_for_one_table():
    restaurant = make_restaurant()
    tables = [make_table(restaurant, number) for number in (1, 2, 3)]
    bookings = [book(restaurant, t, make_user()) for t in tables[:2]]
    results = together(
        [
            lambda b=b: mine(
                b,
                'change',
                table=str(tables[2].pk),
                version=2,
                max_refund_percent=50,
            ).status_code
            for b in bookings
        ]
    )
    assert sorted(results) == [200, 409]


@pytest.mark.django_db(transaction=True)
def test_a_change_and_a_hold_race_for_one_table():
    restaurant = make_restaurant()
    first, second = make_table(restaurant, 1), make_table(restaurant, 2)
    booking = book(restaurant, first, make_user())
    results = together(
        [
            lambda: mine(
                booking,
                'change',
                table=str(second.pk),
                version=2,
                max_refund_percent=50,
            ).status_code,
            lambda: hold(restaurant, second).status_code,
        ]
    )
    assert sorted(results) in ([200, 409], [201, 409])


@pytest.mark.django_db(transaction=True)
def test_two_bookings_swapping_tables_do_not_wait_for_each_other():
    """Both are refused, because each table is still in use."""
    restaurant = make_restaurant()
    tables = [make_table(restaurant, number) for number in (1, 2)]
    pair = [book(restaurant, t, make_user()) for t in tables]
    results = together(
        [
            lambda b=b, t=t: mine(
                b, 'change', table=str(t.pk), version=2, max_refund_percent=50
            ).status_code
            for b, t in zip(pair, reversed(tables))
        ]
    )
    assert results == [409, 409]


# Status changes and the audit record


@pytest.mark.parametrize('old', Status.values)
def test_only_valid_status_changes(restaurant, table, guest, old):
    booking = book(restaurant, table, guest)
    for new in Status.values:
        Booking.objects.update(status=old, hold_expires_at=booking.starts_at)
        booking.refresh_from_db()
        allowed = new in NEXT_STATUS.get(old, ())
        try:
            with transaction.atomic():
                change(booking, Actor(ActorKind.SYSTEM), 'test', status=new)
            assert allowed, (old, new)
        except BookingConflict as error:
            assert not allowed, (old, new)
            assert error.detail['code'] == 'invalid_status'


def test_finished_bookings_stay_finished():
    finished = {'completed', 'cancelled', 'no_show', 'released'}
    assert not finished & set(NEXT_STATUS)
    # Only for a late payment that was verified.
    assert NEXT_STATUS[Status.EXPIRED] == {Status.CONFIRMED}
    assert NEXT_STATUS[Status.SEATED] == {Status.COMPLETED}


def test_the_audit_record(restaurant, table, guest, clock):
    booking = book(restaurant, table, guest)
    clock.move(minutes=5)
    move(booking, party_size=4)
    event = BookingEvent.objects.first()
    assert (event.action, event.actor_kind) == ('changed', 'guest')
    assert (event.actor, event.actor_email) == (guest, guest.email)
    assert event.created_at == clock.now()
    assert event.changes['party_size'] == [2, 4]
    # Personal details are not copied into the record.
    confirmed = BookingEvent.objects.get(action='confirmed')
    assert confirmed.changes['contact_email'] == 'changed'
    assert CONTACT['contact_phone'] not in str(confirmed.changes)

    # The record stays when the account is gone.
    email = guest.email
    guest.delete()
    event.refresh_from_db()
    assert (event.actor, event.actor_email) == (None, email)


def test_the_audit_record_cannot_be_edited(
    restaurant, table, guest, admin_client
):
    booking = book(restaurant, table, guest)
    event = booking.events.first()
    url = '/admin/bookings/bookingevent/'
    page = f'{url}{event.pk}/'
    assert admin_client.get(url).status_code == 200
    assert admin_client.get(f'{page}change/').status_code == 200  # Look only.
    assert admin_client.post(f'{page}change/', {'action': 'x'}).status_code == 403
    assert admin_client.post(f'{page}delete/', {'post': 'yes'}).status_code == 403
    assert admin_client.get(f'{url}add/').status_code == 403
    admin_client.post(
        url, {'action': 'delete_selected', '_selected_action': [event.pk]}
    )
    event.refresh_from_db()
    assert event.action == 'confirmed'
    with pytest.raises(TypeError):
        event.save()
    with pytest.raises(TypeError):
        event.delete()


def test_refund_percent_never_passes_the_limit(restaurant, table, guest):
    booking = book(restaurant, table, guest)
    booking.max_refund_percent = 50
    now = booking.starts_at - timedelta(days=30)
    assert refund_percent(booking, now) == 50


def test_a_block_is_never_shown_as_a_booking(restaurant, table, guest):
    booking = book(restaurant, table, guest)
    Booking.objects.update(status='blocked', kind='block')
    assert by_link(booking).status_code == 404
    assert client_for(guest).get(MY).json()['results'] == []
    assert states(restaurant) == {1: 'booked'}
    with pytest.raises(IntegrityError), transaction.atomic():
        Booking.objects.create(
            reference='SWT-TEST',
            table=table,
            restaurant=restaurant,
            party_size=2,
            starts_at=booking.starts_at,
            ends_at=booking.ends_at,
            blocked_until=booking.blocked_until,
            status='confirmed',
        )


@pytest.mark.django_db(transaction=True)
def test_migration_gives_old_bookings_their_restaurants_rules():
    old = [('bookings', '0001_initial')]
    newest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    restaurant = make_restaurant(full_refund_hours=48, half_refund_hours=6)
    made = book(restaurant, make_table(restaurant), make_user())
    BookingEvent.objects.all().delete()  # Its table goes away for a moment.
    try:
        MigrationExecutor(connection).migrate(old)
    finally:
        MigrationExecutor(connection).migrate(newest)
    made.refresh_from_db()
    assert (made.full_refund_hours, made.half_refund_hours) == (48, 6)
    assert (made.version, made.max_refund_percent) == (1, 100)
