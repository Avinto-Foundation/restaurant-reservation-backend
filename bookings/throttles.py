from uuid import uuid4

from rest_framework.throttling import SimpleRateThrottle

from config.redis import RedisError, log_failure, run_script

# Count and compare in one step, so several server processes together never
# allow more than the limit. Redis's own clock is used, because the servers'
# clocks can differ. The answer is the waiting time, or -1 for "go on".
COUNT = """
local time = redis.call('TIME')
local now = time[1] * 1000 + math.floor(time[2] / 1000)
local limit, window = tonumber(ARGV[1]), tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
if redis.call('ZCARD', KEYS[1]) >= limit then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  return math.max(oldest[2] + window - now, 0)
end
redis.call('ZADD', KEYS[1], now, ARGV[3])
redis.call('PEXPIRE', KEYS[1], window)
return -1
"""


class HoldThrottle(SimpleRateThrottle):
    """Counts tries per account, or per IP address without a login.

    Without Redis nobody is refused here, and the log gets an error. Payments
    and links must go on, and holds are refused anyway.
    """

    scope = 'holds'  # The rate is in settings.py.
    waiting_ms = None

    def get_cache_key(self, request, view):
        if request.user and request.user.is_authenticated:
            person = f'user-{request.user.pk}'
        else:
            person = f'ip-{self.get_ident(request)}'
        return self.cache_format % {'scope': self.scope, 'ident': person}

    def allow_request(self, request, view):
        key = self.get_cache_key(request, view)
        args = [self.num_requests, self.duration * 1000, uuid4().hex]
        try:
            self.waiting_ms = run_script(COUNT, [key], args)
        except RedisError as error:
            log_failure(f'counting the requests for {self.scope}', error)
            return True
        return self.waiting_ms < 0

    def wait(self):
        return self.waiting_ms / 1000


class LinkThrottle(HoldThrottle):
    """Slows down anybody who tries to guess a secure link."""

    scope = 'links'


class PaymentThrottle(HoldThrottle):
    scope = 'payments'


class PaymentReturnThrottle(HoldThrottle):
    scope = 'payment-returns'
