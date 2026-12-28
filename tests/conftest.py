import pytest
import requests
from django.core.cache import cache


@pytest.fixture(autouse=True)
def fast_password_hashing(settings):
    """Real hashing is slow on purpose. Tests use a quick one instead."""
    settings.PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']


@pytest.fixture(autouse=True)
def forget_earlier_requests():
    """The rate limit counts in the cache. Start every test from zero."""
    cache.clear()


@pytest.fixture(autouse=True)
def no_real_payments(settings, monkeypatch):
    """No test uses the keys in .env or reaches a payment provider."""
    settings.STRIPE_SECRET_KEY = settings.STRIPE_WEBHOOK_SECRET = ''
    settings.ESEWA_PRODUCT_CODE = settings.ESEWA_SECRET_KEY = ''

    def refuse(*args, **kwargs):
        raise AssertionError('A test tried to use the network.')

    monkeypatch.setattr(requests.Session, 'request', refuse)
