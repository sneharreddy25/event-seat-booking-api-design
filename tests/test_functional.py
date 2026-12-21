"""Behavioural contract, run identically against every data source."""
import pytest

from app.models import (HoldAlreadyConfirmed, HoldExpired, HoldNotFound, HoldReleased,
                        NotHoldOwner, SeatNotFound, SeatUnavailable, SoldOut)
from tests.conftest import TTL, violations


async def test_hold_specific_seat_and_conflict(store):
    h = await store.hold("alice", 7)
    assert h.seat_id == 7 and h.expires_at - h.acquired_at == TTL
    with pytest.raises(SeatUnavailable):
        await store.hold("bob", 7)
    seat7 = [s for s in await store.seats() if s.seat_id == 7][0]
    assert seat7.status == "held" and seat7.user_id == "alice"


async def test_hold_any_fills_all_50_then_sold_out(store):
    got = [ (await store.hold(f"u{i}")).seat_id for i in range(50)]
    assert sorted(got) == list(range(1, 51))
    with pytest.raises(SoldOut):
        await store.hold("late")


@pytest.mark.parametrize("seat", [0, 51, 9999])
async def test_unknown_seat(store, seat):
    with pytest.raises(SeatNotFound):
        await store.hold("alice", seat)


async def test_confirm_and_idempotent_reconfirm(store):
    h = await store.hold("alice", 3)
    b1 = await store.confirm(h.hold_id, "alice")
    b2 = await store.confirm(h.hold_id, "alice")  # double click / client retry
    assert b1.seat_id == b2.seat_id == 3 and b1.hold_id == b2.hold_id
    assert len(await store.bookings()) == 1


async def test_only_owner_can_confirm_or_release(store):
    h = await store.hold("alice", 3)
    with pytest.raises(NotHoldOwner):
        await store.confirm(h.hold_id, "mallory")
    with pytest.raises(NotHoldOwner):
        await store.release(h.hold_id, "mallory")
    assert await store.bookings() == []


async def test_confirm_just_before_expiry_succeeds(store, clock):
    h = await store.hold("alice", 1)
    clock.advance(TTL - 0.001)
    assert (await store.confirm(h.hold_id, "alice")).seat_id == 1


async def test_confirm_exactly_at_expiry_fails(store, clock):
    h = await store.hold("alice", 1)
    clock.advance(TTL)  # boundary: hold is valid on [acquired, expires)
    with pytest.raises(HoldExpired):
        await store.confirm(h.hold_id, "alice")


async def test_expired_hold_is_taken_over_and_old_holder_cannot_confirm(store, clock):
    a = await store.hold("alice", 5)
    clock.advance(TTL + 1)
    b = await store.hold("bob", 5)  # lazy expiry: no background job needed
    with pytest.raises(HoldExpired):
        await store.confirm(a.hold_id, "alice")
    assert (await store.confirm(b.hold_id, "bob")).user_id == "bob"
    assert await violations(store) == []


async def test_expired_seat_shows_available(store, clock):
    await store.hold("alice", 5)
    clock.advance(TTL)
    assert [s for s in await store.seats() if s.seat_id == 5][0].status == "available"


async def test_release_frees_seat(store):
    h = await store.hold("alice", 9)
    await store.release(h.hold_id, "alice")
    await store.release(h.hold_id, "alice")  # idempotent
    with pytest.raises(HoldReleased):
        await store.confirm(h.hold_id, "alice")
    assert (await store.hold("bob", 9)).user_id == "bob"


async def test_cannot_release_confirmed(store):
    h = await store.hold("alice", 9)
    await store.confirm(h.hold_id, "alice")
    with pytest.raises(HoldAlreadyConfirmed):
        await store.release(h.hold_id, "alice")


async def test_confirmed_seat_never_expires(store, clock):
    h = await store.hold("alice", 2)
    await store.confirm(h.hold_id, "alice")
    clock.advance(TTL * 100)
    with pytest.raises(SeatUnavailable):
        await store.hold("bob", 2)
    with pytest.raises(SoldOut):
        for i in range(60):
            await store.hold(f"u{i}")


async def test_unknown_hold(store):
    with pytest.raises(HoldNotFound):
        await store.confirm("nope", "alice")
