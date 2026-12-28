"""Our Stripe code with the real Stripe library. Only the HTTP call is fake."""

import json
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
import requests
from django.utils import timezone

from payments.providers.base import (
    Outcome,
    ProviderRefused,
    ProviderUnavailable,
    RefundState,
)
from payments.providers.stripe import StripeProvider

REFERENCE = UUID('11111111-1111-4111-8111-111111111111')
SESSION = {
    'id': 'cs_test_1',
    'object': 'checkout.session',
    'url': 'https://checkout.stripe.com/c/cs_test_1',
    'livemode': False,
    'status': 'complete',
    'payment_status': 'paid',
    'amount_total': 50000,
    'currency': 'npr',
    'client_reference_id': str(REFERENCE),
    'payment_intent': {
        'id': 'pi_1',
        'object': 'payment_intent',
        'latest_charge': {'id': 'ch_1', 'object': 'charge', 'amount_refunded': 0},
    },
}
REFUND = {
    'id': 're_1',
    'object': 'refund',
    'status': 'succeeded',
    'metadata': {'refund': str(REFERENCE)},
}


@pytest.fixture
def http(settings, monkeypatch):
    settings.STRIPE_SECRET_KEY = 'sk_test_fake'
    fake = SimpleNamespace(status=200, answer={}, error=None, sent=[])

    def request(session, method, url, headers=None, data=None, **options):
        form = {k: v[0] for k, v in parse_qs(data or '').items()}
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        fake.sent.append(
            (method.upper(), urlsplit(url).path, {**form, **query}, headers)
        )
        if fake.error:
            raise fake.error
        response = requests.Response()
        response.status_code = fake.status
        response._content = json.dumps(fake.answer).encode()
        return response

    monkeypatch.setattr(requests.Session, 'request', request)
    return fake


@pytest.fixture
def payment():
    return SimpleNamespace(
        pk=1,
        reference=REFERENCE,
        amount=Decimal('500.00'),
        currency='NPR',
        created_at=timezone.now(),
        provider_id='cs_test_1',
        provider_payment_id='pi_1',
    )


@pytest.fixture
def refund(payment):
    return SimpleNamespace(
        reference=REFERENCE,
        idempotency_key=REFERENCE,
        amount=Decimal('250.00'),
        payment=payment,
    )


def test_open_check_and_close(http, payment):
    http.answer = SESSION
    page = StripeProvider().open_page(payment)
    assert (page.url, page.provider_id) == (SESSION['url'], 'cs_test_1')
    method, path, form, headers = http.sent[0]
    assert (method, path) == ('POST', '/v1/checkout/sessions')
    assert headers['Idempotency-Key'] == f'payment-{REFERENCE}'
    assert form['line_items[0][price_data][unit_amount]'] == '50000'
    assert form['line_items[0][price_data][currency]'] == 'npr'
    assert form['client_reference_id'] == str(REFERENCE)

    result = StripeProvider().check(payment)
    assert result == (
        Outcome.PAID, Decimal('500'), 'NPR', str(REFERENCE), 'cs_test_1', 'pi_1'
    )
    assert http.sent[1][:2] == ('GET', '/v1/checkout/sessions/cs_test_1')

    http.status, http.answer = 400, {
        'error': {'type': 'invalid_request_error', 'message': 'Not open'}
    }
    StripeProvider().close_page(payment)  # No error: the check decides.
    assert http.sent[2][:2] == ('POST', '/v1/checkout/sessions/cs_test_1/expire')


def test_refund_and_list(http, refund):
    http.answer = REFUND
    assert StripeProvider().refund(refund) == (RefundState.SUCCEEDED, 're_1')
    method, path, form, headers = http.sent[0]
    assert (method, path) == ('POST', '/v1/refunds')
    assert (form['amount'], form['payment_intent']) == ('25000', 'pi_1')
    assert headers['Idempotency-Key'] == f'refund-{REFERENCE}'

    http.answer = {
        'object': 'list',
        'url': '/v1/refunds',
        'has_more': False,
        'data': [
            {**REFUND, 'id': 're_0', 'status': 'failed'},
            {**REFUND, 'id': 're_x', 'metadata': {}},
            REFUND,
        ],
    }
    assert StripeProvider().find_refund(refund) == (
        RefundState.SUCCEEDED,
        're_1',
    )
    assert http.sent[1][:2] == ('GET', '/v1/refunds')
    assert http.sent[1][2]['payment_intent'] == 'pi_1'


@pytest.mark.parametrize(
    'status, error, expected',
    [
        (200, requests.Timeout('slow'), ProviderUnavailable),
        (429, None, ProviderUnavailable),
        (409, None, ProviderUnavailable),
        (500, None, ProviderRefused),
        (400, None, ProviderRefused),
        (401, None, ProviderRefused),
    ],
)
def test_errors(http, refund, status, error, expected):
    http.status, http.error = status, error
    http.answer = {'error': {'type': 'x', 'message': 'sk_test_fake'}}
    with pytest.raises(expected) as raised:
        StripeProvider().refund(refund)
    assert 'sk_test' not in str(raised.value)
    assert len(http.sent) == 1  # The library must not repeat it by itself.
