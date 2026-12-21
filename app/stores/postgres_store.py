"""PostgreSQL store – the recommended production backend.

* Specific seat:   `SELECT ... FOR UPDATE` (row lock), then a guarded
  `UPDATE ... WHERE seat_id=$1 AND <free at t>` – only one transaction can own the row.
* Time:            t = clock_timestamp() of the DATABASE, read after the lock is held, so
  timestamps follow commit order and app-server clock skew is irrelevant.
* Any seat:        `SELECT ... FOR UPDATE SKIP LOCKED LIMIT 1` – 500 callers fan out
  over different free rows instead of queueing on the same one.
* bookings.seat_id PRIMARY KEY – the database rejects a double booking even if the
  application logic were wrong.
"""
from __future__ import annotations

import os
from typing import Optional

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.models import (Booking, Hold, HoldRecord, SeatNotFound, SeatUnavailable, SeatView,
                        SoldOut, diagnose_confirm_failure, diagnose_release_failure)
from app.stores.base import SeatStore

DSN = os.environ.get("PG_DSN", "postgresql://postgres:postgres@localhost:5432/seats")

SCHEMA = """
CREATE TABLE IF NOT EXISTS seats (
  seat_id    INTEGER PRIMARY KEY,
  status     TEXT NOT NULL CHECK (status IN ('available','held','confirmed')),
  hold_id    TEXT,
  user_id    TEXT,
  expires_at DOUBLE PRECISION,
  CHECK (status = 'available' OR hold_id IS NOT NULL)
);
CREATE TABLE IF NOT EXISTS holds (
  hold_id TEXT PRIMARY KEY, seat_id INTEGER NOT NULL REFERENCES seats(seat_id),
  user_id TEXT NOT NULL, acquired_at DOUBLE PRECISION NOT NULL,
  expires_at DOUBLE PRECISION NOT NULL, status TEXT NOT NULL,
  confirmed_at DOUBLE PRECISION, released_at DOUBLE PRECISION
);
CREATE TABLE IF NOT EXISTS bookings (
  seat_id INTEGER PRIMARY KEY REFERENCES seats(seat_id),
  hold_id TEXT NOT NULL UNIQUE REFERENCES holds(hold_id),
  user_id TEXT NOT NULL, confirmed_at DOUBLE PRECISION NOT NULL
);
"""

FREE = "(status = 'available' OR (status = 'held' AND expires_at <= %(now)s))"


class PostgresStore(SeatStore):
    name = "postgres"

    def __init__(self, dsn: str = DSN, pool_size: int = 20, **kw):
        super().__init__(**kw)
        self.dsn = dsn
        self.pool_size = pool_size
        self.pool: Optional[AsyncConnectionPool] = None

    async def setup(self, reset: bool = False) -> None:
        if self.pool is None:
            self.pool = AsyncConnectionPool(self.dsn, min_size=2, max_size=self.pool_size,
                                            kwargs={"row_factory": dict_row}, open=False)
            await self.pool.open(wait=True)
        async with self.pool.connection() as c:
            await c.execute("SELECT pg_advisory_xact_lock(42)")  # serialise concurrent setups
            if reset:
                await c.execute("DROP TABLE IF EXISTS bookings, holds, seats")
            await c.execute(SCHEMA)
            for i in range(1, self.total_seats + 1):
                await c.execute("INSERT INTO seats(seat_id, status) VALUES (%s,'available') "
                                "ON CONFLICT DO NOTHING", (i,))

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()
            self.pool = None

    # 'now' = DB clock, read AFTER the row lock is held (or the injected test clock).
    NOW = "COALESCE(%(now)s::float8, extract(epoch from clock_timestamp())::float8)"

    def _p(self, **kw):
        return dict(now=None if self.source_clock else self.clock.now(), ttl=self.ttl, **kw)

    async def _rec(self, c, hold_id):
        r = await (await c.execute("SELECT * FROM holds WHERE hold_id=%s", (hold_id,))).fetchone()
        return HoldRecord(**r) if r else None

    # ------------------------------------------------------------------ hold
    async def hold(self, user_id: str, seat_id: Optional[int] = None) -> Hold:
        p = self._p(hid=self.new_hold_id(), uid=user_id, sid=seat_id)
        free_now = FREE.replace("%(now)s", self.NOW)
        async with self.pool.connection() as c:
            async with c.transaction():
                # 1) lock a row
                if seat_id is None:
                    # SKIP LOCKED: 500 callers fan out over different free seats
                    row = await (await c.execute(
                        f"SELECT seat_id FROM seats WHERE {free_now} ORDER BY seat_id "
                        f"LIMIT 1 FOR UPDATE SKIP LOCKED", p)).fetchone()
                    if row is None:
                        raise SoldOut("no seats left")
                    p["sid"] = row["seat_id"]
                else:
                    row = await (await c.execute(
                        "SELECT seat_id FROM seats WHERE seat_id=%(sid)s FOR UPDATE", p)).fetchone()
                    if row is None:
                        raise SeatNotFound(str(seat_id))
                # 2) guarded write, timestamped now that we own the row
                row = await (await c.execute(
                    f"""UPDATE seats SET status='held', hold_id=%(hid)s, user_id=%(uid)s,
                               expires_at = t.now + %(ttl)s
                        FROM (SELECT {self.NOW} AS now) t
                        WHERE seat_id=%(sid)s
                          AND (status='available' OR (status='held' AND expires_at <= t.now))
                        RETURNING t.now""", p)).fetchone()
                if row is None:
                    raise SeatUnavailable(str(p["sid"]))
                now = row["now"]
                await c.execute("INSERT INTO holds VALUES (%s,%s,%s,%s,%s,'held',NULL,NULL)",
                                (p["hid"], p["sid"], user_id, now, now + self.ttl))
        return Hold(p["hid"], p["sid"], user_id, now, now + self.ttl)

    async def _lock_by_hold(self, c, p):
        await c.execute("SELECT seat_id FROM seats WHERE hold_id=%(hid)s FOR UPDATE", p)

    # ------------------------------------------------------------------ confirm
    async def confirm(self, hold_id: str, user_id: str) -> Booking:
        p = self._p(hid=hold_id, uid=user_id)
        async with self.pool.connection() as c:
            async with c.transaction():
                await self._lock_by_hold(c, p)
                row = await (await c.execute(
                    f"""UPDATE seats SET status='confirmed' FROM (SELECT {self.NOW} AS now) t
                        WHERE hold_id=%(hid)s AND user_id=%(uid)s AND status='held'
                          AND expires_at > t.now RETURNING seat_id, t.now""", p)).fetchone()
                if row:
                    await c.execute("INSERT INTO bookings VALUES (%s,%s,%s,%s)",
                                    (row["seat_id"], hold_id, user_id, row["now"]))
                    await c.execute("UPDATE holds SET status='confirmed', confirmed_at=%s "
                                    "WHERE hold_id=%s", (row["now"], hold_id))
                    return Booking(row["seat_id"], hold_id, user_id, row["now"])
            rec = await self._rec(c, hold_id)
            if diagnose_confirm_failure(rec, user_id, None) == "confirmed":
                b = await (await c.execute("SELECT * FROM bookings WHERE hold_id=%s",
                                           (hold_id,))).fetchone()
                return Booking(**b)

    # ------------------------------------------------------------------ release
    async def release(self, hold_id: str, user_id: str) -> float:
        p = self._p(hid=hold_id, uid=user_id)
        async with self.pool.connection() as c:
            async with c.transaction():
                await self._lock_by_hold(c, p)
                row = await (await c.execute(
                    f"""UPDATE seats SET status='available', hold_id=NULL, user_id=NULL,
                               expires_at=NULL
                        FROM (SELECT {self.NOW} AS now) t
                        WHERE hold_id=%(hid)s AND user_id=%(uid)s AND status='held'
                          AND expires_at > t.now RETURNING t.now""", p)).fetchone()
                if row:
                    await c.execute("UPDATE holds SET status='released', released_at=%s "
                                    "WHERE hold_id=%s", (row["now"], hold_id))
                    return row["now"]
            return diagnose_release_failure(await self._rec(c, hold_id), user_id, None)

    # ------------------------------------------------------------------ reads
    async def seats(self) -> list[SeatView]:
        async with self.pool.connection() as c:
            now = self.clock.now() if not self.source_clock else (await (await c.execute(
                "SELECT extract(epoch from clock_timestamp())::float8 AS t")).fetchone())["t"]
            rows = await (await c.execute("SELECT * FROM seats ORDER BY seat_id")).fetchall()
        out = []
        for r in rows:
            if r["status"] == "confirmed":
                out.append(SeatView(r["seat_id"], "confirmed", r["user_id"]))
            elif r["status"] == "held" and r["expires_at"] > now:
                out.append(SeatView(r["seat_id"], "held", r["user_id"], r["expires_at"]))
            else:
                out.append(SeatView(r["seat_id"], "available"))
        return out

    async def bookings(self) -> list[Booking]:
        async with self.pool.connection() as c:
            rows = await (await c.execute("SELECT * FROM bookings ORDER BY seat_id")).fetchall()
        return [Booking(**r) for r in rows]

    async def hold_history(self) -> list[HoldRecord]:
        async with self.pool.connection() as c:
            rows = await (await c.execute("SELECT * FROM holds")).fetchall()
        return [HoldRecord(**r) for r in rows]


class NaivePostgresStore(PostgresStore):
    """NEGATIVE CONTROL – the classic bug: SELECT to check, then UPDATE unconditionally,
    in separate statements without a lock. Real database, real race."""

    name = "naive-postgres"

    async def hold(self, user_id: str, seat_id: Optional[int] = None) -> Hold:
        now = self.clock.now()
        hid, exp = self.new_hold_id(), now + self.ttl
        async with self.pool.connection() as c:
            r = await (await c.execute(f"SELECT seat_id FROM seats WHERE seat_id=%(sid)s "
                                       f"AND {FREE}", dict(sid=seat_id, now=now))).fetchone()
            if r is None:
                raise SeatUnavailable(str(seat_id))
            await c.execute("UPDATE seats SET status='held', hold_id=%s, user_id=%s, "
                            "expires_at=%s WHERE seat_id=%s", (hid, user_id, exp, seat_id))
            await c.execute("INSERT INTO holds VALUES (%s,%s,%s,%s,%s,'held',NULL,NULL)",
                            (hid, seat_id, user_id, now, exp))
        return Hold(hid, seat_id, user_id, now, exp)
