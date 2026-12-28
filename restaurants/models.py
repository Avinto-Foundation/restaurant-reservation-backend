from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import IntegrityError, models, transaction
from django.utils.text import slugify

from accounts.models import User

from .validators import (
    gallery_path,
    logo_path,
    validate_hex_color,
    validate_image_upload,
    validate_timezone,
)


class Currency(models.TextChoices):
    """The only ones the payment providers are used with."""

    NPR = 'NPR', 'Nepalese rupee'
    USD = 'USD', 'US dollar'


class Restaurant(models.Model):
    name = models.CharField(max_length=100)
    # Made once from the name. It never changes, so shared links keep working.
    slug = models.SlugField(max_length=120, unique=True, editable=False)
    description = models.TextField(blank=True, max_length=2000)
    city = models.CharField(max_length=100, blank=True)
    address = models.CharField(max_length=255, blank=True)
    cuisine = models.CharField(
        max_length=100, blank=True, help_text='For example: Nepali, Newari.'
    )
    logo = models.ImageField(
        upload_to=logo_path, blank=True, validators=[validate_image_upload]
    )
    primary_color = models.CharField(
        max_length=7, default='#1A2B3C', validators=[validate_hex_color]
    )
    secondary_color = models.CharField(
        max_length=7, default='#FFFFFF', validators=[validate_hex_color]
    )
    timezone = models.CharField(
        max_length=64, default='Asia/Kathmandu', validators=[validate_timezone]
    )
    booking_minutes = models.PositiveSmallIntegerField(
        default=120,
        validators=[MinValueValidator(1)],
        help_text='How long one booking keeps the table.',
    )
    default_deposit = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0'),
        validators=[MinValueValidator(Decimal('0'))],
    )
    # Of the deposits. A new value changes new bookings only.
    currency = models.CharField(
        max_length=3, choices=Currency.choices, default=Currency.NPR
    )
    # Booking rules. New values change new bookings only.
    slot_minutes = models.PositiveSmallIntegerField(
        default=30,
        validators=[MinValueValidator(5), MaxValueValidator(240)],
        help_text='Minutes between two possible starting times.',
    )
    turnover_minutes = models.PositiveSmallIntegerField(
        default=15,
        validators=[MaxValueValidator(240)],
        help_text='Minutes to clean a table before the next booking.',
    )
    full_refund_hours = models.PositiveSmallIntegerField(
        default=24,
        validators=[MaxValueValidator(720)],
        help_text='Cancel more than this many hours before for a full refund.',
    )
    half_refund_hours = models.PositiveSmallIntegerField(
        default=4,
        validators=[MaxValueValidator(720)],
        help_text='Cancel at least this many hours before for half back.',
    )
    is_published = models.BooleanField(
        default=False, help_text='Only published restaurants are public.'
    )
    # Empty means the layout is a draft. Publishing fills both, once only.
    layout_published_at = models.DateTimeField(
        null=True, blank=True, editable=False
    )
    layout_published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='+',
        null=True,
        blank=True,
        editable=False,
    )

    class Meta:
        ordering = ['name', 'id']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(currency__in=['NPR', 'USD']),
                name='restaurant_currency_npr_or_usd',
            ),
            models.CheckConstraint(
                condition=models.Q(
                    half_refund_hours__lte=models.F('full_refund_hours')
                ),
                name='half_refund_not_before_full_refund',
                violation_error_message=(
                    'Half refund hours cannot be more than full refund hours.'
                ),
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def layout_status(self):
        return 'published' if self.layout_published_at else 'draft'

    def save(self, *args, **kwargs):
        # "Pokhara " and "Pokhara" must be one city in the search.
        self.city = ' '.join(self.city.split())
        if self.slug:
            return super().save(*args, **kwargs)

        while True:
            self.slug = self._free_slug()
            try:
                with transaction.atomic():
                    return super().save(*args, **kwargs)
            except IntegrityError:
                # Did another restaurant take this slug a moment ago?
                # Then try the next one. Any other error is a real problem.
                if not Restaurant.objects.filter(slug=self.slug).exists():
                    raise

    def _free_slug(self):
        """Return momo-house, or momo-house-2 if that is taken, and so on."""
        # slugify removes non-English letters, so a Nepali name can be empty.
        base = slugify(self.name) or 'restaurant'
        slug = base
        number = 2
        while Restaurant.objects.filter(slug=slug).exists():
            slug = f'{base}-{number}'
            number += 1
        return slug


class OpeningPeriod(models.Model):
    """One opening period, in the restaurant's own time.

    A day can have several. A closing time that is not after the opening time
    is on the next day, so 18:00 to 01:00 closes after midnight.
    """

    class Weekday(models.IntegerChoices):
        MONDAY = 0
        TUESDAY = 1
        WEDNESDAY = 2
        THURSDAY = 3
        FRIDAY = 4
        SATURDAY = 5
        SUNDAY = 6

    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.CASCADE, related_name='opening_periods'
    )
    # The day it opens, also when it closes after midnight.
    weekday = models.PositiveSmallIntegerField(choices=Weekday.choices)
    opens_at = models.TimeField()
    closes_at = models.TimeField()

    class Meta:
        ordering = ['weekday', 'opens_at']

    def __str__(self):
        return (
            f'{self.get_weekday_display()} '
            f'{self.opens_at:%H:%M} to {self.closes_at:%H:%M}'
        )

    @property
    def closes_next_day(self):
        return self.closes_at <= self.opens_at


class DiningTime(models.Model):
    """How long groups of some sizes stay. Others use booking_minutes."""

    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.CASCADE, related_name='dining_times'
    )
    min_guests = models.PositiveSmallIntegerField()
    max_guests = models.PositiveSmallIntegerField()
    minutes = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ['min_guests']

    def __str__(self):
        return f'{self.min_guests} to {self.max_guests}: {self.minutes} min'


class RestaurantImage(models.Model):
    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.CASCADE, related_name='images'
    )
    image = models.ImageField(
        upload_to=gallery_path, validators=[validate_image_upload]
    )
    order = models.PositiveSmallIntegerField(
        default=0,
        validators=[MaxValueValidator(1000)],
        help_text='Lower numbers are shown first.',
    )

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return f'{self.restaurant} image {self.order}'


class Membership(models.Model):
    """Says which restaurant a manager or staff member works for."""

    ROLES = [
        (User.Role.MANAGER.value, User.Role.MANAGER.label),
        (User.Role.STAFF.value, User.Role.STAFF.label),
    ]

    # One-to-one: the database allows only one membership per user.
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='membership',
    )
    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.CASCADE, related_name='memberships'
    )
    # A copy of user.role. The "one manager" rule below needs it here, because
    # a database rule cannot look inside another table.
    role = models.CharField(max_length=10, choices=ROLES)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['restaurant'],
                condition=models.Q(role='manager'),
                name='one_manager_per_restaurant',
                violation_error_message='This restaurant already has a manager.',
            ),
        ]

    def __str__(self):
        return f'{self.user} ({self.role}) at {self.restaurant}'

    def clean(self):
        super().clean()
        # User.clean checks the other direction: changing the user's role.
        # Read the saved role again, in case self.user is out of date.
        user = User.objects.filter(pk=self.user_id).first()
        if user and user.role != self.role:
            raise ValidationError(
                f"The role must match the user's role, which is {user.role}."
            )

    def save(self, *args, **kwargs):
        self.clean()  # Forms call clean() themselves, but plain code does not.
        super().save(*args, **kwargs)
