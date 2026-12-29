"""The only place that changes a booking, or saves a hold as a booking.

It checks the status change, raises the version and writes the audit record.
The caller locks the booking first and uses a transaction.
"""

from datetime import datetime
from decimal import Decimal
from typing import NamedTuple

from django.contrib.auth.models import AbstractBaseUser
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException

from live.publish import announce

from .models import Booking, BookingEvent

Status = Booking.Status
ActorKind = BookingEvent.ActorKind

# From each status to the ones that may follow it. The others are final.
NEXT_STATUS = {
    Status.HELD: {
        Status.PENDING_PAYMENT,
        Status.CONFIRMED,
        Status.EXPIRED,
        Status.RELEASED,
    },
    Status.PENDING_PAYMENT: {
        Status.CONFIRMED,
        Status.PAYMENT_FAILED,
        Status.CANCELLED,
        Status.EXPIRED,
    },
    Status.PAYMENT_FAILED: {
        Status.PENDING_PAYMENT,
        Status.CONFIRMED,
        Status.CANCELLED,
        Status.EXPIRED,
    },
    # Only payments/results.py does this, for a verified late payment.
    Status.EXPIRED: {Status.CONFIRMED},
    Status.CONFIRMED: {Status.SEATED, Status.CANCELLED, Status.NO_SHOW},
    Status.SEATED: {Status.COMPLETED},
    Status.BLOCKED: {Status.RELEASED},
}

# The audit record says that these changed, but does not copy them.
PERSONAL = {'contact_name', 'contact_email', 'contact_phone', 'notes'}


class BookingConflict(APIException):
    """A 409 answer with a code that the frontend can check."""

    status_code = status.HTTP_409_CONFLICT

    def __init__(self, message, code, **extra):
        super().__init__(message, code)
        self.detail = {'detail': message, 'code': code, **extra}


class Actor(NamedTuple):
    """Who makes a change."""

    kind: ActorKind
    user: AbstractBaseUser | None = None


SYSTEM = Actor(ActorKind.SYSTEM)


def latest(booking, actor):
    """The booking as this person may see it."""
    from .serializers import BookingSerializer, TeamBookingSerializer

    team = actor.kind == ActorKind.TEAM
    serializer = TeamBookingSerializer if team else BookingSerializer
    return serializer(booking).data


def check_version(booking, version, actor):
    if booking.version != version:
        raise BookingConflict(
            'This booking has changed since you loaded it.',
            'stale',
            booking=latest(booking, actor),
        )


def check_status_change(booking, new_status, actor):
    if new_status not in NEXT_STATUS.get(booking.status, ()):
        raise BookingConflict(
            f'A booking that is {booking.status} cannot become {new_status}.',
            'invalid_status',
            booking=latest(booking, actor),
        )


def to_json(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    return str(getattr(value, 'pk', value))


def record(booking, actor, action, changes=None):
    BookingEvent.objects.create(
        booking=booking,
        actor_kind=actor.kind,
        actor=actor.user,
        actor_email=actor.user.email if actor.user else '',
        action=action,
        changes=changes or {},
        created_at=timezone.now(),
    )
    # Every change of a booking or block comes through here.
    announce(booking.restaurant_id)


def change(booking, actor, action, **fields):
    """Set these fields, raise the version and write the audit record."""
    if 'status' in fields:
        check_status_change(booking, fields['status'], actor)

    changes = {}
    for name, value in fields.items():
        old = getattr(booking, name)
        if old != value:
            changes[name] = (
                'changed'
                if name in PERSONAL
                else [to_json(old), to_json(value)]
            )
            setattr(booking, name, value)
    booking.version += 1
    if booking.pk is None:  # A hold from Redis becomes a booking.
        booking.save(force_insert=True)
    else:
        booking.save(update_fields=[*fields, 'version'])
    record(booking, actor, action, changes)
    return booking
