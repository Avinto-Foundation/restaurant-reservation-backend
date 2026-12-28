"""eSewa ePay V2, sandbox only.

Source: developer.esewa.com.np/pages/Epay, in a copy from 18 May 2026. That
page describes no refund API. It mentions a payment notification (IPN) but
gives no details, so none is built.
"""

import base64
import binascii
import hashlib
import hmac
import json
import re
from decimal import Decimal

import requests
from django.conf import settings

from .base import (
    TIMEOUT,
    BadAnswer,
    Outcome,
    Page,
    Provider,
    ProviderUnavailable,
    Result,
)

FORM_URL = 'https://rc-epay.esewa.com.np/api/epay/main/v2/form'
SIGNED_FIELDS = ('total_amount', 'transaction_uuid', 'product_code')

OUTCOMES = {
    'COMPLETE': Outcome.PAID,
    'PENDING': Outcome.PENDING,
    'AMBIGUOUS': Outcome.UNCLEAR,
    'NOT_FOUND': Outcome.NOT_FOUND,
    'CANCELED': Outcome.FAILED,
    'FULL_REFUND': Outcome.REFUNDED,
    'PARTIAL_REFUND': Outcome.REFUNDED,
}

# 500, 500.0, 1,000.0 and also 1,00,000.0, as amounts are written in Nepal.
AMOUNT = re.compile(r'(\d+|\d{1,3}(,\d{2,3})*,\d{3})(\.\d+)?', re.ASCII)


def parse_amount(text):
    if not isinstance(text, str) or not AMOUNT.fullmatch(text):
        raise BadAnswer('eSewa sent an amount that is not a number.')
    return Decimal(text.replace(',', ''))


def write_amount(amount):
    """500.00 as 500, and 500.50 as it is."""
    return str(int(amount)) if amount == int(amount) else f'{amount:.2f}'


def sign(message):
    key = settings.ESEWA_SECRET_KEY.encode()
    digest = hmac.new(key, message.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def no_repeated_names(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError('The same name twice.')
    return data


def read_json(text):
    """Numbers stay the text that was sent: 500.0 must not become 500."""
    data = json.loads(
        text,
        parse_int=str,
        parse_float=str,
        object_pairs_hook=no_repeated_names,
    )
    if not isinstance(data, dict):
        raise ValueError('Not an object.')
    return data


def read_answer(encoded):
    """Return the fields of a signed answer, or raise BadAnswer."""
    # A "+" in an address arrives as a space.
    encoded = encoded.replace(' ', '+')
    encoded += '=' * (-len(encoded) % 4)
    try:
        data = read_json(base64.b64decode(encoded, validate=True).decode())
    except (binascii.Error, ValueError, RecursionError) as error:
        raise BadAnswer('This is not an answer from eSewa.') from error

    names = data.get('signed_field_names')
    signature = data.get('signature')
    if not isinstance(names, str) or not isinstance(signature, str):
        raise BadAnswer('The answer is not signed.')
    names = names.split(',')
    if not set(SIGNED_FIELDS) <= set(names):
        raise BadAnswer('The signature leaves out a field that we need.')
    if not all(isinstance(data.get(name), str) for name in names):
        raise BadAnswer('A signed field is missing.')

    expected = sign(','.join(f'{name}={data[name]}' for name in names))
    # Takes the same time wherever the first difference is.
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        raise BadAnswer('The signature is wrong.')
    return data


class EsewaProvider(Provider):
    name = 'esewa'
    currencies = ('NPR',)

    def is_ready(self):
        return bool(settings.ESEWA_PRODUCT_CODE and settings.ESEWA_SECRET_KEY)

    def open_page(self, payment):
        """Only writes the signed form. Nothing is sent from here."""
        total = write_amount(payment.amount)
        page = f'{settings.FRONTEND_URL}/payments/return/{payment.reference}'
        fields = {
            'amount': total,
            'tax_amount': '0',
            'total_amount': total,
            'transaction_uuid': str(payment.reference),
            'product_code': settings.ESEWA_PRODUCT_CODE,
            'product_service_charge': '0',
            'product_delivery_charge': '0',
            'success_url': page,
            'failure_url': page,
            'signed_field_names': ','.join(SIGNED_FIELDS),
        }
        message = ','.join(f'{name}={fields[name]}' for name in SIGNED_FIELDS)
        return Page(FORM_URL, {**fields, 'signature': sign(message)})

    def check_answer(self, payment, encoded):
        """Check the answer that the guest's browser brought back.

        It is never enough to confirm anything. Return None when the status
        check must decide, or the Result when the signed amount is wrong.
        """
        data = read_answer(encoded)
        if (
            data['transaction_uuid'] != str(payment.reference)
            or data['product_code'] != settings.ESEWA_PRODUCT_CODE
        ):
            raise BadAnswer('This answer belongs to another payment.')
        amount = parse_amount(data['total_amount'])
        if data.get('status') == 'COMPLETE' and amount != payment.amount:
            return Result(
                Outcome.PAID, amount, 'NPR', data['transaction_uuid']
            )
        return None

    def check(self, payment, provider_id=''):
        if not self.is_ready():
            raise ProviderUnavailable
        try:
            response = requests.get(
                settings.ESEWA_STATUS_URL,
                params={
                    'product_code': settings.ESEWA_PRODUCT_CODE,
                    'total_amount': write_amount(payment.amount),
                    'transaction_uuid': str(payment.reference),
                },
                timeout=TIMEOUT,
                # A redirect could leave the sandbox.
                allow_redirects=False,
            )
            data = read_json(response.text)
        except (requests.RequestException, ValueError, RecursionError) as error:
            raise ProviderUnavailable from error
        if response.status_code >= 500 or not isinstance(
            data.get('status'), str
        ):
            raise ProviderUnavailable  # "Service is currently unavailable"

        outcome = OUTCOMES.get(data['status'], Outcome.UNCLEAR)
        if outcome != Outcome.PAID:
            return Result(outcome)
        reference = data.get('transaction_uuid')
        if data.get('product_code') != settings.ESEWA_PRODUCT_CODE:
            reference = ''  # Another shop's payment never matches ours.
        try:
            amount = parse_amount(data.get('total_amount'))
        except BadAnswer:
            amount = None  # Never matches either.
        return Result(
            outcome,
            amount,
            'NPR',  # eSewa names no currency. We only offer it for NPR.
            reference or '',
            provider_payment_id=str(data.get('ref_id') or ''),
        )
