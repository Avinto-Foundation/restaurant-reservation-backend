"""Emails about bookings. A failed email never undoes or blocks anything."""

import logging
from datetime import timedelta
from functools import partial
from zoneinfo import ZoneInfo

from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .links import make_link
from .models import Booking

logger = logging.getLogger(__name__)

CONFIRMED = 'confirmed'
CHANGED = 'changed'
CANCELLED = 'cancelled'
REMINDER = 'reminder'

TITLES = {
    CONFIRMED: 'Your booking is confirmed',
    CHANGED: 'Your booking has changed',
    CANCELLED: 'Your booking is cancelled',
    REMINDER: 'Reminder of your booking',
}
REMIND_BEFORE = timedelta(hours=24)


def write_email(booking, kind):
    restaurant = booking.restaurant
    start = booking.starts_at.astimezone(ZoneInfo(restaurant.timezone))
    lines = [
        f'Hello {booking.contact_name},',
        '',
        f'{TITLES[kind]}.',
        '',
        f'Restaurant: {restaurant.name}',
        f'Reference: {booking.reference}',
        f'Time: {start:%A %d %B %Y, %H:%M} ({restaurant.timezone})',
        f'Guests: {booking.party_size}',
        f'Table: {booking.table.number}',
    ]
    if booking.deposit:
        lines.append(f'Deposit: {booking.currency} {booking.deposit}')
    if kind == CANCELLED:
        if booking.cancel_reason:
            lines.append(f'Reason: {booking.cancel_reason}')
        lines.append(f'Refund due: {booking.currency} {booking.refund_due}')
    elif booking.deposit and booking.max_refund_percent < 100:
        lines.append(
            f'If you cancel, you get back at most '
            f'{booking.max_refund_percent}% of the deposit.'
        )
    lines += [
        '',
        'See your booking:' if kind == CANCELLED else 'See, change or cancel:',
        make_link(booking),
        '',
        'Anyone with this link can open your booking. Keep it private.',
    ]
    # A line break in a subject is refused, so turn it into a space.
    subject = ' '.join(f'{TITLES[kind]} at {restaurant.name}'.split())
    return EmailMessage(subject, '\n'.join(lines), to=[booking.contact_email])


def send(booking_id, kind):
    """Send now and return whether it worked."""
    try:
        booking = Booking.objects.select_related('restaurant', 'table').get(
            pk=booking_id
        )
        write_email(booking, kind).send()
    except Exception as error:
        # Not the error's text: it can contain the guest's address.
        logger.error(
            'The %s email for booking %s failed: %s',
            kind,
            booking_id,
            type(error).__name__,
        )
        return False
    return True


def send_after_commit(booking, kind):
    if booking.contact_email:
        transaction.on_commit(partial(send, booking.pk, kind), robust=True)


def needs_reminder():
    """Confirmed bookings in the next 24 hours without a reminder.

    A booking made less than 24 hours before gets none: its confirmation
    email has just been sent.
    """
    now = timezone.now()
    return Booking.objects.filter(
        kind=Booking.Kind.BOOKING,
        status=Booking.Status.CONFIRMED,
        reminder_sent_at=None,
        starts_at__gt=now,
        starts_at__lte=now + REMIND_BEFORE,
        created_at__lte=F('starts_at') - REMIND_BEFORE,
    ).exclude(contact_email='')


def send_reminders():
    """Return how many reminders were sent and how many failed."""
    sent = failed = 0
    for pk in list(needs_reminder().values_list('pk', flat=True)):
        # Claim it first. If two commands run at once, only one gets it.
        now = timezone.now()
        if not needs_reminder().filter(pk=pk).update(reminder_sent_at=now):
            continue
        if send(pk, REMINDER):
            sent += 1
        else:
            failed += 1  # Give it back, so the next run tries again.
            Booking.objects.filter(pk=pk, reminder_sent_at=now).update(
                reminder_sent_at=None
            )
    return sent, failed
