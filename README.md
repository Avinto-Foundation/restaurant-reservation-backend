# Restaurant Reservation Backend

Backend API for the Restaurant Table Reservation Platform, a capstone project
that serves many restaurants.

- **Managers** draw floor plans for their restaurant (1 to 5 floors).
- **Guests** book an exact table on a live floor plan.
- **Staff** manage service.

Each user has one role: guest, manager or staff. Each manager has one
restaurant. The React frontend lives in a separate repository.

> Built so far: user accounts, login, restaurant profiles, staff accounts, floor
> plans, availability, table holds, bookings, changing and cancelling, staff
> actions, emails, deposits with Stripe and eSewa, live table updates, and
> background jobs.
> Payments work in **test mode only**.

**Stack:** Django 6.1, Django REST Framework, JWT login (Simple JWT),
PostgreSQL, Redis (table holds, rate limits, cache, live updates, job queue),
Celery (emails and regular jobs), Django
Channels and uvicorn (WebSockets), Pillow (checks uploaded
pictures), Stripe, pytest

Why it is built this way: [docs/decisions.md](docs/decisions.md).

## Setup on Windows (PowerShell)

You need Python 3.12 or newer, Git, a running PostgreSQL server, and Docker
Desktop for Redis.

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

   `migrate` turns on the PostgreSQL extension `btree_gist`. The user needs the
   **CREATE** permission on the database for that. If `migrate` says
   `permission denied to create extension`, run
   `CREATE EXTENSION btree_gist;` once as the `postgres` user.

5. Create your own `.env` file:

   ```powershell
   Copy-Item .env.example .env
   python -c "import secrets; print(secrets.token_urlsafe(50))"
   ```

   Open `.env`, paste the generated key after `SECRET_KEY=`, and fill in your
   `DB_*` values. Never commit `.env`.

   If your `.env` is from an earlier version, add the `CORS_ALLOWED_ORIGINS`
   line from `.env.example`.

6. Start Docker Desktop, and then Redis:

   ```powershell
   docker compose up -d
   ```

   From now on Redis starts together with Docker Desktop. `docker compose stop`
   stops it. With `DEBUG=True` you need no `REDIS_URL` in `.env`.

7. Check the setup and create the database tables:

   ```powershell
   python manage.py check
   python manage.py migrate
   ```

   If `migrate` stops with `InconsistentMigrationHistory`, your database was
   migrated before the custom user model existed. If it holds nothing you
   need, create a new empty database, update `DB_NAME`, and migrate again.

8. Create an admin account for http://127.0.0.1:8000/admin/:

   ```powershell
   python manage.py createsuperuser
   ```

## Run the server

```powershell
python -m uvicorn config.asgi:application --host 127.0.0.1 --port 8000 --no-proxy-headers --ws-max-size 2048
```

- `--no-proxy-headers` is needed for the limits per IP address. Without it,
  uvicorn believes the `X-Forwarded-For` header of a local proxy, also when
  `NUM_PROXIES` is 0.
- `--ws-max-size` refuses big WebSocket messages early.
- With `DEBUG=True` it also serves the CSS of the admin site and the pictures.
- It does not restart when you change the code. `--reload` does that, but on
  Windows it then allows only about 500 connections. The same is true for
  `--workers`.

Emails, reminders, refunds and payment checks also need the
[worker and beat](#background-jobs).

`python manage.py runserver` still works and restarts by itself, but it has **no
live updates**.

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
| `GET manage/team/` | Show [where you work](#where-you-work) | Manager, staff |
| `GET restaurants/` | List and [search](#searching) published restaurants, 20 per page (`?page=2`) | Everyone |
| `GET restaurants/{slug}/` | Show one published restaurant | Everyone |
| `GET cities/` | List the cities of published restaurants, such as `["Kathmandu", "Pokhara"]` | Everyone |

Restaurant fields: only `name` is required.

| Field | Default | Notes |
| --- | --- | --- |
| `name` | | The `slug` is made from the first name and never changes |
| `description` | Empty | |
| `city`, `address`, `cuisine` | Empty | Short texts; `city` and `cuisine` are used by the search |
| `logo` | Empty | A picture |
| `primary_color`, `secondary_color` | `#1A2B3C`, `#FFFFFF` | Hex colours |
| `timezone` | `Asia/Kathmandu` | |
| `full_refund_hours`, `half_refund_hours` | `24`, `4` | Read-only here; see [Booking settings](#booking-settings) |
| `booking_minutes` | `120` | Length of one booking |
| `default_deposit` | `0.00` | |
| `currency` | `NPR` | Of the deposits: `NPR` or `USD`. A new value changes new bookings only |
| `is_published` | `false` | Hidden from the public until `true` |

The manager's answer also has `layout_status` (`draft` or `published`),
`layout_published_at` and `layout_published_by` (a name). They cannot be changed
here; see [Publishing the layout](#publishing-the-layout).

- The API finds the restaurant from the logged-in user. An id from another
  restaurant gives 404.
- A second `POST manage/restaurant/` gives 409.

### Where you work

`GET manage/team/` tells managers and staff which restaurant they work for. It is
read-only:

```json
{
  "name": "Lakeside Kitchen",
  "slug": "lakeside-kitchen",
  "logo": "http://127.0.0.1:8000/media/logos/3f2a9c.png",
  "timezone": "Asia/Kathmandu",
  "currency": "NPR",
  "turnover_minutes": 15,
  "is_published": true,
  "layout_status": "published",
  "role": "staff"
}
```

- `logo` is `null` without a picture. `layout_status` is `draft` or `published`, and
  `role` is `manager` or `staff`.
- No login, or a removed account, gives 401. A guest gives 403, and a manager or staff
  member without a restaurant 404.

### Searching

`GET restaurants/` accepts these filters. All are optional and they combine; an
empty value counts as not sent. Capital letters do not matter.

| Filter | Finds |
| --- | --- |
| `search` | A part of the name, cuisine or city |
| `city` | The whole name of the city |
| `date`, `time`, `party_size` | A free table, for example `?date=2027-03-01&time=19:30&party_size=2` |

- Send `date`, `time` and `party_size` together, otherwise you get 400. A past
  date or one more than 365 days ahead gives 400 too.
- They leave out restaurants without a published layout, and those without a free
  table for this party on that whole day.
- `requested_time_available` says whether the asked time itself is free.
- `available_times` has up to 3 free starting times of that date, the nearest to
  the asked time first. Each has `time`, `starts_at` and `ends_at` on the
  restaurant's clock. Times that have passed there are never offered.
- Without these three, both fields are `null` and restaurants with a draft layout
  are listed too.
- Send pictures as `multipart/form-data`. They must be JPG, PNG or WebP and
  5 MB or smaller. The server gives each file a new random name.
- Removing staff turns the account off instead of deleting it. Login and old
  tokens stop working at once, and the email stays in use.
- Uploaded files go in the `media/` folder. Django shows them only when
  `DEBUG=True`; a live server must serve that folder itself.

## Floor plan endpoints

All paths start with `/api/v1/`.

| Method and path | What it does | Who |
| --- | --- | --- |
| `GET manage/floors/` | List your floors | Manager |
| `POST manage/floors/` | Add a floor: `name`, optional `width`, `height`, `position` | Manager |
| `PATCH manage/floors/{id}/` | Change some of those fields | Manager |
| `DELETE manage/floors/{id}/` | Delete a floor and everything on it | Manager |
| `GET manage/floors/{id}/layout/` | Load a whole floor | Manager |
| `PUT manage/floors/{id}/layout/` | Save a whole floor | Manager |
| `POST manage/floors/{id}/duplicate/` | Copy a floor, with new ids and table numbers | Manager |
| `POST manage/layout/publish/` | Publish the layout, once only: `{"confirm": true}` | Manager |
| `POST manage/tables/{id}/photos/` | Add a table photo: `image` | Manager |
| `DELETE manage/tables/{id}/photos/{photo_id}/` | Delete a table photo | Manager |
| `GET restaurants/{slug}/floors/` | Show the floors, when the restaurant and its layout are both published | Everyone |

A restaurant can have 1 to 5 floors, in positions 1 to 5. Adding or copying a
sixth gives 409. A new floor is 14 x 13 metres unless you send a size.

### Publishing the layout

- A layout starts as a draft that only the manager can see. The public floors
  endpoint gives 404 until the restaurant (`is_published`) and the layout are
  both published.
- `confirm` must be the JSON value `true`, otherwise the API gives 400.
- Every floor needs at least one table, and there must be at least one floor,
  otherwise the API gives 409.
- **Publishing cannot be undone.** After it, every change to a floor or layout
  gives 409. Table photos can still be added and deleted.
- `layout_status` in the manager's restaurant, floor and layout answers is
  `draft` or `published`.

### Table photos

- A table can have 3 photos; a fourth gives 409. The rules for pictures are the
  same as for the restaurant's pictures.
- Save the table first, then use its `id` in the address.
- Each table in a layout answer has `photos`, a list of `id` and `image`. Photos
  sent in a layout are ignored, so saving a layout never changes them.
- Copying a floor does not copy its photos.

### Coordinates

- **`x` and `y` are the top-left corner of the object before rotation.** They
  are measured from the top-left corner of the floor; `y` grows downwards.
- **Objects rotate around their centre**, clockwise, by `rotation` degrees.
  Rotating an object does not change its `x` and `y`.
- The frontend must draw objects the same way. Some canvas libraries rotate
  around the top-left corner unless told otherwise.
- **All sizes and positions are in metres** and may be decimals, such as `1.2`.
  The frontend turns metres into pixels. Zones do not rotate.

### Example layout

Send this to `PUT manage/floors/{id}/layout/`:

```json
{
  "version": 1,
  "zones": [
    {
      "id": "0b9f3a52-6c1e-4f0a-9d57-2f1f6a3c8e01",
      "name": "River view",
      "kind": "riverside",
      "x": 0, "y": 0, "width": 6, "height": 5
    }
  ],
  "tables": [
    {
      "id": "5d2c7e14-98ab-4c3d-8e6f-7a1b2c3d4e02",
      "number": 1,
      "shape": "rectangle",
      "min_guests": 2,
      "max_guests": 6,
      "features": ["River view", "Quiet"],
      "is_joinable": false,
      "x": 1.5, "y": 1.2, "width": 1.8, "height": 0.9,
      "rotation": 45,
      "is_premium": true,
      "deposit": "500.00"
    }
  ],
  "items": [
    {
      "id": "c81e4b36-1f2d-4a5b-b3c4-9d8e7f6a5b03",
      "kind": "plant",
      "label": "Palm",
      "x": 7, "y": 0.5, "width": 0.5, "height": 0.5,
      "rotation": 0
    }
  ]
}
```

The answer is the full saved floor: `id`, `name`, `position`, `width`,
`height`, the new `version`, `layout_status`, and the three lists, where each
table also has its `zone` and `photos`. The editor can keep working from it without loading the floor again.

### Rules for saving

- **Send everything.** An object missing from the lists is deleted. An optional
  field you leave out goes back to its default. All three lists are required,
  even when empty.
- **All or nothing.** If anything is wrong, the API gives 400 and saves nothing.
- **Send the version you loaded.** Each save raises it by 1. If somebody else
  saved first, you get 409 and nothing changes: load the floor again.
- **Keep the ids.** New objects may use a UUID made by the frontend. Send the
  same id next time to change that object. An id from another floor gives 400.
- **Zones are automatic.** A table joins the smallest zone that contains its
  centre, or no zone (`null`). A `zone` in the request is ignored.
- Objects must stay inside the floor after rotation, with a tolerance of 0.01
  (1 cm) for rounding. Sizes must be more than 0, `rotation` 0 to 359.
- `min_guests` (default 1) and `max_guests` (default 4) are 1 to 20, and the
  minimum cannot be above the maximum. They replace `seats`: sending `seats`
  gives 400.
- `features` is a list of up to 8 texts of up to 30 letters each. `is_joinable`
  (default `false`) says that the table can be joined with another one.
- A floor can have 300 objects: zones, tables and items together.
- Table numbers are unique in the whole restaurant, not only on one floor. Two
  tables can swap numbers in one save.
- `deposit` can be `null`, which means the restaurant's `default_deposit`.

| Field | Allowed values |
| --- | --- |
| Zone `kind` | `indoor`, `balcony`, `riverside`, `oceanside`, `window`, `stage`, `terrace`, `bar`, `other` |
| Table `shape` | `round`, `square`, `rectangle` |
| Item `kind` | `chair`, `plant`, `window`, `washroom`, `counter`, `stage`, `wall`, `door`, `sofa`, `umbrella`, `entrance` |

In the admin site, floor plans can be viewed and deleted but not edited, because
an edit there would skip these checks. After the layout is published they cannot
be deleted there either, and neither can the restaurant. Photos still can.

## Booking settings

`GET` and `PUT` `/api/v1/manage/booking-settings/`, for the manager only.

```json
{
  "opening_hours": [
    {"weekday": 0, "opens_at": "11:00", "closes_at": "15:00"},
    {"weekday": 0, "opens_at": "18:00", "closes_at": "01:00"}
  ],
  "slot_minutes": 30,
  "dining_times": [{"min_guests": 1, "max_guests": 2, "minutes": 90}],
  "turnover_minutes": 15,
  "full_refund_hours": 24,
  "half_refund_hours": 4
}
```

- **Send everything.** `PUT` replaces both lists. New values change new bookings
  only.
- `weekday` is 0 for Monday to 6 for Sunday. A day can have several periods, but
  periods cannot overlap.
- A closing time that is not after the opening time is on the next day, so
  `18:00` to `01:00` closes after midnight. `00:00` to `00:00` is the whole day.
- Without opening hours, a restaurant has no slots.
- A party size without a dining time uses the restaurant's `booking_minutes`,
  which the answer also shows. Change it with `PATCH manage/restaurant/`.
- Refunds: full **above** `full_refund_hours`, half from there down to
  `half_refund_hours`, and nothing after. With 24 and 4, exactly 24 hours before
  and exactly 4 hours before both give half.
- Everyone can see both numbers in the public restaurant. A booking's answer has
  the ones it was made with.

## Booking endpoints

All paths start with `/api/v1/`. They give 404 unless the restaurant and its
layout are both published.

| Method and path | Send | Login needed |
| --- | --- | --- |
| `GET restaurants/{slug}/availability/` | `?date=2027-03-01&party_size=2`, optional `&time=19:00` | No |
| `POST restaurants/{slug}/holds/` | `table`, `date`, `time`, `party_size`, optional `hold_token` | No |
| `POST bookings/{reference}/extend/` | `hold_token` | No |
| `POST bookings/{reference}/release/` | `hold_token` | No |
| `POST bookings/{reference}/checkout/` | `hold_token`, `contact_name`, `contact_email`, `contact_phone`, optional `notes` | Yes |

### Availability

- `date` and `time` are in the restaurant's timezone and are the real calendar
  date: 00:30 after a Friday evening is on Saturday.
- `slots` lists the starting times that are not in the past, up to 365 days
  ahead. The meal must end before closing time; the turnover may run later.
- Each slot has `starts_at`, `ends_at` and `blocked_until`, which is `ends_at` plus the
  turnover (the cleaning time). Compare it with `until` in the
  [live messages](#what-the-server-sends): a table is busy for a slot when
  `from` < `blocked_until` and `until` > `starts_at`.
- `tables` is `null` until you send a `time`. Each table's `state` is
  `available`, `held`, `booked` or `unsuitable` (wrong party size). It never says
  who has the table. A time that is not a slot gives an empty list.

### Holds

- `table` is a table id, or `"any"` for the smallest suitable free table.
- A hold lasts 3 minutes and can be extended once by 3 minutes.
- **Keep the `hold_token` from the answer.** It is sent only this once and the
  server stores only a hash. A wrong token gives 404.
- One hold per guest per restaurant: a new hold releases the old one. A guest
  with a login is recognised by account. **Without a login, send the old
  `hold_token` with the new request**, otherwise the old hold just runs out. If
  the new hold fails, the old one stays.
- A taken table gives 409 with `code` `table_taken` and `alternatives`, up to
  three similar free tables.
- More than 10 tries in a minute give 429. They are counted per account, or per
  IP address without a login, and all server processes count together.
- Holds live in Redis, not in PostgreSQL. A day after a hold has ended, its
  reference gives 404.
- **Without Redis**, availability, the search with a date, new holds, `extend/`,
  `release/` and the first `checkout/` give 503 with `code` `holds_unavailable`.
  Everything else works.

### Checkout

- Without a deposit the booking becomes `confirmed`. With one it becomes
  `pending_payment` until 10 minutes after the hold was made.
- Sending the same checkout again returns the same booking and changes nothing.
- An expired hold gives 409 with `code` `hold_expired`.

PostgreSQL itself refuses two active bookings or blocks that overlap on one
table, with the turnover time included.

## Managing a booking

A guest can use their account or the secure link from an email. Both have the
same actions:

| Method and path | Send | What it does |
| --- | --- | --- |
| `GET my/bookings/` | | Your bookings, 20 per page. Account only |
| `GET {booking}/` | | Show the booking |
| `POST {booking}/change-preview/` | Any of `table`, `date`, `time`, `party_size` | Show the new place and the refund limit. Saves nothing |
| `POST {booking}/change/` | The same, plus `version` and `max_refund_percent` | Change it |
| `GET {booking}/cancel-preview/` | | Show the refund. Saves nothing |
| `POST {booking}/cancel/` | `version`, `refund_amount` | Cancel it |

`{booking}` is `my/bookings/{reference}` with a login, or
`booking-links/{token}` without one.

- **The link opens only its own booking.** The token is signed with `SECRET_KEY`;
  a changed one gives 404. It stops working 30 days after the visit. Emails link
  to `{FRONTEND_URL}/bookings/link/{token}`, a page of the frontend.
- **Send the `version` you loaded.** If somebody changed the booking since, you
  get 409 with `code` `stale` and the latest state in `booking`.
- **Show the preview first**, and send back its `max_refund_percent` or
  `refund_amount`. If it is not the same any more, you get 409 with `code`
  `refund_changed` and the new `preview`.
- **Moving never increases the refund.** Each change by the guest saves the refund
  percentage of that moment as the maximum. A later cancellation pays the lower
  of that and the normal rule. `refund_message` in the preview explains it.
- The deposit never changes. If the new place is not free, the booking stays
  exactly as it was and you get 409 with `code` `table_taken`.
- Only confirmed bookings can change, and only before they start. A booking keeps
  the refund hours that the restaurant had when it was made.

## Staff and manager actions

All paths start with `/api/v1/manage/`. Everybody sees only their own restaurant;
a booking of another one gives 404.

| Method and path | Send | What it does |
| --- | --- | --- |
| `GET bookings/` | Optional `?date=2027-03-01` | Bookings of that day, today by default |
| `GET floor-state/` | | Every table: `free`, `reserved_soon`, `seated` or `blocked` |
| `POST bookings/{reference}/seat/` | `version` | From 60 minutes before the start until the end |
| `POST bookings/{reference}/complete/` | `version` | The guests have left; the table is free |
| `POST bookings/{reference}/no-show/` | `version` | From 15 minutes after the start |
| `POST bookings/{reference}/cancel/` | `version`, `reason` | Always a full refund |
| `POST walk-ins/` | `table`, `party_size`, optional `minutes`, `contact_name`, `contact_phone`, `notes` | Seat people now |
| `GET blocks/` | Optional `?date=` | Blocks that start on that day |
| `POST blocks/` | `table`, `ends_at`, optional `starts_at` and `reason` | Block a table, from now by default |
| `POST blocks/{reference}/unblock/` | `version` | Free it again |

- `reserved_soon` means that a booking or hold starts within 60 minutes.
- When Redis is down, `floor-state/` cannot show holds. It then has the header
  `X-Holds-Unavailable: true`. Show a warning, because a free table may be held.
- Block times without an offset are on the restaurant's clock.
- A walk-in or block that would overlap a booking gives 409 with `taken_from`, the
  start of what is in the way. Send fewer `minutes` for a short walk-in.
- Allowed status changes are in `bookings/changes.py`. Any other gives 409 with
  `code` `invalid_status`.
- Every change is kept in **Booking events** in the admin site: who, what and
  when. Nobody can edit or delete them there.

## Live updates

An open map hears about every change over a WebSocket, usually in a fraction of a
second. It does not have to ask the API again.

| Address | Who | States |
| --- | --- | --- |
| `/ws/v1/restaurants/{slug}/live/` | Everyone | `held`, `booked` |
| `/ws/v1/manage/live/` | Managers and staff | `held`, `pending`, `confirmed`, `seated`, `blocked` |

### What the client sends

| Message | When |
| --- | --- |
| `{"type": "login", "token": "<access token>"}` | Team only, as the first message. **Never put the token in the address.** |
| `{"type": "watch", "date": "2027-03-01"}` | Within 5 seconds, and again to choose another day. Without `date` it is today |

### What the server sends

- `state`: every table of that day. It replaces everything the client had.

  ```json
  {
    "type": "state",
    "date": "2027-03-01",
    "timezone": "Asia/Kathmandu",
    "tables": [
      {
        "id": "5d2c7e14-98ab-4c3d-8e6f-7a1b2c3d4e02",
        "busy": [
          {
            "from": "2027-03-01T19:00:00+05:45",
            "until": "2027-03-01T21:15:00+05:45",
            "state": "held"
          }
        ]
      }
    ]
  }
  ```

- `tables`: the same without `timezone`, and only with the tables that changed.
  Each one has its **whole** `busy` list, so replace the list of that table. An
  empty list means that the table is free all day.
- `paused`: `{"type": "paused"}`. The server cannot see the holds now, so a held
  table could look free. Show a warning. A new `state` ends it.

### Using it

- A table is taken for a meal when `from` is before the end of that meal, turnover
  included, and `until` is after its start. Two bookings may touch.
- The list goes on until 16:00 of the next day, because a late meal ends there.
- `until` includes the turnover. A block counts as `booked` for guests.
- No message says who has a table, and none has a reference. The team loads
  details from `floor-state/`.
- The wrong party size is not in the messages. Compare `min_guests` and
  `max_guests` as before.
- When a hold runs out, the server sends the free table by itself.
- Making a hold still checks everything again. The map is only a picture.

### When the connection is lost

Connect again and send `watch`. The first answer is a full `state`, so nothing is
missed. Wait a little longer after each failure, partly random, so that not
everybody comes back at once. Until then, ask the availability API every 15
seconds.

```js
let tries = 0
let socket

function openMap(slug, date, onMessage) {
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws'
  const url = `${scheme}://${location.host}/ws/v1/restaurants/${slug}/live/`
  socket = new WebSocket(url)
  socket.onopen = () => socket.send(JSON.stringify({ type: 'watch', date }))
  socket.onmessage = (event) => {
    tries = 0
    onMessage(JSON.parse(event.data))
  }
  socket.onclose = ({ code }) => {
    if ([4400, 4401, 4403, 4404, 4413].includes(code)) return // Do not repeat.
    const seconds = Math.min(30, 2 ** tries++) * (0.5 + Math.random() / 2)
    setTimeout(() => openMap(slug, date, onMessage), seconds * 1000)
  }
}
```

| Code of the close | Meaning |
| --- | --- |
| 4400 | A wrong message |
| 4401 | No valid login, or the token has ended. Get a new token, then connect again |
| 4403 | This account does not work here, or not any more |
| 4404 | No such public restaurant |
| 4408 | No `watch` within 5 seconds |
| 4413, 1009 | A message over 2 KB |
| 4429 | More than 30 messages in a minute |
| 1013 | The browser was too slow. Connect again |
| 1012 | The server restarts. Connect again |

A connection from a website that is not in `CORS_ALLOWED_ORIGINS`, or above the
limits, is refused before it opens. The browser then shows only code 1006.

### Behind a proxy, such as a demo link

Example: a tunnel gives you an `https` address, sends visitors to `vite preview` on
port 4173, and Vite passes the API on to port 8000.

1. **`CORS_ALLOWED_ORIGINS`** needs the address that visitors see in the browser,
   not the one of the proxy, exactly as shown and without a slash at the end:

   ```
   CORS_ALLOWED_ORIGINS=http://localhost:5173,http://localhost:4173,https://your-demo-address
   ```

   `http://127.0.0.1:4173` is another origin than `http://localhost:4173`. If the
   tunnel gives you a new address, change this line and restart the server.

2. **Vite** must pass on `/ws` with `ws: true`. `vite preview` uses the rules of
   `server.proxy` unless it has its own:

   ```js
   server: {
     proxy: {
       '/api': 'http://127.0.0.1:8000',
       '/media': 'http://127.0.0.1:8000',
       '/ws': { target: 'http://127.0.0.1:8000', ws: true },
     },
   },
   preview: { allowedHosts: ['your-demo-address'] }, // Without https://
   ```

   - **Do not set `rewriteWsOrigin`.** It replaces the `Origin` header, and the
     check of allowed websites would then be useless.
   - Leave `X-Forwarded-For` as it is.

3. **`NUM_PROXIES=1`**. All visitors reach Django from the same address, so with 0
   they share one limit: 50 maps and 10 holds a minute for everybody together. With
   1, the last address in `X-Forwarded-For` counts, which the tunnel has added.
   - If you set `xfwd: true` in Vite's proxy, Vite adds one more address. Then it
     is `NUM_PROXIES=2`.
   - This only works when your tunnel sends `X-Forwarded-For`. Cloudflare Tunnel
     and ngrok do.
   - Ports 4173 and 8000 must then be closed to other computers. Somebody who
     reaches them without the tunnel could invent an address.

## Payments

**Test mode only.** The server does not start with a live Stripe key or with an
eSewa status address outside the known sandbox hosts. Guests pay on Stripe's or
eSewa's own page, so card numbers never reach this server.

| Method and path | Send | Who |
| --- | --- | --- |
| `GET my/bookings/{reference}/payment-options/` | | The guest |
| `POST my/bookings/{reference}/payments/` | `provider` (`esewa` or `stripe`), optional `new_attempt` | The guest |
| `POST payments/{payment}/return/` | `data`, only when eSewa added it to the address | Everyone with the address |
| `POST payments/webhooks/stripe/` | Stripe's signed event | Stripe |
| `GET payment-offers/{token}/` | | The link in the email |
| `POST payment-offers/{token}/accept/` | `table` | The link in the email |
| `POST payment-offers/{token}/decline/` | | The link in the email |
| `GET manage/payments/` | Optional `?status=needs_review`, `?refund_status=manual_needed` | Manager, staff |
| `POST manage/payments/{payment}/check/` | | Manager |
| `POST manage/bookings/{reference}/refund/` | `version`, `amount`, `reason` | Manager, staff |
| `POST manage/refunds/{refund}/complete/` | | Manager |

### Paying

1. After the checkout, ask for the payment options. They list the providers that
   have keys and accept the booking's currency: Stripe for NPR and USD, eSewa for
   NPR only.
2. Start a payment. The answer has `method`, `url` and `fields`. For `GET`, open
   the `url`. For `POST`, submit a form with the `fields` to it.
3. The provider sends the guest to `{FRONTEND_URL}/payments/return/{payment}`, a
   page of the frontend, also after a failure. It calls `return/`, with the value
   of `?data=` when there is one, and shows the `status`.

- **The page alone never confirms anything.** The server asks the provider and
  compares the amount, currency and reference.
- The return page works without a login and shows no personal details. While the
  `status` is `pending`, call it again after some seconds.
- The amount always comes from the booking. The payment does not make the hold
  longer.
- Starting again returns the same page. Send `new_attempt: true` when the guest
  wants to try again, for example after eSewa's failure page.
- A provider that does not answer gives 503 with `code` `provider_unavailable`.
- Each attempt is checked for 30 minutes from its own start, also when the
  booking has expired or the guest has started a newer attempt.
- `needs_review` means that something did not match. It never confirms a booking.
  Settle it in the provider's dashboard, then use `check/`.

### Paid too late

If the table is still free, the booking is confirmed. Otherwise the guest gets an
email with a link to choose one of up to 3 similar tables or the money. Without an
answer they get a full refund after 24 hours, or at the start of the visit if that
is sooner. Without another table, or after the start, the refund is made at once.
A second payment for one booking is always refunded.

### Refunds

- The worker sends Stripe refunds. After 5 failed tries a refund becomes
  `manual_needed`.
- eSewa documents no refund API, so its refunds are `manual_needed` from the start.
  A manager sends the money and then calls `complete/`. For Stripe this first asks
  whether Stripe has made the refund after all.
- `refund/` sets the total refund of a cancelled, completed or no-show booking.
  Money that has been sent stays sent, so it can then only go up. When the
  restaurant cancelled, it is always full.

### Checking payments

The [worker](#background-jobs) checks open payments, ends unanswered offers and sends
refunds every minute. Without it, no refund is sent, no offer ends, and a guest who
closes the browser is not confirmed by eSewa. This does it once by hand:

```powershell
python manage.py check_payments
```

### Trying it with real sandboxes

- **Stripe:** put your test keys in `.env`. `stripe listen --forward-to
  localhost:8000/api/v1/payments/webhooks/stripe/` sends events to your computer
  and prints the `whsec_` secret. Send `checkout.session.*` and `refund.*`.
- **eSewa:** the product code, test key and test accounts are on
  [eSewa's page](https://developer.esewa.com.np/pages/Epay).
- **Test the eSewa status address with a real sandbox payment.** One copy of eSewa's
  page says `rc.esewa.com.np`, which is the default, and another says
  `uat.esewa.com.np`. If a completed payment stays `pending`, change
  `ESEWA_STATUS_URL`.
- eSewa's V2 page mentions a payment notification (IPN) but gives no details, so it
  is **not built**. An eSewa payment that arrives after the 30 minutes is found only
  when the guest opens the return page or a manager uses `check/`.

Every step is kept in **Payment events** in the admin site. PostgreSQL itself
refuses to change or delete these rows.

## Background jobs

Two programs run next to the server. Neither uses a port:

```powershell
python -m celery -A config worker --pool threads --concurrency 4 -l INFO
python -m celery -A config beat -l INFO
```

- The **worker** does the jobs. More than one may run.
- **Beat** only says when. Run **exactly one**.
- On Windows, `--pool threads` is needed. Celery does not officially support Windows,
  but this works. On Linux you can leave it out.
- Restart both after you change the code or `.env`.

| Job | How often |
| --- | --- |
| Send waiting emails | At once, and every minute |
| Check open payments, end unanswered offers, send refunds | Every minute |
| Save reminders | Every 5 minutes |
| Delete the content of old emails | Every hour |

**If the worker stops,** bookings and payments still work, but no email and no refund
goes out. The work waits in PostgreSQL, and the worker does it when it starts again.
Redis only carries short notes with an id. It uses database 1 for them
(`JOBS_REDIS_URL`), and the queue has the name of the PostgreSQL database in it, so two
copies of this project with different databases do not take each other's jobs.

The same work by hand, once: `python manage.py check_payments`, `send_reminders` and
`send_emails`.

## Emails

| Email | When |
| --- | --- |
| Confirmed, changed, cancelled | At once |
| Reminder | 24 hours before. Bookings made later than that get none |
| Payment failed | At once, while the guest can still try again |
| Refund sent | When Stripe has confirmed it, or a manager has completed it |
| Paid twice, paid too late, choose another table, offer closed | At once |

An email is saved in the same transaction as the change, so it cannot get lost. The
worker sends it as HTML and plain text.

### Console or real emails

`EMAIL_MODE=console` only shows emails in the terminal of the worker. `EMAIL_MODE=smtp`
really sends them with the `SMTP_*` settings. The default is `console` with
`DEBUG=True`, and `smtp` otherwise. Emails that were shown in the console count as done
and are not sent later.

Try it with your own address:

```powershell
python manage.py send_test_email you@gmail.com
```

Reserved test addresses never get a real email: `example.com`, `example.net`,
`example.org`, and everything under `.test`, `.example`, `.invalid` and `.localhost`.

### When sending fails

The admin site shows every email under **Outgoing emails**.

| Status | Meaning |
| --- | --- |
| `waiting` | Goes out soon, or is tried again after 1, 5, 15 minutes, then 1, 4, 12, 24 hours |
| `sending` | The mail server has it right now |
| `sent` | The mail server took it. It can still come back later, for example for an unknown address |
| `failed` | Given up after 8 tries, or refused for good |
| `unclear` | The connection broke while the server took it. Perhaps it arrived |
| `skipped` | A reserved address, or out of date, such as a reminder for a cancelled booking |

Choose `failed` or `unclear` emails and the action **Try again**. An unclear one may then
arrive twice, so it is never repeated by itself.

**Privacy:** 30 days after an email was sent or skipped, its address, subject and content
are deleted. That it was sent, and when, stays. `failed` and `unclear` emails keep theirs,
because you may still want to send them. The secure link is never saved.

### Limits of Gmail

A free Gmail account may send [500 emails in a day](https://support.google.com/mail/answer/22839),
and a Google Workspace account [2,000](https://support.google.com/a/answer/166852). In
`SMTP_PASSWORD` it needs an *app password*, not your normal one.

- We stop at `EMAIL_DAILY_LIMIT` (400 in 24 hours) and `EMAIL_PER_MINUTE` (20). The other
  emails wait. Nothing fails.
- If Gmail itself says that it was too much, everything waits an hour. This does not count
  as a failed try.
- 400 leaves room for what you send by hand. For more bookings than that, use a mail
  service made for it: only the `SMTP_*` settings change.

## Run the tests

```powershell
pytest
```

Redis must run. The tests empty its database 15 and never use the normal one, and
they stop if `REDIS_URL` points to 15. They never send a real email, and their jobs never
reach your worker.

This includes three tests with 200 holds or requests at the same moment. Do not run
them next to a live website: PostgreSQL and Redis are shared.

`tools/live_load_test.py` measures the live updates with 300 viewers. pytest does not
run it. The instructions are at its top.

## Environment variables

| Name | Purpose | Required |
| --- | --- | --- |
| `SECRET_KEY` | Signs sessions and tokens; keep it private | Yes |
| `DEBUG` | Shows detailed errors; use only in development | No (default `False`) |
| `ALLOWED_HOSTS` | Host names the site may use, separated by commas | When `DEBUG` is `False` |
| `CORS_ALLOWED_ORIGINS` | Frontend addresses that may call the API and open live maps, separated by commas | For the frontend |
| `NUM_PROXIES` | Your own proxies in front of the server, so the rate limit sees the real IP address | No (default `0`) |
| `FRONTEND_URL` | The website that opens the links in emails | On a live server (default `http://localhost:5173`) |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_USE_TLS` | Mail server | With `EMAIL_MODE=smtp` |
| `EMAIL_MODE` | `console` shows emails, `smtp` really sends them | No (default `console` with `DEBUG=True`, otherwise `smtp`) |
| `EMAIL_DAILY_LIMIT`, `EMAIL_PER_MINUTE` | The most emails in 24 hours and in a minute; `0` means no limit | No (default `400` and `20`) |
| `DEFAULT_FROM_EMAIL` | Sender of the emails | With `EMAIL_MODE=smtp`, unless `SMTP_USER` is an email address |
| `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` | Stripe test keys | For Stripe |
| `ESEWA_PRODUCT_CODE`, `ESEWA_SECRET_KEY` | eSewa sandbox shop | For eSewa |
| `ESEWA_STATUS_URL` | eSewa's status check, on a known sandbox host only | No (default on `rc.esewa.com.np`) |
| `REDIS_URL` | Redis for holds, rate limits and cache | When `DEBUG` is `False` (otherwise `redis://127.0.0.1:6379/0`) |
| `JOBS_REDIS_URL` | Redis for the job queue, with another database number than `REDIS_URL` | No (default: database 1 of the same Redis) |
| `DB_POOL_SIZE` | The most PostgreSQL connections of one server process | No (default `20`) |
| `LIVE_MAX_CONNECTIONS`, `LIVE_MAX_PER_ADDRESS` | The most live maps of one server process, in total and from one IP address | No (default `2000` and `50`) |
| `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT` | PostgreSQL connection | Yes |
