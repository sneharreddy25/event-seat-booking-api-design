"""Run every HTTP scenario against every data source with real uvicorn worker processes,
then verify invariants from the server's state + what every client was told.

    python -m loadtest.run_matrix                # full matrix
    python -m loadtest.run_matrix postgres redis # subset
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time

import httpx

from app import invariants
from app.models import Booking, HoldRecord, SeatView
from app.stores import make_store
from loadtest.blast import SCENARIOS

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
USERS = 500
TTL = dict(same_seat=120, any_seat=120, random_seat=120, full_flow=120, expiry_race=3, chaos=2)

ALL = list(SCENARIOS)
REPEAT = int(os.environ.get("REPEAT", 1))
# (label, STORE, uvicorn workers, note, scenarios)
TARGETS = [
    ("memory-1w", "memory", 1, "single process, asyncio lock", ALL),
    ("sqlite-4w", "sqlite", 4, "4 processes sharing one SQLite file", ALL),
    ("postgres-4w", "postgres", 4, "4 processes sharing PostgreSQL", ALL),
    ("redis-4w", "redis", 4, "4 processes sharing Redis", ALL),
    ("memory-4w", "memory", 4, "MISUSE: 4 processes, each with its own memory", ALL),
    # the naive store only implements 'hold a specific seat'
    ("naive-postgres-4w", "naive-postgres", 4, "NEGATIVE CONTROL: check-then-write",
     ["same_seat", "random_seat"]),
]


def reset(kind, env):
    os.environ.update(env)
    async def go():
        s = make_store(kind)
        await s.setup(reset=True)
        await s.close()
    if kind != "memory" and kind != "naive-memory":
        asyncio.run(go())


def start(kind, workers, ttl, env):
    e = {**os.environ, **env, "STORE": kind, "HOLD_TTL_SECONDS": str(ttl)}
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(PORT),
                          "--workers", str(workers), "--log-level", "warning", "--timeout-keep-alive", "60",
                          "--backlog", "4096"], env=e)
    for _ in range(200):
        try:
            if httpx.get(BASE + "/health", timeout=1).status_code == 200:
                time.sleep(0.5 if workers > 1 else 0.1)
                return p
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.1)
    p.kill()
    raise RuntimeError("server did not start")


def verify(confirms, holds):
    g = lambda p: httpx.get(BASE + p, timeout=30).json()  # noqa: E731
    bookings = [Booking(**b) for b in g("/bookings")]
    hist = [HoldRecord(**h) for h in g("/admin/holds")]
    seats = [SeatView(**s) for s in g("/seats")]
    v = invariants.check(bookings, hist, seats, 50, confirms, holds)
    return dict(bookings=len(bookings), hold_records=len(hist), violations=len(v),
                sample_violations=v[:3])


def main(only):
    env = {"SQLITE_PATH": os.path.abspath("results/loadtest.db"), "PG_POOL": "20"}
    out = []
    for label, kind, workers, note, scen in TARGETS:
        if only and not any(o in label for o in only):
            continue
        for run, name in [(r, n) for n in scen for r in range(1, REPEAT + 1)]:
            fn = SCENARIOS[name]
            reset(kind, env)
            p = start(kind, workers, TTL[name], env)
            try:
                t = time.time()
                result, confirms, holds = fn(BASE, USERS, TTL[name])
                result["wall_s"] = round(time.time() - t, 2)
                result["verify"] = verify(confirms, holds)
            finally:
                p.terminate()
                p.wait(10)
            row = dict(target=label, store=kind, workers=workers, note=note, scenario=name, run=run,
                       **result)
            row["no_double_booking"] = row["verify"]["violations"] == 0
            out.append(row)
            print(f"{label:18} {name:12} #{run} expectation={'OK ' if result['passed_expectation'] else 'MISS'}"
                  f" violations={row['verify']['violations']:4} "
                  f"bookings={row['verify']['bookings']:3} "
                  f"{row.get('timing', {}) or ''} {result.get('responses', '')}", flush=True)
    os.makedirs("results", exist_ok=True)
    path = "results/loadtest.json" if not only else f"results/loadtest-{'-'.join(only)}.json"
    with open(path, "w") as f:
        json.dump(out, f, indent=1, default=str)
    print("wrote", path)


if __name__ == "__main__":
    main(sys.argv[1:])
