"""What keeps the tables of one restaurant, as the live maps show it.

Everything here is normal, synchronous code that rooms.py runs in a thread.
No message ever has a reference, a name or another personal detail.
"""

from datetime import datetime, time, timedelta
from typing import NamedTuple
from uuid import UUID
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone

from accounts.models import User
from bookings import holds
from bookings.availability import BOOKED, HELD, active_bookings
from bookings.models import Booking
from restaurants.models import Restaurant

# A list goes on into the next day, because a late meal ends there: at most
# 12 hours of dining and 4 hours of turnover.
AFTER_MIDNIGHT = timedelta(hours=16)

PUBLIC, TEAM = 'public', 'team'
# For the team, an unpaid booking looks different from a hold.
PENDING = 'pending'


class Info(NamedTuple):
    """What rarely changes about a restaurant."""

    timezone: str
    is_open: bool  # Public, with a published layout.
    tables: tuple


class Reading(NamedTuple):
    # {date: {PUBLIC or TEAM: {table id: [periods]}}}
    days: dict
    # When the first hold or unpaid booking ends by itself, or None.
    next_end: datetime | None


def read_info(restaurant_id):
    """Return the restaurant's Info, or None when it is gone."""
    restaurant = Restaurant.objects.filter(pk=restaurant_id).first()
    if restaurant is None:
        return None
    tables = restaurant.tables.order_by('number').values_list('pk', flat=True)
    return Info(
        restaurant.timezone,
        bool(restaurant.is_published and restaurant.layout_published_at),
        tuple(tables),
    )


def team_members(restaurant_id, user_ids):
    """Which of these people still work here."""
    return set(
        User.objects.filter(
            pk__in=user_ids,
            is_active=True,
            role__in=[User.Role.MANAGER, User.Role.STAFF],
            membership__restaurant=restaurant_id,
        ).values_list('pk', flat=True)
    )


def day_window(date, zone):
    start = datetime.combine(date, time(), tzinfo=zone)
    next_day = datetime.combine(date + timedelta(days=1), time(), tzinfo=zone)
    return start, next_day + AFTER_MIDNIGHT


def read_days(restaurant_id, info, dates):
    """Read these dates with one round trip to Redis and one query.

    Raises HoldsUnavailable without Redis: held tables would look free.
    """
    zone = ZoneInfo(info.timezone)
    windows = {date: day_window(date, zone) for date in dates}
    busy = {}
    ends = []

    def add(reference, table, start, end, states, lasts_until):
        busy[reference] = (table, start, end, states)
        if lasts_until:
            ends.append(lasts_until)

    # The holds first. A hold ends after its booking was committed, so in
    # this order a table never looks free in between.
    for entry in holds.active([restaurant_id]):
        # Claims and unconfirmed holds last a moment and may still fail.
        if entry['state'] == holds.HELD:
            add(
                entry['reference'],
                UUID(entry['table']),
                holds.from_ms(entry['starts']),
                holds.from_ms(entry['blocked']),
                {PUBLIC: HELD, TEAM: HELD},
                holds.from_ms(entry['keeps_until']),
            )

    in_a_window = Q()
    for start, end in windows.values():
        in_a_window |= Q(starts_at__lt=end, blocked_until__gt=start)
    rows = active_bookings(
        Booking.objects.filter(in_a_window, restaurant=restaurant_id)
    ).values_list(
        'reference',
        'table_id',
        'starts_at',
        'blocked_until',
        'status',
        'hold_expires_at',
    )
    for reference, table, start, end, status, expires in rows:
        temporary = status in Booking.TEMPORARY
        states = {
            PUBLIC: HELD if temporary else BOOKED,
            TEAM: PENDING if temporary else status,
        }
        # The same reference replaces the hold it was made from.
        add(reference, table, start, end, states, expires if temporary else None)

    days = {
        date: {
            audience: table_lists(info, zone, window, busy.values(), audience)
            for audience in (PUBLIC, TEAM)
        }
        for date, window in windows.items()
    }
    return Reading(days, min(ends, default=None))


def table_lists(info, zone, window, busy, audience):
    first, last = window
    lists = {table: [] for table in info.tables}
    for table, start, end, states in sorted(busy, key=lambda one: one[1:3]):
        if table in lists and start < last and end > first:
            lists[table].append(
                {
                    'from': start.astimezone(zone).isoformat(),
                    'until': end.astimezone(zone).isoformat(),
                    'state': str(states[audience]),
                }
            )
    return lists


def today(info):
    return timezone.now().astimezone(ZoneInfo(info.timezone)).date()
