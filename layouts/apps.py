from django.apps import AppConfig


class LayoutsConfig(AppConfig):
    name = 'layouts'

    def ready(self):
        # Importing the file connects its signal handlers.
        from . import signals  # noqa: F401
