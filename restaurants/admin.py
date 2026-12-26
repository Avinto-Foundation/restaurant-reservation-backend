from django.contrib import admin

from .models import Membership, Restaurant, RestaurantImage


class RestaurantImageInline(admin.TabularInline):
    model = RestaurantImage
    extra = 0


@admin.register(Restaurant)
class RestaurantAdmin(admin.ModelAdmin):
    list_display = ('name', 'slug', 'city', 'timezone', 'is_published')
    list_filter = ('is_published',)
    search_fields = ('name', 'slug', 'city')
    readonly_fields = ('slug', 'layout_published_at', 'layout_published_by')
    inlines = [RestaurantImageInline]

    def save_model(self, request, obj, form, change):
        # Write only what was edited, so an old page cannot undo a layout
        # that was published in the meantime.
        if change:
            obj.save(update_fields=form.changed_data)
        else:
            super().save_model(request, obj, form, change)


@admin.register(RestaurantImage)
class RestaurantImageAdmin(admin.ModelAdmin):
    list_display = ('restaurant', 'order', 'image')
    list_select_related = ('restaurant',)
    search_fields = ('restaurant__name',)
    autocomplete_fields = ('restaurant',)


@admin.register(Membership)
class MembershipAdmin(admin.ModelAdmin):
    list_display = ('user', 'role', 'restaurant')
    list_select_related = ('user', 'restaurant')
    list_filter = ('role',)
    search_fields = ('user__email', 'user__full_name', 'restaurant__name')
    autocomplete_fields = ('user', 'restaurant')
