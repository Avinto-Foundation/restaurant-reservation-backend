from django.db import migrations
from django.db.models import OuterRef, Subquery


def copy_rules(apps, schema_editor):
    """Bookings made before this change get their restaurant's rules."""
    Booking = apps.get_model('bookings', 'Booking')
    Restaurant = apps.get_model('restaurants', 'Restaurant')
    rules = Restaurant.objects.filter(pk=OuterRef('restaurant'))
    Booking.objects.update(
        full_refund_hours=Subquery(rules.values('full_refund_hours')),
        half_refund_hours=Subquery(rules.values('half_refund_hours')),
    )


class Migration(migrations.Migration):

    dependencies = [
        ('bookings', '0002_booking_management'),
    ]

    operations = [
        migrations.RunPython(copy_rules, migrations.RunPython.noop),
    ]
