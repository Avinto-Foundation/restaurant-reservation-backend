"""The connection to Redis, shared by the holds, the cache and the limits.

Redis holds only what may be lost: holds of a few minutes, copies of data in
PostgreSQL, and counters. Everything else belongs in PostgreSQL.
"""

import functools
import logging

import redis
from django.conf import settings
from django.db import transaction
from redis.backoff import NoBackoff
from redis.exceptions import RedisError  # noqa: F401 (others import it here)
from redis.retry import Retry

logger = logging.getLogger(__name__)


@functools.cache
def client_for(url):
    # Short and without a second try: a guest, and sometimes a locked table
    # in PostgreSQL, waits for the answer.
    pool = redis.BlockingConnectionPool.from_url(
        url,
        # In a rush, requests wait a moment for one of these connections. The
        # normal pool would refuse them, although Redis is fine.
        max_connections=50,
        timeout=2,
        socket_connect_timeout=0.5,
        socket_timeout=1,
        retry=Retry(NoBackoff(), 0),
    )
    return redis.Redis(connection_pool=pool)


def client():
    return client_for(settings.REDIS_URL)


@functools.cache
def script_for(url, text):
    return client_for(url).register_script(text)


def run_script(text, keys, args):
    """Run Lua inside Redis. Nothing else runs there meanwhile."""
    return script_for(settings.REDIS_URL, text)(keys=keys, args=args)


def log_failure(what, error):
    # Not the error's text: it can name the server.
    logger.error('Redis failed (%s): %s', type(error).__name__, what)


def after_commit(action):
    """robust: the change is saved already, so an error is only logged."""
    transaction.on_commit(action, robust=True)
