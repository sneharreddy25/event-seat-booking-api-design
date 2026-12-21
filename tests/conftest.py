import asyncio
import os
import tempfile

import pytest

from app import invariants
from app.models import FakeClock
from app.stores import make_store

REAL_STORES = ["memory", "sqlite", "postgres", "redis"]
TTL = 120.0


async def build(kind, clock, tmp_path):
    kw = dict(clock=clock, ttl=TTL)
    if kind.endswith("postgres"):
        os.environ["PG_POOL"] = "50"
    if kind == "sqlite":
        os.environ["SQLITE_PATH"] = str(tmp_path / "seats.db")
    if kind == "redis":
        from app.stores.redis_store import RedisStore
        s = RedisStore(prefix="{test}", **kw)
    else:
        s = make_store(kind, **kw)
    await s.setup(reset=True)
    return s


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture(params=REAL_STORES)
async def store(request, clock, tmp_path):
    s = await build(request.param, clock, tmp_path)
    yield s
    await s.close()


async def at_once(coros):
    """Release every coroutine at the same instant; return results/exceptions in order."""
    gate = asyncio.Event()

    async def wrap(c):
        await gate.wait()
        try:
            return await c
        except Exception as e:  # noqa: BLE001
            return e

    tasks = [asyncio.create_task(wrap(c)) for c in coros]
    await asyncio.sleep(0)
    gate.set()
    return await asyncio.gather(*tasks)


async def violations(store, client_confirms=None, client_holds=None):
    return invariants.check(await store.bookings(), await store.hold_history(),
                            await store.seats(), store.total_seats,
                            client_confirms, client_holds)
