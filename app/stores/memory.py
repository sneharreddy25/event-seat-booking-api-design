"""In-process store. Correct only inside ONE process (asyncio lock)."""
from __future__ import annotations

import asyncio
from typing import Optional

from app.models import (Booking, Hold, HoldRecord, SeatNotFound, SeatUnavailable, SeatView,
                        SoldOut, diagnose_confirm_failure, diagnose_release_failure)
from app.stores.base import SeatStore


class MemoryStore(SeatStore):
    name = "memory"
    multi_process_safe = False  # each uvicorn worker would have its own copy

    async def setup(self, reset: bool = False) -> None:
        if reset or not hasattr(self, "_seats"):
            # seat_id -> dict(status, hold_id, user_id, expires_at)
            self._seats = {i: {"status": "available", "hold_id": None, "user_id": None,
                               "expires_at": None} for i in range(1, self.total_seats + 1)}
            self._holds: dict[str, HoldRecord] = {}
            self._bookings: dict[int, Booking] = {}
            self._lock = asyncio.Lock()

    def _free(self, s, now) -> bool:
        return s["status"] == "available" or (s["status"] == "held" and s["expires_at"] <= now)

    async def hold(self, user_id: str, seat_id: Optional[int] = None) -> Hold:
        async with self._lock:  # check + write are one critical section
            now = self.clock.now()
            if seat_id is None:
                seat_id = next((i for i, s in self._seats.items() if self._free(s, now)), None)
                if seat_id is None:
                    raise SoldOut("no seats left")
            s = self._seats.get(seat_id)
            if s is None:
                raise SeatNotFound(str(seat_id))
            if not self._free(s, now):
                raise SeatUnavailable(str(seat_id))
            return self._grant(s, seat_id, user_id, now)

    def _grant(self, s, seat_id, user_id, now) -> Hold:
        h = Hold(self.new_hold_id(), seat_id, user_id, now, now + self.ttl)
        s.update(status="held", hold_id=h.hold_id, user_id=user_id, expires_at=h.expires_at)
        self._holds[h.hold_id] = HoldRecord(h.hold_id, seat_id, user_id, now, h.expires_at, "held")
        return h

    async def confirm(self, hold_id: str, user_id: str) -> Booking:
        async with self._lock:
            now = self.clock.now()
            rec = self._holds.get(hold_id)
            s = self._seats.get(rec.seat_id) if rec else None
            if (s and s["status"] == "held" and s["hold_id"] == hold_id
                    and s["user_id"] == user_id and s["expires_at"] > now):
                if rec.seat_id in self._bookings:  # "unique constraint"
                    raise SeatUnavailable("seat already booked")
                s["status"] = "confirmed"
                rec.status, rec.confirmed_at = "confirmed", now
                b = Booking(rec.seat_id, hold_id, user_id, now)
                self._bookings[rec.seat_id] = b
                return b
            if diagnose_confirm_failure(rec, user_id, now) == "confirmed":
                return self._bookings[rec.seat_id]

    async def release(self, hold_id: str, user_id: str) -> float:
        async with self._lock:
            now = self.clock.now()
            rec = self._holds.get(hold_id)
            s = self._seats.get(rec.seat_id) if rec else None
            if (s and s["status"] == "held" and s["hold_id"] == hold_id
                    and s["user_id"] == user_id and s["expires_at"] > now):
                s.update(status="available", hold_id=None, user_id=None, expires_at=None)
                rec.status, rec.released_at = "released", now
                return now
            return diagnose_release_failure(rec, user_id, now)

    async def seats(self) -> list[SeatView]:
        now = self.clock.now()
        out = []
        for i, s in self._seats.items():
            if s["status"] == "confirmed":
                out.append(SeatView(i, "confirmed", s["user_id"]))
            elif s["status"] == "held" and s["expires_at"] > now:
                out.append(SeatView(i, "held", s["user_id"], s["expires_at"]))
            else:
                out.append(SeatView(i, "available"))
        return out

    async def bookings(self) -> list[Booking]:
        return sorted(self._bookings.values(), key=lambda b: b.seat_id)

    async def hold_history(self) -> list[HoldRecord]:
        return list(self._holds.values())


class NaiveMemoryStore(MemoryStore):
    """NEGATIVE CONTROL – deliberately broken. Reads, yields (like a DB round-trip),
    then writes. Exists only to prove the test-suite can detect double-booking."""

    name = "naive-memory"

    async def hold(self, user_id: str, seat_id: Optional[int] = None) -> Hold:
        now = self.clock.now()
        if seat_id is None:
            seat_id = next((i for i, s in self._seats.items() if self._free(s, now)), None)
            if seat_id is None:
                raise SoldOut("no seats left")
        s = self._seats.get(seat_id)
        if s is None:
            raise SeatNotFound(str(seat_id))
        if not self._free(s, now):
            raise SeatUnavailable(str(seat_id))
        await asyncio.sleep(0)  # <- the race window: "SELECT ... ; network ; UPDATE ..."
        return self._grant(s, seat_id, user_id, now)
