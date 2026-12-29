import os
from urllib.parse import urlsplit, urlunsplit

import pytest
import requests
from django.conf import settings as project_settings
from django.db.models import QuerySet

from bookings import holds as holds_module
from bookings import services
from config import redis as redis_module
from config.celery import app as celery_app
from live import publish as publish_module
from mails import outbox, sending
from restaurants import cache as cache_module

# Jobs of tests stay in this process. A worker of the real website never sees
# them, whatever is in .env.
celery_app.conf.broker_url = 'memory://'

# Never the database that the server uses. The tests empty this one. Several
# test runs at the same time each need their own number.
TEST_DATABASE = '/' + os.getenv('TEST_REDIS_DATABASE', '15')


def redis_test_url(normal):
    parts = urlsplit(normal)
    if (parts.path.strip('/') or '0') == TEST_DATABASE[1:]:
        raise pytest.UsageError(
            f'REDIS_URL points to database {TEST_DATABASE[1:]}, which the '
            'tests empty. Use another number.'
        )
    return urlunsplit(parts._replace(path=TEST_DATABASE))


@pytest.fixture(autouse=True)
def fast_password_hashing(settings):
    """Real hashing is slow on purpose. Tests use a quick one instead."""
    settings.PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']


@pytest.fixture(scope='session')
def test_redis_url():
    return redis_test_url(project_settings.REDIS_URL)


@pytest.fixture(autouse=True)
def empty_redis(settings, test_redis_url):
    """Every test starts without holds, copies and counted requests."""
    settings.REDIS_URL = test_redis_url
    redis_module.client().flushdb()


@pytest.fixture(autouse=True)
def commit_at_once(request, monkeypatch):
    """Most tests run in a transaction that never commits.

    There, what waits for the commit runs immediately. Tests with
    transaction=True really commit, so they use the real thing.
    """
    marker = request.node.get_closest_marker('django_db')
    if marker and marker.kwargs.get('transaction'):
        return
    for module in (services, holds_module, cache_module, publish_module):
        monkeypatch.setattr(module, 'after_commit', lambda action: action())


@pytest.fixture(autouse=True)
def updates_clear_the_cache(monkeypatch):
    """Tests change rows with update(), which sends no signal.

    Our own code never does that with anything that is in the cache.
    """
    real = QuerySet.update

    def update(self, **values):
        changed = real(self, **values)
        if self.model._meta.app_label in ('restaurants', 'layouts'):
            client = redis_module.client()
            for key in client.scan_iter('restaurant-version:*'):
                client.delete(key)
        return changed

    monkeypatch.setattr(QuerySet, 'update', update)


@pytest.fixture(autouse=True)
def no_worker(settings, monkeypatch):
    """Emails are saved, but nobody sends them. pytest-django makes sure that
    no test can reach a mail server."""
    settings.JOBS_REDIS_URL = 'memory://'
    settings.EMAIL_MODE = 'smtp'
    settings.EMAIL_DAILY_LIMIT = 400
    settings.EMAIL_PER_MINUTE = 20
    monkeypatch.setattr(outbox, 'tell_worker', lambda: None)


@pytest.fixture
def worker(no_worker, monkeypatch):
    """A worker that sends at once, also to the reserved test addresses."""
    monkeypatch.setattr(sending, 'is_reserved', lambda address: False)
    monkeypatch.setattr(outbox, 'tell_worker', sending.send_waiting)


@pytest.fixture(autouse=True)
def no_real_payments(settings, monkeypatch):
    """No test uses the keys in .env or reaches a payment provider."""
    settings.STRIPE_SECRET_KEY = settings.STRIPE_WEBHOOK_SECRET = ''
    settings.ESEWA_PRODUCT_CODE = settings.ESEWA_SECRET_KEY = ''

    def refuse(*args, **kwargs):
        raise AssertionError('A test tried to use the network.')

    monkeypatch.setattr(requests.Session, 'request', refuse)
