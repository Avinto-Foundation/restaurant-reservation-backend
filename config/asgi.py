"""
ASGI config for config project: the API, the admin site and the live maps.

uvicorn uses the variable named ``application``. The README has the command.
https://docs.djangoproject.com/en/6.1/howto/deployment/asgi/
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

# This loads Django, so it must come before the imports below.
http = get_asgi_application()

from channels.routing import ProtocolTypeRouter  # noqa: E402
from django.conf import settings  # noqa: E402
from django.contrib.staticfiles.handlers import (  # noqa: E402
    ASGIStaticFilesHandler,
)

from live.routing import live_maps  # noqa: E402

if settings.DEBUG:
    # The CSS of the admin site. runserver does this by itself, uvicorn does
    # not. A live server must serve its static files itself.
    http = ASGIStaticFilesHandler(http)

application = ProtocolTypeRouter({'http': http, 'websocket': live_maps})
