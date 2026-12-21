"""The 'proof' checker. Given the final state, the append-only hold log and (optionally)
what clients were told, return every violated invariant. Empty list == no double booking.

I1  each seat has at most one booking               (no double booking – the headline)
I2  each hold produces at most one booking
I3  total bookings <= number of seats
I4  every booking came from a hold that was confirmed by its owner BEFORE it expired
I5  for every seat, holds never overlap in time: a new hold starts only after the previous
    one expired / was released, and nothing follows a confirmed hold
I6  seat table and bookings table agree
I7  clients: no two clients were told "confirmed" for the same seat, and every client that
    was told "confirmed" is the owner recorded in the database (no phantom successes)
I8  clients: no two clients were simultaneously told "you hold seat X"
"""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Iterable, Optional

INF = float("inf")


def check(bookings, holds, seats, total_seats: int,
          client_confirms: Optional[Iterable[dict]] = None,
          client_holds: Optional[Iterable[dict]] = None) -> list[str]:
    v: list[str] = []
    by_hold = {h.hold_id: h for h in holds}

    # I1 / I2 / I3
    for sid, n in Counter(b.seat_id for b in bookings).items():
        if n > 1:
            v.append(f"I1 seat {sid} booked {n} times")
    for hid, n in Counter(b.hold_id for b in bookings).items():
        if n > 1:
            v.append(f"I2 hold {hid} booked {n} times")
    if len(bookings) > total_seats:
        v.append(f"I3 {len(bookings)} bookings > {total_seats} seats")

    # I4
    for b in bookings:
        h = by_hold.get(b.hold_id)
        if h is None:
            v.append(f"I4 booking seat {b.seat_id} has no hold record")
            continue
        if h.seat_id != b.seat_id or h.user_id != b.user_id:
            v.append(f"I4 booking seat {b.seat_id} does not match its hold")
        if not (h.acquired_at <= b.confirmed_at < h.expires_at):
            v.append(f"I4 seat {b.seat_id} confirmed at {b.confirmed_at} outside hold window "
                     f"[{h.acquired_at}, {h.expires_at})")
        if h.status != "confirmed":
            v.append(f"I4 seat {b.seat_id} booking's hold status is {h.status}")

    # I5
    per_seat = defaultdict(list)
    for h in holds:
        per_seat[h.seat_id].append(h)
    for sid, hs in per_seat.items():
        hs.sort(key=lambda h: h.acquired_at)
        confirmed = [h for h in hs if h.status == "confirmed"]
        if len(confirmed) > 1:
            v.append(f"I5 seat {sid} has {len(confirmed)} confirmed holds")
        for a, b in zip(hs, hs[1:]):
            end = INF if a.status == "confirmed" else (a.released_at if a.status == "released"
                                                       else a.expires_at)
            if b.acquired_at < end:
                v.append(f"I5 seat {sid}: hold {b.hold_id[:8]} by {b.user_id} started at "
                         f"{b.acquired_at:.3f} while hold {a.hold_id[:8]} by {a.user_id} "
                         f"was live until {end}")

    # I6
    seat_confirmed = {s.seat_id: s.user_id for s in seats if s.status == "confirmed"}
    booked = {b.seat_id: b.user_id for b in bookings}
    if seat_confirmed != booked:
        v.append(f"I6 seat table {sorted(seat_confirmed)} != bookings {sorted(booked)}")

    # I7
    if client_confirms is not None:
        told = defaultdict(set)
        for c in client_confirms:
            told[c["seat_id"]].add(c["user_id"])
        for sid, users in told.items():
            if len(users) > 1:
                v.append(f"I7 seat {sid}: {len(users)} different users told 'confirmed'")
            elif booked.get(sid) not in users:
                v.append(f"I7 seat {sid}: client told confirmed but DB owner is {booked.get(sid)}")

    # I8
    if client_holds is not None:
        ch = defaultdict(list)
        for h in client_holds:
            ch[h["seat_id"]].append(h)
        for sid, hs in ch.items():
            hs.sort(key=lambda h: h["acquired_at"])
            for a, b in zip(hs, hs[1:]):
                end = a.get("ended_at", a["expires_at"])
                if b["acquired_at"] < end:
                    v.append(f"I8 seat {sid}: users {a['user_id']} and {b['user_id']} were both "
                             f"told they hold it at the same time")
    return v
