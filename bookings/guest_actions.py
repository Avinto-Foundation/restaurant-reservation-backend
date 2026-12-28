"""What guests do with a booking they have made.

Each function gets the bookings this person may open: their own ones, or only
the one that a secure link was made for.
"""

from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from payments.refunds import Reason, refund_booking

from . import emails, holds
from .availability import (
    ANY_TABLE,
    active_bookings,
    free_tables,
    held_or_none,
    is_suitable,
    overlapping,
    similar_tables,
)
from .changes import BookingConflict, change, check_status_change, check_version
from .models import Booking
from .refunds import paid_deposit, refund_amount, refund_percent
from .schedule import Slot, find_slot
from .services import (
    TableTaken,
    expire_late,
    is_overlap_error,
    lock_and_read,
    table_taken_answer,
)

Status = Booking.Status

# Holds are not bookings yet, and blocks are not bookings at all.
SHOWN = [
    Status.PENDING_PAYMENT,
    Status.PAYMENT_FAILED,
    Status.CONFIRMED,
    Status.SEATED,
    Status.COMPLETED,
    Status.CANCELLED,
    Status.NO_SHOW,
]


def shown_bookings(bookings):
    """Leave out holds, blocks and payments that came too late."""
    return bookings.filter(status__in=SHOWN).exclude(
        Q(status__in=Booking.TEMPORARY, hold_expires_at__lte=timezone.now())
    )


def find_booking(bookings):
    booking = bookings.select_related('restaurant', 'table__zone').first()
    if booking is None:
        raise NotFound('No such booking.')
    return booking


def check_not_started(booking):
    if booking.starts_at <= timezone.now():
        raise BookingConflict(
            'This booking has already started. Please ask the restaurant.',
            'already_started',
        )


# Cancelling


def cancel_terms(booking, actor):
    """What the guest gets back when they cancel now."""
    check_status_change(booking, Status.CANCELLED, actor)
    check_not_started(booking)
    percent = refund_percent(booking, timezone.now())
    return {
        'version': booking.version,
        'deposit_paid': str(paid_deposit(booking)),
        'refund_percent': percent,
        'refund_amount': str(refund_amount(booking, percent)),
        'max_refund_percent': booking.max_refund_percent,
    }


@transaction.atomic
def cancel_booking(bookings, actor, version, expected_refund):
    booking = lock_and_read(bookings)
    check_version(booking, version, actor)
    terms = cancel_terms(booking, actor)
    refund = refund_amount(booking, terms['refund_percent'])
    if refund != expected_refund:
        raise BookingConflict(
            'The refund is not the same any more. Please check it again.',
            'refund_changed',
            preview=terms,
        )
    change(
        booking,
        actor,
        'cancelled',
        status=Status.CANCELLED,
        refund_due=refund,
    )
    refund_booking(booking, refund, Reason.GUEST_CANCELLED, actor)
    emails.send_after_commit(booking, emails.CANCELLED)
    return booking


# Changing


def check_can_change(booking):
    if booking.status != Status.CONFIRMED:
        raise BookingConflict(
            f'Only a confirmed booking can change. This one is '
            f'{booking.status}.',
            'not_confirmed',
        )
    check_not_started(booking)


def new_place(booking, wanted):
    """Return the table, slot and party size after the wanted change.

    What the guest did not send stays as it is. The answer can be old a
    moment later, so change_booking checks again after locking.
    """
    restaurant = booking.restaurant
    start = booking.starts_at.astimezone(ZoneInfo(restaurant.timezone))
    old = (start.date(), start.time(), booking.party_size)
    new = (
        wanted.get('date', old[0]),
        wanted.get('time', old[1]),
        wanted.get('party_size', old[2]),
    )
    party_size = new[2]
    if new == old:
        # Another table only. Keep the times, even with new opening hours.
        slot = Slot(booking.starts_at, booking.ends_at, booking.blocked_until)
    else:
        slot = find_slot(restaurant, *new)
        if slot is None:
            raise ValidationError(
                {'time': ['This time cannot be booked. Choose another one.']}
            )

    choice = wanted.get('table', booking.table_id)
    if choice == ANY_TABLE:
        tables = free_tables(
            restaurant,
            slot,
            party_size,
            held=held_or_none([restaurant.pk]),
            # Its old place does not stand in its own way.
            ignore=booking.reference,
        )
        if not tables:
            raise table_taken_answer(
                'No suitable table is free at this time.', [], restaurant
            )
        table = tables[0]
    else:
        table = (
            restaurant.tables.select_related('zone').filter(pk=choice).first()
        )
        if table is None:
            raise ValidationError(
                {'table': ['This restaurant has no such table.']}
            )
        if not is_suitable(table, party_size):
            raise ValidationError(
                {
                    'party_size': [
                        f'Table {table.number} is for {table.min_guests} to '
                        f'{table.max_guests} guests. Choose another table.'
                    ]
                }
            )
    if new == old and table.pk == booking.table_id:
        raise ValidationError('This changes nothing.')
    return table, slot, party_size


def check_free(booking, table, slot, held):
    """Raise TableTaken for a hold or another booking in this slot."""
    if held:
        raise TableTaken
    others = active_bookings(table.bookings).exclude(pk=booking.pk)
    if overlapping(others, slot.starts_at, slot.blocked_until).exists():
        raise TableTaken


def is_held(table, slot, held):
    return any(
        entry['table'] == str(table.pk)
        and holds.from_ms(entry['starts']) < slot.blocked_until
        and holds.from_ms(entry['blocked']) > slot.starts_at
        for entry in held
    )


def taken_answer(booking, table, slot, party_size):
    return table_taken_answer(
        'This table is taken. Your booking has not changed.',
        similar_tables(
            table,
            booking.restaurant,
            slot,
            party_size,
            held=held_or_none([booking.restaurant_id]),
            ignore=booking.reference,
        ),
        booking.restaurant,
    )


def preview_change(bookings, wanted):
    """What a change would do. It saves nothing and keeps no table."""
    booking = find_booking(bookings)
    check_can_change(booking)
    table, slot, party_size = new_place(booking, wanted)
    held = held_or_none([booking.restaurant_id]) or ()
    try:
        check_free(booking, table, slot, is_held(table, slot, held))
    except TableTaken:
        raise taken_answer(booking, table, slot, party_size)
    return booking, table, slot, party_size, change_terms(booking)


def change_terms(booking):
    percent = refund_percent(booking, timezone.now())
    if percent == 100:
        message = 'This change does not lower your refund.'
    elif percent:
        message = (
            f'If you make this change and cancel later, you get back at most '
            f'{percent}% of your deposit.'
        )
    else:
        message = (
            'If you make this change and cancel later, you get no refund.'
        )
    return {
        'version': booking.version,
        'max_refund_percent': percent,
        'refund_message': message,
    }


def change_booking(bookings, actor, version, expected_percent, wanted):
    """Move the booking to its new place, or leave it exactly as it was.

    One UPDATE takes the new place and gives up the old one, so there is no
    moment without a table. The deposit stays the same.
    """
    booking = find_booking(bookings)
    check_version(booking, version, actor)
    check_can_change(booking)
    table, slot, party_size = new_place(booking, wanted)
    try:
        return move_booking(
            bookings,
            actor,
            version,
            expected_percent,
            table,
            slot,
            party_size,
        )
    except TableTaken:
        raise taken_answer(booking, table, slot, party_size)


@transaction.atomic
def move_booking(
    bookings, actor, version, expected_percent, table, slot, party_size
):
    booking = lock_and_read(bookings, also_lock=[table.pk])
    # The same version means that the plan above was made from this data.
    check_version(booking, version, actor)
    check_can_change(booking)

    terms = change_terms(booking)
    if terms['max_refund_percent'] != expected_percent:
        raise BookingConflict(
            'The refund rule is not the same any more. Please check it again.',
            'refund_changed',
            preview=terms,
        )

    expire_late(table.bookings.all())
    fields = {
        'table': table,
        'party_size': party_size,
        'starts_at': slot.starts_at,
        'ends_at': slot.ends_at,
        'blocked_until': slot.blocked_until,
        'max_refund_percent': expected_percent,
    }
    if slot.starts_at != booking.starts_at:
        fields['reminder_sent_at'] = None  # The new time gets its own.
    try:
        with holds.claim(
            table,
            slot.starts_at,
            slot.blocked_until,
            ignore=booking.reference,
        ) as held_from:
            check_free(booking, table, slot, held_from)
            change(booking, actor, 'changed', **fields)
    except IntegrityError as error:
        if is_overlap_error(error):
            raise TableTaken from error
        raise
    emails.send_after_commit(booking, emails.CHANGED)
    return booking
