"""What the emails about payments say. mails/ saves and sends them."""

from bookings.emails import booking_rows, local_time
from mails.models import OutgoingEmail
from mails.outbox import save_email

Kind = OutgoingEmail.Kind

TITLES = {
    Kind.PAYMENT_FAILED: 'Your payment did not work',
    Kind.PAID_TWICE: 'You paid twice and get one payment back',
    Kind.PAID_TOO_LATE: 'Your payment came too late and you get it back',
    Kind.CHOOSE_TABLE: 'Your table is gone. Please choose another one',
    Kind.OFFER_CLOSED: 'You get your deposit back',
    Kind.REFUND_SENT: 'Your refund has been sent',
}


def write_email(payment, kind, refund=None):
    """Save this email. Use inside the transaction of the change."""
    from .results import tables_to_offer

    booking = payment.booking
    restaurant = booking.restaurant
    paid = f'{payment.currency} {payment.amount}'
    rows = booking_rows(booking)
    before, after, link, button = [], [], '', ''
    key = payment.reference

    if kind == Kind.PAYMENT_FAILED:
        rows.append(('Deposit', paid))
        until = local_time(booking.hold_expires_at, restaurant)
        before.append(
            f'Your booking is not confirmed yet. We keep the table until {until}.'
        )
        after.append('To try again, log in and open your booking.')
        link, button = 'booking', 'See your booking'
    elif kind == Kind.CHOOSE_TABLE:
        rows = [row for row in rows if row[0] != 'Table'] + [('Paid', paid)]
        before.append(
            'Your payment arrived after your table was given to somebody else.'
        )
        free = ', '.join(
            f'table {table.number} (up to {table.max_guests} guests)'
            for table in tables_to_offer(booking)
        )
        rows.append(('Free now', free))
        until = local_time(payment.offer.expires_at, restaurant)
        after += [
            'We cannot keep these tables for you, so please choose soon.',
            f'Without an answer by {until} you get all your money back.',
        ]
        link, button = 'offer', 'Choose a table or get your money back'
    elif kind == Kind.REFUND_SENT:
        key = refund.reference
        rows.append(('Refund', f'{payment.currency} {refund.amount}'))
        after.append('It can take some days until you see it in your account.')
    else:
        rows.append(('Paid', paid))
        after.append(
            f'We are sending back {paid}. It can take some days to arrive.'
        )

    save_email(
        kind,
        key,
        booking,
        payment=payment,
        title=TITLES[kind],
        subject=f'{TITLES[kind]} - {restaurant.name}',
        before=before,
        rows=rows,
        after=after,
        link=link,
        button=button,
    )
