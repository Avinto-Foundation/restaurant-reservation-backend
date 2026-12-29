"""Paying a deposit, with fake providers only."""

import base64
import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO

import pytest
import stripe
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from django.db import DatabaseError, IntegrityError, transaction

from bookings.models import Booking
from payments import config
from payments.models import Payment, PaymentEvent, Refund, TableOffer
from payments.providers import esewa as esewa_module
from payments.providers import providers_for
from payments.providers.base import BadAnswer
from payments.providers.esewa import parse_amount, read_answer, write_amount
from payments.providers.stripe import StripeProvider
from restaurants.models import Restaurant

from fake_providers import FakeEsewa, FakeStripe, esewa_answer
from test_booking_management import book, mine
from test_bookings import (  # noqa: F401 (some are fixtures)
    checkout,
    client_for,
    clock,
    guest,
    held,
    make_restaurant,
    make_table,
    make_user,
    restaurant,
    together,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures('worker')]

WEBHOOK = '/api/v1/payments/webhooks/stripe/'
WEBHOOK_SECRET = 'whsec_fake'


@pytest.fixture(autouse=True)
def keys(settings):
    settings.STRIPE_SECRET_KEY = 'sk_test_fake'
    settings.STRIPE_WEBHOOK_SECRET = WEBHOOK_SECRET
    settings.ESEWA_PRODUCT_CODE = 'EPAYTEST'
    settings.ESEWA_SECRET_KEY = 'fake-esewa-key'


@pytest.fixture(autouse=True)
def fake_stripe(monkeypatch):
    fake = FakeStripe()
    monkeypatch.setattr(StripeProvider, 'api', property(lambda self: fake))
    return fake


@pytest.fixture(autouse=True)
def fake_esewa(monkeypatch):
    fake = FakeEsewa()
    monkeypatch.setattr(esewa_module.requests, 'get', fake.get)
    return fake


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    """Tests never really commit, so run the after-commit work ourselves."""

    def run(action):
        with django_capture_on_commit_callbacks(execute=True):
            return action()

    return run


@pytest.fixture
def table(restaurant):
    return make_table(restaurant, deposit=500)


def unpaid(restaurant, table, user, **changes):
    """A booking for Monday 19:00 that waits for its deposit until 09:10."""
    response = checkout(
        held(restaurant, table, client=client_for(user), **changes), user
    )
    assert response.json()['status'] == 'pending_payment'
    return Booking.objects.get(reference=response.json()['reference'])


@pytest.fixture
def booking(restaurant, table, guest):
    return unpaid(restaurant, table, guest)


def start(booking, provider='esewa', user=None, **data):
    return client_for(user or booking.user).post(
        f'/api/v1/my/bookings/{booking.reference}/payments/',
        {'provider': provider, **data},
        format='json',
    )


def started(booking, provider='esewa', **data):
    response = start(booking, provider, **data)
    assert response.status_code == 200, response.data
    return Payment.objects.get(reference=response.json()['reference'])


def come_back(payment, client=None, **data):
    return (client or client_for()).post(
        f'/api/v1/payments/{payment.reference}/return/', data, format='json'
    )


def check(problems=False):
    if problems:
        with pytest.raises(CommandError):
            call_command('check_payments', stdout=StringIO())
    else:
        call_command('check_payments', stdout=StringIO())


def send_event(event_type, item, secret=WEBHOOK_SECRET, livemode=False):
    import time

    body = json.dumps(
        {
            'id': 'evt_1',
            'object': 'event',
            'type': event_type,
            'livemode': livemode,
            'data': {'object': item},
        }
    )
    now = int(time.time())
    signature = stripe.WebhookSignature._compute_signature(
        f'{now}.{body}', secret
    )
    return client_for().post(
        WEBHOOK,
        body,
        content_type='application/json',
        headers={'Stripe-Signature': f't={now},v1={signature}'},
    )


def session_event(fake, payment, **options):
    session = {**fake.sessions[payment.provider_id], 'object': 'checkout.session'}
    return send_event('checkout.session.completed', session, **options)


def statuses(payment):
    payment.refresh_from_db()
    payment.booking.refresh_from_db()
    return payment.status, payment.booking.status


# Settings


@pytest.mark.parametrize(
    'check_setting, good, bad',
    [
        (
            config.check_stripe_secret_key,
            ['', 'sk_test_1', 'rk_test_1'],
            ['sk_live_1', 'rk_live_1', 'pk_test_1', 'other'],
        ),
        (config.check_stripe_webhook_secret, ['', 'whsec_1'], ['sk_test_1']),
        (
            config.check_esewa_status_url,
            [
                'https://rc.esewa.com.np/api/epay/transaction/status/',
                'https://uat.esewa.com.np/api/epay/transaction/status/',
            ],
            [
                'https://epay.esewa.com.np/api/epay/transaction/status/',
                'https://esewa.com.np/api/epay/transaction/status/',
                'http://rc.esewa.com.np/api/epay/transaction/status/',
                'https://rc.esewa.com.np.evil.com/',
                'https://rc.esewa.com.np@evil.com/',
                'https://evil.com/?rc.esewa.com.np',
                'https://rc.esewa.com.np:8443/',
                'https://[',
                '',
            ],
        ),
    ],
)
def test_only_test_keys_and_sandbox_addresses(check_setting, good, bad):
    for value in good:
        assert check_setting(value) == value
    for value in bad:
        with pytest.raises(ImproperlyConfigured) as error:
            check_setting(value)
        if len(value) > 10:
            assert value not in str(error.value)


def test_the_status_address_is_a_setting(booking, fake_esewa, settings):
    settings.ESEWA_STATUS_URL = 'https://uat.esewa.com.np/status/'
    come_back(started(booking))
    assert fake_esewa.asked[0][0] == 'https://uat.esewa.com.np/status/'


def test_a_provider_without_keys_is_not_offered(booking, settings):
    def options():
        response = client_for(booking.user).get(
            f'/api/v1/my/bookings/{booking.reference}/payment-options/'
        )
        return response.json()

    assert options()['providers'] == ['esewa', 'stripe']
    assert (options()['amount'], options()['currency']) == ('500.00', 'NPR')
    settings.ESEWA_SECRET_KEY = ''
    assert options()['providers'] == ['stripe']
    assert start(booking, 'esewa').status_code == 400
    settings.STRIPE_SECRET_KEY = ''
    assert options()['providers'] == []


# Currency


def test_only_npr_and_usd(restaurant):
    manager = client_for(make_user('manager', restaurant))
    url = '/api/v1/manage/restaurant/'
    assert manager.get(url).json()['currency'] == 'NPR'
    assert manager.patch(url, {'currency': 'USD'}).status_code == 200
    for wrong in ('EUR', 'INR', 'usd'):
        assert manager.patch(url, {'currency': wrong}).status_code == 400
    with pytest.raises(IntegrityError), transaction.atomic():
        Restaurant.objects.update(currency='EUR')


def test_a_booking_keeps_its_currency(restaurant, booking):
    Restaurant.objects.update(currency='USD')
    assert mine(booking).json()['currency'] == 'NPR'
    assert started(booking).currency == 'NPR'
    with pytest.raises(IntegrityError), transaction.atomic():
        Booking.objects.update(currency='EUR')


def test_dollars_are_for_stripe_only(guest, fake_stripe):
    restaurant = make_restaurant(currency='USD')
    booking = unpaid(restaurant, make_table(restaurant, deposit='10.50'), guest)
    assert [p.name for p in providers_for('USD')] == ['stripe']
    assert start(booking, 'esewa').status_code == 400
    payment = started(booking, 'stripe')
    session = fake_stripe.sessions[payment.provider_id]
    assert (session['amount_total'], session['currency']) == (1050, 'usd')
    fake_stripe.pay(payment.provider_id)
    come_back(payment)
    assert statuses(payment) == ('paid', 'confirmed')


# Starting


def test_who_can_pay_what(booking, restaurant):
    assert start(booking, user=make_user()).status_code == 404
    url = f'/api/v1/my/bookings/{booking.reference}/payments/'
    assert client_for().post(url, {'provider': 'esewa'}).status_code == 401
    assert start(booking, 'cash').status_code == 400
    # An amount from the browser is ignored.
    payment = started(booking, amount='1.00', currency='USD')
    assert (payment.amount, payment.currency) == (Decimal('500.00'), 'NPR')


def test_the_esewa_form(booking, settings):
    data = start(booking).json()
    fields = data['fields']
    assert data['method'] == 'POST'
    assert data['url'].startswith('https://rc-epay.esewa.com.np/')
    assert fields['total_amount'] == fields['amount'] == '500'
    assert fields['tax_amount'] == '0'
    assert fields['transaction_uuid'] == data['reference']
    # The value that eSewa's own rule gives, calculated separately.
    import hashlib
    import hmac

    message = (
        f'total_amount=500,transaction_uuid={data["reference"]},'
        f'product_code=EPAYTEST'
    )
    digest = hmac.new(b'fake-esewa-key', message.encode(), hashlib.sha256)
    assert fields['signature'] == base64.b64encode(digest.digest()).decode()


@pytest.mark.parametrize('provider', ['esewa', 'stripe'])
def test_a_double_click_makes_one_attempt(booking, provider, fake_stripe):
    first, second = start(booking, provider), start(booking, provider)
    assert first.json() == second.json()
    assert Payment.objects.count() == 1
    assert len(fake_stripe.sessions) == (provider == 'stripe')


@pytest.mark.django_db(transaction=True)
def test_two_starts_at_the_same_moment(fake_stripe):
    restaurant = make_restaurant()
    booking = unpaid(
        restaurant, make_table(restaurant, deposit=500), make_user()
    )
    results = together([lambda: start(booking, 'stripe')] * 2)
    assert [r.status_code for r in results] == [200, 200]
    assert results[0].json()['url'] == results[1].json()['url']
    assert Payment.objects.count() == len(fake_stripe.sessions) == 1


def test_a_booking_that_cannot_be_paid(booking, clock, restaurant, guest):
    free = book(restaurant, make_table(restaurant, 2), guest, time='12:00')
    assert start(free).json()['code'] == 'not_payable'
    clock.move(minutes=10)
    assert start(booking).json()['code'] == 'hold_expired'
    assert Payment.objects.count() == 0


def test_stripe_down_then_back(booking, fake_stripe):
    fake_stripe.down = True
    response = start(booking, 'stripe')
    assert response.status_code == 503
    assert response.json()['code'] == 'provider_unavailable'
    # The other provider still works, and so does Stripe later.
    assert start(booking, 'esewa').status_code == 200
    fake_stripe.down = False
    assert start(booking, 'stripe').status_code == 200


def test_a_start_that_stripe_refuses(booking, fake_stripe):
    """Stripe repeats a saved error, so the next try needs a new key."""
    fake_stripe.next_session_error = stripe.APIError('x', http_status=500)
    assert start(booking, 'stripe').status_code == 503
    booking.refresh_from_db()
    assert Payment.objects.get().status == 'failed'
    assert booking.status == 'payment_failed'
    before = booking.hold_expires_at
    assert start(booking, 'stripe').status_code == 200
    booking.refresh_from_db()
    assert booking.status == 'pending_payment'
    assert booking.hold_expires_at == before
    assert Payment.objects.count() == 2


# Results


@pytest.mark.parametrize('how', ['webhook', 'return page', 'command'])
def test_stripe_payment(booking, fake_stripe, commit, how):
    payment = started(booking, 'stripe')
    fake_stripe.pay(payment.provider_id)
    action = {
        'webhook': lambda: session_event(fake_stripe, payment),
        'return page': lambda: come_back(payment),
        'command': check,
    }[how]
    commit(action)
    assert statuses(payment) == ('paid', 'confirmed')
    assert payment.counts and payment.booking.hold_expires_at is None
    assert [m.subject for m in mail.outbox] == [
        'Your booking is confirmed at Momo House'
    ]
    # The same news again, from everywhere, changes nothing.
    events = PaymentEvent.objects.count()
    commit(lambda: session_event(fake_stripe, payment))
    commit(lambda: come_back(payment))
    commit(check)
    assert PaymentEvent.objects.count() == events
    assert len(mail.outbox) == 1


@pytest.mark.django_db(transaction=True)
def test_webhook_and_return_page_at_the_same_moment(fake_stripe):
    restaurant = make_restaurant()
    booking = unpaid(
        restaurant, make_table(restaurant, deposit=500), make_user()
    )
    payment = started(booking, 'stripe')
    fake_stripe.pay(payment.provider_id)
    results = together(
        [
            lambda: session_event(fake_stripe, payment),
            lambda: come_back(payment),
        ]
        * 2
    )
    assert {r.status_code for r in results} == {200}
    assert statuses(payment) == ('paid', 'confirmed')
    assert PaymentEvent.objects.filter(action='payment_paid').count() == 1
    assert len(mail.outbox) == 1


def test_bad_webhooks_change_nothing(booking, fake_stripe):
    payment = started(booking, 'stripe')
    fake_stripe.pay(payment.provider_id)
    assert session_event(fake_stripe, payment, secret='whsec_x').status_code == 400
    assert session_event(fake_stripe, payment, livemode=True).status_code == 400
    assert client_for().post(WEBHOOK, {}, format='json').status_code == 400
    assert statuses(payment) == ('pending', 'pending_payment')
    # A signed event about something that is not ours.
    for reference in (None, 'order-7', str(booking.pk)):
        item = {
            'id': 'cs_x',
            'object': 'checkout.session',
            'client_reference_id': reference,
        }
        assert send_event('checkout.session.completed', item).status_code == 200


def test_the_event_alone_is_not_believed(booking, fake_stripe):
    payment = started(booking, 'stripe')
    fake = {
        **fake_stripe.sessions[payment.provider_id],
        'object': 'checkout.session',
        'payment_status': 'paid',
    }
    assert send_event('checkout.session.completed', fake).status_code == 200
    assert statuses(payment) == ('pending', 'pending_payment')
    fake_stripe.down = True  # Then Stripe must send the event again.
    assert send_event('checkout.session.completed', fake).status_code == 503


@pytest.mark.parametrize(
    'wrong',
    [
        {'amount_total': 49999},
        {'currency': 'usd'},
        {'client_reference_id': 'another'},
        {
            'payment_intent': {
                'id': 'pi',
                'latest_charge': {'amount_refunded': 100},
            }
        },
    ],
)
def test_a_result_that_does_not_match(booking, fake_stripe, wrong):
    payment = started(booking, 'stripe')
    right = dict(fake_stripe.sessions[payment.provider_id])
    fake_stripe.pay(payment.provider_id, **wrong)
    come_back(payment)
    assert statuses(payment) == ('needs_review', 'pending_payment')
    # A later check that matches settles it.
    fake_stripe.sessions[payment.provider_id] = right
    fake_stripe.pay(payment.provider_id)
    manager = client_for(make_user('manager', booking.restaurant))
    url = f'/api/v1/manage/payments/{payment.reference}/check/'
    assert manager.post(url).json()['status'] == 'paid'
    assert statuses(payment) == ('paid', 'confirmed')


# eSewa


def test_an_esewa_payment(booking, fake_esewa, commit):
    payment = started(booking)
    fake_esewa.pay(payment.reference, ref_id='0001TS9')
    data = esewa_answer(payment.reference)
    answer = commit(lambda: come_back(payment, data=data))
    assert answer.json()['status'] == 'paid'
    assert statuses(payment) == ('paid', 'confirmed')
    assert payment.provider_payment_id == '0001TS9'


def test_a_signed_answer_alone_confirms_nothing(booking, fake_esewa):
    payment = started(booking)
    data = esewa_answer(payment.reference)
    assert come_back(payment, data=data).json()['status'] == 'pending'
    fake_esewa.down = True
    response = come_back(payment, data=data)
    assert (response.status_code, response.json()['status']) == (200, 'pending')
    assert statuses(payment) == ('pending', 'pending_payment')


@pytest.mark.parametrize(
    'text', ['500', '500.0', '500.00', '1,000.0', '1000', '1,00,000.5']
)
def test_amounts_are_compared_as_numbers(text):
    """The signature covers the exact text, commas and zeros included."""
    assert read_answer(esewa_answer('x', text))['total_amount'] == text
    assert parse_amount(text) == Decimal(text.replace(',', ''))


@pytest.mark.parametrize(
    'text', ['', 'NaN', 'Infinity', '1e3', '-5', '+5', '5.', '1,0', ',5', '٥', None, 5]
)
def test_what_is_not_an_amount(text):
    with pytest.raises(BadAnswer):
        parse_amount(text)


@pytest.mark.parametrize('number', ['500.0', '500.00', '500'])
def test_a_json_number_keeps_its_text(number):
    answer = read_answer(esewa_answer('x', raw_total=number))
    assert answer['total_amount'] == number


@pytest.mark.parametrize(
    'deposit, text', [('500', '500.0'), ('1000', '1,000.0'), ('99.5', '99.50')]
)
def test_differently_written_amounts_confirm(
    restaurant, guest, fake_esewa, deposit, text
):
    booking = unpaid(restaurant, make_table(restaurant, deposit=deposit), guest)
    payment = started(booking)
    fake_esewa.pay(payment.reference, total_amount=text)
    data = esewa_answer(payment.reference, text)
    assert come_back(payment, data=data).json()['status'] == 'paid'


def test_how_we_write_amounts():
    assert write_amount(Decimal('500.00')) == '500'
    assert write_amount(Decimal('500.50')) == '500.50'


def b64(value):
    text = value if isinstance(value, str) else json.dumps(value)
    return base64.b64encode(text.encode()).decode()


@pytest.mark.parametrize(
    'make',
    [
        lambda r: 'nonsense!',
        lambda r: b64('not json'),
        lambda r: b64([1]),
        lambda r: b64({'status': 'COMPLETE'}),
        lambda r: esewa_answer(r, signature='AAAA'),
        lambda r: esewa_answer(r, signature='é'),
        lambda r: esewa_answer(r, total_amount='5'),  # Changed afterwards.
        # Correctly signed, but without a field that we rely on.
        lambda r: esewa_answer(r, signed='transaction_uuid,product_code'),
        lambda r: esewa_answer(r, signed='total_amount,product_code'),
        lambda r: esewa_answer(r, signed='total_amount,transaction_uuid'),
        lambda r: esewa_answer('11111111-1111-4111-8111-111111111111'),
    ],
)
def test_an_answer_we_cannot_trust(booking, fake_esewa, make):
    payment = started(booking)
    fake_esewa.pay(payment.reference)
    events = PaymentEvent.objects.count()
    response = come_back(payment, data=make(payment.reference))
    assert response.status_code == 400
    assert statuses(payment) == ('pending', 'pending_payment')
    assert PaymentEvent.objects.count() == events
    assert not fake_esewa.asked


def test_signatures_are_compared_in_constant_time(monkeypatch):
    compared = []
    real = esewa_module.hmac.compare_digest

    def compare(a, b):
        compared.append((a, b))
        return real(a, b)

    monkeypatch.setattr(esewa_module.hmac, 'compare_digest', compare)
    read_answer(esewa_answer('x'))
    with pytest.raises(BadAnswer):
        read_answer(esewa_answer('x', signature='wrong'))
    assert len(compared) == 2


@pytest.mark.parametrize(
    'wrong',
    [
        {'total_amount': '5'},
        {'total_amount': 'five'},
        {'transaction_uuid': 'another'},
        {'product_code': 'ANOTHER'},
        {'status': 'FULL_REFUND'},
        {'status': 'PARTIAL_REFUND'},
    ],
)
def test_an_esewa_status_that_does_not_match(booking, fake_esewa, wrong):
    payment = started(booking)
    fake_esewa.pay(payment.reference, **wrong)
    come_back(payment)
    assert statuses(payment) == ('needs_review', 'pending_payment')


def test_a_signed_answer_with_another_amount(booking):
    payment = started(booking)
    come_back(payment, data=esewa_answer(payment.reference, '5'))
    assert statuses(payment) == ('needs_review', 'pending_payment')


@pytest.mark.parametrize(
    'status, at_the_end',
    [
        ('NOT_FOUND', 'failed'),
        ('PENDING', 'failed'),
        ('AMBIGUOUS', 'needs_review'),
        ('SOMETHING_NEW', 'needs_review'),
        ('down', 'needs_review'),
    ],
)
def test_esewa_is_asked_for_30_minutes(
    booking, fake_esewa, clock, status, at_the_end
):
    """The hold ends after 10 minutes. The attempt stays open anyway."""
    payment = started(booking)
    if status == 'down':
        fake_esewa.down = True
    else:
        fake_esewa.pay(payment.reference, status)
    for minutes in (5, 6, 18.9):  # Until 29:54.
        clock.move(minutes=minutes)
        check(problems=status == 'down')
        assert statuses(payment)[0] == 'pending'
    clock.move(seconds=6)
    check()
    assert statuses(payment)[0] == at_the_end
    asked = len(fake_esewa.asked)
    check()
    assert len(fake_esewa.asked) == asked  # Not asked any more.


def test_canceled_fails_at_once(booking, fake_esewa):
    payment = started(booking)
    fake_esewa.pay(payment.reference, 'CANCELED')
    assert come_back(payment).json()['status'] == 'failed'
    assert statuses(payment) == ('failed', 'payment_failed')


def test_paid_after_the_booking_expired(
    restaurant, booking, fake_esewa, clock, commit
):
    payment = started(booking)
    clock.move(minutes=11)
    # Another checkout marks late payments of the table.
    other = held(restaurant, booking.table, '12:00')
    assert checkout(other, make_user()).status_code == 200
    assert statuses(payment) == ('pending', 'expired')
    check()
    assert statuses(payment) == ('pending', 'expired')
    clock.move(minutes=15)
    fake_esewa.pay(payment.reference)
    commit(check)
    assert statuses(payment) == ('paid', 'confirmed')
    assert 'confirmed' in mail.outbox[-1].subject


@pytest.mark.parametrize(
    'second', [{'provider': 'esewa', 'new_attempt': True}, {'provider': 'stripe'}]
)
def test_an_older_esewa_attempt_is_still_checked(
    booking, fake_esewa, clock, second
):
    old = started(booking)
    clock.move(minutes=2)
    new = started(booking, **second)
    assert old.pk != new.pk
    clock.move(minutes=20)
    check()
    assert statuses(old)[0] == 'pending'
    fake_esewa.pay(old.reference)
    check()
    assert statuses(old) == ('paid', 'confirmed')


def test_an_older_esewa_attempt_stops_after_its_own_30_minutes(booking, clock):
    old = started(booking)
    clock.move(minutes=9)
    new = started(booking, new_attempt=True)
    clock.move(minutes=21)
    check()
    assert (statuses(old)[0], statuses(new)[0]) == ('failed', 'pending')
    clock.move(minutes=9)
    check()
    assert statuses(new)[0] == 'failed'


def test_two_attempts_are_both_paid(booking, fake_esewa, commit):
    old = started(booking)
    new = started(booking, new_attempt=True)
    fake_esewa.pay(new.reference)
    fake_esewa.pay(old.reference)
    commit(lambda: come_back(new))
    commit(check)
    assert statuses(new) == statuses(old) == ('paid', 'confirmed')
    assert (new.counts, old.counts) == (True, False)
    refund = Refund.objects.get()
    assert (refund.payment, refund.amount) == (old, Decimal('500.00'))
    assert refund.reason == 'duplicate'
    assert 'paid twice' in mail.outbox[-1].subject


# Closing Stripe's page


def test_changing_to_esewa_closes_stripe(booking, fake_stripe):
    old = started(booking, 'stripe')
    started(booking, 'esewa')
    assert fake_stripe.closed == [old.provider_id]
    assert statuses(old) == ('failed', 'pending_payment')


def test_the_page_closes_when_the_hold_ends(booking, fake_stripe, clock):
    payment = started(booking, 'stripe')
    check()
    assert not fake_stripe.closed
    clock.move(minutes=10)
    check()
    assert fake_stripe.closed == [payment.provider_id]
    assert statuses(payment)[0] == 'failed'


@pytest.mark.parametrize('moment', ['changing provider', 'hold ended'])
def test_closing_fails_because_the_guest_has_just_paid(
    booking, fake_stripe, clock, moment
):
    payment = started(booking, 'stripe')
    fake_stripe.before_expire = fake_stripe.pay
    if moment == 'hold ended':
        clock.move(minutes=10)
        check()
    else:
        assert start(booking, 'esewa').json()['code'] == 'already_paid'
        assert Payment.objects.count() == 1
    assert not fake_stripe.closed
    assert statuses(payment) == ('paid', 'confirmed')
    assert not PaymentEvent.objects.filter(action='payment_failed').exists()


def test_closing_fails_while_the_payment_is_running(booking, fake_stripe, clock):
    payment = started(booking, 'stripe')
    fake_stripe.sessions[payment.provider_id]['status'] = 'complete'
    clock.move(minutes=10)
    check()
    assert statuses(payment)[0] == 'pending'  # Not failed.
    fake_stripe.pay(payment.provider_id)
    check()
    assert statuses(payment) == ('paid', 'confirmed')


def test_stripe_is_down_while_changing_provider(booking, fake_stripe, fake_esewa):
    old = started(booking, 'stripe')
    fake_stripe.down = True
    new = started(booking, 'esewa')
    assert statuses(old)[0] == 'pending'
    fake_stripe.down = False
    check()
    assert fake_stripe.closed == [old.provider_id]
    assert statuses(old)[0] == 'failed'
    assert statuses(new) == ('pending', 'pending_payment')


# The return page


def test_the_return_page_without_a_login(booking, fake_stripe):
    payment = started(booking, 'stripe')
    fake_stripe.pay(payment.provider_id)
    client = client_for()
    # The browser still sends its old token.
    client.credentials(HTTP_AUTHORIZATION='Bearer expired')
    response = come_back(payment, client)
    assert response.status_code == 200
    assert response.json() == {
        'status': 'paid',
        'provider': 'stripe',
        'amount': '500.00',
        'currency': 'NPR',
        'booking_status': 'confirmed',
        'choose_table': False,
        'refunded': False,
    }
    booking.refresh_from_db()
    text = response.content.decode()
    for secret in (
        booking.contact_name,
        booking.contact_email,
        booking.contact_phone,
        booking.reference,
        booking.user.email,
        booking.restaurant.slug,
    ):
        assert secret not in text


def test_an_unknown_reference_shows_nothing(booking):
    payment = started(booking)
    payment.reference = '11111111-1111-4111-8111-111111111111'
    assert come_back(payment).status_code == 404


def test_the_failure_page_proves_nothing(booking):
    """eSewa also opens it for payments that are still pending."""
    payment = started(booking)
    assert come_back(payment).json()['status'] == 'pending'


# Late payments


@pytest.fixture
def late(restaurant, booking, fake_esewa, clock):
    """The guest pays, but the hold ends and somebody else gets the table."""
    payment = started(booking)
    clock.move(minutes=11)
    Restaurant.objects.update(default_deposit=0)
    booking.table.deposit = 0
    booking.table.save()
    book(restaurant, booking.table, make_user())
    fake_esewa.pay(payment.reference)
    return payment


def offer_url(action=''):
    link = [m for m in mail.outbox if 'choose another' in m.subject][-1].body
    token = link.split('/payments/offer/')[1].split()[0]
    return f'/api/v1/payment-offers/{token}/{action}'


def test_the_table_and_all_others_are_gone(late, commit):
    commit(check)
    assert statuses(late) == ('paid', 'expired')
    assert Refund.objects.get().amount == Decimal('500.00')
    assert not TableOffer.objects.exists()
    assert 'too late' in mail.outbox[-1].subject


def test_the_guest_chooses_another_table(late, restaurant, commit):
    others = [make_table(restaurant, n, deposit=900) for n in (2, 3, 4, 5)]
    commit(check)
    assert statuses(late) == ('paid', 'expired')
    client = client_for()
    offer = client.get(offer_url()).json()
    assert offer['status'] == 'open'
    assert [t['number'] for t in offer['tables']] == [2, 3, 4]
    assert late.booking.contact_name not in str(offer)

    # One of them is gone when the guest answers.
    book(restaurant, others[0], make_user(), paid='900')
    taken = client.post(offer_url('accept/'), {'table': str(others[0].pk)})
    assert taken.json()['code'] == 'table_taken'
    assert [t['number'] for t in taken.json()['alternatives']] == [3, 4, 5]
    assert statuses(late) == ('paid', 'expired')

    choice = {'table': str(others[1].pk)}
    for _ in range(2):  # Repeating it changes nothing.
        response = commit(lambda: client.post(offer_url('accept/'), choice))
        assert response.json()['status'] == 'accepted', response.data
    late.booking.refresh_from_db()
    assert late.booking.status == 'confirmed'
    assert late.booking.table == others[1]
    assert late.booking.deposit == Decimal('500.00')
    assert client.post(offer_url('decline/')).json()['code'] == 'offer_closed'
    assert not Refund.objects.exists()


def test_the_guest_wants_the_money(late, restaurant, commit):
    make_table(restaurant, 2)
    commit(check)
    for _ in range(2):
        response = commit(lambda: client_for().post(offer_url('decline/')))
        assert response.json()['status'] == 'declined'
    refund = Refund.objects.get()
    assert (refund.amount, refund.reason) == (Decimal('500.00'), 'declined')
    assert statuses(late) == ('paid', 'expired')


@pytest.mark.parametrize('day, hours', [('2027-03-01', 9.8), ('2027-03-05', 24)])
def test_no_answer(restaurant, guest, fake_esewa, clock, commit, day, hours):
    """24 hours, or the start of the visit when that is sooner."""
    table = make_table(restaurant, 1, deposit=500)
    make_table(restaurant, 2, deposit=500)
    booking = unpaid(restaurant, table, guest, date=day)
    payment = started(booking)
    clock.move(minutes=12)
    unpaid(restaurant, table, make_user(), date=day)
    fake_esewa.pay(payment.reference)
    commit(check)
    until = TableOffer.objects.get().expires_at
    assert until == clock.now() + timedelta(hours=hours)
    clock.time = until - timedelta(seconds=1)
    check()
    assert not Refund.objects.exists()
    clock.move(seconds=1)
    assert client_for().get(offer_url()).json()['status'] == 'expired'
    check()
    assert Refund.objects.get().reason == 'no_answer'


def test_all_offered_tables_go(late, restaurant, commit):
    other = make_table(restaurant, 2)
    commit(check)
    book(restaurant, other, make_user())
    response = client_for().post(offer_url('accept/'), {'table': str(other.pk)})
    assert response.json()['code'] == 'no_tables_left'
    assert Refund.objects.get().amount == Decimal('500.00')


def test_a_changed_offer_link(late, restaurant, commit):
    make_table(restaurant, 2)
    commit(check)
    url = offer_url()
    assert client_for().get(url[:-2] + 'x/').status_code == 404
    assert client_for().get('/api/v1/payment-offers/x/').status_code == 404


def test_paid_after_the_start(booking, fake_esewa, clock):
    payment = started(booking)
    Booking.objects.update(starts_at=clock.now() + timedelta(minutes=12))
    clock.move(minutes=13)
    fake_esewa.pay(payment.reference)
    check()
    assert statuses(payment) == ('paid', 'expired')
    assert Refund.objects.get().reason == 'too_late'


def test_cancelled_before_the_money_came(booking, fake_esewa):
    payment = started(booking)
    preview = mine(booking, 'cancel-preview').json()
    assert preview['deposit_paid'] == '0.00' or preview['deposit_paid'] == '0'
    cancelled = mine(
        booking, 'cancel', version=preview['version'], refund_amount=0
    )
    assert cancelled.status_code == 200
    fake_esewa.pay(payment.reference)
    check()
    assert statuses(payment) == ('paid', 'cancelled')
    assert Refund.objects.get().amount == Decimal('500.00')


# The permanent record


def test_the_record_cannot_be_changed(booking, admin_client):
    started(booking)
    event = PaymentEvent.objects.first()
    with pytest.raises(TypeError):
        event.save()
    with pytest.raises(TypeError):
        event.delete()
    # PostgreSQL itself refuses, also for code that goes around the model.
    for change in (
        lambda: PaymentEvent.objects.update(action='x'),
        lambda: PaymentEvent.objects.all()._raw_delete('default'),
    ):
        with pytest.raises(DatabaseError), transaction.atomic():
            change()
    for name in ('payment', 'refund', 'paymentevent'):
        assert admin_client.get(f'/admin/payments/{name}/').status_code == 200
        assert admin_client.get(f'/admin/payments/{name}/add/').status_code == 403
    url = f'/admin/payments/paymentevent/{event.pk}'
    assert admin_client.post(f'{url}/change/', {}).status_code == 403
    assert admin_client.post(f'{url}/delete/', {}).status_code == 403


def test_the_record_stays_when_the_account_goes(booking):
    payment = started(booking)
    email = booking.user.email
    booking.user.delete()
    event = payment.events.get(action='payment_created')
    assert (event.actor_kind, event.actor_email) == ('guest', email)


def test_secrets_are_not_logged(booking, fake_stripe, caplog):
    fake_stripe.next_session_error = stripe.AuthenticationError(
        'Invalid key: sk_test_fake', http_status=401
    )
    start(booking, 'stripe')
    assert 'refused' in caplog.text
    assert 'sk_test_fake' not in caplog.text
