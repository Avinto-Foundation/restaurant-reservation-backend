"""Load test of the live maps: many viewers, and the time until each hears.

How to run it (Windows or Linux)
--------------------------------
1. Set up the project as in the README: the packages, .env, PostgreSQL and
   Redis. The PostgreSQL user needs the "Create databases" permission.
2. Stop other programs that use much of this computer, and do not run it next
   to a live website: PostgreSQL and Redis are shared.
3. In the project folder, with the virtual environment active:

       python tools/live_load_test.py

   This runs both versions, in about a minute: 300 viewers alone, and 300
   viewers while 40 API requests at once keep the server busy.

       python tools/live_load_test.py --only alone
       python tools/live_load_test.py --only busy
       python tools/live_load_test.py --viewers 5 --requests 2    (a quick try)

The goal: every viewer hears about every change in less than 1 second. The
last line says PASSED or FAILED, and the exit code is 0 or 1.

What it uses
------------
- Its own server, on port 8100 (--port).
- Its own PostgreSQL database: the normal name plus "_live_load".
- Its own Redis database, number 14 (--redis-database).

It creates these and removes them at the end. It stops at once when one of them
is the normal one, or when it exists already and may belong to somebody else.
After a run that was cut off, add --clean to delete what it left.

On Linux each viewer needs an open file. If you see "Too many open files", run
"ulimit -n 4096" first.
"""

import argparse
import asyncio
import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import time as clock_time
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

PROJECT = Path(__file__).resolve().parent.parent
SITE = 'http://load-test.example'
SERVER_NAME = 'live-load-server'  # How PostgreSQL lists its connections.
GOAL_MS = 1000
TABLES = 20


def stop(message):
    raise SystemExit(f'Stopped: {message}')


def read_options():
    parser = argparse.ArgumentParser(description='Load test of the live maps.')
    parser.add_argument('--viewers', type=int, default=300)
    parser.add_argument('--requests', type=int, default=40)
    parser.add_argument('--only', choices=['alone', 'busy'])
    parser.add_argument('--port', type=int, default=8100)
    parser.add_argument('--redis-database', type=int, default=14)
    parser.add_argument(
        '--clean', action='store_true', help='delete what a cut-off run left'
    )
    options = parser.parse_args()
    if options.viewers < 1 or options.requests < 1:
        stop('--viewers and --requests must be at least 1.')
    if options.port == 8000:
        stop('port 8000 is for the normal website.')
    return options


def use_test_databases(options):
    """Point this process and its server away from the normal databases.

    Real environment variables win over .env, so nothing in .env changes.
    """
    from dotenv import load_dotenv

    load_dotenv(PROJECT / '.env')
    normal = os.getenv('DB_NAME', '').strip()
    if not normal:
        stop('DB_NAME is missing in .env.')
    name = f'{normal}_live_load'
    if len(name) > 63:
        stop('DB_NAME is too long to add "_live_load" to it.')

    redis_url = os.getenv('REDIS_URL', '').strip() or 'redis://127.0.0.1:6379/0'
    parts = urlsplit(redis_url)
    if parts.query:
        stop('REDIS_URL has options after "?", so its database is not clear.')
    number = parts.path.strip('/') or '0'
    if not number.isdigit() or int(number) == options.redis_database:
        stop(f'Redis database {number} is the normal one. Choose another.')

    os.environ.update(
        DJANGO_SETTINGS_MODULE='config.settings',
        DB_NAME=name,
        REDIS_URL=urlunsplit(parts._replace(path=f'/{options.redis_database}')),
        DEBUG='False',
        ALLOWED_HOSTS='127.0.0.1',
        CORS_ALLOWED_ORIGINS=SITE,
        NUM_PROXIES='0',
        LIVE_MAX_CONNECTIONS=str(options.viewers + 10),
        LIVE_MAX_PER_ADDRESS=str(options.viewers + 10),
        # No payment provider, no mail server and no background job is used.
        EMAIL_MODE='console',
        JOBS_REDIS_URL='memory://',
        STRIPE_SECRET_KEY='',
        STRIPE_WEBHOOK_SECRET='',
        ESEWA_PRODUCT_CODE='',
        ESEWA_SECRET_KEY='',
    )
    return normal, name


class Databases:
    """The two test databases. Created here, and removed at the end."""

    def __init__(self, normal, name, options):
        from django.conf import settings
        from django.db import connection

        from config.redis import client

        self.connection, self.redis, self.name = connection, client(), name
        used = settings.DATABASES['default']['NAME']
        number = self.redis.connection_pool.connection_kwargs.get('db')
        if used != name or used == normal or number != options.redis_database:
            stop('the settings do not use the test databases.')

        with connection._nodb_cursor() as cursor:
            cursor.execute(
                'SELECT 1 FROM pg_database WHERE datname = %s', [name]
            )
            exists = cursor.fetchone()
        if (exists or self.redis.dbsize()) and not options.clean:
            stop(
                f'PostgreSQL database "{name}" exists, or Redis database '
                f'{number} is not empty. If they are left from a run that was '
                'cut off, add --clean to delete them.'
            )

    def create(self):
        from django.core.management import call_command

        self.remove()
        with self.connection._nodb_cursor() as cursor:
            name = self.connection.ops.quote_name(self.name)
            cursor.execute(f'CREATE DATABASE {name}')
        call_command('migrate', verbosity=0)

    def remove(self):
        self.connection.close()
        self.connection.close_pool()
        with self.connection._nodb_cursor() as cursor:
            name = self.connection.ops.quote_name(self.name)
            cursor.execute(f'DROP DATABASE IF EXISTS {name} WITH (FORCE)')
        self.redis.flushdb()


def make_restaurant():
    from django.utils import timezone

    from accounts.models import User
    from layouts.models import Floor, Table
    from restaurants.models import Membership, OpeningPeriod, Restaurant

    restaurant = Restaurant.objects.create(
        name='Load test', is_published=True, layout_published_at=timezone.now()
    )
    for weekday in range(7):
        OpeningPeriod.objects.create(
            restaurant=restaurant,
            weekday=weekday,
            opens_at=clock_time(0),
            closes_at=clock_time(0),
        )
    floor = Floor.objects.create(restaurant=restaurant, name='G', position=1)
    tables = [
        Table.objects.create(
            floor=floor, number=n + 1, shape='round', x=1, y=1, width=1, height=1
        )
        for n in range(TABLES)
    ]
    user = User.objects.create_user(
        email='staff@example.com', full_name='Staff', role='staff'
    )
    Membership.objects.create(user=user, restaurant=restaurant, role='staff')
    return restaurant, tables, user


class Server:
    """uvicorn in its own process, started as the README says."""

    def __init__(self, port):
        self.port = port
        self.log = tempfile.TemporaryFile('w+', encoding='utf-8')

    def __enter__(self):
        # "localhost" can be either of these, so both must be free.
        for host in ('127.0.0.1', '::1'):
            try:
                socket.create_connection((host, self.port), timeout=1).close()
            except OSError:
                continue
            stop(f'port {self.port} is in use. Choose another with --port.')
        self.process = subprocess.Popen(
            [
                sys.executable, '-m', 'uvicorn', 'config.asgi:application',
                '--host', '127.0.0.1', '--port', str(self.port),
                '--no-proxy-headers', '--ws-max-size', '2048',
                '--no-access-log',
            ],
            cwd=PROJECT,
            env={**os.environ, 'PGAPPNAME': SERVER_NAME},
            stdout=self.log,
            stderr=self.log,
        )
        for _ in range(150):
            if self.process.poll() is not None:
                break
            try:
                self.get('/api/v1/cities/')
                return self
            except OSError:
                time.sleep(0.2)
        text = self.read_log()
        self.__exit__()
        stop(f'the server did not start.\n{text[-2000:]}')

    def __exit__(self, *error):
        self.process.terminate()
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()

    def get(self, path):
        url = f'http://127.0.0.1:{self.port}{path}'
        with urllib.request.urlopen(url, timeout=30) as answer:
            answer.read()
            return answer.status

    def read_log(self):
        self.log.flush()
        self.log.seek(0)
        return self.log.read()

    def count_errors(self):
        lines = self.read_log().splitlines()
        return sum('ERROR' in line or 'Traceback' in line for line in lines)


class ConnectionCounter(threading.Thread):
    """Looks again and again how many connections the server has."""

    def __init__(self):
        super().__init__(daemon=True)
        self.most = 0
        self.ended = threading.Event()

    def run(self):
        from django.db import connection

        try:
            while not self.ended.wait(0.2):
                with connection.cursor() as cursor:
                    cursor.execute(
                        'SELECT count(*) FROM pg_stat_activity '
                        'WHERE application_name = %s',
                        [SERVER_NAME],
                    )
                    self.most = max(self.most, cursor.fetchone()[0])
        finally:
            connection.close()


class Changes:
    """Blocks and unblocks tables, from this process and not the server's.

    So each message really travels through PostgreSQL and Redis.
    """

    def __init__(self, restaurant, tables, user):
        from bookings.changes import Actor, ActorKind

        self.restaurant, self.tables = restaurant, tables
        self.actor = Actor(ActorKind.TEAM, user)
        self.blocks = {}
        self.number = 0

    def make(self):
        """Change the next table. Return its id and the time of the commit."""
        from django.db import connection, transaction
        from django.utils import timezone

        from bookings import team_actions

        table = self.tables[self.number % len(self.tables)]
        self.number += 1
        committed = []
        try:
            with transaction.atomic():
                # The first to run after the commit, before the announcement.
                transaction.on_commit(
                    lambda: committed.append(time.perf_counter())
                )
                block = self.blocks.pop(table.pk, None)
                if block:
                    rows = self.restaurant.bookings.filter(pk=block.pk)
                    team_actions.unblock(rows, self.actor, block.version)
                else:
                    self.blocks[table.pk] = team_actions.block_table(
                        self.restaurant,
                        self.actor,
                        table=table.pk,
                        ends_at=timezone.now() + timedelta(hours=1),
                    )
            return str(table.pk), committed[0]
        finally:
            connection.close()


class Viewers:
    def __init__(self, count, url):
        self.count, self.url = count, url
        self.ready = 0
        self.heard = []  # (time, message)

    async def watch(self):
        from websockets.asyncio.client import connect

        async with connect(
            self.url, origin=SITE, compression=None, open_timeout=30
        ) as page:
            await page.send('{"type":"watch"}')
            first = json.loads(await page.recv())
            if first['type'] != 'state':
                raise RuntimeError(f'The first message was {first["type"]}.')
            self.ready += 1
            async for text in page:
                self.heard.append((time.perf_counter(), json.loads(text)))
        raise RuntimeError('The server closed a connection.')

    async def __aenter__(self):
        started = time.perf_counter()
        self.tasks = [
            asyncio.create_task(self.watch()) for _ in range(self.count)
        ]
        try:
            async with asyncio.timeout(60):
                while self.ready < self.count:
                    self.check()
                    await asyncio.sleep(0.01)
        except BaseException:
            await self.__aexit__()
            raise
        seconds = time.perf_counter() - started
        print(f'  {self.count} viewers had the full state after {seconds:.2f} s')
        return self

    async def __aexit__(self, *error):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def check(self):
        for task in self.tasks:
            if task.done():
                task.result()  # Raises what went wrong.

    async def measure(self, changes, count):
        """Make changes one by one. Return all delays, and how many are lost."""
        delays, lost = [], 0
        for _ in range(count):
            self.heard.clear()
            table, committed = await asyncio.to_thread(changes.make)
            deadline = time.perf_counter() + 10
            while True:
                times = [
                    at
                    for at, message in self.heard
                    if message['type'] == 'tables'
                    and message['tables'][0]['id'] == table
                ]
                if len(times) >= self.count or time.perf_counter() > deadline:
                    break
                self.check()
                await asyncio.sleep(0.005)
            lost += self.count - len(times)
            delays += [(at - committed) * 1000 for at in times]
            await asyncio.sleep(0.15)
        return sorted(delays), lost


def report(delays, lost):
    if delays:
        late = delays[max(int(len(delays) * 0.95) - 1, 0)]
        print(
            f'  {len(delays)} messages: median {statistics.median(delays):.0f} '
            f'ms, 95% under {late:.0f} ms, slowest {delays[-1]:.0f} ms'
        )
    print(f'  Messages that never came: {lost}')
    return bool(delays) and not lost and delays[-1] < GOAL_MS


async def alone(viewers, changes, server, options):
    print(f'\n{options.viewers} viewers alone')
    async with viewers:
        return report(*await viewers.measure(changes, 30))


async def busy(viewers, changes, server, options):
    print(f'\n{options.viewers} viewers and {options.requests} API requests at once')
    path = f'/api/v1/restaurants/{changes.restaurant.slug}/'
    answers, ended = [], threading.Event()

    def ask():
        while not ended.is_set():
            started = time.perf_counter()
            try:
                status = server.get(path)
            except urllib.error.HTTPError as error:
                status = error.code
            except OSError as error:
                status = type(error).__name__
            answers.append((status, time.perf_counter() - started))

    async with viewers:
        with ThreadPoolExecutor(options.requests) as pool:
            try:
                for _ in range(options.requests):
                    pool.submit(ask)
                await asyncio.sleep(1)
                good = report(*await viewers.measure(changes, 20))
            finally:
                ended.set()
    codes = Counter(status for status, _ in answers)
    middle = statistics.median(seconds for _, seconds in answers) * 1000
    print(f'  API answers {dict(codes)}, median {middle:.0f} ms')
    return good and set(codes) == {200}


def run(options):
    restaurant, tables, user = make_restaurant()
    changes = Changes(restaurant, tables, user)
    good = True
    with Server(options.port) as server:
        counter = ConnectionCounter()
        counter.start()
        address = f'ws://127.0.0.1:{options.port}'
        url = f'{address}/ws/v1/restaurants/{restaurant.slug}/live/'
        try:
            for version in (alone, busy):
                if options.only in (None, version.__name__):
                    viewers = Viewers(options.viewers, url)
                    good &= asyncio.run(
                        version(viewers, changes, server, options)
                    )
        finally:
            counter.ended.set()
            counter.join()
        errors = server.count_errors()
        print(f'\nMost PostgreSQL connections of the server: {counter.most}')
        print(f'Errors in the log of the server: {errors}')
        if errors:
            print(server.read_log()[-3000:])
    return good and not errors


def main():
    options = read_options()
    normal, name = use_test_databases(options)
    sys.path.insert(0, str(PROJECT))
    import django

    django.setup()
    databases = Databases(normal, name, options)
    try:
        databases.create()
        good = run(options)
    finally:
        databases.remove()
    print(f'\n{"PASSED" if good else "FAILED"}: the goal is under 1 second.')
    return 0 if good else 1


if __name__ == '__main__':
    sys.exit(main())
