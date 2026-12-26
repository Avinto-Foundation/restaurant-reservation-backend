from django.core.management.base import BaseCommand, CommandError

from bookings.emails import send_reminders


class Command(BaseCommand):
    help = (
        'Email a reminder for each confirmed booking in the next 24 hours. '
        'Each booking gets one. Run this every few minutes.'
    )

    def handle(self, *args, **options):
        sent, failed = send_reminders()
        self.stdout.write(f'Reminders sent: {sent}, failed: {failed}')
        if failed:
            raise CommandError('Failed reminders are tried again next time.')
