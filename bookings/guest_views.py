"""A guest's bookings, from their account or through a secure link."""

from rest_framework.generics import ListAPIView
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from restaurants.views import PublicPagination

from . import guest_actions
from .changes import Actor, ActorKind
from .links import linked_bookings
from .models import Booking
from .serializers import (
    BookingSerializer,
    CancelSerializer,
    ChangePreviewSerializer,
    ChangeSerializer,
    TableSerializer,
    local,
)
from .throttles import LinkThrottle
from .views import read


class FromAccount:
    """Only bookings of the logged-in user. Others give 404."""

    def get_bookings(self):
        return guest_actions.shown_bookings(
            Booking.objects.filter(user=self.request.user)
        ).filter(reference=self.kwargs['reference'])

    def get_actor(self):
        return Actor(ActorKind.GUEST, self.request.user)


class FromLink:
    """The signed token opens exactly one booking. No login is needed."""

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [LinkThrottle]

    def get_bookings(self):
        return linked_bookings(
            guest_actions.shown_bookings(Booking.objects.all()),
            self.kwargs['token'],
        )

    def get_actor(self):
        return Actor(ActorKind.LINK)


class MyBookingListView(ListAPIView):
    serializer_class = BookingSerializer
    pagination_class = PublicPagination

    def get_queryset(self):
        return guest_actions.shown_bookings(
            Booking.objects.filter(user=self.request.user)
        ).select_related('restaurant', 'table')


class DetailView(APIView):
    def get(self, request, **kwargs):
        booking = guest_actions.find_booking(self.get_bookings())
        return Response(BookingSerializer(booking).data)


class ChangePreviewView(APIView):
    def post(self, request, **kwargs):
        wanted = read(ChangePreviewSerializer, request.data)
        booking, table, slot, party_size, terms = guest_actions.preview_change(
            self.get_bookings(), wanted
        )
        restaurant = booking.restaurant
        context = {'restaurant': restaurant}
        return Response(
            {
                **terms,
                'table': TableSerializer(table, context=context).data,
                'party_size': party_size,
                'starts_at': local(slot.starts_at, restaurant),
                'ends_at': local(slot.ends_at, restaurant),
                'deposit': str(booking.deposit),  # It never changes.
            }
        )


class ChangeView(APIView):
    def post(self, request, **kwargs):
        wanted = dict(read(ChangeSerializer, request.data))
        booking = guest_actions.change_booking(
            self.get_bookings(),
            self.get_actor(),
            wanted.pop('version'),
            wanted.pop('max_refund_percent'),
            wanted,
        )
        return Response(BookingSerializer(booking).data)


class CancelPreviewView(APIView):
    def get(self, request, **kwargs):
        booking = guest_actions.find_booking(self.get_bookings())
        return Response(guest_actions.cancel_terms(booking, self.get_actor()))


class CancelView(APIView):
    def post(self, request, **kwargs):
        data = read(CancelSerializer, request.data)
        booking = guest_actions.cancel_booking(
            self.get_bookings(),
            self.get_actor(),
            data['version'],
            data['refund_amount'],
        )
        return Response(BookingSerializer(booking).data)


class MyBookingView(FromAccount, DetailView):
    pass


class MyChangePreviewView(FromAccount, ChangePreviewView):
    pass


class MyChangeView(FromAccount, ChangeView):
    pass


class MyCancelPreviewView(FromAccount, CancelPreviewView):
    pass


class MyCancelView(FromAccount, CancelView):
    pass


class LinkBookingView(FromLink, DetailView):
    pass


class LinkChangePreviewView(FromLink, ChangePreviewView):
    pass


class LinkChangeView(FromLink, ChangeView):
    pass


class LinkCancelPreviewView(FromLink, CancelPreviewView):
    pass


class LinkCancelView(FromLink, CancelView):
    pass
