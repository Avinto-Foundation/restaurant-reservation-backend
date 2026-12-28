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
from rest_framework.exceptions import (
    NotFound,
    PermissionDenied,
    ValidationError,
)

from layouts.models import Table

from . import emails
from .availability import (
    ANY_TABLE,
    active_bookings,
    free_tables,
    is_suitable,
    overlapping,
    similar_tables,
    table_deposit,
)
from .changes import (
    SYSTEM,
    Actor,
    ActorKind,
    BookingConflict,
    change,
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


class TableTaken(Exception):
    """Never reaches the views. It becomes a 409 with useful details."""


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


def expire_late(bookings):
    """The constraint cannot look at the clock, so late holds get marked.

    Lock the tables of these bookings first.
    """
    late = bookings.filter(
        status__in=Booking.TEMPORARY, hold_expires_at__lte=timezone.now()
    )
    for booking in late:
        change(booking, SYSTEM, 'expired', status=Status.EXPIRED)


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
    expire_late(Booking.objects.filter(table=table))
    expire_late(previous)
    for booking in previous:
        change(
            booking,
            Actor(ActorKind.GUEST, user),
            'released',
            status=Status.RELEASED,
        )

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
        currency=restaurant.currency,
        full_refund_hours=restaurant.full_refund_hours,
        half_refund_hours=restaurant.half_refund_hours,
    )
    save_with_reference(booking)
    return booking, token


def is_overlap_error(error):
    name = error.__cause__.diag.constraint_name
    return name == 'no_overlapping_bookings'


def save_with_reference(booking):
    """Save a new booking. If its reference is used already, try another."""
    for _ in range(10):
        booking.reference = new_reference()
        try:
            with transaction.atomic():
                booking.save(force_insert=True)
            return
        except IntegrityError as error:
            if is_overlap_error(error):
                raise TableTaken from error
            if not Booking.objects.filter(reference=booking.reference).exists():
                raise
    raise RuntimeError('Could not find a free booking reference.')


# Using a hold


def lock_and_read(bookings, also_lock=(), missing='No such booking.'):
    """Lock the only booking in this queryset, and its table, and return it.

    Tables always come first, so two requests cannot wait for each other.
    """
    booking = bookings.first()
    if booking is not None:
        lock_tables({booking.table_id, *also_lock})
        # Read it again: it may have changed while we waited for the table.
        booking = (
            bookings.select_for_update(of=('self',))
            .select_related('table', 'restaurant')
            .first()
        )
    if booking is None:
        raise NotFound(missing)
    return booking


def lock_booking(reference, token):
    """Lock and return a booking. Use inside a transaction.

    An unknown reference and a wrong token give the same answer, so nobody can
    find out which references exist.
    """
    bookings = Booking.objects.filter(
        reference=reference, hold_token_hash=hash_token(token)
    )
    return lock_and_read(
        bookings, missing='No hold matches this reference and token.'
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
    return change(
        booking,
        Actor(ActorKind.GUEST),
        'extended',
        hold_expires_at=booking.hold_expires_at + EXTRA_TIME,
        hold_extended=True,
    )


@transaction.atomic
def release_hold(reference, token):
    booking = lock_booking(reference, token)
    if booking.status == Status.RELEASED:
        return  # The same request again. The table is already free.
    check_is_held(booking)
    change(
        booking,
        Actor(ActorKind.GUEST),
        'released',
        status=Status.RELEASED,
    )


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

    actor = Actor(ActorKind.GUEST, user)
    if booking.deposit > 0:
        return change(
            booking,
            actor,
            'checkout',
            user=user,
            status=Status.PENDING_PAYMENT,
            hold_expires_at=booking.created_at + CHECKOUT_TIME,
            **contact,
        )
    change(
        booking,
        actor,
        'confirmed',
        user=user,
        status=Status.CONFIRMED,
        hold_expires_at=None,
        **contact,
    )
    emails.send_after_commit(booking, emails.CONFIRMED)
    return booking
