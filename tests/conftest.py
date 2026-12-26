import pytest
from django.core.cache import cache


@pytest.fixture(autouse=True)
def fast_password_hashing(settings):
    """Real hashing is slow on purpose. Tests use a quick one instead."""
    settings.PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']


@pytest.fixture(autouse=True)
def forget_earlier_requests():
    """The rate limit counts in the cache. Start every test from zero."""
    cache.clear()
