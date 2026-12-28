from decimal import Decimal

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateTimeRangeField, RangeOperators
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from accounts.models import validate_phone
from layouts.models import Table
from restaurants.models import Currency, Restaurant


class Booking(models.Model):
    class Status(models.TextChoices):
        HELD = 'held'
        PENDING_PAYMENT = 'pending_payment'
        PAYMENT_FAILED = 'payment_failed'
        CONFIRMED = 'confirmed'
        SEATED = 'seated'
        COMPLETED = 'completed'
        CANCELLED = 'cancelled'
        NO_SHOW = 'no_show'
        EXPIRED = 'expired'
        RELEASED = 'released'
        BLOCKED = 'blocked'

    class Kind(models.TextChoices):
        BOOKING = 'booking'
        WALK_IN = 'walk_in'
        # Staff keep the table free for a time. It is a row here, because
        # the overlap rule below cannot compare two database tables.
        BLOCK = 'block'

    # These keep the table only until hold_expires_at.
    TEMPORARY = [Status.HELD, Status.PENDING_PAYMENT, Status.PAYMENT_FAILED]
    # Two of these can never overlap on one table.
    BLOCKING = [
        *TEMPORARY,
        Status.CONFIRMED,
        Status.SEATED,
        Status.BLOCKED,
    ]

    reference = models.CharField(max_length=12, unique=True, editable=False)
    kind = models.CharField(
        max_length=10, choices=Kind.choices, default=Kind.BOOKING
    )
    # Goes up by 1 on every change. An old number means that somebody else
    # has changed the booking since it was loaded.
    version = models.PositiveIntegerField(default=1, editable=False)
    # PROTECT: a table or restaurant with bookings cannot be deleted.
    table = models.ForeignKey(
        Table, on_delete=models.PROTECT, related_name='bookings'
    )
    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.PROTECT, related_name='bookings'
    )
    # Empty while somebody without a login holds the table.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='bookings',
        null=True,
        blank=True,
    )
    # 0 for a block.
    party_size = models.PositiveSmallIntegerField()
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    # The end plus the turnover time. The next booking can start here.
    blocked_until = models.DateTimeField()
    status = models.CharField(
        max_length=15, choices=Status.choices, default=Status.HELD
    )
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    hold_expires_at = models.DateTimeField(null=True, blank=True)
    hold_extended = models.BooleanField(default=False)
    # Only a hash. The real token is sent once, to the person who made the
    # hold, and cannot be found again from this. Walk-ins and blocks have none.
    hold_token_hash = models.CharField(
        max_length=64, unique=True, null=True, editable=False
    )
    contact_name = models.CharField(max_length=150, blank=True)
    contact_email = models.EmailField(blank=True)
    contact_phone = models.CharField(
        max_length=20, blank=True, validators=[validate_phone]
    )
    notes = models.TextField(max_length=500, blank=True)
    # A copy, so a later price change does not touch this booking.
    deposit = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal('0')
    )
    currency = models.CharField(
        max_length=3, choices=Currency.choices, default=Currency.NPR
    )
    # Copies too: new refund rules count for new bookings only.
    full_refund_hours = models.PositiveSmallIntegerField(default=24)
    half_refund_hours = models.PositiveSmallIntegerField(default=4)
    # The highest percentage a guest can get back. Each change by the guest
    # lowers it to the percentage of that moment, so moving a booking to a
    # later day never increases the refund.
    max_refund_percent = models.PositiveSmallIntegerField(default=100)
    # What the guest gets back in total. Empty until that is decided.
    refund_due = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    cancel_reason = models.TextField(max_length=500, blank=True)
    reminder_sent_at = models.DateTimeField(
        null=True, blank=True, editable=False
    )

    class Meta:
        ordering = ['-starts_at', '-id']
        constraints = [
            # The final protection against double booking. "[)" means that
            # the end is not included, so bookings can be back to back.
            ExclusionConstraint(
                name='no_overlapping_bookings',
                expressions=[
                    ('table', RangeOperators.EQUAL),
                    (
                        models.Func(
                            F('starts_at'),
                            F('blocked_until'),
                            models.Value('[)'),
                            function='TSTZRANGE',
                            output_field=DateTimeRangeField(),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                ],
                condition=Q(
                    status__in=[
                        'held',
                        'pending_payment',
                        'payment_failed',
                        'confirmed',
                        'seated',
                        'blocked',
                    ]
                ),
            ),
            models.CheckConstraint(
                condition=Q(
                    ends_at__gt=F('starts_at'),
                    blocked_until__gte=F('ends_at'),
                ),
                name='booking_times_in_order',
            ),
            # Without a deadline, a hold would keep the table for ever.
            models.CheckConstraint(
                condition=~Q(
                    status__in=['held', 'pending_payment', 'payment_failed']
                )
                | Q(hold_expires_at__isnull=False),
                name='temporary_booking_has_deadline',
            ),
            models.CheckConstraint(
                condition=Q(currency__in=['NPR', 'USD']),
                name='booking_currency_npr_or_usd',
            ),
        ]

    def __str__(self):
        return self.reference


class BookingEvent(models.Model):
    """Who changed a booking, what and when. Rows are only ever added."""

    class ActorKind(models.TextChoices):
        GUEST = 'guest'
        LINK = 'link', 'Secure link'
        TEAM = 'team', 'Restaurant team'
        SYSTEM = 'system'

    booking = models.ForeignKey(
        Booking, on_delete=models.PROTECT, related_name='events'
    )
    actor_kind = models.CharField(max_length=10, choices=ActorKind.choices)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='+',
        null=True,
        blank=True,
    )
    # A copy, so the name stays when the account is deleted.
    actor_email = models.EmailField(blank=True)
    action = models.CharField(max_length=30)
    # {"party_size": [2, 4]}: the old and the new value of each field.
    changes = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-id']

    def __str__(self):
        return f'{self.booking}: {self.action}'

    def save(self, *args, **kwargs):
        if self.pk:
            raise TypeError('An audit record cannot be changed.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise TypeError('An audit record cannot be deleted.')
