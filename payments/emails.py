"""Emails about late and double payments.

A failed email never undoes or blocks anything.
"""

import logging
from functools import partial
from zoneinfo import ZoneInfo

from django.core.mail import EmailMessage
from django.db import transaction

from .models import Payment

logger = logging.getLogger(__name__)

PAID_TWICE = 'paid_twice'
PAID_TOO_LATE = 'paid_too_late'
CHOOSE_TABLE = 'choose_table'
OFFER_CLOSED = 'offer_closed'

TITLES = {
    PAID_TWICE: 'You paid twice and get one payment back',
    PAID_TOO_LATE: 'Your payment came too late and you get it back',
    CHOOSE_TABLE: 'Your table is gone. Please choose another one',
    OFFER_CLOSED: 'You get your deposit back',
}


def write_email(payment, kind):
    from .offers import make_offer_link
    from .results import tables_to_offer

    booking = payment.booking
    restaurant = booking.restaurant
    zone = ZoneInfo(restaurant.timezone)
    start = booking.starts_at.astimezone(zone)
    lines = [
        f'Hello {booking.contact_name},',
        '',
        f'{TITLES[kind]}.',
        '',
        f'Restaurant: {restaurant.name}',
        f'Reference: {booking.reference}',
        f'Time: {start:%A %d %B %Y, %H:%M} ({restaurant.timezone})',
        f'Guests: {booking.party_size}',
        f'Paid: {payment.currency} {payment.amount}',
        '',
    ]
    if kind == CHOOSE_TABLE:
        until = payment.offer.expires_at.astimezone(zone)
        lines += [
            'Your payment arrived after your table was given to somebody else.',
            'These tables are free now, but we cannot keep them for you:',
            *(
                f'- Table {table.number}, up to {table.max_guests} guests'
                for table in tables_to_offer(booking)
            ),
            '',
            'Choose one, or get all your money back:',
            make_offer_link(payment),
            '',
            f'Without an answer by {until:%A %d %B, %H:%M} you get all your '
            f'money back.',
            'Anyone with this link can answer for you. Keep it private.',
        ]
    else:
        lines.append(
            f'We are sending back {payment.currency} {payment.amount}. '
            f'It can take some days to arrive.'
        )
    subject = ' '.join(f'{TITLES[kind]} - {restaurant.name}'.split())
    return EmailMessage(subject, '\n'.join(lines), to=[booking.contact_email])


def send(payment_id, kind):
    try:
        payment = Payment.objects.select_related(
            'booking__restaurant', 'booking__table__zone'
        ).get(pk=payment_id)
        write_email(payment, kind).send()
    except Exception as error:
        # Not the error's text: it can contain the guest's address.
        logger.error(
            'The %s email for payment %s failed: %s',
            kind,
            payment_id,
            type(error).__name__,
        )


def send_after_commit(payment, kind):
    if payment.booking.contact_email:
        transaction.on_commit(partial(send, payment.pk, kind), robust=True)
