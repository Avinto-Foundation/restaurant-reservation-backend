import uuid
from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from restaurants.models import Restaurant

from .geometry import validate_positive

MAX_FLOORS = 3
MAX_TABLE_NUMBER = 9999


class Floor(models.Model):
    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.CASCADE, related_name='floors'
    )
    name = models.CharField(max_length=50)
    position = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(MAX_FLOORS)]
    )
    width = models.FloatField(validators=[validate_positive])
    height = models.FloatField(validators=[validate_positive])
    # Goes up by 1 on every layout save. An old number means that somebody
    # else has saved since the editor was opened.
    version = models.PositiveIntegerField(default=1, editable=False)

    class Meta:
        ordering = ['position']
        # Together these two rules make a fourth floor impossible.
        constraints = [
            models.CheckConstraint(
                condition=models.Q(position__range=(1, MAX_FLOORS)),
                name='floor_position_1_to_3',
            ),
            models.UniqueConstraint(
                fields=['restaurant', 'position'],
                name='one_floor_per_position',
            ),
        ]

    def __str__(self):
        return f'{self.restaurant}: {self.name}'


class LayoutObject(models.Model):
    """What zones, tables and items share. It has no database table."""

    # A UUID is random and practically never repeats, so the frontend can
    # create the id itself, before the object is saved.
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    x = models.FloatField()
    y = models.FloatField()
    width = models.FloatField(validators=[validate_positive])
    height = models.FloatField(validators=[validate_positive])

    class Meta:
        abstract = True


class Zone(LayoutObject):
    class Kind(models.TextChoices):
        INDOOR = 'indoor'
        BALCONY = 'balcony'
        RIVERSIDE = 'riverside'
        OCEANSIDE = 'oceanside'
        WINDOW = 'window'
        STAGE = 'stage'
        OTHER = 'other'

    floor = models.ForeignKey(
        Floor, on_delete=models.CASCADE, related_name='zones'
    )
    name = models.CharField(max_length=50)
    kind = models.CharField(max_length=10, choices=Kind.choices)

    class Meta:
        ordering = ['name', 'id']

    def __str__(self):
        return self.name


class Table(LayoutObject):
    class Shape(models.TextChoices):
        ROUND = 'round'
        SQUARE = 'square'
        RECTANGLE = 'rectangle'

    floor = models.ForeignKey(
        Floor, on_delete=models.CASCADE, related_name='tables'
    )
    # A copy of floor.restaurant. The "unique number" rule below needs it
    # here, because a database rule cannot look inside another table.
    restaurant = models.ForeignKey(
        Restaurant,
        on_delete=models.CASCADE,
        related_name='tables',
        editable=False,
    )
    # The server chooses the zone from the position of the table's centre.
    zone = models.ForeignKey(
        Zone,
        on_delete=models.SET_NULL,
        related_name='tables',
        null=True,
        blank=True,
    )
    number = models.PositiveIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(MAX_TABLE_NUMBER)]
    )
    shape = models.CharField(max_length=10, choices=Shape.choices)
    seats = models.PositiveSmallIntegerField(
        default=4, validators=[MinValueValidator(1), MaxValueValidator(20)]
    )
    rotation = models.PositiveSmallIntegerField(
        default=0, validators=[MaxValueValidator(359)]
    )
    is_premium = models.BooleanField(default=False)
    deposit = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0'))],
        help_text="Empty means the restaurant's default deposit.",
    )

    class Meta:
        ordering = ['number']
        constraints = [
            # Deferred: checked when the transaction ends, not after each row.
            # That lets two tables swap numbers in one save.
            models.UniqueConstraint(
                fields=['restaurant', 'number'],
                name='unique_table_number_per_restaurant',
                deferrable=models.Deferrable.DEFERRED,
            ),
        ]

    def __str__(self):
        return f'Table {self.number}'

    def save(self, *args, **kwargs):
        # bulk_create skips save(), so services.py sets this itself.
        self.restaurant_id = self.floor.restaurant_id
        super().save(*args, **kwargs)


class FloorItem(LayoutObject):
    class Kind(models.TextChoices):
        CHAIR = 'chair'
        PLANT = 'plant'
        WINDOW = 'window'
        WASHROOM = 'washroom'
        COUNTER = 'counter'
        STAGE = 'stage'
        WALL = 'wall'
        DOOR = 'door'

    floor = models.ForeignKey(
        Floor, on_delete=models.CASCADE, related_name='items'
    )
    kind = models.CharField(max_length=10, choices=Kind.choices)
    label = models.CharField(max_length=50, blank=True)
    rotation = models.PositiveSmallIntegerField(
        default=0, validators=[MaxValueValidator(359)]
    )

    class Meta:
        ordering = ['kind', 'id']

    def __str__(self):
        return self.label or self.get_kind_display()
