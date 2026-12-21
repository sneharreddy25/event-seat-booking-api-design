from __future__ import annotations

import abc
import uuid
from typing import Optional

from app.models import (DEFAULT_HOLD_TTL, TOTAL_SEATS, Booking, Hold, HoldRecord,
                        SeatView, SystemClock)


class SeatStore(abc.ABC):
    """Contract every data source implements.

    Correctness rule for all implementations: the *decision* (is the seat free?) and
    the *write* (mark it held) must happen in ONE atomic step inside the data source.
    """

    name = "base"
    multi_process_safe = True

    def __init__(self, clock=None, ttl: float = DEFAULT_HOLD_TTL, seats: int = TOTAL_SEATS):
        self.clock = clock or SystemClock()
        self.ttl = ttl
        self.total_seats = seats

    @property
    def source_clock(self) -> bool:
        """True in production: take 'now' from the data source itself, AFTER the seat is
        locked, so timestamps follow commit order and app-server clock skew cannot expire a
        hold early. Tests inject a FakeClock instead to control time."""
        return isinstance(self.clock, SystemClock)

    @staticmethod
    def new_hold_id() -> str:
        return uuid.uuid4().hex

    @abc.abstractmethod
    async def setup(self, reset: bool = False) -> None: ...

    @abc.abstractmethod
    async def hold(self, user_id: str, seat_id: Optional[int] = None) -> Hold:
        """seat_id=None => 'best available' (any free seat)."""

    @abc.abstractmethod
    async def confirm(self, hold_id: str, user_id: str) -> Booking: ...

    @abc.abstractmethod
    async def release(self, hold_id: str, user_id: str) -> float:
        """Returns the server time at which the release took effect."""

    @abc.abstractmethod
    async def seats(self) -> list[SeatView]: ...

    @abc.abstractmethod
    async def bookings(self) -> list[Booking]: ...

    @abc.abstractmethod
    async def hold_history(self) -> list[HoldRecord]: ...

    async def close(self) -> None:
        pass
