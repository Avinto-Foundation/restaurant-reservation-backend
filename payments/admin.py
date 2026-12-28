from django.contrib import admin

from layouts.admin import ViewOnlyAdmin

from .models import Payment, PaymentEvent, Refund


class LookOnlyAdmin(ViewOnlyAdmin):
    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Payment)
class PaymentAdmin(LookOnlyAdmin):
    exclude = ('page_url',)
    readonly_fields = ('reference', 'created_at')
    list_display = (
        'reference',
        'booking',
        'provider',
        'amount',
        'currency',
        'status',
        'counts',
        'created_at',
    )
    list_select_related = ('booking',)
    list_filter = ('status', 'provider')
    search_fields = ('=reference', 'booking__reference', 'provider_id')


@admin.register(Refund)
class RefundAdmin(LookOnlyAdmin):
    readonly_fields = ('reference', 'created_at')
    list_display = (
        'reference',
        'payment',
        'amount',
        'status',
        'reason',
        'attempts',
        'created_at',
    )
    list_select_related = ('payment',)
    list_filter = ('status', 'reason')
    search_fields = ('=reference', 'payment__booking__reference')


@admin.register(PaymentEvent)
class PaymentEventAdmin(LookOnlyAdmin):
    """The permanent record. PostgreSQL refuses changes to it too."""

    list_display = (
        'created_at',
        'payment',
        'action',
        'actor_kind',
        'actor_email',
    )
    list_select_related = ('payment',)
    list_filter = ('action', 'actor_kind')
    search_fields = ('payment__booking__reference', 'actor_email')
