"""The maths of a floor plan. Nothing here uses the database.

x and y are the top-left corner of an object BEFORE it is rotated. Objects
rotate around their centre, so rotating never moves the centre.
"""

from math import cos, hypot, isfinite, radians, sin

from django.core.exceptions import ValidationError

# Rotation maths gives tiny rounding errors, such as -0.000000000000003.
# Without this, an object placed exactly against a wall could be refused.
TOLERANCE = 0.01


def validate_positive(value):
    if not (isfinite(value) and value > 0):
        raise ValidationError('This must be more than 0.')


def centre(thing):
    return thing.x + thing.width / 2, thing.y + thing.height / 2


def is_inside_floor(thing, floor):
    """Check the shape as it looks after rotation, not before."""
    angle = radians(getattr(thing, 'rotation', 0))  # Zones do not rotate.
    across, down = abs(cos(angle)), abs(sin(angle))
    if getattr(thing, 'shape', None) == 'round':
        # A circle has no corners, so rotating it must not make it wider.
        half_width = hypot(thing.width * across, thing.height * down) / 2
        half_height = hypot(thing.width * down, thing.height * across) / 2
    else:
        half_width = (thing.width * across + thing.height * down) / 2
        half_height = (thing.width * down + thing.height * across) / 2

    centre_x, centre_y = centre(thing)
    return (
        centre_x - half_width >= -TOLERANCE
        and centre_y - half_height >= -TOLERANCE
        and centre_x + half_width <= floor.width + TOLERANCE
        and centre_y + half_height <= floor.height + TOLERANCE
    )


def find_zone(table, zones):
    """Return the smallest zone that contains the table's centre, or None."""
    x, y = centre(table)
    matches = [
        zone
        for zone in zones
        if zone.x <= x <= zone.x + zone.width
        and zone.y <= y <= zone.y + zone.height
    ]
    # The id settles a tie, so saving again always gives the same answer.
    return min(
        matches,
        key=lambda zone: (zone.width * zone.height, str(zone.pk)),
        default=None,
    )
