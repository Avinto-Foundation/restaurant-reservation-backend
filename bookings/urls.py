from django.urls import path

from . import views

app_name = 'bookings'

urlpatterns = [
    # Public
    path(
        'restaurants/<slug:slug>/availability/',
        views.AvailabilityView.as_view(),
        name='availability',
    ),
    path(
        'restaurants/<slug:slug>/holds/',
        views.HoldCreateView.as_view(),
        name='holds',
    ),
    path(
        'bookings/<slug:reference>/extend/',
        views.HoldExtendView.as_view(),
        name='extend',
    ),
    path(
        'bookings/<slug:reference>/release/',
        views.HoldReleaseView.as_view(),
        name='release',
    ),
    # Login needed
    path(
        'bookings/<slug:reference>/checkout/',
        views.CheckoutView.as_view(),
        name='checkout',
    ),
]
