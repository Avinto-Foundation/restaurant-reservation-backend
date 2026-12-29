from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from layouts.models import Table
from restaurants.cache import remember
from restaurants.models import Restaurant

from . import services
from .availability import (
    day_availability,
    load_day,
    load_tables,
    table_states,
)
from .schedule import get_slots
from .serializers import (
    TIME_FORMAT,
    BookingSerializer,
    CheckoutSerializer,
    HoldSerializer,
    HoldTokenSerializer,
    SlotQuerySerializer,
    TableSerializer,
    local,
)
from .throttles import HoldThrottle


def get_open_restaurant(slug):
    """The restaurant with its booking rules and tables, from the cache.

    Only a published restaurant with a published layout can be booked.
    """
    found = Restaurant.objects.filter(
        slug=slug, is_published=True, layout_published_at__isnull=False
    )

    def load():
        tables = Table.objects.select_related('zone')
        return get_object_or_404(
            found.prefetch_related(
                'opening_periods',
                'dining_times',
                Prefetch('tables', tables, to_attr='loaded_tables'),
            )
        )

    return remember(
        'bookable', slug, lambda: get_object_or_404(found.only('pk')).pk, load
    )


def read(serializer_class, data):
    serializer = serializer_class(data=data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


class AvailabilityView(APIView):
    permission_classes = [AllowAny]
    # Ignore any old token the browser sends, so it cannot block the page.
    authentication_classes = []

    def get(self, request, slug):
        restaurant = get_open_restaurant(slug)
        query = read(SlotQuerySerializer, request.query_params)
        date, party_size = query['date'], query['party_size']
        slots = get_slots(restaurant, date, party_size)
        tables = load_tables(restaurant)
        busy = load_day(restaurant, slots)

        answer = {
            'date': date,
            'party_size': party_size,
            'timezone': restaurant.timezone,
            'slots': [],
            'tables': None,  # Stays empty until a time is sent.
        }
        chosen = None
        for slot, free in day_availability(slots, party_size, tables, busy):
            starts_at = local(slot.starts_at, restaurant)
            time = starts_at[11:16]
            answer['slots'].append(
                {
                    'time': time,
                    'starts_at': starts_at,
                    'ends_at': local(slot.ends_at, restaurant),
                    'blocked_until': local(slot.blocked_until, restaurant),
                    'available': free,
                }
            )
            if 'time' in query and time == query['time'].strftime(TIME_FORMAT):
                chosen = chosen or slot

        if 'time' in query:
            # A time that is not a slot has no tables to choose from.
            states = (
                table_states(chosen, party_size, tables, busy)
                if chosen
                else []
            )
            context = {'restaurant': restaurant}
            answer['tables'] = [
                {**TableSerializer(table, context=context).data, 'state': state}
                for table, state in states
            ]
        return Response(answer)


class HoldCreateView(APIView):
    # No login needed, but a login is used when there is one.
    permission_classes = [AllowAny]
    throttle_classes = [HoldThrottle]

    def post(self, request, slug):
        restaurant = get_open_restaurant(slug)
        data = dict(read(HoldSerializer, request.data))
        booking, token = services.create_hold(
            restaurant,
            old_token=data.pop('hold_token'),
            user=request.user if request.user.is_authenticated else None,
            **data,
        )
        # The only answer that ever contains the token.
        return Response(
            {**BookingSerializer(booking).data, 'hold_token': token},
            status=status.HTTP_201_CREATED,
        )


class HoldActionView(APIView):
    """The hold token proves who is asking, so no login is needed."""

    permission_classes = [AllowAny]
    authentication_classes = []


class HoldExtendView(HoldActionView):
    def post(self, request, reference):
        token = read(HoldTokenSerializer, request.data)['hold_token']
        booking = services.extend_hold(reference, token)
        return Response(BookingSerializer(booking).data)


class HoldReleaseView(HoldActionView):
    def post(self, request, reference):
        token = read(HoldTokenSerializer, request.data)['hold_token']
        services.release_hold(reference, token)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CheckoutView(APIView):
    # Needs login, like every view that does not say otherwise.
    def post(self, request, reference):
        contact = dict(read(CheckoutSerializer, request.data))
        token = contact.pop('hold_token')
        booking = services.checkout(reference, token, request.user, contact)
        return Response(BookingSerializer(booking).data)
