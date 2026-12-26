import math
import uuid

from rest_framework import serializers

from .geometry import validate_positive
from .models import (
    MAX_FEATURE_LENGTH,
    MAX_FEATURES,
    Floor,
    FloorItem,
    Table,
    TablePhoto,
    Zone,
)

MAX_OBJECTS = 300


def repeated(values):
    """Return the values that appear more than once."""
    seen, again = set(), set()
    for value in values:
        (again if value in seen else seen).add(value)
    return sorted(again)


class NumberField(serializers.FloatField):
    """A normal number. FloatField alone also accepts "nan" and "inf"."""

    def to_internal_value(self, data):
        try:
            value = super().to_internal_value(data)
        except OverflowError:  # A whole number too big for a float.
            self.fail('invalid')
        if not math.isfinite(value):
            self.fail('invalid')
        return value


class FloorSerializer(serializers.ModelSerializer):
    width = NumberField(required=False, validators=[validate_positive])
    height = NumberField(required=False, validators=[validate_positive])
    layout_status = serializers.CharField(
        source='restaurant.layout_status', read_only=True
    )

    class Meta:
        model = Floor
        fields = [
            'id',
            'name',
            'position',
            'width',
            'height',
            'version',
            'layout_status',
        ]
        read_only_fields = ['version']
        # Without a position, the first free one is used.
        extra_kwargs = {'position': {'required': False}}


class LayoutObjectSerializer(serializers.ModelSerializer):
    # Written out, because a normal id field cannot be sent by the frontend.
    id = serializers.UUIDField(default=uuid.uuid4)
    x = NumberField()
    y = NumberField()
    width = NumberField(validators=[validate_positive])
    height = NumberField(validators=[validate_positive])


BOX = ['x', 'y', 'width', 'height']


class ZoneSerializer(LayoutObjectSerializer):
    class Meta:
        model = Zone
        fields = ['id', 'name', 'kind', *BOX]


class TablePhotoSerializer(serializers.ModelSerializer):
    class Meta:
        model = TablePhoto
        fields = ['id', 'image']


class TableSerializer(LayoutObjectSerializer):
    features = serializers.ListField(
        child=serializers.CharField(max_length=MAX_FEATURE_LENGTH),
        max_length=MAX_FEATURES,
        required=False,
    )
    # Photos have their own endpoints, so photos in a layout are ignored.
    photos = TablePhotoSerializer(many=True, read_only=True)

    class Meta:
        model = Table
        fields = [
            'id',
            'zone',
            'number',
            'shape',
            'min_guests',
            'max_guests',
            'features',
            'is_joinable',
            *BOX,
            'rotation',
            'is_premium',
            'deposit',
            'photos',
        ]
        # The server works out the zone, so a zone in the request is ignored.
        read_only_fields = ['zone']

    def to_internal_value(self, data):
        # Unknown fields are normally ignored. For this old one that would
        # quietly change the size of every table.
        if isinstance(data, dict) and 'seats' in data:
            raise serializers.ValidationError(
                {'seats': ['Use min_guests and max_guests instead of seats.']}
            )
        return super().to_internal_value(data)

    def validate(self, data):
        # A field that was left out gets its default, so compare with that.
        smallest, largest = (
            data.get(name, Table._meta.get_field(name).default)
            for name in ('min_guests', 'max_guests')
        )
        if smallest > largest:
            raise serializers.ValidationError(
                {
                    'min_guests': [
                        f'This must not be more than max_guests ({largest}).'
                    ]
                }
            )
        return data


class FloorItemSerializer(LayoutObjectSerializer):
    class Meta:
        model = FloorItem
        fields = ['id', 'kind', 'label', *BOX, 'rotation']


class LayoutSerializer(serializers.ModelSerializer):
    """A whole floor. PUT reads only version, zones, tables and items.

    This checks what can be checked from the request alone. services.py
    checks the rest, such as the floor size and ids used elsewhere.
    """

    version = serializers.IntegerField(min_value=1)
    # All three lists are required. A forgotten list must be an error, not a
    # reason to delete every table.
    zones = ZoneSerializer(many=True)
    tables = TableSerializer(many=True)
    items = FloorItemSerializer(many=True)

    class Meta:
        model = Floor
        fields = [
            'id',
            'name',
            'position',
            'width',
            'height',
            'version',
            'zones',
            'tables',
            'items',
        ]
        read_only_fields = ['name', 'position', 'width', 'height']

    def validate(self, data):
        rows = [*data['zones'], *data['tables'], *data['items']]
        if len(rows) > MAX_OBJECTS:
            raise serializers.ValidationError(
                f'A floor can have at most {MAX_OBJECTS} objects.'
            )
        for repeat in repeated(row['id'] for row in rows):
            raise serializers.ValidationError(f'The id {repeat} is repeated.')
        for repeat in repeated(row['number'] for row in data['tables']):
            raise serializers.ValidationError(
                {'tables': [f'Table number {repeat} is repeated.']}
            )
        return data


class ManageLayoutSerializer(LayoutSerializer):
    """The manager's view: the same layout, plus draft or published."""

    layout_status = serializers.CharField(
        source='restaurant.layout_status', read_only=True
    )

    class Meta(LayoutSerializer.Meta):
        fields = [*LayoutSerializer.Meta.fields, 'layout_status']
