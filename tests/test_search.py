"""The public restaurant list with its filters, and the list of cities."""

from datetime import time, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from restaurants.models import DiningTime, OpeningPeriod, Restaurant
from test_booking_management import book
from test_bookings import (  # noqa: F401 (clock is a fixture)
    MONDAY,
    client_for,
    clock,
    held,
    make_restaurant,
    make_table,
    make_user,
)
from test_staff_actions import block

pytestmark = pytest.mark.django_db

URL = '/api/v1/restaurants/'


def place(name='Momo House', tables=1, **changes):
    """A restaurant that is open from 11:00 to 22:00, with free tables."""
    restaurant = make_restaurant(name=name, **changes)
    for number in range(1, tables + 1):
        make_table(restaurant, number)
    return restaurant


def search(**query):
    response = client_for().get(URL, query)
    assert response.status_code == 200, response.data
    return response.json()


def names(**query):
    return [result['name'] for result in search(**query)['results']]


def at(asked='19:00', party_size=2, date=MONDAY, **query):
    return {'date': date, 'time': asked, 'party_size': party_size, **query}


def offered(**query):
    """The only result: is the asked time free, and which times are offered?"""
    [result] = search(**at(**query))['results']
    return (
        result['requested_time_available'],
        [slot['time'] for slot in result['available_times']],
    )


# Text and city


@pytest.fixture
def three():
    place('Momo House', city='Kathmandu', cuisine='Nepali, Tibetan')
    place('Lake View', city='Pokhara', cuisine='Italian')
    place('Pokhara Grill', city='Lalitpur', cuisine='Barbecue')


@pytest.mark.parametrize(
    'query, found',
    [
        ({'search': 'momo'}, ['Momo House']),
        ({'search': 'TIBET'}, ['Momo House']),
        ({'search': 'pokhara'}, ['Lake View', 'Pokhara Grill']),
        ({'search': '%'}, []),
        ({'city': 'pokhara'}, ['Lake View']),
        ({'city': '  POKHARA '}, ['Lake View']),
        ({'city': 'Pokh'}, []),
        ({'search': 'grill', 'city': 'Lalitpur'}, ['Pokhara Grill']),
        ({'search': 'grill', 'city': 'Pokhara'}, []),
        (
            {'search': '', 'city': '', 'date': '', 'time': '', 'party_size': ''},
            ['Lake View', 'Momo House', 'Pokhara Grill'],
        ),
    ],
)
def test_search_and_city(three, query, found):
    assert names(**query) == found


def test_all_filters_together(three):
    assert names(**at(search='italian', city='Pokhara')) == ['Lake View']
    assert names(**at(search='italian', city='Lalitpur')) == []
    assert names(**at(search='italian', city='Pokhara', party_size=5)) == []


def test_the_plain_list_works_as_before():
    # Made before this change: no city, no opening hours, a draft layout.
    Restaurant.objects.create(name='Sweetable Test Kitchen', is_published=True)
    Restaurant.objects.create(name='Hidden')
    [result] = search()['results']
    assert result['name'] == 'Sweetable Test Kitchen'
    assert (result['city'], result['address'], result['cuisine']) == ('', '', '')
    assert result['requested_time_available'] is None
    assert result['available_times'] is None


# Free tables


def test_the_asked_time_is_free():
    place()
    assert offered() == (True, ['19:00', '18:30', '19:30'])
    [result] = search(**at())['results']
    assert result['available_times'][0] == {
        'time': '19:00',
        'starts_at': '2027-03-01T19:00:00+05:45',
        'ends_at': '2027-03-01T21:00:00+05:45',
    }


def test_a_full_time_offers_the_nearest_free_ones():
    restaurant = place()
    # 15:00 to 17:15 is taken, so 13:00 to 17:00 cannot start.
    book(restaurant, 'any', make_user(), time='15:00')
    # 12:30 and 17:30 are equally near. Then the earlier one comes first.
    assert offered(asked='15:00') == (False, ['12:30', '17:30', '12:00'])
    assert offered(asked='16:00') == (False, ['17:30', '18:00', '18:30'])
    assert offered(asked='17:30') == (True, ['17:30', '18:00', '18:30'])


def test_a_time_that_is_no_starting_time_is_not_available():
    place()
    assert offered(asked='19:07') == (False, ['19:00', '19:30', '18:30'])
    assert offered(asked='23:00') == (False, ['20:00', '19:30', '19:00'])


def test_full_restaurants_are_left_out():
    full = place('Full', opens=time(18), closes=time(21))
    book(full, 'any', make_user())
    place('Free', opens=time(18), closes=time(21))
    assert names(**at()) == ['Free']
    assert names(**at(date='2027-03-02')) == ['Free', 'Full']


def test_holds_and_blocks_count(clock):
    short = {'opens': time(18), 'closes': time(20)}
    blocked = place('Blocked', **short)
    on_hold = place('Held', **short)
    response = block(
        make_user('staff', blocked),
        blocked.tables.get(),
        starts_at='2027-03-01T19:00',
        ends_at='2027-03-01T19:30',
    )
    assert response.status_code == 201
    held(on_hold, 'any', '18:00')
    assert names(**at()) == []
    clock.move(minutes=3)  # The hold runs out.
    assert names(**at()) == ['Held']


def test_another_restaurants_bookings_do_not_count():
    first, _ = place('A'), place('B')
    book(first, 'any', make_user())
    results = search(**at())['results']
    assert [r['requested_time_available'] for r in results] == [False, True]


def test_party_size_must_fit_a_table():
    restaurant = place(tables=0)
    make_table(restaurant, 1, min_guests=2, max_guests=4)
    assert names(**at(party_size=1)) == []
    assert names(**at(party_size=4)) == ['Momo House']
    assert names(**at(party_size=5)) == []
    # The small table is taken; the big one does not help two people.
    make_table(restaurant, 2, min_guests=5, max_guests=8)
    book(restaurant, restaurant.tables.get(number=1), make_user())
    assert offered()[0] is False
    assert offered(party_size=6)[0] is True


def test_dining_time_of_the_party_counts():
    restaurant = place()
    DiningTime.objects.create(
        restaurant=restaurant, min_guests=4, max_guests=4, minutes=240
    )
    assert offered(asked='20:00') == (True, ['20:00', '19:30', '19:00'])
    assert offered(asked='20:00', party_size=4) == (
        False,
        ['18:00', '17:30', '17:00'],
    )


def test_closed_days_are_left_out():
    restaurant = place()
    OpeningPeriod.objects.filter(restaurant=restaurant, weekday=0).delete()
    place('No Hours', opens=None)
    assert names(**at()) == []
    assert names(**at(date='2027-03-02')) == ['Momo House']


def test_hidden_restaurants_and_draft_layouts_are_left_out():
    place('Hidden', is_published=False)
    place('Draft', layout_published_at=None)
    place('No Tables', tables=0)
    assert names(**at()) == []
    assert names() == ['Draft', 'No Tables']


# Time


def test_a_time_that_has_passed_is_never_offered(clock):
    place()
    clock.time = clock.time.replace(hour=18, minute=45)
    assert offered(asked='18:30') == (False, ['19:00', '19:30', '20:00'])
    clock.time = clock.time.replace(hour=20, minute=1)
    assert names(**at()) == []


def test_each_restaurant_uses_its_own_clock(clock):
    # At 20:01 in Kathmandu it is 09:16 in New York, still Monday.
    place('Kathmandu')
    place('New York', timezone='America/New_York')
    clock.time = clock.time.replace(hour=20, minute=1)
    [result] = search(**at(asked='11:00'))['results']
    assert result['name'] == 'New York'
    assert result['requested_time_available'] is True
    assert result['available_times'][0]['starts_at'] == (
        '2027-03-01T11:00:00-05:00'
    )


def test_open_after_midnight():
    place(opens=time(20), closes=time(2))
    # 00:00 on Monday is the end of Sunday evening and has passed.
    assert offered(asked='00:00', date='2027-03-02') == (
        True,
        ['00:00', '20:00', '20:30'],
    )


def test_the_search_agrees_with_the_availability_page():
    restaurant = place(tables=2)
    book(restaurant, 'any', make_user(), time='12:00')
    book(restaurant, 'any', make_user(), time='13:00')
    slots = client_for().get(
        f'{URL}{restaurant.slug}/availability/',
        {'date': MONDAY, 'party_size': 2},
    ).json()['slots']
    assert any(not slot['available'] for slot in slots)
    for slot in slots:
        available, near = offered(asked=slot['time'])
        assert available == slot['available']
        assert (slot['time'] in near) == slot['available']


# Pages and speed


def test_pages_with_a_date():
    for number in range(21):
        place(f'Cafe {number:02}')
    first = search(**at())
    assert first['count'] == 21
    assert len(first['results']) == 20
    assert 'party_size=2' in first['next']
    assert [r['name'] for r in search(**at(page=2))['results']] == ['Cafe 20']


def test_more_restaurants_need_no_more_queries():
    def count():
        with CaptureQueriesContext(connection) as queries:
            search(**at())
        return len(queries)

    place('First')
    one = count()
    for number in range(5):
        book(place(f'Cafe {number}', tables=3), 'any', make_user())
    assert count() == one


# Bad input


@pytest.mark.parametrize(
    'query, fields',
    [
        ({'date': '2027-03-01'}, {'time', 'party_size'}),
        ({'time': '19:00'}, {'date', 'party_size'}),
        ({'party_size': 2}, {'date', 'time'}),
        ({'date': '2027-03-01', 'time': '19:00'}, {'party_size'}),
        (at(date='01.03.2027'), {'date'}),
        (at(date='2027-02-30'), {'date'}),
        (at(date='2027-02-27'), {'date'}),
        (at(date='2028-03-03'), {'date'}),
        (at(date='9999-12-31'), {'date'}),
        (at(asked='7 pm'), {'time'}),
        (at(asked='25:00'), {'time'}),
        (at(party_size=0), {'party_size'}),
        (at(party_size=21), {'party_size'}),
        (at(party_size='two'), {'party_size'}),
        ({'search': 'x' * 101}, {'search'}),
        ({'search': 'a\x00b'}, {'search'}),
    ],
)
def test_bad_input_names_the_field(query, fields):
    response = client_for().get(URL, query)
    assert response.status_code == 400
    assert set(response.json()) == fields


def test_the_last_day_that_can_be_searched():
    place()
    assert names(**at(date=MONDAY + timedelta(days=365))) == ['Momo House']


# Fields and cities


def test_a_manager_edits_the_new_fields():
    restaurant = place()
    client = client_for(make_user('manager', restaurant))
    data = {
        'city': ' Pokhara   Lekhnath ',
        'address': 'Lakeside 6',
        'cuisine': 'Newari',
    }
    response = client.patch('/api/v1/manage/restaurant/', data, format='json')
    assert response.status_code == 200, response.data
    data['city'] = 'Pokhara Lekhnath'
    shown = client_for().get(f'{URL}{restaurant.slug}/').json()
    assert {name: shown[name] for name in data} == data
    empty = client.patch(
        '/api/v1/manage/restaurant/', {'city': ''}, format='json'
    )
    assert empty.json()['city'] == ''


def test_cities():
    for city in ('Pokhara', 'pokhara', 'Kathmandu ', 'Kathmandu', ''):
        Restaurant.objects.create(name='A', city=city, is_published=True)
    Restaurant.objects.create(name='B', city='Secret Town')
    response = client_for().get('/api/v1/cities/')
    assert response.status_code == 200
    assert response.json() == ['Kathmandu', 'Pokhara']
