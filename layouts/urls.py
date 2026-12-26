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
    path(
        'manage/layout/publish/',
        views.ManageLayoutPublishView.as_view(),
        name='manage-layout-publish',
    ),
    path(
        'manage/tables/<uuid:table_id>/photos/',
        views.ManageTablePhotoCreateView.as_view(),
        name='manage-table-photos',
    ),
    path(
        'manage/tables/<uuid:table_id>/photos/<int:pk>/',
        views.ManageTablePhotoDeleteView.as_view(),
        name='manage-table-photo',
    ),
    # Public
    path(
        'restaurants/<slug:slug>/floors/',
        views.PublicFloorListView.as_view(),
        name='restaurant-floors',
    ),
]
