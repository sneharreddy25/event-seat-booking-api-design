"""SQLite store. Works across processes on one host: BEGIN IMMEDIATE takes the
database write lock, so check+write is serialised; the guarded UPDATE is the decision."""
from __future__ import annotations

import asyncio
import sqlite3
from typing import Optional

from app.models import (Booking, Hold, HoldRecord, SeatNotFound, SeatUnavailable, SeatView,
                        SoldOut, diagnose_confirm_failure, diagnose_release_failure)
from app.stores.base import SeatStore

SCHEMA = """
CREATE TABLE IF NOT EXISTS seats (
  seat_id    INTEGER PRIMARY KEY,
  status     TEXT NOT NULL CHECK (status IN ('available','held','confirmed')),
  hold_id    TEXT,
  user_id    TEXT,
  expires_at REAL,
  CHECK (status = 'available' OR hold_id IS NOT NULL)
);
CREATE TABLE IF NOT EXISTS holds (
  hold_id TEXT PRIMARY KEY, seat_id INTEGER NOT NULL, user_id TEXT NOT NULL,
  acquired_at REAL NOT NULL, expires_at REAL NOT NULL, status TEXT NOT NULL,
  confirmed_at REAL, released_at REAL
);
-- Defence in depth: the database itself refuses a second booking for a seat.
CREATE TABLE IF NOT EXISTS bookings (
  seat_id INTEGER PRIMARY KEY, hold_id TEXT NOT NULL UNIQUE,
  user_id TEXT NOT NULL, confirmed_at REAL NOT NULL
);
"""

FREE = "(status = 'available' OR (status = 'held' AND expires_at <= :now))"


class SQLiteStore(SeatStore):
    name = "sqlite"

    def __init__(self, path: str = "seats.db", **kw):
        super().__init__(**kw)
        self.path = path

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=60, isolation_level=None)
        c.execute("PRAGMA busy_timeout = 60000")
        c.row_factory = sqlite3.Row
        return c

    async def _run(self, fn, *a):
        return await asyncio.to_thread(fn, *a)

    # ------------------------------------------------------------------ setup
    def _setup(self, reset):
        c = self._conn()
        c.execute("PRAGMA journal_mode=WAL")
        if reset:
            c.executescript("DROP TABLE IF EXISTS seats; DROP TABLE IF EXISTS holds;"
                            "DROP TABLE IF EXISTS bookings;")
        c.executescript(SCHEMA)
        c.execute("BEGIN IMMEDIATE")
        c.executemany("INSERT OR IGNORE INTO seats(seat_id, status) VALUES (?, 'available')",
                      [(i,) for i in range(1, self.total_seats + 1)])
        c.execute("COMMIT")
        c.close()

    async def setup(self, reset: bool = False) -> None:
        await self._run(self._setup, reset)

    # ------------------------------------------------------------------ hold
    def _hold(self, user_id, seat_id):
        hid = self.new_hold_id()
        c = self._conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            now = self.clock.now()  # stamped while holding the write lock
            exp = now + self.ttl
            p = dict(now=now, exp=exp, hid=hid, uid=user_id, sid=seat_id)
            if seat_id is None:
                row = c.execute(
                    f"UPDATE seats SET status='held', hold_id=:hid, user_id=:uid, expires_at=:exp "
                    f"WHERE seat_id = (SELECT seat_id FROM seats WHERE {FREE} "
                    f"ORDER BY seat_id LIMIT 1) RETURNING seat_id", p).fetchone()
            else:
                row = c.execute(
                    f"UPDATE seats SET status='held', hold_id=:hid, user_id=:uid, expires_at=:exp "
                    f"WHERE seat_id = :sid AND {FREE} RETURNING seat_id", p).fetchone()
            if row is None:
                exists = seat_id is None or c.execute(
                    "SELECT 1 FROM seats WHERE seat_id=?", (seat_id,)).fetchone()
                c.execute("ROLLBACK")
                if seat_id is None:
                    raise SoldOut("no seats left")
                raise SeatUnavailable(str(seat_id)) if exists else SeatNotFound(str(seat_id))
            sid = row["seat_id"]
            c.execute("INSERT INTO holds VALUES (?,?,?,?,?, 'held', NULL, NULL)",
                      (hid, sid, user_id, now, exp))
            c.execute("COMMIT")
            return Hold(hid, sid, user_id, now, exp)
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()

    async def hold(self, user_id: str, seat_id: Optional[int] = None) -> Hold:
        return await self._run(self._hold, user_id, seat_id)

    # ------------------------------------------------------------------ confirm
    def _rec(self, c, hold_id):
        r = c.execute("SELECT * FROM holds WHERE hold_id=?", (hold_id,)).fetchone()
        return HoldRecord(**dict(r)) if r else None

    def _confirm(self, hold_id, user_id):
        c = self._conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            now = self.clock.now()  # stamped while holding the write lock
            row = c.execute(
                "UPDATE seats SET status='confirmed' WHERE hold_id=:hid AND user_id=:uid "
                "AND status='held' AND expires_at > :now RETURNING seat_id",
                dict(hid=hold_id, uid=user_id, now=now)).fetchone()
            if row:
                c.execute("INSERT INTO bookings VALUES (?,?,?,?)",
                          (row["seat_id"], hold_id, user_id, now))
                c.execute("UPDATE holds SET status='confirmed', confirmed_at=? WHERE hold_id=?",
                          (now, hold_id))
                c.execute("COMMIT")
                return Booking(row["seat_id"], hold_id, user_id, now)
            rec = self._rec(c, hold_id)
            c.execute("ROLLBACK")
            if diagnose_confirm_failure(rec, user_id, now) == "confirmed":
                b = c.execute("SELECT * FROM bookings WHERE hold_id=?", (hold_id,)).fetchone()
                return Booking(**dict(b))
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()

    async def confirm(self, hold_id: str, user_id: str) -> Booking:
        return await self._run(self._confirm, hold_id, user_id)

    # ------------------------------------------------------------------ release
    def _release(self, hold_id, user_id):
        c = self._conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            now = self.clock.now()  # stamped while holding the write lock
            row = c.execute(
                "UPDATE seats SET status='available', hold_id=NULL, user_id=NULL, expires_at=NULL "
                "WHERE hold_id=:hid AND user_id=:uid AND status='held' AND expires_at > :now "
                "RETURNING seat_id", dict(hid=hold_id, uid=user_id, now=now)).fetchone()
            if row:
                c.execute("UPDATE holds SET status='released', released_at=? WHERE hold_id=?",
                          (now, hold_id))
                c.execute("COMMIT")
                return now
            rec = self._rec(c, hold_id)
            c.execute("ROLLBACK")
            return diagnose_release_failure(rec, user_id, now)
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()

    async def release(self, hold_id: str, user_id: str) -> float:
        return await self._run(self._release, hold_id, user_id)

    # ------------------------------------------------------------------ reads
    def _seats(self, now):
        c = self._conn()
        rows = c.execute("SELECT * FROM seats ORDER BY seat_id").fetchall()
        c.close()
        out = []
        for r in rows:
            if r["status"] == "confirmed":
                out.append(SeatView(r["seat_id"], "confirmed", r["user_id"]))
            elif r["status"] == "held" and r["expires_at"] > now:
                out.append(SeatView(r["seat_id"], "held", r["user_id"], r["expires_at"]))
            else:
                out.append(SeatView(r["seat_id"], "available"))
        return out

    async def seats(self) -> list[SeatView]:
        return await self._run(self._seats, self.clock.now())

    def _select(self, sql, cls):
        c = self._conn()
        rows = c.execute(sql).fetchall()
        c.close()
        return [cls(**dict(r)) for r in rows]

    async def bookings(self) -> list[Booking]:
        return await self._run(self._select, "SELECT * FROM bookings ORDER BY seat_id", Booking)

    async def hold_history(self) -> list[HoldRecord]:
        return await self._run(self._select, "SELECT * FROM holds", HoldRecord)
