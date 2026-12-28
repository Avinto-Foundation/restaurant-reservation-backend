"""Copies of what rarely changes: published layouts and booking rules.

Free tables are never kept here. They come from PostgreSQL and the holds.

Every restaurant has a random version in Redis, and a copy counts only while
it carries that version. A change replaces the version after its commit. The
version is read before the data, so a slow reader who still has the old data
stores it with the old version, and nobody uses it.
"""

import pickle
from uuid import uuid4

from config.redis import (
    RedisError,
    after_commit,
    client,
    log_failure,
    run_script,
)

# Only a safety net, for a change that is made while Redis is down.
KEEP_SECONDS = 5 * 60

# Compare the versions inside Redis, so a copy costs one round trip.
READ_COPY = """
local copy = redis.call('HMGET', KEYS[1], 'restaurant', 'version', 'value')
if not copy[1] then return false end
local version = redis.call('GET', 'restaurant-version:' .. copy[1])
if version ~= copy[2] then return false end
return copy[3]
"""


def version_key(restaurant_id):
    return f'restaurant-version:{restaurant_id}'


def forget(restaurant_id):
    """Call this after changing a restaurant, its rules or its layout."""

    def replace_version():
        try:
            client().set(version_key(restaurant_id), uuid4().hex)
        except RedisError as error:
            log_failure('clearing a restaurant from the cache', error)

    after_commit(replace_version)


def remember(name, slug, find_id, load):
    """Return load(), or its copy.

    find_id gives the restaurant's id, or raises a 404, which is not kept.
    Without Redis everything comes from PostgreSQL.
    """
    key = f'{name}:{slug}'
    try:
        copy = run_script(READ_COPY, [key], [])
    except RedisError as error:
        log_failure('reading the cache', error)
        return load()
    if copy:
        return pickle.loads(copy)

    restaurant_id = find_id()
    try:
        where = version_key(restaurant_id)
        client().set(where, uuid4().hex, nx=True)
        version = client().get(where)
    except RedisError as error:
        log_failure('reading the cache', error)
        return load()
    value = load()
    copy = {
        'restaurant': restaurant_id,
        'version': version,
        'value': pickle.dumps(value),
    }
    try:
        pipeline = client().pipeline()
        pipeline.hset(key, mapping=copy)
        pipeline.expire(key, KEEP_SECONDS)
        pipeline.execute()
    except RedisError as error:
        log_failure('writing the cache', error)
    return value
