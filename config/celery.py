"""Background jobs. The README has the commands for the worker and beat."""

import os

from celery import Celery

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

app = Celery('sweetable')
app.config_from_object('django.conf:settings', namespace='CELERY')
app.autodiscover_tasks()
