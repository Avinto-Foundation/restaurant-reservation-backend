"""Turns a saved email into a message with a text and an HTML version."""

from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string


def make_link(email):
    from bookings.links import make_link as booking_link
    from payments.offers import make_offer_link

    link = email.content.get('link')
    if link == 'booking':
        return booking_link(email.booking)
    if link == 'offer':
        return make_offer_link(email.payment)
    return ''


def write_text(email, url):
    # A .txt template, so "&" in a name stays "&".
    return render_to_string('mails/email.txt', {**email.content, 'url': url})


def write_message(email, with_html=True):
    url = make_link(email)
    message = EmailMultiAlternatives(
        email.subject,
        write_text(email, url),
        to=[email.recipient],
        # The same in every try. It shows that two copies are one email.
        headers={
            'Message-ID': f'<{email.key.replace(":", ".")}@sweetable>',
            # Asks mail programs not to answer with "I am on holiday".
            'Auto-Submitted': 'auto-generated',
        },
    )
    if with_html:
        html = render_to_string(
            'mails/email.html',
            {**email.content, 'url': url, 'subject': email.subject},
        )
        message.attach_alternative(html, 'text/html')
    return message
