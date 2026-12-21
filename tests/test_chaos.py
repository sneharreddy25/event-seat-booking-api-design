"""Randomised, seeded simulation: 500 users x 15 rounds of hold / confirm / release /
abandon / late-confirm, with simulated time jumping (sometimes mid-round) so holds expire
and seats churn. Afterwards the full invariant checker is run using BOTH the database's
audit log and what every client was told."""
import asyncio
import random

import pytest

from app.models import Booking, BookingError, Hold
from tests.conftest import violations

USERS, ROUNDS = 500, 15
INF = float("inf")


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_chaos(store, clock, seed):
    rnd = random.Random(seed)
    mine: dict[str, Hold] = {}          # what each user believes they hold
    client_holds, client_confirms = [], []
    stats = dict(holds=0, confirms=0, releases=0, rejected=0, late=0)

    async def act(user):
        h = mine.get(user)
        try:
            if h is None:
                seat = rnd.randint(1, 50) if rnd.random() < 0.5 else None
                h = await store.hold(user, seat)
                mine[user] = h
                rec = dict(seat_id=h.seat_id, user_id=user, acquired_at=h.acquired_at,
                           expires_at=h.expires_at)
                client_holds.append(rec)
                h.rec = rec
                stats["holds"] += 1
                return
            roll = rnd.random()
            if roll < 0.4:
                if clock.now() >= h.expires_at:
                    stats["late"] += 1
                b = await store.confirm(h.hold_id, user)
                client_confirms.append(dict(seat_id=b.seat_id, user_id=user))
                h.rec["ended_at"] = INF
                stats["confirms"] += 1
                mine[user] = "done"  # booked users stop
            elif roll < 0.6:
                # use the server's timestamp, not clock.now() after the await: time may
                # have moved while we waited (this exact bug was caught by I8)
                h.rec["ended_at"] = await store.release(h.hold_id, user)
                del mine[user]
                stats["releases"] += 1
            # else: abandon -> let it expire
        except BookingError:
            stats["rejected"] += 1
            if h is not None and h != "done":
                mine.pop(user, None)

    async def time_jumper():
        for _ in range(rnd.randint(0, 3)):
            await asyncio.sleep(0)
            clock.advance(rnd.uniform(0, 40))

    for _ in range(ROUNDS):
        active = [u for u in (f"u{i}" for i in range(USERS)) if mine.get(u) != "done"]
        await asyncio.gather(*(act(u) for u in active), time_jumper())
        clock.advance(rnd.uniform(0, 90))

    v = await violations(store, client_confirms, client_holds)
    books = await store.bookings()
    print(f"\n[{store.name} seed={seed}] {stats} bookings={len(books)}")
    assert v == [], v[:5]
    assert len(books) == len(client_confirms) <= 50
