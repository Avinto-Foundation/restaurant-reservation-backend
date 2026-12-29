"""Sends the saved emails. The worker and the command send_emails use this.

An email is taken first: its row says "sending" before the mail server hears
of it. So two workers never send the same one. When the server says no, or
cannot be reached, it certainly did not go out and is tried again. When the
connection breaks while the server takes it, it becomes "unclear" and waits
for a person.
"""

import logging
import re
import smtplib
import time
from datetime import timedelta

from django.conf import settings
from django.core.mail import mailers
from django.db import connection, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from bookings.models import Booking

from .addresses import is_reserved
from .models import OutgoingEmail
from .writing import write_message

logger = logging.getLogger(__name__)

Kind = OutgoingEmail.Kind
Status = OutgoingEmail.Status

SMTP = 'smtp'
# After the first, second, ... failed try. After the last one it is "failed".
WAITS = [
    timedelta(minutes=1),
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(hours=1),
    timedelta(hours=4),
    timedelta(hours=12),
    timedelta(hours=24),
]
# A try that takes longer than this was interrupted, such as by a restart.
STUCK_AFTER = timedelta(minutes=10)
# The rest of the worker stays free for payments and refunds.
MOST_AT_ONCE = 2
KEEP_CONTENT = timedelta(days=30)

# The mail server says that we sent too much. Gmail uses these two:
# https://support.google.com/a/answer/3726730
TOO_MUCH = re.compile(r'\b(5\.4\.5|4\.7\.28)\b')
LIMIT = 'The mail server says: too many emails'
LIMIT_WAIT = timedelta(hours=1)

# Any number, but always the same one, for one lock in PostgreSQL.
LOCK = 2_906_001


class NotSent(Exception):
    """It certainly did not go out."""

    def __init__(self, error, final=False, limit=False):
        super().__init__(error)
        self.final = final
        self.limit = limit


# Taking an email


def is_outdated(email):
    """Would this email be wrong or useless by now?"""
    from bookings.emails import reminder_key
    from payments.models import TableOffer

    booking, now = email.booking, timezone.now()
    if email.kind == Kind.REMINDER:
        return (
            booking.status != Booking.Status.CONFIRMED
            or booking.starts_at <= now
            or email.key != f'{Kind.REMINDER}:{reminder_key(booking)}'
        )
    if email.kind == Kind.PAYMENT_FAILED:
        return (
            booking.status != Booking.Status.PAYMENT_FAILED
            or booking.hold_expires_at <= now
        )
    if email.kind == Kind.CHOOSE_TABLE:
        offer = email.payment.offer
        return offer.status != TableOffer.Status.OPEN or offer.expires_at <= now
    return False


def must_slow_down(now):
    """Is one of our limits reached, or did the mail server complain?"""
    if OutgoingEmail.objects.filter(
        status=Status.WAITING, error=LIMIT, next_try_at__gt=now
    ).exists():
        return True
    went_out = OutgoingEmail.objects.filter(
        mode=SMTP, status__in=[Status.SENDING, Status.SENT, Status.UNCLEAR]
    )
    return any(
        limit
        and went_out.filter(last_try_at__gt=now - period).count() >= limit
        for limit, period in (
            (settings.EMAIL_PER_MINUTE, timedelta(minutes=1)),
            (settings.EMAIL_DAILY_LIMIT, timedelta(hours=24)),
        )
    )


@transaction.atomic
def take_next():
    """Return the next email as "sending" or "skipped", or None."""
    with connection.cursor() as cursor:
        # One at a time, or two workers could both see the last free place.
        cursor.execute('SELECT pg_advisory_xact_lock(%s)', [LOCK])
    now = timezone.now()
    emails = OutgoingEmail.objects
    if emails.filter(status=Status.SENDING).count() >= MOST_AT_ONCE:
        return None
    # "Confirmed" must not arrive after "cancelled".
    earlier = emails.filter(
        booking=OuterRef('booking'),
        pk__lt=OuterRef('pk'),
        status__in=OutgoingEmail.UNSENT,
    )
    email = (
        emails.filter(status=Status.WAITING, next_try_at__lte=now)
        .exclude(Exists(earlier))
        .select_related('booking', 'payment__offer')
        .order_by('pk')
        .first()
    )
    if email is None:
        return None
    email.mode = settings.EMAIL_MODE
    email.last_try_at = now
    reason = (
        'A reserved test address'
        if is_reserved(email.recipient)
        else 'Out of date'
        if is_outdated(email)
        else ''
    )
    if reason:
        email.status, email.error = Status.SKIPPED, reason
        email.finished_at = now
    elif email.mode == SMTP and must_slow_down(now):
        return None
    else:
        email.status = Status.SENDING
        email.attempts += 1
    email.save()
    return email


# Sending it


def describe(error):
    """The kind of error and its numbers. The text can have an address."""
    parts = [type(error).__name__]
    code, text = code_and_text(error)
    if code:
        parts.append(str(code))
        detail = re.match(r'\s*([245]\.\d{1,3}\.\d{1,3})\b', text)
        if detail:
            parts.append(detail[1])
    return ' '.join(parts)[:100]


def code_and_text(error):
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        # Every email has one recipient.
        code, text = next(iter(error.recipients.values()), (0, b''))
    elif isinstance(error, smtplib.SMTPResponseException):
        code, text = error.smtp_code, error.smtp_error
    else:
        return 0, ''
    if isinstance(text, bytes):
        text = text.decode('utf-8', 'replace')
    return code, str(text)


def said_no(error):
    """The mail server answered, and it refused."""
    code, text = code_and_text(error)
    limit = bool(TOO_MUCH.search(text))
    # 4xx means "not now", 5xx means "never".
    return NotSent(describe(error), final=code >= 500 and not limit, limit=limit)


def send(email):
    """Send it now. Raises NotSent, or any other error when it is unclear."""
    try:
        message = write_message(email, with_html=email.mode == SMTP)
        server = mailers.default
    except Exception as error:
        raise NotSent(describe(error)) from error
    try:
        # First only connect and log in. An error here is never the fault of
        # this email, so it is always tried again.
        server.open()
    except Exception as error:
        limit = said_no(error).limit
        raise NotSent(describe(error), limit=limit) from error
    try:
        server.send_messages([message])
    except (
        smtplib.SMTPResponseException,
        smtplib.SMTPRecipientsRefused,
    ) as error:
        raise said_no(error) from error
    finally:
        try:
            server.close()
        except Exception:
            pass  # It has the email already, or has refused it.


def finish(email, status, error='', **fields):
    """Save the result, unless somebody else has decided meanwhile."""
    now = timezone.now()
    if status != Status.WAITING:
        fields['finished_at'] = now
    OutgoingEmail.objects.filter(
        pk=email.pk, status=Status.SENDING, last_try_at=email.last_try_at
    ).update(status=status, error=error, **fields)
    if error:
        logger.error('Email %s is %s: %s', email.pk, status, error)


def try_to_send(email):
    now = timezone.now()
    try:
        send(email)
    except NotSent as problem:
        error = str(problem)
        if problem.limit:
            # Not a failed try: everything waits, and nothing gives up.
            finish(
                email,
                Status.WAITING,
                LIMIT,
                attempts=email.attempts - 1,
                next_try_at=now + LIMIT_WAIT,
            )
        elif problem.final or email.attempts > len(WAITS):
            finish(email, Status.FAILED, error)
        else:
            wait = WAITS[email.attempts - 1]
            finish(email, Status.WAITING, error, next_try_at=now + wait)
    except Exception as error:
        finish(email, Status.UNCLEAR, describe(error))
    else:
        finish(email, Status.SENT)


def find_interrupted():
    """A worker that stopped while sending cannot say what became of it."""
    now = timezone.now()
    return OutgoingEmail.objects.filter(
        status=Status.SENDING, last_try_at__lte=now - STUCK_AFTER
    ).update(
        status=Status.UNCLEAR, error='The worker was interrupted', finished_at=now
    )


def send_waiting(seconds=45):
    """Send what is due, for at most this long. Return how many were taken."""
    find_interrupted()
    ends = time.monotonic() + seconds
    taken = 0
    while time.monotonic() < ends:
        email = take_next()
        if email is None:
            break
        taken += 1
        if email.status == Status.SENDING:
            try_to_send(email)
        elif email.mode != SMTP and email.error != 'Out of date':
            show(email)
    return taken


def show(email):
    """In the console, emails to test addresses can be read too."""
    try:
        send(email)
    except Exception as error:
        logger.error('Email %s cannot be shown: %s', email.pk, describe(error))


# Forgetting


def forget_old_content():
    """Empty what was sent or skipped 30 days ago. The row itself stays."""
    old = OutgoingEmail.objects.filter(
        status__in=[Status.SENT, Status.SKIPPED],
        finished_at__lte=timezone.now() - KEEP_CONTENT,
    ).exclude(recipient='')
    return old.update(recipient='', subject='', content={})
