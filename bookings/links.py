"""Secure links that open one booking without a login.

The token is the booking's reference and a signature made with SECRET_KEY.
Changing any part of it breaks the signature.
"""

from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.utils import timezone

LINK_LIFETIME = timedelta(days=30)  # Counted from the end of the visit.


def signer():
    # The salt stops tokens signed for another purpose from working here.
    return signing.Signer(sep='.', salt='bookings.link')


def make_token(booking):
    return signer().sign(booking.reference)


def make_link(booking):
    return f'{settings.FRONTEND_URL}/bookings/link/{make_token(booking)}'


def linked_bookings(bookings, token):
    """Only the booking that this token was made for, or nothing."""
    try:
        reference = signer().unsign(token)
    except signing.BadSignature:
        return bookings.none()
    return bookings.filter(
        reference=reference, ends_at__gt=timezone.now() - LINK_LIFETIME
    )
