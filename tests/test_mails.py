"""Saving, sending and repeating emails. The mail server is always a fake."""

import os
import re
import smtplib
import subprocess
import sys
import time
from datetime import timedelta
from io import StringIO
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.mail.backends.base import BaseEmailBackend
from django.core.management import CommandError, call_command
from django.test import Client
from django.urls import reverse

from bookings.models import Booking
from config.celery import app as celery_app
from mails import outbox, sending
from mails.addresses import is_reserved
from mails.models import OutgoingEmail
from mails.outbox import save_email
from mails.outbox import tell_worker as real_tell_worker
from mails.writing import write_message
from test_booking_management import book, mine, move
from test_bookings import (  # noqa: F401 (some are fixtures)
    clock,
    guest,
    make_restaurant,
    make_table,
    make_user,
    restaurant,
    table,
    together,
)

pytestmark = pytest.mark.django_db

Status = OutgoingEmail.Status
ADDRESS = 'asha@example.com'


class FakeServer(BaseEmailBackend):
    """Fails as often as a test wants. "opening" fails before any email."""

    opening = []
    errors = []
    got = []

    def open(self):
        if FakeServer.opening:
            raise FakeServer.opening.pop(0)

    def send_messages(self, messages):
        if FakeServer.errors:
            raise FakeServer.errors.pop(0)
        FakeServer.got.extend(messages)
        return len(messages)


@pytest.fixture
def server(settings, monkeypatch):
    settings.MAILERS = {'default': {'BACKEND': 'test_mails.FakeServer'}}
    for name in ('opening', 'errors', 'got'):
        monkeypatch.setattr(FakeServer, name, [])
    monkeypatch.setattr(sending, 'is_reserved', lambda address: False)
    return FakeServer


@pytest.fixture
def booking(restaurant, table, guest):
    """A booking whose own emails are out of the way."""
    booking = book(restaurant, table, guest)
    OutgoingEmail.objects.all().delete()
    return booking


def add(booking, key='1', kind='changed', **changes):
    save_email(
        kind,
        key,
        booking,
        **{'title': 'Hello', 'subject': 'Hello', 'link': 'booking', **changes},
    )
    return OutgoingEmail.objects.get(key=f'{kind}:{key}')


def states():
    return list(
        OutgoingEmail.objects.order_by('pk').values_list('status', flat=True)
    )


# Saving


def test_each_change_saves_its_email_and_sends_nothing(
    restaurant, table, guest
):
    booking = book(restaurant, table, guest)
    move(booking, party_size=3)
    mine(booking, 'cancel', version=3, refund_amount=0)
    emails = OutgoingEmail.objects.order_by('pk')
    assert [e.kind for e in emails] == ['confirmed', 'changed', 'cancelled']
    assert {e.status for e in emails} == {'waiting'}
    assert {e.recipient for e in emails} == {ADDRESS}
    assert mail.outbox == []


def test_the_same_email_is_saved_once(booking):
    first = add(booking)
    assert add(booking, subject='Other').pk == first.pk
    assert OutgoingEmail.objects.get().subject == 'Hello'


def test_the_secure_link_is_never_saved(restaurant, table, guest):
    book(restaurant, table, guest)
    email = OutgoingEmail.objects.get()
    assert '/link/' in write_message(email).body
    for field in OutgoingEmail._meta.concrete_fields:
        assert '/link/' not in str(getattr(email, field.name))


def test_without_redis_the_change_is_saved(monkeypatch, caplog):
    from mails.tasks import send_emails

    def fail(*args, **kwargs):
        assert kwargs['retry'] is False
        raise ConnectionError('redis://secret')

    monkeypatch.setattr(send_emails, 'apply_async', fail)
    real_tell_worker()
    assert 'ConnectionError' in caplog.text
    assert 'secret' not in caplog.text


def test_a_request_does_not_wait_for_a_missing_redis(settings, caplog):
    settings.JOBS_REDIS_URL = 'redis://127.0.0.1:1/0'  # Nobody is there.
    start = time.monotonic()
    real_tell_worker()
    assert time.monotonic() - start < 2
    assert 'could not be told' in caplog.text


def test_jobs_of_tests_stay_in_this_process():
    assert celery_app.connection_for_write().as_uri().startswith('memory')


# What an email looks like


def test_html_and_text(settings, restaurant, table, guest):
    settings.FRONTEND_URL = 'https://book.example.com'
    booking = book(restaurant, table, guest, paid='500')
    move(booking, date='2027-03-20')
    email = OutgoingEmail.objects.first()  # The newest.
    email.content['name'] = 'Asha <b>& Co'
    message = write_message(email)
    html, kind = message.alternatives[0]
    assert kind == 'text/html'
    link = re.search(r'https://book\.example\.com/bookings/link/\S+', message.body)[0]
    for text in (
        booking.reference,
        'Momo House',
        '2027, 19:00 (Asia/Kathmandu)',
        'NPR 500.00',
        'at most 50% of the deposit',
        link,
    ):
        assert text in message.body
        assert text in html
    assert 'Table: 1' in message.body
    assert 'Hello Asha <b>& Co,' in message.body
    assert 'Hello Asha &lt;b&gt;&amp; Co,' in html
    # Gmail may remove style blocks, and pictures are often not loaded.
    assert '<style' not in html and '<img' not in html
    assert 'width=device-width' in html
    assert '\n\n\n' not in message.body


def test_every_try_has_the_same_message_id(booking):
    email = add(booking)
    ids = {write_message(email).extra_headers['Message-ID'] for _ in 'ab'}
    assert len(ids) == 1


# Sending


def test_a_stopped_worker_catches_up(server, booking):
    for key in '123':
        add(booking, key)
    assert states() == ['waiting'] * 3
    sending.send_waiting()
    assert states() == ['sent'] * 3
    assert len(server.got) == 3
    sending.send_waiting()
    assert len(server.got) == 3


def test_growing_waits_and_then_failed(server, booking, clock, caplog):
    email = add(booking)
    for number, wait in enumerate(sending.WAITS, 1):
        server.opening.append(ConnectionRefusedError(ADDRESS))
        sending.send_waiting()
        email.refresh_from_db()
        assert (email.status, email.attempts) == ('waiting', number)
        assert email.next_try_at == clock.now() + wait
        clock.time += wait - timedelta(seconds=1)
        assert sending.send_waiting() == 0
        clock.move(seconds=1)
    server.opening.append(ConnectionRefusedError(ADDRESS))
    sending.send_waiting()
    email.refresh_from_db()
    assert (email.status, email.attempts) == ('failed', 8)
    assert email.error == 'ConnectionRefusedError'
    assert email.finished_at
    assert ADDRESS not in caplog.text
    clock.move(days=2)
    assert sending.send_waiting() == 0


def refused(code, text):
    return smtplib.SMTPRecipientsRefused({ADDRESS: (code, text)})


@pytest.mark.parametrize(
    'error, status, saved',
    [
        (
            refused(550, b'5.1.1 asha@example.com does not exist'),
            'failed',
            'SMTPRecipientsRefused 550 5.1.1',
        ),
        (
            refused(451, b'4.3.0 Try later'),
            'waiting',
            'SMTPRecipientsRefused 451 4.3.0',
        ),
        (
            smtplib.SMTPDataError(554, b'5.7.1 Spam'),
            'failed',
            'SMTPDataError 554 5.7.1',
        ),
        (
            smtplib.SMTPServerDisconnected('asha@example.com'),
            'unclear',
            'SMTPServerDisconnected',
        ),
        (TimeoutError('asha@example.com'), 'unclear', 'TimeoutError'),
    ],
)
def test_what_an_error_means(server, booking, clock, error, status, saved):
    email = add(booking)
    server.errors.append(error)
    sending.send_waiting()
    email.refresh_from_db()
    assert (email.status, email.error) == (status, saved)
    clock.move(days=1)
    sending.send_waiting()
    # Only the one that surely did not go out is sent again.
    assert len(server.got) == (status == 'waiting')


def test_a_wrong_password_is_no_final_error(server, booking):
    add(booking)
    server.opening.append(smtplib.SMTPAuthenticationError(535, b'5.7.8 No'))
    sending.send_waiting()
    assert states() == ['waiting']


def test_an_interrupted_email_becomes_unclear(server, booking, clock):
    email = add(booking)
    assert sending.take_next().pk == email.pk
    clock.move(minutes=9)
    sending.send_waiting()
    assert states() == ['sending']
    clock.move(minutes=1)
    sending.send_waiting()
    assert states() == ['unclear']
    assert server.got == []


def test_a_late_answer_does_not_change_a_decision(server, booking):
    add(booking)
    email = sending.take_next()
    OutgoingEmail.objects.update(status='unclear')
    sending.finish(email, Status.WAITING, 'late')
    assert states() == ['unclear']


def test_emails_of_one_booking_keep_their_order(server, booking, clock):
    add(booking, '1')
    server.opening.append(ConnectionRefusedError())
    sending.send_waiting()
    add(booking, '2')
    sending.send_waiting()
    assert states() == ['waiting', 'waiting']
    clock.move(minutes=1)
    sending.send_waiting()
    assert states() == ['sent', 'sent']


@pytest.mark.django_db(transaction=True)
def test_two_workers_send_each_email_once(server):
    restaurant = make_restaurant()
    for number in (1, 2, 3, 4):
        book(restaurant, make_table(restaurant, number), make_user())
    together([sending.send_waiting] * 3)
    sending.send_waiting()  # What was left when all three were busy.
    assert states() == ['sent'] * 4
    keys = [m.extra_headers['Message-ID'] for m in server.got]
    assert len(keys) == len(set(keys)) == 4


# Too many emails


def test_our_own_limits(server, settings, booking, clock):
    settings.EMAIL_PER_MINUTE, settings.EMAIL_DAILY_LIMIT = 2, 3
    for key in '12345':
        add(booking, key)
    sending.send_waiting()
    assert len(server.got) == 2
    clock.move(minutes=1, seconds=1)
    sending.send_waiting()
    assert len(server.got) == 3
    clock.move(hours=23)
    sending.send_waiting()
    assert len(server.got) == 3
    clock.move(hours=1)
    sending.send_waiting()
    assert len(server.got) == 5
    assert states() == ['sent'] * 5


@pytest.mark.parametrize('place', ['opening', 'errors'])
def test_the_limit_of_gmail_is_no_failed_try(server, booking, clock, place):
    getattr(server, place).append(
        smtplib.SMTPSenderRefused(
            550, b'5.4.5 Daily user sending limit exceeded', ADDRESS
        )
    )
    first, second = add(booking, '1'), add(booking, '2')
    sending.send_waiting()
    first.refresh_from_db()
    assert (first.status, first.attempts) == ('waiting', 0)
    assert first.error == sending.LIMIT
    # The others wait as well, without asking the server.
    other = add(booking, '3')
    clock.move(minutes=59)
    sending.send_waiting()
    assert server.got == []
    clock.move(minutes=1)
    sending.send_waiting()
    assert states() == ['sent'] * 3
    assert second.pk < other.pk


# Who gets none


@pytest.mark.parametrize(
    'address, expected',
    [
        ('a@example.com', True),
        ('a@EXAMPLE.org', True),
        ('a@example.net.', True),
        ('a@mail.example.com', True),
        ('a@sweetable.test', True),
        ('a@x.invalid', True),
        ('a@localhost', True),
        ('a@shop.example', True),
        ('a@gmail.com', False),
        ('a@myexample.com', False),
        ('a@example.com.np', False),
        ('a@test.com', False),
        ('example.com@gmail.com', False),
    ],
)
def test_reserved_addresses(address, expected):
    assert is_reserved(address) is expected


@pytest.mark.parametrize('mode, shown', [('smtp', 0), ('console', 1)])
def test_a_reserved_address_is_skipped(
    server, monkeypatch, settings, booking, mode, shown
):
    monkeypatch.setattr(sending, 'is_reserved', is_reserved)
    settings.EMAIL_MODE = mode
    email = add(booking)
    sending.send_waiting()
    email.refresh_from_db()
    assert (email.status, email.error) == ('skipped', 'A reserved test address')
    assert email.attempts == 0
    assert len(server.got) == shown


def test_console_counts_as_done_and_has_no_limit(server, settings, booking):
    settings.EMAIL_MODE, settings.EMAIL_PER_MINUTE = 'console', 1
    add(booking, '1')
    add(booking, '2')
    sending.send_waiting()
    assert states() == ['sent', 'sent']
    assert not server.got[0].alternatives  # Only the text is readable there.
    settings.EMAIL_MODE = 'smtp'
    sending.send_waiting()
    assert len(server.got) == 2


def test_an_outdated_reminder_is_skipped(
    server, restaurant, table, guest, clock
):
    booking = book(restaurant, table, guest, date='2027-03-05')
    OutgoingEmail.objects.all().delete()
    clock.time = booking.starts_at - timedelta(hours=24)
    call_command('send_reminders', stdout=StringIO())
    Booking.objects.update(status='cancelled')
    sending.send_waiting()
    email = OutgoingEmail.objects.get()
    assert (email.status, email.error) == ('skipped', 'Out of date')
    assert server.got == []


# Forgetting


def test_content_is_deleted_after_30_days(server, booking, clock):
    sent = add(booking, '1')
    sending.send_waiting()
    failed = add(booking, '2')
    OutgoingEmail.objects.filter(pk=failed.pk).update(status='failed')
    clock.move(days=30, seconds=-1)
    assert sending.forget_old_content() == 0
    clock.move(seconds=1)
    assert sending.forget_old_content() == 1
    sent.refresh_from_db()
    assert (sent.recipient, sent.subject, sent.content) == ('', '', {})
    assert sent.status == 'sent' and sent.finished_at and sent.key
    failed.refresh_from_db()
    assert failed.recipient == ADDRESS
    assert sending.forget_old_content() == 0


# The admin


@pytest.fixture
def admin_client():
    user = get_user_model().objects.create_superuser(
        email='boss@example.com', password='Momo-Thakali-2027', full_name='Boss'
    )
    client = Client()
    client.force_login(user)
    return client


def test_admin_shows_and_repeats_failed_emails(server, booking, admin_client):
    names = ['failed', 'unclear', 'sent']
    for name in names:
        email = add(booking, name)
        OutgoingEmail.objects.filter(pk=email.pk).update(
            status=name, error='TimeoutError'
        )
    url = reverse('admin:mails_outgoingemail_changelist')
    page = admin_client.get(url, {'status__exact': 'failed'})
    assert page.status_code == 200
    assert page.content.count(b'TimeoutError') == 1
    pks = list(OutgoingEmail.objects.values_list('pk', flat=True))
    admin_client.post(url, {'action': 'try_again', '_selected_action': pks})
    assert sorted(states()) == ['sent', 'waiting', 'waiting']


def test_admin_hides_the_link_and_deletes_nothing(booking, admin_client):
    email = add(booking)
    for page in ('change', 'delete'):
        answer = admin_client.get(
            reverse(f'admin:mails_outgoingemail_{page}', args=[email.pk])
        )
        if page == 'delete':
            assert answer.status_code == 403
        else:
            assert b'(the secure link)' in answer.content
            assert b'/link/' not in answer.content
    OutgoingEmail.objects.update(content={}, recipient='')
    page = admin_client.get(
        reverse('admin:mails_outgoingemail_change', args=[email.pk])
    )
    assert b'Deleted after 30 days' in page.content


# Commands and settings


def test_the_test_email(settings):
    output = StringIO()
    call_command('send_test_email', 'me@sweetable.com', stdout=output)
    assert output.getvalue().strip() == 'Sent.'
    assert mail.outbox[0].to == ['me@sweetable.com']
    assert mail.outbox[0].alternatives
    for bad in ('me@example.com', 'nobody'):
        with pytest.raises(CommandError):
            call_command('send_test_email', bad)
    assert len(mail.outbox) == 1


@pytest.mark.parametrize(
    'env, expected',
    [
        ({'DEBUG': 'True'}, 'console'),
        ({'DEBUG': 'True', 'EMAIL_MODE': 'smtp'}, 'smtp Sweetable <me@shop.com>'),
        ({'DEBUG': 'True', 'EMAIL_MODE': 'smtp', 'SMTP_HOST': ''}, None),
        ({'DEBUG': 'True', 'EMAIL_MODE': 'smtp', 'SMTP_USER': 'x'}, None),
        ({'DEBUG': 'True', 'EMAIL_MODE': 'real'}, None),
        ({'JOBS_REDIS_URL': 'redis://h/0', 'REDIS_URL': 'redis://h/0'}, None),
    ],
)
def test_the_settings(env, expected):
    code = (
        'from config import settings as s;'
        "print(s.EMAIL_MODE, s.DEFAULT_FROM_EMAIL if s.EMAIL_MODE == 'smtp' else '')"
    )
    result = subprocess.run(
        [sys.executable, '-c', code],
        cwd=Path(__file__).parent.parent,
        env={
            **os.environ,
            'EMAIL_MODE': '',
            'SMTP_HOST': 'mail.shop.com',
            'SMTP_USER': 'me@shop.com',
            'DEFAULT_FROM_EMAIL': '',
            **env,
        },
        capture_output=True,
        text=True,
    )
    if expected is None:
        assert 'ImproperlyConfigured' in result.stderr
    else:
        assert result.stdout.strip() == expected, result.stderr
