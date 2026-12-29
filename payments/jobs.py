"""The regular work on payments, offers and refunds.

The worker and the command check_payments use the same functions. Every one of
them locks its row and looks again before it changes something, so it does no
harm when two of them run at once.
"""

import logging

from django.utils import timezone

from .attempts import should_close
from .models import Payment, TableOffer
from .offers import end_unanswered_offer
from .providers import get_provider
from .providers.base import ProviderUnavailable
from .results import check_payment

logger = logging.getLogger(__name__)


def open_payments():
    """Every open attempt, also replaced ones and those of expired bookings."""
    return Payment.objects.filter(status__in=Payment.OPEN)


def unanswered_offers():
    return TableOffer.objects.filter(
        status=TableOffer.Status.OPEN, expires_at__lte=timezone.now()
    )


def check_open_payment(pk):
    payment = open_payments().select_related('booking').filter(pk=pk).first()
    if payment is None:
        return  # Another run was faster.
    if should_close(payment):
        try:
            get_provider(payment.provider).close_page(payment)
        except ProviderUnavailable:
            pass  # The check below decides what this means.
    check_payment(payment)


def end_offer(pk):
    offer = unanswered_offers().select_related('payment').filter(pk=pk).first()
    if offer:
        end_unanswered_offer(offer)


def try_job(action, pk):
    """Return whether it worked. One problem must not stop the rest."""
    try:
        action(pk)
    except ProviderUnavailable:
        return False  # The next run asks again.
    except Exception as error:
        logger.error('%s %s: %s', action.__name__, pk, type(error).__name__)
        return False
    return True
