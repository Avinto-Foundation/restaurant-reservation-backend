from django.db import OperationalError
from psycopg_pool import PoolTimeout, TooManyRequests
from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.views import exception_handler


class ServerBusy(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    def __init__(self):
        message = 'The server is busy. Please try again soon.'
        super().__init__(message)
        self.detail = {'detail': message, 'code': 'server_busy'}


def handle(error, context):
    """The normal answers, and a 503 when no database connection got free."""
    if isinstance(error, OperationalError) and isinstance(
        error.__cause__, (PoolTimeout, TooManyRequests)
    ):
        error = ServerBusy()
    return exception_handler(error, context)
