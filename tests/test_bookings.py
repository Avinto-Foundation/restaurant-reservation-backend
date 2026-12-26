import json
import logging
import re
from datetime import UTC, date, datetime, time, timedelta
from threading import Barrier, Thread
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from rest_framework.test import APIClient

from bookings import services
from bookings.models import Booking
from layouts.models import Floor, Table, Zone
from restaurants.models import (
    DiningTime,
    Membership,
    OpeningPeriod,
    Restaurant,
)

pytestmark = pytest.mark.django_db

SETTINGS = '/api/v1/manage/booking-settings/'
KATHMANDU = ZoneInfo('Asia/Kathmandu')
MONDAY = date(2027, 3, 1)
CONTACT = {
    'contact_name': 'Asha Rai',
    'contact_email': 'asha@example.com',
    'contact_phone': '+977 9812345678',
}


class Clock:
    """Stands still until a test moves it."""

    def __init__(self):
        self.time = datetime(2027, 3, 1, 9, 0, tzinfo=KATHMANDU)

    def now(self):
        return self.time.astimezone(UTC)

    def move(self, **time):
        self.time += timedelta(**time)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """It is Monday 1 March 2027, 09:00 in Kathmandu."""
    clock = Clock()
    monkeypatch.setattr(timezone, 'now', clock.now)
    return clock


def make_user(role='guest', restaurant=None):
    user = get_user_model().objects.create_user(
        email=f'{uuid4().hex}@example.com',
        password='Momo-Thakali-2027',
        full_name='Secret Person',
        role=role,
    )
    if restaurant:
        Membership.objects.create(user=user, restaurant=restaurant, role=role)
    return user


def client_for(user=None):
    client = APIClient()
    if user:
        client.force_authenticate(user)
    return client


def make_restaurant(opens=time(11), closes=time(22), **changes):
    """Open every day, with two-hour meals and 15 minutes turnover."""
    data = {
        'name': 'Momo House',
        'is_published': True,
        'layout_published_at': timezone.now(),
    }
    restaurant = Restaurant.objects.create(**{**data, **changes})
    if opens:
        for weekday in range(7):
            OpeningPeriod.objects.create(
                restaurant=restaurant,
                weekday=weekday,
                opens_at=opens,
                closes_at=closes,
            )
    Floor.objects.create(restaurant=restaurant, name='Ground', position=1)
    return restaurant


def make_table(restaurant, number=1, **changes):
    data = {
        'floor': restaurant.floors.first(),
        'shape': 'round',
        'x': 1,
        'y': 1,
        'width': 1,
        'height': 1,
    }
    return Table.objects.create(number=number, **{**data, **changes})


@pytest.fixture
def restaurant():
    return make_restaurant()


@pytest.fixture
def table(restaurant):
    return make_table(restaurant)


@pytest.fixture
def guest():
    return make_user()


def availability(restaurant, day=MONDAY, party_size=2, **query):
    response = client_for().get(
        f'/api/v1/restaurants/{restaurant.slug}/availability/',
        {'date': day, 'party_size': party_size, **query},
    )
    assert response.status_code == 200, response.data
    return response.json()


def times(restaurant, *args, **query):
    return [slot['time'] for slot in availability(restaurant, *args, **query)['slots']]


def states(restaurant, at='19:00', **query):
    tables = availability(restaurant, time=at, **query)['tables']
    return {table['number']: table['state'] for table in tables}


def hold(restaurant, table='any', at='19:00', client=None, **changes):
    data = {
        'table': str(getattr(table, 'pk', table)),
        'date': str(MONDAY),
        'time': at,
        'party_size': 2,
        **changes,
    }
    return (client or client_for()).post(
        f'/api/v1/restaurants/{restaurant.slug}/holds/', data, format='json'
    )


def held(*args, **kwargs):
    response = hold(*args, **kwargs)
    assert response.status_code == 201, response.data
    return response.json()


def act(action, booking, client=None, **data):
    data = {'hold_token': booking['hold_token'], **data}
    return (client or client_for()).post(
        f'/api/v1/bookings/{booking["reference"]}/{action}/', data, format='json'
    )


def checkout(booking, user, **data):
    return act('checkout', booking, client_for(user), **{**CONTACT, **data})


def together(actions):
    """Run all actions at the same moment and return their results."""
    barrier = Barrier(len(actions))
    results = []

    def run(action):
        try:
            barrier.wait(timeout=20)
            results.append(action())
        finally:
            connection.close()  # Each thread has its own connection.

    threads = [Thread(target=run, args=[action]) for action in actions]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=40)
    assert len(results) == len(actions)
    return results


# Booking settings


def settings_data(**changes):
    return {
        'opening_hours': [
            {'weekday': 0, 'opens_at': '11:00', 'closes_at': '15:00'},
            {'weekday': 0, 'opens_at': '18:00', 'closes_at': '01:00'},
        ],
        'slot_minutes': 15,
        'dining_times': [{'min_guests': 1, 'max_guests': 2, 'minutes': 90}],
        'turnover_minutes': 10,
        'full_refund_hours': 48,
        'half_refund_hours': 6,
        **changes,
    }


def test_booking_settings_defaults():
    manager = client_for(make_user('manager', make_restaurant(opens=None)))
    assert manager.get(SETTINGS).json() == {
        'opening_hours': [],
        'slot_minutes': 30,
        'dining_times': [],
        'booking_minutes': 120,
        'turnover_minutes': 15,
        'full_refund_hours': 24,
        'half_refund_hours': 4,
    }


def test_manager_replaces_booking_settings(restaurant):
    other = make_restaurant(name='Other')
    manager = client_for(make_user('manager', restaurant))

    for _ in range(2):  # The second time replaces the same rows.
        response = manager.put(SETTINGS, settings_data(), format='json')
        assert response.status_code == 200, response.data
    expected = {**settings_data(), 'booking_minutes': 120}
    assert response.json() == manager.get(SETTINGS).json() == expected
    assert other.opening_periods.count() == 7
    assert manager.patch(SETTINGS, {}, format='json').status_code == 405


@pytest.mark.parametrize('role', [None, 'guest', 'staff'])
def test_only_managers_have_booking_settings(role, restaurant):
    user = role and make_user(role, restaurant if role == 'staff' else None)
    client = client_for(user)
    expected = 403 if role else 401
    assert client.get(SETTINGS).status_code == expected
    assert (
        client.put(SETTINGS, settings_data(), format='json').status_code
        == expected
    )


def period(weekday, opens_at, closes_at):
    return {'weekday': weekday, 'opens_at': opens_at, 'closes_at': closes_at}


@pytest.mark.parametrize(
    ('field', 'value'),
    [
        ('opening_hours', [period(7, '11:00', '12:00')]),
        ('opening_hours', [period(0, '11:00:30', '12:00')]),
        ('opening_hours', [period(0, '11:00', '15:00'), period(0, '14:00', '16:00')]),
        ('opening_hours', [period(0, '18:00', '02:00'), period(1, '01:00', '03:00')]),
        ('opening_hours', [period(6, '18:00', '02:00'), period(0, '01:00', '03:00')]),
        ('slot_minutes', 0),
        ('turnover_minutes', -1),
        ('half_refund_hours', 49),
        ('dining_times', [{'min_guests': 3, 'max_guests': 2, 'minutes': 60}]),
        ('dining_times', [{'min_guests': 1, 'max_guests': 21, 'minutes': 60}]),
        (
            'dining_times',
            [
                {'min_guests': 1, 'max_guests': 4, 'minutes': 60},
                {'min_guests': 4, 'max_guests': 6, 'minutes': 90},
            ],
        ),
    ],
)
def test_bad_booking_settings_change_nothing(restaurant, field, value):
    manager = client_for(make_user('manager', restaurant))
    response = manager.put(
        SETTINGS, settings_data(**{field: value}), format='json'
    )
    assert response.status_code == 400
    assert field in response.data
    assert restaurant.opening_periods.count() == 7


def test_every_booking_setting_is_required(restaurant):
    manager = client_for(make_user('manager', restaurant))
    response = manager.put(SETTINGS, {}, format='json')
    assert response.status_code == 400
    assert set(response.data) == set(settings_data())


# Slots


def test_slots_fit_inside_opening_hours(table, restaurant):
    found = times(restaurant)
    assert found[:2] == ['11:00', '11:30']
    assert found[-1] == '20:00'  # Two hours before closing.


def test_several_periods_in_one_day(restaurant, table):
    restaurant.opening_periods.all().delete()
    for opens, closes in ((11, 14), (18, 21)):
        OpeningPeriod.objects.create(
            restaurant=restaurant,
            weekday=0,
            opens_at=time(opens),
            closes_at=time(closes),
        )
    assert times(restaurant) == [
        '11:00', '11:30', '12:00', '18:00', '18:30', '19:00',
    ]
    assert times(restaurant, MONDAY + timedelta(days=1)) == []


def test_dining_time_depends_on_party_size(restaurant, table):
    DiningTime.objects.create(
        restaurant=restaurant, min_guests=1, max_guests=2, minutes=60
    )
    assert times(restaurant, party_size=2)[-1] == '21:00'
    assert times(restaurant, party_size=3)[-1] == '20:00'  # booking_minutes


def test_open_from_6_pm_to_1_am():
    restaurant = make_restaurant(opens=time(18), closes=time(1))
    # Only Monday, so nothing can come from another day.
    restaurant.opening_periods.exclude(weekday=0).delete()
    table = make_table(restaurant)
    tuesday = MONDAY + timedelta(days=1)

    assert times(restaurant)[0] == '18:00'
    assert times(restaurant)[-1] == '23:00'
    assert times(restaurant, tuesday) == []

    booking = held(restaurant, table, at='23:00')
    assert booking['starts_at'] == '2027-03-01T23:00:00+05:45'
    assert booking['ends_at'] == '2027-03-02T01:00:00+05:45'
    assert hold(restaurant, table, at='23:30').status_code == 400

    # Shorter meals can also start after midnight, on Tuesday's date.
    Restaurant.objects.update(booking_minutes=30)
    assert times(restaurant, tuesday) == ['00:00', '00:30']
    assert states(restaurant, at='00:30', day=tuesday) == {1: 'held'}
    assert '00:00' not in times(restaurant)


def test_the_past_cannot_be_booked(restaurant, table, clock):
    clock.move(hours=10, minutes=1)  # 19:01
    assert times(restaurant) == ['19:30', '20:00']
    assert hold(restaurant, table, at='19:00').status_code == 400
    assert times(restaurant, MONDAY - timedelta(days=1)) == []


def test_the_restaurants_own_timezone_counts(table, restaurant, clock):
    # 09:00 on Monday in Kathmandu is 22:15 on Sunday in New York.
    Restaurant.objects.update(timezone='America/New_York', booking_minutes=30)
    OpeningPeriod.objects.update(closes_at=time(23, 30))
    sunday = MONDAY - timedelta(days=1)
    assert times(restaurant, sunday) == ['22:30', '23:00']
    booking = held(restaurant, table, at='23:00', date=str(sunday))
    assert booking['starts_at'] == '2027-02-28T23:00:00-05:00'
    assert Booking.objects.get().starts_at == datetime(2027, 3, 1, 4, tzinfo=UTC)


def test_a_clock_change_does_not_change_the_meal(restaurant, table):
    # New York skips 02:00 to 03:00 on 14 March 2027.
    Restaurant.objects.update(timezone='America/New_York', booking_minutes=60)
    OpeningPeriod.objects.update(opens_at=time(1), closes_at=time(5))
    day = date(2027, 3, 14)
    assert times(restaurant, day) == ['01:00', '01:30', '03:00', '03:30', '04:00']
    held(restaurant, table, at='01:30', date=str(day))
    booking = Booking.objects.get()
    assert booking.ends_at - booking.starts_at == timedelta(hours=1)


@pytest.mark.parametrize('day', ['0001-01-01', '9999-12-31', '2028-03-02'])
def test_far_away_dates_have_no_slots(restaurant, table, day):
    assert times(restaurant, day) == []
    assert hold(restaurant, table, date=day).status_code == 400


def test_no_opening_hours_means_no_slots():
    restaurant = make_restaurant(opens=None)
    table = make_table(restaurant)
    answer = availability(restaurant, time='19:00')
    assert (answer['slots'], answer['tables']) == ([], [])
    assert hold(restaurant, table).status_code == 400


def test_closed_hours_are_refused(restaurant, table):
    # Too early, not a slot, too late for a whole meal, closed.
    for at in ('10:30', '19:10', '20:30', '23:00'):
        response = hold(restaurant, table, at=at)
        assert response.status_code == 400
        assert 'time' in response.data
    assert not Booking.objects.exists()


@pytest.mark.parametrize(
    'hidden', [{'is_published': False}, {'layout_published_at': None}]
)
def test_unpublished_restaurants_cannot_be_booked(restaurant, table, hidden):
    Restaurant.objects.update(**hidden)
    url = f'/api/v1/restaurants/{restaurant.slug}/availability/'
    query = {'date': MONDAY, 'party_size': 2}
    assert client_for().get(url, query).status_code == 404
    assert hold(restaurant, table).status_code == 404


@pytest.mark.parametrize(
    'query', [{}, {'date': 'x', 'party_size': 2}, {'date': MONDAY, 'party_size': 0}]
)
def test_bad_availability_questions(restaurant, query):
    url = f'/api/v1/restaurants/{restaurant.slug}/availability/'
    assert client_for().get(url, query).status_code == 400


# Table states


def test_table_states_never_say_who(restaurant, guest):
    tables = [make_table(restaurant, number) for number in (1, 2, 3)]
    make_table(restaurant, 4, min_guests=5, max_guests=8)
    held(restaurant, tables[0], client=client_for(guest))
    checkout(held(restaurant, tables[1]), guest)

    answer = availability(restaurant, time='19:00')
    assert {row['number']: row['state'] for row in answer['tables']} == {
        1: 'held', 2: 'booked', 3: 'available', 4: 'unsuitable',
    }
    assert set(answer['tables'][0]) == {
        'id', 'number', 'floor', 'zone', 'min_guests', 'max_guests',
        'is_premium', 'deposit', 'state',
    }
    text = json.dumps(answer)
    for secret in (guest.email, guest.full_name, 'Asha', 'SWT-', 'token'):
        assert secret not in text


def test_slots_say_whether_a_table_is_free(restaurant, table):
    held(restaurant, table, at='15:00')
    slots = availability(restaurant)['slots']
    free = {slot['time'] for slot in slots if slot['available']}
    busy = {slot['time'] for slot in slots if not slot['available']}
    # 12:30 would need the table until 14:45, and 17:15 is the end of 15:00.
    assert {'11:00', '12:30', '17:30', '20:00'} <= free
    assert busy == {f'{h}:{m}' for h in (13, 14, 15, 16) for m in ('00', '30')} | {
        '17:00'
    }


# Holds


def test_a_hold(restaurant, table, clock):
    Table.objects.update(deposit=None)
    Restaurant.objects.update(default_deposit='250')
    booking = held(restaurant, table)
    saved = Booking.objects.get()

    assert re.fullmatch(r'SWT-[A-Z2-9]{4}', booking['reference'])
    assert booking['status'] == 'held'
    assert booking['deposit'] == '250.00'
    assert saved.user is None
    assert saved.hold_expires_at == clock.now() + timedelta(minutes=3)
    assert saved.blocked_until - saved.ends_at == timedelta(minutes=15)

    # The deposit is a copy, so a new price does not change it.
    Restaurant.objects.update(default_deposit='900')
    saved.refresh_from_db()
    assert saved.deposit == 250


def test_the_table_deposit_wins_even_when_it_is_zero(restaurant, table):
    Restaurant.objects.update(default_deposit='250')
    Table.objects.update(deposit='0')
    assert held(restaurant, table)['deposit'] == '0.00'


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('choice', ['one table', 'any'])
def test_20_simultaneous_holds_have_one_winner(choice):
    restaurant = make_restaurant()
    table = make_table(restaurant)
    wanted = table if choice == 'one table' else 'any'

    def try_to_hold(number):
        client = APIClient(REMOTE_ADDR=f'10.0.0.{number}')  # 20 people
        return lambda: hold(restaurant, wanted, client=client).status_code

    codes = together([try_to_hold(number) for number in range(1, 21)])
    assert sorted(codes) == [201] + [409] * 19
    assert Booking.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_simultaneous_any_holds_get_different_tables():
    restaurant = make_restaurant()
    for number in range(1, 6):
        make_table(restaurant, number)
    codes = together([lambda: hold(restaurant).status_code] * 5)
    assert codes == [201] * 5
    assert Booking.objects.values('table').distinct().count() == 5


@pytest.mark.django_db(transaction=True)
def test_one_person_cannot_hold_two_tables_at_the_same_moment():
    restaurant, user = make_restaurant(), make_user()
    tables = [make_table(restaurant, number) for number in range(1, 6)]
    together(
        [
            lambda table=table: hold(
                restaurant, table, client=client_for(user)
            ).status_code
            for table in tables
        ]
    )
    assert Booking.objects.filter(status='held').count() == 1


@pytest.mark.django_db(transaction=True)
def test_two_people_swapping_tables_do_not_wait_for_each_other():
    restaurant = make_restaurant()
    first, second = make_table(restaurant, 1), make_table(restaurant, 2)
    one, two = client_for(make_user()), client_for(make_user())
    held(restaurant, first, client=one)
    held(restaurant, second, client=two)
    codes = together(
        [
            lambda: hold(restaurant, second, client=one).status_code,
            lambda: hold(restaurant, first, client=two).status_code,
        ]
    )
    # The first one in is refused. Its table is then free for the other.
    assert set(codes) <= {201, 409}
    assert Booking.objects.filter(status='held').count() == 2


def test_turnover_and_back_to_back_bookings(restaurant, table):
    OpeningPeriod.objects.update(closes_at=time(23, 59))
    Restaurant.objects.update(slot_minutes=15)
    held(restaurant, table, at='15:00')  # Until 17:00, blocked until 17:15.
    assert hold(restaurant, table, at='17:00').status_code == 409
    assert hold(restaurant, table, at='13:00').status_code == 409
    held(restaurant, table, at='17:15')
    held(restaurant, table, at='12:45')  # Blocked until exactly 15:00.


def test_an_expired_hold_never_blocks(restaurant, table, guest, clock):
    old = held(restaurant, table)
    clock.move(minutes=2, seconds=59)
    assert states(restaurant) == {1: 'held'}
    assert hold(restaurant, table).status_code == 409

    clock.move(seconds=1)  # Exactly at the deadline.
    assert Booking.objects.get().status == 'held'  # Nothing cleaned it up.
    assert states(restaurant) == {1: 'available'}
    assert all(slot['available'] for slot in availability(restaurant)['slots'])

    new = held(restaurant, table)
    assert Booking.objects.get(reference=old['reference']).status == 'expired'
    response = checkout(old, guest)
    assert (response.status_code, response.data['code']) == (409, 'hold_expired')
    assert Booking.objects.get(reference=new['reference']).status == 'held'


@pytest.mark.parametrize('old_status', ['pending_payment', 'payment_failed'])
def test_an_expired_payment_never_blocks(restaurant, table, guest, clock, old_status):
    Table.objects.update(deposit='500')
    checkout(held(restaurant, table), guest)
    Booking.objects.update(status=old_status)
    clock.move(minutes=9)
    assert states(restaurant) == {1: 'held'}
    clock.move(minutes=1)
    assert states(restaurant) == {1: 'available'}
    held(restaurant)


def test_a_new_hold_releases_the_first(restaurant, guest):
    for number in (1, 2, 3):
        make_table(restaurant, number)
    tables = list(restaurant.tables.all())
    other = make_restaurant(name='Other')
    make_table(other)

    # With a login
    client = client_for(guest)
    held(other, client=client)
    held(restaurant, tables[0], client=client)
    held(restaurant, tables[1], client=client)
    assert states(restaurant) == {1: 'available', 2: 'held', 3: 'available'}
    assert states(other) == {1: 'held'}  # One hold per restaurant.

    # Without a login, the old token says who it is.
    first = held(restaurant, tables[0])
    held(restaurant, tables[2], hold_token=first['hold_token'])
    assert states(restaurant) == {1: 'available', 2: 'held', 3: 'held'}


def test_a_failed_hold_keeps_the_first(restaurant):
    first, second = make_table(restaurant, 1), make_table(restaurant, 2)
    mine = held(restaurant, first)
    held(restaurant, second)
    response = hold(restaurant, second, hold_token=mine['hold_token'])
    assert response.status_code == 409
    assert Booking.objects.get(reference=mine['reference']).status == 'held'


def test_a_guest_can_move_their_hold_on_the_same_table(restaurant, table):
    first = held(restaurant, table, at='19:00')
    second = held(restaurant, table, at='19:30', hold_token=first['hold_token'])
    held(restaurant, 'any', at='20:00', hold_token=second['hold_token'])


def test_a_new_hold_does_not_touch_a_checkout(restaurant, guest):
    Restaurant.objects.update(default_deposit='500')
    first, second = make_table(restaurant, 1), make_table(restaurant, 2)
    checkout(held(restaurant, first), guest)
    held(restaurant, second, client=client_for(guest))
    assert states(restaurant) == {1: 'held', 2: 'held'}


def test_any_table_takes_the_smallest_that_fits(restaurant):
    make_table(restaurant, 1, max_guests=8)
    make_table(restaurant, 2, max_guests=2)
    make_table(restaurant, 3, max_guests=4)
    make_table(restaurant, 4, min_guests=4, max_guests=4)
    assert held(restaurant, party_size=3)['table_number'] == 3
    assert held(restaurant, party_size=3)['table_number'] == 1
    response = hold(restaurant, party_size=3)
    assert response.status_code == 409
    assert response.json()['alternatives'] == []


def test_wrong_party_size_or_table(restaurant, table):
    response = hold(restaurant, table, party_size=5)
    assert response.status_code == 400
    assert 'party_size' in response.data
    elsewhere = make_table(make_restaurant(name='Other'))
    for wrong in (elsewhere, uuid4(), 'best'):
        response = hold(restaurant, wrong)
        assert response.status_code == 400
        assert 'table' in response.data
    assert not Booking.objects.exists()


def test_a_taken_table_suggests_three_similar_ones(restaurant):
    floor = restaurant.floors.get()
    box = {'floor': floor, 'x': 0, 'y': 0, 'width': 5, 'height': 5}
    river = Zone.objects.create(name='River', kind='riverside', **box)
    wanted = make_table(restaurant, 1, zone=river)
    make_table(restaurant, 2)
    make_table(restaurant, 3, zone=river, max_guests=8)
    make_table(restaurant, 4, zone=river, max_guests=5)
    make_table(restaurant, 5, zone=river, min_guests=3)  # Too big for two.
    taken = make_table(restaurant, 6, zone=river)
    make_table(restaurant, 7)
    held(restaurant, wanted)
    held(restaurant, taken)

    response = hold(restaurant, wanted)
    answer = response.json()
    assert response.status_code == 409
    assert answer['code'] == 'table_taken'
    assert [table['number'] for table in answer['alternatives']] == [4, 3, 2]
    held(restaurant, answer['alternatives'][0]['id'])


def test_too_many_tries_are_refused(restaurant, table, guest):
    codes = [hold(restaurant, table).status_code for _ in range(11)]
    assert codes == [201] + [409] * 9 + [429]
    # A made-up address does not help, but another person can still try.
    liar = APIClient(HTTP_X_FORWARDED_FOR='1.2.3.4')
    assert hold(restaurant, table, client=liar).status_code == 429
    assert hold(restaurant, table, client=client_for(guest)).status_code == 409


# Extend and release


def test_extend_only_once(restaurant, table, clock):
    booking = held(restaurant, table)
    clock.move(minutes=2)
    assert act('extend', booking).status_code == 200
    saved = Booking.objects.get()
    assert saved.hold_expires_at - saved.created_at == timedelta(minutes=6)

    response = act('extend', booking)
    assert (response.status_code, response.data['code']) == (
        409, 'already_extended',
    )
    clock.move(minutes=3)
    assert states(restaurant) == {1: 'held'}
    clock.move(minutes=1)
    assert states(restaurant) == {1: 'available'}


def test_an_expired_hold_cannot_be_extended(restaurant, table, clock):
    booking = held(restaurant, table)
    clock.move(minutes=3)
    response = act('extend', booking)
    assert (response.status_code, response.data['code']) == (409, 'hold_expired')


def test_release_early(restaurant, table, guest):
    booking = held(restaurant, table)
    for _ in range(2):  # Sending it twice is fine.
        assert act('release', booking).status_code == 204
    assert states(restaurant) == {1: 'available'}
    assert checkout(booking, guest).status_code == 409
    assert act('extend', booking).status_code == 409


def test_a_confirmed_booking_cannot_be_released_as_a_hold(
    restaurant, table, guest
):
    booking = held(restaurant, table)
    checkout(booking, guest)
    assert act('release', booking).status_code == 409
    assert states(restaurant) == {1: 'booked'}


def test_another_persons_token_is_refused(restaurant, guest):
    mine = held(restaurant, make_table(restaurant, 1))
    theirs = held(restaurant, make_table(restaurant, 2))
    mixed = {**mine, 'hold_token': theirs['hold_token']}
    assert act('extend', mixed).status_code == 404
    assert act('release', mixed).status_code == 404
    assert checkout(mixed, guest).status_code == 404
    assert act('release', {**mine, 'reference': 'SWT-ZZZZ'}).status_code == 404
    assert set(Booking.objects.values_list('status', flat=True)) == {'held'}


# The secret token


def test_the_token_is_shown_only_once(
    restaurant, table, guest, admin_client, caplog
):
    caplog.set_level(logging.DEBUG)
    booking = held(restaurant, table)
    token = booking['hold_token']
    saved = Booking.objects.get()
    assert saved.hold_token_hash != token
    assert token not in str(list(Booking.objects.values()))

    answers = [
        act('extend', booking),
        hold(restaurant, table),  # 409
        checkout(booking, guest),
        checkout(booking, guest),
        admin_client.get('/admin/bookings/booking/'),
        admin_client.get(f'/admin/bookings/booking/{saved.pk}/change/'),
    ]
    assert [a.status_code for a in answers] == [200, 409, 200, 200, 200, 200]
    for answer in answers:
        text = answer.content.decode()
        assert token not in text
        assert saved.hold_token_hash not in text
        assert 'hold_token' not in text
    assert token not in caplog.text


# Checkout


def test_checkout_without_a_deposit_confirms(restaurant, table, guest, clock):
    response = checkout(held(restaurant, table), guest, notes='Window please')
    assert response.status_code == 200
    assert response.data['status'] == 'confirmed'
    saved = Booking.objects.get()
    assert (saved.user, saved.contact_name) == (guest, 'Asha Rai')
    assert saved.notes == 'Window please'
    assert saved.hold_expires_at is None
    clock.move(hours=1)
    assert states(restaurant) == {1: 'booked'}


def test_checkout_with_a_deposit_waits_for_payment(restaurant, table, guest, clock):
    Table.objects.update(deposit='500')
    booking = held(restaurant, table)
    clock.move(minutes=2)
    response = checkout(booking, guest)
    assert response.data['status'] == 'pending_payment'
    saved = Booking.objects.get()
    # Ten minutes in total, so the two minutes before count too.
    assert saved.hold_expires_at == clock.now() + timedelta(minutes=8)

    clock.move(minutes=8)
    response = checkout(booking, guest)
    assert (response.status_code, response.data['code']) == (409, 'hold_expired')


def test_repeated_checkout_returns_the_same_booking(restaurant, table, guest):
    booking = held(restaurant, table)
    first = checkout(booking, guest)
    again = checkout(booking, guest, contact_name='Someone Else')
    assert again.status_code == 200
    assert again.json() == first.json()
    assert Booking.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_simultaneous_checkouts_make_one_booking():
    restaurant, user = make_restaurant(), make_user()
    booking = held(restaurant, make_table(restaurant))
    answers = together([lambda: checkout(booking, user).json()] * 5)
    assert all(answer == answers[0] for answer in answers)
    assert Booking.objects.get().status == 'confirmed'


def test_an_expired_hold_is_never_confirmed(restaurant, table, guest, clock):
    booking = held(restaurant, table)
    clock.move(minutes=3)
    response = checkout(booking, guest)
    assert response.status_code == 409
    assert response.json() == {
        'detail': 'This hold has expired. Please choose a table again.',
        'code': 'hold_expired',
    }
    assert Booking.objects.get().user is None
    assert not Booking.objects.filter(status='confirmed').exists()


def test_checkout_needs_login_and_contact_details(restaurant, table, guest):
    booking = held(restaurant, table)
    assert act('checkout', booking, **CONTACT).status_code == 401
    response = act('checkout', booking, client_for(guest))
    assert response.status_code == 400
    assert set(response.data) == set(CONTACT)
    assert checkout(booking, guest, contact_phone='call me').status_code == 400
    assert Booking.objects.get().status == 'held'


def test_another_account_cannot_check_out(restaurant, table, guest):
    booking = held(restaurant, table, client=client_for(guest))
    assert checkout(booking, make_user()).status_code == 403
    assert checkout(booking, guest).status_code == 200
    assert checkout(booking, make_user()).status_code == 403


# The database


def copy_of(booking, **changes):
    """The same booking again, saved without any of our own checks."""
    data = Booking.objects.values().get(pk=booking.pk)
    del data['id']
    unique = {'reference': uuid4().hex[:12], 'hold_token_hash': uuid4().hex}
    return Booking.objects.create(**{**data, **unique, **changes})


@pytest.mark.parametrize('status', Booking.Status.values)
def test_the_database_blocks_overlaps(restaurant, table, status):
    held(restaurant, table)
    booking = Booking.objects.get()
    later = {
        'starts_at': booking.starts_at + timedelta(hours=2, minutes=14),
        'ends_at': booking.ends_at + timedelta(hours=2, minutes=14),
        'blocked_until': booking.blocked_until + timedelta(hours=2, minutes=14),
        'status': status,
    }
    if status in Booking.BLOCKING:
        with pytest.raises(IntegrityError, match='no_overlapping_bookings'):
            with transaction.atomic():
                copy_of(booking, **later)
    else:
        copy_of(booking, **later)

    # One minute later the turnover is over, and other tables never clash.
    minute = timedelta(minutes=1)
    for field in ('starts_at', 'ends_at', 'blocked_until'):
        later[field] += minute
    copy_of(booking, **later)
    copy_of(booking, table_id=make_table(restaurant, 2).pk)


def test_the_database_wants_a_deadline_for_holds(restaurant, table):
    held(restaurant, table)
    with pytest.raises(IntegrityError, match='temporary_booking_has_deadline'):
        with transaction.atomic():
            Booking.objects.update(hold_expires_at=None)


@pytest.mark.parametrize('choice', ['one table', 'any'])
def test_a_block_by_the_database_gives_409(monkeypatch, restaurant, table, choice):
    """As if another program had saved a booking behind our back."""
    held(restaurant, table)
    other = make_table(restaurant, 2, max_guests=8)
    if choice == 'any':
        # The list of free tables is out of date too.
        monkeypatch.setattr(services, 'free_tables', lambda *a, **k: [table])
    monkeypatch.setattr(
        services, 'active_bookings', lambda bookings: bookings.none()
    )
    response = hold(restaurant, table if choice == 'one table' else 'any')
    assert response.status_code == 409
    assert response.json()['code'] == 'table_taken'
    if choice == 'one table':
        assert [t['id'] for t in response.json()['alternatives']] == [str(other.pk)]
    assert Booking.objects.count() == 1


def test_a_used_reference_is_not_used_again(monkeypatch, restaurant):
    make_table(restaurant, 1)
    make_table(restaurant, 2)
    names = iter(['SWT-AAAA', 'SWT-AAAA', 'SWT-BBBB'])
    monkeypatch.setattr(services, 'new_reference', lambda: next(names))
    assert held(restaurant)['reference'] == 'SWT-AAAA'
    assert held(restaurant)['reference'] == 'SWT-BBBB'


def test_admin_can_only_look(restaurant, table, admin_client):
    held(restaurant, table)
    pk = Booking.objects.get().pk
    assert admin_client.get('/admin/bookings/booking/add/').status_code == 403
    url = f'/admin/bookings/booking/{pk}/delete/'
    assert admin_client.get(url).status_code == 403
