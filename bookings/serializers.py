from datetime import UTC, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from django.utils import timezone
from rest_framework import serializers

from layouts.models import MAX_GUESTS, Table

from .availability import ANY_TABLE, table_deposit
from .models import Booking
from .schedule import MAX_DAYS_AHEAD

TIME_FORMAT = '%H:%M'


def local(value, restaurant):
    """The time as the restaurant's clock shows it, such as ...T19:00+05:45."""
    return value.astimezone(ZoneInfo(restaurant.timezone)).isoformat()


class SlotQuerySerializer(serializers.Serializer):
    """What to look for. Date and time are in the restaurant's timezone."""

    date = serializers.DateField()
    time = serializers.TimeField(input_formats=[TIME_FORMAT], required=False)
    party_size = serializers.IntegerField(min_value=1, max_value=MAX_GUESTS)


class SearchSerializer(SlotQuerySerializer):
    """The filters of the restaurant list. All are optional."""

    search = serializers.CharField(max_length=100, required=False)
    city = serializers.CharField(max_length=100, required=False)
    date = serializers.DateField(required=False)
    party_size = serializers.IntegerField(
        min_value=1, max_value=MAX_GUESTS, required=False
    )

    def to_internal_value(self, data):
        # A form sends its empty fields too. They count as not sent.
        return super().to_internal_value(
            {name: value for name, value in data.items() if value.strip()}
        )

    def validate_date(self, value):
        # The first and the last place on earth to see a new day. Each
        # restaurant's own timezone is checked later, in get_slots.
        now = timezone.now()
        first = (now - timedelta(hours=12)).astimezone(UTC).date()
        last = (now + timedelta(hours=14)).astimezone(UTC).date()
        if value < first:
            raise serializers.ValidationError('This date is in the past.')
        if value > last + timedelta(days=MAX_DAYS_AHEAD):
            raise serializers.ValidationError(
                f'Choose a date at most {MAX_DAYS_AHEAD} days ahead.'
            )
        return value

    def validate(self, attrs):
        together = ('date', 'time', 'party_size')
        missing = [name for name in together if name not in attrs]
        if 0 < len(missing) < len(together):
            message = 'Send date, time and party_size together.'
            raise serializers.ValidationError(
                {name: [message] for name in missing}
            )
        return attrs


class TableChoiceField(serializers.CharField):
    """The id of a table, or "any"."""

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if value == ANY_TABLE:
            return value
        try:
            return UUID(value)
        except ValueError:
            raise serializers.ValidationError(
                f'Send the id of a table, or "{ANY_TABLE}".'
            )


class HoldSerializer(SlotQuerySerializer):
    time = serializers.TimeField(input_formats=[TIME_FORMAT])
    table = TableChoiceField()
    # The token of this person's earlier hold, which the new one replaces.
    hold_token = serializers.CharField(
        max_length=100, required=False, allow_blank=True, default=''
    )


class HoldTokenSerializer(serializers.Serializer):
    hold_token = serializers.CharField(max_length=100)


class CheckoutSerializer(serializers.ModelSerializer):
    hold_token = serializers.CharField(max_length=100)

    class Meta:
        model = Booking
        fields = [
            'hold_token',
            'contact_name',
            'contact_email',
            'contact_phone',
            'notes',
        ]
        extra_kwargs = {
            name: {'required': True, 'allow_blank': False}
            for name in ('contact_name', 'contact_email', 'contact_phone')
        }


class TableSerializer(serializers.ModelSerializer):
    """A table that can be booked. Needs the restaurant in the context."""

    deposit = serializers.SerializerMethodField()

    class Meta:
        model = Table
        fields = [
            'id',
            'number',
            'floor',
            'zone',
            'min_guests',
            'max_guests',
            'is_premium',
            'deposit',
        ]

    def get_deposit(self, table):
        return str(table_deposit(table, self.context['restaurant']))


class BookingSerializer(serializers.ModelSerializer):
    """For the person who made the booking. It never has the hold token."""

    restaurant = serializers.SlugRelatedField('slug', read_only=True)
    table_number = serializers.IntegerField(source='table.number')
    starts_at = serializers.SerializerMethodField()
    ends_at = serializers.SerializerMethodField()

    class Meta:
        model = Booking
        fields = [
            'reference',
            'version',
            'status',
            'restaurant',
            'table',
            'table_number',
            'party_size',
            'starts_at',
            'ends_at',
            'deposit',
            'currency',
            # The booking's own copies, not the restaurant's new rules.
            'full_refund_hours',
            'half_refund_hours',
            'max_refund_percent',
            'refund_due',
            'cancel_reason',
            'hold_expires_at',
            'hold_extended',
            'contact_name',
            'contact_email',
            'contact_phone',
            'notes',
        ]
        read_only_fields = fields

    def get_starts_at(self, booking):
        return local(booking.starts_at, booking.restaurant)

    def get_ends_at(self, booking):
        return local(booking.ends_at, booking.restaurant)


class TeamBookingSerializer(BookingSerializer):
    """For the restaurant. A walk-in has the kind walk_in."""

    class Meta(BookingSerializer.Meta):
        fields = ['kind', *BookingSerializer.Meta.fields]
        read_only_fields = fields


class BlockSerializer(BookingSerializer):
    reason = serializers.CharField(source='notes')

    class Meta(BookingSerializer.Meta):
        fields = [
            'reference',
            'version',
            'status',
            'table',
            'table_number',
            'starts_at',
            'ends_at',
            'reason',
        ]
        read_only_fields = fields


# What people send to manage a booking


class VersionSerializer(serializers.Serializer):
    """The version of the booking that this person has on the screen."""

    version = serializers.IntegerField(min_value=1)


class ChangePreviewSerializer(serializers.Serializer):
    """Send only what should change."""

    table = TableChoiceField(required=False)
    date = serializers.DateField(required=False)
    time = serializers.TimeField(input_formats=[TIME_FORMAT], required=False)
    party_size = serializers.IntegerField(
        min_value=1, max_value=MAX_GUESTS, required=False
    )


class ChangeSerializer(VersionSerializer, ChangePreviewSerializer):
    # From the preview. It proves that the guest has seen the refund rule.
    max_refund_percent = serializers.IntegerField(min_value=0, max_value=100)


class CancelSerializer(VersionSerializer):
    # From the preview, for the same reason.
    refund_amount = serializers.DecimalField(
        max_digits=10, decimal_places=2, min_value=0
    )


class TeamCancelSerializer(VersionSerializer):
    reason = serializers.CharField(max_length=500)


class DaySerializer(serializers.Serializer):
    date = serializers.DateField(required=False)

    def validate_date(self, value):
        if not 2000 <= value.year <= 2100:
            raise serializers.ValidationError('Send a year from 2000 to 2100.')
        return value


class WalkInSerializer(serializers.ModelSerializer):
    table = serializers.UUIDField()
    party_size = serializers.IntegerField(min_value=1, max_value=MAX_GUESTS)
    minutes = serializers.IntegerField(
        min_value=5, max_value=720, required=False
    )

    class Meta:
        model = Booking
        fields = [
            'table',
            'party_size',
            'minutes',
            'contact_name',
            'contact_phone',
            'notes',
        ]


class BlockCreateSerializer(serializers.Serializer):
    """Times without an offset are on the restaurant's clock."""

    table = serializers.UUIDField()
    starts_at = serializers.DateTimeField(required=False)
    ends_at = serializers.DateTimeField()
    reason = serializers.CharField(
        max_length=500, required=False, allow_blank=True
    )

    def get_fields(self):
        fields = super().get_fields()
        zone = ZoneInfo(self.context['restaurant'].timezone)
        for name in ('starts_at', 'ends_at'):
            fields[name].timezone = zone
        return fields

    def validate_ends_at(self, value):
        if value > timezone.now() + timedelta(days=365):
            raise serializers.ValidationError(
                'A block can end at most 365 days from now.'
            )
        return value
