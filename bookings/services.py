"""Everything that changes a booking.

Each change is one transaction that locks the table first, so changes to one
table take turns. The database constraint no_overlapping_bookings is the final
protection, also against code that forgets to lock.
"""

import hashlib
import secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import (
    APIException,
    NotFound,
    PermissionDenied,
    ValidationError,
)

from layouts.models import Table

from .availability import (
    ANY_TABLE,
    active_bookings,
    free_tables,
    is_suitable,
    overlapping,
    similar_tables,
    table_deposit,
)
from .models import Booking
from .schedule import find_slot
from .serializers import TableSerializer

HOLD_TIME = timedelta(minutes=3)
EXTRA_TIME = timedelta(minutes=3)
# From the start of the hold until the payment.
CHECKOUT_TIME = timedelta(minutes=10)

# No 0, O, 1, I or L, because people mix them up.
REFERENCE_LETTERS = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'

Status = Booking.Status


class BookingConflict(APIException):
    """A 409 answer with a code that the frontend can check."""

    status_code = status.HTTP_409_CONFLICT

    def __init__(self, message, code, **extra):
        super().__init__(message, code)
        self.detail = {'detail': message, 'code': code, **extra}


class TableTaken(Exception):
    """Only used in this file. create_hold turns it into a 409."""


def table_taken_answer(message, tables, restaurant):
    context = {'restaurant': restaurant}
    return BookingConflict(
        message,
        'table_taken',
        alternatives=TableSerializer(tables, many=True, context=context).data,
    )


def hold_expired():
    return BookingConflict(
        'This hold has expired. Please choose a table again.', 'hold_expired'
    )


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def new_reference():
    code = ''.join(secrets.choice(REFERENCE_LETTERS) for _ in range(4))
    return f'SWT-{code}'


def lock_tables(table_ids):
    """Lock in id order, so two requests cannot wait for each other.

    no_key: other rows may still be linked to a locked table. Without it, a
    photo upload and a new hold could wait for each other.
    """
    tables = Table.objects.select_for_update(no_key=True, of=('self',))
    return list(tables.filter(pk__in=table_ids).order_by('pk'))


# Making a hold


def old_holds(restaurant, user, old_token):
    """This person's holds here: from their login, their old token, or both."""
    mine = Q()
    if user:
        mine |= Q(user=user)
    if old_token:
        mine |= Q(hold_token_hash=hash_token(old_token))
    if not mine:
        return Booking.objects.none()
    return Booking.objects.filter(
        mine, restaurant=restaurant, status=Status.HELD
    )


def create_hold(
    restaurant, *, table, date, time, party_size, user=None, old_token=''
):
    """Hold a table and return the booking and its secret token.

    If this fails, the person keeps the hold they already had.
    """
    slot = find_slot(restaurant, date, time, party_size)
    if slot is None:
        raise ValidationError(
            {
                'time': [
                    'This time cannot be booked. '
                    'Choose one of the available slots.'
                ]
            }
        )

    if table == ANY_TABLE:
        # Their own old hold is released, so its table counts as free.
        mine = list(
            old_holds(restaurant, user, old_token).values_list('pk', flat=True)
        )
        for choice in free_tables(restaurant, slot, party_size, ignore=mine):
            try:
                return hold_table(choice, slot, party_size, user, old_token)
            except TableTaken:
                continue  # Somebody was faster. Try the next table.
        raise table_taken_answer(
            'No suitable table is free at this time.', [], restaurant
        )

    wanted = (
        restaurant.tables.select_related('zone').filter(pk=table).first()
    )
    if wanted is None:
        raise ValidationError({'table': ['This restaurant has no such table.']})
    if not is_suitable(wanted, party_size):
        raise ValidationError(
            {
                'party_size': [
                    f'This table is for {wanted.min_guests} to '
                    f'{wanted.max_guests} guests.'
                ]
            }
        )
    try:
        return hold_table(wanted, slot, party_size, user, old_token)
    except TableTaken:
        raise table_taken_answer(
            'This table has just been taken.',
            similar_tables(wanted, restaurant, slot, party_size),
            restaurant,
        )


@transaction.atomic
def hold_table(table, slot, party_size, user, old_token):
    restaurant = table.restaurant
    if user:
        # Two requests from one person must take turns, also when they are
        # for different tables. Otherwise both could end with a hold.
        get_user_model().objects.select_for_update(no_key=True).get(pk=user.pk)

    previous = old_holds(restaurant, user, old_token)
    lock_tables({table.pk, *previous.values_list('table_id', flat=True)})

    now = timezone.now()  # After waiting for the locks, not before.
    # The constraint cannot look at the clock, so old holds must be marked.
    expired = Q(status__in=Booking.TEMPORARY, hold_expires_at__lte=now)
    Booking.objects.filter(expired, table=table).update(status=Status.EXPIRED)
    previous.filter(expired).update(status=Status.EXPIRED)
    previous.update(status=Status.RELEASED)

    if overlapping(
        active_bookings(table.bookings), slot.starts_at, slot.blocked_until
    ).exists():
        raise TableTaken

    token = secrets.token_urlsafe(32)
    booking = Booking(
        table=table,
        restaurant=restaurant,
        user=user,
        party_size=party_size,
        starts_at=slot.starts_at,
        ends_at=slot.ends_at,
        blocked_until=slot.blocked_until,
        created_at=now,
        hold_expires_at=now + HOLD_TIME,
        hold_token_hash=hash_token(token),
        deposit=table_deposit(table, restaurant),
    )
    save_with_reference(booking)
    return booking, token


def save_with_reference(booking):
    """Save a new booking. If its reference is used already, try another."""
    for _ in range(10):
        booking.reference = new_reference()
        try:
            with transaction.atomic():
                booking.save(force_insert=True)
            return
        except IntegrityError as error:
            constraint = error.__cause__.diag.constraint_name
            if constraint == 'no_overlapping_bookings':
                raise TableTaken from error
            if not Booking.objects.filter(reference=booking.reference).exists():
                raise
    raise RuntimeError('Could not find a free booking reference.')


# Using a hold


def lock_booking(reference, token):
    """Lock and return a booking. Use inside a transaction.

    An unknown reference and a wrong token give the same answer, so nobody can
    find out which references exist.
    """
    bookings = Booking.objects.filter(
        reference=reference, hold_token_hash=hash_token(token)
    )
    booking = bookings.first()
    if booking is None:
        raise NotFound('No hold matches this reference and token.')
    lock_tables([booking.table_id])
    # Read it again: it may have changed while we waited for the table.
    return (
        bookings.select_for_update(of=('self',))
        .select_related('table', 'restaurant')
        .get()
    )


def check_not_expired(booking):
    late = (
        booking.status in Booking.TEMPORARY
        and booking.hold_expires_at <= timezone.now()
    )
    if late or booking.status == Status.EXPIRED:
        raise hold_expired()


def check_is_held(booking):
    check_not_expired(booking)
    if booking.status != Status.HELD:
        raise BookingConflict(
            f'This booking is not on hold. Its status is {booking.status}.',
            'not_held',
        )


@transaction.atomic
def extend_hold(reference, token):
    booking = lock_booking(reference, token)
    check_is_held(booking)
    if booking.hold_extended:
        raise BookingConflict(
            'A hold can be extended only once.', 'already_extended'
        )
    booking.hold_expires_at += EXTRA_TIME
    booking.hold_extended = True
    booking.save(update_fields=['hold_expires_at', 'hold_extended'])
    return booking


@transaction.atomic
def release_hold(reference, token):
    booking = lock_booking(reference, token)
    if booking.status == Status.RELEASED:
        return  # The same request again. The table is already free.
    check_is_held(booking)
    booking.status = Status.RELEASED
    booking.save(update_fields=['status'])


@transaction.atomic
def checkout(reference, token, user, contact):
    """Turn a hold into a booking. Repeating this changes nothing."""
    booking = lock_booking(reference, token)
    if booking.user_id not in (None, user.pk):
        raise PermissionDenied('This hold belongs to another account.')
    check_not_expired(booking)
    if booking.status in (Status.PENDING_PAYMENT, Status.CONFIRMED):
        return booking  # The same request again.
    check_is_held(booking)

    for field, value in contact.items():
        setattr(booking, field, value)
    booking.user = user
    if booking.deposit > 0:
        booking.status = Status.PENDING_PAYMENT
        booking.hold_expires_at = booking.created_at + CHECKOUT_TIME
    else:
        booking.status = Status.CONFIRMED
        booking.hold_expires_at = None
    booking.save(
        update_fields=['user', 'status', 'hold_expires_at', *contact]
    )
    return booking
