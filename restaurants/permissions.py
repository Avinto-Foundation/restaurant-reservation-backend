from rest_framework.permissions import IsAuthenticated

from accounts.models import User


class IsManager(IsAuthenticated):
    """No login gives 401. A guest or staff member gives 403."""

    message = 'Only restaurant managers can do this.'

    def has_permission(self, request, view):
        return (
            super().has_permission(request, view)
            and request.user.role == User.Role.MANAGER
        )
