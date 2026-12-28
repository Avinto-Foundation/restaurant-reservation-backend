"""Checks of the payment settings. settings.py uses them at every start.

This is a test project, so a live key or address stops the server. The errors
never repeat the value, because it can be a secret.
"""

from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured

ESEWA_SANDBOX_HOSTS = {
    'rc-epay.esewa.com.np',
    'rc.esewa.com.np',
    'uat.esewa.com.np',
}


def check_stripe_secret_key(key):
    if key and not key.startswith(('sk_test_', 'rk_test_')):
        raise ImproperlyConfigured(
            'STRIPE_SECRET_KEY must be a test key. It starts with sk_test_ '
            'or rk_test_.'
        )
    return key


def check_stripe_webhook_secret(secret):
    if secret and not secret.startswith('whsec_'):
        raise ImproperlyConfigured(
            'STRIPE_WEBHOOK_SECRET must start with whsec_.'
        )
    return secret


def check_esewa_status_url(url):
    """Only https and exactly a known host, with no port or login in it."""
    try:
        parts = urlsplit(url)
    except ValueError:
        parts = None
    if (
        parts is None
        or parts.scheme != 'https'
        or parts.netloc.lower() not in ESEWA_SANDBOX_HOSTS
        or parts.query
        or parts.fragment
    ):
        hosts = ', '.join(sorted(ESEWA_SANDBOX_HOSTS))
        raise ImproperlyConfigured(
            f'ESEWA_STATUS_URL must be an https address on one of these '
            f'sandbox hosts: {hosts}.'
        )
    return url
