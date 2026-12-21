"""Real wall-clock, real queueing. TTL is 0.4 s and the Postgres pool is tiny, so requests
wait in a queue before reaching the data source. This reproduces the timestamp-ordering bug
found by the HTTP chaos run: if a store stamps 'now' BEFORE it gets the row lock, a request
that queued longer carries an older timestamp than a change that committed before it, and
the audit log shows a hold starting before the previous one ended (I5)."""
import asyncio
import random
import time

import pytest

from app.models import BookingError, SystemClock
from app.stores import make_store
from app.stores.redis_store import RedisStore
from tests.conftest import violations

INF = float("inf")


@pytest.fixture(params=["memory", "sqlite", "postgres", "redis"])
async def rt_store(request, tmp_path, monkeypatch):
    monkeypatch.setenv("PG_POOL", "4")                       # force queueing
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "rt.db"))
    kw = dict(clock=SystemClock(), ttl=0.4)
    s = RedisStore(prefix="{rt}", **kw) if request.param == "redis" else make_store(request.param, **kw)
    await s.setup(reset=True)
    yield s
    await s.close()


@pytest.mark.parametrize("seed", [1, 2])
async def test_realtime_churn(rt_store, seed):
    s, rnd = rt_store, random.Random(seed)
    client_holds, client_confirms = [], []
    end = time.time() + 3.0

    async def user(uid):
        mine = None
        while time.time() < end:
            await asyncio.sleep(rnd.uniform(0, 0.05))
            try:
                if mine is None:
                    mine = await s.hold(uid, rnd.randint(1, 50) if rnd.random() < .5 else None)
                    mine.rec = dict(seat_id=mine.seat_id, user_id=uid,
                                    acquired_at=mine.acquired_at, expires_at=mine.expires_at)
                    client_holds.append(mine.rec)
                elif rnd.random() < 0.1:
                    b = await s.confirm(mine.hold_id, uid)
                    client_confirms.append(dict(seat_id=b.seat_id, user_id=uid))
                    mine.rec["ended_at"] = INF
                    return
                elif rnd.random() < 0.4:
                    mine.rec["ended_at"] = await s.release(mine.hold_id, uid)
                    mine = None
            except BookingError:
                mine = None

    await asyncio.gather(*(user(f"u{i}") for i in range(300)))
    v = await violations(s, client_confirms, client_holds)
    print(f"\n[{s.name} seed={seed}] holds={len(client_holds)} "
          f"bookings={len(client_confirms)} violations={len(v)}")
    assert v == [], v[:3]
