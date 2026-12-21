"""Domain objects, errors and the clock abstraction shared by every store."""
from __future__ import annotations

import time
from dataclasses import dataclass, asdict
from typing import Optional

TOTAL_SEATS = 50
DEFAULT_HOLD_TTL = 120.0  # 2 minutes


# --------------------------------------------------------------------------- clock
class SystemClock:
    def now(self) -> float:
        return time.time()


class FakeClock:
    """Deterministic clock for tests: time only moves when the test says so."""

    def __init__(self, start: float = 1_000_000.0):
        self.t = start

    def now(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


# --------------------------------------------------------------------------- data
@dataclass
class Hold:
    hold_id: str
    seat_id: int
    user_id: str
    acquired_at: float
    expires_at: float

    def to_dict(self):
        return asdict(self)


@dataclass
class Booking:
    seat_id: int
    hold_id: str
    user_id: str
    confirmed_at: float

    def to_dict(self):
        return asdict(self)


@dataclass
class SeatView:
    seat_id: int
    status: str  # available | held | confirmed
    user_id: Optional[str] = None
    expires_at: Optional[float] = None

    def to_dict(self):
        return asdict(self)


@dataclass
class HoldRecord:
    """One row of the append-only hold history (audit log)."""

    hold_id: str
    seat_id: int
    user_id: str
    acquired_at: float
    expires_at: float
    status: str  # held | confirmed | released
    confirmed_at: Optional[float] = None
    released_at: Optional[float] = None


# --------------------------------------------------------------------------- errors
class BookingError(Exception):
    http_status = 400
    code = "error"


class SeatNotFound(BookingError):
    http_status, code = 404, "seat_not_found"


class SeatUnavailable(BookingError):
    http_status, code = 409, "seat_unavailable"


class SoldOut(BookingError):
    http_status, code = 409, "sold_out"


class HoldNotFound(BookingError):
    http_status, code = 404, "hold_not_found"


class NotHoldOwner(BookingError):
    http_status, code = 403, "not_hold_owner"


class HoldExpired(BookingError):
    http_status, code = 410, "hold_expired"


class HoldReleased(BookingError):
    http_status, code = 410, "hold_released"


class HoldAlreadyConfirmed(BookingError):
    http_status, code = 409, "hold_already_confirmed"


def diagnose_confirm_failure(rec: Optional[HoldRecord], user_id: str, now: float):
    """After a conditional write failed, explain *why* (read-only, not part of the
    correctness path – the atomic write already refused the change)."""
    if rec is None:
        raise HoldNotFound("unknown hold")
    if rec.user_id != user_id:
        raise NotHoldOwner("hold belongs to another user")
    if rec.status == "released":
        raise HoldReleased("hold was released")
    if rec.status == "confirmed":
        return "confirmed"  # caller returns the existing booking (idempotent)
    raise HoldExpired("hold expired")


def diagnose_release_failure(rec: Optional[HoldRecord], user_id: str, now: float):
    if rec is None:
        raise HoldNotFound("unknown hold")
    if rec.user_id != user_id:
        raise NotHoldOwner("hold belongs to another user")
    if rec.status == "confirmed":
        raise HoldAlreadyConfirmed("hold already confirmed")
    if rec.status == "released":
        return rec.released_at  # idempotent: report when it really happened
    raise HoldExpired("hold expired")
