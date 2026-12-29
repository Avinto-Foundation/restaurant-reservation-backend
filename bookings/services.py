"""Holds, and how a hold becomes a booking.

A hold lives in Redis, see holds.py. A booking is a row in PostgreSQL, made at
checkout. Each change of a booking is one transaction that locks the table
first, so changes to one table take turns. The database constraint
no_overlapping_bookings is the final protection, also against code that
forgets to lock.
"""

import hashlib
import secrets
from datetime import timedelta
from functools import partial

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import (
    NotFound,
    PermissionDenied,
    ValidationError,
)

from config.redis import after_commit
from layouts.models import Table
from live.publish import announce

from . import emails, holds
from .availability import (
    ANY_TABLE,
    active_bookings,
    free_tables,
    is_suitable,
    load_tables,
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
    """The constraint cannot look at the clock, so late payments get marked.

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


def create_hold(
    restaurant, *, table, date, time, party_size, user=None, old_token=''
):
    """Hold a table and return the hold and its secret token.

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

    old_token = hash_token(old_token) if old_token else ''
    if table == ANY_TABLE:
        # Only bookings are left out here. Redis skips the held tables itself
        # when it takes one, and knows the person's own old hold.
        choices = free_tables(restaurant, slot, party_size, held=())
        try:
            return hold_first(
                restaurant, choices, slot, party_size, user, old_token
            )
        except TableTaken:
            raise table_taken_answer(
                'No suitable table is free at this time.', [], restaurant
            )

    tables = load_tables(restaurant)
    wanted = next((found for found in tables if found.pk == table), None)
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
        return hold_first(
            restaurant, [wanted], slot, party_size, user, old_token
        )
    except TableTaken:
        raise table_taken_answer(
            'This table has just been taken.',
            similar_tables(
                wanted,
                restaurant,
                slot,
                party_size,
                held=holds.active([restaurant.pk]),
            ),
            restaurant,
        )


def hold_first(restaurant, tables, slot, party_size, user, old_token):
    """Hold the first of these tables that nobody has, or raise TableTaken."""
    token = secrets.token_urlsafe(32)
    used_references = 0
    while tables:
        reference = new_reference()
        result, table_id = holds.take(
            restaurant,
            tables,
            slot,
            reference=reference,
            user=user,
            token=hash_token(token),
            old_token=old_token,
        )
        if result == 'busy':
            break
        # Redis has the hold now, so a booking that starts after this line
        # sees it. One that was faster is in PostgreSQL already.
        confirmed = False
        try:
            if (
                result == 'used'
                or Booking.objects.filter(reference=reference).exists()
            ):
                used_references += 1
                if used_references == 10:
                    raise RuntimeError('Could not find a free reference.')
                continue
            taken = overlapping(
                active_bookings(Booking.objects.filter(table=table_id)),
                slot.starts_at,
                slot.blocked_until,
            )
            if taken.exists():
                ids = [table.pk for table in tables]
                tables = tables[ids.index(table_id) + 1 :]
                continue
            hold = new_hold(
                reference, table_id, slot, party_size, user, hash_token(token)
            )
            confirmed = holds.confirm(hold, old_token)
            if not confirmed:
                break
            announce(restaurant.pk)
            return hold, token
        finally:
            if result == 'taken' and not confirmed:
                holds.drop(restaurant.pk, reference)
    raise TableTaken


def new_hold(reference, table_id, slot, party_size, user, token_hash):
    # From PostgreSQL and not from the cache: these prices will be paid.
    table = Table.objects.select_related('restaurant').get(pk=table_id)
    restaurant = table.restaurant
    now = timezone.now()
    return Booking(
        reference=reference,
        table=table,
        restaurant=restaurant,
        user=user,
        party_size=party_size,
        starts_at=slot.starts_at,
        ends_at=slot.ends_at,
        blocked_until=slot.blocked_until,
        created_at=now,
        hold_expires_at=now + holds.HOLD_TIME,
        hold_token_hash=token_hash,
        deposit=table_deposit(table, restaurant),
        currency=restaurant.currency,
        full_refund_hours=restaurant.full_refund_hours,
        half_refund_hours=restaurant.half_refund_hours,
    )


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
    """Return the booking, or the hold as an unsaved booking. Lock its table.

    Use inside a transaction. The lock makes extend, release and checkout of
    one hold take turns. An unknown reference and a wrong token give the same
    answer, so nobody can find out which references exist.
    """
    bookings = Booking.objects.filter(
        reference=reference, hold_token_hash=hash_token(token)
    )
    if not bookings.exists():
        hold = holds.find(reference)
        if hold and secrets.compare_digest(
            hold.hold_token_hash, hash_token(token)
        ):
            lock_tables([hold.table_id])
            # A checkout may have saved it while we waited for the table.
            if not bookings.exists():
                return holds.find(reference) or hold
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
    booking = holds.extend(booking)
    if booking is None:
        raise hold_expired()
    return booking


@transaction.atomic
def release_hold(reference, token):
    booking = lock_booking(reference, token)
    if booking.status == Status.RELEASED:
        return  # The same request again. The table is already free.
    check_is_held(booking)
    holds.release(booking)
    announce(booking.restaurant_id)


@transaction.atomic
def checkout(reference, token, user, contact):
    """Save the hold as a booking. Repeating this changes nothing."""
    booking = lock_booking(reference, token)
    if booking.user_id not in (None, user.pk):
        raise PermissionDenied('This hold belongs to another account.')
    check_not_expired(booking)
    if booking.status in (Status.PENDING_PAYMENT, Status.CONFIRMED):
        return booking  # The same request again.
    check_is_held(booking)
    # From here the hold cannot end before the booking is saved.
    booking = holds.keep_for_checkout(booking)
    if booking is None:
        raise hold_expired()

    expire_late(Booking.objects.filter(table=booking.table_id))
    try:
        with transaction.atomic():
            save_checkout(booking, user, contact)
    except IntegrityError as error:
        # Only possible when Redis has lost a hold or was down meanwhile.
        if (
            is_overlap_error(error)
            or Booking.objects.filter(reference=reference).exists()
        ):
            raise hold_expired() from error
        raise
    after_commit(partial(holds.drop, booking.restaurant_id, reference))
    if booking.status == Status.CONFIRMED:
        emails.send_after_commit(booking, emails.CONFIRMED)
    return booking


def save_checkout(booking, user, contact):
    actor = Actor(ActorKind.GUEST, user)
    if booking.deposit > 0:
        change(
            booking,
            actor,
            'checkout',
            user=user,
            status=Status.PENDING_PAYMENT,
            hold_expires_at=booking.created_at + CHECKOUT_TIME,
            **contact,
        )
    else:
        change(
            booking,
            actor,
            'confirmed',
            user=user,
            status=Status.CONFIRMED,
            hold_expires_at=None,
            **contact,
        )
