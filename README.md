# Restaurant Reservation Backend

Backend API for the Restaurant Table Reservation Platform, a capstone project
that serves many restaurants.

- **Managers** draw floor plans for their restaurant (up to 3 floors).
- **Guests** book an exact table on a live floor plan.
- **Staff** manage service.

Each user has one role: guest, manager or staff. Each manager has one
restaurant. The React frontend lives in a separate repository.

> Built so far: user accounts, login, restaurant profiles and staff accounts.
> Floor plans and bookings are the goal and are not built yet.

**Stack:** Django 6.1, Django REST Framework, JWT login (Simple JWT),
PostgreSQL, Pillow (checks uploaded pictures), pytest

## Setup on Windows (PowerShell)

You need Python 3.12 or newer, Git, and a running PostgreSQL server.

1. Clone the project and open its folder:

   ```powershell
   git clone https://github.com/Avinto-Foundation/restaurant-reservation-backend.git
   cd restaurant-reservation-backend
   ```

2. Create and activate a virtual environment:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

   If PowerShell blocks the script, run
   `Set-ExecutionPolicy -Scope Process RemoteSigned` and activate again.

3. Install the packages:

   ```powershell
   pip install -r requirements.txt
   ```

4. Create an empty PostgreSQL database and a user that can access it, using
   pgAdmin or `psql`. To run the tests, this user also needs the
   **Create databases** permission, because pytest makes a temporary database.

5. Create your own `.env` file:

   ```powershell
   Copy-Item .env.example .env
   python -c "import secrets; print(secrets.token_urlsafe(50))"
   ```

   Open `.env`, paste the generated key after `SECRET_KEY=`, and fill in your
   `DB_*` values. Never commit `.env`.

   If your `.env` is from an earlier version, add the `CORS_ALLOWED_ORIGINS`
   line from `.env.example`.

6. Check the setup and create the database tables:

   ```powershell
   python manage.py check
   python manage.py migrate
   ```

   If `migrate` stops with `InconsistentMigrationHistory`, your database was
   migrated before the custom user model existed. If it holds nothing you
   need, create a new empty database, update `DB_NAME`, and migrate again.

7. Create an admin account for http://127.0.0.1:8000/admin/:

   ```powershell
   python manage.py createsuperuser
   ```

## Run the server

```powershell
python manage.py runserver
```

The API is at http://127.0.0.1:8000/api/v1/ and the admin site is at
http://127.0.0.1:8000/admin/.

## Login endpoints

All paths start with `/api/v1/auth/`. Send and receive JSON.

| Method and path | Send | Returns | Login needed |
| --- | --- | --- | --- |
| `POST register/` | `email`, `full_name`, `password`, optional `phone` and `role` | The new user (201) | No |
| `POST login/` | `email`, `password` | `access` and `refresh` tokens | No |
| `POST refresh/` | `refresh` | A new `access` token | No |
| `GET me/` | Nothing | The logged-in user | Yes |

- `role` can be `guest` (the default) or `manager`. Nobody can register as staff
  or admin.
- Email letter case does not matter: `A@x.com` and `a@x.com` are one account.
- For endpoints that need login, send the header
  `Authorization: Bearer <access token>`.
- An access token lasts 30 minutes and a refresh token lasts 7 days.
- Every new endpoint needs login unless its view allows otherwise.

## Restaurant endpoints

All paths start with `/api/v1/`.

| Method and path | What it does | Who |
| --- | --- | --- |
| `GET manage/restaurant/` | Show your restaurant | Manager |
| `POST manage/restaurant/` | Create your restaurant, once only | Manager |
| `PATCH manage/restaurant/` | Change some fields | Manager |
| `POST manage/restaurant/images/` | Add a picture: `image`, optional `order` | Manager |
| `DELETE manage/restaurant/images/{id}/` | Delete a picture | Manager |
| `GET manage/staff/` | List active staff | Manager |
| `POST manage/staff/` | Add staff: `email`, `full_name`, `password` | Manager |
| `DELETE manage/staff/{id}/` | Remove staff; `id` is the user's id | Manager |
| `GET restaurants/` | List published restaurants, 20 per page (`?page=2`) | Everyone |
| `GET restaurants/{slug}/` | Show one published restaurant | Everyone |

Restaurant fields: only `name` is required.

| Field | Default | Notes |
| --- | --- | --- |
| `name` | | The `slug` is made from the first name and never changes |
| `description` | Empty | |
| `logo` | Empty | A picture |
| `primary_color`, `secondary_color` | `#1A2B3C`, `#FFFFFF` | Hex colours |
| `timezone` | `Asia/Kathmandu` | |
| `booking_minutes` | `120` | Length of one booking |
| `default_deposit` | `0.00` | |
| `is_published` | `false` | Hidden from the public until `true` |

- The API finds the restaurant from the logged-in user. An id from another
  restaurant gives 404.
- A second `POST manage/restaurant/` gives 409.
- Send pictures as `multipart/form-data`. They must be JPG, PNG or WebP and
  5 MB or smaller. The server gives each file a new random name.
- Removing staff turns the account off instead of deleting it. Login and old
  tokens stop working at once, and the email stays in use.
- Uploaded files go in the `media/` folder. Django shows them only when
  `DEBUG=True`; a live server must serve that folder itself.

## Run the tests

```powershell
pytest
```

## Environment variables

| Name | Purpose | Required |
| --- | --- | --- |
| `SECRET_KEY` | Signs sessions and tokens; keep it private | Yes |
| `DEBUG` | Shows detailed errors; use only in development | No (default `False`) |
| `ALLOWED_HOSTS` | Host names the site may use, separated by commas | When `DEBUG` is `False` |
| `CORS_ALLOWED_ORIGINS` | Frontend addresses that may call the API, separated by commas | For the frontend |
| `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT` | PostgreSQL connection | Yes |
