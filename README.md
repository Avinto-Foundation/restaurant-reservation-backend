# Restaurant Reservation Backend

Backend API for the Restaurant Table Reservation Platform, a capstone project
that serves many restaurants.

- **Managers** draw floor plans for their restaurant (up to 3 floors).
- **Guests** book an exact table on a live floor plan.
- **Staff** manage service.

Each manager has one restaurant. A user with no restaurant membership is a
guest. The React frontend lives in a separate repository.

> The project is at the setup stage. The features above are the goal and are
> not built yet.

**Stack:** Django 6.1, Django REST Framework, PostgreSQL, pytest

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
   pgAdmin or `psql`.

5. Create your own `.env` file:

   ```powershell
   Copy-Item .env.example .env
   python -c "import secrets; print(secrets.token_urlsafe(50))"
   ```

   Open `.env`, paste the generated key after `SECRET_KEY=`, and fill in your
   `DB_*` values. Never commit `.env`.

6. Check the setup:

   ```powershell
   python manage.py check
   ```

> **Do not run `python manage.py migrate` yet.** The custom user model must be
> added first, because changing the user model after migrating is difficult.

## Run the server

```powershell
python manage.py runserver
```

Open http://127.0.0.1:8000/. Until the first migration, Django warns about
unapplied migrations on a new database, and the admin site will not work.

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
| `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT` | PostgreSQL connection | Yes |
