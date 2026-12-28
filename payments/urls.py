from django.urls import path

from . import views

app_name = 'payments'

urlpatterns = [
    # The guest, with a login
    path(
        'my/bookings/<slug:reference>/payment-options/',
        views.PaymentOptionsView.as_view(),
        name='options',
    ),
    path(
        'my/bookings/<slug:reference>/payments/',
        views.PaymentStartView.as_view(),
        name='start',
    ),
    # Without a login
    path(
        'payments/<uuid:reference>/return/',
        views.PaymentReturnView.as_view(),
        name='return',
    ),
    path(
        'payments/webhooks/stripe/',
        views.StripeWebhookView.as_view(),
        name='stripe-webhook',
    ),
    path(
        'payment-offers/<str:token>/',
        views.OfferView.as_view(),
        name='offer',
    ),
    path(
        'payment-offers/<str:token>/accept/',
        views.OfferAcceptView.as_view(),
        name='offer-accept',
    ),
    path(
        'payment-offers/<str:token>/decline/',
        views.OfferDeclineView.as_view(),
        name='offer-decline',
    ),
    # Managers and staff
    path(
        'manage/payments/',
        views.TeamPaymentListView.as_view(),
        name='team-list',
    ),
    path(
        'manage/payments/<uuid:reference>/check/',
        views.TeamPaymentCheckView.as_view(),
        name='team-check',
    ),
    path(
        'manage/bookings/<slug:reference>/refund/',
        views.BookingRefundView.as_view(),
        name='booking-refund',
    ),
    path(
        'manage/refunds/<uuid:reference>/complete/',
        views.RefundCompleteView.as_view(),
        name='refund-complete',
    ),
]
