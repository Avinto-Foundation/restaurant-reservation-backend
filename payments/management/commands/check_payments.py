import logging

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from payments.attempts import should_close
from payments.models import Payment, TableOffer
from payments.offers import end_unanswered_offer
from payments.providers import get_provider
from payments.providers.base import ProviderUnavailable
from payments.refunds import send_due_refunds
from payments.results import check_payment

logger = logging.getLogger(__name__)


def check_open_payment(payment):
    if should_close(payment):
        try:
            get_provider(payment.provider).close_page(payment)
        except ProviderUnavailable:
            pass  # The check below decides what this means.
    check_payment(payment)


def run(rows, action):
    """One problem must not stop the rest. Return the number of problems."""
    problems = 0
    for row in rows:
        try:
            action(row)
        except ProviderUnavailable:
            problems += 1  # The next run asks again.
        except Exception as error:
            problems += 1
            logger.error('%s %s: %s', action.__name__, row.pk, type(error).__name__)
    return problems


class Command(BaseCommand):
    help = (
        'Check unfinished payments, end unanswered offers and send refunds. '
        'Run this every minute.'
    )

    def handle(self, *args, **options):
        # Every open attempt, also replaced ones and those of expired bookings.
        payments = Payment.objects.filter(
            status__in=Payment.OPEN
        ).select_related('booking')
        offers = TableOffer.objects.filter(
            status=TableOffer.Status.OPEN, expires_at__lte=timezone.now()
        ).select_related('payment')
        problems = run(list(payments), check_open_payment)
        problems += run(list(offers), end_unanswered_offer)
        problems += send_due_refunds()
        self.stdout.write(f'Payments checked. Problems: {problems}')
        if problems:
            raise CommandError('The next run tries these again.')
