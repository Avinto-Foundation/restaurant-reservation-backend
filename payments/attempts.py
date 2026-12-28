"""Starting a payment."""

import logging

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from bookings.changes import SYSTEM, Actor, ActorKind, BookingConflict, change
from bookings.models import Booking
from bookings.services import check_not_expired, lock_and_read

from .changes import record, set_payment_status
from .errors import provider_unavailable
from .models import Payment
from .providers import get_provider, providers_for
from .providers.base import (
    Outcome,
    Page,
    ProviderRefused,
    ProviderUnavailable,
    Result,
)
from .results import check_payment, lock_payment, save_result

logger = logging.getLogger(__name__)

BookingStatus = Booking.Status
Status = Payment.Status


def check_can_pay(booking):
    check_not_expired(booking)
    if booking.status == BookingStatus.CONFIRMED and booking.deposit > 0:
        raise BookingConflict(
            'This booking is already paid.', 'already_paid'
        )
    if booking.status not in (
        BookingStatus.PENDING_PAYMENT,
        BookingStatus.PAYMENT_FAILED,
    ):
        raise BookingConflict(
            f'This booking cannot be paid. Its status is {booking.status}.',
            'not_payable',
        )


def start_payment(bookings, user, provider, new_attempt=False):
    """Return the payment and the page where the guest pays.

    Repeating this gives the same page. new_attempt, or another provider,
    makes a new attempt; the old one is still checked.
    """
    tried = set()
    for _ in range(3):
        payment, to_close = prepare(
            bookings, user, provider, new_attempt, tried
        )
        if payment:
            return open_page(payment)
        close_and_check(to_close)
        tried.add(to_close.pk)
    raise replaced()  # Other requests keep starting new attempts.


@transaction.atomic
def prepare(bookings, user, name, new_attempt, tried_to_close=()):
    """Return the attempt to open, or an older one that must close first."""
    booking = lock_and_read(bookings)
    check_can_pay(booking)
    if name not in [found.name for found in providers_for(booking.currency)]:
        raise ValidationError(
            {'provider': ['This booking cannot be paid this way.']}
        )

    current = booking.payments.select_for_update().filter(is_current=True)
    current = current.first()
    if current and current.status in Payment.OPEN:
        if current.pk in tried_to_close:
            pass  # Tried already. Now replace it, whatever came out.
        elif current.provider == name and not new_attempt:
            return current, None
        elif get_provider(current.provider).can_close and current.provider_id:
            return None, current

    actor = Actor(ActorKind.GUEST, user)
    if current:
        current.is_current = False
        current.save(update_fields=['is_current'])
    payment = Payment.objects.create(
        booking=booking,
        provider=name,
        amount=booking.deposit,
        currency=booking.currency,
        created_at=timezone.now(),
    )
    record(
        payment,
        actor,
        'payment_created',
        provider=name,
        amount=str(payment.amount),
        currency=payment.currency,
    )
    if booking.status == BookingStatus.PAYMENT_FAILED:
        change(
            booking,
            actor,
            'payment_retried',
            status=BookingStatus.PENDING_PAYMENT,
        )
    return payment, None


def close_and_check(payment):
    """Close a page. The check alone says what became of the payment."""
    try:
        get_provider(payment.provider).close_page(payment)
        check_payment(payment)
    except ProviderUnavailable:
        # check_payments tries again. The guest can go on with another one.
        logger.warning('Payment %s could not be closed yet.', payment.pk)


def should_close(payment):
    """Is this page open for nothing? The booking must be loaded too."""
    booking = payment.booking
    return (
        get_provider(payment.provider).can_close
        and bool(payment.provider_id)
        and (
            not payment.is_current
            or booking.status
            not in (BookingStatus.PENDING_PAYMENT, BookingStatus.PAYMENT_FAILED)
            or booking.hold_expires_at <= timezone.now()
        )
    )


def open_page(payment):
    if payment.page_url:
        return payment, Page(payment.page_url)
    try:
        page = get_provider(payment.provider).open_page(payment)
    except ProviderUnavailable:
        # The other half of a double click may have been faster.
        payment.refresh_from_db()
        if payment.page_url:
            return payment, Page(payment.page_url)
        raise cannot_start()
    except ProviderRefused as error:
        logger.error('Payment %s was refused: %s', payment.pk, error)
        save_result(payment.pk, Result(Outcome.FAILED))
        raise cannot_start()

    with transaction.atomic():
        payment = lock_payment(payment.pk)
        if payment.status == Status.CREATED:
            set_payment_status(
                payment,
                Status.PENDING,
                SYSTEM,
                provider_id=page.provider_id,
                page_url=page.url if page.fields is None else '',
            )
    if not payment.is_current:
        raise replaced()
    return payment, page


def replaced():
    return BookingConflict(
        'You have started another payment meanwhile.', 'payment_replaced'
    )


def cannot_start():
    return provider_unavailable(
        'This payment cannot start now. Please try again or choose another '
        'way to pay.'
    )
