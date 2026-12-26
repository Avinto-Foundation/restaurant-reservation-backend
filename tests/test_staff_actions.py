"""Managers and staff run the service in their own restaurant."""

from datetime import UTC, datetime, timedelta

import pytest
from django.db import IntegrityError, transaction
from rest_framework_simplejwt.tokens import AccessToken

from bookings import team_actions
from bookings.models import Booking, BookingEvent
from test_booking_management import book, mine, row
from test_bookings import (  # noqa: F401 (some are fixtures)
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

MANAGE = '/api/v1/manage/'


@pytest.fixture
def staff(restaurant):
    return make_user('staff', restaurant)


def get(user, path, **query):
    return client_for(user).get(f'{MANAGE}{path}/', query)


def post(user, path, **data):
    return client_for(user).post(f'{MANAGE}{path}/', data, format='json')


def act(user, booking, action, version=2, **data):
    path = f'bookings/{booking.reference}/{action}'
    return post(user, path, version=version, **data)


def walk_in(user, table, party_size=2, **data):
    return post(user, 'walk-ins', table=str(table.pk), party_size=party_size, **data)


def block(user, table, ends_at='2027-03-01T12:00', **data):
    return post(user, 'blocks', table=str(table.pk), ends_at=ends_at, **data)


def floor(user):
    response = get(user, 'floor-state')
    assert response.status_code == 200, response.data
    return {t['number']: t for t in response.json()['tables']}


def floor_states(user):
    return {number: t['state'] for number, t in floor(user).items()}


# Who may do this


@pytest.mark.parametrize('role', ['staff', 'manager'])
def test_staff_and_managers_can_work(restaurant, table, guest, role, clock):
    booking = book(restaurant, table, guest)
    user = make_user(role, restaurant)
    clock.time = booking.starts_at
    assert get(user, 'bookings').status_code == 200
    assert get(user, 'blocks').status_code == 200
    assert floor_states(user) == {1: 'reserved_soon'}
    assert act(user, booking, 'seat').status_code == 200


ACTIONS = [
    ('seat', {}),
    ('complete', {}),
    ('no-show', {}),
    ('cancel', {'reason': 'Closed'}),
]


@pytest.mark.parametrize('action, data', ACTIONS)
def test_another_restaurants_team_is_refused(
    restaurant, table, guest, clock, action, data
):
    booking = book(restaurant, table, guest)
    clock.time = booking.starts_at + timedelta(minutes=20)
    before = row(booking)
    other = make_restaurant()
    for role in ('staff', 'manager'):
        user = make_user(role, other)
        assert act(user, booking, action, **data).status_code == 404
    assert act(guest, booking, action, **data).status_code == 403
    assert act(None, booking, action, **data).status_code == 401
    assert row(booking) == before


def test_another_restaurants_tables_and_blocks_are_refused(
    restaurant, table, staff, clock
):
    stranger = make_user('staff', make_restaurant())
    assert walk_in(stranger, table).status_code == 400
    assert block(stranger, table).status_code == 400
    made = block(staff, table).json()
    path = f'blocks/{made["reference"]}/unblock'
    assert post(stranger, path, version=1).status_code == 404
    assert get(stranger, 'blocks').json()['blocks'] == []
    assert floor_states(stranger) == {}
    assert Booking.objects.count() == 1


@pytest.mark.parametrize(
    'path', ['bookings', 'floor-state', 'blocks']
)
def test_guests_and_strangers_see_nothing(path, guest):
    assert get(guest, path).status_code == 403
    assert get(None, path).status_code == 401
    assert get(make_user('manager'), path).status_code == 404


def test_removed_staff_lose_access(restaurant, staff):
    # Tokens look at the real clock, not at the clock of these tests.
    token = AccessToken.for_user(staff)
    token.set_exp(from_time=datetime.now(UTC), lifetime=timedelta(hours=1))
    client = client_for()
    client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
    assert client.get(f'{MANAGE}bookings/').status_code == 200
    staff.is_active = False
    staff.save()
    assert client.get(f'{MANAGE}bookings/').status_code == 401


# The day


def test_bookings_of_a_day(restaurant, table, guest, staff):
    late = book(restaurant, table, guest)
    early = book(restaurant, table, guest, time='12:00')
    tomorrow = book(restaurant, table, guest, date='2027-03-02')
    held(restaurant, table, '15:00')
    block(staff, table, '2027-03-01T11:00')

    def references(**query):
        answer = get(staff, 'bookings', **query).json()
        return [b['reference'] for b in answer['bookings']]

    assert references() == [early.reference, late.reference]
    assert references(date='2027-03-02') == [tomorrow.reference]
    assert get(staff, 'bookings', date='9999-12-31').status_code == 400
    shown = get(staff, 'bookings').json()['bookings'][0]
    assert shown['contact_phone'] == '+977 9812345678'
    assert shown['kind'] == 'booking'
    assert len(get(staff, 'blocks').json()['blocks']) == 1


def test_the_day_follows_the_restaurants_clock():
    # 21:00 in New York on 1 March is already 2 March in Kathmandu.
    restaurant = make_restaurant(
        opens=datetime.min.time(),
        closes=datetime.min.time(),
        timezone='America/New_York',
    )
    user = make_user('staff', restaurant)
    book(restaurant, make_table(restaurant), make_user(), time='21:00')
    assert len(get(user, 'bookings', date='2027-03-01').json()['bookings']) == 1
    assert get(user, 'bookings', date='2027-03-02').json()['bookings'] == []


def test_floor_state(restaurant, staff, guest, clock):
    tables = [make_table(restaurant, number) for number in range(1, 6)]
    booking = book(restaurant, tables[0], guest, time='12:00')
    walk_in(staff, tables[1], minutes=30)
    block(staff, tables[2])
    held(restaurant, tables[3], '11:00')
    now = floor(staff)
    assert {n: t['state'] for n, t in now.items()} == {
        1: 'free',
        2: 'seated',
        3: 'blocked',
        4: 'free',
        5: 'free',
    }
    assert now[1]['next_starts_at'] == '2027-03-01T12:00:00+05:45'
    assert now[3]['block']['version'] == 1
    assert now[2]['booking']['kind'] == 'walk_in'

    clock.move(hours=2)  # 11:00. The hold has run out.
    assert floor_states(staff)[1] == 'reserved_soon'  # Exactly 60 minutes.
    assert floor(staff)[1]['booking']['reference'] == booking.reference
    assert floor_states(staff)[4] == 'free'
    # The walk-in is late, but still there.
    assert floor_states(staff)[2] == 'seated'


# Seat, complete, no-show


def test_seat_and_complete(restaurant, table, guest, staff, clock):
    booking = book(restaurant, table, guest)
    clock.time = booking.starts_at - timedelta(minutes=61)
    assert act(staff, booking, 'seat').json()['code'] == 'too_early'
    clock.move(minutes=1)
    seated = act(staff, booking, 'seat')
    assert seated.json()['status'] == 'seated'
    clock.time = booking.starts_at + timedelta(minutes=30)
    done = act(staff, booking, 'complete', version=3)
    assert done.json()['status'] == 'completed'
    assert floor_states(staff) == {1: 'free'}
    event = BookingEvent.objects.first()
    assert (event.action, event.actor, event.actor_kind) == (
        'completed',
        staff,
        'team',
    )
    assert event.changes == {'status': ['seated', 'completed']}


def test_a_booking_cannot_be_seated_after_its_time(
    restaurant, table, guest, staff, clock
):
    booking = book(restaurant, table, guest)
    clock.time = booking.ends_at
    assert act(staff, booking, 'seat').json()['code'] == 'too_late'


def test_a_table_in_use_cannot_be_seated(
    restaurant, table, guest, staff, clock
):
    clock.move(hours=8)  # 17:00
    booking = book(restaurant, table, guest)
    assert walk_in(staff, table, minutes=60).status_code == 201
    clock.time = booking.starts_at  # The walk-in is still there.
    response = act(staff, booking, 'seat')
    assert response.status_code == 409
    assert response.json()['code'] == 'table_in_use'


def test_no_show_after_exactly_15_minutes(
    restaurant, table, guest, staff, clock
):
    booking = book(restaurant, table, guest)
    clock.time = booking.starts_at + timedelta(minutes=15, seconds=-1)
    assert act(staff, booking, 'no-show').json()['code'] == 'too_early'
    clock.move(seconds=1)
    assert act(staff, booking, 'no-show').json()['status'] == 'no_show'
    assert floor_states(staff) == {1: 'free'}


@pytest.mark.parametrize(
    'status, allowed',
    [
        ('confirmed', {'seat', 'no-show', 'cancel'}),
        ('seated', {'complete'}),
        ('completed', set()),
        ('cancelled', set()),
        ('no_show', set()),
    ],
)
def test_wrong_status_is_refused(
    restaurant, table, guest, staff, clock, status, allowed
):
    booking = book(restaurant, table, guest)
    clock.time = booking.starts_at + timedelta(minutes=20)
    for action, data in ACTIONS:
        Booking.objects.update(status=status, version=2)
        response = act(staff, booking, action, **data)
        if action in allowed:
            assert response.status_code == 200, (action, response.data)
        else:
            assert response.status_code == 409
            assert response.json()['code'] == 'invalid_status'
            assert response.json()['booking']['status'] == status


def test_old_information_gives_409_and_the_latest_state(
    restaurant, table, guest, staff, clock
):
    booking = book(restaurant, table, guest)
    clock.time = booking.starts_at + timedelta(minutes=20)
    assert act(staff, booking, 'seat').status_code == 200
    for action, data in ACTIONS:
        response = act(staff, booking, action, **data)
        assert response.status_code == 409
        assert response.json()['code'] == 'stale'
        assert response.json()['booking']['status'] == 'seated'
        assert response.json()['booking']['version'] == 3


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('second', ['seat', 'no-show'])
def test_two_staff_acting_at_once(clock, second):
    restaurant = make_restaurant()
    booking = book(restaurant, make_table(restaurant), make_user())
    team = [make_user('staff', restaurant) for _ in range(2)]
    clock.time = booking.starts_at + timedelta(minutes=20)
    results = together(
        [
            lambda: act(team[0], booking, 'seat'),
            lambda: act(team[1], booking, second),
        ]
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    winner, loser = sorted(results, key=lambda r: r.status_code)
    assert loser.json()['code'] == 'stale'
    assert loser.json()['booking']['status'] == winner.json()['status']
    assert booking.events.filter(actor_kind='team').count() == 1


# The restaurant cancels


def test_restaurant_cancellation_gives_a_full_refund(
    restaurant, table, guest, staff, clock
):
    booking = book(restaurant, table, guest, paid='500')
    # Even when the guest's own refund would be nothing.
    Booking.objects.update(max_refund_percent=0)
    clock.time = booking.starts_at - timedelta(minutes=5)
    assert mine(booking, 'cancel-preview').json()['refund_amount'] == '0.00'
    for reason in ({}, {'reason': ''}, {'reason': '  '}):
        assert act(staff, booking, 'cancel', **reason).status_code == 400
    response = act(staff, booking, 'cancel', reason='Kitchen fire')
    assert response.status_code == 200, response.data
    booking.refresh_from_db()
    assert (booking.status, str(booking.refund_due)) == ('cancelled', '500.00')
    assert booking.cancel_reason == 'Kitchen fire'
    assert mine(booking).json()['cancel_reason'] == 'Kitchen fire'
    assert states(restaurant) == {1: 'available'}


def test_cancelling_an_unpaid_booking_owes_nothing(restaurant, guest, staff):
    booking = book(restaurant, make_table(restaurant, deposit=500), guest)
    response = act(staff, booking, 'cancel', reason='Closed')
    assert response.json()['refund_due'] == '0.00'


# Walk-ins


def test_walk_in(restaurant, table, staff, clock):
    response = walk_in(staff, table, contact_name='Bina')
    assert response.status_code == 201, response.data
    answer = response.json()
    assert (answer['kind'], answer['status']) == ('walk_in', 'seated')
    assert answer['starts_at'] == '2027-03-01T09:00:00+05:45'
    assert answer['ends_at'] == '2027-03-01T11:00:00+05:45'
    assert walk_in(staff, table).json()['code'] == 'table_in_use'
    event = BookingEvent.objects.get()
    assert (event.action, event.actor) == ('walk_in', staff)
    clock.move(minutes=10)
    booking = Booking.objects.get()
    assert act(staff, booking, 'complete', version=1).status_code == 200
    assert walk_in(staff, table).status_code == 201


def test_a_walk_in_must_fit_before_the_next_booking(
    restaurant, table, guest, staff, clock
):
    book(restaurant, table, guest, time='11:00')
    response = walk_in(staff, table)
    assert response.status_code == 409
    assert response.json()['code'] == 'table_taken'
    assert response.json()['taken_from'] == '2027-03-01T11:00:00+05:45'
    assert walk_in(staff, table, minutes=105).status_code == 201


def test_bad_walk_ins(restaurant, table, staff):
    assert walk_in(staff, table, 5).status_code == 400
    assert walk_in(staff, table, 0).status_code == 400
    assert walk_in(staff, table, minutes=1).status_code == 400
    assert Booking.objects.count() == 0


def test_a_draft_layout_has_no_walk_ins_or_blocks():
    restaurant = make_restaurant(layout_published_at=None)
    user = make_user('manager', restaurant)
    table = make_table(restaurant)
    for response in (walk_in(user, table), block(user, table)):
        assert response.status_code == 409
        assert response.json()['code'] == 'layout_not_published'


@pytest.mark.django_db(transaction=True)
def test_walk_in_and_block_at_once():
    restaurant = make_restaurant()
    table = make_table(restaurant)
    team = [make_user('staff', restaurant) for _ in range(2)]
    results = together(
        [
            lambda: walk_in(team[0], table).status_code,
            lambda: block(team[1], table).status_code,
        ]
    )
    assert sorted(results) == [201, 409]


# Blocks


def test_block_and_unblock(restaurant, table, staff):
    response = block(
        staff,
        table,
        starts_at='2027-03-01T18:00',
        ends_at='2027-03-01T20:00',
        reason='Broken leg',
    )
    assert response.status_code == 201, response.data
    made = response.json()
    # Times without an offset are on the restaurant's clock.
    assert made['starts_at'] == '2027-03-01T18:00:00+05:45'
    assert made['reason'] == 'Broken leg'
    assert states(restaurant) == {1: 'booked'}
    assert hold(restaurant, table).status_code == 409
    assert hold(restaurant, table, '20:00').status_code == 201

    path = f'blocks/{made["reference"]}/unblock'
    assert post(staff, path).status_code == 400
    assert post(staff, path, version=1).status_code == 200
    again = post(staff, path, version=1)
    assert again.status_code == 409
    assert again.json()['code'] == 'stale'
    assert post(staff, path, version=2).json()['code'] == 'invalid_status'
    Booking.objects.filter(status='held').update(status='released')
    assert hold(restaurant, table).status_code == 201
    actions = BookingEvent.objects.filter(actor=staff)
    assert [e.action for e in actions] == ['unblocked', 'blocked']


def test_a_block_cannot_cover_a_booking(restaurant, table, guest, staff):
    book(restaurant, table, guest)
    times = {'starts_at': '2027-03-01T18:00', 'ends_at': '2027-03-01T19:01'}
    response = block(staff, table, **times)
    assert response.json()['code'] == 'table_taken'
    times['ends_at'] = '2027-03-01T19:00'  # Back to back is fine.
    assert block(staff, table, **times).status_code == 201


@pytest.mark.parametrize(
    'times',
    [
        {'ends_at': '2027-03-01T08:59'},
        {'starts_at': '2027-03-01T12:00', 'ends_at': '2027-03-01T12:00'},
        {'ends_at': '2028-03-02T12:00'},
        {'ends_at': 'soon'},
    ],
)
def test_bad_block_times(restaurant, table, staff, times):
    assert block(staff, table, **times).status_code == 400
    assert Booking.objects.count() == 0


def test_the_database_itself_protects_a_block(
    monkeypatch, restaurant, table, guest, staff
):
    booking = book(restaurant, table, guest)
    block(staff, table, '2027-03-01T12:00')
    made = Booking.objects.get(kind='block')
    with pytest.raises(IntegrityError, match='no_overlapping_bookings'):
        with transaction.atomic():
            Booking.objects.filter(pk=booking.pk).update(
                starts_at=made.starts_at
            )
    # And as if a booking had arrived behind our back.
    monkeypatch.setattr(team_actions, 'check_time_free', lambda *args: None)
    times = {'starts_at': '2027-03-01T18:00', 'ends_at': '2027-03-01T20:00'}
    response = block(staff, table, **times)
    assert response.status_code == 409
    assert response.json()['code'] == 'table_taken'
    assert Booking.objects.count() == 2
