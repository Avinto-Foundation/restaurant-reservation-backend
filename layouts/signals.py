"""What happens when a layout or its photos change.

Photo files are deleted from the disk with their row, also when a table or
floor takes its photos along. And old copies leave the cache.
"""

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from restaurants.cache import forget
from restaurants.signals import delete_file_after_commit

from .models import Floor, Table, TablePhoto


@receiver(post_delete, sender=TablePhoto)
def delete_table_photo(sender, instance, **kwargs):
    delete_file_after_commit(instance.image)


# Zones and items are only saved together with their floor.
@receiver([post_save, post_delete], sender=Floor)
@receiver(post_save, sender=Table)
def forget_layout(sender, instance, **kwargs):
    forget(instance.restaurant_id)


@receiver([post_save, post_delete], sender=TablePhoto)
def forget_photo(sender, instance, **kwargs):
    table = Table.objects.filter(pk=instance.table_id)
    for restaurant_id in table.values_list('restaurant_id', flat=True):
        forget(restaurant_id)
