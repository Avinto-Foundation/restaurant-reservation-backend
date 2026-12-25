import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.urls import reverse
from rest_framework.test import APIClient

pytestmark = pytest.mark.django_db

User = get_user_model()

REGISTER = '/api/v1/auth/register/'
LOGIN = '/api/v1/auth/login/'
REFRESH = '/api/v1/auth/refresh/'
ME = '/api/v1/auth/me/'

PASSWORD = 'Momo-Thakali-2027'


@pytest.fixture
def api():
    return APIClient()


@pytest.fixture
def user():
    return User.objects.create_user(
        email='guest@example.com', password=PASSWORD, full_name='Test Guest'
    )


def register_data(**changes):
    return {
        'email': 'new@example.com',
        'full_name': 'New Person',
        'phone': '+977 9812345678',
        'role': 'guest',
        'password': PASSWORD,
        **changes,
    }


def login(api, email='guest@example.com', password=PASSWORD):
    return api.post(LOGIN, {'email': email, 'password': password})


# Register


@pytest.mark.parametrize('role', ['guest', 'manager'])
def test_register(api, role):
    response = api.post(REGISTER, register_data(role=role))

    assert response.status_code == 201
    user = User.objects.get(email='new@example.com')
    assert response.json() == {
        'id': user.id,
        'email': 'new@example.com',
        'full_name': 'New Person',
        'phone': '+977 9812345678',
        'role': role,
    }
    assert user.role == role
    assert user.password != PASSWORD  # Stored as a hash.
    assert user.check_password(PASSWORD)


def test_register_without_role_creates_a_guest(api):
    data = register_data()
    del data['role']

    assert api.post(REGISTER, data).json()['role'] == 'guest'


@pytest.mark.parametrize('role', ['staff', 'admin'])
def test_register_rejects_other_roles(api, role):
    response = api.post(REGISTER, register_data(role=role))

    assert response.status_code == 400
    assert 'role' in response.json()
    assert not User.objects.exists()


def test_register_cannot_grant_admin_access(api):
    response = api.post(
        REGISTER, register_data(is_staff=True, is_superuser=True)
    )

    assert response.status_code == 201
    user = User.objects.get()
    assert user.is_staff is False
    assert user.is_superuser is False


def test_register_rejects_same_email_in_different_case(api, user):
    response = api.post(REGISTER, register_data(email='GUEST@Example.com'))

    assert response.status_code == 400
    assert 'email' in response.json()
    assert User.objects.count() == 1


@pytest.mark.parametrize(
    'password',
    ['abc', 'password123', '8203746519', 'newperson'],
    ids=['short', 'common', 'only-numbers', 'like-the-name'],
)
def test_register_rejects_weak_password(api, password):
    response = api.post(REGISTER, register_data(password=password))

    assert response.status_code == 400
    assert 'password' in response.json()
    assert not User.objects.exists()


def test_database_refuses_uppercase_email():
    """bulk_create skips save(), so this checks the database rule itself."""
    with pytest.raises(IntegrityError):
        User.objects.bulk_create([User(email='BIG@example.com', full_name='B')])


# Login and refresh


@pytest.mark.parametrize('email', ['guest@example.com', 'Guest@EXAMPLE.com'])
def test_login(api, user, email):
    response = login(api, email=email)

    assert response.status_code == 200
    assert set(response.json()) == {'access', 'refresh'}


def test_login_with_wrong_password(api, user):
    response = login(api, password='not-the-password')

    assert response.status_code == 401
    assert 'access' not in response.json()


def test_login_with_inactive_user(api, user):
    user.is_active = False
    user.save()

    assert login(api).status_code == 401


def test_refresh_gives_a_working_access_token(api, user):
    refresh = login(api).json()['refresh']

    response = api.post(REFRESH, {'refresh': refresh})

    assert response.status_code == 200
    api.credentials(HTTP_AUTHORIZATION=f"Bearer {response.json()['access']}")
    assert api.get(ME).status_code == 200


def test_refresh_with_bad_token(api):
    assert api.post(REFRESH, {'refresh': 'not-a-token'}).status_code == 401


def test_refresh_after_user_is_deleted(api, user):
    refresh = login(api).json()['refresh']
    user.delete()

    assert api.post(REFRESH, {'refresh': refresh}).status_code == 401


# Me


def test_me_with_token(api, user):
    api.credentials(HTTP_AUTHORIZATION=f"Bearer {login(api).json()['access']}")

    response = api.get(ME)

    assert response.status_code == 200
    assert response.json() == {
        'id': user.id,
        'email': 'guest@example.com',
        'full_name': 'Test Guest',
        'phone': '',
        'role': 'guest',
    }


def test_me_without_token(api):
    assert api.get(ME).status_code == 401


# Frontend access (CORS)


@pytest.mark.parametrize(
    'origin, allowed',
    [('http://localhost:5173', True), ('http://evil.example', False)],
)
def test_only_the_frontend_origin_is_allowed(api, settings, origin, allowed):
    settings.CORS_ALLOWED_ORIGINS = ['http://localhost:5173']

    response = api.options(
        LOGIN,
        HTTP_ORIGIN=origin,
        HTTP_ACCESS_CONTROL_REQUEST_METHOD='POST',
    )

    assert ('access-control-allow-origin' in response.headers) is allowed


# Django admin


def test_admin_add_and_edit_user(client):
    admin = User.objects.create_superuser(
        email='admin@example.com', password=PASSWORD, full_name='Admin'
    )
    client.force_login(admin)
    add_url = reverse('admin:accounts_user_add')
    new_user = {
        'email': 'Waiter@Example.com',
        'full_name': 'Waiter',
        'phone': '',
        'role': 'staff',
        'usable_password': 'true',
        'password1': PASSWORD,
        'password2': PASSWORD,
    }

    assert client.get(reverse('admin:accounts_user_changelist')).status_code == 200
    assert client.get(add_url).status_code == 200
    assert client.post(add_url, new_user).status_code == 302

    waiter = User.objects.get(email='waiter@example.com')
    assert waiter.role == 'staff'
    assert waiter.check_password(PASSWORD)

    # The same email in another letter case shows a form error, not a crash.
    response = client.post(add_url, {**new_user, 'email': 'WAITER@example.com'})
    assert response.status_code == 200
    assert 'email' in response.context['adminform'].form.errors

    edit_url = reverse('admin:accounts_user_change', args=[waiter.id])
    assert client.get(edit_url).status_code == 200
    response = client.post(
        edit_url,
        {
            'email': 'waiter@example.com',
            'full_name': 'Head Waiter',
            'phone': '',
            'role': 'staff',
            'is_active': 'on',
        },
    )
    assert response.status_code == 302
    waiter.refresh_from_db()
    assert waiter.full_name == 'Head Waiter'
    assert waiter.check_password(PASSWORD)  # Editing keeps the password.
