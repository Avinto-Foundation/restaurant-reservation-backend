"""Stripe Checkout, test mode only."""

from datetime import timedelta
from decimal import Decimal

import stripe
from django.conf import settings

from .base import (
    TIMEOUT,
    BadAnswer,
    Outcome,
    Page,
    Provider,
    ProviderRefused,
    ProviderUnavailable,
    RefundResult,
    RefundState,
    Result,
)

# Stripe wants at least 30 minutes from its own clock. The rest leaves room to
# repeat the same request while the hold lasts. We close the page ourselves
# when the hold ends.
PAGE_TIME = timedelta(minutes=45)

REFUND_STATES = {
    'pending': RefundState.PENDING,
    'requires_action': RefundState.PENDING,
    'succeeded': RefundState.SUCCEEDED,
    'failed': RefundState.FAILED,
    'canceled': RefundState.FAILED,
}


def to_cents(amount):
    """NPR and USD both have two decimals."""
    return int(amount * 100)


def from_cents(cents):
    return None if cents is None else Decimal(cents) / 100


def call(action, *args, **kwargs):
    """Turn Stripe's errors into ours."""
    try:
        return action(*args, **kwargs)
    except (stripe.APIConnectionError, stripe.RateLimitError) as error:
        raise ProviderUnavailable from error
    except stripe.StripeError as error:
        if error.http_status == 409 or error.code == 'idempotency_key_in_use':
            # The same request is still running.
            raise ProviderUnavailable from error
        raise ProviderRefused(error.code or type(error).__name__) from error


def read_event(payload, signature):
    """Return a webhook event after checking its signature."""
    if not settings.STRIPE_WEBHOOK_SECRET:
        raise BadAnswer('Stripe webhooks are not set up.')
    try:
        event = stripe.Webhook.construct_event(
            payload, signature, settings.STRIPE_WEBHOOK_SECRET
        )
    except (stripe.SignatureVerificationError, ValueError) as error:
        raise BadAnswer('The signature is wrong.') from error
    if event.livemode is not False:
        raise BadAnswer('This server takes test payments only.')
    return event


def refund_result(refund):
    # An unknown word is not a success and not a failure.
    state = REFUND_STATES.get(refund.status, RefundState.PENDING)
    return RefundResult(state, refund.id)


class StripeProvider(Provider):
    name = 'stripe'
    # docs.stripe.com/currencies lists NPR for every account country
    # (checked on 28 December 2026).
    currencies = ('NPR', 'USD')
    can_refund = True
    can_close = True

    def is_ready(self):
        return bool(settings.STRIPE_SECRET_KEY)

    @property
    def api(self):
        if not self.is_ready():
            raise ProviderUnavailable
        return stripe.StripeClient(
            settings.STRIPE_SECRET_KEY,
            http_client=stripe.RequestsClient(timeout=TIMEOUT),
            # We decide ourselves when to try again.
            max_network_retries=0,
        ).v1

    def open_page(self, payment):
        reference = str(payment.reference)
        page = f'{settings.FRONTEND_URL}/payments/return/{reference}'
        expires_at = payment.created_at + PAGE_TIME
        # Repeating this with the same key gives the same page, so every
        # value must depend on the saved payment only.
        session = call(
            self.api.checkout.sessions.create,
            {
                'mode': 'payment',
                # Cards answer at once. Other methods can take days.
                'allowed_payment_method_types': ['card'],
                'line_items': [
                    {
                        'quantity': 1,
                        'price_data': {
                            'currency': payment.currency.lower(),
                            'unit_amount': to_cents(payment.amount),
                            'product_data': {'name': 'Table deposit'},
                        },
                    }
                ],
                'client_reference_id': reference,
                'metadata': {'payment': reference},
                'payment_intent_data': {'metadata': {'payment': reference}},
                'expires_at': int(expires_at.timestamp()),
                'success_url': page,
                'cancel_url': page,
            },
            {'idempotency_key': f'payment-{reference}'},
        )
        if session.livemode is not False:
            raise ProviderRefused('live_mode')
        return Page(session.url, provider_id=session.id)

    def close_page(self, payment):
        try:
            call(self.api.checkout.sessions.expire, payment.provider_id)
        except ProviderRefused:
            # Not open any more. Perhaps the guest has just paid, so this
            # says nothing about the payment. The check does.
            pass

    def check(self, payment, provider_id=''):
        session_id = payment.provider_id or provider_id
        if not session_id:
            # We never got a page from Stripe, so no guest has seen one.
            return Result(Outcome.NOT_FOUND)
        try:
            session = call(
                self.api.checkout.sessions.retrieve,
                session_id,
                {'expand': ['payment_intent.latest_charge']},
            )
        except ProviderRefused as error:
            # For example a wrong key. It says nothing about the payment.
            raise ProviderUnavailable from error
        if session.livemode is not False:
            raise ProviderUnavailable
        if session.payment_status == 'paid':
            outcome = Outcome.PAID
        elif session.status == 'expired':
            outcome = Outcome.FAILED
        else:
            outcome = Outcome.PENDING

        intent = session.payment_intent
        charge = intent.latest_charge if intent else None
        if charge and charge.amount_refunded:
            outcome = Outcome.REFUNDED
        return Result(
            outcome,
            from_cents(session.amount_total),
            (session.currency or '').upper(),
            session.client_reference_id or '',
            session.id,
            intent.id if intent else '',
        )

    def refund(self, refund):
        sent = call(
            self.api.refunds.create,
            {
                'payment_intent': refund.payment.provider_payment_id,
                'amount': to_cents(refund.amount),
                'metadata': {'refund': str(refund.reference)},
            },
            {'idempotency_key': f'refund-{refund.idempotency_key}'},
        )
        return refund_result(sent)

    def find_refund(self, refund):
        """Look through every refund that Stripe has for this payment."""
        try:
            listed = call(
                self.api.refunds.list,
                {
                    'payment_intent': refund.payment.provider_payment_id,
                    'limit': 100,
                },
            )
            found = [
                refund_result(item)
                for item in call(list, listed.auto_paging_iter())
                if item.metadata
                and item.metadata.to_dict().get('refund')
                == str(refund.reference)
            ]
        except ProviderRefused as error:
            # No list means that we do not know, not that there is none.
            raise ProviderUnavailable from error
        # After a new key there can be a failed one next to a good one.
        found.sort(key=lambda item: item.state == RefundState.FAILED)
        return found[0] if found else None
