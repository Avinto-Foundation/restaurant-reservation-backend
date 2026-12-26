from django.db import transaction
from django.db.models import Max
from rest_framework import generics, mixins, status
from rest_framework.exceptions import APIException, NotFound
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny

from accounts.models import User
from accounts.serializers import UserSerializer

from .models import Membership, Restaurant
from .permissions import IsManager
from .serializers import (
    BookingSettingsSerializer,
    ManageRestaurantSerializer,
    PublicRestaurantSerializer,
    RestaurantImageSerializer,
    StaffCreateSerializer,
)


class AlreadyHasRestaurant(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = 'You already have a restaurant.'
    default_code = 'already_has_restaurant'


class ManagerMixin:
    """For manager pages. Finds the restaurant from the logged-in user."""

    permission_classes = [IsManager]

    def get_restaurant(self):
        # Only the user's own membership is used, never an id from the
        # request, so a manager cannot reach another restaurant.
        restaurant = Restaurant.objects.filter(
            memberships__user=self.request.user,
            memberships__role=User.Role.MANAGER,
        ).first()
        if restaurant is None:
            raise NotFound('You have not created a restaurant yet.')
        return restaurant


class ManageRestaurantView(
    ManagerMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    generics.GenericAPIView,
):
    serializer_class = ManageRestaurantSerializer

    def get_object(self):
        restaurant = self.get_restaurant()
        if self.request.method == 'PATCH':
            # A save writes every column. Without this lock it could write
            # back old values and undo a layout published a moment ago.
            restaurant = Restaurant.objects.select_for_update().get(
                pk=restaurant.pk
            )
        return restaurant

    def get(self, request):
        return self.retrieve(request)

    def post(self, request):
        return self.create(request)

    @transaction.atomic
    def patch(self, request):
        return self.partial_update(request)

    @transaction.atomic
    def perform_create(self, serializer):
        # Lock the user's row, so two requests at once must take turns.
        user = User.objects.select_for_update().get(pk=self.request.user.pk)
        if Membership.objects.filter(user=user).exists():
            raise AlreadyHasRestaurant()
        restaurant = serializer.save()
        Membership.objects.create(
            user=user, restaurant=restaurant, role=User.Role.MANAGER
        )


class ManageBookingSettingsView(ManagerMixin, generics.RetrieveUpdateAPIView):
    serializer_class = BookingSettingsSerializer
    http_method_names = ['get', 'put', 'head', 'options']

    def get_object(self):
        return self.get_restaurant()


class ManageImageCreateView(ManagerMixin, generics.CreateAPIView):
    serializer_class = RestaurantImageSerializer

    def perform_create(self, serializer):
        restaurant = self.get_restaurant()
        extra = {}
        if 'order' not in serializer.validated_data:
            # No order was sent, so put the new image last.
            last = restaurant.images.aggregate(last=Max('order'))['last']
            extra['order'] = 0 if last is None else last + 1
        serializer.save(restaurant=restaurant, **extra)


class ManageImageDeleteView(ManagerMixin, generics.DestroyAPIView):
    def get_queryset(self):
        return self.get_restaurant().images.all()


class StaffQuerysetMixin(ManagerMixin):
    def get_queryset(self):
        # Only active staff of this restaurant. The manager is not in this
        # list, so managers cannot remove themselves.
        return User.objects.filter(
            membership__restaurant=self.get_restaurant(),
            membership__role=User.Role.STAFF,
            is_active=True,
        ).order_by('full_name', 'id')


class ManageStaffListView(StaffQuerysetMixin, generics.ListCreateAPIView):
    def get_serializer_class(self):
        if self.request.method == 'POST':
            return StaffCreateSerializer
        return UserSerializer

    def perform_create(self, serializer):
        serializer.save(restaurant=self.get_restaurant())


class ManageStaffDeleteView(StaffQuerysetMixin, generics.DestroyAPIView):
    def perform_destroy(self, user):
        # Keep the account and its history, but block login and old tokens.
        user.is_active = False
        user.save(update_fields=['is_active'])


class PublicPagination(PageNumberPagination):
    page_size = 20


class PublicRestaurantMixin:
    serializer_class = PublicRestaurantSerializer
    permission_classes = [AllowAny]
    # Ignore any old token the browser sends, so it cannot block the page.
    authentication_classes = []
    queryset = Restaurant.objects.filter(is_published=True).prefetch_related(
        'images'
    )


class PublicRestaurantListView(PublicRestaurantMixin, generics.ListAPIView):
    pagination_class = PublicPagination


class PublicRestaurantDetailView(
    PublicRestaurantMixin, generics.RetrieveAPIView
):
    lookup_field = 'slug'
