from rest_framework import status
from rest_framework.exceptions import APIException


class ServiceUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE


def provider_unavailable(message):
    error = ServiceUnavailable(message)
    error.detail = {'detail': message, 'code': 'provider_unavailable'}
    return error
