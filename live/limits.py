"""How many WebSockets are open, in this server process."""

from collections import Counter
from types import SimpleNamespace

from django.conf import settings
from rest_framework.throttling import BaseThrottle

open_by_address = Counter()


def address_of(scope):
    """The viewer's IP address, by the same NUM_PROXIES rule as the API."""
    forwarded = [
        value.decode('latin1')
        for name, value in scope['headers']
        if name == b'x-forwarded-for'
    ]
    client = scope.get('client') or ('unknown',)
    request = SimpleNamespace(
        headers={'x-forwarded-for': ','.join(forwarded)} if forwarded else {},
        META={'REMOTE_ADDR': client[0]},
    )
    return BaseThrottle().get_ident(request)


def enter(address):
    """Count this connection, or return False when there are too many."""
    if (
        open_by_address.total() >= settings.LIVE_MAX_CONNECTIONS
        or open_by_address[address] >= settings.LIVE_MAX_PER_ADDRESS
    ):
        return False
    open_by_address[address] += 1
    return True


def leave(address):
    open_by_address[address] -= 1
    if open_by_address[address] <= 0:
        del open_by_address[address]
