"""Giving deposits back, with a fake Stripe only."""

from datetime import timedelta
from decimal import Decimal

import pytest

from bookings.changes import SYSTEM, BookingConflict
from payments.models import PaymentEvent, Refund
from payments.refunds import create_refund, send_refund

from test_booking_management import mine
from test_bookings import (  # noqa: F401 (some are fixtures)
    client_for,
    clock,
    guest,
    make_restaurant,
    make_table,
    make_user,
    restaurant,
    together,
)
from test_payments import (  # noqa: F401 (some are fixtures)
    booking,
    check,
    come_back,
    fake_esewa,
    fake_stripe,
    keys,
    send_event,
    started,
    table,
    unpaid,
)

pytestmark = pytest.mark.django_db


def pay(booking, provider, fake_stripe, fake_esewa):
    payment = started(booking, provider)
    if provider == 'stripe':
        fake_stripe.pay(payment.provider_id)
    else:
        fake_esewa.pay(payment.reference)
    come_back(payment)
    payment.refresh_from_db()
    assert payment.counts
    booking.refresh_from_db()
    return payment


@pytest.fixture
def paid(booking, fake_stripe, fake_esewa):
    return pay(booking, 'stripe', fake_stripe, fake_esewa)


@pytest.fixture
def staff(restaurant):
    return make_user('staff', restaurant)


@pytest.fixture
def manager(restaurant):
    return make_user('manager', restaurant)


def cancel(booking):
    preview = mine(booking, 'cancel-preview').json()
    response = mine(
        booking,
        'cancel',
        version=preview['version'],
        refund_amount=preview['refund_amount'],
    )
    assert response.status_code == 200, response.data
    booking.refresh_from_db()
    return response


def team(user, booking, action, **data):
    booking.refresh_from_db()
    return client_for(user).post(
        f'/api/v1/manage/bookings/{booking.reference}/{action}/',
        {'version': booking.version, **data},
        format='json',
    )


def complete(user, refund):
    return client_for(user).post(
        f'/api/v1/manage/refunds/{refund.reference}/complete/'
    )


@pytest.fixture
def refund(paid, booking, restaurant, staff):
    """The restaurant cancelled: 500 are queued for the guest."""
    assert team(staff, booking, 'cancel', reason='Closed').status_code == 200
    return Refund.objects.get()


def state(refund):
    refund.refresh_from_db()
    return refund.status, refund.attempts


# What is owed


def test_a_guest_gets_what_the_preview_said(booking, paid, fake_stripe):
    cancel(booking)  # Ten hours before: half.
    refund = Refund.objects.get()
    assert (refund.amount, refund.status) == (Decimal('250.00'), 'queued')
    assert (refund.requested_by, refund.reason) == (
        booking.user,
        'guest_cancelled',
    )
    check()
    assert state(refund) == ('succeeded', 1)
    assert refund.completed_at
    assert fake_stripe.money_sent() == 25000
    check()
    assert len(fake_stripe.keys) == 1


def test_no_refund_when_nothing_is_due(booking, paid, clock):
    clock.time = booking.starts_at - timedelta(hours=1)
    cancel(booking)
    assert booking.refund_due == 0
    assert not Refund.objects.exists()


def test_restaurant_cancellation_is_always_full(refund, booking, staff):
    assert (refund.amount, refund.reason) == (
        Decimal('500.00'),
        'restaurant_cancelled',
    )
    response = team(staff, booking, 'refund', amount=100, reason='Mean')
    assert response.json()['code'] == 'full_refund_only'


# Trying again


def test_no_answer_uses_the_same_key(refund, fake_stripe, clock):
    """The first try never arrived. Stripe could not know that."""
    fake_stripe.next_refunds = ['lost', 'ok']
    check()
    assert state(refund) == ('failed', 1)
    assert refund.result_unknown
    check()  # Too early for another try.
    assert state(refund) == ('failed', 1)
    clock.move(minutes=1)
    check()
    assert state(refund) == ('succeeded', 2)
    first, second = fake_stripe.keys
    assert first == second
    assert fake_stripe.money_sent() == 50000


def test_no_answer_but_stripe_did_it(refund, fake_stripe, clock):
    """Stripe's list shows it, so nothing is sent again."""
    fake_stripe.next_refunds = ['no_answer']
    check()
    assert state(refund) == ('failed', 1)
    clock.move(minutes=1)
    check()
    assert state(refund) == ('succeeded', 2)
    assert len(fake_stripe.keys) == 1
    assert fake_stripe.money_sent() == 50000


def test_a_saved_error_needs_a_new_key(refund, fake_stripe, clock):
    """Stripe would repeat the error for the old key."""
    fake_stripe.next_refunds = ['error', 'ok']
    check()
    assert state(refund) == ('failed', 1)
    assert not refund.result_unknown
    clock.move(minutes=1)
    check()
    assert state(refund) == ('succeeded', 2)
    assert len(set(fake_stripe.keys)) == 2


def test_a_lost_try_whose_repeat_gives_an_error(refund, fake_stripe, clock):
    fake_stripe.next_refunds = ['lost', 'error', 'ok']
    for minutes in (0, 1, 5):
        clock.move(minutes=minutes)
        check()
    assert state(refund) == ('succeeded', 3)
    first, second, third = fake_stripe.keys
    assert first == second != third


def test_a_refund_that_failed_at_stripe_needs_a_new_key(
    refund, fake_stripe, clock
):
    fake_stripe.next_refunds = ['failed', 'ok']
    check()
    assert state(refund) == ('failed', 1)
    clock.move(minutes=1)
    check()
    assert state(refund) == ('succeeded', 2)
    assert len(set(fake_stripe.keys)) == 2
    assert fake_stripe.money_sent() == 50000


def test_an_old_key_is_not_used_after_a_day(refund, fake_stripe, clock):
    """Stripe forgets keys. Its list says that there is no refund."""
    fake_stripe.next_refunds = ['lost', 'ok']
    check()
    clock.move(hours=23)
    check()
    assert state(refund) == ('succeeded', 2)
    assert len(set(fake_stripe.keys)) == 2


def test_an_old_key_when_stripe_did_it(refund, fake_stripe, clock):
    fake_stripe.next_refunds = ['no_answer']
    check()
    clock.move(hours=48)
    check()
    assert state(refund) == ('succeeded', 2)
    assert fake_stripe.money_sent() == 50000


def test_nothing_is_sent_when_the_list_is_not_available(
    refund, fake_stripe, clock, monkeypatch
):
    import stripe

    fake_stripe.next_refunds = ['lost', 'ok']
    check()

    def no_list(params):
        raise stripe.PermissionError('No', http_status=403)

    with monkeypatch.context() as patch:
        patch.setattr(fake_stripe.refunds, 'list', no_list)
        clock.move(minutes=1)
        check()
    assert state(refund) == ('failed', 2)
    assert refund.result_unknown  # Still not known.
    assert len(fake_stripe.keys) == 1
    clock.move(minutes=5)
    check()
    assert state(refund) == ('succeeded', 3)
    assert len(set(fake_stripe.keys)) == 1


def fail_five_times(fake_stripe, clock, how):
    fake_stripe.next_refunds = [how] * 5
    for minutes in (0, 1, 5, 30, 120):
        clock.move(minutes=minutes)
        check()


def test_after_five_failed_tries_a_person_must_do_it(
    refund, fake_stripe, clock, manager, staff
):
    fail_five_times(fake_stripe, clock, 'error')
    assert state(refund) == ('manual_needed', 5)
    assert len(fake_stripe.keys) == 5
    clock.move(days=2)
    check()
    assert len(fake_stripe.keys) == 5

    assert complete(staff, refund).status_code == 403
    assert complete(make_user('manager', make_restaurant()), refund).status_code == 404
    response = complete(manager, refund)
    assert response.json()['status'] == 'succeeded'
    event = refund.events.first()
    assert (event.action, event.actor_email) == (
        'refund_succeeded',
        manager.email,
    )
    assert complete(manager, refund).json()['code'] == 'not_manual'


def test_the_money_is_not_sent_twice_by_hand(
    refund, fake_stripe, clock, manager
):
    """Stripe did the last try, but its answer got lost."""
    fail_five_times(fake_stripe, clock, 'lost')
    assert state(refund) == ('manual_needed', 5)
    fake_stripe.down = True
    assert complete(manager, refund).status_code == 503
    assert state(refund) == ('manual_needed', 5)
    fake_stripe.down = False
    fake_stripe.saved_refunds.append(
        {
            'id': 're_9',
            'status': 'succeeded',
            'amount': 50000,
            'payment_intent': refund.payment.provider_payment_id,
            'metadata': {'refund': str(refund.reference)},
        }
    )
    assert complete(manager, refund).json()['status'] == 'succeeded'
    refund.refresh_from_db()
    assert refund.provider_refund_id == 're_9'
    assert refund.events.first().actor_kind == 'system'  # Not by hand.


def test_a_refund_that_takes_time(refund, fake_stripe):
    fake_stripe.next_refunds = ['pending']
    check()
    assert state(refund) == ('processing', 1)
    check()
    assert state(refund) == ('processing', 1)
    fake_stripe.saved_refunds[0]['status'] = 'succeeded'
    check()
    assert state(refund) == ('succeeded', 1)
    assert len(fake_stripe.keys) == 1


def test_a_refund_that_comes_back_later(refund, fake_stripe):
    check()
    fake_stripe.saved_refunds[0]['status'] = 'failed'
    item = {**fake_stripe.saved_refunds[0], 'object': 'refund'}
    assert send_event('refund.failed', item).status_code == 200
    assert state(refund) == ('manual_needed', 1)
    assert refund.completed_at is None


def test_an_interrupted_try_is_picked_up(refund, fake_stripe, clock, monkeypatch):
    def crash(*args):
        raise RuntimeError

    with monkeypatch.context() as patch:
        patch.setattr(fake_stripe.refunds, 'create', crash)
        check(problems=True)
    assert state(refund) == ('processing', 1)
    check()  # Somebody could still be working on it.
    assert state(refund) == ('processing', 1)
    clock.move(minutes=2)
    check()
    clock.move(minutes=1)
    check()
    assert state(refund) == ('succeeded', 2)


@pytest.mark.django_db(transaction=True)
def test_two_commands_send_one_refund(fake_stripe, fake_esewa):
    restaurant = make_restaurant()
    booking = unpaid(
        restaurant, make_table(restaurant, deposit=500), make_user()
    )
    pay(booking, 'stripe', fake_stripe, fake_esewa)
    cancel(booking)
    refund = Refund.objects.get()
    together([lambda: send_refund(refund.pk)] * 3)
    assert state(refund) == ('succeeded', 1)
    assert len(fake_stripe.keys) == 1


# Limits


def test_refunds_never_pass_the_payment(paid):
    create_refund(paid, Decimal('300'), 'staff', SYSTEM)
    with pytest.raises(BookingConflict):
        create_refund(paid, Decimal('200.01'), 'staff', SYSTEM)
    create_refund(paid, Decimal('200'), 'staff', SYSTEM)


@pytest.mark.django_db(transaction=True)
def test_two_refunds_at_once_never_pass_it_either(fake_stripe, fake_esewa):
    from django.db import transaction

    restaurant = make_restaurant()
    booking = unpaid(
        restaurant, make_table(restaurant, deposit=500), make_user()
    )
    payment = pay(booking, 'stripe', fake_stripe, fake_esewa)

    def refund():
        try:
            with transaction.atomic():
                return create_refund(payment, Decimal('300'), 'staff', SYSTEM)
        except BookingConflict:
            return None

    results = together([refund] * 3)
    assert len([r for r in results if r]) == 1


# The restaurant decides


def test_staff_can_change_the_amount(booking, paid, staff, fake_stripe):
    assert (
        team(staff, booking, 'refund', amount=1, reason='x').json()['code']
        == 'not_finished'
    )
    cancel(booking)  # 250 are queued.
    assert team(staff, booking, 'refund', amount=100).status_code == 400
    response = team(staff, booking, 'refund', amount=100, reason='Agreed')
    assert response.json()['refund_due'] == '100.00'
    assert sorted(
        Refund.objects.values_list('amount', 'status')
    ) == [(Decimal('100'), 'queued'), (Decimal('250'), 'withdrawn')]
    check()
    assert fake_stripe.money_sent() == 10000

    # Now 100 are gone, so it can only become more.
    less = team(staff, booking, 'refund', amount=50, reason='Less')
    assert less.json()['code'] == 'already_refunded'
    too_much = team(staff, booking, 'refund', amount=501, reason='More')
    assert too_much.json()['code'] == 'refund_too_high'
    more = team(staff, booking, 'refund', amount=400, reason='Sorry')
    assert more.json()['refund_due'] == '400.00'
    check()
    assert fake_stripe.money_sent() == 40000
    added = Refund.objects.first()
    assert (added.note, added.requested_by) == ('Sorry', staff)


def test_a_refund_without_a_known_result_counts_as_sent(
    booking, paid, staff, fake_stripe
):
    cancel(booking)
    fake_stripe.next_refunds = ['no_answer']
    check()
    response = team(staff, booking, 'refund', amount=0, reason='None')
    assert response.json()['code'] == 'already_refunded'


def test_no_show_keeps_the_deposit_unless_staff_decide(
    booking, paid, staff, clock
):
    clock.time = booking.starts_at + timedelta(minutes=15)
    assert team(staff, booking, 'no-show').status_code == 200
    assert not Refund.objects.exists()
    response = team(staff, booking, 'refund', amount=200, reason='Was ill')
    assert response.status_code == 200, response.data
    assert Refund.objects.get().amount == Decimal('200.00')


def test_a_stranger_cannot_refund(booking, paid):
    cancel(booking)
    stranger = make_user('manager', make_restaurant())
    data = {'amount': 500, 'reason': 'x'}
    assert team(stranger, booking, 'refund', **data).status_code == 404
    assert team(booking.user, booking, 'refund', **data).status_code == 403


# eSewa has no refund API


def test_esewa_refunds_are_made_by_hand(
    booking, fake_stripe, fake_esewa, manager
):
    pay(booking, 'esewa', fake_stripe, fake_esewa)
    cancel(booking)
    refund = Refund.objects.get()
    assert state(refund) == ('manual_needed', 0)
    check()
    assert state(refund) == ('manual_needed', 0)

    url = '/api/v1/manage/payments/'
    listed = client_for(manager).get(url, {'refund_status': 'manual_needed'})
    assert listed.json()['count'] == 1
    assert listed.json()['results'][0]['booking'] == booking.reference
    other = make_user('manager', make_restaurant())
    assert client_for(other).get(url).json()['count'] == 0

    assert complete(manager, refund).json()['status'] == 'succeeded'
    actions = PaymentEvent.objects.filter(refund=refund).values_list(
        'action', flat=True
    )
    assert list(actions) == [
        'refund_succeeded',
        'refund_manual_needed',
        'refund_queued',
    ]
