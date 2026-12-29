# So that the jobs of all apps belong to this Celery app.
from .celery import app as celery_app

__all__ = ['celery_app']
