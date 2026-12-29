"""Tells every server process that something changed in a restaurant.

The message is only the restaurant's id. Each process reads the new state
itself, see rooms.py. So nothing private passes through here, and a message
that comes twice or late does no harm.
"""

from config.redis import RedisError, after_commit, client, log_failure


def channel(restaurant_id):
    # Redis sends messages across its numbered databases. With the number in
    # the name, tests never reach the server.
    number = client().connection_pool.connection_kwargs.get('db') or 0
    return f'live:{number}:{restaurant_id}'


def announce(restaurant_id):
    """Call this after changing what keeps a table. Sent after the commit.

    Without Redis only the log gets an error. The change itself is saved.
    """

    def publish():
        try:
            client().publish(channel(restaurant_id), '')
        except RedisError as error:
            log_failure('announcing a change to the live maps', error)

    after_commit(publish)
