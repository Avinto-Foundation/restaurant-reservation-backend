# Design decisions

For each choice: the options, what we chose, why, and what happens with many
more users. The measurements at the end are from one laptop, not from a live
server.

## 1. Table holds

A guest keeps a table for 3 minutes while they fill in the checkout.

**Options**

- *Rows in PostgreSQL*, as before. Safe and simple. But every try writes to the
  database and locks a table, and old rows must be cleaned up.
- *A Redis key for each exact slot.* Very simple, but wrong: 19:00 and 19:30 are
  different keys, although the meals overlap.
- *A lock on the table in Redis.* It blocks a table for every time of every day.
- *One Redis hash for each restaurant, changed by small Lua scripts.*

**We chose** the hash with scripts (`bookings/holds.py`).

**Why**

- Redis runs one script at a time. "Is this time free?" and "take it" are one
  step, so 200 people at once give exactly one hold.
- The script compares real times, with the turnover included.
- Holds end by themselves. No cleaning job is needed.
- All holds of a restaurant come in one round trip, not one for each table.

**If Redis is down,** new holds, extending, releasing and the first checkout give
503 with the code `holds_unavailable`. So do availability and the search with a
date, because they would show held tables as free. Bookings, payments and staff
pages go on. The staff floor view then sends the header
`X-Holds-Unavailable: true`, and every case is an error in the log. We never go
back to PostgreSQL for holds quietly: some servers could still reach Redis, and
the two groups would not see each other's holds.

**If Redis loses its data,** guests lose holds of a few minutes. Their old
reference then gives 404. No booking is lost or doubled.

**With many more users:** one Redis handles far more than one PostgreSQL here,
because each script reads only one restaurant. The next step is a second Redis as
a live copy, with automatic takeover. A takeover can lose the holds of the last
moment, which the rule in part 2 makes safe. A Redis Cluster needs a small change
first: the scripts use two kinds of keys that would have to be on one server.

## 2. Double booking

**Options**

- *Check in Python, then save.* Two requests can both see a free table.
- *Only locks.* They work until some new code forgets to lock.
- *Only Redis.* It can lose data, so it cannot be the truth.
- *A rule in PostgreSQL itself.*

**We chose** the PostgreSQL rule `no_overlapping_bookings` as the final word, with
row locks and Redis in front of it for friendly answers.

**How the two databases work together.** The danger is a hold and a booking made
at the same moment, when neither sees the other.

- A **hold** is written to Redis first. Then we look in PostgreSQL. If a booking
  is there, the hold is removed again.
- A **booking** by staff, a change, or a late payment first puts a *claim* in
  Redis. Then it saves, and removes the claim after the commit.

Each side writes first and looks second, so at least one of them sees the other.

| Race | What happens |
| --- | --- |
| Two holds at once | The script lets one win; the other gets 409 |
| Hold and walk-in at once | Whoever writes to Redis second gets 409 |
| Hold ends during its checkout | Checkout keeps the table up to 30 seconds longer |
| Two checkouts of one hold | A row lock; the second gets the same booking |
| Checkout and release at once | The same lock; only one of them works |
| Page loads during a checkout | Pages read Redis first, then PostgreSQL |
| The server stops halfway | Claims end after 30 seconds, unconfirmed holds after 10 |
| Redis was down or lost data | The PostgreSQL rule refuses the second booking |

**With many more users:** the rule looks at one table's bookings through an index,
so it stays fast. Later, old bookings can move to an archive.

### When the clocks of the servers differ

Each server uses its own clock for deadlines. PostgreSQL deadlines
(`pending_payment`) work the same way.

- **A table is never sold twice.** The PostgreSQL rule compares the times of the
  meals. It does not look at any clock.
- **A hold can end a little early or late.** Say server A is 2 seconds ahead of
  server B. A guest gets a hold from B. For A, it ends 2 seconds early, so A can
  give the table to somebody else. The first guest then gets `hold_expired` in the
  last 2 seconds, or sees the table as taken.
- **The countdown on the screen** uses `hold_expires_at` and the guest's own clock.
  A wrong clock there changes only what they see.
- **Rate limits** use the clock of Redis, so there is only one.

Differences of some milliseconds do not matter. Keep the servers in step with NTP,
which Windows and Linux servers normally do, and raise an alarm above one second.
With a difference of minutes, holds would be useless: they would end at once or
last far too long.

*The other option* was the clock of Redis for the holds too. That removes the
difference between servers for holds, but then `pending_payment` in PostgreSQL and
the hold before it would use two clocks. If the clocks ever cause trouble, only
`run` and `to_ms` in `bookings/holds.py` and the scripts have to change.

## 3. Reading from PostgreSQL less often

**Options**

- *Always ask PostgreSQL.* Always right, but the same layout is loaded again and
  again.
- *Copies that end after some minutes.* A new price would show up late.
- *Copies that are cleared after every change.*
- *Copies of the free tables too.* Fast, but one missed clearing shows a booked
  table as free.

**We chose** copies in Redis of what rarely changes: published layouts, opening
hours, dining times and booking rules (`restaurants/cache.py`). Every change
clears them after its commit. Free tables are never copied.

**Why it is safe**

- Each restaurant has a random version, and a change replaces it. A copy counts
  only with the current version, so a slow reader cannot bring old data back.
- Prices for a new hold always come from PostgreSQL.
- Copies end after 5 minutes. This covers a change made while Redis is down.

**Rules for new code**

- Change this data through the models, or call `forget(restaurant_id)`. `update()`
  and `bulk_create()` send no signal.
- The copies use Python's pickle. Whoever can write to Redis could run code on our
  servers. So Redis must never be open to the internet, and needs a password on a
  live server.
- Never call `flushdb` on the live Redis. The holds are there too.

**With many more users:** use one Redis for the holds and another for the copies.
Then a full cache cannot stop new holds. Today both share 256 MB with the rule
`noeviction`: when it is full, new holds get 503 and no hold is dropped quietly.

## 4. Connections to PostgreSQL

**Options:** a new connection for every request (Django's default), connections
that stay open, a pool inside Django (needs the package `psycopg-pool`), or a
separate pooler such as PgBouncer.

**We chose** connections that stay open for 60 seconds (`CONN_MAX_AGE`).

**Why:** a new connection took about 240 ms on our Windows laptop. That is more
than the goal for a whole request. No other change here saves as much time.

**The limit:** this works on a server that reuses its threads, such as Waitress or
Gunicorn with threads. `runserver` makes a new thread for each request, so it
stays slow. In a rush it also opens so many connections that PostgreSQL refuses
new ones, for every program that uses that PostgreSQL. It is for development only.

**With many more users:** every thread of every process keeps one connection, and
PostgreSQL allows 100 by default. Before *processes x threads* gets near 100, put
PgBouncer in between.

## 5. Live updates

**Options**

- *Asking again every few seconds (polling).* Simple, and works everywhere.
- *Server-Sent Events.* The server pushes changes in one direction.
- *WebSockets.* Both directions, but needs another kind of server and Django
  Channels.

**We chose** polling. The API has no push.

**Why:** a hold lasts minutes, so a picture that is a few seconds old is fine.
Taking a table always checks again. Availability needs one PostgreSQL query now, so
asking often is cheap.

**With many more users:** 1,000 open pages that ask every 5 seconds are 200
requests per second. When that becomes too much, add Server-Sent Events, and let
Redis Pub/Sub tell all server processes about a change. The holds are in Redis
already, so this fits.

## 6. Background jobs

**Options**

- *Commands that a scheduler starts*, such as cron or the Windows Task Scheduler.
- *Celery or RQ:* workers that run all the time and take jobs from a queue.
- *Threads in the web server.* Jobs are lost when it restarts.

**We chose** commands: `check_payments` every minute, and `send_reminders` every
few minutes.

**Why:** there are only two jobs. Both read their work from PostgreSQL, so a missed
run is caught up by the next one, and two runs at once do no harm. Holds need no
job at all, because Redis ends them.

**The weak point:** emails are sent during the request, after the commit. A slow
mail server makes the guest wait, up to 10 seconds.

**With many more users:** move the emails to workers first. Redis can be the queue,
but in its own database with saving to disk turned on: a lost hold is harmless, a
lost job is not.

## 7. Search

**Options**

- *PostgreSQL with `icontains`.* Nothing extra to run.
- *PostgreSQL full-text or trigram search.* Faster, and trigrams forgive typing
  mistakes. Needs an index.
- *Elasticsearch or a similar service.* The strongest, but one more system, with
  its own copy of the data.

**We chose** `icontains` for names, cuisines and cities. With a date, the free
tables of all found restaurants are worked out in Python, from the same rules as
the availability page.

**Why:** both pages can never disagree, and the number of queries stays at 6, also
with more restaurants. All holds come in one round trip.

**With many more users:** the number of *restaurants* matters more than the number
of guests. The text search reads every restaurant, and a date search loads all
tables of all found ones. At some hundreds of restaurants, add a trigram index
(`pg_trgm`), and ask for a city before a date search.

## 8. Pictures

**Options:** files on the server's disk, files in PostgreSQL, or object storage such
as S3 or Cloudflare R2 with a CDN.

**We chose** the disk (`media/`). PostgreSQL holds only the path.

**Why:** it needs no account and costs nothing during development. Django's storage
layer lets us switch later without changing the API, which sends full addresses.

**With many more users:** this is the first thing that must change, already with a
**second server**, because it would not have the files of the first. Move them to
object storage, let a CDN deliver them, and make small versions of big pictures.

## 9. What is left for later

- **Booking references.** `SWT-` and four characters give 923,521 references. New
  ones get harder to find long before all are used. Use six characters before
  there are about 100,000 bookings. The field has room for 12.
- **One Redis is one point of failure.** A live service needs the second one from
  part 1.

## 10. Measurements

Made on 28 December 2026 on a busy Windows laptop, with Redis in Docker.

**PostgreSQL queries for one request**

| Request | Before | Now, first time | Now, with the copy |
| --- | --- | --- | --- |
| Availability with a time | 7 | 6 | 1 |
| Availability without a time | 5 | 6 | 1 |
| Public floor plan | 6 | 7 | 0 |
| New hold ("any") | 13 | 9 | 4 |
| Search with a date | 6 | 6 | 6 |
| Staff floor view | 3 | 3 | 3 |

**Time of a new hold**, 20 requests per second for 20 or 30 seconds

| Server | Code | Median | 95% are under |
| --- | --- | --- | --- |
| 8 threads that stay, open connections | Now | 37 to 60 ms | 61 to 113 ms |
| 8 threads that stay, open connections | Before | 29 ms | 46 ms |
| `runserver` | Now | 2.9 s | 5.0 s |
| `runserver` | Before | 5.2 s | 8.9 s |

What this says:

- The goal (95% under 200 ms) is met on a server that reuses its threads, when the
  laptop is not overloaded.
- In 7 of 20 runs with the new code, requests got stuck for a second or more.
  The old code did this too, in 1 of 2 runs. We did not find the cause. Measure
  again on the real server before launch.
- **Redis does not make one hold faster.** The old code was a little faster at this
  load. What Redis brings is fewer queries and no locks in PostgreSQL, one limit
  for all servers, and holds that end by themselves.
- The open connections made the big difference.
