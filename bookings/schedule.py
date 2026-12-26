"""When a restaurant can be booked. Nothing here looks at tables.

Dates and times from guests are in the restaurant's own timezone. Everything
is calculated in UTC, so a clock change cannot make a meal longer or shorter.
"""

from datetime import UTC, datetime, timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

from django.utils import timezone

MAX_DAYS_AHEAD = 365


class Slot(NamedTuple):
    starts_at: datetime
    ends_at: datetime
    blocked_until: datetime


def dining_minutes(restaurant, party_size):
    for rule in restaurant.dining_times.all():
        if rule.min_guests <= party_size <= rule.max_guests:
            return rule.minutes
    return restaurant.booking_minutes


def get_slots(restaurant, date, party_size):
    """Return the slots that start on this date and are not in the past.

    The whole meal must fit before closing time; the turnover need not.
    """
    zone = ZoneInfo(restaurant.timezone)
    now = timezone.now()
    today = now.astimezone(zone).date()
    if not today <= date <= today + timedelta(days=MAX_DAYS_AHEAD):
        return []

    meal = timedelta(minutes=dining_minutes(restaurant, party_size))
    turnover = timedelta(minutes=restaurant.turnover_minutes)
    step = timedelta(minutes=restaurant.slot_minutes)

    def to_utc(day, time):
        return datetime.combine(day, time, tzinfo=zone).astimezone(UTC)

    slots = []
    periods = list(restaurant.opening_periods.all())
    # Yesterday's opening period can still be open after midnight.
    for day in (date - timedelta(days=1), date):
        for period in periods:
            if period.weekday != day.weekday():
                continue
            start = to_utc(day, period.opens_at)
            last_day = day + timedelta(days=period.closes_next_day)
            closing = to_utc(last_day, period.closes_at)
            while start + meal <= closing:
                if start >= now and start.astimezone(zone).date() == date:
                    end = start + meal
                    slots.append(Slot(start, end, end + turnover))
                start += step
    return sorted(slots)


def find_slot(restaurant, date, time, party_size):
    """Return the slot that starts at this local time, or None."""
    zone = ZoneInfo(restaurant.timezone)
    for slot in get_slots(restaurant, date, party_size):
        if slot.starts_at.astimezone(zone).time() == time:
            return slot
    return None
