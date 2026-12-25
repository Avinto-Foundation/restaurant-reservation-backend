from django.urls import path

from . import views

app_name = 'layouts'

urlpatterns = [
    # Manager only
    path(
        'manage/floors/',
        views.ManageFloorListView.as_view(),
        name='manage-floors',
    ),
    path(
        'manage/floors/<int:pk>/',
        views.ManageFloorDetailView.as_view(),
        name='manage-floor',
    ),
    path(
        'manage/floors/<int:pk>/layout/',
        views.ManageLayoutView.as_view(),
        name='manage-layout',
    ),
    path(
        'manage/floors/<int:pk>/duplicate/',
        views.ManageFloorDuplicateView.as_view(),
        name='manage-floor-duplicate',
    ),
    # Public
    path(
        'restaurants/<slug:slug>/floors/',
        views.PublicFloorListView.as_view(),
        name='restaurant-floors',
    ),
]
