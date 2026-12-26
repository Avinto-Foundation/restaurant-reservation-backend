from django.contrib import admin

from layouts.admin import ViewOnlyAdmin

from .models import Booking, BookingEvent


@admin.register(Booking)
class BookingAdmin(ViewOnlyAdmin):
    """Look only. Even the hash of the hold token stays hidden."""

    exclude = ('hold_token_hash',)
    readonly_fields = ('reference', 'created_at')
    list_display = (
        'reference',
        'restaurant',
        'table',
        'party_size',
        'starts_at',
        'status',
    )
    list_select_related = ('restaurant', 'table')
    list_filter = ('status',)
    search_fields = ('reference', 'contact_name', 'contact_email')

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BookingEvent)
class BookingEventAdmin(ViewOnlyAdmin):
    """The audit record. Nobody can add, change or delete anything here."""

    list_display = (
        'created_at',
        'booking',
        'action',
        'actor_kind',
        'actor_email',
    )
    list_select_related = ('booking',)
    list_filter = ('action', 'actor_kind')
    search_fields = ('booking__reference', 'actor_email')

    def has_delete_permission(self, request, obj=None):
        return False
