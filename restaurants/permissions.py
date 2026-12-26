from rest_framework.permissions import IsAuthenticated

from accounts.models import User


class IsTeam(IsAuthenticated):
    """Managers and staff. No login gives 401. A guest gives 403."""

    message = 'Only restaurant managers and staff can do this.'

    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.user.role in (
            User.Role.MANAGER,
            User.Role.STAFF,
        )


class IsManager(IsAuthenticated):
    """No login gives 401. A guest or staff member gives 403."""

    message = 'Only restaurant managers can do this.'

    def has_permission(self, request, view):
        return (
            super().has_permission(request, view)
            and request.user.role == User.Role.MANAGER
        )
