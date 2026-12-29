"""The WebSocket connections. The README describes the messages."""

import asyncio
import json
import time
from datetime import date, timedelta

from channels.generic.websocket import AsyncWebsocketConsumer
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import APIException
from rest_framework_simplejwt.authentication import JWTAuthentication

from bookings.schedule import MAX_DAYS_AHEAD
from bookings.views import get_open_restaurant
from restaurants.models import Restaurant

from . import limits, state
from .rooms import NO_ACCESS, NOT_FOUND, Viewer, hub, in_thread

BAD_MESSAGE, LOGIN_NEEDED = 4400, 4401
TOO_SLOW_TO_START, TOO_BIG, TOO_MANY = 4408, 4413, 4429

MAX_BYTES = 2048
MAX_MESSAGES, PER_SECONDS = 30, 60
# From opening the connection until the login, or until the first "watch".
START_SECONDS = 5


class Refused(Exception):
    """Close the connection with this code."""


class LiveMap(AsyncWebsocketConsumer):
    """What both kinds of maps have in common."""

    audience = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.address = None  # Set while this connection is counted.
        self.viewer = self.room = None
        self.tasks = []
        self.received = []

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Also after an error, or the limits would count it for ever.
            self.clean_up()

    def clean_up(self):
        if self.address:
            limits.leave(self.address)
            self.address = None
        if self.room:
            self.room.leave(self.viewer)
        for task in self.tasks:
            task.cancel()

    async def connect(self):
        address = limits.address_of(self.scope)
        if not limits.enter(address):
            await self.close()  # Before accepting: the browser sees a 403.
            return
        self.address = address
        await self.accept()
        self.start_timer = self.close_after(START_SECONDS, TOO_SLOW_TO_START)

    def close_after(self, seconds, code):
        async def wait():
            await asyncio.sleep(seconds)
            await self.close(code)

        timer = asyncio.create_task(wait())
        self.tasks.append(timer)
        return timer

    async def receive(self, text_data=None, bytes_data=None):
        try:
            await self.handle(self.read(text_data))
        except Refused as refused:
            await self.close(refused.args[0])

    def read(self, text):
        now = time.monotonic()
        self.received = [t for t in self.received if t > now - PER_SECONDS]
        self.received.append(now)
        if len(self.received) > MAX_MESSAGES:
            raise Refused(TOO_MANY)
        if text is None:
            raise Refused(BAD_MESSAGE)
        if len(text.encode()) > MAX_BYTES:
            raise Refused(TOO_BIG)
        try:
            message = json.loads(text)
        except (ValueError, RecursionError):
            raise Refused(BAD_MESSAGE)
        if not isinstance(message, dict):
            raise Refused(BAD_MESSAGE)
        return message

    async def handle(self, message):
        if message.get('type') != 'watch':
            raise Refused(BAD_MESSAGE)
        wanted = message.get('date')
        if wanted is not None:
            wanted = self.read_date(wanted)
        if self.room is None:
            await self.enter_room(wanted)
        else:
            self.viewer.date = wanted
            self.viewer.needs_state = True
            self.room.wake_up.set()

    def read_date(self, text):
        try:
            wanted = date.fromisoformat(text)
        except (TypeError, ValueError):
            raise Refused(BAD_MESSAGE)
        # One day more on both sides, because of the timezones.
        today = timezone.now().date()
        first = today - timedelta(days=2)
        if not first <= wanted <= today + timedelta(days=MAX_DAYS_AHEAD + 1):
            raise Refused(BAD_MESSAGE)
        return wanted

    async def enter_room(self, wanted):
        restaurant_id, user_id = await self.find_restaurant()
        self.viewer = Viewer(self.audience, user_id)
        self.viewer.date = wanted
        self.start_timer.cancel()
        self.room = hub().join(restaurant_id, self.viewer)
        self.tasks.append(asyncio.create_task(self.send_messages()))

    async def find_restaurant(self):
        """Return the ids of the restaurant and of the user, if any."""
        raise NotImplementedError

    async def send_messages(self):
        """Waits for a slow browser here, so nobody else has to."""
        while True:
            message = await self.viewer.messages.get()
            if isinstance(message, int):
                await self.close(message)
                return
            await self.send(text_data=message)


class PublicMap(LiveMap):
    """For everyone, without a login."""

    audience = state.PUBLIC

    async def find_restaurant(self):
        slug = self.scope['url_route']['kwargs']['slug']
        try:
            restaurant = await in_thread(get_open_restaurant)(slug)
        except Http404:
            raise Refused(NOT_FOUND)
        return restaurant.pk, None


class TeamMap(LiveMap):
    """For managers and staff. The first message must be the login.

    The token is never in the address, because addresses end up in logs.
    """

    audience = state.TEAM
    user_id = restaurant_id = None

    async def handle(self, message):
        if self.user_id:
            return await super().handle(message)
        token = message.get('token')
        if message.get('type') != 'login' or not isinstance(token, str):
            raise Refused(LOGIN_NEEDED)
        found = await in_thread(find_team_member)(token)
        self.user_id, self.restaurant_id, ends = found
        self.close_after(max(ends - time.time(), 0), LOGIN_NEEDED)

    async def find_restaurant(self):
        return self.restaurant_id, self.user_id


def find_team_member(token):
    """Return the user, the restaurant, and when the token ends."""
    login = JWTAuthentication()
    try:
        token = login.get_validated_token(token.encode())
        user = login.get_user(token)
    except (APIException, ValueError):
        raise Refused(LOGIN_NEEDED)
    restaurant = Restaurant.objects.filter(memberships__user=user).first()
    if restaurant is None or not state.team_members(restaurant.pk, [user.pk]):
        raise Refused(NO_ACCESS)
    return user.pk, restaurant.pk, token['exp']
