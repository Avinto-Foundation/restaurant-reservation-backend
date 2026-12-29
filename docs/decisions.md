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
that stay open for some time (`CONN_MAX_AGE`), a pool inside Django (needs the
package `psycopg-pool`), or a separate pooler such as PgBouncer.

**We chose** Django's pool, with at most 20 connections for each server process
(`DB_POOL_SIZE`). Before the live updates it was `CONN_MAX_AGE = 60`.

**Why**

- A new connection took about 240 ms on our Windows laptop, more than the goal for a
  whole request. So they must be used again.
- `CONN_MAX_AGE` ties a connection to a *thread*. Under ASGI every request gets a new
  thread, so its connection is not used again and stays open until Python cleans up.
  With many requests at once they pile up. `runserver` does the same, and a load test
  used up all 100. Django says to turn it off under ASGI and to use the pool.
- The pool belongs to the whole process. It has a hard limit, on any server.

**When all are busy,** a request waits up to 10 seconds and then gets 503 with the
code `server_busy`. An open WebSocket keeps no connection.

**The weak point:** a request keeps its connection until its answer is ready, also
while it waits for Stripe. Twenty of those at once would make the others wait. Emails
no longer do this (part 6).

**With many more users:** *processes x 20*, plus the commands and the worker, must stay well below
100. Before that, put PgBouncer in between.

## 5. Live updates

**Options**

- *Asking again every few seconds (polling).* Simple, but 300 open maps that ask
  every 5 seconds are 60 requests per second, mostly for nothing.
- *Server-Sent Events.* The server pushes changes in one direction. The browser
  cannot send a login header with it, so a token would end up in the address.
- *WebSockets.* Both directions, but needs an ASGI server and Django Channels.

**We chose** WebSockets (`live/`). Polling stays as the way out when they fail.

**How it works**

1. A change is saved. After the commit, the server publishes only the restaurant's
   id in Redis.
2. Every server process has one *room* for each restaurant that somebody watches. It
   reads the new state with one query and sends the tables that changed.

**Why so**

- *The message in Redis has no content.* So it can come twice or late without harm,
  and nothing private passes through. The room always reads the truth.
- *One reader for each room.* Messages are always in the right order, and one change
  costs one query, not one for each viewer.
- *Each changed table comes with its whole list.* The client only replaces it.
- *No `channels-redis`.* Its groups would hand every viewer a message, but we need one
  reader. The `redis` package can publish and listen, also from commands such as
  `check_payments`.

**When a hold runs out,** nothing happens in Redis that we could hear. But the room
knows the end of every hold it shows. It sleeps until the first one, reads again and
sends the free table. Every process does this alone.

**Why nothing is missed**

1. The process listens to Redis first.
2. Then the room reads the state and sends all of it to a new viewer.
3. A change before the reading is in it. A change after it causes the next reading.

Every new connection starts at step 2, so no list of old messages is needed. When the
connection to Redis was lost, all rooms read again. Every 30 seconds they do so
anyway, for edits in the admin site.

**If Redis is down,** the maps get `paused`, because held tables would look free.
Bookings go on: publishing comes after the commit, and an error is only logged.

**What can be guessed:** the length of a booking can hint at the number of guests, if
the dining times differ. The availability page already allowed the same.

**With many more users:** start more server processes. Each one reads once for each
change. The limits (2,000 maps, 50 from one IP address) count in each process.

## 6. Background jobs and emails

**Options**

- *Commands that a scheduler starts*, such as cron. We had this first. It is simple, but
  emails were sent during the request: a slow mail server made the guest wait, and a
  failed email was lost.
- *Threads in the web server.* Jobs are lost when it restarts.
- *Celery with the jobs in Redis.* Fast, but our Redis may lose its data.
- *Celery, with the work saved in PostgreSQL* (a "transactional outbox").

**We chose** the last one. PostgreSQL holds the work, and Redis only says "look now".

**Why**

- An email is a row in `mails_outgoingemail`, saved in the same transaction as the change
  behind it. Both exist or neither.
- After the commit, a short note goes to the worker. If the note is lost, beat asks every
  minute anyway. So Redis needs no saving to disk.
- Payments, offers and refunds were in PostgreSQL already.

**Why nothing happens twice**

| Work | What prevents it |
| --- | --- |
| The same email saved twice | A unique key, such as `reminder`, the booking and its start time |
| Two workers, one email | Choosing one is guarded by a lock, and its row says `sending` before the mail server hears of it |
| Two payment checks | Each locks the payment and looks again |
| Two refunds | The row is taken first, and Stripe gets an idempotency key |
| Two beats | Only wasted work. Still, run one |

**What cannot be promised.** SMTP has no way to ask "did you get this?". When the
connection breaks while the server takes an email, it may have gone out. We could send it
again (perhaps twice) or not (perhaps never). We mark it `unclear` and let a person decide:
a missing email can still be sent, a double one cannot be taken back.

**Limits of the mail server.** Gmail stops an account for up to a day after too many emails.
So we count what went out in the last minute and the last 24 hours, and wait before that
happens. The count is in PostgreSQL, so it is right for any number of workers.

**Personal details** in sent emails are deleted after 30 days. The secure link is never
saved; the worker makes it while sending. Error messages of mail servers often contain the
address, so we save only their type and number.

**Why not `django-celery-beat`:** it does not allow Django 6.1, and nobody needs to change
the schedule while the site runs. It is in `config/settings.py`.

**With many more users:** start more workers. At most 2 emails are sent at the same time
(`MOST_AT_ONCE`), so a slow mail server cannot block refunds. Raise it, or give emails
their own queue, and use a mail service instead of Gmail. Later, move old rows to an
archive.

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
  The old code did this too, in 1 of 2 runs. The delay of Docker Desktop below may
  be the cause. Measure again on the real server before launch.
- **Redis does not make one hold faster.** The old code was a little faster at this
  load. What Redis brings is fewer queries and no locks in PostgreSQL, one limit
  for all servers, and holds that end by themselves.
- The open connections made the big difference.

These times were measured with `CONN_MAX_AGE = 60`, before the pool of part 4.

### Live updates

Made on 29 December 2026 on the same laptop, with uvicorn, the website running next to
it, and only **5 viewers**. The time is from the commit to the message.

| Measured | Result |
| --- | --- |
| 5 viewers alone, 150 messages | Median 76 ms, 95% under 126 ms, slowest 152 ms |
| 5 viewers and 2 API requests at once, 100 messages | Median 73 ms, 95% under 137 ms, slowest 143 ms |
| Messages that never came | 0 |
| Connections to PostgreSQL after 15 requests, one at a time | Pool: stayed at 3. `CONN_MAX_AGE = 60` under ASGI: from 2 to 4 |

**Not measured yet**

- 300 viewers, alone and with 40 API requests at once. Run
  `python tools/live_load_test.py` on another computer.
- The three tests with 200 holds or requests at once, since the pool came. They are
  part of `pytest`. A small version, 4 workers with 2 connections, passed.
- How many connections the old setting opens under ASGI with many requests at once.
  That they pile up there follows from how Django works and from the earlier load test
  with `runserver`.
- The time of a new hold with the pool and uvicorn.
- More than one server process, a real demo link, and Linux.

### Background jobs

Made on 29 December 2026 on the same laptop, with a real worker (4 threads) and beat, a
temporary database, and a small fake mail server on the same computer.

| Measured | Result |
| --- | --- |
| Commit to "sent", with a running worker | About 0.1 s, one email |
| Telling the worker, during the request | About 11 ms; the first time in a process 0.3 s |
| Telling the worker, when Redis is down | About 0.5 s |
| An email saved while no worker ran | Sent 8 s after the worker was started, and 20 s on a busy laptop |
| The note in Redis was deleted | Beat found the email after 9 s and 68 s, in two runs |
| 12 emails, two workers | All sent, none twice |

**Not measured yet:** a real mail server such as Gmail, how emails look in the Gmail app,
many emails at once, a worker that runs for days, and Linux.

**Docker Desktop on Windows sometimes stops for about 2 seconds.** Without any tests
running, one ping to Redis from Windows took 2,042 ms in 20 seconds of pings, and one
took 2,096 ms in another 50 seconds. In those same 50 seconds the slowest ping inside
the container took 1.7 ms. So Redis is not slow, but the way from Windows into the
container is.

- During such a moment a message can take longer than 1 second, a map can show
  `paused`, and a new hold can get 503, because we wait only 1 second for Redis.
- Three tests failed once with this timeout, and passed when they were repeated. Later
  one more test and one small run of the load tool did the same, while other tests ran
  next to them.
- We expect Redis without Docker Desktop, as on a Linux server, not to do this, but we
  have not measured it.
