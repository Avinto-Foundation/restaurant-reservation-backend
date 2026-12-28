"""Stand-ins for Stripe and eSewa. Nothing here uses the network.

They replace only the outermost call, so our own provider code is tested too.
"""

import base64
import json
from types import SimpleNamespace

import requests
import stripe

from payments.providers.esewa import sign


def stripe_object(data):
    return stripe.StripeObject.construct_from(data, 'sk_test_fake')


class FakeStripe:
    """Behaves like Stripe API v1, also with idempotency keys."""

    def __init__(self):
        self.down = False
        self.sessions = {}
        self.saved_refunds = []
        self.answers = {}  # By idempotency key, errors too.
        self.keys = []  # The key of every refund request.
        self.closed = []
        # What the next refund requests do: ok, pending, failed, error,
        # lost (never arrived), or no_answer (done, but the answer got lost).
        self.next_refunds = []
        self.next_session_error = None
        self.before_expire = None
        self.checkout = SimpleNamespace(
            sessions=SimpleNamespace(
                create=self.create_session,
                retrieve=self.retrieve_session,
                expire=self.expire_session,
            )
        )
        self.refunds = SimpleNamespace(
            create=self.create_refund, list=self.list_refunds
        )

    def check_up(self):
        if self.down:
            raise stripe.APIConnectionError('No connection')

    def create_session(self, params, options):
        self.check_up()
        key = options['idempotency_key']
        if key not in self.answers:
            if self.next_session_error:
                error, self.next_session_error = self.next_session_error, None
                self.answers[key] = (params, error)
            else:
                name = f'cs_test_{len(self.sessions) + 1}'
                self.sessions[name] = {
                    'id': name,
                    'url': f'https://checkout.stripe.com/{name}',
                    'status': 'open',
                    'payment_status': 'unpaid',
                    'amount_total': params['line_items'][0]['price_data'][
                        'unit_amount'
                    ],
                    'currency': params['line_items'][0]['price_data'][
                        'currency'
                    ],
                    'client_reference_id': params['client_reference_id'],
                    'livemode': False,
                    'payment_intent': None,
                }
                self.answers[key] = (params, name)
        saved_params, answer = self.answers[key]
        assert saved_params == params, 'Same key with other values'
        if isinstance(answer, Exception):
            raise answer
        return stripe_object(self.sessions[answer])

    def retrieve_session(self, name, params=None):
        self.check_up()
        return stripe_object(self.sessions[name])

    def expire_session(self, name):
        self.check_up()
        if self.before_expire:
            self.before_expire(name)
        if self.sessions[name]['status'] != 'open':
            raise stripe.InvalidRequestError(
                'Not expireable', None, http_status=400
            )
        self.sessions[name]['status'] = 'expired'
        self.closed.append(name)

    def pay(self, name, **changes):
        self.sessions[name].update(
            {
                'status': 'complete',
                'payment_status': 'paid',
                'payment_intent': {
                    'id': f'pi_{name}',
                    'latest_charge': {'amount_refunded': 0},
                },
                **changes,
            }
        )

    def create_refund(self, params, options):
        self.check_up()
        key = options['idempotency_key']
        self.keys.append(key)
        if key not in self.answers:
            what = self.next_refunds.pop(0) if self.next_refunds else 'ok'
            if what == 'lost':
                raise stripe.APIConnectionError('Timeout')
            if what == 'error':
                self.answers[key] = (
                    params,
                    stripe.APIError('Broken', http_status=500),
                )
            else:
                status = {'ok': 'succeeded', 'no_answer': 'succeeded'}
                refund = {
                    'id': f're_{len(self.saved_refunds) + 1}',
                    'status': status.get(what, what),
                    **params,
                }
                self.saved_refunds.append(refund)
                self.answers[key] = (params, refund)
                if what == 'no_answer':
                    raise stripe.APIConnectionError('Timeout')
        saved_params, answer = self.answers[key]
        assert saved_params == params, 'Same key with other values'
        if isinstance(answer, Exception):
            raise answer
        return stripe_object(answer)

    def list_refunds(self, params):
        self.check_up()
        found = [
            stripe_object(refund)
            for refund in reversed(self.saved_refunds)
            if refund['payment_intent'] == params['payment_intent']
        ]
        return SimpleNamespace(auto_paging_iter=lambda: iter(found))

    def money_sent(self):
        return sum(
            refund['amount']
            for refund in self.saved_refunds
            if refund['status'] == 'succeeded'
        )


class FakeEsewa:
    """The status check. A payment nobody made yet is NOT_FOUND."""

    def __init__(self):
        self.down = False
        self.payments = {}
        self.asked = []

    def pay(self, reference, status='COMPLETE', **changes):
        self.payments[str(reference)] = {'status': status, **changes}

    def get(self, url, params, **options):
        assert options['allow_redirects'] is False
        self.asked.append((url, params))
        if self.down:
            raise requests.ConnectTimeout('eSewa')
        data = {
            'product_code': params['product_code'],
            'transaction_uuid': params['transaction_uuid'],
            'total_amount': params['total_amount'],
            'status': 'NOT_FOUND',
            'ref_id': None,
            **self.payments.get(params['transaction_uuid'], {}),
        }
        return SimpleNamespace(status_code=200, text=json.dumps(data))


def esewa_answer(reference, total='500', raw_total=None, signed=None, **changes):
    """The Base64 text that eSewa adds to the address of the return page.

    raw_total writes the amount as a JSON number, exactly as given.
    """
    data = {
        'transaction_code': '000AWEO',
        'status': 'COMPLETE',
        'total_amount': raw_total or total,
        'transaction_uuid': str(reference),
        'product_code': 'EPAYTEST',
        'signed_field_names': signed
        or (
            'transaction_code,status,total_amount,transaction_uuid,'
            'product_code,signed_field_names'
        ),
    }
    names = data['signed_field_names'].split(',')
    data['signature'] = sign(','.join(f'{name}={data[name]}' for name in names))
    data.update(changes)
    text = json.dumps(data)
    if raw_total:
        text = text.replace(f'"{raw_total}"', raw_total)
    return base64.b64encode(text.encode()).decode()
