"""Which tables are free: neither booked in PostgreSQL nor held in Redis.

These answers can be old a moment later, so services.py checks again.
"""

from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from django.db.models import Q
from django.utils import timezone

from . import holds
from .models import Booking

AVAILABLE = 'available'
HELD = 'held'
BOOKED = 'booked'
UNSUITABLE = 'unsuitable'

# Sent instead of a table id: the smallest suitable free table.
ANY_TABLE = 'any'

MAX_ALTERNATIVES = 3


def active_bookings(bookings):
    """Leave out bookings that do not keep their table.

    A hold stops counting at its deadline, even while its row still says
    "held" because nothing has cleaned it up yet.
    """
    return bookings.filter(status__in=Booking.BLOCKING).exclude(
        Q(status__in=Booking.TEMPORARY, hold_expires_at__lte=timezone.now())
    )


def overlapping(bookings, start, end):
    return bookings.filter(starts_at__lt=end, blocked_until__gt=start)


def is_suitable(table, party_size):
    return table.min_guests <= party_size <= table.max_guests


def table_deposit(table, restaurant):
    if table.deposit is None:
        return restaurant.default_deposit
    return table.deposit


def load_tables(restaurant):
    # get_bookable has loaded them already, mostly from the cache.
    loaded = getattr(restaurant, 'loaded_tables', None)
    if loaded is not None:
        return loaded
    return list(restaurant.tables.select_related('zone'))


class Busy(NamedTuple):
    """A table that is not free for some time."""

    restaurant_id: int
    table_id: UUID
    starts_at: datetime
    blocked_until: datetime
    state: str
    reference: str

    def overlaps(self, slot):
        return (
            self.starts_at < slot.blocked_until
            and self.blocked_until > slot.starts_at
        )


def held_or_none(restaurant_ids):
    """The holds, or None without Redis, for what must work without it."""
    try:
        return holds.active(restaurant_ids)
    except holds.HoldsUnavailable:
        return None  # The error is in the log already.


def load_busy(restaurant_ids, start, end, held):
    """Everything that keeps a table in this time, in one query.

    "held" comes from holds.active, which must be called before this.
    """
    busy = [
        Busy(
            entry['restaurant'],
            UUID(entry['table']),
            holds.from_ms(entry['starts']),
            holds.from_ms(entry['blocked']),
            HELD,
            entry['reference'],
        )
        for entry in held or ()
    ]
    bookings = overlapping(
        active_bookings(Booking.objects.filter(restaurant__in=restaurant_ids)),
        start,
        end,
    )
    for *values, status, reference in bookings.values_list(
        'restaurant_id',
        'table_id',
        'starts_at',
        'blocked_until',
        'status',
        'reference',
    ):
        state = HELD if status in Booking.TEMPORARY else BOOKED
        busy.append(Busy(*values, state, reference))
    return busy


def load_day(restaurant, slots):
    """What keeps a table during these slots. Without Redis this is a 503."""
    if not slots:
        return []
    held = holds.active([restaurant.pk])
    return load_busy(
        [restaurant.pk],
        slots[0].starts_at,
        max(slot.blocked_until for slot in slots),
        held,
    )


def day_availability(slots, party_size, tables, busy):
    """Return pairs of a slot and whether it has a free, suitable table."""
    tables = [table for table in tables if is_suitable(table, party_size)]
    answer = []
    for slot in slots:
        taken = {one.table_id for one in busy if one.overlaps(slot)}
        free = any(table.pk not in taken for table in tables)
        answer.append((slot, free))
    return answer


def table_states(slot, party_size, tables, busy, ignore=''):
    """Return pairs of a table and its state. It never says who has it."""
    taken = {}
    for one in busy:
        if one.reference == ignore or not one.overlaps(slot):
            continue
        if taken.get(one.table_id) != BOOKED:
            taken[one.table_id] = one.state

    return [
        (
            table,
            taken.get(table.pk, AVAILABLE)
            if is_suitable(table, party_size)
            else UNSUITABLE,
        )
        for table in tables
    ]


def free_tables(restaurant, slot, party_size, *, held, ignore=''):
    """Free, suitable tables, the smallest first.

    "ignore" is the reference of a booking that does not count.
    """
    busy = load_busy([restaurant.pk], slot.starts_at, slot.blocked_until, held)
    states = table_states(
        slot, party_size, load_tables(restaurant), busy, ignore
    )
    return sorted(
        (table for table, state in states if state == AVAILABLE),
        key=lambda table: (table.max_guests, table.number),
    )


def similar_tables(
    wanted, restaurant, slot, party_size, *, held, ignore=''
):
    """Up to three free tables, those most like the wanted one first."""

    def difference(table):
        return (
            zone_kind(table) != zone_kind(wanted),
            table.floor_id != wanted.floor_id,
            table.is_premium != wanted.is_premium,
            abs(table.max_guests - wanted.max_guests),
            table.number,
        )

    tables = [
        table
        for table in free_tables(
            restaurant, slot, party_size, held=held, ignore=ignore
        )
        if table.pk != wanted.pk
    ]
    return sorted(tables, key=difference)[:MAX_ALTERNATIVES]


def zone_kind(table):
    return table.zone.kind if table.zone else None
