from celery import shared_task

from . import sending


@shared_task
def send_emails():
    sending.send_waiting()


@shared_task
def forget_old_emails():
    sending.forget_old_content()
