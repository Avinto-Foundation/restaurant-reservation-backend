"""Emails go out after the commit and can never undo a booking."""

import re
from datetime import timedelta
from io import StringIO
from pathlib import Path

import pytest
from django.core import mail
from django.core.management import CommandError, call_command
from django.db import transaction

from bookings import emails
from bookings.models import Booking
from test_booking_management import book, mine, move
from test_bookings import (  # noqa: F401 (some are fixtures)
    checkout,
    client_for,
    clock,
    guest,
    held,
    make_restaurant,
    make_table,
    make_user,
    restaurant,
    table,
    together,
)
from test_staff_actions import act, block, staff, walk_in  # noqa: F401

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def run_commits(django_capture_on_commit_callbacks, request):
    """Tests never really commit, so run the after-commit work ourselves."""
    if 'transaction=True' in str(request.node.get_closest_marker('django_db')):
        yield
        return
    with django_capture_on_commit_callbacks(execute=True):
        yield


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    def run(action):
        with django_capture_on_commit_callbacks(execute=True):
            return action()

    return run


def break_email(monkeypatch):
    def fail(*args, **kwargs):
        raise ConnectionError('asha@example.com was refused')

    monkeypatch.setattr(emails.EmailMessage, 'send', fail)


def open_link(message):
    token = re.search(r'/bookings/link/(\S+)', message.body)[1]
    return client_for().get(f'/api/v1/booking-links/{token}/')


def test_confirmed_changed_and_cancelled(
    settings, restaurant, table, guest, commit
):
    settings.FRONTEND_URL = 'https://book.example.com'
    booking = commit(lambda: book(restaurant, table, guest))
    commit(lambda: move(booking, party_size=3))
    commit(
        lambda: mine(booking, 'cancel', version=3, refund_amount=0)
    )
    subjects = [message.subject for message in mail.outbox]
    assert subjects == [
        'Your booking is confirmed at Momo House',
        'Your booking has changed at Momo House',
        'Your booking is cancelled at Momo House',
    ]
    for message in mail.outbox:
        assert message.to == ['asha@example.com']
        assert 'https://book.example.com/bookings/link/' in message.body
        assert open_link(message).json()['reference'] == booking.reference
    assert 'Monday 01 March 2027, 19:00' in mail.outbox[0].body
    assert 'Guests: 3' in mail.outbox[1].body
    assert 'Refund due: NPR 0.00' in mail.outbox[2].body


def test_the_change_email_repeats_the_refund_limit(
    restaurant, table, guest, commit
):
    booking = commit(lambda: book(restaurant, table, guest, paid='500'))
    commit(lambda: move(booking, date='2027-03-20'))
    assert 'at most 50% of the deposit' in mail.outbox[-1].body


def test_the_restaurants_reason_is_in_the_email(
    restaurant, table, guest, staff, commit
):
    booking = commit(lambda: book(restaurant, table, guest, paid='500'))
    commit(lambda: act(staff, booking, 'cancel', reason='Kitchen fire'))
    assert 'Reason: Kitchen fire' in mail.outbox[-1].body
    assert 'Refund due: NPR 500.00' in mail.outbox[-1].body


def test_a_line_break_in_a_name_does_not_stop_the_email(guest, commit):
    restaurant = make_restaurant(name='Momo\r\nBcc: x@example.com')
    commit(lambda: book(restaurant, make_table(restaurant), guest))
    assert len(mail.outbox) == 1
    assert mail.outbox[0].recipients() == ['asha@example.com']


def test_no_email_for_holds_payments_walk_ins_and_blocks(
    restaurant, guest, staff, commit
):
    tables = [make_table(restaurant, n) for n in (1, 2)]
    unpaid = make_table(restaurant, 3, deposit=500)

    def actions():
        checkout(held(restaurant, unpaid), guest)
        assert walk_in(staff, tables[0]).status_code == 201
        assert block(staff, tables[1]).status_code == 201

    commit(actions)
    assert mail.outbox == []


def test_repeating_a_checkout_sends_one_email(
    restaurant, table, guest, commit
):
    booking = held(restaurant, table)
    commit(lambda: checkout(booking, guest))
    commit(lambda: checkout(booking, guest))
    assert len(mail.outbox) == 1


@pytest.mark.django_db(transaction=True)
def test_a_failed_email_never_undoes_a_booking(monkeypatch, caplog):
    break_email(monkeypatch)
    restaurant = make_restaurant()
    table = make_table(restaurant)
    booking = book(restaurant, table, make_user())
    assert booking.status == 'confirmed'
    _, changed = move(booking, party_size=3)
    assert changed['party_size'] == 3
    response = mine(booking, 'cancel', version=3, refund_amount=0)
    assert response.status_code == 200
    booking.refresh_from_db()
    assert booking.status == 'cancelled'
    assert caplog.text.count('ConnectionError') == 3
    assert 'asha@example.com' not in caplog.text


@pytest.mark.django_db(transaction=True)
def test_nothing_is_sent_before_or_without_a_commit():
    restaurant = make_restaurant()
    table = make_table(restaurant)
    user = make_user()
    with transaction.atomic():
        book(restaurant, table, user)
        assert mail.outbox == []
        transaction.set_rollback(True)
    assert mail.outbox == []
    # The hold is in Redis, so it is not undone. Nobody else has the table.
    book(restaurant, table, user, at='12:00')
    assert len(mail.outbox) == 1


# Reminders


def remind():
    output = StringIO()
    call_command('send_reminders', stdout=output)
    return output.getvalue().strip()


def test_reminders_are_sent_once(restaurant, table, guest, clock):
    booking = book(restaurant, table, guest, date='2027-03-05')
    clock.time = booking.starts_at - timedelta(hours=24, seconds=1)
    assert remind() == 'Reminders sent: 0, failed: 0'
    clock.move(seconds=1)
    assert remind() == 'Reminders sent: 1, failed: 0'
    assert remind() == 'Reminders sent: 0, failed: 0'
    assert mail.outbox[0].subject == 'Reminder of your booking at Momo House'
    assert open_link(mail.outbox[0]).status_code == 200


def test_a_moved_booking_is_reminded_again(restaurant, table, guest, clock):
    booking = book(restaurant, table, guest, date='2027-03-05')
    clock.time = booking.starts_at - timedelta(hours=20)
    remind()
    move(booking, party_size=3)  # The same time: no second reminder.
    assert remind() == 'Reminders sent: 0, failed: 0'
    booking.refresh_from_db()
    move(booking, date='2027-03-10')
    assert remind() == 'Reminders sent: 0, failed: 0'
    booking.refresh_from_db()
    clock.time = booking.starts_at - timedelta(hours=24)
    assert remind() == 'Reminders sent: 1, failed: 0'


def test_who_gets_no_reminder(restaurant, table, guest, clock):
    book(restaurant, table, guest)  # Made ten hours before.
    assert remind() == 'Reminders sent: 0, failed: 0'
    booking = book(restaurant, table, guest, date='2027-03-05')
    clock.time = booking.starts_at - timedelta(hours=24)
    Booking.objects.update(status='cancelled')
    assert remind() == 'Reminders sent: 0, failed: 0'
    Booking.objects.update(status='confirmed')
    clock.time = booking.starts_at
    assert remind() == 'Reminders sent: 0, failed: 0'


def test_a_failed_reminder_is_tried_again(
    monkeypatch, restaurant, table, guest, clock
):
    booking = book(restaurant, table, guest, date='2027-03-05')
    clock.time = booking.starts_at - timedelta(hours=24)
    with monkeypatch.context() as patch:
        break_email(patch)
        with pytest.raises(CommandError):
            remind()
    assert remind() == 'Reminders sent: 1, failed: 0'


@pytest.mark.django_db(transaction=True)
def test_two_reminder_commands_at_once(clock):
    restaurant = make_restaurant()
    bookings = [
        book(restaurant, make_table(restaurant, n), make_user(), date='2027-03-05')
        for n in (1, 2, 3)
    ]
    mail.outbox.clear()
    clock.time = bookings[0].starts_at - timedelta(hours=24)
    results = together([emails.send_reminders] * 2)
    assert sum(sent for sent, failed in results) == 3
    assert len(mail.outbox) == 3


def test_env_example_lists_every_setting():
    root = Path(__file__).parent.parent
    code = (root / 'config' / 'settings.py').read_text(encoding='utf-8')
    names = set(re.findall(r"(?:env\w*|getenv)\(\s*[\"']([A-Z_]+)[\"']", code))
    example = (root / '.env.example').read_text(encoding='utf-8')
    assert 'SMTP_HOST' in names
    for name in names:
        assert re.search(rf'^{name}=', example, re.M), name
