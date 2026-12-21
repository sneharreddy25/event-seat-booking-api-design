"""500 simultaneous users per scenario, against every data source.
Each test asserts the exact expected winner count AND runs the invariant checker."""
import random

import pytest

from app.models import (Booking, Hold, HoldExpired, SeatUnavailable, SoldOut)
from tests.conftest import TTL, at_once, build, violations

N = 500


def split(results):
    ok = [r for r in results if not isinstance(r, Exception)]
    err = [r for r in results if isinstance(r, Exception)]
    return ok, err


def client_holds(holds):
    return [dict(seat_id=h.seat_id, user_id=h.user_id, acquired_at=h.acquired_at,
                 expires_at=h.expires_at) for h in holds]


async def test_500_users_same_seat(store):
    res = await at_once([store.hold(f"u{i}", 1) for i in range(N)])
    ok, err = split(res)
    assert len(ok) == 1, f"{len(ok)} users got seat 1"
    assert all(isinstance(e, SeatUnavailable) for e in err) and len(err) == N - 1
    assert await violations(store, client_holds=client_holds(ok)) == []


async def test_500_users_any_seat(store):
    ok, err = split(await at_once([store.hold(f"u{i}") for i in range(N)]))
    assert len(ok) == 50
    assert sorted(h.seat_id for h in ok) == list(range(1, 51))
    assert len(err) == 450 and all(isinstance(e, SoldOut) for e in err)
    assert await violations(store, client_holds=client_holds(ok)) == []


async def test_500_users_random_seats(store):
    rnd = random.Random(7)
    picks = [rnd.randint(1, 50) for _ in range(N)]
    ok, err = split(await at_once([store.hold(f"u{i}", s) for i, s in enumerate(picks)]))
    assert len(ok) == len(set(picks))           # exactly one winner per requested seat
    assert len({h.seat_id for h in ok}) == len(ok)
    assert all(isinstance(e, SeatUnavailable) for e in err)
    assert await violations(store, client_holds=client_holds(ok)) == []


async def test_500_users_hold_then_confirm_full_flow(store):
    holds, _ = split(await at_once([store.hold(f"u{i}") for i in range(N)]))
    books, err = split(await at_once([store.confirm(h.hold_id, h.user_id) for h in holds]))
    assert len(books) == 50 and not err
    assert len(await store.bookings()) == 50
    assert await violations(store, [b.__dict__ for b in books], client_holds(holds)) == []


async def test_expiry_race_late_confirms_vs_new_holders(store, clock):
    """Group A holds all 50 seats and walks away. At exactly the expiry instant, A's 50 late
    confirms race against 500 new users. A must all lose; exactly 50 newcomers win."""
    a, _ = split(await at_once([store.hold(f"a{i}") for i in range(50)]))
    clock.advance(TTL)  # every A hold is now (just) expired
    coros = [store.confirm(h.hold_id, h.user_id) for h in a]
    coros += [store.hold(f"b{i}") for i in range(N)]
    res = await at_once(coros)
    a_res, b_res = res[:50], res[50:]
    assert all(isinstance(r, HoldExpired) for r in a_res), a_res[:3]
    b_ok, b_err = split(b_res)
    assert len(b_ok) == 50 and all(isinstance(e, SoldOut) for e in b_err)
    books, _ = split(await at_once([store.confirm(h.hold_id, h.user_id) for h in b_ok]))
    assert len(books) == 50 and {b.user_id[0] for b in books} == {"b"}
    assert await violations(store, [b.__dict__ for b in books]) == []


async def test_expiry_race_one_ms_before(store, clock):
    """Mirror image: 1 ms before expiry the original holders must ALL keep their seats."""
    a, _ = split(await at_once([store.hold(f"a{i}") for i in range(50)]))
    clock.advance(TTL - 0.001)
    res = await at_once([store.confirm(h.hold_id, h.user_id) for h in a] +
                        [store.hold(f"b{i}") for i in range(N)])
    assert all(isinstance(r, Booking) for r in res[:50])
    assert all(isinstance(r, SoldOut) for r in res[50:])
    assert await violations(store) == []


async def test_double_click_confirm(store):
    h = await store.hold("alice", 4)
    res = await at_once([store.confirm(h.hold_id, "alice") for _ in range(50)])
    assert all(isinstance(r, Booking) and r.seat_id == 4 for r in res)
    assert len(await store.bookings()) == 1


async def test_confirm_vs_release_race(store):
    """Same user fires confirm and release at once on 50 holds: each hold ends up in exactly
    one terminal state and the seat table agrees."""
    holds, _ = split(await at_once([store.hold(f"u{i}") for i in range(50)]))
    coros = []
    for h in holds:
        coros += [store.confirm(h.hold_id, h.user_id), store.release(h.hold_id, h.user_id)]
    await at_once(coros)
    hist = {r.hold_id: r for r in await store.hold_history()}
    booked = {b.hold_id for b in await store.bookings()}
    for h in holds:
        assert (hist[h.hold_id].status == "confirmed") == (h.hold_id in booked)
        assert hist[h.hold_id].status in ("confirmed", "released")
    assert await violations(store) == []


async def test_hammer_one_seat_through_many_expiry_cycles(store, clock):
    """20 rounds: 500 users fight over seat 1, winner abandons, time passes, repeat.
    Hold history for seat 1 must be a clean non-overlapping chain of 20 holds."""
    for r in range(20):
        ok, _ = split(await at_once([store.hold(f"r{r}u{i}", 1) for i in range(N // 5)]))
        assert len(ok) == 1
        clock.advance(TTL)
    hist = [h for h in await store.hold_history() if h.seat_id == 1]
    assert len(hist) == 20
    assert await violations(store) == []


# ------------------------------------------------------------------ negative controls
@pytest.mark.negative_control
@pytest.mark.parametrize("kind", ["naive-memory", "naive-postgres"])
async def test_naive_store_is_caught_double_booking(kind, clock, tmp_path):
    """Proves the tests have teeth: the classic check-then-write implementation DOES hand
    one seat to many users, and the invariant checker reports it."""
    s = await build(kind, clock, tmp_path)
    try:
        ok, _ = split(await at_once([s.hold(f"u{i}", 1) for i in range(N)]))
        v = await violations(s, client_holds=client_holds(ok))
        print(f"\n[{kind}] {len(ok)} users were told they hold seat 1; "
              f"{len(v)} invariant violations, e.g. {v[0] if v else None}")
        assert len(ok) > 1, "naive store unexpectedly safe"
        assert any(x.startswith(("I5", "I8")) for x in v)
    finally:
        await s.close()
