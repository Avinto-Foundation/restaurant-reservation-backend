"""For managers and staff."""

from zoneinfo import ZoneInfo

from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework.views import APIView

from restaurants.models import Restaurant
from restaurants.permissions import IsTeam

from . import team_actions
from .changes import Actor, ActorKind
from .guest_actions import shown_bookings
from .models import Booking
from .serializers import (
    BlockCreateSerializer,
    BlockSerializer,
    DaySerializer,
    TeamBookingSerializer,
    TeamCancelSerializer,
    VersionSerializer,
    WalkInSerializer,
    local,
)
from .views import read


class TeamView(APIView):
    """Finds the restaurant from the logged-in user, never from the request."""

    permission_classes = [IsTeam]

    def get_restaurant(self):
        restaurant = Restaurant.objects.filter(
            memberships__user=self.request.user
        ).first()
        if restaurant is None:
            raise NotFound('You do not work for a restaurant yet.')
        return restaurant

    def get_actor(self):
        return Actor(ActorKind.TEAM, self.request.user)

    def get_date(self, restaurant):
        """The date that was sent, or today on the restaurant's clock."""
        data = read(DaySerializer, self.request.query_params)
        today = timezone.now().astimezone(ZoneInfo(restaurant.timezone)).date()
        return data.get('date', today)


class DayBookingsView(TeamView):
    def get(self, request):
        restaurant = self.get_restaurant()
        date = self.get_date(restaurant)
        bookings = team_actions.day_bookings(restaurant, date)
        return Response(
            {
                'date': date,
                'timezone': restaurant.timezone,
                'bookings': TeamBookingSerializer(bookings, many=True).data,
            }
        )


class FloorStateView(TeamView):
    def get(self, request):
        restaurant = self.get_restaurant()
        states, holds_known = team_actions.floor_state(restaurant)
        tables = []
        for table, state, booking, next_start in states:
            blocked = state == team_actions.BLOCKED
            data = {
                'id': table.pk,
                'number': table.number,
                'floor': table.floor_id,
                'state': state,
                'next_starts_at': (
                    local(next_start, restaurant) if next_start else None
                ),
                'booking': None,
                'block': None,
            }
            if booking:
                serializer = BlockSerializer if blocked else TeamBookingSerializer
                name = 'block' if blocked else 'booking'
                data[name] = serializer(booking).data
            tables.append(data)
        response = Response(
            {'now': local(timezone.now(), restaurant), 'tables': tables}
        )
        if not holds_known:
            response['X-Holds-Unavailable'] = 'true'
        return response


class TeamActionView(TeamView):
    """Runs one action on one booking of the own restaurant."""

    serializer_class = VersionSerializer
    action = None

    def post(self, request, reference):
        bookings = shown_bookings(self.get_restaurant().bookings.all())
        booking = type(self).action(
            bookings.filter(reference=reference),
            self.get_actor(),
            **read(self.serializer_class, request.data),
        )
        return Response(TeamBookingSerializer(booking).data)


class SeatView(TeamActionView):
    action = team_actions.seat


class CompleteView(TeamActionView):
    action = team_actions.complete


class NoShowView(TeamActionView):
    action = team_actions.no_show


class TeamCancelView(TeamActionView):
    serializer_class = TeamCancelSerializer
    action = team_actions.cancel


class WalkInView(TeamView):
    def post(self, request):
        booking = team_actions.add_walk_in(
            self.get_restaurant(),
            self.get_actor(),
            **read(WalkInSerializer, request.data),
        )
        return Response(
            TeamBookingSerializer(booking).data,
            status=status.HTTP_201_CREATED,
        )


class BlockListView(TeamView):
    def get(self, request):
        restaurant = self.get_restaurant()
        date = self.get_date(restaurant)
        blocks = team_actions.day_blocks(restaurant, date)
        return Response(
            {
                'date': date,
                'timezone': restaurant.timezone,
                'blocks': BlockSerializer(blocks, many=True).data,
            }
        )

    def post(self, request):
        restaurant = self.get_restaurant()
        serializer = BlockCreateSerializer(
            data=request.data, context={'restaurant': restaurant}
        )
        serializer.is_valid(raise_exception=True)
        block = team_actions.block_table(
            restaurant, self.get_actor(), **serializer.validated_data
        )
        return Response(
            BlockSerializer(block).data, status=status.HTTP_201_CREATED
        )


class UnblockView(TeamView):
    def post(self, request, reference):
        blocks = self.get_restaurant().bookings.filter(
            kind=Booking.Kind.BLOCK, reference=reference
        )
        version = read(VersionSerializer, request.data)['version']
        block = team_actions.unblock(blocks, self.get_actor(), version)
        return Response(BlockSerializer(block).data)
