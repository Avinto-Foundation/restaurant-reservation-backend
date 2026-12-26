from uuid import UUID
from zoneinfo import ZoneInfo

from rest_framework import serializers

from layouts.models import MAX_GUESTS, Table

from .availability import ANY_TABLE, table_deposit
from .models import Booking

TIME_FORMAT = '%H:%M'


def local(value, restaurant):
    """The time as the restaurant's clock shows it, such as ...T19:00+05:45."""
    return value.astimezone(ZoneInfo(restaurant.timezone)).isoformat()


class SlotQuerySerializer(serializers.Serializer):
    """What to look for. Date and time are in the restaurant's timezone."""

    date = serializers.DateField()
    time = serializers.TimeField(input_formats=[TIME_FORMAT], required=False)
    party_size = serializers.IntegerField(min_value=1, max_value=MAX_GUESTS)


class HoldSerializer(SlotQuerySerializer):
    time = serializers.TimeField(input_formats=[TIME_FORMAT])
    table = serializers.CharField(max_length=40)
    # The token of this person's earlier hold, which the new one replaces.
    hold_token = serializers.CharField(
        max_length=100, required=False, allow_blank=True, default=''
    )

    def validate_table(self, value):
        if value == ANY_TABLE:
            return value
        try:
            return UUID(value)
        except ValueError:
            raise serializers.ValidationError(
                f'Send the id of a table, or "{ANY_TABLE}".'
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
            'status',
            'restaurant',
            'table',
            'table_number',
            'party_size',
            'starts_at',
            'ends_at',
            'deposit',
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
