from django.shortcuts import get_object_or_404
from rest_framework import generics, status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from restaurants.cache import remember
from restaurants.models import Restaurant
from restaurants.serializers import ManageRestaurantSerializer
from restaurants.views import ManagerMixin

from . import services
from .models import TablePhoto
from .serializers import (
    FloorSerializer,
    LayoutSerializer,
    ManageLayoutSerializer,
    TablePhotoSerializer,
)

# ManagerMixin finds the restaurant from the logged-in user. Floors are always
# looked up inside that restaurant, so another manager's floor gives 404.


class FloorManagerMixin(ManagerMixin):
    def get_restaurant(self):
        restaurant = super().get_restaurant()
        if self.request.method != 'GET':
            # Say "published" before complaining about the data. services.py
            # checks again after locking, which is the check that counts.
            services.refuse_if_published(restaurant)
        return restaurant


class ManageFloorListView(FloorManagerMixin, generics.ListCreateAPIView):
    serializer_class = FloorSerializer

    def get_queryset(self):
        return self.get_restaurant().floors.all()

    def create(self, request):
        restaurant = self.get_restaurant()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        floor = services.create_floor(restaurant, serializer.validated_data)
        return Response(
            self.get_serializer(floor).data, status=status.HTTP_201_CREATED
        )


class ManageFloorDetailView(FloorManagerMixin, APIView):
    def patch(self, request, pk):
        restaurant = self.get_restaurant()
        floor = get_object_or_404(restaurant.floors, pk=pk)
        serializer = FloorSerializer(floor, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        floor = services.update_floor(restaurant, pk, serializer.validated_data)
        return Response(FloorSerializer(floor).data)

    def delete(self, request, pk):
        services.delete_floor(self.get_restaurant(), pk)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ManageFloorDuplicateView(FloorManagerMixin, APIView):
    def post(self, request, pk):
        copy = services.duplicate_floor(self.get_restaurant(), pk)
        return Response(
            FloorSerializer(copy).data, status=status.HTTP_201_CREATED
        )


class ManageLayoutView(FloorManagerMixin, APIView):
    def answer(self, floor):
        # The request is needed to build full picture addresses.
        context = {'request': self.request}
        return Response(ManageLayoutSerializer(floor, context=context).data)

    def get(self, request, pk):
        floors = self.get_restaurant().floors.prefetch_related(
            *services.LAYOUT_PARTS
        )
        return self.answer(get_object_or_404(floors, pk=pk))

    def put(self, request, pk):
        restaurant = self.get_restaurant()
        floor = get_object_or_404(restaurant.floors, pk=pk)
        serializer = LayoutSerializer(floor, data=request.data)
        serializer.is_valid(raise_exception=True)
        saved = services.save_layout(restaurant, pk, serializer.validated_data)
        # Send back what was saved, so the editor need not load it again.
        return self.answer(saved)


class ManageLayoutPublishView(ManagerMixin, APIView):
    def post(self, request):
        restaurant = self.get_restaurant()
        # Only a real JSON true counts, because this cannot be undone.
        data = request.data if isinstance(request.data, dict) else {}
        if data.get('confirm') is not True:
            raise ValidationError(
                {
                    'confirm': [
                        'Send true to publish. This cannot be undone.'
                    ]
                }
            )
        restaurant = services.publish_layout(restaurant, request.user)
        context = {'request': request}
        return Response(
            ManageRestaurantSerializer(restaurant, context=context).data
        )


class ManageTablePhotoCreateView(ManagerMixin, generics.CreateAPIView):
    serializer_class = TablePhotoSerializer

    def perform_create(self, serializer):
        serializer.instance = services.add_photo(
            self.get_restaurant(),
            self.kwargs['table_id'],
            serializer.validated_data['image'],
        )


class ManageTablePhotoDeleteView(ManagerMixin, generics.DestroyAPIView):
    def get_queryset(self):
        return TablePhoto.objects.filter(
            table__restaurant=self.get_restaurant(),
            table=self.kwargs['table_id'],
        )


class PublicFloorListView(APIView):
    permission_classes = [AllowAny]
    # Ignore any old token the browser sends, so it cannot block the page.
    authentication_classes = []

    def get(self, request, slug):
        found = Restaurant.objects.filter(
            slug=slug, is_published=True, layout_published_at__isnull=False
        )

        def load():
            floors = get_object_or_404(found).floors.prefetch_related(
                *services.LAYOUT_PARTS
            )
            return LayoutSerializer(floors, many=True).data

        floors = remember(
            'floors', slug, lambda: get_object_or_404(found.only('pk')).pk, load
        )
        # The copy has short picture addresses, because the server's own name
        # can differ from request to request.
        for floor in floors:
            for table in floor['tables']:
                for photo in table['photos']:
                    photo['image'] = request.build_absolute_uri(photo['image'])
        return Response(floors)
