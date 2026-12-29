from django.core.management.base import BaseCommand

from mails.sending import send_waiting


class Command(BaseCommand):
    help = 'Send the waiting emails once, now, without the worker.'

    def handle(self, *args, **options):
        self.stdout.write(f'Emails handled: {send_waiting()}')
