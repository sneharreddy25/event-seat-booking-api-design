"""Multi-process HTTP load generator + verifier.

500 virtual users are split across CLIENT_PROCS OS processes. Every process sleeps until
the same wall-clock instant T0 and then fires all of its requests at once, so the server
really receives 500 requests inside the same second (we measure and report the spread).
"""
from __future__ import annotations

import asyncio
import multiprocessing as mp
import random
import statistics
import time

import httpx

CLIENT_PROCS = 4
INF = float("inf")


# ----------------------------------------------------------------------------- burst
def _proc_burst(args):
    base, t0, specs = args

    async def main():
        limits = httpx.Limits(max_connections=len(specs) + 10, max_keepalive_connections=0)
        async with httpx.AsyncClient(base_url=base, limits=limits, timeout=60) as c:
            async def one(idx, method, path, body):
                t_send = time.time()
                try:
                    r = await c.request(method, path, json=body)
                    data = r.json() if r.content else None
                    return idx, r.status_code, data, t_send, time.time()
                except Exception as e:  # noqa: BLE001
                    return idx, 0, {"error": repr(e)}, t_send, time.time()

            delay = t0 - time.time()
            if delay > 0:
                await asyncio.sleep(delay)
            return await asyncio.gather(*(one(*s) for s in specs))

    return asyncio.run(main())


def burst(base: str, specs: list[tuple], procs: int = CLIENT_PROCS, lead: float = 1.0):
    """specs: [(method, path, json)] -> list of (status, json, t_send, t_done) in order."""
    indexed = [(i, *s) for i, s in enumerate(specs)]
    chunks = [indexed[k::procs] for k in range(procs)]
    t0 = time.time() + lead
    with mp.get_context("fork").Pool(procs) as pool:
        parts = pool.map(_proc_burst, [(base, t0, ch) for ch in chunks if ch])
    out = [None] * len(specs)
    for part in parts:
        for idx, st, data, ts, td in part:
            out[idx] = (st, data, ts, td)
    return out


def timing(res):
    if not res:
        return {}
    sends = [r[2] for r in res]
    lat = sorted((r[3] - r[2]) * 1000 for r in res)
    return dict(n=len(res), send_spread_ms=round((max(sends) - min(sends)) * 1000, 1),
                all_done_ms=round((max(r[3] for r in res) - min(sends)) * 1000, 1),
                p50_ms=round(statistics.median(lat), 1),
                p99_ms=round(lat[int(len(lat) * 0.99) - 1], 1))


def counts(res):
    c: dict[str, int] = {}
    for st, data, *_ in res:
        k = str(st) + ("" if st < 300 else ":" + str((data or {}).get("error", "?")))
        c[k] = c.get(k, 0) + 1
    return dict(sorted(c.items()))


def ok(res, code):
    return [d for st, d, *_ in res if st == code]


def as_holds(hs, ended=None):
    return [dict(seat_id=h["seat_id"], user_id=h["user_id"], acquired_at=h["acquired_at"],
                 expires_at=h["expires_at"], **({"ended_at": ended} if ended else {}))
            for h in hs]


# ----------------------------------------------------------------------------- scenarios
def s_same_seat(base, users, ttl):
    res = burst(base, [("POST", "/holds", {"user_id": f"u{i}", "seat_id": 1})
                       for i in range(users)])
    holds = ok(res, 201)
    return dict(timing=timing(res), responses=counts(res), expected="exactly 1 x 201",
                passed_expectation=len(holds) == 1), [], as_holds(holds)


def s_any_seat(base, users, ttl):
    res = burst(base, [("POST", "/holds", {"user_id": f"u{i}"}) for i in range(users)])
    holds = ok(res, 201)
    seats = sorted(h["seat_id"] for h in holds)
    return dict(timing=timing(res), responses=counts(res), expected="50 x 201, seats 1..50",
                passed_expectation=seats == list(range(1, 51))), [], as_holds(holds)


def s_random_seat(base, users, ttl):
    rnd = random.Random(42)
    picks = [rnd.randint(1, 50) for _ in range(users)]
    res = burst(base, [("POST", "/holds", {"user_id": f"u{i}", "seat_id": s})
                       for i, s in enumerate(picks)])
    holds = ok(res, 201)
    return dict(timing=timing(res), responses=counts(res),
                expected=f"{len(set(picks))} x 201 (one per distinct seat requested)",
                passed_expectation=len(holds) == len(set(picks))), [], as_holds(holds)


def s_full_flow(base, users, ttl):
    r1 = burst(base, [("POST", "/holds", {"user_id": f"u{i}"}) for i in range(users)])
    holds = ok(r1, 201)
    # every winner confirms twice at once (double-click) -> idempotent
    r2 = burst(base, [("POST", f"/holds/{h['hold_id']}/confirm", {"user_id": h["user_id"]})
                      for h in holds for _ in range(2)])
    books = ok(r2, 200)
    return dict(timing=timing(r1), confirm_timing=timing(r2), holds=counts(r1),
                confirms=counts(r2), expected="50 holds, 100 confirm calls all 200, 50 bookings",
                passed_expectation=len(holds) == 50 and len(books) == 100), \
        books, as_holds(holds, INF)


def s_expiry_race(base, users, ttl):
    """Wave A grabs all seats and walks away. Right at expiry A's late confirms race 500 new
    users. Expected: A gets 410 hold_expired, exactly 50 B users win, B confirms all succeed."""
    ra = burst(base, [("POST", "/holds", {"user_id": f"a{i}"}) for i in range(users)])
    a = ok(ra, 201)
    if not a:
        return dict(expected="wave A got seats", passed_expectation=False,
                    wave_a=counts(ra)), [], []
    expire_at = max(h["expires_at"] for h in a)
    lead = max(0.05, expire_at - time.time() + 0.02)   # fire ~20 ms after expiry
    specs = [("POST", f"/holds/{h['hold_id']}/confirm", {"user_id": h["user_id"]}) for h in a]
    specs += [("POST", "/holds", {"user_id": f"b{i}"}) for i in range(users)]
    race = burst(base, specs, lead=lead)
    a_late, b = race[:len(a)], race[len(a):]
    bh = ok(b, 201)
    rc = burst(base, [("POST", f"/holds/{h['hold_id']}/confirm", {"user_id": h["user_id"]})
                      for h in bh])
    books = ok(rc, 200) + ok(a_late, 200)
    passed = (len(a) == 50 and not ok(a_late, 200) and len(bh) == 50
              and len(ok(rc, 200)) == 50)
    return dict(timing=timing(race), wave_a=counts(ra), race_late_confirms=counts(a_late),
                race_new_holds=counts(b), b_confirms=counts(rc),
                expected="A late confirms all 410; 50 B holds; 50 B confirms",
                passed_expectation=passed), books, as_holds(a) + as_holds(bh, INF)


def _proc_chaos(args):
    base, t0, users, duration, seed = args
    rnd = random.Random(seed)
    holds, confirms, stats = [], [], {}

    async def user(c, uid):
        mine = None
        end = t0 + duration
        while time.time() < end:
            await asyncio.sleep(rnd.uniform(0, 0.3))
            r = None
            try:
                if mine is None:
                    body = {"user_id": uid}
                    if rnd.random() < 0.5:
                        body["seat_id"] = rnd.randint(1, 50)
                    r = await c.post("/holds", json=body)
                    if r.status_code == 201:
                        mine = r.json()
                        mine["rec"] = dict(seat_id=mine["seat_id"], user_id=uid,
                                           acquired_at=mine["acquired_at"],
                                           expires_at=mine["expires_at"])
                        holds.append(mine["rec"])
                else:
                    roll = rnd.random()
                    if roll < 0.15:
                        r = await c.post(f"/holds/{mine['hold_id']}/confirm", json={"user_id": uid})
                        if r.status_code == 200:
                            confirms.append(dict(seat_id=r.json()["seat_id"], user_id=uid))
                            mine["rec"]["ended_at"] = INF
                            return
                        mine = None
                    elif roll < 0.30:
                        r = await c.post(f"/holds/{mine['hold_id']}/release", json={"user_id": uid})
                        if r.status_code == 200:
                            mine["rec"]["ended_at"] = r.json()["released_at"]
                        mine = None
                    else:  # dawdle; the hold may expire under us -> later confirm gets 410
                        pass
                if r is not None:  # dawdling makes no request
                    k = str(r.status_code)
                    stats[k] = stats.get(k, 0) + 1
            except Exception as e:  # noqa: BLE001
                stats["exc:" + type(e).__name__] = stats.get("exc:" + type(e).__name__, 0) + 1

    async def main():
        async with httpx.AsyncClient(base_url=base, timeout=60,
                                     limits=httpx.Limits(max_connections=len(users))) as c:
            await asyncio.sleep(max(0, t0 - time.time()))
            await asyncio.gather(*(user(c, u) for u in users))

    asyncio.run(main())
    return holds, confirms, stats


def s_chaos(base, users, ttl, duration=10.0):
    ids = [f"u{i}" for i in range(users)]
    t0 = time.time() + 1
    with mp.get_context("fork").Pool(CLIENT_PROCS) as pool:
        parts = pool.map(_proc_chaos, [(base, t0, ids[k::CLIENT_PROCS], duration, k)
                                       for k in range(CLIENT_PROCS)])
    holds, confirms, stats = [], [], {}
    for h, c, s in parts:
        holds += h
        confirms += c
        for k, v in s.items():
            stats[k] = stats.get(k, 0) + v
    return dict(duration_s=duration, requests=sum(v for k, v in stats.items()),
                responses=dict(sorted(stats.items())), holds_granted=len(holds),
                confirmed=len(confirms), expected="invariants hold under churn",
                passed_expectation=True), confirms, holds


SCENARIOS = dict(same_seat=s_same_seat, any_seat=s_any_seat, random_seat=s_random_seat,
                 full_flow=s_full_flow, expiry_race=s_expiry_race, chaos=s_chaos)
