"""Delete photo files from the disk when their row is deleted.

This also runs when a table or floor is deleted and takes its photos along.
"""

from django.db.models.signals import post_delete
from django.dispatch import receiver

from restaurants.signals import delete_file_after_commit

from .models import TablePhoto


@receiver(post_delete, sender=TablePhoto)
def delete_table_photo(sender, instance, **kwargs):
    delete_file_after_commit(instance.image)
