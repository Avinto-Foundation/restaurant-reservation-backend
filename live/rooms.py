"""Rooms: everybody in this server process who looks at one restaurant.

A room has one task that reads the state and sends it. Because there is only
one, messages go out in the right order, and one change costs one reading and
not one for each viewer.

Nothing is missed, because the order is always the same:
1. This process listens to Redis.
2. The room reads the state and sends all of it to a new viewer.
3. A change announces itself after its commit. The room then reads again.
A change before the reading is in it. A change after it causes the next one.
"""

import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor

import redis.asyncio
from channels.db import database_sync_to_async
from django.conf import settings
from django.utils import timezone
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from bookings.holds import HoldsUnavailable
from config.redis import log_failure

from . import state
from .publish import channel
from .state import PUBLIC, TEAM

logger = logging.getLogger(__name__)

# Read again after this time, also when nothing was announced. This covers a
# lost message, an edit in the admin site, and staff who were removed.
SAFETY_SECONDS = 30
# Changes that come together share one reading.
TOGETHER_SECONDS = 0.05
RETRY_SECONDS = 2
# A hold ends at a whole millisecond. Look a little later.
AFTER_END_SECONDS = 0.02
# Redis must answer a ping in this time.
PING_SECONDS = 10
# A viewer who is this many messages behind is disconnected.
MAX_WAITING = 50

NO_ACCESS, NOT_FOUND, TOO_SLOW = 4403, 4404, 1013

# Only these threads read for the rooms, so they use few connections.
threads = ThreadPoolExecutor(4, thread_name_prefix='live')


def in_thread(function):
    """Run it in a thread that gives its database connection back."""
    return database_sync_to_async(
        function, thread_sensitive=False, executor=threads
    )


def to_text(kind, **data):
    return json.dumps({'type': kind, **data}, separators=(',', ':'))


def list_tables(lists):
    return [{'id': str(pk), 'busy': busy} for pk, busy in lists.items()]


class Viewer:
    """One connection. The consumer sends what is put in "messages"."""

    def __init__(self, audience, user_id=None):
        self.audience = audience
        self.user_id = user_id
        self.date = None  # None means today, until the first reading.
        self.needs_state = True
        self.is_paused = False
        # A text to send, or a number: the code to close with.
        self.messages = asyncio.Queue(MAX_WAITING)

    def send(self, message):
        try:
            self.messages.put_nowait(message)
        except asyncio.QueueFull:
            self.close(TOO_SLOW)

    def close(self, code):
        while not self.messages.empty():
            self.messages.get_nowait()
        self.messages.put_nowait(code)


class Room:
    def __init__(self, hub, restaurant_id):
        self.hub = hub
        self.restaurant_id = restaurant_id
        self.viewers = set()
        self.info = None
        self.days = {}  # What the viewers have now.
        self.next_end = None
        self.changed = True
        self.wake_up = asyncio.Event()
        self.next_check = 0
        self.task = asyncio.create_task(self.run())

    # These three run in the event loop and never wait, so they cannot get
    # in between two steps of each other.

    def join(self, viewer):
        self.viewers.add(viewer)
        self.wake_up.set()

    def leave(self, viewer):
        self.viewers.discard(viewer)
        self.wake_up.set()

    def announce(self):
        self.changed = True
        self.wake_up.set()

    async def run(self):
        try:
            await self.hub.has_tried.wait()
            while self.viewers:
                await self.sleep()
                try:
                    await self.refresh()
                except HoldsUnavailable:
                    self.pause()  # The error is in the log already.
                    self.announce()
                    await asyncio.sleep(RETRY_SECONDS)
                except Exception:
                    # PostgreSQL may be busy. The room must go on.
                    logger.exception('A live map could not be read.')
                    self.announce()
                    await asyncio.sleep(RETRY_SECONDS)
        finally:
            self.hub.forget(self)

    async def sleep(self):
        """Wait for news, for the end of a hold, or for the safety check."""
        loop = asyncio.get_running_loop()
        seconds = self.next_check - loop.time()
        if self.next_end:
            left = (self.next_end - timezone.now()).total_seconds()
            seconds = min(seconds, left + AFTER_END_SECONDS)
        try:
            async with asyncio.timeout(max(seconds, 0)):
                await self.wake_up.wait()
            await asyncio.sleep(TOGETHER_SECONDS)
        except TimeoutError:
            self.changed = True
        self.wake_up.clear()

    async def refresh(self):
        if not self.viewers:
            return
        if not self.hub.is_listening:
            # Changes would be missed. The hub wakes us when Redis is back.
            self.pause()
            self.next_check = asyncio.get_running_loop().time() + SAFETY_SECONDS
            return
        now = asyncio.get_running_loop().time()
        if self.info is None or now >= self.next_check:
            await self.check()
            self.next_check = now + SAFETY_SECONDS
        if self.info is None:
            return

        for viewer in self.viewers:
            viewer.date = viewer.date or state.today(self.info)
        dates = {viewer.date for viewer in self.viewers}
        if not dates:
            return
        old = self.days
        if self.changed or not dates <= old.keys():
            # First, so a change during the reading is not forgotten.
            self.changed = False
            try:
                reading = await in_thread(state.read_days)(
                    self.restaurant_id, self.info, dates
                )
            except BaseException:
                self.changed = True
                raise
            self.days, self.next_end = reading
        if self.hub.is_listening:
            self.send_out(old)
        else:
            self.pause()

    async def check(self):
        """Is everybody still allowed to look, and is the layout the same?"""
        info = await in_thread(state.read_info)(self.restaurant_id)
        team = {v.user_id for v in self.viewers if v.audience == TEAM}
        members = (
            await in_thread(state.team_members)(self.restaurant_id, team)
            if team
            else set()
        )
        for viewer in list(self.viewers):
            if viewer.audience == PUBLIC and not (info and info.is_open):
                self.close(viewer, NOT_FOUND)
            # Not in "team": this person came while we were reading.
            elif viewer.user_id in team - members:
                self.close(viewer, NO_ACCESS)
        if info != self.info:
            self.info = info
            self.changed = True
            for viewer in self.viewers:
                viewer.needs_state = True

    def close(self, viewer, code):
        viewer.close(code)
        self.leave(viewer)

    def pause(self):
        """Without Redis a held table could look free, so say so."""
        self.changed = True
        self.next_end = None
        for viewer in self.viewers:
            viewer.needs_state = True
            if not viewer.is_paused:
                viewer.is_paused = True
                viewer.send(to_text('paused'))

    def send_out(self, old):
        """The whole state for new viewers, only the changes for the others."""
        texts = {}  # Most viewers get the same text, so make it only once.

        def text_for(viewer):
            key = viewer.date, viewer.audience, viewer.needs_state
            if key not in texts:
                texts[key] = self.make_text(old, *key)
            return texts[key]

        for viewer in self.viewers:
            # Somebody who chose another date during the reading gets it in
            # the next round: that choice has set wake_up again.
            if viewer.date in self.days:
                text = text_for(viewer)
                if text:
                    viewer.send(text)
                viewer.needs_state = viewer.is_paused = False

    def make_text(self, old, date, audience, whole):
        lists = self.days[date][audience]
        if whole:
            return to_text(
                'state',
                date=date.isoformat(),
                timezone=self.info.timezone,
                tables=list_tables(lists),
            )
        before = old[date][audience]
        changed = {
            pk: busy for pk, busy in lists.items() if before.get(pk) != busy
        }
        if not changed:
            return None
        return to_text(
            'tables', date=date.isoformat(), tables=list_tables(changed)
        )


class Hub:
    """All rooms of this process, and its one connection that listens."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.rooms = {}
        self.is_listening = False
        # Set after the first try, so nobody hears "paused" at the start.
        self.has_tried = asyncio.Event()
        self.task = asyncio.create_task(self.listen_for_ever())

    def join(self, restaurant_id, viewer):
        room = self.rooms.get(restaurant_id)
        if room is None:
            room = self.rooms[restaurant_id] = Room(self, restaurant_id)
        room.join(viewer)
        return room

    def forget(self, room):
        if self.rooms.get(room.restaurant_id) is room:
            del self.rooms[room.restaurant_id]

    def wake_all(self):
        for room in self.rooms.values():
            room.announce()

    async def listen_for_ever(self):
        while True:
            try:
                await self.listen()
            except (RedisError, OSError) as error:
                log_failure('listening for changes for the live maps', error)
            except Exception:
                logger.exception('Listening for changes failed.')
            self.is_listening = False
            self.has_tried.set()
            self.wake_all()
            await asyncio.sleep(RETRY_SECONDS)

    async def listen(self):
        # Every process hears about every restaurant. The messages are tiny,
        # and nobody has to keep a list of who listens to what.
        prefix = channel('')
        async with redis.asyncio.Redis.from_url(
            settings.REDIS_URL,
            socket_connect_timeout=2,
            retry=Retry(NoBackoff(), 0),
        ) as connection, connection.pubsub() as pubsub:
            await pubsub.psubscribe(f'{prefix}*')
            waits_for_ping = False
            while True:
                message = await pubsub.get_message(timeout=PING_SECONDS)
                if message is None:
                    if waits_for_ping:
                        raise RedisError('No answer to a ping.')
                    await pubsub.ping()
                    waits_for_ping = True
                    continue
                waits_for_ping = False
                if message['type'] == 'psubscribe':
                    # Now nothing is missed any more. Before this moment
                    # something may have been, so every room reads again.
                    self.is_listening = True
                    self.has_tried.set()
                    self.wake_all()
                elif message['type'] == 'pmessage':
                    name = message['channel'].decode().removeprefix(prefix)
                    room = self.rooms.get(int(name))
                    if room:
                        room.announce()


current = None


def hub():
    """The hub of the running event loop. A server has only one loop."""
    global current
    if current is None or current.loop is not asyncio.get_running_loop():
        current = Hub()
    return current
