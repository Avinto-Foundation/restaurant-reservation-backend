"""Live table updates: real commits, a real Redis, and real WebSocket code."""

import asyncio
import json
import time as clock_time
from datetime import date, time, timedelta
from importlib import reload
from urllib.parse import urlsplit

import pytest
from asgiref.testing import ApplicationCommunicator
from django.conf import settings as project_settings
from django.db import OperationalError, connection, transaction
from django.utils import timezone
from psycopg_pool import PoolTimeout
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from bookings import holds, services
from bookings.changes import SYSTEM, change
from bookings.models import Booking
from config.errors import handle
from live import consumers, limits, publish, rooms, state
from live.routing import live_maps
from payments.models import Payment
from restaurants.models import OpeningPeriod, Restaurant

from test_booking_management import book, mine
from test_bookings import (
    Clock,
    availability,
    checkout,
    client_for,
    held,
    hold,
    make_restaurant,
    make_table,
    make_user,
)
from test_staff_actions import act, block, post, walk_in

pytestmark = pytest.mark.django_db(transaction=True)

SITE = 'http://localhost:5173'
DAY = '2027-03-01'
TEAM = '/ws/v1/manage/live/'


class RunningClock(Clock):
    """Monday 1 March 2027 from 09:00, and the time goes on."""

    def __init__(self):
        super().__init__()
        self.started = clock_time.monotonic()

    def now(self):
        gone = clock_time.monotonic() - self.started
        return super().now() + timedelta(seconds=gone)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    clock = RunningClock()
    monkeypatch.setattr(timezone, 'now', clock.now)
    return clock


@pytest.fixture(autouse=True)
def allowed_site(settings):
    settings.CORS_ALLOWED_ORIGINS = [SITE]
    settings.NUM_PROXIES = 0


@pytest.fixture
def restaurant():
    return make_restaurant()


@pytest.fixture
def table(restaurant):
    return make_table(restaurant, max_guests=4)


@pytest.fixture
def guest():
    return make_user()


@pytest.fixture
def staff(restaurant):
    return make_user('staff', restaurant)


class Page:
    """A browser with an open map."""

    def __init__(self, path, *, origin=SITE, address='10.0.0.1', headers=()):
        headers = [*headers]
        if origin:
            headers.append((b'origin', origin.encode()))
        path, _, query = path.partition('?')
        # Not the helper of Channels: that one needs Daphne.
        self.socket = ApplicationCommunicator(
            live_maps,
            {
                'type': 'websocket',
                'path': path,
                'query_string': query.encode(),
                'headers': headers,
                'subprotocols': [],
                'client': (address, 5000),
            },
        )
        self.seen = []

    async def connect(self):
        await self.socket.send_input({'type': 'websocket.connect'})
        answer = await self.socket.receive_output(5)
        return answer['type'] == 'websocket.accept'

    async def send(self, **message):
        await self.send_text(json.dumps(message))

    async def send_text(self, text):
        await self.socket.send_input({'type': 'websocket.receive', 'text': text})

    async def next(self, kind, timeout=1):
        """The next message. One second is what issue #26 allows."""
        answer = await self.socket.receive_output(timeout)
        assert answer['type'] == 'websocket.send', answer
        text = answer['text']
        self.seen.append(text)
        message = json.loads(text)
        assert message['type'] == kind, message
        return message

    async def busy(self, kind='tables', timeout=1):
        """The next message as {table id: [states]}."""
        message = await self.next(kind, timeout)
        return {
            row['id']: [period['state'] for period in row['busy']]
            for row in message['tables']
        }

    async def closed(self, timeout=2):
        """The code of the close. Skips what was sent before it."""
        while True:
            message = await self.socket.receive_output(timeout)
            if message['type'] == 'websocket.close':
                return message.get('code')

    async def silent(self, seconds=0.4):
        assert await self.socket.receive_nothing(seconds)

    async def leave(self):
        await self.socket.send_input({'type': 'websocket.disconnect', 'code': 1000})
        await self.socket.wait(2)


def path_of(restaurant):
    return f'/ws/v1/restaurants/{restaurant.slug}/live/'


async def open_map(restaurant, date=DAY, **options):
    page = Page(path_of(restaurant), **options)
    assert await page.connect()
    await page.send(type='watch', date=date)
    return page


async def open_team_map(user):
    page = Page(TEAM)
    assert await page.connect()
    await page.send(type='login', token=str(AccessToken.for_user(user)))
    await page.send(type='watch', date=DAY)
    return page


async def do(function, *args, **kwargs):
    """Run normal code in a thread, as a request does."""

    def run():
        try:
            return function(*args, **kwargs)
        finally:
            connection.close()

    return await asyncio.to_thread(run)


def play(scene):
    """Run an async test, and stop the rooms at its end."""

    async def run():
        try:
            return await asyncio.wait_for(scene(), 40)
        finally:
            if rooms.current:
                running = [rooms.current.task]
                running += [r.task for r in rooms.current.rooms.values()]
                for task in running:
                    task.cancel()
                await asyncio.gather(*running, return_exceptions=True)
                rooms.current = None
            limits.open_by_address.clear()

    return asyncio.run(run())


# Every kind of change


def test_the_first_message_is_the_whole_day(restaurant, table):
    make_table(restaurant, number=2)
    held(restaurant, table)

    async def scene():
        page = await open_map(restaurant)
        message = await page.next('state')
        assert message['date'] == DAY
        assert message['timezone'] == 'Asia/Kathmandu'
        assert [len(row['busy']) for row in message['tables']] == [1, 0]
        assert message['tables'][0] == {
            'id': str(table.pk),
            'busy': [
                {
                    'from': '2027-03-01T19:00:00+05:45',
                    # Two hours and the turnover.
                    'until': '2027-03-01T21:15:00+05:45',
                    'state': 'held',
                }
            ],
        }
        await page.leave()

    play(scene)


def test_hold_release_checkout_and_cancellation(restaurant, table, guest):
    async def scene():
        page = await open_map(restaurant)
        other = await open_map(restaurant, address='10.0.0.2')
        name = str(table.pk)
        for one in (page, other):
            assert await one.busy('state') == {name: []}

        async def both(expected):
            for one in (page, other):
                assert await one.busy() == {name: expected}

        first = await do(held, restaurant, table)
        await both(['held'])
        await do(
            client_for().post,
            f'/api/v1/bookings/{first["reference"]}/release/',
            {'hold_token': first['hold_token']},
            format='json',
        )
        await both([])

        client = client_for(guest)
        second = await do(held, restaurant, table, client=client)
        await both(['held'])
        assert (await do(checkout, second, guest)).status_code == 200
        await both(['booked'])

        booking = await do(Booking.objects.get, reference=second['reference'])
        answer = await do(mine, booking, 'cancel', version=2, refund_amount='0')
        assert answer.status_code == 200, answer.data
        await both([])
        await page.silent()

    play(scene)


def test_a_new_hold_frees_the_old_table(restaurant, table, guest):
    other = make_table(restaurant, number=2)
    client = client_for(guest)
    held(restaurant, table, client=client)

    async def scene():
        page = await open_map(restaurant)
        await page.next('state')
        await do(held, restaurant, other, client=client)
        # One message, so no map shows both tables as held.
        assert await page.busy() == {
            str(table.pk): [],
            str(other.pk): ['held'],
        }

    play(scene)


def test_moving_a_booking_changes_both_tables(restaurant, table, guest):
    other = make_table(restaurant, number=2)
    booking = book(restaurant, table, guest)

    async def scene():
        page = await open_map(restaurant)
        await page.next('state')
        answer = await do(
            mine, booking, 'change', version=2, max_refund_percent=50, table=str(other.pk),
        )
        assert answer.status_code == 200, answer.data
        assert await page.busy() == {
            str(table.pk): [],
            str(other.pk): ['booked'],
        }

    play(scene)


def test_moving_to_another_day_changes_both_days(restaurant, table, guest):
    booking = book(restaurant, table, guest)

    async def scene():
        monday = await open_map(restaurant)
        friday = await open_map(restaurant, date='2027-03-05')
        assert await monday.busy('state') == {str(table.pk): ['booked']}
        assert await friday.busy('state') == {str(table.pk): []}
        answer = await do(
            mine, booking, 'change', version=2, max_refund_percent=50, date='2027-03-05',
        )
        assert answer.status_code == 200, answer.data
        assert await monday.busy() == {str(table.pk): []}
        assert await friday.busy() == {str(table.pk): ['booked']}

    play(scene)


def test_walk_in_block_and_unblock(restaurant, table, staff):
    other = make_table(restaurant, number=2)

    async def scene():
        page = await open_map(restaurant)
        await page.next('state')
        answer = await do(walk_in, staff, table)
        assert answer.status_code == 201, answer.data
        assert await page.busy() == {str(table.pk): ['booked']}
        blocked = await do(block, staff, other)
        assert blocked.status_code == 201, blocked.data
        assert await page.busy() == {str(other.pk): ['booked']}
        path = f'blocks/{blocked.data["reference"]}/unblock'
        await do(post, staff, path, version=blocked.data['version'])
        assert await page.busy() == {str(other.pk): []}

    play(scene)


def test_the_team_sees_more_states_but_no_people(restaurant, table, guest, staff):
    booking = book(restaurant, table, guest)

    async def scene():
        page = await open_team_map(staff)
        assert await page.busy('state') == {str(table.pk): ['confirmed']}
        await do(
            Booking.objects.filter(pk=booking.pk).update,
            starts_at=timezone.now() + timedelta(minutes=5),
        )
        answer = await do(act, staff, booking, 'seat')
        assert answer.status_code == 200, answer.data
        assert await page.busy() == {str(table.pk): ['seated']}
        answer = await do(act, staff, booking, 'complete', version=3)
        assert answer.status_code == 200, answer.data
        assert await page.busy() == {str(table.pk): []}
        await do(block, staff, table)
        assert await page.busy() == {str(table.pk): ['blocked']}

    play(scene)


def test_an_unpaid_booking_is_held_for_guests(restaurant, table, guest, staff):
    Restaurant.objects.update(default_deposit=500)

    async def scene():
        page, team = await open_map(restaurant), await open_team_map(staff)
        await page.next('state'), await team.next('state')
        booking = await do(held, restaurant, table, client=client_for(guest))
        assert await page.busy() == {str(table.pk): ['held']}
        assert await team.busy() == {str(table.pk): ['held']}
        await do(checkout, booking, guest)
        assert await team.busy() == {str(table.pk): ['pending']}
        await page.silent()  # For guests nothing has changed.

    play(scene)


def test_nothing_is_sent_before_the_commit(restaurant, table, guest):
    booking = book(restaurant, table, guest)

    def cancel(wait, undo):
        with transaction.atomic():
            row = Booking.objects.get(pk=booking.pk)
            change(row, SYSTEM, 'cancelled', status='cancelled')
            clock_time.sleep(wait)
            if undo:
                transaction.set_rollback(True)

    async def scene():
        page = await open_map(restaurant)
        await page.next('state')
        await do(cancel, 0, undo=True)
        await page.silent()
        saving = asyncio.create_task(do(cancel, 0.6, undo=False))
        await page.silent(0.4)
        await saving
        assert await page.busy() == {str(table.pk): []}

    play(scene)


def test_other_restaurants_hear_nothing(restaurant, table):
    other = make_restaurant(name='Other')
    make_table(other)

    async def scene():
        page = await open_map(other)
        await page.next('state')
        await do(held, restaurant, table)
        await page.silent()

    play(scene)


def test_a_late_meal_is_in_the_list_of_its_first_day():
    restaurant = make_restaurant(opens=None)
    for weekday in range(7):
        OpeningPeriod.objects.create(
            restaurant=restaurant, weekday=weekday, opens_at=time(18), closes_at=time(4)
        )
    table = make_table(restaurant)
    assert hold(restaurant, table, date='2027-03-02', at='01:00').status_code == 201

    async def scene():
        page = await open_map(restaurant)
        # A meal from Monday 23:30 would run into it.
        assert await page.busy('state') == {str(table.pk): ['held']}

    play(scene)


# Time runs out


def test_a_hold_that_runs_out_frees_the_table(monkeypatch, restaurant, table):
    monkeypatch.setattr(holds, 'HOLD_TIME', timedelta(seconds=1.5))

    async def scene():
        page = await open_map(restaurant)
        await page.next('state')
        await do(held, restaurant, table)
        started = clock_time.monotonic()
        assert await page.busy() == {str(table.pk): ['held']}

        def refuse(*args):
            raise AssertionError('Nothing is announced when a hold ends.')

        monkeypatch.setattr(publish, 'after_commit', refuse)
        assert await page.busy(timeout=3) == {str(table.pk): []}
        assert 1 < clock_time.monotonic() - started < 2.5

    play(scene)


def test_an_extended_hold_stays(monkeypatch, restaurant, table):
    monkeypatch.setattr(holds, 'HOLD_TIME', timedelta(seconds=1))
    monkeypatch.setattr(holds, 'EXTRA_TIME', timedelta(seconds=1.5))

    async def scene():
        page = await open_map(restaurant)
        await page.next('state')
        booking = await do(held, restaurant, table)
        await page.busy()
        await do(
            client_for().post,
            f'/api/v1/bookings/{booking["reference"]}/extend/',
            {'hold_token': booking['hold_token']},
            format='json',
        )
        await page.silent(1.2)
        assert await page.busy(timeout=2) == {str(table.pk): []}

    play(scene)


def test_an_unpaid_booking_that_runs_out_frees_the_table(
    monkeypatch, restaurant, table, guest
):
    monkeypatch.setattr(services, 'CHECKOUT_TIME', timedelta(seconds=2))
    Restaurant.objects.update(default_deposit=500)

    async def scene():
        page = await open_map(restaurant)
        await page.next('state')
        booking = await do(held, restaurant, table, client=client_for(guest))
        await page.busy()
        assert (await do(checkout, booking, guest)).status_code == 200
        assert await page.busy(timeout=4) == {str(table.pk): []}
        assert not await do(Payment.objects.exists)

    play(scene)


def test_the_safety_check_finds_what_nobody_announced(
    monkeypatch, restaurant, table, guest
):
    monkeypatch.setattr(rooms, 'SAFETY_SECONDS', 1)
    booking = book(restaurant, table, guest)

    async def scene():
        page = await open_map(restaurant)
        await page.next('state')
        rows = Booking.objects.filter(pk=booking.pk)
        await do(rows.update, status='cancelled')
        assert await page.busy(timeout=3) == {str(table.pk): []}

    play(scene)


# After a lost connection


def test_a_new_connection_gets_what_it_missed(restaurant, table, guest, staff):
    other = make_table(restaurant, number=2)

    async def scene():
        page = await open_map(restaurant)
        await page.next('state')
        await page.leave()
        await do(book, restaurant, table, guest)
        await do(block, staff, other)
        page = await open_map(restaurant)
        assert await page.busy('state') == {
            str(table.pk): ['booked'],
            str(other.pk): ['booked'],
        }

    play(scene)


def test_a_change_during_the_reading_is_not_missed(monkeypatch, restaurant, table):
    real, reads = state.read_days, []

    def read_slowly(*args):
        answer = real(*args)
        reads.append(1)
        clock_time.sleep(0.5)  # The change comes now, after the reading.
        return answer

    monkeypatch.setattr(state, 'read_days', read_slowly)

    async def scene():
        page = await open_map(restaurant)
        while not reads:
            await asyncio.sleep(0.01)
        await do(held, restaurant, table)
        assert await page.busy('state', 2) == {str(table.pk): []}
        assert await page.busy(timeout=2) == {str(table.pk): ['held']}

    play(scene)


def test_choosing_another_day_gives_its_whole_state(restaurant, table):
    held(restaurant, table)

    async def scene():
        page = await open_map(restaurant, date=None)  # Today.
        assert await page.busy('state') == {str(table.pk): ['held']}
        await page.send(type='watch', date='2027-03-02')
        message = await page.next('state')
        assert message['date'] == '2027-03-02'
        assert message['tables'][0]['busy'] == []

    play(scene)


def test_many_viewers_share_one_reading(monkeypatch, restaurant, table):
    real, reads = state.read_days, []

    def count(*args):
        reads.append(1)
        return real(*args)

    monkeypatch.setattr(state, 'read_days', count)

    async def scene():
        pages = [await open_map(restaurant) for _ in range(10)]
        for page in pages:
            await page.next('state')
        reads.clear()
        await do(held, restaurant, table)
        for page in pages:
            await page.busy()
        assert len(reads) == 1

    play(scene)


# Privacy

ALLOWED = {
    'type', 'date', 'timezone', 'tables', 'id', 'busy', 'from', 'until', 'state',
}


def names_in(value):
    if isinstance(value, dict):
        yield from value
        value = list(value.values())
    if isinstance(value, list):
        for one in value:
            yield from names_in(one)


def test_no_message_says_who_has_a_table(restaurant, table, guest, staff):
    other = make_table(restaurant, number=2)

    async def scene():
        pages = [await open_map(restaurant), await open_team_map(staff)]
        for page in pages:
            await page.next('state')
        first = await do(held, restaurant, table, client=client_for(guest))
        for page in pages:
            await page.next('tables')
        await do(checkout, first, guest)
        for page in pages:
            await page.next('tables')
        blocked = await do(block, staff, other, reason='Secret reason')
        for page in pages:
            await page.next('tables')
        late = [await open_map(restaurant), await open_team_map(staff)]
        for page in late:
            await page.next('state')

        secrets = [
            first['reference'], first['hold_token'], blocked.data['reference'],
            'Asha', 'asha@example.com', '9812345678', 'Secret',
            guest.email, staff.email,
        ]
        texts = [text for page in [*pages, *late] for text in page.seen]
        assert len(texts) == 10
        for text in texts:
            assert set(names_in(json.loads(text))) <= ALLOWED
            assert not [secret for secret in secrets if secret in text]

    play(scene)


# Who may connect


@pytest.mark.parametrize(
    'origin, allowed',
    [
        (SITE, True),
        (None, False),
        ('http://evil.example', False),
        ('http://localhost:9999', False),
        ('https://localhost:5173', False),
        ('http://localhost:5173.evil.example', False),
    ],
)
def test_only_allowed_websites(restaurant, origin, allowed):
    async def scene():
        assert await Page(path_of(restaurant), origin=origin).connect() is allowed

    play(scene)


@pytest.mark.parametrize(
    'changes', [{'is_published': False}, {'layout_published_at': None}, {'slug': 'x'}]
)
def test_hidden_restaurants_have_no_map(restaurant, changes):
    path = path_of(restaurant)
    Restaurant.objects.filter(pk=restaurant.pk).update(**changes)

    async def scene():
        page = Page(path)
        assert await page.connect()
        await page.send(type='watch')
        assert await page.closed() == 4404

    play(scene)


def test_unknown_addresses_are_refused():
    async def scene():
        assert not await Page('/ws/v1/nothing/').connect()

    play(scene)


@pytest.mark.parametrize(
    'make_first, code',
    [
        (lambda user: {'type': 'watch', 'date': DAY}, 4401),
        (lambda user: {'type': 'login'}, 4401),
        (lambda user: {'type': 'login', 'token': 5}, 4401),
        (lambda user: {'type': 'login', 'token': 'wrong'}, 4401),
        (lambda user: {'type': 'login', 'token': '\ud800'}, 4401),
        (
            lambda user: {'type': 'login', 'token': str(RefreshToken.for_user(user))},
            4401,
        ),
    ],
)
def test_the_team_must_log_in_first(staff, make_first, code):
    message = make_first(staff)

    async def scene():
        page = Page(TEAM)
        assert await page.connect()
        await page.send(**message)
        assert await page.closed() == code

    play(scene)


def test_a_token_in_the_address_is_not_a_login(staff):
    async def scene():
        page = Page(f'{TEAM}?token={AccessToken.for_user(staff)}')
        assert await page.connect()
        await page.send(type='watch')
        assert await page.closed() == 4401

    play(scene)


def test_guests_have_no_team_map(guest):
    async def scene():
        page = await open_team_map(guest)
        assert await page.closed() == 4403

    play(scene)


def test_the_team_sees_only_its_own_restaurant(restaurant, table, staff):
    other = make_restaurant(name='Other')
    make_table(other)

    async def scene():
        page = await open_team_map(staff)
        assert list(await page.busy('state')) == [str(table.pk)]

    play(scene)


def test_an_old_token_closes_the_team_map(staff, table):
    token = AccessToken.for_user(staff)
    token.set_exp(lifetime=timedelta(seconds=2))

    async def scene():
        page = Page(TEAM)
        await page.connect()
        await page.send(type='login', token=str(token))
        await page.send(type='watch', date=DAY)
        await page.next('state')
        assert await page.closed(timeout=4) == 4401

    play(scene)


def test_removed_staff_are_disconnected(monkeypatch, staff, table):
    monkeypatch.setattr(rooms, 'SAFETY_SECONDS', 1)

    async def scene():
        page = await open_team_map(staff)
        await page.next('state')
        staff.is_active = False
        await do(staff.save)
        assert await page.closed(timeout=3) == 4403

    play(scene)


# Limits


@pytest.mark.parametrize(
    'text, code',
    [
        ('no json', 4400),
        ('[]', 4400),
        ('[' * 1500, 4400),
        ('{"type": "other"}', 4400),
        ('{"type": "watch", "date": "yesterday"}', 4400),
        ('{"type": "watch", "date": 5}', 4400),
        ('{"type": "watch", "date": "2020-01-01"}', 4400),
        ('{"type": "watch", "date": "2099-01-01"}', 4400),
        (json.dumps({'type': 'watch', 'x': 'x' * 2100}), 4413),
    ],
)
def test_wrong_messages_close_the_connection(restaurant, text, code):
    async def scene():
        page = Page(path_of(restaurant))
        await page.connect()
        await page.send_text(text)
        assert await page.closed() == code

    play(scene)


def test_too_many_messages_close_the_connection(restaurant, table):
    async def scene():
        page = await open_map(restaurant)
        for _ in range(consumers.MAX_MESSAGES):
            await page.send(type='watch', date=DAY)
        assert await page.closed() == 4429

    play(scene)


def test_a_silent_connection_is_closed(monkeypatch, restaurant):
    monkeypatch.setattr(consumers, 'START_SECONDS', 0.3)

    async def scene():
        page = Page(path_of(restaurant))
        await page.connect()
        assert await page.closed() == 4408

    play(scene)


def test_the_limits_count_open_connections(settings, restaurant, table):
    settings.LIVE_MAX_PER_ADDRESS = 2
    settings.LIVE_MAX_CONNECTIONS = 3

    async def scene():
        first = await open_map(restaurant)
        await first.next('state')
        path = path_of(restaurant)
        # Kept in variables: a page that is thrown away disconnects.
        second, third = Page(path), Page(path, address='10.0.0.2')
        assert await second.connect()
        assert not await Page(path).connect()
        assert await third.connect()
        assert not await Page(path, address='10.0.0.3').connect()
        await first.leave()  # Makes room again.
        assert await Page(path).connect()

    play(scene)


def test_a_crash_gives_the_place_back(monkeypatch, restaurant):
    def crash(slug):
        raise RuntimeError('Test')

    monkeypatch.setattr(consumers, 'get_open_restaurant', crash)

    async def scene():
        page = await open_map(restaurant)
        with pytest.raises(RuntimeError):
            await page.socket.wait(1)
        assert not limits.open_by_address

    play(scene)


@pytest.mark.parametrize(
    'proxies, forwarded, address',
    [
        (0, None, '127.0.0.1'),
        (0, '1.1.1.1', '127.0.0.1'),  # Anybody can fake it.
        (1, '1.1.1.1', '1.1.1.1'),
        (1, '9.9.9.9, 1.1.1.1', '1.1.1.1'),  # The first one is a fake.
        (2, '9.9.9.9, 1.1.1.1, 127.0.0.1', '1.1.1.1'),
        (1, None, '127.0.0.1'),
    ],
)
def test_addresses_follow_the_rule_of_the_api(
    settings, rf, proxies, forwarded, address
):
    from bookings.throttles import HoldThrottle

    settings.REST_FRAMEWORK = {
        **project_settings.REST_FRAMEWORK, 'NUM_PROXIES': proxies
    }
    headers = [(b'x-forwarded-for', forwarded.encode())] if forwarded else []
    scope = {'client': ('127.0.0.1', 5000), 'headers': headers}
    assert limits.address_of(scope) == address
    extra = {'HTTP_X_FORWARDED_FOR': forwarded} if forwarded else {}
    request = rf.get('/', REMOTE_ADDR='127.0.0.1', **extra)
    assert HoldThrottle().get_ident(request) == address


def test_a_slow_viewer_is_disconnected():
    async def scene():
        viewer = rooms.Viewer(state.PUBLIC)
        for number in range(rooms.MAX_WAITING + 1):
            viewer.send(str(number))
        assert viewer.messages.get_nowait() == 1013
        assert viewer.messages.empty()

    play(scene)


# Without Redis


class Door:
    """Stands between the tests and Redis, so a test can close it."""

    def __init__(self, port):
        self.redis_port = port
        self.open = []

    async def start(self, port=0):
        self.server = await asyncio.start_server(self.pass_on, '127.0.0.1', port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def pass_on(self, reader, writer):
        far = await asyncio.open_connection('127.0.0.1', self.redis_port)
        self.open += [writer, far[1]]

        async def copy(source, target):
            try:
                while data := await source.read(65536):
                    target.write(data)
                    await target.drain()
            except OSError:
                pass
            target.close()

        await asyncio.gather(copy(reader, far[1]), copy(far[0], writer))

    async def stop(self):
        self.server.close()
        for writer in self.open:
            writer.close()
        self.open.clear()
        await asyncio.sleep(0.1)


def test_redis_goes_away_and_comes_back(settings, restaurant, table, staff):
    parts = urlsplit(settings.REDIS_URL)
    other = make_table(restaurant, number=2)

    async def scene():
        door = Door(parts.port or 6379)
        await door.start()
        settings.REDIS_URL = f'redis://127.0.0.1:{door.port}{parts.path}'
        page = await open_map(restaurant)
        await page.next('state', timeout=5)
        await door.stop()
        assert await page.next('paused', timeout=5) == {'type': 'paused'}

        # The API still saves, although nobody can be told.
        answer = await do(block, staff, table)
        assert answer.status_code == 201, answer.data

        await door.start(door.port)
        assert await page.busy('state', timeout=10) == {
            str(table.pk): ['booked'],
            str(other.pk): [],
        }
        await do(block, staff, other)
        assert await page.busy() == {str(other.pk): ['booked']}
        await door.stop()

    play(scene)


def test_a_map_opened_without_redis_is_paused(settings, restaurant, table):
    settings.REDIS_URL = 'redis://127.0.0.1:1/0'

    async def scene():
        page = await open_map(restaurant)
        await page.next('paused', timeout=8)

    play(scene)


def test_other_redis_databases_do_not_hear_it(settings, restaurant):
    mine = publish.channel(restaurant.pk)
    settings.REDIS_URL = settings.REDIS_URL.rsplit('/', 1)[0] + '/0'
    assert publish.channel(restaurant.pk) == f'live:0:{restaurant.pk}'
    assert mine != publish.channel(restaurant.pk)


# The server


def test_connections_come_from_a_pool():
    database = project_settings.DATABASES['default']
    assert database['CONN_MAX_AGE'] == 0
    assert database['CONN_HEALTH_CHECKS']  # Else a restart breaks the pool.
    assert database['OPTIONS']['pool']['max_size'] <= 30


def test_no_free_database_connection_is_a_503():
    error = OperationalError('Test')
    error.__cause__ = PoolTimeout('Test')
    answer = handle(error, {})
    assert answer.status_code == 503
    assert answer.data['code'] == 'server_busy'
    assert handle(OperationalError('Test'), {}) is None


@pytest.mark.parametrize('debug, status', [(True, 200), (False, 404)])
def test_the_admin_css_comes_with_debug_only(settings, debug, status):
    settings.DEBUG = debug
    settings.ALLOWED_HOSTS = ['testserver']
    from config import asgi

    application = reload(asgi).application

    async def scene():
        page = ApplicationCommunicator(
            application,
            {
                'type': 'http',
                'method': 'GET',
                'path': '/static/admin/css/base.css',
                'query_string': b'',
                'headers': [(b'host', b'testserver')],
            },
        )
        await page.send_input({'type': 'http.request', 'body': b''})
        assert (await page.receive_output(10))['status'] == status

    play(scene)


# The refund rules


def test_guests_see_the_refund_rules(restaurant, table, guest):
    url = f'/api/v1/restaurants/{restaurant.slug}/'
    answer = client_for().get(url).json()
    assert (answer['full_refund_hours'], answer['half_refund_hours']) == (24, 4)
    booking = book(restaurant, table, guest)
    Restaurant.objects.update(full_refund_hours=72, half_refund_hours=48)
    listed = client_for().get('/api/v1/restaurants/').json()['results'][0]
    assert listed['full_refund_hours'] == 72
    # A booking keeps the rules from when it was made.
    answer = mine(booking).json()
    assert (answer['full_refund_hours'], answer['half_refund_hours']) == (24, 4)


def test_refund_rules_change_only_in_the_booking_settings(restaurant):
    manager = client_for(make_user('manager', restaurant))
    answer = manager.patch(
        '/api/v1/manage/restaurant/', {'full_refund_hours': 1}, format='json'
    )
    assert answer.status_code == 200
    assert answer.json()['full_refund_hours'] == 24


def test_a_slot_ends_as_late_as_in_the_live_messages():
    restaurant = make_restaurant()
    table = make_table(restaurant)
    book(restaurant, table, make_user())
    slot = next(
        slot
        for slot in availability(restaurant)['slots']
        if slot['time'] == '19:00'
    )
    # Two hours for the meal and 15 minutes for cleaning.
    assert slot['ends_at'] == '2027-03-01T21:00:00+05:45'
    assert slot['blocked_until'] == '2027-03-01T21:15:00+05:45'

    day = date(2027, 3, 1)
    reading = state.read_days(restaurant.pk, state.read_info(restaurant.pk), [day])
    period = reading.days[day][state.PUBLIC][table.pk][0]
    assert period['from'] == slot['starts_at']
    assert period['until'] == slot['blocked_until']
