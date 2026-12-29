from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import mailers
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email

from mails.addresses import is_reserved
from mails.models import OutgoingEmail
from mails.sending import SMTP, describe
from mails.writing import write_message

CONTENT = {
    'title': 'Your booking is confirmed',
    'name': 'Asha',
    'before': ['This is only a test. There is no such booking.'],
    'rows': [
        ['Restaurant', 'Lakeside Kitchen'],
        ['Reference', 'SWT-TEST'],
        ['Time', 'Monday 01 March 2027, 19:00 (Asia/Kathmandu)'],
        ['Guests', '2'],
        ['Table', '4'],
        ['Deposit', 'NPR 500.00'],
    ],
    'after': ['If you cancel, you get back at most 50% of the deposit.'],
}


class Command(BaseCommand):
    help = 'Send one made-up email, to see how it looks and if sending works.'

    def add_arguments(self, parser):
        parser.add_argument('address')

    def handle(self, *args, address, **options):
        try:
            validate_email(address)
        except ValidationError:
            raise CommandError('This is not an email address.')
        if is_reserved(address):
            raise CommandError('This address is reserved for tests.')
        email = OutgoingEmail(
            key='test', recipient=address, subject='Test from Sweetable',
            content=CONTENT,
        )
        real = settings.EMAIL_MODE == SMTP
        message = write_message(email, with_html=real)
        del message.extra_headers['Message-ID']  # Each test is a new email.
        try:
            mailers.default.send_messages([message])
        except Exception as error:
            raise CommandError(f'It was not sent: {describe(error)}')
        self.stdout.write(
            'Sent.' if real else 'Only shown here, because EMAIL_MODE is console.'
        )
