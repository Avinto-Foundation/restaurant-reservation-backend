"""What a provider's answer does to the payment and its booking.

The webhook, the return page and check_payments all use check_payment. It asks
the provider first, and only then locks rows and saves the result.
"""

from contextlib import nullcontext
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from bookings import emails as booking_emails
from bookings import holds
from bookings.availability import (
    active_bookings,
    held_or_none,
    overlapping,
    similar_tables,
)
from bookings.changes import SYSTEM, change
from bookings.models import Booking
from bookings.schedule import Slot
from bookings.services import (
    TableTaken,
    expire_late,
    is_overlap_error,
    lock_and_read,
)

from . import emails
from .changes import record, set_payment_status
from .models import Payment, TableOffer
from .providers import get_provider
from .providers.base import Outcome, ProviderUnavailable, Result
from .refunds import Reason, create_refund

BookingStatus = Booking.Status
Status = Payment.Status

# How long we ask about an attempt, counted from its start. This does not
# depend on the hold or on newer attempts.
CHECK_TIME = timedelta(minutes=30)
ANSWER_TIME = timedelta(hours=24)


def check_time_is_over(payment):
    return timezone.now() >= payment.created_at + CHECK_TIME


def check_payment(payment, actor=SYSTEM, provider_id=''):
    """Ask the provider and save the answer.

    Raises ProviderUnavailable when there is no answer and still time to ask
    again.
    """
    try:
        result = get_provider(payment.provider).check(payment, provider_id)
    except ProviderUnavailable:
        if payment.status not in Payment.OPEN or not check_time_is_over(
            payment
        ):
            raise
        result = Result(Outcome.UNCLEAR)
    return save_result(payment.pk, result, actor)


def lock_payment(pk):
    """Lock the table, the booking and the payment, always in this order."""
    booking_id = Payment.objects.values_list('booking_id', flat=True).get(pk=pk)
    booking = lock_and_read(Booking.objects.filter(pk=booking_id))
    payment = Payment.objects.select_for_update().get(pk=pk)
    payment.booking = booking
    return payment


def next_status(payment, result):
    """Return the new status and the reason, or None to change nothing."""
    outcome = result.outcome
    if outcome == Outcome.PAID:
        wrong = [
            name
            for name, right in (
                ('amount', payment.amount),
                ('currency', payment.currency),
                ('reference', str(payment.reference)),
            )
            if getattr(result, name) != right
        ]
        if wrong:
            return Status.NEEDS_REVIEW, f'Does not match: {", ".join(wrong)}'
        return Status.PAID, ''
    if outcome == Outcome.REFUNDED:
        return Status.NEEDS_REVIEW, 'Refunded at the provider'
    if outcome == Outcome.FAILED:
        return Status.FAILED, 'Cancelled or expired at the provider'
    if not check_time_is_over(payment):
        return None
    if outcome in (Outcome.PENDING, Outcome.NOT_FOUND):
        return Status.FAILED, 'Not paid in time'
    if payment.status in Payment.OPEN:
        return Status.NEEDS_REVIEW, 'Still unclear when the time was over'
    return None


@transaction.atomic
def save_result(pk, result, actor=SYSTEM):
    """Repeating this, also at the same moment, changes nothing."""
    payment = lock_payment(pk)
    new = next_status(payment, result)
    if payment.status == Status.PAID or not new or new[0] == payment.status:
        return payment
    status, why = new

    known = {
        name: getattr(result, name)
        for name in ('provider_id', 'provider_payment_id')
        if getattr(result, name)
    }
    if payment.status == Status.CREATED and status != Status.FAILED:
        # The result was faster than our own request.
        set_payment_status(payment, Status.PENDING, actor)
    if status == Status.PAID:
        set_payment_status(
            payment, status, actor, why, paid_at=timezone.now(), **known
        )
        use_payment(payment, actor)
    else:
        set_payment_status(payment, status, actor, why, **known)
        if status == Status.FAILED:
            booking_payment_failed(payment)
    return payment


def booking_payment_failed(payment):
    booking = payment.booking
    if (
        booking.status == BookingStatus.PENDING_PAYMENT
        and booking.hold_expires_at > timezone.now()
        and not booking.payments.filter(status__in=Payment.OPEN).exists()
    ):
        change(
            booking,
            SYSTEM,
            'payment_failed',
            status=BookingStatus.PAYMENT_FAILED,
        )
        emails.write_email(payment, emails.Kind.PAYMENT_FAILED)


# A payment has just been verified. Everything is locked.


def use_payment(payment, actor):
    """Confirm the booking, offer other tables, or give the money back."""
    booking = payment.booking
    if booking.payments.filter(counts=True).exists():
        return give_back(payment, Reason.DUPLICATE, emails.Kind.PAID_TWICE)
    if booking.status not in (
        BookingStatus.PENDING_PAYMENT,
        BookingStatus.PAYMENT_FAILED,
        BookingStatus.EXPIRED,
    ):
        return give_back(payment, Reason.TOO_LATE, emails.Kind.PAID_TOO_LATE)

    now = timezone.now()
    in_time = (
        booking.status != BookingStatus.EXPIRED
        and booking.hold_expires_at > now
    )
    if in_time:
        return confirm(payment, booking.table)
    if booking.starts_at > now:
        try:
            return confirm(payment, booking.table)
        except TableTaken:
            pass
        if booking.status != BookingStatus.EXPIRED:
            change(booking, SYSTEM, 'expired', status=BookingStatus.EXPIRED)
        if tables_to_offer(booking):
            return make_offer(payment, now)
    elif booking.status != BookingStatus.EXPIRED:
        change(booking, SYSTEM, 'expired', status=BookingStatus.EXPIRED)
    return give_back(payment, Reason.TOO_LATE, emails.Kind.PAID_TOO_LATE)


def confirm(payment, table, actor=SYSTEM):
    """Confirm the booking at this locked table, or raise TableTaken."""
    booking = payment.booking
    others = table.bookings.exclude(pk=booking.pk)
    expire_late(others)
    # A booking that is still in time keeps its table, so no hold is there.
    in_time = (
        booking.table_id == table.pk
        and booking.status in Booking.TEMPORARY
        and booking.hold_expires_at > timezone.now()
    )
    claim = (
        nullcontext()
        if in_time
        else holds.claim(
            table,
            booking.starts_at,
            booking.blocked_until,
            ignore=booking.reference,
        )
    )
    try:
        with claim as held_from, transaction.atomic():
            if held_from or overlapping(
                active_bookings(others),
                booking.starts_at,
                booking.blocked_until,
            ).exists():
                raise TableTaken
            change(
                booking,
                actor,
                'payment_verified',
                table=table,
                status=BookingStatus.CONFIRMED,
                hold_expires_at=None,
            )
            payment.counts = True
            payment.save(update_fields=['counts'])
    except IntegrityError as error:
        if not is_overlap_error(error):
            raise
        booking.refresh_from_db()
        payment.counts = False
        raise TableTaken from error
    booking_emails.write_email(booking, booking_emails.Kind.CONFIRMED)


def tables_to_offer(booking):
    slot = Slot(booking.starts_at, booking.ends_at, booking.blocked_until)
    return similar_tables(
        booking.table,
        booking.restaurant,
        slot,
        booking.party_size,
        held=held_or_none([booking.restaurant_id]),
        ignore=booking.reference,
    )


def make_offer(payment, now):
    booking = payment.booking
    payment.counts = True
    payment.save(update_fields=['counts'])
    offer = TableOffer.objects.create(
        payment=payment,
        expires_at=min(now + ANSWER_TIME, booking.starts_at),
        created_at=now,
    )
    record(
        payment,
        SYSTEM,
        'tables_offered',
        expires_at=offer.expires_at.isoformat(),
    )
    emails.write_email(payment, emails.Kind.CHOOSE_TABLE)


def give_back(payment, reason, email):
    create_refund(payment, payment.amount, reason, SYSTEM)
    emails.write_email(payment, email)
