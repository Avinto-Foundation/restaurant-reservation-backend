from django.urls import path

from . import guest_views, team_views, views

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
    # The guest's own bookings
    path('my/bookings/', guest_views.MyBookingListView.as_view(), name='my-list'),
    path(
        'my/bookings/<slug:reference>/',
        guest_views.MyBookingView.as_view(),
        name='my-booking',
    ),
    path(
        'my/bookings/<slug:reference>/change-preview/',
        guest_views.MyChangePreviewView.as_view(),
        name='my-change-preview',
    ),
    path(
        'my/bookings/<slug:reference>/change/',
        guest_views.MyChangeView.as_view(),
        name='my-change',
    ),
    path(
        'my/bookings/<slug:reference>/cancel-preview/',
        guest_views.MyCancelPreviewView.as_view(),
        name='my-cancel-preview',
    ),
    path(
        'my/bookings/<slug:reference>/cancel/',
        guest_views.MyCancelView.as_view(),
        name='my-cancel',
    ),
    # The same through a secure link, without a login
    path(
        'booking-links/<str:token>/',
        guest_views.LinkBookingView.as_view(),
        name='link-booking',
    ),
    path(
        'booking-links/<str:token>/change-preview/',
        guest_views.LinkChangePreviewView.as_view(),
        name='link-change-preview',
    ),
    path(
        'booking-links/<str:token>/change/',
        guest_views.LinkChangeView.as_view(),
        name='link-change',
    ),
    path(
        'booking-links/<str:token>/cancel-preview/',
        guest_views.LinkCancelPreviewView.as_view(),
        name='link-cancel-preview',
    ),
    path(
        'booking-links/<str:token>/cancel/',
        guest_views.LinkCancelView.as_view(),
        name='link-cancel',
    ),
    # Managers and staff
    path(
        'manage/bookings/',
        team_views.DayBookingsView.as_view(),
        name='day-bookings',
    ),
    path(
        'manage/bookings/<slug:reference>/seat/',
        team_views.SeatView.as_view(),
        name='seat',
    ),
    path(
        'manage/bookings/<slug:reference>/complete/',
        team_views.CompleteView.as_view(),
        name='complete',
    ),
    path(
        'manage/bookings/<slug:reference>/no-show/',
        team_views.NoShowView.as_view(),
        name='no-show',
    ),
    path(
        'manage/bookings/<slug:reference>/cancel/',
        team_views.TeamCancelView.as_view(),
        name='team-cancel',
    ),
    path(
        'manage/floor-state/',
        team_views.FloorStateView.as_view(),
        name='floor-state',
    ),
    path(
        'manage/walk-ins/',
        team_views.WalkInView.as_view(),
        name='walk-ins',
    ),
    path(
        'manage/blocks/',
        team_views.BlockListView.as_view(),
        name='blocks',
    ),
    path(
        'manage/blocks/<slug:reference>/unblock/',
        team_views.UnblockView.as_view(),
        name='unblock',
    ),
]
