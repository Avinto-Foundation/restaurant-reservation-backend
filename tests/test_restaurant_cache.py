"""The copies in Redis must never outlive a change."""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from bookings.views import get_open_restaurant
from restaurants import cache
from restaurants.models import Restaurant
from test_bookings import (  # noqa: F401 (some are fixtures)
    availability,
    client_for,
    clock,
    held,
    make_restaurant,
    make_table,
    make_user,
    restaurant,
    settings_data,
    table,
    times,
)
from test_layouts import picture

pytestmark = pytest.mark.django_db

MANAGE = '/api/v1/manage/'


@pytest.fixture
def manager(restaurant):
    return client_for(make_user('manager', restaurant))


def floors(restaurant, **headers):
    url = f'/api/v1/restaurants/{restaurant.slug}/floors/'
    return client_for().get(url, **headers)


def test_new_booking_settings_count_at_once(restaurant, table, manager):
    assert '11:30' in times(restaurant)
    answer = manager.put(
        f'{MANAGE}booking-settings/', settings_data(), format='json'
    )
    assert answer.status_code == 200
    assert '11:15' in times(restaurant)  # Slots are now 15 minutes apart.


def test_a_new_price_counts_at_once(restaurant, table, manager):
    availability(restaurant)
    answer = manager.patch(
        f'{MANAGE}restaurant/', {'default_deposit': '300'}, format='json'
    )
    assert answer.status_code == 200
    shown = availability(restaurant, time='19:00')['tables'][0]
    assert shown['deposit'] == '300.00'
    assert held(restaurant, table)['deposit'] == '300.00'


def test_a_hidden_restaurant_is_gone_at_once(restaurant, table, manager):
    availability(restaurant)
    assert floors(restaurant).status_code == 200
    manager.patch(f'{MANAGE}restaurant/', {'is_published': False}, format='json')
    url = f'/api/v1/restaurants/{restaurant.slug}/availability/'
    query = {'date': '2027-03-01', 'party_size': 2}
    assert client_for().get(url, query).status_code == 404
    assert floors(restaurant).status_code == 404


def test_an_admin_edit_counts_at_once(restaurant, table, admin_client):
    availability(restaurant)
    page = f'/admin/restaurants/restaurant/{restaurant.pk}/change/'
    form = admin_client.get(page).context['adminform'].form
    data = {k: v for k, v in form.initial.items() if v is not None}
    data |= {'turnover_minutes': 45, 'logo': ''}
    for name in ('TOTAL', 'INITIAL'):
        data[f'images-{name}_FORMS'] = 0
    assert admin_client.post(page, data).status_code == 302
    assert get_open_restaurant(restaurant.slug).turnover_minutes == 45


def test_photos_appear_and_disappear_at_once(
    restaurant, table, manager, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path

    def photos(**headers):
        return floors(restaurant, **headers).json()[0]['tables'][0]['photos']

    assert photos() == []
    url = f'{MANAGE}tables/{table.pk}/photos/'
    made = manager.post(url, {'image': picture()})
    assert made.status_code == 201, made.data
    assert photos()[0]['image'].startswith('http://testserver/media/')
    # The copy does not remember the name of the server that was asked first.
    other = photos(headers={'host': 'localhost'})
    assert other[0]['image'].startswith('http://localhost/media/')
    manager.delete(f'{url}{made.data["id"]}/')
    assert photos() == []


def test_the_floor_plan_needs_no_query_the_second_time(restaurant, table):
    first = floors(restaurant).json()
    with CaptureQueriesContext(connection) as queries:
        assert floors(restaurant).json() == first
    assert len(queries) == 0


def test_a_slow_reader_cannot_bring_old_data_back(restaurant, table):
    def load_slowly():
        old = Restaurant.objects.get(pk=restaurant.pk)
        # Somebody saves while we still hold the old data.
        changed = Restaurant.objects.get(pk=restaurant.pk)
        changed.name = 'New name'
        changed.save()
        return old

    def read(load):
        return cache.remember('test', 'slug', lambda: restaurant.pk, load).name

    assert read(load_slowly) == 'Momo House'
    fresh = lambda: Restaurant.objects.get(pk=restaurant.pk)  # noqa: E731
    assert read(fresh) == 'New name'


def test_a_change_while_redis_is_down_is_saved_and_logged(
    restaurant, table, manager, settings, caplog
):
    settings.REDIS_URL = 'redis://127.0.0.1:1/15'
    answer = manager.patch(
        f'{MANAGE}restaurant/', {'default_deposit': '300'}, format='json'
    )
    assert answer.status_code == 200
    assert 'clearing a restaurant from the cache' in caplog.text


def test_unknown_restaurants_are_not_remembered(restaurant):
    make_restaurant(name='Later', is_published=False)
    url = '/api/v1/restaurants/later/floors/'
    assert client_for().get(url).status_code == 404
    Restaurant.objects.get(slug='later')
    changed = Restaurant.objects.get(slug='later')
    changed.is_published = True
    changed.save()
    assert client_for().get(url).status_code == 200
