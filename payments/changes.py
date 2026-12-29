"""The only place that changes the status of a payment or refund.

It checks the change and writes the permanent record. The caller locks the
payment first and uses a transaction.
"""

from django.utils import timezone

from .models import Payment, PaymentEvent, Refund

PaymentStatus = Payment.Status
RefundStatus = Refund.Status

# From each status to the ones that may follow it. The others are final.
NEXT_PAYMENT = {
    PaymentStatus.CREATED: {PaymentStatus.PENDING, PaymentStatus.FAILED},
    PaymentStatus.PENDING: {
        PaymentStatus.PAID,
        PaymentStatus.FAILED,
        PaymentStatus.NEEDS_REVIEW,
    },
    PaymentStatus.FAILED: {PaymentStatus.PAID, PaymentStatus.NEEDS_REVIEW},
    PaymentStatus.NEEDS_REVIEW: {PaymentStatus.PAID, PaymentStatus.FAILED},
}
NEXT_REFUND = {
    RefundStatus.QUEUED: {
        RefundStatus.PROCESSING,
        RefundStatus.MANUAL_NEEDED,
        RefundStatus.WITHDRAWN,
    },
    RefundStatus.PROCESSING: {RefundStatus.SUCCEEDED, RefundStatus.FAILED},
    RefundStatus.FAILED: {RefundStatus.QUEUED, RefundStatus.MANUAL_NEEDED},
    RefundStatus.MANUAL_NEEDED: {
        RefundStatus.SUCCEEDED,
        # Stripe turned out to know this refund already.
        RefundStatus.PROCESSING,
        # Only for eSewa, before anybody has sent the money.
        RefundStatus.WITHDRAWN,
    },
    # A bank can send the money back to Stripe days later.
    RefundStatus.SUCCEEDED: {RefundStatus.MANUAL_NEEDED},
}


def record(payment, actor, action, refund=None, **details):
    PaymentEvent.objects.create(
        payment=payment,
        refund=refund,
        action=action,
        details=details,
        actor_kind=actor.kind,
        actor_id=actor.user.pk if actor.user else None,
        actor_email=actor.user.email if actor.user else '',
        created_at=timezone.now(),
    )


def set_payment_status(payment, status, actor, why='', **fields):
    old = payment.status
    if status not in NEXT_PAYMENT.get(old, ()):
        raise ValueError(f'A payment that is {old} cannot become {status}.')
    for name, value in fields.items():
        setattr(payment, name, value)
    payment.status = status
    payment.save(update_fields=['status', *fields])
    record(payment, actor, f'payment_{status}', old=old, why=why)


def set_refund_status(refund, status, actor, why='', **fields):
    old = refund.status
    if status not in NEXT_REFUND.get(old, ()):
        raise ValueError(f'A refund that is {old} cannot become {status}.')
    if status == RefundStatus.SUCCEEDED:
        fields['completed_at'] = timezone.now()
    for name, value in fields.items():
        setattr(refund, name, value)
    refund.status = status
    refund.save(update_fields=['status', *fields])
    record(
        refund.payment,
        actor,
        f'refund_{status}',
        refund=refund,
        old=old,
        why=why,
        amount=str(refund.amount),
    )
    if status == RefundStatus.SUCCEEDED:
        from . import emails  # It uses the bookings, which use this module.

        emails.write_email(refund.payment, emails.Kind.REFUND_SENT, refund)
