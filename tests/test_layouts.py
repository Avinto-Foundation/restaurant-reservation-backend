import json
import re
from pathlib import Path
from threading import Barrier, Thread
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.urls import reverse
from rest_framework.test import APIClient

from layouts import services
from layouts.models import Floor, FloorItem, Table, Zone
from restaurants.models import Membership, Restaurant

pytestmark = pytest.mark.django_db

FLOORS = '/api/v1/manage/floors/'


def floor_url(floor):
    return f'{FLOORS}{floor.pk}/'


def layout_url(floor):
    return f'{FLOORS}{floor.pk}/layout/'


def duplicate_url(floor):
    return f'{FLOORS}{floor.pk}/duplicate/'


def public_url(restaurant):
    return f'/api/v1/restaurants/{restaurant.slug}/floors/'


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


# What the frontend sends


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


def test_floors_fill_the_free_positions_up_to_three(api, restaurant):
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
    }
    assert api.post(FLOORS, data).json()['position'] == 1
    assert api.post(FLOORS, data).json()['position'] == 3
    assert api.post(FLOORS, data).status_code == 409
    assert [row['position'] for row in api.get(FLOORS).json()] == [1, 2, 3]


@pytest.mark.parametrize(
    'field, value',
    [
        ('name', ''),
        ('position', 0),
        ('position', 4),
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


@pytest.mark.parametrize('position', [0, 1, 4])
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
        7, seats=6, rotation=45, is_premium=True, deposit='500.00'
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
        'tables': [{**table, 'zone': zone['id']}],
        'items': [item],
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
    assert saved['seats'] == 4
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
    'seats 0': layout(2, tables=[table_data(seats=0)]),
    'seats 21': layout(2, tables=[table_data(seats=21)]),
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
        table_data(3, seats=8, deposit='250.00', is_premium=True),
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


def test_duplicate_is_refused_when_there_are_three_floors(api, restaurant, floor):
    make_floor(restaurant, 2)
    make_floor(restaurant, 3)

    assert api.post(duplicate_url(floor)).status_code == 409
    assert Floor.objects.count() == 3


def test_duplicate_is_refused_when_numbers_run_out(api, floor):
    save(api, floor, layout(tables=[table_data(9999)]))

    assert api.post(duplicate_url(floor)).status_code == 409
    assert Floor.objects.count() == 1


# What the public sees


def test_public_sees_floors_of_published_restaurants_only(
    api, restaurant, floor
):
    second = make_floor(restaurant, 2)
    saved = save(api, floor, layout(1, [zone_data()], [table_data()]))
    client = APIClient()
    # An old token must not block a public page.
    client.credentials(HTTP_AUTHORIZATION='Bearer old')

    response = client.get(public_url(restaurant))
    assert response.status_code == 200
    assert response.json() == [saved, api.get(layout_url(second)).json()]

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


def test_the_readme_example_works(api, floor):
    readme = Path(__file__).parent.parent / 'README.md'
    example = re.search(r'```json\n(.*?)```', readme.read_text('utf-8'), re.S)

    saved = save(api, floor, json.loads(example[1]))

    assert saved['tables'][0]['zone'] == saved['zones'][0]['id']
