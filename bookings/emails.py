"""What the emails about bookings say. mails/ saves and sends them."""

from datetime import timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from mails.models import OutgoingEmail
from mails.outbox import save_email

from .models import Booking

Kind = OutgoingEmail.Kind

TITLES = {
    Kind.CONFIRMED: 'Your booking is confirmed',
    Kind.CHANGED: 'Your booking has changed',
    Kind.CANCELLED: 'Your booking is cancelled',
    Kind.REMINDER: 'Reminder of your booking',
}
REMIND_BEFORE = timedelta(hours=24)


def local_time(value, restaurant):
    """The time on the restaurant's clock, for people to read."""
    here = value.astimezone(ZoneInfo(restaurant.timezone))
    return f'{here:%A %d %B %Y, %H:%M} ({restaurant.timezone})'


def booking_rows(booking):
    """What every email says about its booking."""
    restaurant = booking.restaurant
    return [
        ('Restaurant', restaurant.name),
        ('Reference', booking.reference),
        ('Time', local_time(booking.starts_at, restaurant)),
        ('Guests', booking.party_size),
        ('Table', booking.table.number),
    ]


def write_email(booking, kind):
    """Save this email. Use inside the transaction of the change."""
    rows, after = booking_rows(booking), []
    if booking.deposit:
        rows.append(('Deposit', f'{booking.currency} {booking.deposit}'))
    if kind == Kind.CANCELLED:
        if booking.cancel_reason:
            rows.append(('Reason', booking.cancel_reason))
        rows.append(('Refund due', f'{booking.currency} {booking.refund_due}'))
        if booking.refund_due:
            after.append('We tell you again when the refund has been sent.')
    elif booking.deposit and booking.max_refund_percent < 100:
        after.append(
            f'If you cancel, you get back at most '
            f'{booking.max_refund_percent}% of the deposit.'
        )
    save_email(
        kind,
        # A new start gets a new reminder, and each version its own email.
        reminder_key(booking)
        if kind == Kind.REMINDER
        else f'{booking.reference}:{booking.version}',
        booking,
        title=TITLES[kind],
        subject=f'{TITLES[kind]} at {booking.restaurant.name}',
        rows=rows,
        after=after,
        link='booking',
        button=(
            'See your booking'
            if kind == Kind.CANCELLED
            else 'See, change or cancel'
        ),
    )


def reminder_key(booking):
    return f'{booking.reference}:{int(booking.starts_at.timestamp())}'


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


def save_reminders():
    """Save every reminder that is due, and return how many."""
    return sum(
        save_reminder(pk)
        for pk in list(needs_reminder().values_list('pk', flat=True))
    )


@transaction.atomic
def save_reminder(pk):
    # Of two runs at once, only one gets the row. The mark and the email are
    # saved together, so no reminder is lost in between.
    now = timezone.now()
    if not needs_reminder().filter(pk=pk).update(reminder_sent_at=now):
        return False
    booking = Booking.objects.select_related('restaurant', 'table').get(pk=pk)
    write_email(booking, Kind.REMINDER)
    return True
