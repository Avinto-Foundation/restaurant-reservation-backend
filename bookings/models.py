from decimal import Decimal

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateTimeRangeField, RangeOperators
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from accounts.models import validate_phone
from layouts.models import Table
from restaurants.models import Restaurant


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

    # These keep the table only until hold_expires_at.
    TEMPORARY = [Status.HELD, Status.PENDING_PAYMENT, Status.PAYMENT_FAILED]
    # Two of these can never overlap on one table.
    BLOCKING = [*TEMPORARY, Status.CONFIRMED, Status.SEATED]

    reference = models.CharField(max_length=12, unique=True, editable=False)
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
    # hold, and cannot be found again from this.
    hold_token_hash = models.CharField(
        max_length=64, unique=True, editable=False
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
        ]

    def __str__(self):
        return self.reference
