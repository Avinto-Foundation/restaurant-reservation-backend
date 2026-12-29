from io import BytesIO
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from restaurants.models import Membership, Restaurant, RestaurantImage

pytestmark = pytest.mark.django_db

User = get_user_model()

RESTAURANT = '/api/v1/manage/restaurant/'
IMAGES = '/api/v1/manage/restaurant/images/'
STAFF = '/api/v1/manage/staff/'
TEAM = '/api/v1/manage/team/'
PUBLIC = '/api/v1/restaurants/'
LOGIN = '/api/v1/auth/login/'
REFRESH = '/api/v1/auth/refresh/'

PASSWORD = 'Momo-Thakali-2027'


@pytest.fixture(autouse=True)
def media_folder(settings, tmp_path):
    """Save test uploads in a temporary folder, not in the real one."""
    settings.MEDIA_ROOT = tmp_path
    return tmp_path


def make_user(email, role):
    return User.objects.create_user(
        email=email, password=PASSWORD, full_name='Test Person', role=role
    )


def make_member(email, role, restaurant):
    user = make_user(email, role)
    Membership.objects.create(user=user, restaurant=restaurant, role=role)
    return user


def client_for(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def picture(name='photo.png', image_format='PNG', size=(10, 10)):
    data = BytesIO()
    Image.new('RGB', size).save(data, image_format)
    return SimpleUploadedFile(name, data.getvalue())


def saved_files(folder):
    return [path for path in Path(folder).rglob('*') if path.is_file()]


def staff_data(**changes):
    return {
        'email': 'waiter@example.com',
        'full_name': 'New Waiter',
        'password': PASSWORD,
        **changes,
    }


@pytest.fixture
def restaurant():
    return Restaurant.objects.create(name='Momo House')


@pytest.fixture
def manager(restaurant):
    return make_member('manager@example.com', 'manager', restaurant)


@pytest.fixture
def staff(restaurant):
    return make_member('staff@example.com', 'staff', restaurant)


@pytest.fixture
def api(manager):
    """A client logged in as the manager of Momo House."""
    return client_for(manager)


@pytest.fixture
def other_restaurant():
    restaurant = Restaurant.objects.create(name='Other Place')
    make_member('other-manager@example.com', 'manager', restaurant)
    return restaurant


@pytest.fixture
def other_staff(other_restaurant):
    return make_member('other-staff@example.com', 'staff', other_restaurant)


# Who may use the manager endpoints


MANAGER_ENDPOINTS = [
    ('get', RESTAURANT),
    ('post', RESTAURANT),
    ('patch', RESTAURANT),
    ('post', IMAGES),
    ('delete', f'{IMAGES}1/'),
    ('get', STAFF),
    ('post', STAFF),
    ('delete', f'{STAFF}1/'),
]


@pytest.mark.parametrize('method, url', MANAGER_ENDPOINTS)
def test_only_managers_can_manage(staff, method, url):
    guest = make_user('guest@example.com', 'guest')

    assert getattr(APIClient(), method)(url).status_code == 401
    assert getattr(client_for(guest), method)(url).status_code == 403
    assert getattr(client_for(staff), method)(url).status_code == 403


# Create, see and change a restaurant


def test_manager_creates_a_restaurant():
    user = make_user('new@example.com', 'manager')
    api = client_for(user)
    assert api.get(RESTAURANT).status_code == 404

    response = api.post(RESTAURANT, {'name': 'Momo House'}, format='json')

    assert response.status_code == 201
    restaurant = Restaurant.objects.get()
    assert response.json() == {
        'id': restaurant.id,
        'name': 'Momo House',
        'slug': 'momo-house',
        'description': '',
        'city': '',
        'address': '',
        'cuisine': '',
        'logo': None,
        'primary_color': '#1A2B3C',
        'secondary_color': '#FFFFFF',
        'timezone': 'Asia/Kathmandu',
        'booking_minutes': 120,
        'default_deposit': '0.00',
        'currency': 'NPR',
        'full_refund_hours': 24,
        'half_refund_hours': 4,
        'images': [],
        'is_published': False,
        'layout_status': 'draft',
        'layout_published_at': None,
        'layout_published_by': None,
    }
    assert user.membership.restaurant == restaurant
    assert user.membership.role == 'manager'
    assert api.get(RESTAURANT).status_code == 200


def test_second_restaurant_is_refused(api):
    response = api.post(RESTAURANT, {'name': 'Second Place'})

    assert response.status_code == 409
    assert Restaurant.objects.count() == 1


def test_no_restaurant_is_left_if_linking_the_manager_fails(monkeypatch):
    def fail(**kwargs):
        raise RuntimeError

    monkeypatch.setattr(Membership.objects, 'create', fail)
    api = client_for(make_user('new@example.com', 'manager'))

    with pytest.raises(RuntimeError):
        api.post(RESTAURANT, {'name': 'Half Made'})

    assert not Restaurant.objects.exists()


def test_slug_is_unique_and_never_changes(api, restaurant):
    assert Restaurant.objects.create(name='Momo House').slug == 'momo-house-2'
    assert Restaurant.objects.create(name='मोमो').slug  # Never empty.

    response = api.patch(RESTAURANT, {'name': 'New Name', 'slug': 'hacked'})

    assert response.status_code == 200
    assert response.json()['name'] == 'New Name'
    assert response.json()['slug'] == 'momo-house'


@pytest.mark.parametrize(
    'field, value',
    [
        ('primary_color', 'red'),
        ('primary_color', '1A2B3C'),
        ('primary_color', '#1A2B3'),
        ('secondary_color', '#GGGGGG'),
        ('timezone', 'Mars/Base'),
        ('booking_minutes', 0),
        ('default_deposit', '-1'),
    ],
)
def test_bad_values_are_refused(api, field, value):
    response = api.patch(RESTAURANT, {field: value})

    assert response.status_code == 400
    assert list(response.json()) == [field]


# Managers are kept apart


def test_manager_sees_and_changes_only_their_own_restaurant(
    api, restaurant, other_restaurant
):
    assert api.get(RESTAURANT).json()['id'] == restaurant.id

    # Naming the other restaurant in the request makes no difference.
    response = api.patch(
        f'{RESTAURANT}?id={other_restaurant.id}',
        {
            'id': other_restaurant.id,
            'restaurant': other_restaurant.id,
            'description': 'Changed',
        },
    )

    assert response.json()['id'] == restaurant.id
    other_restaurant.refresh_from_db()
    assert other_restaurant.description == ''


def test_manager_cannot_add_to_another_restaurant(
    api, restaurant, other_restaurant
):
    image = api.post(
        IMAGES, {'image': picture(), 'restaurant': other_restaurant.id}
    )
    waiter = api.post(STAFF, staff_data(restaurant=other_restaurant.id))

    assert image.status_code == waiter.status_code == 201
    assert not other_restaurant.images.exists()
    assert restaurant.images.count() == 1
    member = Membership.objects.get(user__email='waiter@example.com')
    assert member.restaurant == restaurant


def test_manager_cannot_delete_another_restaurants_image(api, other_restaurant):
    image = RestaurantImage.objects.create(
        restaurant=other_restaurant, image=picture()
    )

    assert api.delete(f'{IMAGES}{image.id}/').status_code == 404
    assert other_restaurant.images.count() == 1


# Pictures


@pytest.mark.parametrize(
    'name, image_format',
    [('a.jpg', 'JPEG'), ('a.JPEG', 'JPEG'), ('a.png', 'PNG'), ('a.webp', 'WEBP')],
)
def test_good_image_gets_a_random_name(api, media_folder, name, image_format):
    response = api.post(IMAGES, {'image': picture(name, image_format)})

    assert response.status_code == 201
    [file] = saved_files(media_folder)
    assert len(file.stem) == 32
    assert file.suffix == Path(name).suffix.lower()
    # The whole file was saved, not a part of it.
    assert file.read_bytes() == picture(name, image_format).read()


def bad_files():
    too_big = picture()
    too_big = SimpleUploadedFile('a.png', too_big.read() + b'0' * 5 * 1024 * 1024)
    return {
        'gif': picture('a.gif', 'GIF'),
        'program-renamed-to-png': SimpleUploadedFile('a.png', b'MZ not a picture'),
        'gif-renamed-to-png': picture('a.png', 'GIF'),
        'png-renamed-to-jpg': picture('a.jpg', 'PNG'),
        'png-renamed-to-html': picture('a.html', 'PNG'),
        'over-5-mb': too_big,
        'too-many-pixels': picture('a.png', 'PNG', (10_000, 5_001)),
    }


@pytest.mark.parametrize('case', bad_files())
def test_bad_files_are_refused(api, media_folder, case):
    gallery = api.post(IMAGES, {'image': bad_files()[case]})
    logo = api.patch(RESTAURANT, {'logo': bad_files()[case]})

    assert gallery.status_code == logo.status_code == 400
    assert list(gallery.json()) == ['image']
    assert list(logo.json()) == ['logo']
    assert saved_files(media_folder) == []


def test_new_image_goes_last_unless_order_is_sent(api):
    assert api.post(IMAGES, {'image': picture()}).json()['order'] == 0
    assert api.post(IMAGES, {'image': picture(), 'order': 5}).json()['order'] == 5
    assert api.post(IMAGES, {'image': picture()}).json()['order'] == 6


def test_old_files_are_deleted(
    api, media_folder, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        image_id = api.post(IMAGES, {'image': picture()}).json()['id']
        api.patch(RESTAURANT, {'logo': picture()})
    assert len(saved_files(media_folder)) == 2

    with django_capture_on_commit_callbacks(execute=True):
        assert api.delete(f'{IMAGES}{image_id}/').status_code == 204
        api.patch(RESTAURANT, {'logo': picture('new.webp', 'WEBP')})

    [logo] = saved_files(media_folder)
    assert logo.suffix == '.webp'


# Staff


def test_manager_creates_staff_who_can_log_in(api, restaurant):
    response = api.post(STAFF, staff_data(role='manager', is_staff=True))

    assert response.status_code == 201
    user = User.objects.get(email='waiter@example.com')
    assert response.json() == {
        'id': user.id,
        'email': 'waiter@example.com',
        'full_name': 'New Waiter',
        'phone': '',
        'role': 'staff',
    }
    assert user.role == user.membership.role == 'staff'
    assert user.membership.restaurant == restaurant
    assert user.is_staff is False
    login = {'email': 'waiter@example.com', 'password': PASSWORD}
    assert APIClient().post(LOGIN, login).status_code == 200


@pytest.mark.parametrize(
    'field, value', [('email', 'MANAGER@example.com'), ('password', '12345')]
)
def test_bad_staff_details_are_refused(api, field, value):
    response = api.post(STAFF, staff_data(**{field: value}))

    assert response.status_code == 400
    assert list(response.json()) == [field]
    assert User.objects.count() == 1


def test_staff_list_shows_only_own_active_staff(api, staff, other_staff):
    assert [person['id'] for person in api.get(STAFF).json()] == [staff.id]


def test_removed_staff_cannot_log_in_or_use_old_tokens(api, staff):
    login = {'email': staff.email, 'password': PASSWORD}
    tokens = APIClient().post(LOGIN, login).json()

    assert api.delete(f'{STAFF}{staff.id}/').status_code == 204

    staff.refresh_from_db()  # The account still exists.
    assert staff.is_active is False
    assert staff.membership.role == 'staff'
    assert api.get(STAFF).json() == []
    assert APIClient().post(LOGIN, login).status_code == 401
    refresh = APIClient().post(REFRESH, {'refresh': tokens['refresh']})
    assert refresh.status_code == 401
    old_client = APIClient()
    old_client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
    assert old_client.get('/api/v1/auth/me/').status_code == 401


def test_manager_cannot_remove_themselves(api, manager):
    assert api.delete(f'{STAFF}{manager.id}/').status_code == 404

    manager.refresh_from_db()
    assert manager.is_active is True


def test_manager_cannot_remove_another_restaurants_staff(api, other_staff):
    assert api.delete(f'{STAFF}{other_staff.id}/').status_code == 404

    other_staff.refresh_from_db()
    assert other_staff.is_active is True


# Membership rules


@pytest.mark.parametrize(
    'user_role, member_role',
    [('guest', 'manager'), ('guest', 'staff'), ('staff', 'manager'), ('manager', 'staff')],
)
def test_membership_role_must_match_user_role(restaurant, user_role, member_role):
    user = make_user('person@example.com', user_role)

    with pytest.raises(ValidationError):
        Membership.objects.create(
            user=user, restaurant=restaurant, role=member_role
        )

    assert not Membership.objects.exists()


def test_roles_cannot_be_changed_apart_later(staff):
    staff.role = 'manager'
    with pytest.raises(ValidationError):
        staff.save()

    membership = Membership.objects.get(user=staff)
    membership.role = 'manager'
    with pytest.raises(ValidationError):
        membership.save()

    staff.refresh_from_db()
    membership.refresh_from_db()
    assert staff.role == membership.role == 'staff'


# bulk_create skips save(), so the next two check the database rules themselves.


def test_database_allows_one_manager_per_restaurant(restaurant, manager):
    second = make_user('second@example.com', 'manager')

    with pytest.raises(IntegrityError, match='one_manager_per_restaurant'):
        Membership.objects.bulk_create(
            [Membership(user=second, restaurant=restaurant, role='manager')]
        )


def test_database_allows_one_membership_per_user(staff, other_restaurant):
    with pytest.raises(IntegrityError, match='user_id'):
        Membership.objects.bulk_create(
            [Membership(user=staff, restaurant=other_restaurant, role='staff')]
        )


# Public pages


def test_public_sees_only_published_restaurants(api, restaurant, other_restaurant):
    public = APIClient()
    assert public.get(PUBLIC).json()['results'] == []
    assert public.get(f'{PUBLIC}momo-house/').status_code == 404

    api.patch(RESTAURANT, {'is_published': True})

    page = public.get(PUBLIC).json()
    assert [item['slug'] for item in page['results']] == ['momo-house']
    response = public.get(f'{PUBLIC}momo-house/')
    assert response.status_code == 200
    assert not {'id', 'is_published', 'memberships'} & set(response.json())
    assert public.get(f'{PUBLIC}other-place/').status_code == 404


def test_public_list_has_pages():
    for number in range(21):
        Restaurant.objects.create(name=f'Cafe {number}', is_published=True)

    first = APIClient().get(PUBLIC).json()
    second = APIClient().get(PUBLIC, {'page': 2}).json()

    assert first['count'] == 21
    assert len(first['results']) == 20
    assert len(second['results']) == 1


# Django admin


def test_admin_pages(client, restaurant, staff):
    admin = User.objects.create_superuser(
        email='admin@example.com', password=PASSWORD, full_name='Admin'
    )
    client.force_login(admin)
    RestaurantImage.objects.create(restaurant=restaurant, image=picture())

    for model in ('restaurant', 'restaurantimage', 'membership'):
        for page in ('changelist', 'add'):
            url = reverse(f'admin:restaurants_{model}_{page}')
            assert client.get(url).status_code == 200
    url = reverse('admin:restaurants_restaurant_change', args=[restaurant.id])
    assert client.get(url).status_code == 200


def test_admin_shows_a_form_error_when_roles_differ(client, restaurant, staff):
    admin = User.objects.create_superuser(
        email='admin@example.com', password=PASSWORD, full_name='Admin'
    )
    client.force_login(admin)

    response = client.post(
        reverse('admin:restaurants_membership_add'),
        {'user': admin.id, 'restaurant': restaurant.id, 'role': 'manager'},
    )
    assert response.status_code == 200
    assert response.context['adminform'].form.errors

    response = client.post(
        reverse('admin:accounts_user_change', args=[staff.id]),
        {'email': staff.email, 'full_name': 'X', 'role': 'guest', 'is_active': 'on'},
    )
    assert response.status_code == 200
    assert 'role' in response.context['adminform'].form.errors

# Where the team works


@pytest.mark.parametrize('role', ['staff', 'manager'])
def test_the_team_sees_where_it_works(
    restaurant, other_restaurant, manager, staff, role
):
    restaurant.logo.save('logo.png', picture())
    answer = client_for({'staff': staff, 'manager': manager}[role]).get(TEAM)
    assert answer.status_code == 200
    # Exactly these: no list of staff and no personal details.
    assert answer.json() == {
        'name': 'Momo House',
        'slug': 'momo-house',
        'logo': f'http://testserver{restaurant.logo.url}',
        'timezone': 'Asia/Kathmandu',
        'currency': 'NPR',
        'turnover_minutes': 15,
        'is_published': False,
        'layout_status': 'draft',
        'role': role,
    }


def test_the_team_page_follows_the_restaurant(restaurant, staff):
    restaurant.is_published = True
    restaurant.layout_published_at = timezone.now()
    restaurant.turnover_minutes = 20
    restaurant.save()
    answer = client_for(staff).get(TEAM).json()
    assert answer['logo'] is None
    assert answer['is_published'] is True
    assert answer['layout_status'] == 'published'
    assert answer['turnover_minutes'] == 20


def test_everybody_sees_only_their_own_restaurant(staff, other_staff):
    url = f'{TEAM}?slug=momo-house'
    assert client_for(other_staff).get(url).json()['slug'] == 'other-place'


def test_who_cannot_see_the_team_page(restaurant):
    assert APIClient().get(TEAM).status_code == 401
    guest = make_user('guest@example.com', 'guest')
    assert client_for(guest).get(TEAM).status_code == 403
    for role in ('manager', 'staff'):
        user = make_user(f'no-restaurant-{role}@example.com', role)
        assert client_for(user).get(TEAM).status_code == 404


def test_removed_staff_lose_the_team_page(api, staff):
    client = APIClient()
    login = {'email': staff.email, 'password': PASSWORD}
    token = client.post(LOGIN, login).data['access']
    client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
    assert client.get(TEAM).status_code == 200
    assert api.delete(f'{STAFF}{staff.pk}/').status_code == 204
    assert client.get(TEAM).status_code == 401


@pytest.mark.parametrize('method', ['post', 'put', 'patch', 'delete'])
def test_the_team_page_is_read_only(api, method):
    assert getattr(api, method)(TEAM, {'name': 'X'}).status_code == 405
