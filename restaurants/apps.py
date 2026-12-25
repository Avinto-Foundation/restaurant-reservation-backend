from django.apps import AppConfig


class RestaurantsConfig(AppConfig):
    name = 'restaurants'

    def ready(self):
        # Importing the file connects its signal handlers.
        from . import signals  # noqa: F401
