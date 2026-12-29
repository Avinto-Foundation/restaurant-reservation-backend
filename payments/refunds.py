"""Giving money back.

create_refund only writes down what is owed, together with the change that
caused it. check_payments sends it, so a slow provider never keeps a guest
waiting and a refund cannot get lost.

About Stripe's idempotency keys: the same key gets the same answer again, also
when that was an error, and Stripe forgets a key after at least 24 hours. So:

- No answer (a timeout): Stripe may have done it. Use the same key again.
- Before every later try, ask Stripe which refunds this payment has. Adopt
  ours if it is there.
- A new key only when Stripe says that ours failed or does not exist, and only
  when the old key cannot help any more.
"""

import logging
from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.exceptions import NotFound

from bookings.changes import (
    SYSTEM,
    BookingConflict,
    change,
    check_version,
)
from bookings.models import Booking
from bookings.services import lock_and_read

from .changes import record, set_refund_status
from .errors import provider_unavailable
from .models import Payment, Refund
from .providers import get_provider
from .providers.base import (
    ProviderRefused,
    ProviderUnavailable,
    RefundState,
)

logger = logging.getLogger(__name__)

Reason = Refund.Reason
Status = Refund.Status

MAX_TRIES = 5
WAITS = [timedelta(minutes=minutes) for minutes in (1, 5, 30, 120)]
# Stripe keeps keys for at least 24 hours. Stop trusting them a bit earlier.
KEY_LIFETIME = timedelta(hours=23)
# A try that takes longer than this was interrupted, for example by a restart.
STUCK_AFTER = timedelta(minutes=2)


def refund_total(payment):
    """All refunds together, sent or still to be sent."""
    refunds = payment.refunds.exclude(status=Status.WITHDRAWN)
    return refunds.aggregate(total=Sum('amount'))['total'] or 0


def create_refund(payment, amount, reason, actor, note=''):
    """Write down a refund. Use inside a transaction."""
    # Two refunds at once must take turns, or together they could be too much.
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    if refund_total(payment) + amount > payment.amount:
        raise BookingConflict(
            'Refunds cannot be more than what was paid.', 'refund_too_high'
        )
    refund = Refund.objects.create(
        payment=payment,
        amount=amount,
        reason=reason,
        note=note,
        requested_by=actor.user,
        created_at=timezone.now(),
    )
    record(
        payment,
        actor,
        'refund_queued',
        refund=refund,
        amount=str(amount),
        reason=reason,
        note=note,
    )
    if not get_provider(payment.provider).can_refund:
        set_refund_status(
            refund,
            Status.MANUAL_NEEDED,
            SYSTEM,
            why='This provider documents no refund API.',
        )
    return refund


def refund_booking(booking, amount, reason, actor):
    """Refund the deposit of a booking. The caller has locked the booking."""
    payment = booking.payments.filter(counts=True).first()
    if payment and amount > 0:
        create_refund(payment, amount, reason, actor)


# The restaurant decides about the amount


@transaction.atomic
def set_booking_refund(bookings, actor, version, amount, reason):
    """Set the total refund of a finished or cancelled booking."""
    booking = lock_and_read(bookings)
    check_version(booking, version, actor)
    if booking.status not in (
        Booking.Status.CANCELLED,
        Booking.Status.NO_SHOW,
        Booking.Status.COMPLETED,
    ):
        raise BookingConflict(
            'Cancel this booking first, or wait until it is over.',
            'not_finished',
        )
    payment = (
        booking.payments.select_for_update().filter(counts=True).first()
    )
    if payment is None:
        raise BookingConflict('Nothing was paid.', 'nothing_paid')
    if amount > payment.amount:
        raise BookingConflict(
            f'Only {payment.amount} was paid.', 'refund_too_high'
        )

    refunds = list(
        payment.refunds.select_for_update().exclude(status=Status.WITHDRAWN)
    )
    if amount < payment.amount and any(
        refund.reason == Reason.RESTAURANT_CANCELLED for refund in refunds
    ):
        raise BookingConflict(
            'The restaurant cancelled, so the refund is always full.',
            'full_refund_only',
        )
    # Once a refund has been sent to Stripe, it counts as sent, even when we
    # do not know the result yet.
    unsent = [
        refund
        for refund in refunds
        if refund.attempts == 0
        and refund.status in (Status.QUEUED, Status.MANUAL_NEEDED)
    ]
    sent = sum(refund.amount for refund in refunds if refund not in unsent)
    if amount < sent:
        raise BookingConflict(
            f'{sent} has been sent back already. You can only add to it.',
            'already_refunded',
        )
    for refund in unsent:
        set_refund_status(refund, Status.WITHDRAWN, actor, why=reason)
    if amount > sent:
        create_refund(payment, amount - sent, Reason.STAFF, actor, reason)
    return change(booking, actor, 'refund_set', refund_due=amount)


# Sending. No row is locked while Stripe is asked.


def lock_refund(pk):
    refund = Refund.objects.select_related('payment').get(pk=pk)
    Payment.objects.select_for_update().get(pk=refund.payment_id)
    return (
        Refund.objects.select_for_update(of=('self',))
        .select_related('payment')
        .get(pk=pk)
    )


@transaction.atomic
def claim(pk):
    """Take this refund for one try, or return None if it is not our turn."""
    refund = lock_refund(pk)
    now = timezone.now()
    if refund.status == Status.FAILED:
        if refund.next_try_at and refund.next_try_at > now:
            return None
        set_refund_status(refund, Status.QUEUED, SYSTEM, why='Trying again')
    if refund.status != Status.QUEUED:
        return None
    set_refund_status(
        refund,
        Status.PROCESSING,
        SYSTEM,
        attempts=refund.attempts + 1,
        last_try_at=now,
        key_used_at=refund.key_used_at or now,
    )
    return refund


def send_refund(pk):
    refund = claim(pk)
    if refund is None:
        return
    provider = get_provider(refund.payment.provider)
    if refund.attempts > 1:
        try:
            found = provider.find_refund(refund)
        except ProviderUnavailable:
            # We sent nothing now, so what we know about the last try stays.
            end_failed_try(pk, refund.result_unknown, 'Stripe did not answer.')
            return
        if found and found.state != RefundState.FAILED:
            adopt(pk, found)
            return
        key_is_good = (
            found is None
            and refund.result_unknown
            and timezone.now() < refund.key_used_at + KEY_LIFETIME
        )
        if not key_is_good:
            refund.idempotency_key = uuid4()
            refund.key_used_at = timezone.now()
            # Saved before it is used, so a crash cannot make us forget it.
            refund.save(update_fields=['idempotency_key', 'key_used_at'])
    try:
        result = provider.refund(refund)
    except ProviderUnavailable:
        end_failed_try(pk, True, 'No answer. Stripe may have done it.')
    except ProviderRefused as error:
        end_failed_try(pk, False, f'Stripe refused: {error}')
    else:
        adopt(pk, result)


@transaction.atomic
def end_failed_try(pk, result_unknown, why):
    refund = lock_refund(pk)
    if refund.status == Status.PROCESSING:
        fail(refund, result_unknown, why)


def fail(refund, result_unknown, why):
    tries = refund.attempts
    wait = WAITS[min(tries, len(WAITS)) - 1]
    set_refund_status(
        refund,
        Status.FAILED,
        SYSTEM,
        why=why,
        result_unknown=result_unknown,
        next_try_at=timezone.now() + wait,
    )
    if tries >= MAX_TRIES:
        set_refund_status(
            refund,
            Status.MANUAL_NEEDED,
            SYSTEM,
            why=f'{tries} tries failed.',
            next_try_at=None,
        )


@transaction.atomic
def adopt(pk, found):
    """Save what Stripe says about this refund."""
    refund = lock_refund(pk)
    known = {
        'provider_refund_id': found.provider_refund_id,
        'result_unknown': False,
    }
    if found.state == RefundState.FAILED:
        if refund.status == Status.PROCESSING:
            fail(refund, False, 'Stripe says that it failed.')
        elif refund.status == Status.SUCCEEDED:
            set_refund_status(
                refund,
                Status.MANUAL_NEEDED,
                SYSTEM,
                why='The bank sent the money back to Stripe.',
                completed_at=None,
            )
        return refund

    if refund.status == Status.FAILED:
        set_refund_status(refund, Status.QUEUED, SYSTEM, why='Found at Stripe')
    if refund.status in (Status.QUEUED, Status.MANUAL_NEEDED):
        set_refund_status(
            refund, Status.PROCESSING, SYSTEM, why='Found at Stripe', **known
        )
    if refund.status == Status.PROCESSING:
        if found.state == RefundState.SUCCEEDED:
            set_refund_status(refund, Status.SUCCEEDED, SYSTEM, **known)
        elif refund.provider_refund_id != found.provider_refund_id:
            for name, value in known.items():
                setattr(refund, name, value)
            refund.save(update_fields=list(known))
    return refund


def follow_up(pk):
    """Ask Stripe about a refund that was sent before."""
    refund = Refund.objects.select_related('payment').get(pk=pk)
    found = get_provider(refund.payment.provider).find_refund(refund)
    if found:
        adopt(pk, found)
    elif (
        refund.status == Status.PROCESSING
        and not refund.provider_refund_id
        # This job may be late, and a new try may be running right now.
        and refund.last_try_at <= timezone.now() - STUCK_AFTER
    ):
        end_failed_try(pk, True, 'The last try was interrupted.')


def due_work():
    """Return pairs of what to do, follow_up or send_refund, and the id."""
    now = timezone.now()
    # Only providers with a refund API and with their keys.
    names = [
        name
        for name in Payment.Provider.values
        if get_provider(name).can_refund and get_provider(name).is_ready()
    ]
    refunds = Refund.objects.filter(payment__provider__in=names)
    sent_before = refunds.filter(status=Status.PROCESSING).filter(
        ~Q(provider_refund_id='') | Q(last_try_at__lte=now - STUCK_AFTER)
    )
    due = refunds.filter(
        Q(status=Status.QUEUED) | Q(status=Status.FAILED, next_try_at__lte=now)
    )
    # Both lists are read first, so one run tries each refund only once.
    work = [(follow_up, pk) for pk in sent_before.values_list('pk', flat=True)]
    return work + [
        (send_refund, pk) for pk in due.values_list('pk', flat=True)
    ]


def send_due_refunds():
    """Return how many refunds could not be handled because of an error."""
    errors = 0
    for action, pk in due_work():
        try:
            action(pk)
        except ProviderUnavailable:
            errors += 1  # The next run asks again.
        except Exception as error:
            errors += 1
            logger.error('Refund %s: %s', pk, type(error).__name__)
    return errors


# By hand


def complete_by_hand(restaurant, reference, actor):
    """A manager has sent the money outside this system."""
    refund = (
        Refund.objects.filter(
            payment__booking__restaurant=restaurant, reference=reference
        )
        .select_related('payment')
        .first()
    )
    if refund is None:
        raise NotFound('No such refund.')
    provider = get_provider(refund.payment.provider)
    if refund.status == Status.MANUAL_NEEDED and provider.can_refund:
        # A try without an answer may have worked after all.
        try:
            found = provider.find_refund(refund)
        except ProviderUnavailable:
            raise provider_unavailable(
                'Stripe does not answer, so we cannot check whether it has '
                'made this refund already. Please try again later.'
            )
        if found and found.state != RefundState.FAILED:
            return adopt(refund.pk, found)

    with transaction.atomic():
        refund = lock_refund(refund.pk)
        if refund.status != Status.MANUAL_NEEDED:
            raise BookingConflict(
                f'This refund is {refund.status}. Nothing has to be sent '
                f'by hand.',
                'not_manual',
            )
        set_refund_status(
            refund, Status.SUCCEEDED, actor, why='Sent by hand'
        )
    return refund
