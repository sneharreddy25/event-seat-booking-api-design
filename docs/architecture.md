# Architecture

Every seat decision (hold, confirm, release) is made in **one atomic, locked step inside the
data source**, so the number of API processes never affects correctness. These diagrams use
Mermaid, which GitHub draws directly from the text. For the test evidence, see
[REPORT.md](../REPORT.md).

1. [Components](#1-components)
2. [Hold a seat: request flow](#2-hold-a-seat-request-flow)
3. [500 users, one seat: the race](#3-500-users-one-seat-the-race)
4. [Confirm a hold](#4-confirm-a-hold)
5. [Seat lifecycle](#5-seat-lifecycle)
6. [How the proof is checked](#6-how-the-proof-is-checked)
7. [Proposed Azure deployment](#7-proposed-azure-deployment)

---

## 1. Components

The API is stateless. Four interchangeable stores implement one contract (`SeatStore`), and
the `STORE` environment variable picks one.

```mermaid
flowchart TB
    client["Clients<br/>(500 users in the same second)"]

    subgraph api["Seat booking API · app/main.py (FastAPI, N uvicorn workers)"]
        routes["POST /holds<br/>POST /holds/{id}/confirm<br/>POST /holds/{id}/release<br/>GET /seats · GET /bookings"]
        errors["BookingError → HTTP status<br/>409 · 410 · 403 · 404"]
    end

    contract["SeatStore contract<br/>app/stores/base.py<br/>hold · confirm · release<br/>seats · bookings · hold_history"]

    subgraph stores["Data sources (STORE=…)"]
        pg["PostgresStore<br/>SELECT … FOR UPDATE + guarded UPDATE<br/>clock_timestamp() after the lock"]
        rd["RedisStore<br/>one Lua script per operation<br/>Redis TIME inside the script"]
        sq["SQLiteStore<br/>BEGIN IMMEDIATE + guarded UPDATE<br/>clock read after the write lock"]
        mem["MemoryStore<br/>asyncio.Lock<br/>single process only"]
    end

    subgraph backends["Shared state"]
        pgdb[("PostgreSQL<br/>seats · holds · bookings<br/>bookings.seat_id PRIMARY KEY")]
        rddb[("Redis<br/>seat / hold hashes · bookings HSETNX")]
        sqdb[("SQLite file<br/>same schema as PostgreSQL")]
    end

    client -->|HTTP JSON| routes
    routes --> contract
    routes -.-> errors
    contract --> pg & rd & sq & mem
    pg --> pgdb
    rd --> rddb
    sq --> sqdb

    classDef rec fill:#e3efff,stroke:#2563eb,stroke-width:2px
    class pg,pgdb rec
```

PostgreSQL (highlighted) is the recommended system of record. `MemoryStore` is correct only
inside one process: tests with 4 workers handed 200 holds to 50 seats.

---

## 2. Hold a seat: request flow

PostgreSQL path for `POST /holds {"user_id":"alice","seat_id":7}`. The row lock is taken
**before** the time is read, so timestamps always follow commit order.

```mermaid
sequenceDiagram
    autonumber
    actor U as Alice
    participant A as API (any worker)
    participant S as PostgresStore
    participant DB as PostgreSQL

    U->>A: POST /holds {user_id, seat_id: 7}
    A->>S: hold("alice", 7)
    S->>DB: BEGIN
    S->>DB: SELECT seat_id FROM seats WHERE seat_id = 7 FOR UPDATE
    Note over DB: Row 7 is locked.<br/>Other writers to seat 7 wait here.
    S->>DB: UPDATE seats SET status='held', hold_id, user_id,<br/>expires_at = now + 120 s<br/>WHERE seat_id = 7 AND (available OR expired)<br/>RETURNING now  (now = clock_timestamp())
    alt seat was free
        DB-->>S: 1 row, now
        S->>DB: INSERT INTO holds (audit log)
        S->>DB: COMMIT
        S-->>A: Hold {hold_id, acquired_at, expires_at}
        A-->>U: 201 Created
    else seat held by someone else, or confirmed
        DB-->>S: 0 rows
        S->>DB: ROLLBACK
        A-->>U: 409 seat_unavailable
    end
```

For "any seat" (no `seat_id`), step 4 becomes
`SELECT … WHERE free ORDER BY seat_id LIMIT 1 FOR UPDATE SKIP LOCKED`. Concurrent callers then
skip each other's locked rows and spread across different free seats instead of queueing on
one. If no unlocked free seat remains, the API returns `409 sold_out`.

---

## 3. 500 users, one seat: the race

Two of the 500 requests shown. The lock forces them to run one after the other, and the second
re-checks the seat after the first has committed.

```mermaid
sequenceDiagram
    participant A as Request from Alice
    participant DB as PostgreSQL row 7
    participant B as Request from Bob

    par arrive in the same millisecond
        A->>DB: SELECT … FOR UPDATE
    and
        B->>DB: SELECT … FOR UPDATE
    end
    DB-->>A: lock granted
    Note over B,DB: Bob waits for the lock
    A->>DB: guarded UPDATE: seat is free → held by Alice
    A->>DB: COMMIT (lock released)
    DB-->>B: lock granted
    B->>DB: guarded UPDATE: seat is held, not expired → 0 rows
    Note over A,B: Alice 201 · Bob 409<br/>Measured: 1 × 201 and 499 × 409, in every run
```

Redis gives the same result differently: each Lua script runs to completion before any other
command, so the check and the write cannot interleave.

---

## 4. Confirm a hold

Confirm is keyed by `hold_id`, not by seat. When an expired seat is taken over, its `hold_id`
changes, so the previous holder's late confirm cannot match.

```mermaid
sequenceDiagram
    autonumber
    actor U as Alice
    participant A as API
    participant S as PostgresStore
    participant DB as PostgreSQL

    U->>A: POST /holds/{hold_id}/confirm {user_id}
    A->>S: confirm(hold_id, "alice")
    S->>DB: BEGIN
    S->>DB: SELECT … FROM seats WHERE hold_id = $1 FOR UPDATE
    S->>DB: UPDATE seats SET status='confirmed'<br/>WHERE hold_id = $1 AND user_id = 'alice'<br/>AND status='held' AND expires_at > clock_timestamp()
    alt hold valid
        S->>DB: INSERT INTO bookings (seat_id PRIMARY KEY)
        Note over DB: Safety net: a second booking<br/>for the seat is refused here
        S->>DB: UPDATE holds SET status='confirmed'
        S->>DB: COMMIT
        A-->>U: 200 booking
    else no row updated
        S->>DB: ROLLBACK, then read the hold record
        alt already confirmed by Alice
            A-->>U: 200 same booking (idempotent retry)
        else expired or taken over
            A-->>U: 410 hold_expired
        else released
            A-->>U: 410 hold_released
        else another user's hold
            A-->>U: 403 not_hold_owner
        else unknown hold
            A-->>U: 404 hold_not_found
        end
    end
```

---

## 5. Seat lifecycle

A hold is valid on `[acquired_at, acquired_at + 120 s)`. Expiry is lazy: no background job
runs. An expired hold simply counts as free at the next request.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> Available
    Available --> Held: hold (atomic, if free)
    Held --> Confirmed: confirm by owner,<br/>before expires_at
    Held --> Available: release by owner
    Held --> Held: expired, then taken over<br/>by a new hold (new hold_id)
    Held --> Available: expires_at reached<br/>(counted as free on read)
    Confirmed --> [*]

    note right of Confirmed
        Final. Never expires.
        bookings.seat_id is unique.
    end note
```

---

## 6. How the proof is checked

After every test scenario, `app/invariants.py` compares three independent sources of evidence.
Any disagreement is reported as a violation.

```mermaid
flowchart LR
    subgraph evidence["Evidence collected"]
        state[("Final state<br/>seats + bookings")]
        log[("Audit log<br/>every hold ever granted")]
        told["Client view<br/>what each of the 500 users was told"]
    end

    checker{{"Invariant checker<br/>app/invariants.py"}}

    state --> checker
    log --> checker
    told --> checker

    checker --> i1["I1–I3: each seat booked at most once,<br/>≤ 1 booking per hold, ≤ 50 bookings"]
    checker --> i4["I4: booked only by owner,<br/>before expiry"]
    checker --> i5["I5: holds on a seat never<br/>overlap in time"]
    checker --> i6["I6: seat table = bookings table"]
    checker --> i7["I7–I8: no two users told<br/>'confirmed' or 'you hold it' at once"]

    i1 & i4 & i5 & i6 & i7 --> result(["0 violations on every correct store<br/>4,532 and 86 on the two broken controls"])
```

---

## 7. Proposed Azure deployment

This is a **proposal**. It has not been deployed or tested on Azure. All test results come from
a single Linux container running PostgreSQL and Redis locally.

```mermaid
flowchart TB
    users["Ticket buyers"]
    fd["Azure Front Door + WAF<br/>TLS, global entry, attack filtering"]
    apim["Azure API Management<br/>validates user token, rate limits,<br/>waiting room for bursts"]
    aca["Azure Container Apps: booking API<br/>2+ replicas across zones, stateless"]
    pg[("Azure Database for PostgreSQL<br/>Flexible Server, zone-redundant HA<br/>system of record")]

    entra["Microsoft Entra ID<br/>signs in users, issues tokens"]
    kv["Azure Key Vault<br/>DB credentials via managed identity"]
    mon["Azure Monitor / Application Insights<br/>logs, metrics, alerts"]
    redis[("Azure Cache for Redis<br/>optional fast store, persistence on")]

    users --> fd --> apim --> aca --> pg
    entra -->|tokens| apim
    aca -->|secrets| kv
    aca -.->|telemetry| mon
    pg -.->|telemetry| mon
    aca -.->|optional| redis

    classDef rec fill:#e3efff,stroke:#2563eb,stroke-width:2px
    class pg rec
```

Service roles, security gaps and the steps to deploy are in
[azure-deployment.md](azure-deployment.md).

Before this goes live: take `user_id` from the verified token instead of the request body, add
rate limits and a per-user hold limit, protect `/admin/holds`, move the database password to Key
Vault, and rerun the 500-user scenarios against the deployed environment (for example with
Azure Load Testing).
