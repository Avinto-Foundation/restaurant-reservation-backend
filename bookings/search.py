"""Search for restaurants with a free table.

The rules are those of the availability page: get_slots and day_availability.
This only loads the data of all restaurants together.
"""

from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

from layouts.models import Table

from .availability import active_bookings, day_availability, overlapping
from .models import Booking
from .schedule import get_slots
from .serializers import TIME_FORMAT, local

MAX_TIMES = 3


def with_free_tables(restaurants, date, time, party_size):
    """Return a list of the restaurants that are free at some time that day.

    Each one gets requested_time_available, and available_times: up to three
    free starting times, the nearest to the asked time first.
    """
    restaurants = restaurants.filter(
        layout_published_at__isnull=False
    ).prefetch_related('opening_periods', 'dining_times')
    days = [(r, get_slots(r, date, party_size)) for r in restaurants]
    days = [(restaurant, slots) for restaurant, slots in days if slots]
    tables, bookings = load_together(days)

    found = []
    for restaurant, slots in days:
        answer = day_availability(
            restaurant,
            slots,
            party_size,
            tables=tables[restaurant.pk],
            bookings=bookings[restaurant.pk],
        )
        if add_times(restaurant, answer, date, time):
            found.append(restaurant)
    return found


def load_together(days):
    """All tables and bookings of these days, grouped by restaurant."""
    tables, bookings = defaultdict(list), defaultdict(list)
    if not days:
        return tables, bookings
    ids = [restaurant.pk for restaurant, _ in days]
    for table in Table.objects.filter(restaurant__in=ids):
        tables[table.restaurant_id].append(table)
    every_slot = [slot for _, slots in days for slot in slots]
    for booking in overlapping(
        active_bookings(Booking.objects.filter(restaurant__in=ids)),
        min(slot.starts_at for slot in every_slot),
        max(slot.blocked_until for slot in every_slot),
    ):
        bookings[booking.restaurant_id].append(booking)
    return tables, bookings


def add_times(restaurant, answer, date, time):
    """Write the free times on the restaurant. Return whether it has any."""
    zone = ZoneInfo(restaurant.timezone)
    asked = datetime.combine(date, time, tzinfo=zone)

    def distance(slot):
        # Timestamps, because a clock change can be between the two.
        return abs(slot.starts_at.timestamp() - asked.timestamp())

    free = [slot for slot, is_free in answer if is_free]
    restaurant.requested_time_available = any(
        slot.starts_at.astimezone(zone).time() == time for slot in free
    )
    restaurant.available_times = [
        {
            'time': slot.starts_at.astimezone(zone).strftime(TIME_FORMAT),
            'starts_at': local(slot.starts_at, restaurant),
            'ends_at': local(slot.ends_at, restaurant),
        }
        for slot in sorted(free, key=distance)[:MAX_TIMES]
    ]
    return bool(free)
