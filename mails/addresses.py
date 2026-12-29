"""Addresses that belong to nobody, kept free for examples and tests.

https://www.rfc-editor.org/rfc/rfc2606 and rfc6761
"""

RESERVED = {
    'example.com',
    'example.net',
    'example.org',
    'example',
    'test',
    'invalid',
    'localhost',
}


def is_reserved(address):
    """Also for every name below one of these, such as mail.example.com."""
    domain = address.rpartition('@')[2].strip().rstrip('.').lower()
    parts = domain.split('.')
    return any('.'.join(parts[i:]) in RESERVED for i in range(len(parts)))
