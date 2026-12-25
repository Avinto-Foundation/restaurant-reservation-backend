"""Delete picture files from the disk when nothing uses them any more.

Django removes only the database row and leaves the file behind.
"""

from django.db import transaction
from django.db.models.signals import post_delete, pre_save
from django.dispatch import receiver

from .models import Restaurant, RestaurantImage


def delete_file_after_commit(file):
    # Wait for the commit: if the database change is undone, the file is
    # still needed.
    if file:
        name, storage = file.name, file.storage
        transaction.on_commit(lambda: storage.delete(name))


@receiver(pre_save, sender=Restaurant)
def delete_replaced_logo(sender, instance, **kwargs):
    old = Restaurant.objects.filter(pk=instance.pk).first()
    if old and old.logo != instance.logo:
        delete_file_after_commit(old.logo)


@receiver(post_delete, sender=Restaurant)
def delete_logo(sender, instance, **kwargs):
    delete_file_after_commit(instance.logo)


@receiver(post_delete, sender=RestaurantImage)
def delete_gallery_image(sender, instance, **kwargs):
    delete_file_after_commit(instance.image)
