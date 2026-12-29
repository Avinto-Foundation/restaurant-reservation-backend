from django.db import models
from django.db.models import Q
from django.utils import timezone

from bookings.models import Booking
from payments.models import Payment


class OutgoingEmail(models.Model):
    """An email that must go out, or did. Saved with the change behind it."""

    class Kind(models.TextChoices):
        CONFIRMED = 'confirmed', 'Booking confirmed'
        CHANGED = 'changed', 'Booking changed'
        CANCELLED = 'cancelled', 'Booking cancelled'
        REMINDER = 'reminder'
        PAYMENT_FAILED = 'payment_failed'
        PAID_TWICE = 'paid_twice'
        PAID_TOO_LATE = 'paid_too_late'
        CHOOSE_TABLE = 'choose_table', 'Choose another table'
        OFFER_CLOSED = 'offer_closed'
        REFUND_SENT = 'refund_sent'

    class Status(models.TextChoices):
        WAITING = 'waiting'
        SENDING = 'sending'
        SENT = 'sent'
        FAILED = 'failed'
        SKIPPED = 'skipped'
        # The connection broke while the mail server took it. Nobody can know
        # whether it went out, so only a person may send it again.
        UNCLEAR = 'unclear'

    UNSENT = [Status.WAITING, Status.SENDING]

    # Says what the email is about, such as "changed:SWT-AB23:3". Being
    # unique, it stops a second email about the same thing.
    key = models.CharField(max_length=120, unique=True)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    booking = models.ForeignKey(
        Booking, on_delete=models.PROTECT, related_name='emails'
    )
    payment = models.ForeignKey(
        Payment,
        on_delete=models.PROTECT,
        related_name='emails',
        null=True,
        blank=True,
    )
    # These three are emptied 30 days after the email went out. The secure
    # link is never in here: it is added while sending.
    recipient = models.EmailField(blank=True)
    subject = models.CharField(max_length=255, blank=True)
    content = models.JSONField(default=dict, blank=True)

    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.WAITING
    )
    # How it went out: "smtp", or "console" when it was only shown.
    mode = models.CharField(max_length=10, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_try_at = models.DateTimeField(default=timezone.now)
    last_try_at = models.DateTimeField(null=True, blank=True)
    # The kind of error and its number. Never the server's own text, which
    # can have the address in it.
    error = models.CharField(max_length=100, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    # When it was sent, skipped or given up.
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-id']
        indexes = [
            models.Index(
                fields=['next_try_at'],
                condition=Q(status__in=['waiting', 'sending']),
                name='email_still_to_send',
            ),
            models.Index(fields=['last_try_at'], name='email_last_try'),
        ]

    def __str__(self):
        return self.key
