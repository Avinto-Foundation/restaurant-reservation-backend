from django.core.management.base import BaseCommand

from bookings.emails import save_reminders


class Command(BaseCommand):
    help = (
        'Save a reminder for each confirmed booking in the next 24 hours. '
        'Each booking gets one. The worker does this every 5 minutes.'
    )

    def handle(self, *args, **options):
        self.stdout.write(f'Reminders saved: {save_reminders()}')
