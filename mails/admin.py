from django.contrib import admin, messages
from django.utils import timezone

from layouts.admin import ViewOnlyAdmin

from .models import OutgoingEmail
from .writing import write_text

Status = OutgoingEmail.Status


@admin.register(OutgoingEmail)
class OutgoingEmailAdmin(ViewOnlyAdmin):
    """Look, and send failed ones again. The secure link is never shown."""

    list_display = (
        'created_at',
        'kind',
        'booking',
        'recipient',
        'status',
        'mode',
        'attempts',
        'next_try_at',
        'error',
    )
    list_select_related = ('booking',)
    list_filter = ('status', 'kind', 'mode', 'created_at')
    search_fields = ('booking__reference', 'recipient')
    exclude = ('content',)
    readonly_fields = ('created_at', 'text')
    actions = ['try_again']

    def has_delete_permission(self, request, obj=None):
        return False

    def has_retry_permission(self, request):
        return request.user.has_perm('mails.change_outgoingemail')

    @admin.display(description='text, without the secure link')
    def text(self, email):
        if not email.content:
            return 'Deleted after 30 days'
        return write_text(email, '(the secure link)' if email.content['link'] else '')

    @admin.action(
        description='Try again: failed and unclear emails',
        permissions=['retry'],
    )
    def try_again(self, request, queryset):
        chosen = queryset.filter(status__in=[Status.FAILED, Status.UNCLEAR])
        count = chosen.update(
            status=Status.WAITING,
            attempts=0,
            next_try_at=timezone.now(),
            finished_at=None,
            error='',
        )
        self.message_user(
            request,
            f'{count} emails will be sent again. An unclear one may arrive twice.',
            messages.SUCCESS if count else messages.WARNING,
        )
