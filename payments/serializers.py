from rest_framework import serializers

from bookings.serializers import TableSerializer, VersionSerializer, local

from .models import Payment, Refund
from .offers import is_open
from .results import tables_to_offer


class StartSerializer(serializers.Serializer):
    # No amount: it always comes from the booking.
    provider = serializers.ChoiceField(choices=Payment.Provider.choices)
    new_attempt = serializers.BooleanField(default=False)


class ReturnSerializer(serializers.Serializer):
    # What eSewa added to the address of the return page.
    data = serializers.CharField(
        max_length=5000, required=False, allow_blank=True, default=''
    )


class TableChoiceSerializer(serializers.Serializer):
    table = serializers.UUIDField()


class RefundAmountSerializer(VersionSerializer):
    amount = serializers.DecimalField(
        max_digits=10, decimal_places=2, min_value=0
    )
    reason = serializers.CharField(max_length=500)


class PaymentFilterSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=Payment.Status.choices, required=False
    )
    refund_status = serializers.ChoiceField(
        choices=Refund.Status.choices, required=False
    )


def payment_result(payment):
    """For the return page, which may be open without a login.

    Never add anything about the guest or the visit here.
    """
    offer = getattr(payment, 'offer', None)
    return {
        'status': payment.status,
        'provider': payment.provider,
        'amount': str(payment.amount),
        'currency': payment.currency,
        'booking_status': payment.booking.status,
        # The link to choose another table is only in the email.
        'choose_table': bool(offer and is_open(offer)),
        'refunded': payment.refunds.exclude(
            status=Refund.Status.WITHDRAWN
        ).exists(),
    }


def offer_data(offer):
    payment = offer.payment
    booking = payment.booking
    restaurant = booking.restaurant
    open_now = is_open(offer)
    tables = tables_to_offer(booking) if open_now else []
    return {
        'status': offer.status if open_now or offer.status != 'open' else 'expired',
        'expires_at': local(offer.expires_at, restaurant),
        'restaurant': restaurant.slug,
        'starts_at': local(booking.starts_at, restaurant),
        'ends_at': local(booking.ends_at, restaurant),
        'party_size': booking.party_size,
        'deposit': str(payment.amount),
        'currency': payment.currency,
        'booking_status': booking.status,
        'tables': TableSerializer(
            tables, many=True, context={'restaurant': restaurant}
        ).data,
    }


class RefundSerializer(serializers.ModelSerializer):
    class Meta:
        model = Refund
        fields = [
            'reference',
            'amount',
            'status',
            'reason',
            'note',
            'attempts',
            'created_at',
            'completed_at',
        ]


class TeamPaymentSerializer(serializers.ModelSerializer):
    booking = serializers.SlugRelatedField('reference', read_only=True)
    refunds = RefundSerializer(many=True, read_only=True)

    class Meta:
        model = Payment
        fields = [
            'reference',
            'booking',
            'provider',
            'provider_id',
            'provider_payment_id',
            'amount',
            'currency',
            'status',
            'counts',
            'created_at',
            'paid_at',
            'refunds',
        ]
