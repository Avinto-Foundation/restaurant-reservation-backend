"""Saving an email together with the change that caused it.

PostgreSQL holds every email that must go out. The worker sends it, see
sending.py. Redis only tells the worker to look now and not a minute later.
"""

import logging

from django.conf import settings
from django.utils import timezone

from config.redis import after_commit, client_for

from .models import OutgoingEmail

logger = logging.getLogger(__name__)


def save_email(
    kind,
    key,
    booking,
    *,
    title,
    subject,
    before=(),
    rows=(),
    after=(),
    link='',
    button='',
    payment=None,
):
    """Call this inside the transaction of the change.

    Both are saved or neither. The same kind and key again changes nothing.
    "rows" are pairs of a name and a value; "link" is "booking", "offer" or
    empty.
    """
    if not booking.contact_email:
        return
    now = timezone.now()
    email = OutgoingEmail(
        key=f'{kind}:{key}',
        kind=kind,
        booking=booking,
        payment=payment,
        recipient=booking.contact_email,
        # A line break in a subject is refused, so turn it into a space.
        subject=' '.join(subject.split())[:255],
        content={
            'title': title,
            'name': booking.contact_name,
            'before': [str(text) for text in before],
            'rows': [[name, str(value)] for name, value in rows],
            'after': [str(text) for text in after],
            'link': link,
            'button': button,
        },
        created_at=now,
        next_try_at=now,
    )
    OutgoingEmail.objects.bulk_create([email], ignore_conflicts=True)
    after_commit(tell_worker)


def tell_worker():
    """Without Redis only the log gets an error. The email is saved."""
    from .tasks import send_emails

    try:
        # Celery needs 4 seconds to notice that Redis is down. This connection
        # needs half a second, and the guest is waiting.
        if settings.JOBS_REDIS_URL.startswith('redis'):
            client_for(settings.JOBS_REDIS_URL).ping()
        # Once, without waiting for a Redis that is down. It may expire,
        # because the schedule looks every minute anyway.
        send_emails.apply_async(retry=False, expires=60)
    except Exception as error:
        logger.error(
            'The worker could not be told about an email: %s',
            type(error).__name__,
        )
