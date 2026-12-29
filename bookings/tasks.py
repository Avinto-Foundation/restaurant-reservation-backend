from celery import shared_task

from .emails import save_reminders


@shared_task
def remind_guests():
    save_reminders()
