from uuid import uuid4

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from bookings.models import Booking, BookingEvent
from restaurants.models import Currency


class Payment(models.Model):
    """One attempt to pay the deposit of one booking."""

    class Provider(models.TextChoices):
        ESEWA = 'esewa', 'eSewa'
        STRIPE = 'stripe', 'Stripe'

    class Status(models.TextChoices):
        CREATED = 'created'
        PENDING = 'pending'
        PAID = 'paid'
        FAILED = 'failed'
        NEEDS_REVIEW = 'needs_review'

    # The provider can still say that these are paid, so we keep asking.
    OPEN = [Status.CREATED, Status.PENDING]

    # Random, so nobody can guess it. The return page needs nothing else.
    reference = models.UUIDField(default=uuid4, unique=True, editable=False)
    booking = models.ForeignKey(
        Booking, on_delete=models.PROTECT, related_name='payments'
    )
    provider = models.CharField(max_length=10, choices=Provider.choices)
    # Copies from the booking, never from the browser.
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, choices=Currency.choices)
    status = models.CharField(
        max_length=15, choices=Status.choices, default=Status.CREATED
    )
    # The guest's newest attempt. An older one can still turn out to be paid.
    is_current = models.BooleanField(default=True)
    # The payment that the booking uses. Any other paid one is refunded.
    counts = models.BooleanField(default=False)
    # Stripe's Checkout Session and Payment Intent, or eSewa's own code.
    provider_id = models.CharField(max_length=255, blank=True)
    provider_payment_id = models.CharField(max_length=255, blank=True)
    # Stripe's page. eSewa has a form instead, made again when it is needed.
    page_url = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.UniqueConstraint(
                fields=['booking'],
                condition=Q(is_current=True),
                name='one_current_payment_per_booking',
            ),
            models.UniqueConstraint(
                fields=['booking'],
                condition=Q(counts=True),
                name='one_counting_payment_per_booking',
            ),
            models.CheckConstraint(
                condition=Q(counts=False) | Q(status='paid'),
                name='only_a_paid_payment_counts',
            ),
            models.CheckConstraint(
                condition=Q(amount__gt=0), name='payment_above_zero'
            ),
            models.CheckConstraint(
                condition=Q(currency__in=['NPR', 'USD']),
                name='payment_currency_npr_or_usd',
            ),
        ]

    def __str__(self):
        return str(self.reference)


class TableOffer(models.Model):
    """Paid too late and the table is gone: the guest may choose another.

    The offered tables are not kept, so they are not saved here either.
    """

    class Status(models.TextChoices):
        OPEN = 'open'
        ACCEPTED = 'accepted'
        DECLINED = 'declined'
        EXPIRED = 'expired'

    payment = models.OneToOneField(
        Payment, on_delete=models.PROTECT, related_name='offer'
    )
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.OPEN
    )
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    def __str__(self):
        return f'{self.payment}: {self.status}'


class Refund(models.Model):
    class Status(models.TextChoices):
        QUEUED = 'queued'
        PROCESSING = 'processing'
        SUCCEEDED = 'succeeded'
        FAILED = 'failed'
        MANUAL_NEEDED = 'manual_needed'
        # Replaced by another amount before any money was sent.
        WITHDRAWN = 'withdrawn'

    class Reason(models.TextChoices):
        GUEST_CANCELLED = 'guest_cancelled'
        RESTAURANT_CANCELLED = 'restaurant_cancelled'
        DUPLICATE = 'duplicate', 'The booking was already paid'
        TOO_LATE = 'too_late', 'Paid too late'
        DECLINED = 'declined', 'The guest wanted no other table'
        NO_ANSWER = 'no_answer', 'The guest did not answer the offer'
        STAFF = 'staff', 'Decided by the restaurant'

    # Also in Stripe's metadata, so we find our refund there again.
    reference = models.UUIDField(default=uuid4, unique=True, editable=False)
    payment = models.ForeignKey(
        Payment, on_delete=models.PROTECT, related_name='refunds'
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(
        max_length=15, choices=Status.choices, default=Status.QUEUED
    )
    reason = models.CharField(max_length=25, choices=Reason.choices)
    note = models.TextField(max_length=500, blank=True)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='+',
        null=True,
        blank=True,
    )
    provider_refund_id = models.CharField(max_length=255, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_try_at = models.DateTimeField(null=True, blank=True)
    next_try_at = models.DateTimeField(null=True, blank=True)
    # Stripe answers the same key only once. See refunds.py for when it
    # changes.
    idempotency_key = models.UUIDField(default=uuid4, editable=False)
    key_used_at = models.DateTimeField(null=True, blank=True)
    # We sent it but got no answer, so Stripe may have done it.
    result_unknown = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=0), name='refund_above_zero'
            ),
        ]

    def __str__(self):
        return str(self.reference)


class PaymentEvent(models.Model):
    """What happened to a payment, when, and because of whom.

    Rows are only ever added. A PostgreSQL trigger refuses changes too.
    """

    ActorKind = BookingEvent.ActorKind

    payment = models.ForeignKey(
        Payment, on_delete=models.PROTECT, related_name='events'
    )
    refund = models.ForeignKey(
        Refund,
        on_delete=models.PROTECT,
        related_name='events',
        null=True,
        blank=True,
    )
    action = models.CharField(max_length=40)
    details = models.JSONField(default=dict)
    actor_kind = models.CharField(max_length=10, choices=ActorKind.choices)
    # Copies, not a link: deleting an account would have to change the row.
    actor_id = models.BigIntegerField(null=True, blank=True)
    actor_email = models.EmailField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-id']

    def __str__(self):
        return f'{self.payment}: {self.action}'

    def save(self, *args, **kwargs):
        if self.pk:
            raise TypeError('A payment record cannot be changed.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise TypeError('A payment record cannot be deleted.')
