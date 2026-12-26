"""How much of the deposit a guest gets back."""

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from .models import Booking

CENT = Decimal('0.01')


def refund_percent(booking, now):
    """Full above the first limit, half down to and including the second.

    Never more than max_refund_percent, which earlier changes have lowered.
    """
    left = booking.starts_at - now
    if left > timedelta(hours=booking.full_refund_hours):
        percent = 100
    elif left >= timedelta(hours=booking.half_refund_hours):
        percent = 50
    else:
        percent = 0
    return min(percent, booking.max_refund_percent)


def paid_deposit(booking):
    """A booking is confirmed only after its deposit has been paid."""
    if booking.status == Booking.Status.CONFIRMED:
        return booking.deposit
    return Decimal('0')


def refund_amount(booking, percent):
    amount = paid_deposit(booking) * percent / 100
    return amount.quantize(CENT, ROUND_HALF_UP)
