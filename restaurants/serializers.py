from django.db import transaction
from rest_framework import serializers

from accounts.models import User
from accounts.serializers import RegisterSerializer
from layouts.models import MAX_GUESTS

from .models import (
    DiningTime,
    Membership,
    OpeningPeriod,
    Restaurant,
    RestaurantImage,
)


class RestaurantImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = RestaurantImage
        fields = ['id', 'image', 'order']


class PublicRestaurantSerializer(serializers.ModelSerializer):
    """What everyone may see. It never includes staff or the manager."""

    images = RestaurantImageSerializer(many=True, read_only=True)

    class Meta:
        model = Restaurant
        fields = [
            'name',
            'slug',
            'description',
            'city',
            'address',
            'cuisine',
            'logo',
            'primary_color',
            'secondary_color',
            'timezone',
            'booking_minutes',
            'default_deposit',
            'currency',
            'full_refund_hours',
            'half_refund_hours',
            'images',
        ]
        # Managers change these in the booking settings, which compare them.
        read_only_fields = ['full_refund_hours', 'half_refund_hours']


class RestaurantResultSerializer(PublicRestaurantSerializer):
    """In the public list. Both fields are null without a date search."""

    requested_time_available = serializers.BooleanField(
        read_only=True, default=None
    )
    available_times = serializers.JSONField(read_only=True, default=None)

    class Meta(PublicRestaurantSerializer.Meta):
        fields = [
            *PublicRestaurantSerializer.Meta.fields,
            'requested_time_available',
            'available_times',
        ]


class ManageRestaurantSerializer(PublicRestaurantSerializer):
    """The manager's view: the same fields, plus what is published."""

    layout_status = serializers.CharField(read_only=True)
    layout_published_by = serializers.CharField(
        source='layout_published_by.full_name', read_only=True, default=None
    )

    class Meta(PublicRestaurantSerializer.Meta):
        fields = [
            'id',
            *PublicRestaurantSerializer.Meta.fields,
            'is_published',
            'layout_status',
            'layout_published_at',
            'layout_published_by',
        ]
        read_only_fields = [
            *PublicRestaurantSerializer.Meta.read_only_fields,
            'slug',
            'layout_published_at',
        ]


class TeamRestaurantSerializer(serializers.ModelSerializer):
    """What the staff pages need to know about their own restaurant."""

    layout_status = serializers.CharField(read_only=True)

    class Meta:
        model = Restaurant
        fields = [
            'name',
            'slug',
            'logo',
            'timezone',
            'currency',
            'turnover_minutes',
            'is_published',
            'layout_status',
        ]
        read_only_fields = fields


DAY = 24 * 60  # Minutes


class OpeningPeriodSerializer(serializers.ModelSerializer):
    # Whole minutes only.
    opens_at = serializers.TimeField(format='%H:%M', input_formats=['%H:%M'])
    closes_at = serializers.TimeField(format='%H:%M', input_formats=['%H:%M'])

    class Meta:
        model = OpeningPeriod
        fields = ['weekday', 'opens_at', 'closes_at']


class DiningTimeSerializer(serializers.ModelSerializer):
    min_guests = serializers.IntegerField(min_value=1, max_value=MAX_GUESTS)
    max_guests = serializers.IntegerField(min_value=1, max_value=MAX_GUESTS)
    minutes = serializers.IntegerField(min_value=15, max_value=720)

    class Meta:
        model = DiningTime
        fields = ['min_guests', 'max_guests', 'minutes']

    def validate(self, attrs):
        if attrs['min_guests'] > attrs['max_guests']:
            raise serializers.ValidationError(
                'min_guests cannot be more than max_guests.'
            )
        return attrs


class BookingSettingsSerializer(serializers.ModelSerializer):
    """All booking rules together. Saving replaces both lists."""

    opening_hours = OpeningPeriodSerializer(
        source='opening_periods', many=True, max_length=50
    )
    dining_times = DiningTimeSerializer(many=True, max_length=MAX_GUESTS)

    class Meta:
        model = Restaurant
        fields = [
            'opening_hours',
            'slot_minutes',
            'dining_times',
            'booking_minutes',
            'turnover_minutes',
            'full_refund_hours',
            'half_refund_hours',
        ]
        # booking_minutes is changed on the restaurant itself.
        read_only_fields = ['booking_minutes']
        extra_kwargs = {
            name: {'required': True}
            for name in (
                'slot_minutes',
                'turnover_minutes',
                'full_refund_hours',
                'half_refund_hours',
            )
        }

    def validate_opening_hours(self, periods):
        """Refuse overlaps, also from Sunday night into Monday."""
        spans = []
        for period in periods:
            opens, closes = period['opens_at'], period['closes_at']
            start = (
                period['weekday'] * DAY + opens.hour * 60 + opens.minute
            )
            end = period['weekday'] * DAY + closes.hour * 60 + closes.minute
            if end <= start:
                end += DAY  # Closes on the next day.
            spans.append((start, end))
        spans.sort()
        if spans:
            # The first period again, one week later.
            first_start, first_end = spans[0]
            spans.append((first_start + 7 * DAY, first_end + 7 * DAY))
        for (_, end), (next_start, _) in zip(spans, spans[1:]):
            if next_start < end:
                raise serializers.ValidationError(
                    'Opening periods cannot overlap.'
                )
        return periods

    def validate_dining_times(self, rules):
        rules = sorted(rules, key=lambda rule: rule['min_guests'])
        for rule, following in zip(rules, rules[1:]):
            if following['min_guests'] <= rule['max_guests']:
                raise serializers.ValidationError(
                    'A party size can be in one rule only.'
                )
        return rules

    def validate(self, attrs):
        if attrs['half_refund_hours'] > attrs['full_refund_hours']:
            raise serializers.ValidationError(
                {
                    'half_refund_hours': [
                        'This cannot be more than full_refund_hours.'
                    ]
                }
            )
        return attrs

    @transaction.atomic
    def update(self, restaurant, validated_data):
        # Lock, so two saves at once cannot mix their lists.
        restaurant = Restaurant.objects.select_for_update().get(pk=restaurant.pk)
        lists = [
            (OpeningPeriod, validated_data.pop('opening_periods')),
            (DiningTime, validated_data.pop('dining_times')),
        ]
        for model, rows in lists:
            model.objects.filter(restaurant=restaurant).delete()
            model.objects.bulk_create(
                model(restaurant=restaurant, **row) for row in rows
            )
        for field, value in validated_data.items():
            setattr(restaurant, field, value)
        restaurant.save(update_fields=list(validated_data))
        return restaurant


class StaffCreateSerializer(RegisterSerializer):
    """Registration rules (email, password), but the role is always staff."""

    role = None  # Removes the field, so a role in the request is ignored.

    class Meta(RegisterSerializer.Meta):
        fields = ['email', 'full_name', 'password']

    @transaction.atomic
    def create(self, validated_data):
        # The view passes in the restaurant. It never comes from the request.
        restaurant = validated_data.pop('restaurant')
        user = super().create({**validated_data, 'role': User.Role.STAFF})
        Membership.objects.create(
            user=user, restaurant=restaurant, role=user.role
        )
        return user
