"""The jobs of the worker. Two runs at once must never do anything twice."""

from decimal import Decimal

import pytest
from django.conf import settings as project_settings
from django.core import mail

from config.celery import app as celery_app
from mails.models import OutgoingEmail
from payments import tasks
from payments.models import PaymentEvent, Refund, TableOffer
from restaurants.models import Restaurant
from test_booking_management import book, mine
from test_bookings import (  # noqa: F401 (some are fixtures)
    clock,
    guest,
    make_restaurant,
    make_table,
    make_user,
    restaurant,
    together,
)
from test_payments import (  # noqa: F401 (some are fixtures)
    booking,
    check,
    come_back,
    commit,
    fake_esewa,
    fake_stripe,
    keys,
    late,
    session_event,
    started,
    statuses,
    table,
    unpaid,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures('worker')]


@pytest.fixture(autouse=True)
def run_jobs_here(monkeypatch):
    """Jobs that start other jobs run them immediately."""
    for name in ('check_one_payment', 'handle_one_refund'):
        task = getattr(tasks, name)

        def now(args, task=task, **options):
            assert options['expires']
            task(*args)

        monkeypatch.setattr(task, 'apply_async', now)


def kinds():
    return list(
        OutgoingEmail.objects.order_by('pk').values_list('kind', flat=True)
    )


def test_every_job_in_the_schedule_exists():
    celery_app.loader.import_default_modules()
    for job in project_settings.CELERY_BEAT_SCHEDULE.values():
        assert job['task'] in celery_app.tasks
        assert job['options']['expires'] == job['schedule']


def test_other_copies_of_the_project_have_another_queue():
    name = project_settings.DATABASES['default']['NAME']
    assert celery_app.conf.task_default_queue.startswith('jobs-')
    assert name  # The queue is made from it in settings.py.


def paid_and_cancelled(fake):
    restaurant = make_restaurant()
    booking = unpaid(
        restaurant, make_table(restaurant, deposit=500), make_user(),
        date='2027-03-20',
    )
    payment = started(booking, 'stripe')
    fake.pay(payment.provider_id)
    return booking, payment


@pytest.mark.django_db(transaction=True)
def test_two_payment_checks_at_once(fake_stripe):
    booking, payment = paid_and_cancelled(fake_stripe)
    together([tasks.check_payments] * 3)
    assert statuses(payment) == ('paid', 'confirmed')
    assert PaymentEvent.objects.filter(action='payment_paid').count() == 1
    assert kinds() == ['confirmed']


@pytest.mark.django_db(transaction=True)
def test_two_refund_jobs_at_once(fake_stripe):
    booking, payment = paid_and_cancelled(fake_stripe)
    tasks.check_payments()
    booking.refresh_from_db()
    answer = mine(
        booking, 'cancel', version=booking.version, refund_amount='500.00'
    )
    assert answer.status_code == 200, answer.data
    together([tasks.send_refunds] * 3)
    assert len(fake_stripe.saved_refunds) == 1
    assert Refund.objects.get().status == 'succeeded'
    assert kinds() == ['confirmed', 'cancelled', 'refund_sent']


@pytest.mark.django_db(transaction=True)
def test_two_jobs_end_an_offer_once(fake_esewa, clock):
    restaurant = make_restaurant()
    booking = unpaid(
        restaurant, make_table(restaurant, deposit=500), make_user()
    )
    payment = started(booking)
    clock.move(minutes=11)
    Restaurant.objects.update(default_deposit=0)
    booking.table.deposit = 0
    booking.table.save()
    book(restaurant, booking.table, make_user())
    make_table(restaurant, 2, deposit=900)
    fake_esewa.pay(payment.reference)
    tasks.check_payments()
    offer = TableOffer.objects.get()
    clock.time = offer.expires_at
    together([tasks.end_offers] * 3)
    offer.refresh_from_db()
    assert offer.status != 'open'
    assert Refund.objects.get().amount == Decimal('500.00')
    assert kinds().count('offer_closed') == 1


def test_one_broken_payment_does_not_stop_the_others(
    monkeypatch, restaurant, booking, fake_esewa, caplog
):
    broken = started(booking)
    other = unpaid(
        restaurant, make_table(restaurant, 2, deposit=500), make_user()
    )
    good = started(other)
    fake_esewa.pay(good.reference)
    real = tasks.jobs.check_open_payment

    def check_open_payment(pk):
        if pk == broken.pk:
            raise ValueError('private')
        real(pk)

    monkeypatch.setattr(tasks.jobs, 'check_open_payment', check_open_payment)
    tasks.check_payments()
    assert statuses(good) == ('paid', 'confirmed')
    assert 'ValueError' in caplog.text and 'private' not in caplog.text


# The two new emails


def test_payment_failed(booking, fake_stripe, commit):
    payment = started(booking, 'stripe')
    fake_stripe.sessions[payment.provider_id]['status'] = 'expired'
    commit(lambda: come_back(payment))
    assert statuses(payment)[1] == 'payment_failed'
    assert kinds() == ['payment_failed']
    message = mail.outbox[-1]
    assert 'Your payment did not work' in message.subject
    assert 'We keep the table until' in message.body
    assert '/bookings/link/' in message.body


def test_an_old_payment_failed_email_is_skipped(
    booking, fake_stripe, clock, commit
):
    payment = started(booking, 'stripe')
    fake_stripe.sessions[payment.provider_id]['status'] = 'expired'
    come_back(payment)
    clock.move(minutes=30)
    from mails.sending import send_waiting

    send_waiting()
    assert OutgoingEmail.objects.get().status == 'skipped'
    assert mail.outbox == []


def test_refund_sent_says_how_much(fake_stripe, restaurant, table, guest, commit):
    booking = unpaid(restaurant, table, guest, date='2027-03-20')
    payment = started(booking, 'stripe')
    fake_stripe.pay(payment.provider_id)
    commit(lambda: session_event(fake_stripe, payment))
    booking.refresh_from_db()
    commit(
        lambda: mine(
            booking, 'cancel', version=booking.version, refund_amount='500.00'
        )
    )
    assert 'Refund due: NPR 500.00' in mail.outbox[-1].body
    commit(tasks.send_refunds)
    assert 'Your refund has been sent' in mail.outbox[-1].subject
    assert 'Refund: NPR 500.00' in mail.outbox[-1].body
    commit(tasks.send_refunds)
    assert kinds().count('refund_sent') == 1
