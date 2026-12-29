from django.core.management.base import BaseCommand, CommandError

from payments import jobs
from payments.refunds import send_due_refunds


class Command(BaseCommand):
    help = (
        'Check unfinished payments, end unanswered offers and send refunds. '
        'The worker does this every minute; this does it once, now.'
    )

    def handle(self, *args, **options):
        payments = list(jobs.open_payments().values_list('pk', flat=True))
        offers = list(jobs.unanswered_offers().values_list('pk', flat=True))
        done = [jobs.try_job(jobs.check_open_payment, pk) for pk in payments]
        done += [jobs.try_job(jobs.end_offer, pk) for pk in offers]
        problems = done.count(False) + send_due_refunds()
        self.stdout.write(f'Payments checked. Problems: {problems}')
        if problems:
            raise CommandError('The next run tries these again.')
