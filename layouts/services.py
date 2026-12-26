"""Everything that changes a floor, its layout or its table photos.

Each function is one transaction: either all of it is saved or none of it.
Each one locks the restaurant first, so changes to one restaurant take turns.
That is what stops two floors from taking the same table number at once, and
what stops a floor from changing while the layout is being published.
"""

import uuid

from django.db import IntegrityError, transaction
from django.db.models import Max, prefetch_related_objects
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from restaurants.models import Restaurant

from .geometry import find_zone, is_inside_floor
from .models import (
    MAX_FLOORS,
    MAX_TABLE_NUMBER,
    MAX_TABLE_PHOTOS,
    Floor,
    FloorItem,
    Table,
    TablePhoto,
    Zone,
)

# Load these together with floors, so tables do not need a query each.
LAYOUT_PARTS = ['zones', 'tables__photos', 'items']


class Conflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = 'conflict'


def lock_restaurant(restaurant):
    """Lock the restaurant and return it as it is saved right now."""
    return Restaurant.objects.select_for_update().get(pk=restaurant.pk)


def refuse_if_published(restaurant):
    if restaurant.layout_published_at:
        raise Conflict('The layout is published and cannot be changed.')


def lock_draft(restaurant):
    """Lock the restaurant. A published layout gives 409."""
    restaurant = lock_restaurant(restaurant)
    refuse_if_published(restaurant)
    return restaurant


def lock_floor(restaurant, floor_id):
    """Lock and return a floor. Another restaurant's floor gives 404."""
    lock_draft(restaurant)
    return get_object_or_404(
        restaurant.floors.select_for_update(), pk=floor_id
    )


# Floors


def free_positions(restaurant):
    taken = restaurant.floors.values_list('position', flat=True)
    free = sorted(set(range(1, MAX_FLOORS + 1)) - set(taken))
    if not free:
        raise Conflict(f'A restaurant can have at most {MAX_FLOORS} floors.')
    return free


def position_taken():
    return ValidationError({'position': ['Another floor has this position.']})


@transaction.atomic
def create_floor(restaurant, data):
    lock_draft(restaurant)
    free = free_positions(restaurant)
    data = {'position': free[0], **data}
    if data['position'] not in free:
        raise position_taken()
    return Floor.objects.create(restaurant=restaurant, **data)


@transaction.atomic
def update_floor(restaurant, floor_id, data):
    floor = lock_floor(restaurant, floor_id)
    for field, value in data.items():
        setattr(floor, field, value)

    others = restaurant.floors.exclude(pk=floor.pk)
    if others.filter(position=floor.position).exists():
        raise position_taken()
    if 'width' in data or 'height' in data:
        check_inside(
            floor, [*floor.zones.all(), *floor.tables.all(), *floor.items.all()]
        )
    floor.save()
    return floor


@transaction.atomic
def delete_floor(restaurant, floor_id):
    lock_floor(restaurant, floor_id).delete()


@transaction.atomic
def duplicate_floor(restaurant, floor_id):
    source = lock_floor(restaurant, floor_id)
    position = free_positions(restaurant)[0]
    zones = list(source.zones.all())
    tables = list(source.tables.all())
    items = list(source.items.all())

    last = restaurant.tables.aggregate(last=Max('number'))['last'] or 0
    if last + len(tables) > MAX_TABLE_NUMBER:
        raise Conflict(f'Table numbers cannot go above {MAX_TABLE_NUMBER}.')

    copy = Floor.objects.create(
        restaurant=restaurant,
        name=f'{source.name[:45]} copy',  # The name can have 50 letters.
        position=position,
        width=source.width,
        height=source.height,
    )
    # Photos are not copied: they show the old tables, not the new ones.
    # A new id makes Django save a new row and leave the old one alone.
    new_zone_ids = {None: None}
    for zone in zones:
        old_id, zone.pk = zone.pk, uuid.uuid4()
        new_zone_ids[old_id] = zone.pk
        zone.floor = copy
    for number, table in enumerate(tables, start=last + 1):
        table.pk = uuid.uuid4()
        table.floor = copy
        table.number = number
        table.zone_id = new_zone_ids[table.zone_id]
    for item in items:
        item.pk = uuid.uuid4()
        item.floor = copy

    Zone.objects.bulk_create(zones)
    Table.objects.bulk_create(tables)
    FloorItem.objects.bulk_create(items)
    return copy


# Layouts


def layout_error(message):
    # The same shape that DRF uses for errors about the whole request.
    return ValidationError({'non_field_errors': [message]})


def check_inside(floor, things):
    outside = [thing for thing in things if not is_inside_floor(thing, floor)]
    if outside:
        names = ', '.join(f'{thing} ({thing.pk})' for thing in outside[:5])
        raise layout_error(f'Outside the floor: {names}.')


def check_ids(floor, model, things):
    """Refuse ids that belong to another floor, in any restaurant."""
    ids = [thing.pk for thing in things]
    if model.objects.filter(pk__in=ids).exclude(floor=floor).exists():
        raise id_taken()


def id_taken():
    return layout_error('An id is already used on another floor.')


def check_numbers(floor, tables):
    used = (
        Table.objects.filter(
            restaurant_id=floor.restaurant_id,
            number__in=[table.number for table in tables],
        )
        .exclude(floor=floor)
        .values_list('number', flat=True)
    )
    if used:
        numbers = ', '.join(str(number) for number in used)
        raise ValidationError(
            {'tables': [f'Numbers used on another floor: {numbers}.']}
        )


def sync(floor, model, things):
    """Make the floor's saved rows match the list that was sent."""
    saved = model.objects.filter(floor=floor)
    saved.exclude(pk__in=[thing.pk for thing in things]).delete()

    saved_ids = set(saved.values_list('pk', flat=True))
    new = [thing for thing in things if thing.pk not in saved_ids]
    old = [thing for thing in things if thing.pk in saved_ids]
    try:
        model.objects.bulk_create(new)
    except IntegrityError:
        # Another restaurant saved the same id after check_ids looked.
        raise id_taken()
    # Update rows instead of replacing them: bookings will point to them.
    fields = [f.name for f in model._meta.fields if not f.primary_key]
    model.objects.bulk_update(old, fields)


@transaction.atomic
def save_layout(restaurant, floor_id, data):
    """Replace a floor's layout and return the floor as it was saved."""
    floor = lock_floor(restaurant, floor_id)
    if data['version'] != floor.version:
        raise Conflict(
            'This floor was changed by another save. Load it again first.'
        )

    # Build everything in memory and check it before saving anything.
    zones = [Zone(floor=floor, **row) for row in data['zones']]
    tables = [
        Table(floor=floor, restaurant=restaurant, **row)
        for row in data['tables']
    ]
    items = [FloorItem(floor=floor, **row) for row in data['items']]

    check_inside(floor, [*zones, *tables, *items])
    check_ids(floor, Zone, zones)
    check_ids(floor, Table, tables)
    check_ids(floor, FloorItem, items)
    check_numbers(floor, tables)

    sync(floor, Zone, zones)  # First, because tables point to zones.
    for table in tables:
        table.zone = find_zone(table, zones)
    sync(floor, Table, tables)
    sync(floor, FloorItem, items)

    floor.version += 1
    floor.save(update_fields=['version'])
    # Read the result now, while the lock keeps other saves out.
    prefetch_related_objects([floor], *LAYOUT_PARTS)
    return floor


@transaction.atomic
def publish_layout(restaurant, user):
    """Make the layout public and lock it for good."""
    restaurant = lock_draft(restaurant)
    if not restaurant.floors.exists():
        raise Conflict('Add a floor before publishing.')
    empty = restaurant.floors.filter(tables=None)
    if empty:
        names = ', '.join(floor.name for floor in empty)
        raise Conflict(f'Every floor needs a table. Floors without one: {names}.')

    restaurant.layout_published_at = timezone.now()
    restaurant.layout_published_by = user
    restaurant.save(
        update_fields=['layout_published_at', 'layout_published_by']
    )
    return restaurant


# Table photos. They do not change the layout, so they can still be added and
# deleted after publishing.


@transaction.atomic
def add_photo(restaurant, table_id, image):
    lock_restaurant(restaurant)  # So two uploads cannot both be the third.
    table = get_object_or_404(restaurant.tables, pk=table_id)
    if table.photos.count() >= MAX_TABLE_PHOTOS:
        raise Conflict(f'A table can have at most {MAX_TABLE_PHOTOS} photos.')
    return TablePhoto.objects.create(table=table, image=image)
