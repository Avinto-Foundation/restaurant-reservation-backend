from django.urls import path

from . import views

app_name = 'restaurants'

urlpatterns = [
    # Manager only
    path(
        'manage/restaurant/',
        views.ManageRestaurantView.as_view(),
        name='manage-restaurant',
    ),
    path(
        'manage/booking-settings/',
        views.ManageBookingSettingsView.as_view(),
        name='manage-booking-settings',
    ),
    path(
        'manage/restaurant/images/',
        views.ManageImageCreateView.as_view(),
        name='manage-images',
    ),
    path(
        'manage/restaurant/images/<int:pk>/',
        views.ManageImageDeleteView.as_view(),
        name='manage-image',
    ),
    path(
        'manage/staff/',
        views.ManageStaffListView.as_view(),
        name='manage-staff-list',
    ),
    path(
        'manage/staff/<int:pk>/',
        views.ManageStaffDeleteView.as_view(),
        name='manage-staff',
    ),
    # Managers and staff
    path(
        'manage/team/',
        views.TeamRestaurantView.as_view(),
        name='manage-team',
    ),
    # Public
    path('cities/', views.CityListView.as_view(), name='cities'),
    path(
        'restaurants/',
        views.PublicRestaurantListView.as_view(),
        name='restaurant-list',
    ),
    path(
        'restaurants/<slug:slug>/',
        views.PublicRestaurantDetailView.as_view(),
        name='restaurant-detail',
    ),
]
