from rest_framework.throttling import SimpleRateThrottle


class HoldThrottle(SimpleRateThrottle):
    """Counts tries per account, or per IP address without a login."""

    scope = 'holds'  # The rate is in settings.py.

    def get_cache_key(self, request, view):
        if request.user and request.user.is_authenticated:
            person = f'user-{request.user.pk}'
        else:
            person = f'ip-{self.get_ident(request)}'
        return self.cache_format % {'scope': self.scope, 'ident': person}


class LinkThrottle(HoldThrottle):
    """Slows down anybody who tries to guess a secure link."""

    scope = 'links'


class PaymentThrottle(HoldThrottle):
    scope = 'payments'


class PaymentReturnThrottle(HoldThrottle):
    scope = 'payment-returns'
