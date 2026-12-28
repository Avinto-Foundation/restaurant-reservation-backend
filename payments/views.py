from uuid import UUID

from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.exceptions import ParseError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from bookings import holds
from bookings.changes import SYSTEM, Actor, ActorKind
from bookings.guest_actions import shown_bookings
from bookings.models import Booking
from bookings.serializers import TeamBookingSerializer, local
from bookings.team_views import TeamView
from bookings.throttles import (
    LinkThrottle,
    PaymentReturnThrottle,
    PaymentThrottle,
)
from bookings.views import read
from restaurants.permissions import IsManager
from restaurants.views import PublicPagination

from . import offers, refunds
from .attempts import check_can_pay, start_payment
from .errors import provider_unavailable
from .models import Payment, Refund
from .providers import get_provider, providers_for
from .providers.base import BadAnswer, ProviderUnavailable
from .providers.stripe import read_event
from .results import check_payment, save_result
from .serializers import (
    PaymentFilterSerializer,
    RefundAmountSerializer,
    RefundSerializer,
    ReturnSerializer,
    StartSerializer,
    TableChoiceSerializer,
    TeamPaymentSerializer,
    offer_data,
    payment_result,
)


# The guest, with a login


class GuestPaymentView(APIView):
    def get_bookings(self):
        """Only the guest's own. Late ones stay in, to explain the 409."""
        return Booking.objects.filter(
            user=self.request.user, reference=self.kwargs['reference']
        )

    def refuse_hold(self, bookings):
        """A hold before its checkout is not in PostgreSQL. Explain the 409."""
        if bookings.exists():
            return
        try:
            hold = holds.find(self.kwargs['reference'])
        except holds.HoldsUnavailable:
            return  # Then it is a 404, like any unknown reference.
        if hold and hold.user_id == self.request.user.pk:
            check_can_pay(hold)


class PaymentOptionsView(GuestPaymentView):
    def get(self, request, reference):
        self.refuse_hold(self.get_bookings())
        booking = get_object_or_404(
            self.get_bookings().select_related('restaurant')
        )
        check_can_pay(booking)
        return Response(
            {
                'amount': str(booking.deposit),
                'currency': booking.currency,
                'pay_before': local(
                    booking.hold_expires_at, booking.restaurant
                ),
                'providers': [
                    provider.name
                    for provider in providers_for(booking.currency)
                ],
            }
        )


class PaymentStartView(GuestPaymentView):
    throttle_classes = [PaymentThrottle]

    def post(self, request, reference):
        data = read(StartSerializer, request.data)
        self.refuse_hold(self.get_bookings())
        payment, page = start_payment(self.get_bookings(), request.user, **data)
        return Response(
            {
                'reference': payment.reference,
                'provider': payment.provider,
                'status': payment.status,
                'amount': str(payment.amount),
                'currency': payment.currency,
                # With fields, send the browser there with a POST form.
                'method': 'GET' if page.fields is None else 'POST',
                'url': page.url,
                'fields': page.fields,
            }
        )


# Without a login


class PublicView(APIView):
    permission_classes = [AllowAny]
    # Ignore any old token the browser sends, so it cannot block the page.
    authentication_classes = []


class PaymentReturnView(PublicView):
    """The page after Stripe or eSewa. It only makes the server check.

    The guest may have been logged out meanwhile. The reference in the
    address cannot be guessed, and the answer has no personal details.
    """

    throttle_classes = [PaymentReturnThrottle]

    def post(self, request, reference):
        payment = get_object_or_404(Payment, reference=reference)
        encoded = read(ReturnSerializer, request.data)['data']
        result = None
        if encoded and payment.provider == Payment.Provider.ESEWA:
            try:
                result = get_provider('esewa').check_answer(payment, encoded)
            except BadAnswer as error:
                raise ParseError(str(error))
        if result:
            save_result(payment.pk, result)
        elif payment.status != Payment.Status.PAID:
            try:
                check_payment(payment)
            except ProviderUnavailable:
                pass  # check_payments asks again. Show what we know.
        payment = Payment.objects.select_related('booking', 'offer').get(
            pk=payment.pk
        )
        return Response(payment_result(payment))


class StripeWebhookView(PublicView):
    def post(self, request):
        try:
            event = read_event(
                request.body, request.headers.get('Stripe-Signature', '')
            )
        except BadAnswer as error:
            raise ParseError(str(error))
        try:
            self.handle(event)
        except ProviderUnavailable:
            # Stripe sends the event again after an error.
            raise provider_unavailable('Stripe does not answer now.')
        return Response(status=status.HTTP_200_OK)

    def handle(self, event):
        """The event only says what to ask Stripe about."""
        item = event.data.object
        if event.type.startswith('checkout.session.'):
            payment = find(Payment, item.client_reference_id)
            if payment and payment.provider == Payment.Provider.STRIPE:
                check_payment(payment, SYSTEM, provider_id=item.id)
        elif event.type.startswith('refund.'):
            metadata = item.metadata.to_dict() if item.metadata else {}
            refund = find(Refund, metadata.get('refund'))
            if refund:
                refunds.follow_up(refund.pk)


def find(model, reference):
    """Other systems may use the same Stripe account, so expect anything."""
    try:
        reference = UUID(reference)
    except (ValueError, TypeError, AttributeError):
        return None
    return model.objects.filter(reference=reference).first()


class OfferView(PublicView):
    throttle_classes = [LinkThrottle]
    actor = Actor(ActorKind.LINK)

    def get(self, request, token):
        return Response(offer_data(offers.find_offer(token)))


class OfferAcceptView(OfferView):
    http_method_names = ['post', 'options']

    def post(self, request, token):
        table = read(TableChoiceSerializer, request.data)['table']
        offers.accept_offer(offers.find_offer(token), table, self.actor)
        return Response(offer_data(offers.find_offer(token)))


class OfferDeclineView(OfferView):
    http_method_names = ['post', 'options']

    def post(self, request, token):
        offers.decline_offer(offers.find_offer(token), self.actor)
        return Response(offer_data(offers.find_offer(token)))


# The restaurant


class TeamPaymentListView(TeamView):
    def get(self, request):
        wanted = read(PaymentFilterSerializer, request.query_params)
        payments = Payment.objects.filter(
            booking__restaurant=self.get_restaurant()
        )
        if 'status' in wanted:
            payments = payments.filter(status=wanted['status'])
        if 'refund_status' in wanted:
            payments = payments.filter(
                refunds__status=wanted['refund_status']
            ).distinct()
        paginator = PublicPagination()
        page = paginator.paginate_queryset(
            payments.select_related('booking').prefetch_related('refunds'),
            request,
        )
        return paginator.get_paginated_response(
            TeamPaymentSerializer(page, many=True).data
        )


class TeamPaymentCheckView(TeamView):
    permission_classes = [IsManager]

    def post(self, request, reference):
        payment = get_object_or_404(
            Payment,
            booking__restaurant=self.get_restaurant(),
            reference=reference,
        )
        if payment.status != Payment.Status.PAID:
            try:
                check_payment(payment, self.get_actor())
            except ProviderUnavailable:
                raise provider_unavailable('The provider does not answer now.')
        payment.refresh_from_db()
        return Response(TeamPaymentSerializer(payment).data)


class BookingRefundView(TeamView):
    def post(self, request, reference):
        bookings = shown_bookings(self.get_restaurant().bookings.all())
        booking = refunds.set_booking_refund(
            bookings.filter(reference=reference),
            self.get_actor(),
            **read(RefundAmountSerializer, request.data),
        )
        return Response(TeamBookingSerializer(booking).data)


class RefundCompleteView(TeamView):
    permission_classes = [IsManager]

    def post(self, request, reference):
        refund = refunds.complete_by_hand(
            self.get_restaurant(), reference, self.get_actor()
        )
        return Response(RefundSerializer(refund).data)
