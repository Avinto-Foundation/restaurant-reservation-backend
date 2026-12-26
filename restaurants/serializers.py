from django.db import transaction
from rest_framework import serializers

from accounts.models import User
from accounts.serializers import RegisterSerializer

from .models import Membership, Restaurant, RestaurantImage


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
            'logo',
            'primary_color',
            'secondary_color',
            'timezone',
            'booking_minutes',
            'default_deposit',
            'images',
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
        read_only_fields = ['slug', 'layout_published_at']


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
