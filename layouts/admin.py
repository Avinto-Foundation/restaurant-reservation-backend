from django.contrib import admin

from .models import Floor, FloorItem, Table, Zone


class ViewOnlyAdmin(admin.ModelAdmin):
    """Look and delete only.

    Changes must go through the API, which checks the whole floor and raises
    its version. An edit here would skip both.
    """

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Floor)
class FloorAdmin(ViewOnlyAdmin):
    list_display = ('name', 'restaurant', 'position', 'version')
    list_select_related = ('restaurant',)
    search_fields = ('name', 'restaurant__name')
    readonly_fields = ('version',)


@admin.register(Zone)
class ZoneAdmin(ViewOnlyAdmin):
    list_display = ('name', 'kind', 'floor')
    list_select_related = ('floor__restaurant',)
    list_filter = ('kind',)
    search_fields = ('name', 'floor__restaurant__name')


@admin.register(Table)
class TableAdmin(ViewOnlyAdmin):
    list_display = ('number', 'floor', 'zone', 'seats', 'is_premium', 'deposit')
    list_select_related = ('floor__restaurant', 'zone')
    list_filter = ('shape', 'is_premium')
    search_fields = ('number', 'floor__restaurant__name')


@admin.register(FloorItem)
class FloorItemAdmin(ViewOnlyAdmin):
    list_display = ('kind', 'label', 'floor')
    list_select_related = ('floor__restaurant',)
    list_filter = ('kind',)
    search_fields = ('label', 'floor__restaurant__name')
