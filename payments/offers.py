"""The guest paid too late, and may choose another table or their money.

The link in the email is signed, like the one that opens a booking.
"""

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from bookings.availability import is_suitable
from bookings.changes import SYSTEM, BookingConflict
from bookings.models import Booking
from bookings.services import (
    TableTaken,
    lock_and_read,
    table_taken_answer,
)

from . import emails
from .changes import record
from .models import Payment, TableOffer
from .refunds import Reason, create_refund
from .results import confirm, tables_to_offer

Status = TableOffer.Status


def signer():
    return signing.Signer(sep='.', salt='payments.offer')


def make_offer_link(payment):
    token = signer().sign(str(payment.reference))
    return f'{settings.FRONTEND_URL}/payments/offer/{token}'


def find_offer(token):
    try:
        reference = signer().unsign(token)
    except signing.BadSignature:
        reference = None
    offer = (
        TableOffer.objects.filter(payment__reference=reference)
        .select_related(
            'payment__booking__restaurant', 'payment__booking__table__zone'
        )
        .first()
        if reference
        else None
    )
    if offer is None:
        raise NotFound('No such offer.')
    return offer


def is_open(offer):
    return offer.status == Status.OPEN and offer.expires_at > timezone.now()


def lock_offer(offer, also_lock=()):
    """Lock the table, booking, payment and offer, always in this order."""
    booking = lock_and_read(
        Booking.objects.filter(pk=offer.payment.booking_id),
        also_lock=also_lock,
    )
    payment = Payment.objects.select_for_update().get(pk=offer.payment_id)
    payment.booking = booking
    offer = TableOffer.objects.select_for_update().get(pk=offer.pk)
    offer.payment = payment
    return offer


def set_status(offer, status, actor):
    offer.status = status
    offer.save(update_fields=['status'])
    record(offer.payment, actor, f'offer_{status}')


def closed_answer():
    return BookingConflict('This offer is closed.', 'offer_closed')


def accept_offer(offer, table_id, actor):
    booking = offer.payment.booking
    restaurant = booking.restaurant
    table = (
        restaurant.tables.select_related('zone').filter(pk=table_id).first()
    )
    if table is None or not is_suitable(table, booking.party_size):
        raise ValidationError({'table': ['Choose one of the offered tables.']})
    try:
        with transaction.atomic():
            offer = lock_offer(offer, also_lock=[table.pk])
            if (
                offer.status == Status.ACCEPTED
                and offer.payment.booking.table_id == table.pk
            ):
                return offer  # The same request again.
            if not is_open(offer):
                raise closed_answer()
            confirm(offer.payment, table, actor)
            set_status(offer, Status.ACCEPTED, actor)
            return offer
    except TableTaken:
        tables = tables_to_offer(booking)
    if not tables:
        close_offer(offer, Status.EXPIRED, Reason.TOO_LATE, SYSTEM)
        raise BookingConflict(
            'No table is left at this time. You get all your money back.',
            'no_tables_left',
        )
    raise table_taken_answer(
        'This table has just been taken. Please choose another one.',
        tables,
        restaurant,
    )


@transaction.atomic
def close_offer(offer, status, reason, actor):
    """End the offer with a full refund. Repeating this changes nothing."""
    offer = lock_offer(offer)
    if offer.status == status:
        return offer
    if offer.status != Status.OPEN:
        raise closed_answer()
    set_status(offer, status, actor)
    create_refund(offer.payment, offer.payment.amount, reason, actor)
    emails.send_after_commit(offer.payment, emails.OFFER_CLOSED)
    return offer


def decline_offer(offer, actor):
    return close_offer(offer, Status.DECLINED, Reason.DECLINED, actor)


def end_unanswered_offer(offer):
    return close_offer(offer, Status.EXPIRED, Reason.NO_ANSWER, SYSTEM)
