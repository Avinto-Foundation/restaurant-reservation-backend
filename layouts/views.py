from django.shortcuts import get_object_or_404
from rest_framework import generics, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from restaurants.models import Restaurant
from restaurants.views import ManagerMixin

from . import services
from .serializers import FloorSerializer, LayoutSerializer

# ManagerMixin finds the restaurant from the logged-in user. Floors are always
# looked up inside that restaurant, so another manager's floor gives 404.


class ManageFloorListView(ManagerMixin, generics.ListCreateAPIView):
    serializer_class = FloorSerializer

    def get_queryset(self):
        return self.get_restaurant().floors.all()

    def perform_create(self, serializer):
        serializer.instance = services.create_floor(
            self.get_restaurant(), serializer.validated_data
        )


class ManageFloorDetailView(ManagerMixin, APIView):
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


class ManageFloorDuplicateView(ManagerMixin, APIView):
    def post(self, request, pk):
        copy = services.duplicate_floor(self.get_restaurant(), pk)
        return Response(
            FloorSerializer(copy).data, status=status.HTTP_201_CREATED
        )


class ManageLayoutView(ManagerMixin, APIView):
    def get(self, request, pk):
        floor = get_object_or_404(self.get_restaurant().floors, pk=pk)
        return Response(LayoutSerializer(floor).data)

    def put(self, request, pk):
        restaurant = self.get_restaurant()
        floor = get_object_or_404(restaurant.floors, pk=pk)
        serializer = LayoutSerializer(floor, data=request.data)
        serializer.is_valid(raise_exception=True)
        saved = services.save_layout(restaurant, pk, serializer.validated_data)
        # Send back what was saved, so the editor need not load it again.
        return Response(LayoutSerializer(saved).data)


class PublicFloorListView(generics.ListAPIView):
    serializer_class = LayoutSerializer
    permission_classes = [AllowAny]
    # Ignore any old token the browser sends, so it cannot block the page.
    authentication_classes = []

    def get_queryset(self):
        restaurant = get_object_or_404(
            Restaurant, slug=self.kwargs['slug'], is_published=True
        )
        return restaurant.floors.prefetch_related('zones', 'tables', 'items')
