import django.core.validators
import django.db.models.deletion
from django.db import migrations, models

import layouts.geometry
import restaurants.validators

GUEST_LIMITS = [
    django.core.validators.MinValueValidator(1),
    django.core.validators.MaxValueValidator(20),
]


class Migration(migrations.Migration):

    dependencies = [
        ('layouts', '0001_initial'),
    ]

    operations = [
        # Floors: 1 to 5, and a default size in metres.
        migrations.RemoveConstraint(
            model_name='floor',
            name='floor_position_1_to_3',
        ),
        migrations.AlterField(
            model_name='floor',
            name='position',
            field=models.PositiveSmallIntegerField(validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(5)]),
        ),
        migrations.AddConstraint(
            model_name='floor',
            constraint=models.CheckConstraint(condition=models.Q(('position__range', (1, 5))), name='floor_position_1_to_5'),
        ),
        migrations.AlterField(
            model_name='floor',
            name='width',
            field=models.FloatField(default=14, validators=[layouts.geometry.validate_positive]),
        ),
        migrations.AlterField(
            model_name='floor',
            name='height',
            field=models.FloatField(default=13, validators=[layouts.geometry.validate_positive]),
        ),
        # Tables: a rename keeps every old seats value as max_guests.
        migrations.RenameField(
            model_name='table',
            old_name='seats',
            new_name='max_guests',
        ),
        migrations.AddField(
            model_name='table',
            name='min_guests',
            field=models.PositiveSmallIntegerField(default=1, validators=GUEST_LIMITS),
        ),
        migrations.AddConstraint(
            model_name='table',
            constraint=models.CheckConstraint(condition=models.Q(('max_guests__lte', 20), ('min_guests__gte', 1), ('min_guests__lte', models.F('max_guests'))), name='table_guests_1_to_20_min_up_to_max'),
        ),
        migrations.AddField(
            model_name='table',
            name='features',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='table',
            name='is_joinable',
            field=models.BooleanField(default=False, help_text='Can be pushed together with another table.'),
        ),
        migrations.CreateModel(
            name='TablePhoto',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('image', models.ImageField(upload_to=restaurants.validators.table_photo_path, validators=[restaurants.validators.validate_image_upload])),
                ('table', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='photos', to='layouts.table')),
            ],
            options={
                'ordering': ['id'],
            },
        ),
        # New kinds.
        migrations.AlterField(
            model_name='flooritem',
            name='kind',
            field=models.CharField(choices=[('chair', 'Chair'), ('plant', 'Plant'), ('window', 'Window'), ('washroom', 'Washroom'), ('counter', 'Counter'), ('stage', 'Stage'), ('wall', 'Wall'), ('door', 'Door'), ('sofa', 'Sofa'), ('umbrella', 'Umbrella'), ('entrance', 'Entrance')], max_length=10),
        ),
        migrations.AlterField(
            model_name='zone',
            name='kind',
            field=models.CharField(choices=[('indoor', 'Indoor'), ('balcony', 'Balcony'), ('riverside', 'Riverside'), ('oceanside', 'Oceanside'), ('window', 'Window'), ('stage', 'Stage'), ('terrace', 'Terrace'), ('bar', 'Bar'), ('other', 'Other')], max_length=10),
        ),
    ]
