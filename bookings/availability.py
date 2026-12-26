"""Which tables are free. These answers can be old a moment later, so
services.py checks again after locking the table."""

from django.db.models import Q
from django.utils import timezone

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
    return list(restaurant.tables.select_related('zone'))


def slot_has_table(slot, tables, bookings):
    """Is one of these tables free? Works in memory, for a whole day."""
    busy = {
        booking.table_id
        for booking in bookings
        if booking.starts_at < slot.blocked_until
        and booking.blocked_until > slot.starts_at
    }
    return any(table.pk not in busy for table in tables)


def day_availability(
    restaurant, slots, party_size, *, tables=None, bookings=None
):
    """Return pairs of a slot and whether it has a free, suitable table.

    The search sends the restaurant's tables and active bookings, because it
    loads those of many restaurants together. Otherwise they are loaded here.
    """
    if not slots:
        return []
    if tables is None:
        tables = load_tables(restaurant)
    if bookings is None:
        bookings = list(
            overlapping(
                active_bookings(restaurant.bookings),
                slots[0].starts_at,
                max(slot.blocked_until for slot in slots),
            )
        )
    tables = [table for table in tables if is_suitable(table, party_size)]
    return [(slot, slot_has_table(slot, tables, bookings)) for slot in slots]


def table_states(restaurant, slot, party_size, ignore=()):
    """Return pairs of a table and its state. It never says who has it."""
    bookings = overlapping(
        active_bookings(restaurant.bookings), slot.starts_at, slot.blocked_until
    ).exclude(pk__in=ignore)
    taken = {}
    for table_id, status in bookings.values_list('table_id', 'status'):
        if status in Booking.TEMPORARY:
            taken.setdefault(table_id, HELD)
        else:
            taken[table_id] = BOOKED

    return [
        (
            table,
            taken.get(table.pk, AVAILABLE)
            if is_suitable(table, party_size)
            else UNSUITABLE,
        )
        for table in load_tables(restaurant)
    ]


def free_tables(restaurant, slot, party_size, ignore=()):
    """Free, suitable tables, the smallest first."""
    states = table_states(restaurant, slot, party_size, ignore)
    return sorted(
        (table for table, state in states if state == AVAILABLE),
        key=lambda table: (table.max_guests, table.number),
    )


def similar_tables(wanted, restaurant, slot, party_size, ignore=()):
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
        for table in free_tables(restaurant, slot, party_size, ignore)
        if table.pk != wanted.pk
    ]
    return sorted(tables, key=difference)[:MAX_ALTERNATIVES]


def zone_kind(table):
    return table.zone.kind if table.zone else None
