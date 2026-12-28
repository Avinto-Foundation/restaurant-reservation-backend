"""Table holds. They live only in Redis and end by themselves.

Two kinds of entries keep a table here:
- a hold, while a guest fills in the checkout;
- a claim, for the moment in which PostgreSQL saves a booking, walk-in, block
  or change. It stops a new hold from slipping in before the commit.

Why no table is lost between the two databases: a hold is written here first
and then compared with PostgreSQL. A booking is claimed here first, saved in
PostgreSQL, and the claim ends after the commit. So at least one of two
requests always sees the other. If Redis loses everything, the constraint
no_overlapping_bookings still refuses the second booking.

Keys:
- holds:<restaurant id>   a hash with all active entries of a restaurant
- hold:<reference>        one hold, kept for a day after its end, so an old
                          token still gets "expired" and not "unknown"
"""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException

from config.redis import (
    RedisError,
    after_commit,
    client,
    log_failure,
    run_script,
)

from .models import Booking

HOLD_TIME = timedelta(minutes=3)
EXTRA_TIME = timedelta(minutes=3)
# Until PostgreSQL has checked a new hold.
UNCONFIRMED_TIME = timedelta(seconds=10)
# Until PostgreSQL has saved a booking.
CLAIM_TIME = timedelta(seconds=30)

NEW, HELD, RELEASED, CLAIM = 'new', 'held', 'released', 'claim'


class HoldsUnavailable(APIException):
    """Holds are refused without Redis. Guessing could sell a table twice."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    def __init__(self):
        message = 'Tables cannot be held right now. Please try again soon.'
        super().__init__(message)
        self.detail = {'detail': message, 'code': 'holds_unavailable'}


@contextmanager
def redis_needed(what):
    try:
        yield
    except RedisError as error:
        log_failure(what, error)
        raise HoldsUnavailable from error


# Times are whole milliseconds, because Lua cannot store microseconds exactly.


def to_ms(value):
    return int(value.timestamp() * 1000)


def from_ms(value):
    return datetime.fromtimestamp(value / 1000, UTC)


def in_ms(duration):
    return int(duration.total_seconds() * 1000)


# The scripts. Redis runs one at a time, so nothing changes between the
# comparison and the write.

COMMON = """
local now = tonumber(ARGV[1])
local DAY = 24 * 60 * 60 * 1000

local function save(entry)
  local text = cjson.encode(entry)
  if entry.state == 'released' then
    redis.call('HDEL', KEYS[1], entry.reference)
  else
    redis.call('HSET', KEYS[1], entry.reference, text)
    local left = entry.keeps_until - now
    if redis.call('PTTL', KEYS[1]) < left then
      redis.call('PEXPIRE', KEYS[1], left)
    end
  end
  if entry.state ~= 'claim' then
    local left = math.max(entry.expires - now, 0) + DAY
    redis.call('SET', 'hold:' .. entry.reference, text, 'PX', left)
  end
end

-- All active entries of the restaurant. Late ones are removed.
local function active()
  local found = {}
  local all = redis.call('HGETALL', KEYS[1])
  for i = 1, #all, 2 do
    local entry = cjson.decode(all[i + 1])
    if entry.keeps_until <= now then
      redis.call('HDEL', KEYS[1], all[i])
    else
      found[#found + 1] = entry
    end
  end
  return found
end

-- Does this hold belong to the same person? Not during its checkout: then it
-- is almost a booking, and a new hold must leave it alone.
local function is_mine(entry, user, old_token)
  if entry.state == 'claim' or entry.keeps_until > entry.expires then
    return false
  end
  return (user ~= '' and entry.user == user)
    or (old_token ~= '' and entry.token == old_token)
end
"""

# Take the first table that is free for the whole time. The turnover is part
# of "blocked". Bookings may touch, so the comparison has no "=".
TAKE = COMMON + """
local entry = cjson.decode(ARGV[2])
local tables = cjson.decode(ARGV[3])
local old_token, ignored = ARGV[4], ARGV[5]
if redis.call('EXISTS', 'hold:' .. entry.reference) == 1 then
  return {'used'}
end
local others = active()
local first = nil
for _, wanted in ipairs(tables) do
  local free = true
  for _, other in ipairs(others) do
    -- PostgreSQL's locks and constraint compare two claims.
    local skip = other.reference == ignored
      or (entry.state == 'claim' and other.state == 'claim')
      or is_mine(other, entry.user, old_token)
    if not skip and other.table == wanted
      and entry.starts < other.blocked and entry.blocked > other.starts
    then
      free = false
      if not first or other.starts < first then first = other.starts end
    end
  end
  if free then
    entry.table = wanted
    save(entry)
    return {'taken', wanted}
  end
end
return {'busy', first}
"""

# PostgreSQL has no booking in the way. Now the hold counts, and the person's
# earlier hold ends. Until here, a failure has cost them nothing.
CONFIRM = COMMON + """
local entry = cjson.decode(ARGV[2])
local old_token = ARGV[3]
local mine = false
local others = active()
for _, other in ipairs(others) do
  if other.reference == entry.reference then mine = true end
end
if not mine then return 0 end
for _, other in ipairs(others) do
  if other.reference ~= entry.reference and other.state == 'held'
    and is_mine(other, entry.user, old_token)
  then
    other.state = 'released'
    save(other)
  end
end
save(entry)
return 1
"""

UPDATE = COMMON + """
local text = redis.call('GET', 'hold:' .. ARGV[2])
local action, extra = ARGV[3], tonumber(ARGV[4])
if not text then return false end
local entry = cjson.decode(text)
if entry.state ~= 'held' or entry.expires <= now then return false end
if action == 'extend' then
  if entry.extended then return false end
  entry.expires = entry.expires + extra
  entry.keeps_until = entry.expires
  entry.extended = true
  entry.version = entry.version + 1
elseif action == 'release' then
  entry.state = 'released'
elseif action == 'checkout' then
  -- Always from the deadline, so repeating this cannot keep a table longer.
  entry.keeps_until = entry.expires + extra
end
save(entry)
return cjson.encode(entry)
"""


def key(restaurant_id):
    return f'holds:{restaurant_id}'


def make_entry(reference, state, start, blocked_until, lasts):
    expires = to_ms(timezone.now() + lasts)
    return {
        'reference': reference,
        'state': state,
        'starts': to_ms(start),
        'blocked': to_ms(blocked_until),
        'expires': expires,
        'keeps_until': expires,
        'user': '',
        'token': '',
    }


def run(script, restaurant_id, *args):
    return run_script(
        script, [key(restaurant_id)], [to_ms(timezone.now()), *args]
    )


def take_first(restaurant_id, entry, table_ids, old_token='', ignore=''):
    """Return what happened, and the table or the start of what is in the way."""
    answer = run(
        TAKE,
        restaurant_id,
        json.dumps(entry),
        json.dumps([str(pk) for pk in table_ids]),
        old_token,
        ignore,
    )
    result = answer[0].decode()
    if result == 'taken':
        return result, UUID(answer[1].decode())
    return result, from_ms(answer[1]) if len(answer) > 1 else None


# Holds of guests


def take(restaurant, tables, slot, *, reference, user, token, old_token):
    """Keep the first free table for a moment: ("taken", its id).

    Otherwise ("busy", ...), or ("used", None) for a used reference. Compare
    the table with PostgreSQL, then call confirm or drop.
    """
    entry = make_entry(
        reference, NEW, slot.starts_at, slot.blocked_until, UNCONFIRMED_TIME
    )
    entry['user'] = str(user.pk) if user else ''
    entry['token'] = token
    ids = [table.pk for table in tables]
    if not ids:
        return 'busy', None
    with redis_needed('taking a hold'):
        return take_first(restaurant.pk, entry, ids, old_token)


def confirm(booking, old_token):
    """Make the hold count. False: it took too long and is gone."""
    with redis_needed('confirming a hold'):
        return bool(
            run(
                CONFIRM,
                booking.restaurant_id,
                json.dumps(from_booking(booking)),
                old_token,
            )
        )


def drop(restaurant_id, reference):
    """Forget an entry. If this fails, it ends by itself soon."""
    try:
        pipeline = client().pipeline()
        pipeline.hdel(key(restaurant_id), reference)
        pipeline.delete(f'hold:{reference}')
        pipeline.execute()
    except RedisError as error:
        log_failure('removing a hold', error)


def find(reference):
    """The hold as an unsaved booking, also when it is over, or None."""
    from layouts.models import Table

    with redis_needed('reading a hold'):
        text = client().get(f'hold:{reference}')
    entry = json.loads(text) if text else None
    if not entry or entry['state'] == NEW:
        return None
    table = (
        Table.objects.select_related('restaurant')
        .filter(pk=entry['table'])
        .first()
    )
    return to_booking(entry, table) if table else None


def update(booking, action, extra=timedelta(0)):
    """Return the changed hold, or None when it is over."""
    with redis_needed(f'hold action {action}'):
        text = run(
            UPDATE,
            booking.restaurant_id,
            booking.reference,
            action,
            in_ms(extra),
        )
    return to_booking(json.loads(text), booking.table) if text else None


def extend(booking):
    return update(booking, 'extend', EXTRA_TIME)


def release(booking):
    return update(booking, 'release')


def keep_for_checkout(booking):
    """The table must not become free while PostgreSQL saves the booking."""
    return update(booking, 'checkout', CLAIM_TIME)


# Everything that keeps a table


def active(restaurant_ids):
    """All active entries of these restaurants, in one round trip.

    Always call this before reading bookings. A hold ends after its booking
    was committed, so in this order a table never looks free in between.
    """
    ids = list(restaurant_ids)
    if not ids:
        return []
    with redis_needed('reading holds'):
        pipeline = client().pipeline(transaction=False)
        for pk in ids:
            pipeline.hvals(key(pk))
        answers = pipeline.execute()
    now = to_ms(timezone.now())
    entries = []
    for pk, texts in zip(ids, answers):
        for text in texts:
            entry = json.loads(text)
            if entry['keeps_until'] > now:
                entries.append({**entry, 'restaurant': pk})
    return entries


@contextmanager
def claim(table, start, blocked_until, ignore=''):
    """Keep new holds away while PostgreSQL saves something at this table.

    Use inside a transaction, around the check and the save. Gives the start
    of the first hold that is in the way, or None when there is none.

    Without Redis this logs an error and gives None: staff and payments go
    on, and the constraint still protects every booking.
    """
    entry = make_entry(
        f'claim-{uuid4().hex}', CLAIM, start, blocked_until, CLAIM_TIME
    )
    try:
        result, in_the_way = take_first(
            table.restaurant_id, entry, [table.pk], ignore=ignore
        )
    except RedisError as error:
        log_failure('saving a booking without checking the holds', error)
        yield None
        return
    if result != 'taken':
        yield in_the_way
        return

    def end():
        drop(table.restaurant_id, entry['reference'])

    try:
        yield None
    except BaseException:
        end()
        raise
    after_commit(end)


# A hold as a booking that is not saved. So the same serializers and checks
# work for both, and checkout only has to save it.

COPIED = ['party_size', 'version', 'currency']
COPIED += ['full_refund_hours', 'half_refund_hours']


def from_booking(booking):
    entry = make_entry(
        booking.reference,
        HELD,
        booking.starts_at,
        booking.blocked_until,
        HOLD_TIME,
    )
    expires = to_ms(booking.hold_expires_at)
    return {
        **entry,
        **{name: getattr(booking, name) for name in COPIED},
        'expires': expires,
        'keeps_until': expires,
        'table': str(booking.table_id),
        'ends': to_ms(booking.ends_at),
        'created': to_ms(booking.created_at),
        'extended': booking.hold_extended,
        'user': str(booking.user_id or ''),
        'token': booking.hold_token_hash,
        'deposit': str(booking.deposit),
    }


def to_booking(entry, table):
    released = entry['state'] == RELEASED
    return Booking(
        reference=entry['reference'],
        status=Booking.Status.RELEASED if released else Booking.Status.HELD,
        table=table,
        restaurant=table.restaurant,
        user_id=int(entry['user']) if entry['user'] else None,
        starts_at=from_ms(entry['starts']),
        ends_at=from_ms(entry['ends']),
        blocked_until=from_ms(entry['blocked']),
        created_at=from_ms(entry['created']),
        hold_expires_at=from_ms(entry['expires']),
        hold_extended=entry['extended'],
        hold_token_hash=entry['token'],
        deposit=Decimal(entry['deposit']),
        **{name: entry[name] for name in COPIED},
    )
