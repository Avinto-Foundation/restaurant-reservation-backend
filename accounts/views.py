from rest_framework import generics
from rest_framework.permissions import AllowAny
from rest_framework_simplejwt.views import TokenRefreshView

from .serializers import RefreshSerializer, RegisterSerializer, UserSerializer


class RegisterView(generics.CreateAPIView):
    serializer_class = RegisterSerializer
    permission_classes = [AllowAny]
    # Ignore any old token the browser sends, so it cannot block registration.
    authentication_classes = []


class RefreshView(TokenRefreshView):
    serializer_class = RefreshSerializer


class MeView(generics.RetrieveAPIView):
    """Return the logged-in user. Login is required by the project default."""

    serializer_class = UserSerializer

    def get_object(self):
        return self.request.user
