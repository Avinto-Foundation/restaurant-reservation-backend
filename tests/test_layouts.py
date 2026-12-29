import json
import re
from io import BytesIO
from pathlib import Path
from threading import Barrier, Thread
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.admin import site
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from layouts import services
from layouts.models import Floor, FloorItem, Table, TablePhoto, Zone
from restaurants.models import Membership, Restaurant

pytestmark = pytest.mark.django_db

FLOORS = '/api/v1/manage/floors/'
PUBLISH = '/api/v1/manage/layout/publish/'
RESTAURANT = '/api/v1/manage/restaurant/'
SOME_ID = '0b9f3a52-6c1e-4f0a-9d57-2f1f6a3c8e01'


def floor_url(floor):
    return f'{FLOORS}{floor.pk}/'


def layout_url(floor):
    return f'{FLOORS}{floor.pk}/layout/'


def duplicate_url(floor):
    return f'{FLOORS}{floor.pk}/duplicate/'


def public_url(restaurant):
    return f'/api/v1/restaurants/{restaurant.slug}/floors/'


def photos_url(table_id):
    return f'/api/v1/manage/tables/{table_id}/photos/'


def client_for(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def make_user(role, restaurant=None):
    user = get_user_model().objects.create_user(
        email=f'{uuid4().hex}@example.com',
        password='Momo-Thakali-2027',
        full_name='Test Person',
        role=role,
    )
    if restaurant:
        Membership.objects.create(user=user, restaurant=restaurant, role=role)
    return user


def make_floor(restaurant, position=1, **changes):
    data = {'name': f'Floor {position}', 'width': 1000, 'height': 800}
    return Floor.objects.create(
        restaurant=restaurant, position=position, **{**data, **changes}
    )


def picture():
    file = BytesIO()
    Image.new('RGB', (10, 10)).save(file, 'PNG')
    return SimpleUploadedFile('table.png', file.getvalue())


def add_photo(client, table_id):
    return client.post(photos_url(table_id), {'image': picture()})


def publish(client, data=None):
    data = {'confirm': True} if data is None else data
    return client.post(PUBLISH, data, format='json')


# What the frontend sends. The test floors are 1000 x 800, far bigger than a
# real one, so that the numbers in the wall tests stay whole.


def zone_data(**changes):
    return {
        'id': str(uuid4()),
        'name': 'Main room',
        'kind': 'indoor',
        'x': 0,
        'y': 0,
        'width': 400,
        'height': 400,
        **changes,
    }


def table_data(number=1, **changes):
    return {
        'id': str(uuid4()),
        'number': number,
        'shape': 'rectangle',
        'x': 100,
        'y': 100,
        'width': 100,
        'height': 40,
        **changes,
    }


def item_data(**changes):
    return {
        'id': str(uuid4()),
        'kind': 'plant',
        'x': 500,
        'y': 500,
        'width': 30,
        'height': 30,
        **changes,
    }


def layout(version=1, zones=(), tables=(), items=()):
    return {
        'version': version,
        'zones': list(zones),
        'tables': list(tables),
        'items': list(items),
    }


def put(client, floor, data):
    return client.put(layout_url(floor), data, format='json')


def save(client, floor, data):
    """Save a layout that must work, including the rules checked at commit."""
    response = put(client, floor, data)
    assert response.status_code == 200, response.data
    connection.check_constraints()
    return response.json()


def everything_saved():
    """Every row of every layout table, to prove that nothing changed."""
    return [
        sorted(model.objects.values_list(), key=str)
        for model in (Floor, Zone, Table, FloorItem)
    ]


@pytest.fixture(autouse=True)
def media_folder(settings, tmp_path):
    """Keep test photos out of the real media folder."""
    settings.MEDIA_ROOT = tmp_path
    return tmp_path


@pytest.fixture
def restaurant():
    return Restaurant.objects.create(name='Momo House', is_published=True)


@pytest.fixture
def api(restaurant):
    """A client logged in as the manager of Momo House."""
    return client_for(make_user('manager', restaurant))


@pytest.fixture
def floor(restaurant):
    return make_floor(restaurant)


@pytest.fixture
def other_restaurant():
    return Restaurant.objects.create(name='Other Place')


@pytest.fixture
def other_api(other_restaurant):
    return client_for(make_user('manager', other_restaurant))


# Who may use the manager endpoints


ENDPOINTS = [
    ('get', FLOORS),
    ('post', FLOORS),
    ('patch', f'{FLOORS}1/'),
    ('delete', f'{FLOORS}1/'),
    ('get', f'{FLOORS}1/layout/'),
    ('put', f'{FLOORS}1/layout/'),
    ('post', f'{FLOORS}1/duplicate/'),
    ('post', PUBLISH),
    ('post', photos_url(SOME_ID)),
    ('delete', f'{photos_url(SOME_ID)}1/'),
]


@pytest.mark.parametrize('method, url', ENDPOINTS)
def test_only_managers_can_manage(restaurant, method, url):
    staff = client_for(make_user('staff', restaurant))
    guest = client_for(make_user('guest'))

    assert getattr(APIClient(), method)(url).status_code == 401
    assert getattr(guest, method)(url).status_code == 403
    assert getattr(staff, method)(url).status_code == 403


def test_another_manager_is_refused(api, other_api, floor):
    save(api, floor, layout(tables=[table_data()]))
    before = everything_saved()

    assert other_api.get(FLOORS).json() == []
    responses = [
        other_api.patch(floor_url(floor), {'name': 'Mine'}),
        other_api.delete(floor_url(floor)),
        other_api.get(layout_url(floor)),
        put(other_api, floor, layout(version=2)),
        other_api.post(duplicate_url(floor)),
    ]

    assert [response.status_code for response in responses] == [404] * 5
    assert everything_saved() == before


# Floors


def test_floors_fill_the_free_positions_up_to_five(api, restaurant):
    data = {'name': 'Ground', 'width': 1000, 'height': 800.5}

    first = api.post(FLOORS, {**data, 'position': 2})
    assert first.status_code == 201
    assert first.json() == {
        'id': restaurant.floors.get().pk,
        'name': 'Ground',
        'position': 2,
        'width': 1000.0,
        'height': 800.5,
        'version': 1,
        'layout_status': 'draft',
    }
    assert api.post(FLOORS, data).json()['position'] == 1
    for position in (3, 4, 5):
        assert api.post(FLOORS, data).json()['position'] == position
    assert api.post(FLOORS, data).status_code == 409
    floors = api.get(FLOORS).json()
    assert [row['position'] for row in floors] == [1, 2, 3, 4, 5]


def test_a_new_floor_is_14_by_13_metres(api):
    floor = api.post(FLOORS, {'name': 'Ground'}).json()

    assert (floor['width'], floor['height']) == (14, 13)


@pytest.mark.parametrize(
    'field, value',
    [
        ('name', ''),
        ('position', 0),
        ('position', 6),
        ('position', 1),  # Taken by the floor fixture.
        ('width', 0),
        ('height', -5),
        ('height', 'nan'),
    ],
)
def test_bad_floors_are_refused(api, floor, field, value):
    data = {'name': 'Roof', 'width': 1000, 'height': 800, field: value}

    response = api.post(FLOORS, data)

    assert response.status_code == 400
    assert field in response.json()
    assert Floor.objects.get() == floor


@pytest.mark.parametrize('position', [0, 1, 6])
def test_database_enforces_the_floor_positions(restaurant, floor, position):
    with pytest.raises(IntegrityError), transaction.atomic():
        make_floor(restaurant, position)


def test_manager_changes_and_deletes_a_floor(api, restaurant, floor):
    second = make_floor(restaurant, 2)
    save(
        api, floor, layout(zones=[zone_data()], tables=[table_data()])
    )

    response = api.patch(floor_url(floor), {'name': 'Roof', 'position': 3})
    assert response.status_code == 200
    assert response.json()['name'] == 'Roof'
    assert response.json()['position'] == 3
    assert response.json()['version'] == 2  # Only a layout save raises it.
    taken = api.patch(floor_url(floor), {'position': 2})
    assert taken.status_code == 400

    assert api.delete(floor_url(floor)).status_code == 204
    assert Floor.objects.get() == second
    assert not Table.objects.exists()


def test_floor_cannot_become_too_small_for_its_objects(api, floor):
    save(api, floor, layout(items=[item_data(x=500, width=30)]))

    assert api.patch(floor_url(floor), {'width': 529}).status_code == 400
    floor.refresh_from_db()
    assert floor.width == 1000
    assert api.patch(floor_url(floor), {'width': 530}).status_code == 200


# Load and save a layout


def test_put_returns_the_full_saved_layout(api, floor):
    zone, item = zone_data(), item_data(label='Palm', rotation=10)
    table = table_data(
        7,
        min_guests=2,
        max_guests=6,
        features=['Sea view', 'Quiet'],
        is_joinable=True,
        rotation=45,
        is_premium=True,
        deposit='500.00',
    )

    saved = save(api, floor, layout(1, [zone], [table], [item]))

    assert saved == {
        'id': floor.pk,
        'name': 'Floor 1',
        'position': 1,
        'width': 1000.0,
        'height': 800.0,
        'version': 2,
        'zones': [zone],
        'tables': [{**table, 'zone': zone['id'], 'photos': []}],
        'items': [item],
        'layout_status': 'draft',
    }
    assert api.get(layout_url(floor)).json() == saved


def test_the_answer_can_be_sent_straight_back(api, floor):
    first = save(
        api, floor, layout(1, [zone_data()], [table_data()], [item_data()])
    )

    second = save(api, floor, first)

    assert second == {**first, 'version': 3}


def test_defaults_and_server_made_ids(api, floor):
    table = table_data()
    del table['id']

    saved = save(api, floor, layout(tables=[table]))['tables'][0]

    assert saved['id'] == str(Table.objects.get().pk)
    assert saved['min_guests'] == 1
    assert saved['max_guests'] == 4
    assert saved['features'] == []
    assert saved['is_joinable'] is False
    assert saved['rotation'] == 0
    assert saved['is_premium'] is False
    assert saved['deposit'] is None
    assert saved['zone'] is None


def test_save_creates_updates_deletes_and_keeps_ids(api, floor):
    zone, item = zone_data(), item_data()
    kept, removed = table_data(1), table_data(2)
    save(api, floor, layout(1, [zone], [kept, removed], [item]))

    zone['name'] = 'Garden'
    item['label'] = 'Fern'
    kept['x'] = 250
    added = table_data(2)  # Takes the number of the removed table.
    save(api, floor, layout(2, [zone], [kept, added], [item]))

    ids = {str(table.pk): table for table in Table.objects.all()}
    assert set(ids) == {kept['id'], added['id']}
    assert ids[kept['id']].x == 250
    assert str(Zone.objects.get().pk) == zone['id']
    assert Zone.objects.get().name == 'Garden'
    assert str(FloorItem.objects.get().pk) == item['id']
    assert FloorItem.objects.get().label == 'Fern'


def test_saving_one_floor_leaves_the_others_alone(api, restaurant, floor):
    second = make_floor(restaurant, 2)
    save(api, second, layout(1, [zone_data()], [table_data()], [item_data()]))
    before = api.get(layout_url(second)).json()

    save(api, floor, layout())

    assert api.get(layout_url(second)).json() == before


def test_two_tables_can_swap_numbers(api, floor):
    first, second = table_data(1), table_data(2)
    save(api, floor, layout(1, tables=[first, second]))

    first['number'], second['number'] = 2, 1
    save(api, floor, layout(2, tables=[first, second]))

    assert Table.objects.get(pk=first['id']).number == 2
    assert Table.objects.get(pk=second['id']).number == 1


def test_database_enforces_unique_numbers_in_a_restaurant(restaurant, floor):
    size = {'shape': 'round', 'x': 0, 'y': 0, 'width': 10, 'height': 10}
    Table.objects.create(floor=floor, number=1, **size)
    second = make_floor(restaurant, 2)

    with pytest.raises(IntegrityError), transaction.atomic():
        Table.objects.create(floor=second, number=1, **size)
        connection.check_constraints()


def test_restaurants_can_use_the_same_table_number(
    api, other_api, floor, other_restaurant
):
    save(api, floor, layout(tables=[table_data(1)]))
    save(other_api, make_floor(other_restaurant), layout(tables=[table_data(1)]))


# Two people save at once


def test_second_save_with_the_same_version_changes_nothing(api, floor):
    save(api, floor, layout(1, tables=[table_data(1)]))
    before = everything_saved()

    response = put(api, floor, layout(1, tables=[table_data(2)]))

    assert response.status_code == 409
    assert everything_saved() == before
    # A version from the future is just as wrong.
    assert put(api, floor, layout(99)).status_code == 409


def put_together(client_user, requests):
    """Send real requests at the same moment and return the sorted answers."""
    barrier = Barrier(len(requests))
    codes = []

    def send(floor, data):
        try:
            client = client_for(client_user)
            barrier.wait(timeout=10)
            codes.append(put(client, floor, data).status_code)
        finally:
            connection.close()  # Each thread has its own connection.

    threads = [Thread(target=send, args=request) for request in requests]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return sorted(codes)


@pytest.mark.django_db(transaction=True)
def test_simultaneous_saves_of_one_floor():
    restaurant = Restaurant.objects.create(name='Momo House')
    user, floor = make_user('manager', restaurant), make_floor(restaurant)

    codes = put_together(
        user,
        [
            (floor, layout(1, tables=[table_data(1)])),
            (floor, layout(1, tables=[table_data(2)])),
        ],
    )

    assert codes == [200, 409]
    floor.refresh_from_db()
    assert floor.version == 2
    assert Table.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_simultaneous_saves_cannot_share_a_table_number():
    restaurant = Restaurant.objects.create(name='Momo House')
    user = make_user('manager', restaurant)

    codes = put_together(
        user,
        [
            (make_floor(restaurant, 1), layout(1, tables=[table_data(5)])),
            (make_floor(restaurant, 2), layout(1, tables=[table_data(5)])),
        ],
    )

    assert codes == [200, 400]
    assert Table.objects.count() == 1


# Bad layouts change nothing


SAME_ID = str(uuid4())

BAD_LAYOUTS = {
    'no version': {'zones': [], 'tables': [], 'items': []},
    'no tables list': {'version': 2, 'zones': [], 'items': []},
    'zone outside': layout(2, zones=[zone_data(x=601)]),
    'table outside left': layout(2, tables=[table_data(x=-1)]),
    'table outside bottom': layout(2, tables=[table_data(y=761)]),
    'item outside': layout(2, items=[item_data(x=971)]),
    'outside once rotated': layout(2, tables=[table_data(y=0, rotation=90)]),
    'zero width': layout(2, tables=[table_data(width=0)]),
    'negative height': layout(2, zones=[zone_data(height=-1)]),
    'x is nan': layout(2, items=[item_data(x='nan')]),
    'x is too big': layout(2, items=[item_data(x=10**400)]),
    'rotation 360': layout(2, tables=[table_data(rotation=360)]),
    'rotation -1': layout(2, items=[item_data(rotation=-1)]),
    'min 0': layout(2, tables=[table_data(min_guests=0)]),
    'max 21': layout(2, tables=[table_data(max_guests=21)]),
    'min above max': layout(2, tables=[table_data(min_guests=5, max_guests=4)]),
    'min above default max': layout(2, tables=[table_data(min_guests=5)]),
    'old seats field': layout(2, tables=[table_data(seats=4)]),
    '9 features': layout(2, tables=[table_data(features=['Quiet'] * 9)]),
    'long feature': layout(2, tables=[table_data(features=['x' * 31])]),
    'empty feature': layout(2, tables=[table_data(features=[''])]),
    'features not a list': layout(2, tables=[table_data(features='Quiet')]),
    'number 0': layout(2, tables=[table_data(0)]),
    'negative deposit': layout(2, tables=[table_data(deposit='-1')]),
    'unknown shape': layout(2, tables=[table_data(shape='star')]),
    'unknown zone kind': layout(2, zones=[zone_data(kind='moon')]),
    'unknown item kind': layout(2, items=[item_data(kind='car')]),
    'id is not a uuid': layout(2, tables=[table_data(id='5')]),
    'repeated number': layout(2, tables=[table_data(5), table_data(5)]),
    'repeated id': layout(
        2, tables=[table_data(5, id=SAME_ID), table_data(6, id=SAME_ID)]
    ),
    'id repeated in two lists': layout(
        2, zones=[zone_data(id=SAME_ID)], items=[item_data(id=SAME_ID)]
    ),
    '301 objects': layout(
        2,
        zones=[zone_data()],
        tables=[table_data(number) for number in range(1, 151)],
        items=[item_data() for _ in range(150)],
    ),
}


@pytest.mark.parametrize('case', BAD_LAYOUTS)
def test_bad_layouts_change_nothing(api, floor, case):
    save(api, floor, layout(1, [zone_data()], [table_data()], [item_data()]))
    before = everything_saved()

    response = put(api, floor, BAD_LAYOUTS[case])

    assert response.status_code == 400
    assert everything_saved() == before


def test_old_seats_field_says_what_to_use_instead(api, floor):
    response = put(api, floor, layout(tables=[table_data(seats=4)]))

    assert response.status_code == 400
    message = 'Use min_guests and max_guests instead of seats.'
    assert message in str(response.json()['tables'])


@pytest.mark.parametrize('smallest, largest', [(0, 4), (5, 4), (1, 21)])
def test_database_enforces_the_guest_limits(floor, smallest, largest):
    with pytest.raises(IntegrityError), transaction.atomic():
        Table.objects.create(
            floor=floor, number=1, shape='round', x=0, y=0, width=1, height=1,
            min_guests=smallest, max_guests=largest,
        )


def test_new_kinds_are_allowed(api, floor):
    zones = [zone_data(kind=kind) for kind in ('terrace', 'bar')]
    items = [item_data(kind=k) for k in ('sofa', 'umbrella', 'entrance')]

    save(api, floor, layout(1, zones=zones, items=items))


def test_a_crash_halfway_changes_nothing(api, floor, monkeypatch):
    save(api, floor, layout(1, [zone_data()], [table_data()], [item_data()]))
    before = everything_saved()
    real_sync = services.sync

    def crash_at_items(floor, model, things):
        if model is FloorItem:
            # The zones and tables have been changed by now.
            assert everything_saved() != before
            raise RuntimeError('power cut')
        real_sync(floor, model, things)

    monkeypatch.setattr(services, 'sync', crash_at_items)
    with pytest.raises(RuntimeError):
        put(api, floor, layout(2, tables=[table_data(9)]))

    assert everything_saved() == before


def test_300_objects_are_allowed(api, floor):
    items = [item_data() for _ in range(300)]

    save(api, floor, layout(items=items))

    assert FloorItem.objects.count() == 300


@pytest.mark.parametrize('owner', ['same restaurant', 'other restaurant'])
@pytest.mark.parametrize('kind', ['zones', 'tables', 'items'])
def test_ids_from_another_floor_are_refused(
    api, other_api, restaurant, other_restaurant, floor, owner, kind
):
    make = {'zones': zone_data, 'tables': table_data, 'items': item_data}[kind]
    taken = make()
    if owner == 'same restaurant':
        save(api, make_floor(restaurant, 2), layout(1, **{kind: [taken]}))
    else:
        theirs = make_floor(other_restaurant)
        save(other_api, theirs, layout(1, **{kind: [taken]}))
    before = everything_saved()

    if kind == 'tables':
        taken['number'] = 50  # So that only the id is wrong.
    response = put(api, floor, layout(1, **{kind: [taken]}))

    assert response.status_code == 400
    assert 'id is already used' in str(response.json())
    assert everything_saved() == before


def test_id_taken_at_the_last_moment_gives_400(
    api, other_api, other_restaurant, floor, monkeypatch
):
    taken = item_data()
    save(other_api, make_floor(other_restaurant), layout(items=[taken]))
    before = everything_saved()
    # Act as if the id was still free when it was checked.
    monkeypatch.setattr(services, 'check_ids', lambda *args: None)

    assert put(api, floor, layout(items=[taken])).status_code == 400
    assert everything_saved() == before


def test_number_from_another_floor_is_refused(api, restaurant, floor):
    save(api, make_floor(restaurant, 2), layout(tables=[table_data(5)]))
    before = everything_saved()

    response = put(api, floor, layout(tables=[table_data(5)]))

    assert response.status_code == 400
    assert response.json() == {'tables': ['Numbers used on another floor: 5.']}
    assert everything_saved() == before


# Rotation and the walls


@pytest.mark.parametrize(
    'changes',
    [
        # A 100 x 40 table turned upright, touching each wall. Its x and y
        # are for the shape before rotation, so x can be negative.
        {'x': -30, 'y': 300, 'rotation': 90},
        {'x': 930, 'y': 300, 'rotation': 270},
        {'x': 300, 'y': 30, 'rotation': 90},
        {'x': 300, 'y': 730, 'rotation': 90},
        # Rounding errors smaller than the tolerance.
        {'x': -0.009, 'y': 300},
        {'x': 900.009, 'y': 300},
        # A circle does not get wider when it rotates.
        {'shape': 'round', 'x': 0, 'y': 0, 'height': 100, 'rotation': 45},
    ],
)
def test_objects_may_touch_the_walls(api, floor, changes):
    save(api, floor, layout(tables=[table_data(**changes)]))


@pytest.mark.parametrize(
    'changes',
    [
        {'x': -0.02},
        {'x': 900.02},
        {'x': -30.02, 'rotation': 90},
        {'shape': 'square', 'x': 0, 'y': 0, 'height': 100, 'rotation': 45},
    ],
)
def test_the_tolerance_is_tiny(api, floor, changes):
    response = put(api, floor, layout(tables=[table_data(**changes)]))

    assert response.status_code == 400
    assert 'Outside the floor' in str(response.json())


# The server chooses each table's zone


def test_zone_comes_from_the_centre_of_the_table(api, floor):
    big = zone_data(width=400, height=400)
    small = zone_data(name='Window', kind='window', width=200, height=200)
    tables = [
        table_data(1, x=100, y=100),  # Centre 150, 120: in both zones.
        table_data(2, x=160, y=100),  # Centre 210, 120: just outside small.
        table_data(3, x=380, y=100),  # Starts in big, but its centre is not.
        table_data(4, x=600, y=600, zone=big['id']),  # A wrong zone is sent.
    ]

    saved = save(api, floor, layout(1, [big, small], tables))

    zones = [table['zone'] for table in saved['tables']]
    assert zones == [small['id'], big['id'], None, None]

    # Without the small zone, table 1 moves to the big one.
    saved = save(api, floor, layout(2, [big], tables))
    assert saved['tables'][0]['zone'] == big['id']
    assert Table.objects.count() == 4


# Copy a floor


def test_duplicate_copies_everything_with_new_ids(api, restaurant, floor):
    zone = zone_data()
    tables = [
        table_data(
            3, max_guests=8, features=['Quiet'], is_joinable=True,
            deposit='250.00', is_premium=True,
        ),
        table_data(7, x=600),
    ]
    original = save(api, floor, layout(1, [zone], tables, [item_data()]))
    third = make_floor(restaurant, 3)
    save(api, third, layout(1, tables=[table_data(20)]))

    response = api.post(duplicate_url(floor))
    connection.check_constraints()

    assert response.status_code == 201
    copy = api.get(f'{FLOORS}{response.json()["id"]}/layout/').json()
    assert copy['name'] == 'Floor 1 copy'
    assert copy['position'] == 2
    assert copy['version'] == 1
    assert [table['number'] for table in copy['tables']] == [21, 22]
    assert copy['tables'][0]['zone'] == copy['zones'][0]['id']
    assert copy['tables'][1]['zone'] is None

    def without(rows, *fields):
        return [
            {key: row[key] for key in row if key not in fields} for row in rows
        ]

    for kind in ('zones', 'tables', 'items'):
        old, new = original[kind], copy[kind]
        assert not {row['id'] for row in old} & {row['id'] for row in new}
        changed = ('id', 'zone', 'number')
        assert without(old, *changed) == without(new, *changed)
    assert api.get(layout_url(floor)).json() == original


def test_duplicate_is_refused_when_there_are_five_floors(api, restaurant, floor):
    for position in (2, 3, 4, 5):
        make_floor(restaurant, position)

    assert api.post(duplicate_url(floor)).status_code == 409
    assert Floor.objects.count() == 5


def test_duplicate_is_refused_when_numbers_run_out(api, floor):
    save(api, floor, layout(tables=[table_data(9999)]))

    assert api.post(duplicate_url(floor)).status_code == 409
    assert Floor.objects.count() == 1


# Table photos


@pytest.fixture
def table(api, floor):
    """The id of a saved table."""
    return save(api, floor, layout(tables=[table_data()]))['tables'][0]['id']


def files_in(folder):
    return [path for path in folder.rglob('*') if path.is_file()]


def test_a_table_can_have_three_photos(api, floor, table, media_folder):
    photos = [add_photo(api, table).json() for _ in range(3)]

    assert add_photo(api, table).status_code == 409
    assert len(files_in(media_folder)) == 3
    loaded = api.get(layout_url(floor)).json()
    assert loaded['tables'][0]['photos'] == photos
    assert photos[0]['image'].startswith('http://testserver/media/tables/')
    # Saving the layout again keeps the photos and shows them in the answer.
    assert save(api, floor, loaded)['tables'][0]['photos'] == photos


def test_a_photo_must_be_a_real_picture(api, table):
    fake = SimpleUploadedFile('table.png', b'not a picture')

    response = api.post(photos_url(table), {'image': fake})

    assert response.status_code == 400
    assert not TablePhoto.objects.exists()


def test_photo_files_go_away_with_the_photo_or_its_table(
    api, floor, table, media_folder, django_capture_on_commit_callbacks
):
    first = add_photo(api, table).json()['id']
    add_photo(api, table)

    with django_capture_on_commit_callbacks(execute=True):
        response = api.delete(f'{photos_url(table)}{first}/')
    assert response.status_code == 204
    assert len(files_in(media_folder)) == 1

    with django_capture_on_commit_callbacks(execute=True):
        save(api, floor, layout(2))  # Deletes the table.
    assert files_in(media_folder) == []


def test_another_manager_cannot_touch_photos(api, other_api, table):
    photo = add_photo(api, table).json()['id']

    assert add_photo(other_api, table).status_code == 404
    url = f'{photos_url(table)}{photo}/'
    assert other_api.delete(url).status_code == 404
    assert TablePhoto.objects.count() == 1


def test_duplicate_does_not_copy_photos(api, table, floor):
    add_photo(api, table)

    copy = api.post(duplicate_url(floor)).json()

    tables = api.get(f'{FLOORS}{copy["id"]}/layout/').json()['tables']
    assert [table['photos'] for table in tables] == [[]]
    assert TablePhoto.objects.count() == 1


# Publish the layout


def test_publishing_shows_who_and_when(api, restaurant, floor, table):
    assert api.get(RESTAURANT).json()['layout_status'] == 'draft'

    response = publish(api)

    assert response.status_code == 200
    assert response.json() == api.get(RESTAURANT).json()
    assert response.json()['layout_status'] == 'published'
    assert response.json()['layout_published_at']
    assert response.json()['layout_published_by'] == 'Test Person'
    assert api.get(FLOORS).json()[0]['layout_status'] == 'published'
    assert api.get(layout_url(floor)).json()['layout_status'] == 'published'


@pytest.mark.parametrize(
    'data', [{}, [], {'confirm': False}, {'confirm': 'true'}, {'confirm': 1}]
)
def test_publishing_needs_confirm_true(api, restaurant, table, data):
    response = publish(api, data)

    assert response.status_code == 400
    assert 'confirm' in response.json()
    restaurant.refresh_from_db()
    assert restaurant.layout_status == 'draft'


def test_every_floor_needs_a_table_before_publishing(api, restaurant):
    assert publish(api).status_code == 409  # There is no floor at all.

    save(api, make_floor(restaurant, 1), layout(tables=[table_data()]))
    make_floor(restaurant, 2, name='Roof')
    response = publish(api)

    assert response.status_code == 409
    assert 'Roof' in response.json()['detail']
    assert 'Floor 1' not in response.json()['detail']
    restaurant.refresh_from_db()
    assert restaurant.layout_status == 'draft'


def test_nothing_changes_after_publishing(api, restaurant, floor, table):
    publish(api)
    restaurant.refresh_from_db()
    published_at = restaurant.layout_published_at
    before = everything_saved()

    responses = [
        api.post(FLOORS, {'name': 'Roof'}),
        api.patch(floor_url(floor), {'name': 'Roof'}),
        api.delete(floor_url(floor)),
        api.post(duplicate_url(floor)),
        put(api, floor, layout(2, tables=[table_data()])),
        put(api, floor, {'wrong': 'data'}),
        publish(api),
    ]

    assert [response.status_code for response in responses] == [409] * 7
    assert everything_saved() == before
    # Sending the fields to the restaurant does not unpublish it either.
    api.patch(RESTAURANT, {'layout_published_at': None}, format='json')
    restaurant.refresh_from_db()
    assert restaurant.layout_published_at == published_at


def test_photos_can_still_change_after_publishing(api, table):
    publish(api)

    photo = add_photo(api, table)

    assert photo.status_code == 201
    url = f'{photos_url(table)}{photo.json()["id"]}/'
    assert api.delete(url).status_code == 204


def at_the_same_moment(*actions):
    """Run the actions in threads and return their sorted status codes."""
    barrier = Barrier(len(actions))
    codes = []

    def run(action):
        try:
            barrier.wait(timeout=10)
            codes.append(action().status_code)
        finally:
            connection.close()  # Each thread has its own connection.

    threads = [Thread(target=run, args=[action]) for action in actions]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return sorted(codes)


@pytest.mark.django_db(transaction=True)
def test_publishing_and_saving_at_the_same_moment():
    restaurant = Restaurant.objects.create(name='Momo House')
    user, floor = make_user('manager', restaurant), make_floor(restaurant)
    save(client_for(user), floor, layout(tables=[table_data()]))

    # This save removes the only table, so only one of the two can work.
    codes = at_the_same_moment(
        lambda: publish(client_for(user)),
        lambda: put(client_for(user), floor, layout(2)),
    )

    assert codes == [200, 409]
    restaurant.refresh_from_db()
    published = restaurant.layout_status == 'published'
    assert Table.objects.exists() == published


@pytest.mark.django_db(transaction=True)
def test_a_waiting_save_sees_that_the_layout_was_published():
    restaurant = Restaurant.objects.create(name='Momo House')
    user, floor = make_user('manager', restaurant), make_floor(restaurant)
    codes = []

    def save_layout():
        try:
            codes.append(put(client_for(user), floor, layout()).status_code)
        finally:
            connection.close()

    # Hold the lock, so the save passes the first check and then waits.
    with transaction.atomic():
        services.lock_restaurant(restaurant)
        thread = Thread(target=save_layout)
        thread.start()
        thread.join(timeout=1)
        assert thread.is_alive()
        Restaurant.objects.update(layout_published_at=timezone.now())
    thread.join(timeout=30)

    assert codes == [409]


@pytest.mark.django_db(transaction=True)
def test_changing_the_restaurant_cannot_undo_publishing():
    restaurant = Restaurant.objects.create(name='Momo House')
    user = make_user('manager', restaurant)
    codes = []

    def rename():
        try:
            response = client_for(user).patch(RESTAURANT, {'name': 'New'})
            codes.append(response.status_code)
        finally:
            connection.close()

    with transaction.atomic():
        services.lock_restaurant(restaurant)
        thread = Thread(target=rename)
        thread.start()
        thread.join(timeout=1)
        assert thread.is_alive()
        Restaurant.objects.update(layout_published_at=timezone.now())
    thread.join(timeout=30)

    assert codes == [200]
    restaurant.refresh_from_db()
    assert restaurant.name == 'New'
    assert restaurant.layout_status == 'published'


# What the public sees


def test_public_sees_floors_only_when_both_are_published(
    api, restaurant, floor
):
    second = make_floor(restaurant, 2)
    save(api, floor, layout(1, [zone_data()], [table_data(1)]))
    save(api, second, layout(1, tables=[table_data(2)]))
    add_photo(api, Table.objects.get(number=1).pk)
    client = APIClient()
    assert client.get(public_url(restaurant)).status_code == 404  # A draft.
    publish(api)
    # An old token must not block a public page.
    client.credentials(HTTP_AUTHORIZATION='Bearer old')

    response = client.get(public_url(restaurant))
    assert response.status_code == 200
    expected = [api.get(layout_url(f)).json() for f in (floor, second)]
    for row in expected:
        del row['layout_status']  # Only managers need it.
    assert response.json() == expected
    assert len(expected[0]['tables'][0]['photos']) == 1

    restaurant.is_published = False
    restaurant.save()
    assert client.get(public_url(restaurant)).status_code == 404
    assert client.get('/api/v1/restaurants/nothing/floors/').status_code == 404


# Admin and README


@pytest.mark.parametrize('model', [Floor, Zone, Table, FloorItem])
def test_admin_can_look_but_not_edit(client, api, floor, model):
    save(api, floor, layout(1, [zone_data()], [table_data()], [item_data()]))
    admin = get_user_model().objects.create_superuser(
        email='admin@example.com', password='x', full_name='Admin'
    )
    client.force_login(admin)
    name = f'admin:layouts_{model._meta.model_name}'
    change = reverse(f'{name}_change', args=[model.objects.get().pk])

    assert client.get(reverse(f'{name}_changelist')).status_code == 200
    assert client.get(change).status_code == 200
    assert client.post(change, {}).status_code == 403
    assert client.get(reverse(f'{name}_add')).status_code == 403


def make_admin():
    return get_user_model().objects.create_superuser(
        email='admin@example.com', password='x', full_name='Admin'
    )


@pytest.mark.parametrize('model', [Floor, Zone, Table, FloorItem, Restaurant])
def test_admin_can_delete_drafts_but_not_published_layouts(
    client, api, floor, model
):
    save(api, floor, layout(1, [zone_data()], [table_data()], [item_data()]))
    client.force_login(make_admin())
    name = f'admin:{model._meta.app_label}_{model._meta.model_name}'
    row = model.objects.get()
    delete_page = reverse(f'{name}_delete', args=[row.pk])
    list_page = reverse(f'{name}_changelist')
    bulk = {
        'action': 'delete_selected', '_selected_action': [row.pk], 'post': 'yes'
    }

    publish(api)
    assert client.post(delete_page, {'post': 'yes'}).status_code == 403
    client.post(list_page, bulk)
    assert model.objects.filter(pk=row.pk).exists()

    Restaurant.objects.update(layout_published_at=None)
    assert client.post(delete_page, {'post': 'yes'}).status_code == 302
    assert not model.objects.filter(pk=row.pk).exists()


def test_admin_can_delete_photos_after_publishing(client, api, table):
    photo = add_photo(api, table).json()['id']
    publish(api)
    client.force_login(make_admin())

    url = reverse('admin:layouts_tablephoto_delete', args=[photo])
    assert client.post(url, {'post': 'yes'}).status_code == 302
    assert not TablePhoto.objects.exists()


def test_admin_edit_with_old_data_cannot_undo_publishing(restaurant):
    opened_earlier = Restaurant.objects.get()
    Restaurant.objects.update(layout_published_at=timezone.now())

    opened_earlier.name = 'New'
    form = SimpleNamespace(changed_data=['name'])
    site.get_model_admin(Restaurant).save_model(
        None, opened_earlier, form, change=True
    )

    restaurant.refresh_from_db()
    assert restaurant.name == 'New'
    assert restaurant.layout_status == 'published'


@pytest.mark.django_db(transaction=True)
def test_migration_keeps_old_seats_as_max_guests():
    old = [('layouts', '0001_initial'), ('restaurants', '0001_initial')]
    newest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        MigrationExecutor(connection).migrate(old)
        apps = MigrationExecutor(connection).loader.project_state(old).apps
        restaurant = apps.get_model('restaurants', 'Restaurant').objects.create(
            name='Old Place', slug='old-place'
        )
        floor = apps.get_model('layouts', 'Floor').objects.create(
            restaurant=restaurant, name='A', position=1, width=10, height=10
        )
        apps.get_model('layouts', 'Table').objects.create(
            floor=floor, restaurant=restaurant, number=1, shape='round',
            seats=7, x=0, y=0, width=1, height=1,
        )
    finally:
        MigrationExecutor(connection).migrate(newest)

    table = Table.objects.get()
    assert (table.min_guests, table.max_guests) == (1, 7)


def test_the_readme_example_works(api, restaurant):
    # The example must fit on a floor with the default size.
    floor = Floor.objects.create(restaurant=restaurant, name='A', position=1)
    readme = Path(__file__).parent.parent / 'README.md'
    example = re.search(
        r'### Example layout\n.*?```json\n(.*?)```',
        readme.read_text('utf-8'),
        re.S,
    )

    saved = save(api, floor, json.loads(example[1]))

    assert saved['tables'][0]['zone'] == saved['zones'][0]['id']
