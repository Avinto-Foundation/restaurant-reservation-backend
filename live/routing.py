from channels.routing import URLRouter
from django.conf import settings
from django.urls import path

from .consumers import PublicMap, TeamMap

router = URLRouter(
    [
        path('ws/v1/restaurants/<slug:slug>/live/', PublicMap.as_asgi()),
        path('ws/v1/manage/live/', TeamMap.as_asgi()),
    ]
)


def is_allowed(scope):
    """Does a page of an allowed website open this connection?

    Browsers do not apply CORS to WebSockets, so the server must compare. It
    is an exact comparison, as for the API. A connection without an origin
    does not come from a browser page and is refused.
    """
    origins = [value for name, value in scope['headers'] if name == b'origin']
    allowed = [site.encode() for site in settings.CORS_ALLOWED_ORIGINS]
    return len(origins) == 1 and origins[0] in allowed


async def live_maps(scope, receive, send):
    known = any(
        route.pattern.match(scope['path'].lstrip('/'))
        for route in router.routes
    )
    if known and is_allowed(scope):
        await router(scope, receive, send)
    else:
        # Before accepting, so the browser sees a 403.
        await send({'type': 'websocket.close'})
