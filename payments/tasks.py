"""One job for each payment and refund, so a slow one keeps nobody waiting."""

from celery import shared_task

from . import jobs, refunds

# The schedule makes the same jobs again after a minute.
EXPIRES = 55


@shared_task
def check_payments():
    for pk in jobs.open_payments().values_list('pk', flat=True):
        check_one_payment.apply_async([pk], expires=EXPIRES)


@shared_task
def check_one_payment(pk):
    jobs.try_job(jobs.check_open_payment, pk)


@shared_task
def end_offers():
    for pk in list(jobs.unanswered_offers().values_list('pk', flat=True)):
        jobs.try_job(jobs.end_offer, pk)


@shared_task
def send_refunds():
    for action, pk in refunds.due_work():
        handle_one_refund.apply_async([action.__name__, pk], expires=EXPIRES)


@shared_task
def handle_one_refund(name, pk):
    actions = {
        action.__name__: action
        for action in (refunds.follow_up, refunds.send_refund)
    }
    jobs.try_job(actions[name], pk)
