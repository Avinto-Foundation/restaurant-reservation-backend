from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import transaction

from restaurants.models import Restaurant

from .models import Floor, FloorItem, Table, TablePhoto, Zone


class ViewOnlyAdmin(admin.ModelAdmin):
    """Look and delete only.

    Changes must go through the API, which checks the whole floor and raises
    its version. An edit here would skip both.
    """

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class LayoutAdmin(ViewOnlyAdmin):
    """Also refuses to delete anything that belongs to a published layout.

    Django asks the same question for everything a delete would take along,
    so a restaurant with a published layout cannot be deleted here either.
    """

    restaurant_path = 'floor__restaurant'

    def has_delete_permission(self, request, obj=None):
        if obj is not None:
            for name in self.restaurant_path.split('__'):
                obj = getattr(obj, name)
            if obj.layout_published_at:
                return False
        return super().has_delete_permission(request, obj)

    def delete_model(self, request, obj):
        self.delete_queryset(request, self.model.objects.filter(pk=obj.pk))

    @transaction.atomic
    def delete_queryset(self, request, queryset):
        # Look again after locking: the layout may be published just now.
        ids = list(queryset.values_list(self.restaurant_path, flat=True))
        restaurants = Restaurant.objects.order_by('pk').select_for_update()
        if any(r.layout_published_at for r in restaurants.filter(pk__in=ids)):
            raise PermissionDenied
        queryset.delete()


@admin.register(Floor)
class FloorAdmin(LayoutAdmin):
    restaurant_path = 'restaurant'
    list_display = ('name', 'restaurant', 'position', 'version')
    list_select_related = ('restaurant',)
    search_fields = ('name', 'restaurant__name')
    readonly_fields = ('version',)


@admin.register(Zone)
class ZoneAdmin(LayoutAdmin):
    list_display = ('name', 'kind', 'floor')
    list_select_related = ('floor__restaurant',)
    list_filter = ('kind',)
    search_fields = ('name', 'floor__restaurant__name')


@admin.register(Table)
class TableAdmin(LayoutAdmin):
    list_display = (
        'number',
        'floor',
        'zone',
        'min_guests',
        'max_guests',
        'is_joinable',
        'is_premium',
        'deposit',
    )
    list_select_related = ('floor__restaurant', 'zone')
    list_filter = ('shape', 'is_premium', 'is_joinable')
    search_fields = ('number', 'floor__restaurant__name')


@admin.register(TablePhoto)
class TablePhotoAdmin(ViewOnlyAdmin):
    """Photos can be deleted at any time, also after publishing."""

    list_display = ('table', 'image')
    list_select_related = ('table',)
    search_fields = ('table__number', 'table__restaurant__name')


@admin.register(FloorItem)
class FloorItemAdmin(LayoutAdmin):
    list_display = ('kind', 'label', 'floor')
    list_select_related = ('floor__restaurant',)
    list_filter = ('kind',)
    search_fields = ('label', 'floor__restaurant__name')
