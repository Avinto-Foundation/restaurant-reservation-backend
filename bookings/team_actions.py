"""What managers and staff do, always inside their own restaurant."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from payments.refunds import Reason, refund_booking

from . import emails, holds
from .availability import (
    active_bookings,
    held_or_none,
    load_tables,
    overlapping,
)
from .changes import (
    BookingConflict,
    change,
    check_status_change,
    check_version,
    record,
)
from .guest_actions import shown_bookings
from .models import Booking
from .refunds import paid_deposit
from .schedule import dining_minutes
from .serializers import local
from .services import (
    TableTaken,
    expire_late,
    lock_and_read,
    lock_tables,
    save_with_reference,
)

Status = Booking.Status
Kind = Booking.Kind

NO_SHOW_GRACE = timedelta(minutes=15)
RESERVED_SOON = timedelta(minutes=60)

FREE = 'free'
RESERVED = 'reserved_soon'
SEATED = 'seated'
BLOCKED = 'blocked'


# Looking


def on_day(bookings, restaurant, date):
    """Bookings that start on this date, on the restaurant's clock."""
    zone = ZoneInfo(restaurant.timezone)
    start = datetime.combine(date, time(), tzinfo=zone)
    end = datetime.combine(date + timedelta(days=1), time(), tzinfo=zone)
    return (
        bookings.filter(starts_at__gte=start, starts_at__lt=end)
        .select_related('restaurant', 'table')
        .order_by('starts_at', 'table__number')
    )


def day_bookings(restaurant, date):
    return on_day(shown_bookings(restaurant.bookings.all()), restaurant, date)


def day_blocks(restaurant, date):
    blocks = restaurant.bookings.filter(status=Status.BLOCKED)
    return on_day(blocks, restaurant, date)


def floor_state(restaurant):
    """Each table with its state now and the booking or block behind it.

    Also says whether the holds are known. Without Redis they are not.
    """
    held = held_or_none([restaurant.pk])  # Before the bookings.
    now = timezone.now()
    tables = load_tables(restaurant)
    # A group that stays too long is still seated after its time.
    current = (
        active_bookings(restaurant.bookings)
        .filter(
            Q(status=Status.SEATED)
            | Q(
                starts_at__lte=now + timedelta(hours=24),
                blocked_until__gt=now,
            )
        )
        .select_related('restaurant', 'table')
        .order_by('starts_at')
    )
    current = [*current, *upcoming_holds(held or (), tables, current, now)]
    current.sort(key=lambda booking: booking.starts_at)
    by_table = {}
    for booking in current:
        by_table.setdefault(booking.table_id, []).append(booking)
    states = [
        (table, *table_state(by_table.get(table.pk, []), now))
        for table in tables
    ]
    return states, held is not None


def upcoming_holds(held, tables, bookings, now):
    """The holds of the next 24 hours, for the floor view."""
    by_id = {str(table.pk): table for table in tables}
    saved = {booking.reference for booking in bookings}
    found = [
        holds.to_booking(entry, by_id[entry['table']])
        for entry in held
        if entry['state'] == holds.HELD
        and entry['table'] in by_id
        and entry['reference'] not in saved
    ]
    return [
        hold
        for hold in found
        if hold.starts_at <= now + timedelta(hours=24)
        and hold.blocked_until > now
    ]


def table_state(bookings, now):
    """Return the state, the booking behind it, and the next start."""
    for booking in bookings:
        if booking.status == Status.SEATED:
            return SEATED, booking, None
    for booking in bookings:
        if booking.status == Status.BLOCKED and booking.starts_at <= now:
            return BLOCKED, booking, None
    for booking in bookings:
        if (
            booking.status != Status.BLOCKED
            and booking.starts_at <= now + RESERVED_SOON
        ):
            return RESERVED, booking, booking.starts_at
    return FREE, None, bookings[0].starts_at if bookings else None


# Changing a booking


def check_not_in_use(table, now, ignore=None):
    """Is somebody sitting here, also after their time, or is it blocked?"""
    busy = table.bookings.filter(
        Q(status=Status.SEATED)
        | Q(
            status=Status.BLOCKED, starts_at__lte=now, blocked_until__gt=now
        )
    ).exclude(pk=ignore)
    if busy.exists():
        raise BookingConflict(
            f'Table {table.number} is in use or blocked.', 'table_in_use'
        )


@transaction.atomic
def seat(bookings, actor, version):
    booking = lock_and_read(bookings)
    check_version(booking, version, actor)
    check_status_change(booking, Status.SEATED, actor)
    now = timezone.now()
    if now < booking.starts_at - RESERVED_SOON:
        raise BookingConflict(
            'Guests can be seated from 60 minutes before their time.',
            'too_early',
        )
    if now >= booking.ends_at:
        raise BookingConflict('The time of this booking is over.', 'too_late')
    check_not_in_use(booking.table, now, ignore=booking.pk)
    return change(booking, actor, 'seated', status=Status.SEATED)


@transaction.atomic
def complete(bookings, actor, version):
    booking = lock_and_read(bookings)
    check_version(booking, version, actor)
    return change(booking, actor, 'completed', status=Status.COMPLETED)


@transaction.atomic
def no_show(bookings, actor, version):
    booking = lock_and_read(bookings)
    check_version(booking, version, actor)
    check_status_change(booking, Status.NO_SHOW, actor)
    if timezone.now() < booking.starts_at + NO_SHOW_GRACE:
        raise BookingConflict(
            'Wait until 15 minutes after the start.', 'too_early'
        )
    return change(booking, actor, 'no_show', status=Status.NO_SHOW)


@transaction.atomic
def cancel(bookings, actor, version, reason):
    """The restaurant cancels, so the guest gets back all they paid."""
    booking = lock_and_read(bookings)
    check_version(booking, version, actor)
    refund = paid_deposit(booking)
    change(
        booking,
        actor,
        'cancelled_by_restaurant',
        status=Status.CANCELLED,
        refund_due=refund,
        cancel_reason=reason,
    )
    refund_booking(booking, refund, Reason.RESTAURANT_CANCELLED, actor)
    emails.send_after_commit(booking, emails.CANCELLED)
    return booking


# Walk-ins and blocks


def find_table(restaurant, table_id):
    if not restaurant.layout_published_at:
        # A draft can still lose tables, but not tables with bookings.
        raise BookingConflict(
            'Publish the layout first.', 'layout_not_published'
        )
    table = restaurant.tables.filter(pk=table_id).first()
    if table is None:
        raise ValidationError({'table': ['Your restaurant has no such table.']})
    return table


def check_time_free(table, start, end, held_from):
    """Refuse when a booking, hold or block is in the way."""
    starts = list(
        overlapping(active_bookings(table.bookings), start, end).values_list(
            'starts_at', flat=True
        )
    )
    if held_from:
        starts.append(held_from)
    if starts:
        raise table_taken(table, min(starts))


def table_taken(table, taken_from=None):
    return BookingConflict(
        f'Table {table.number} is not free for all of this time.',
        'table_taken',
        taken_from=(
            local(taken_from, table.restaurant) if taken_from else None
        ),
    )


def save_new(booking, actor, action):
    try:
        save_with_reference(booking)
    except TableTaken:
        raise table_taken(booking.table)
    record(booking, actor, action)
    return booking


@transaction.atomic
def add_walk_in(
    restaurant, actor, *, table, party_size, minutes=None, **contact
):
    """Seat people without a booking, starting now."""
    table = find_table(restaurant, table)
    if party_size > table.max_guests:
        raise ValidationError(
            {'party_size': [f'This table is for up to {table.max_guests}.']}
        )
    lock_tables([table.pk])
    expire_late(table.bookings.all())
    now = timezone.now()
    check_not_in_use(table, now)
    minutes = minutes or dining_minutes(restaurant, party_size)
    end = now + timedelta(minutes=minutes)
    blocked_until = end + timedelta(minutes=restaurant.turnover_minutes)
    booking = Booking(
        kind=Kind.WALK_IN,
        status=Status.SEATED,
        table=table,
        restaurant=restaurant,
        party_size=party_size,
        starts_at=now,
        ends_at=end,
        blocked_until=blocked_until,
        created_at=now,
        **contact,
    )
    with holds.claim(table, now, blocked_until) as held_from:
        check_time_free(table, now, blocked_until, held_from)
        return save_new(booking, actor, 'walk_in')


@transaction.atomic
def block_table(restaurant, actor, *, table, ends_at, starts_at=None, reason=''):
    table = find_table(restaurant, table)
    lock_tables([table.pk])
    expire_late(table.bookings.all())
    now = timezone.now()
    # "Now" on the frontend is already a moment ago here.
    start = max(starts_at or now, now)
    if ends_at <= start:
        raise ValidationError(
            {'ends_at': ['This must be in the future and after the start.']}
        )
    if start == now:
        check_not_in_use(table, now)
    booking = Booking(
        kind=Kind.BLOCK,
        status=Status.BLOCKED,
        table=table,
        restaurant=restaurant,
        party_size=0,
        starts_at=start,
        ends_at=ends_at,
        blocked_until=ends_at,
        created_at=now,
        notes=reason,
    )
    with holds.claim(table, start, ends_at) as held_from:
        check_time_free(table, start, ends_at, held_from)
        return save_new(booking, actor, 'blocked')


@transaction.atomic
def unblock(blocks, actor, version):
    block = lock_and_read(blocks)
    check_version(block, version, actor)
    return change(block, actor, 'unblocked', status=Status.RELEASED)
