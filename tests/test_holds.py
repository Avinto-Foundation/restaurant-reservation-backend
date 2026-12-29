"""Holds in Redis: overlaps, expiry, races, rate limits and Redis down.

All of this uses a real Redis, but only the test database (see conftest.py).
"""

import logging
import os
import subprocess
import sys
import time as real_time
from concurrent.futures import ThreadPoolExecutor
from datetime import time, timedelta
from threading import Barrier, Thread
from types import SimpleNamespace
from uuid import uuid4

import pytest
import redis
from django.conf import settings as project_settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from bookings import guest_actions, holds, services, team_actions
from bookings.models import Booking
from bookings.schedule import Slot
from config import redis as redis_module
from conftest import redis_test_url
from restaurants.models import Restaurant
from test_booking_management import book, by_link, mine
from test_bookings import (  # noqa: F401 (some are fixtures)
    CONTACT,
    MONDAY,
    act,
    active_holds,
    availability,
    checkout,
    client_for,
    clock,
    guest,
    held,
    hold,
    make_restaurant,
    make_table,
    make_user,
    restaurant,
    states,
    table,
    the_hold,
    together,
)
from test_payments import (  # noqa: F401 (some are fixtures)
    come_back,
    fake_esewa,
    keys,
    started,
    unpaid,
)
from test_search import at, search
from test_staff_actions import block, floor, get, walk_in
from test_staff_actions import act as staff_act

pytestmark = pytest.mark.django_db


def in_thread(action):
    """Run this as another request, with its own database connection."""
    results = []

    def run():
        try:
            results.append(action())
        finally:
            connection.close()

    thread = Thread(target=run)
    thread.start()
    thread.join(timeout=20)
    assert results, 'The other request got no answer.'
    return results[0]


# 200 at once


def take_directly(restaurant, table, start, minutes=135):
    slot = Slot(start, start, start + timedelta(minutes=minutes))
    result, _ = holds.take(
        restaurant,
        [table],
        slot,
        reference=f'T-{uuid4().hex[:8]}',
        user=None,
        token=uuid4().hex,
        old_token='',
    )
    return result


def test_200_takes_at_the_same_moment_give_one_hold(restaurant, table):
    """Straight to Redis, with 200 threads that all start together."""
    start = timezone.now() + timedelta(hours=10)
    barrier = Barrier(200)
    results = []

    def run():
        barrier.wait(timeout=30)
        results.append(take_directly(restaurant, table, start))

    threads = [Thread(target=run) for _ in range(200)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert sorted(results) == ['busy'] * 199 + ['taken']


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('choice', ['one table', 'any'])
def test_200_requests_for_one_table_give_one_hold(choice):
    """Through the API. 40 at a time: PostgreSQL allows 100 connections."""
    restaurant = make_restaurant()
    table = make_table(restaurant)
    wanted = table if choice == 'one table' else 'any'

    def request(number):
        client = APIClient(REMOTE_ADDR=f'10.0.0.{number}')
        try:
            return hold(restaurant, wanted, client=client).status_code
        finally:
            connection.close()

    with ThreadPoolExecutor(40) as pool:
        codes = list(pool.map(request, range(200)))
    assert sorted(codes) == [201] + [409] * 199
    assert len(active_holds()) == 1


# Overlaps


@pytest.mark.parametrize(
    'minutes, result',
    [
        (-135, 'taken'),  # Its turnover ends exactly at our start.
        (-134, 'busy'),
        (0, 'busy'),
        (30, 'busy'),
        (134, 'busy'),  # Inside our turnover.
        (135, 'taken'),
    ],
)
def test_overlapping_times_are_compared(restaurant, table, minutes, result):
    start = timezone.now() + timedelta(hours=10)
    assert take_directly(restaurant, table, start) == 'taken'
    later = start + timedelta(minutes=minutes)
    assert take_directly(restaurant, table, later) == result
    other = make_table(restaurant, 2)
    assert take_directly(restaurant, other, later) == 'taken'


def test_a_short_time_inside_a_long_one_is_busy(restaurant, table):
    start = timezone.now() + timedelta(hours=10)
    assert take_directly(restaurant, table, start, minutes=300) == 'taken'
    inside = start + timedelta(minutes=100)
    assert take_directly(restaurant, table, inside, minutes=10) == 'busy'


# Expiry


def test_redis_removes_holds_by_itself(monkeypatch, restaurant, table):
    for name in ('HOLD_TIME', 'UNCONFIRMED_TIME'):
        monkeypatch.setattr(holds, name, timedelta(seconds=1))
    booking = held(restaurant, table)
    client = redis_module.client()
    key = holds.key(restaurant.pk)
    assert client.exists(key)
    assert 0 < client.pttl(key) <= 1000
    real_time.sleep(1.2)
    assert not client.exists(key)
    # The old token still gets "expired" for a day.
    day = 24 * 60 * 60
    left = client.ttl(f'hold:{booking["reference"]}')
    assert day - 5 < left <= day + 1


def test_a_hold_that_ends_does_not_take_another_along(restaurant, clock):
    first, second = make_table(restaurant, 1), make_table(restaurant, 2)
    held(restaurant, first)
    clock.move(minutes=2)
    held(restaurant, second)
    clock.move(minutes=1)
    assert states(restaurant) == {1: 'available', 2: 'held'}


def test_an_unconfirmed_hold_ends_soon(monkeypatch, restaurant, table, clock):
    """The server stops between taking the table and confirming it."""

    def crash(*args):
        raise SystemError

    with monkeypatch.context() as patch:
        patch.setattr(holds, 'confirm', crash)
        patch.setattr(holds, 'drop', lambda *args: None)
        with pytest.raises(SystemError):
            hold(restaurant, table)
    assert hold(restaurant, table).status_code == 409
    clock.move(seconds=10)
    assert hold(restaurant, table).status_code == 201


# Races with PostgreSQL


@pytest.mark.django_db(transaction=True)
def test_a_booking_that_was_faster_wins(monkeypatch):
    """It is committed after we took the table in Redis."""
    restaurant, user = make_restaurant(), make_user()
    first, second = make_table(restaurant, 1), make_table(restaurant, 2)
    old = held(restaurant, second, client=client_for(user))
    copy = the_hold(old)
    real = holds.take

    def take_and_be_late(*args, **kwargs):
        answer = real(*args, **kwargs)
        copy.table, copy.reference = first, 'SWT-FAST'
        copy.hold_token_hash, copy.status = None, 'confirmed'
        in_thread(copy.save)
        return answer

    monkeypatch.setattr(holds, 'take', take_and_be_late)
    response = hold(restaurant, first, client=client_for(user))
    assert response.status_code == 409
    assert response.json()['code'] == 'table_taken'
    # The guest keeps the old hold, and nothing is left on the first table.
    assert [e['reference'] for e in active_holds()] == [old['reference']]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('what', ['walk-in', 'block'])
def test_no_hold_slips_in_while_staff_save(monkeypatch, what):
    restaurant = make_restaurant(opens=time(9))
    table = make_table(restaurant)
    staff = make_user('staff', restaurant)
    codes = []
    real = team_actions.save_new

    def save_slowly(*args):
        saved = real(*args)  # Not committed yet, so nobody can see it.
        codes.append(in_thread(lambda: hold(restaurant, table, '09:30').status_code))
        return saved

    monkeypatch.setattr(team_actions, 'save_new', save_slowly)
    send = walk_in if what == 'walk-in' else block
    assert send(staff, table).status_code == 201
    assert codes == [409]


@pytest.mark.django_db(transaction=True)
def test_a_claim_ends_after_the_commit():
    restaurant = make_restaurant()
    table = make_table(restaurant)
    assert walk_in(make_user('staff', restaurant), table).status_code == 201
    assert holds.active([restaurant.pk]) == []


def test_staff_see_when_the_hold_starts(restaurant, table):
    held(restaurant, table, '19:00')
    staff = make_user('staff', restaurant)
    times = {'starts_at': '2027-03-01T18:00', 'ends_at': '2027-03-01T19:01'}
    answer = block(staff, table, **times)
    assert answer.status_code == 409
    assert answer.json()['taken_from'] == '2027-03-01T19:00:00+05:45'
    assert holds.active([restaurant.pk])[0]['state'] == holds.HELD


def test_a_hold_stops_a_change_and_its_preview(restaurant, guest):
    first, second = make_table(restaurant, 1), make_table(restaurant, 2)
    booking = book(restaurant, first, guest)
    held(restaurant, second)
    wanted = {'table': str(second.pk)}
    assert mine(booking, 'change-preview', **wanted).status_code == 409
    answer = mine(
        booking, 'change', version=2, max_refund_percent=50, **wanted
    )
    assert answer.status_code == 409
    assert answer.json()['code'] == 'table_taken'


@pytest.mark.django_db(transaction=True)
def test_a_hold_that_ends_during_its_checkout_is_safe(monkeypatch, clock):
    restaurant, user = make_restaurant(), make_user()
    table = make_table(restaurant)
    booking = held(restaurant, table)
    clock.move(minutes=2, seconds=59)
    real = services.save_checkout
    codes = []

    def save_slowly(*args):
        clock.move(seconds=5)  # Now the three minutes are over.
        codes.append(in_thread(lambda: hold(restaurant, table).status_code))
        return real(*args)

    monkeypatch.setattr(services, 'save_checkout', save_slowly)
    assert checkout(booking, user).status_code == 200
    assert codes == [409]
    assert Booking.objects.get().status == 'confirmed'
    assert active_holds() == []


def test_failed_checkouts_cannot_keep_a_table_for_ever(
    monkeypatch, restaurant, table, guest, clock
):
    booking = held(restaurant, table)

    def crash(*args):
        raise SystemError

    with monkeypatch.context() as patch:
        patch.setattr(services, 'save_checkout', crash)
        for _ in range(3):
            clock.move(seconds=59)
            with pytest.raises(SystemError):
                checkout(booking, guest)
    clock.move(seconds=3)  # The deadline is over.
    assert checkout(booking, guest).json()['code'] == 'hold_expired'
    clock.move(seconds=30)
    assert hold(restaurant, table).status_code == 201


@pytest.mark.django_db(transaction=True)
def test_checkout_and_release_at_the_same_moment():
    for _ in range(5):
        restaurant, user = make_restaurant(), make_user()
        booking = held(restaurant, make_table(restaurant))
        codes = together(
            [
                lambda: ('checkout', checkout(booking, user).status_code),
                lambda: ('release', act('release', booking).status_code),
            ]
        )
        saved = Booking.objects.filter(restaurant=restaurant).count()
        # Never both: a released hold is not booked.
        assert (dict(codes), saved) in (
            ({'checkout': 200, 'release': 409}, 1),
            ({'checkout': 409, 'release': 204}, 0),
        )


@pytest.mark.django_db(transaction=True)
def test_a_table_never_looks_free_during_a_checkout():
    restaurant, user = make_restaurant(), make_user()
    booking = held(restaurant, make_table(restaurant))
    seen, done = set(), []

    def look():
        while not done:
            seen.add(states(restaurant)[1])
        seen.add(states(restaurant)[1])

    def buy():
        real_time.sleep(0.2)
        try:
            return checkout(booking, user).status_code
        finally:
            done.append(True)

    assert 200 in together([look, look, look, buy])
    assert seen == {'held', 'booked'}


def test_lost_redis_data_never_books_a_table_twice(restaurant, table, guest):
    first = held(restaurant, table)
    redis_module.client().flushdb()
    second = held(restaurant, table)
    assert checkout(second, guest).status_code == 200
    assert checkout(first, make_user()).status_code == 404
    assert Booking.objects.count() == 1


def test_paying_before_the_checkout_is_still_a_409(
    restaurant, table, guest, clock
):
    booking = held(restaurant, table, client=client_for(guest))
    url = f'/api/v1/my/bookings/{booking["reference"]}/payments/'
    client = client_for(guest)
    options = f'/api/v1/my/bookings/{booking["reference"]}/payment-options/'
    for answer in (
        client.post(url, {'provider': 'esewa'}, format='json'),
        client.get(options),
    ):
        assert (answer.status_code, answer.json()['code']) == (409, 'not_payable')
    assert client_for(make_user()).get(options).status_code == 404
    clock.move(minutes=3)
    assert client.get(options).json()['code'] == 'hold_expired'


# One round trip


def count_sent(monkeypatch, action):
    """How often something is sent to Redis."""
    sent = []
    real = redis.Connection.send_packed_command

    def send(self, command, *args, **kwargs):
        sent.append(command)
        return real(self, command, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(redis.Connection, 'send_packed_command', send)
        action()
    return len(sent)


def test_holds_are_read_in_one_round_trip(monkeypatch):
    def reading(count):
        shops = [make_restaurant(name=f'R{n}') for n in range(count)]
        for shop in shops:
            for number in range(1, 6):
                held(shop, make_table(shop, number), client=APIClient(
                    REMOTE_ADDR=f'10.1.{shop.pk % 250}.{number}'))
        ids = [shop.pk for shop in shops]
        found = []
        sent = count_sent(monkeypatch, lambda: found.extend(holds.active(ids)))
        assert len(found) == count * 5
        return sent

    assert reading(1) == reading(8) == 1


def test_availability_needs_one_query(monkeypatch, restaurant):
    for number in range(1, 9):
        make_table(restaurant, number)
    held(restaurant)
    availability(restaurant, time='19:00')
    with CaptureQueriesContext(connection) as queries:
        sent = count_sent(
            monkeypatch, lambda: availability(restaurant, time='19:00')
        )
    assert len(queries) == 1
    assert sent == 2  # The copy, and all holds together.


def test_a_hold_needs_five_round_trips(monkeypatch, restaurant, table):
    hold(restaurant, party_size=20)  # Fills the cache.
    sent = count_sent(monkeypatch, lambda: held(restaurant))
    # The limit, the copy, take, confirm, and the news for the live maps.
    assert sent == 5


# Rate limits


COUNT_TRIES = """
import django; django.setup()
from django.test import RequestFactory
from bookings.throttles import HoldThrottle
request = RequestFactory().get('/', REMOTE_ADDR='10.9.9.9')
request.user = None
print(sum(HoldThrottle().allow_request(request, None) for _ in range(8)))
"""


def test_server_processes_share_the_limit(settings):
    """Three processes make 24 tries. Together they get 10."""
    environment = {
        **os.environ,
        'DJANGO_SETTINGS_MODULE': 'config.settings',
        'REDIS_URL': settings.REDIS_URL,
    }
    processes = [
        subprocess.Popen(
            [sys.executable, '-c', COUNT_TRIES],
            cwd=project_settings.BASE_DIR,
            env=environment,
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(3)
    ]
    allowed = [int(p.communicate(timeout=60)[0]) for p in processes]
    assert sum(allowed) == 10


def test_a_refused_request_says_how_long_to_wait(restaurant, table):
    for _ in range(10):
        hold(restaurant, table)
    answer = hold(restaurant, table)
    assert answer.status_code == 429
    assert 55 <= int(answer['Retry-After']) <= 60


# Redis is down


@pytest.fixture
def redis_down(settings):
    """Nothing listens on port 1. Call this to pull the plug."""

    def pull():
        settings.REDIS_URL = 'redis://127.0.0.1:1/15'

    return pull


def test_without_redis_holds_are_refused(
    restaurant, table, guest, redis_down, caplog
):
    booking = held(restaurant, table)
    redis_down()
    query = {'date': MONDAY, 'party_size': 2}
    url = f'/api/v1/restaurants/{restaurant.slug}/availability/'
    for answer in (
        hold(restaurant, table),
        hold(restaurant, 'any'),
        act('extend', booking),
        act('release', booking),
        checkout(booking, guest),
        client_for().get(url, query),
        client_for().get('/api/v1/restaurants/', at()),
    ):
        assert answer.status_code == 503
        assert answer.json() == {
            'detail': 'Tables cannot be held right now. '
            'Please try again soon.',
            'code': 'holds_unavailable',
        }
    assert not Booking.objects.exists()
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any('taking a hold' in record.message for record in errors)
    assert '127.0.0.1' not in caplog.text  # No server address in the log.


def test_without_redis_everything_else_works(
    restaurant, guest, redis_down, clock, caplog, fake_esewa
):
    tables = [make_table(restaurant, number) for number in range(1, 6)]
    staff = make_user('staff', restaurant)
    kept = held(restaurant, tables[0], client=client_for(guest))
    assert checkout(kept, guest).status_code == 200
    booking = Booking.objects.get()
    tables[1].deposit = 500
    tables[1].save()
    to_pay = unpaid(restaurant, tables[1], guest)
    held(restaurant, tables[4])
    redis_down()

    # Looking
    assert search()['count'] == 1
    floors = client_for().get(f'/api/v1/restaurants/{restaurant.slug}/floors/')
    assert len(floors.json()[0]['tables']) == 5
    assert mine(booking).status_code == 200
    assert by_link(booking).status_code == 200
    assert get(staff, 'bookings').status_code == 200
    view = get(staff, 'floor-state')
    assert view.status_code == 200
    assert view['X-Holds-Unavailable'] == 'true'

    # The same checkout again, a change, and paying
    assert checkout(kept, guest).json()['status'] == 'confirmed'
    changed = mine(
        booking,
        'change',
        table=str(tables[2].pk),
        version=2,
        max_refund_percent=50,
    )
    assert changed.status_code == 200, changed.data
    payment = started(to_pay)
    fake_esewa.pay(payment.reference)
    assert come_back(payment).json()['status'] == 'paid'
    to_pay.refresh_from_db()
    assert to_pay.status == 'confirmed'

    # Staff
    assert walk_in(staff, tables[3], minutes=30).status_code == 201
    assert block(staff, tables[4]).status_code == 201
    # The constraint still protects bookings.
    assert walk_in(staff, tables[3], minutes=30).status_code == 409
    clock.time = booking.starts_at
    assert staff_act(staff, booking, 'seat', version=3).status_code == 200
    assert 'saving a booking without checking the holds' in caplog.text


def test_the_floor_view_has_no_warning_with_redis(restaurant, table):
    held(restaurant, table, '11:00')
    staff = make_user('staff', restaurant)
    assert 'X-Holds-Unavailable' not in get(staff, 'floor-state')


def test_the_floor_view_shows_a_hold(restaurant, table, clock):
    clock.move(hours=1, minutes=30)  # 10:30
    booking = held(restaurant, table, '11:00')
    shown = floor(make_user('staff', restaurant))[1]
    assert shown['state'] == 'reserved_soon'
    assert shown['booking']['reference'] == booking['reference']
    assert shown['booking']['status'] == 'held'
    assert 'hold_token' not in str(shown)


def test_a_full_redis_refuses_new_holds(monkeypatch, restaurant, table):
    def full(*args, **kwargs):
        raise redis.exceptions.OutOfMemoryError('command not allowed')

    monkeypatch.setattr(holds, 'run_script', full)
    assert hold(restaurant, table).status_code == 503


# Settings


@pytest.mark.parametrize(
    'debug, url, result',
    [
        ('True', '', 'redis://127.0.0.1:6379/0'),
        ('False', '', 'REDIS_URL is missing'),
        ('False', 'redis://example.com:6379/3', 'redis://example.com:6379/3'),
    ],
)
def test_redis_url(debug, url, result):
    process = subprocess.run(
        [
            sys.executable,
            '-c',
            'from django.conf import settings; print(settings.REDIS_URL)',
        ],
        cwd=project_settings.BASE_DIR,
        env={
            **os.environ,
            'DJANGO_SETTINGS_MODULE': 'config.settings',
            'DEBUG': debug,
            'EMAIL_MODE': 'console',
            'REDIS_URL': url,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result in process.stdout + process.stderr
    assert (process.returncode == 0) is (result == process.stdout.strip())


def test_the_tests_refuse_the_normal_database():
    number = os.getenv('TEST_REDIS_DATABASE', '15')
    with pytest.raises(pytest.UsageError):
        redis_test_url(f'redis://127.0.0.1:6379/{number}')
