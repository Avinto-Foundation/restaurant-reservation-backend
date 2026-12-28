"""What every payment provider offers: open, close, check and refund.

Nothing in this folder touches the database, and nobody calls it while rows
are locked, because an answer can take seconds.
"""

from decimal import Decimal
from enum import Enum
from typing import NamedTuple

TIMEOUT = 10  # Seconds. A guest is waiting for most of these calls.


class ProviderUnavailable(Exception):
    """No useful answer. Nothing is known, so nothing may change."""


class ProviderRefused(Exception):
    """The provider answered and said no."""


class BadAnswer(Exception):
    """A signature or answer that we cannot trust."""


class Outcome(Enum):
    PAID = 'paid'
    PENDING = 'pending'
    UNCLEAR = 'unclear'
    NOT_FOUND = 'not_found'
    FAILED = 'failed'
    REFUNDED = 'refunded'


class Result(NamedTuple):
    """What the provider says about one payment."""

    outcome: Outcome
    amount: Decimal | None = None
    currency: str = ''
    reference: str = ''
    provider_id: str = ''
    provider_payment_id: str = ''


class Page(NamedTuple):
    """Where the guest pays. With fields, the browser must POST them."""

    url: str
    fields: dict | None = None
    provider_id: str = ''


class RefundState(Enum):
    PENDING = 'pending'
    SUCCEEDED = 'succeeded'
    FAILED = 'failed'


class RefundResult(NamedTuple):
    state: RefundState
    provider_refund_id: str


class Provider:
    name = ''
    currencies = ()
    can_refund = False
    can_close = False

    def is_ready(self):
        """Are its keys set?"""
        raise NotImplementedError

    def open_page(self, payment):
        """Return the Page. The same payment never makes a second one."""
        raise NotImplementedError

    def close_page(self, payment):
        """Stop the guest from paying there. It proves nothing: check next."""
        raise NotImplementedError

    def check(self, payment, provider_id=''):
        raise NotImplementedError

    def refund(self, refund):
        raise NotImplementedError

    def find_refund(self, refund):
        """Return what the provider knows about this refund, or None."""
        raise NotImplementedError
