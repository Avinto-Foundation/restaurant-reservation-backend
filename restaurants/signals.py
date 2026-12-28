"""What happens when a restaurant changes.

Picture files that nothing uses any more are deleted from the disk, because
Django removes only the database row. And old copies leave the cache.
"""

from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from .cache import forget
from .models import DiningTime, OpeningPeriod, Restaurant, RestaurantImage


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


@receiver([post_save, post_delete], sender=Restaurant)
def forget_restaurant(sender, instance, **kwargs):
    forget(instance.pk)


# The API replaces both lists with bulk_create, which sends no signal. It
# also saves the restaurant, so the handler above runs then.
@receiver(post_save, sender=OpeningPeriod)
@receiver(post_save, sender=DiningTime)
def forget_booking_rules(sender, instance, **kwargs):
    forget(instance.restaurant_id)
