# Seat Booking API: Design, Test Scenarios, Outcomes

**Problem.** One event, 50 seats. A user holds a seat for 2 minutes, then confirms it or lets
the hold expire. 500 users arrive in the same second. Show that the system never
double-books.

**Short answer.** Four data sources were built behind one API: in-memory, SQLite,
PostgreSQL and Redis. Each makes the "is it free?" decision and the "it's mine" write in
**one atomic step inside the data source**. Five test layers were run: 118 automated tests,
then 96 multi-process HTTP runs with 500 simultaneous users each. Across all of it there
were **0 double-holds and 0 double-bookings** on every correct backend. Two deliberately
broken deployments were also run, and the same checks caught them every time. That shows
the tests can detect the bug they are looking for.

---

## 1. Design

Diagrams of the components, request flows, seat lifecycle and a proposed Azure deployment
are in [docs/architecture.md](docs/architecture.md). The proposed Azure deployment (not yet
deployed) is in [docs/azure-deployment.md](docs/azure-deployment.md).

### 1.1 API

| Method & path | Body | Success | Failure codes |
|---|---|---|---|
| `POST /holds` | `{user_id, seat_id}` | **201** hold `{hold_id, seat_id, acquired_at, expires_at}` | 409 `seat_unavailable`, 404 `seat_not_found` |
| `POST /holds` | `{user_id}` (any seat) | **201** lowest free seat | 409 `sold_out` |
| `POST /holds/{id}/confirm` | `{user_id}` | **200** booking (idempotent: a retry returns the same booking) | 410 `hold_expired` / `hold_released`, 403 `not_hold_owner`, 404 |
| `POST /holds/{id}/release` | `{user_id}` | **200** `{released_at}` (idempotent) | 409 `hold_already_confirmed`, 410, 403 |
| `GET /seats`, `GET /bookings`, `GET /admin/holds` | | seat map, confirmed seats, audit log | |

`user_id` sits in the body to keep things simple. In production it would come from the auth
token.

### 1.2 Seat lifecycle

```
            hold (atomic, if free)                confirm (owner, before expiry)
 available ─────────────────────────▶ held ───────────────────────────────────▶ confirmed (final)
     ▲                                 │  │
     │       release (owner)           │  │  expires_at reached (no job needed:
     └─────────────────────────────────┘  │  "free" = available OR held & expired)
     ▲                                    │
     └────────────────────────────────────┘
```

* A hold is valid on the half-open interval `[acquired_at, acquired_at + 120 s)`.
* **Lazy expiry.** No background sweeper is needed for correctness. A seat counts as free if
  it is `available`, or `held` with `expires_at <= now`. The next `hold` simply takes it
  over.
* **Confirm is keyed by `hold_id`, not by seat.** Once a hold expires and someone else takes
  the seat, the seat's `hold_id` changes, so the old holder's late confirm cannot match.
  The new holder can never be overwritten.

### 1.3 The one rule that prevents double booking

> The check ("is the seat free at time *t*?") and the write ("it is now held by me until
> *t*+120") must be **one atomic operation inside the data source**, and *t* must be read
> **after** that operation owns the seat.

| Data source | How check+write is made atomic | Where "now" comes from | Extra safety net | Safe across processes? |
|---|---|---|---|---|
| **Memory** | `asyncio.Lock` around check+write | app clock, read inside the lock | in-dict uniqueness check | **No**, one process only (proven below) |
| **SQLite** | `BEGIN IMMEDIATE` (database write lock) + guarded `UPDATE … WHERE free RETURNING` | app clock, read **after** `BEGIN IMMEDIATE` | `bookings.seat_id PRIMARY KEY`, `CHECK` constraints | Yes, but one host only |
| **PostgreSQL** (recommended) | `SELECT … FOR UPDATE` (row lock), then guarded `UPDATE`. "Any seat" uses `FOR UPDATE SKIP LOCKED` so 500 callers spread across different rows instead of queueing on one | **DB** `clock_timestamp()`, read after the row lock | `bookings.seat_id PRIMARY KEY`, `hold_id UNIQUE`, FKs, `CHECK` | Yes, any number of app servers |
| **Redis** | One Lua script per operation (Redis runs a script to completion before anything else) | **Redis** `TIME`, read inside the script | `HSETNX bookings seat` | Yes. All keys share the hash tag `{evt1}`, so it is Redis Cluster-compatible |

Tests swap the clock for a `FakeClock`, so expiry boundaries can be tested to the
millisecond, deterministically.

### 1.4 Code map

```
app/models.py              domain objects, errors → HTTP codes, SystemClock / FakeClock
app/stores/base.py         SeatStore contract (hold / confirm / release / seats / bookings / audit)
app/stores/memory.py       MemoryStore  + NaiveMemoryStore   (negative control)
app/stores/sqlite_store.py SQLiteStore
app/stores/postgres_store.py PostgresStore + NaivePostgresStore (negative control)
app/stores/redis_store.py  RedisStore (Lua)
app/invariants.py          the proof checker (I1–I8)
app/main.py                FastAPI app; STORE=memory|sqlite|postgres|redis
tests/                     pytest layers 1-4
loadtest/                  multi-process HTTP load generator + matrix runner (layer 5)
results/loadtest.json      raw results of the HTTP matrix (96 runs)
```

---

## 2. What "never double-books" means: the invariants

`app/invariants.py` checks three sources of evidence after every scenario: the final
database state, the **append-only hold log**, and **what every client was told**.

| # | Invariant | Why it matters |
|---|---|---|
| I1 | Each seat appears in `bookings` at most once | the headline guarantee |
| I2 | Each hold produces at most one booking | double-click and retry safety |
| I3 | Bookings ≤ 50 | no overselling |
| I4 | Every booking came from a hold confirmed **by its owner before it expired** | no late or stolen confirms |
| I5 | For every seat, holds in the audit log **never overlap in time**. A new hold starts only after the previous one expired or was released, and nothing follows a confirmed hold | no double *hold*, which is stronger than no double booking |
| I6 | Seat table and bookings table agree | no torn writes |
| I7 | No two clients were told "confirmed" for the same seat, and every client told "confirmed" is the recorded owner | no phantom successes |
| I8 | No two clients were told "you hold seat X" at overlapping times | the user-visible version of I5 |

A test passes only if the list of violations is empty **and** the exact expected winner count
is met. For example, 500 users fighting over seat 1 must produce exactly one 201.

---

## 3. Test layers and scenarios

### Layer 1: Functional contract (60 tests = 15 cases × 4 data sources)
Hold, conflict, any-seat fills 1..50 then `sold_out`, unknown seats (0, 51, 9999),
idempotent confirm, owner-only confirm and release, **confirm at 119.999 s succeeds**,
**confirm at exactly 120.000 s fails**, expired hold taken over and the old holder rejected,
expired seat shown as available, release / re-release / confirm-after-release,
no release after confirm, confirmed seats never expire, unknown hold.

### Layer 2: 500 simultaneous users, in-process (38 tests = 9 scenarios × 4 + 2 negative controls)
Every coroutine waits on one gate and is released at the same instant. SQLite runs on
threads and Postgres on a 50-connection pool, so the database sees real parallelism.

| Scenario | What happens | Expected |
|---|---|---|
| Same seat | 500 users → seat 1 | exactly **1** winner, 499 × `seat_unavailable` |
| Any seat | 500 users → "any" | exactly **50** winners, seats 1..50 each once, 450 × `sold_out` |
| Random seats | 500 users → random seat (seeded) | one winner per distinct requested seat |
| Full flow | 500 hold → 50 winners confirm at once | 50 bookings |
| **Expiry race (at the boundary)** | A holds all 50 → clock = exactly expiry → A's 50 late confirms race 500 new users | all A get `hold_expired`; exactly 50 B win; B confirm 50 |
| Expiry race (1 ms before) | same, 1 ms earlier | all 50 A confirm; all 500 B `sold_out` |
| Double-click | owner confirms 50× at once | 1 booking, 50 identical responses |
| Confirm vs. release | owner sends confirm **and** release together, 50 holds | each hold ends in exactly one final state |
| Hammer one seat | 20 rounds × 100 users on seat 1, holds expire between rounds | a clean, non-overlapping chain of 20 holds |
| **Negative controls** | `NaiveMemoryStore`, `NaivePostgresStore` (check, then write) | checker **must** report I5/I8 violations |

### Layer 3: Seeded chaos simulation (12 tests = 3 seeds × 4)
500 users × 15 rounds, each picking hold (specific or any) / confirm / release / abandon /
late confirm. Simulated time jumps between rounds **and in the middle of rounds**. About
6,700 operations per run, checked against I1–I8 with client observations.

### Layer 4: Real time with forced queueing (8 tests = 2 seeds × 4)
`SystemClock`, TTL 0.4 s, Postgres pool shrunk to 4 connections, 300 users for 3 s.
Requests have to wait before they reach the database. This layer exists because of the
bug described in §5.2.

### Layer 5: Real HTTP, multiple processes (96 runs)
* Server: `uvicorn --workers 4` (separate OS processes). The memory store also runs with
  1 worker.
* Client: 500 virtual users split over **4 client processes**, all sleeping until the same
  wall-clock instant `T0`, then firing at once.
* Measured spread between first and last request sent: **36–111 ms**, so all 500 requests
  really arrive within the same second.
* 6 scenarios: `same_seat`, `any_seat`, `random_seat`, `full_flow` (winners confirm
  **twice** at once), `expiry_race` (real 3 s TTL, race fired about 20 ms after expiry),
  `chaos` (10 s of churn with a real 2 s TTL).
* Each scenario uses a freshly reset data source and a fresh server, and was **repeated 3×**.

---

## 4. Outcomes

### 4.1 Automated tests

```
118 passed  (functional 60 · concurrency 38 · chaos 12 · real-time 8)
```

### 4.2 HTTP matrix: 500 users per burst, 3 runs each (`results/loadtest.json`)

| Deployment | same_seat | any_seat | random_seat | full_flow | expiry_race | chaos | **Violations (all runs)** |
|---|---|---|---|---|---|---|---|
| memory, 1 worker | 1 × 201 / 499 × 409 | 50 / 450 | 50 / 450 | 50 booked | 50 booked, A all 410 | 50 booked | **0** |
| SQLite, 4 workers | 1 / 499 | 50 / 450 | 50 / 450 | 50 booked | 50 booked, A all 410 | 49–50 booked | **0** |
| PostgreSQL, 4 workers | 1 / 499 | 50 / 450 | 50 / 450 | 50 booked | 50 booked, A all 410 | 50 booked | **0** |
| Redis, 4 workers | 1 / 499 | 50 / 450 | 50 / 450 | 50 booked | 50 booked, A all 410 | 49–50 booked | **0** |
| *memory, 4 workers (misuse)* | **4 winners** | **200 winners** | 184 winners | violations | violations | violations | **4,532** ❌ |
| *naive Postgres (negative control)* | **2 winners** | — | 62 winners for 50 seats | — | — | — | **86** ❌ |

All 72 correct-backend runs met their exact expected counts, with 0 violations and 0
transport errors. In chaos runs, fewer than 50 bookings simply means some seats were still
held or abandoned when the 10 s window closed. That is not a problem.

Worst-case time from the first request to the last response, for 500 simultaneous
requests:

| Data source (4 workers) | slowest of 500 responses | p99 latency |
|---|---|---|
| Redis | 0.21–0.44 s | ≤ 383 ms |
| SQLite | 0.34–0.86 s | ≤ 430 ms |
| PostgreSQL | 0.36–0.84 s | ≤ 793 ms |
| Memory (1 worker) | 0.18–0.24 s | ≤ 203 ms |

(All on one 4-core container that was also running the load generator and the databases.
These numbers show the burst is absorbed in under a second. They are not a benchmark.)

### 4.3 What the broken deployments show
* **memory × 4 workers.** Every process has its own copy of the 50 seats, so up to 4 users
  per seat were told "you hold it": 200 winners for 50 seats. The checker found 4,532
  violations. **Process-local locks do not protect a multi-process or multi-server
  deployment.** The source of truth has to be shared.
* **naive Postgres** (`SELECT` to check, then a separate `UPDATE`): even on a real ACID
  database, a check-then-write split across two statements gave seat 1 to 2 users, and 62
  holds to 50 seats. **Being in a database is not enough. The check and the write must be
  one atomic, guarded statement or a locked transaction.**

---

## 5. Bugs the tests found (and fixed)

1. **Redis: seat 0 meant "any seat".** `seat_id or 0` turned `seat_id=0` into "give me any
   seat". Caught by the functional test `test_unknown_seat[redis-0]`. Fixed with an explicit
   `'any'` marker.
2. **Timestamps taken before the lock (affected SQLite, PostgreSQL and Redis).** The
   HTTP chaos run flagged I5 on seat 38. The audit log showed u305's hold stamped
   *t*=632.043, while u310's release was stamped *t*=632.139: about 95 ms *later*, yet it
   committed *first*. Each request read the app clock **before** waiting for a database
   connection, so a request that queued longer carried an older timestamp.
   *Safety impact:* nobody held the seat at the same time as anyone else, so there was no
   double booking. But with several app servers whose clocks drift, a server running
   fast would treat a still-valid hold as expired and **take the seat before the user's
   2 minutes were up**.
   *Fix:* read "now" from the data source **after** owning the seat: Postgres
   `clock_timestamp()` after `FOR UPDATE`, Redis `TIME` inside the Lua script, SQLite after
   `BEGIN IMMEDIATE`. Layer 4 was added to reproduce it: before the fix, 5 of 8 runs failed
   (SQLite 96/64, Redis 20/18, Postgres 2 violations); after it, 0.
3. **Redis connection pool failed fast under the burst.** 300 of 500 requests got
   `MaxConnectionsError`. There were still no double holds; this was an availability bug.
   Fixed with a blocking pool, so callers wait for a connection.
4. **Test-harness bugs.** These were caught because every result was reconciled against the
   server's audit log:
   * The chaos test stamped a release with `clock.now()` *after* `await`, while time had
     moved. `release` now returns the time the server applied it.
   * The HTTP chaos client double-counted responses on idle rounds.
   * Idle keep-alive connections were dropped (`ReadError`). Fixed with
     `--timeout-keep-alive 60`.

---

## 6. Why this is a proof, not just "the tests were green"

1. **Argument by construction.** In every correct store, the only code path that can change
   a seat runs under exclusive ownership of that seat (asyncio lock, SQLite write lock,
   Postgres row lock, or a single-threaded Redis script). It re-checks "free at *t*" while
   it owns the seat. Two holders would need two owners at once, which these primitives rule
   out.
2. **Defense in depth.** Even if application logic were wrong, `bookings.seat_id` is a
   primary key (SQL) or `HSETNX` (Redis), so the data source itself refuses a second booking.
3. **Evidence.** 118 tests plus 96 multi-process HTTP runs with 500 simultaneous users,
   including both expiry boundaries (exactly at and 1 ms before), with I1–I8 checked
   against the audit log **and** every client's view: 0 violations.
4. **The tests have teeth.** The same checks applied to two realistic wrong
   implementations reported 4,532 and 86 violations. A test suite that cannot fail proves
   nothing; this one fails exactly when it should.

---

## 7. Recommendation and production notes

* **Use PostgreSQL** as the system of record: durable, multi-server, row-level locking,
  database-enforced uniqueness. **Redis** is the fastest and also correct, but enable
  AOF (`appendfsync everysec` or `always`) or write bookings through to SQL. Without that, a
  crash can lose recent bookings, which loses data but still never double-books. SQLite is
  fine for single-host deployments. The memory store is for demos and tests only.
* Use the data source's clock (already implemented) so app-server clock drift cannot shorten
  a hold.
* Put a rate limiter or queue in front of `POST /holds`. Under load, 90% of requests are
  correct 409s. A waiting room improves UX but is not needed for correctness.
* Possible extensions: multiple events (`event_id` column / key prefix), a per-user hold
  limit (a unique partial index on `(event_id, user_id) WHERE status='held'`), and an
  optional sweeper purely for display or analytics.

## 8. Reproduce

```bash
./scripts/run_all.sh
```

```bash
REPEAT=3 python -m loadtest.run_matrix
```

The second command reruns only the HTTP matrix.
