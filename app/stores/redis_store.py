"""Redis store. Every state change is a Lua script; Redis runs a script to completion
before serving any other command, so check+write is atomic across all app processes.
All keys share the hash-tag {prefix} so the scripts are Redis-Cluster compatible."""
from __future__ import annotations

import os
from typing import Optional

import redis.asyncio as aioredis

from app.models import (Booking, Hold, HoldRecord, SeatNotFound, SeatUnavailable, SeatView,
                        SoldOut, diagnose_confirm_failure, diagnose_release_failure)
from app.stores.base import SeatStore

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

# 'now' comes from Redis' own clock, read inside the atomic script (or the test clock).
LUA_NOW = """
local function get_now(arg)
  if arg ~= '' then return tonumber(arg) end
  local t = redis.call('TIME')
  return tonumber(t[1]) + tonumber(t[2]) / 1000000
end
"""

LUA_FREE = LUA_NOW + """
local function is_free(k, now)
  local st = redis.call('HGET', k, 'status')
  if st == 'available' then return true end
  if st == 'held' and tonumber(redis.call('HGET', k, 'expires_at')) <= now then return true end
  return false
end
"""

HOLD = LUA_FREE + """
local p, any, sid, uid, hid = ARGV[1], ARGV[2] == 'any', tonumber(ARGV[2]), ARGV[3], ARGV[4]
local now, ttl, n = get_now(ARGV[5]), tonumber(ARGV[6]), tonumber(ARGV[7])
local now_s, exp_s = string.format('%.6f', now), string.format('%.6f', now + ttl)
if any then
  sid = nil
  for i = 1, n do
    if is_free(p .. ':seat:' .. i, now) then sid = i break end
  end
  if sid == nil then return {'sold_out'} end
else
  if redis.call('EXISTS', p .. ':seat:' .. sid) == 0 then return {'not_found'} end
  if not is_free(p .. ':seat:' .. sid, now) then return {'unavailable'} end
end
redis.call('HSET', p .. ':seat:' .. sid, 'status', 'held', 'hold_id', hid, 'user_id', uid,
           'expires_at', exp_s)
redis.call('HSET', p .. ':hold:' .. hid, 'hold_id', hid, 'seat_id', sid, 'user_id', uid,
           'acquired_at', now_s, 'expires_at', exp_s, 'status', 'held')
redis.call('SADD', p .. ':holds', hid)
return {'ok', sid, now_s, exp_s}
"""

CONFIRM = LUA_NOW + """
local p, hid, uid = ARGV[1], ARGV[2], ARGV[3]
local now_s = string.format('%.6f', get_now(ARGV[4]))
local sid = redis.call('HGET', p .. ':hold:' .. hid, 'seat_id')
if not sid then return {'fail'} end
local k = p .. ':seat:' .. sid
local s = redis.call('HMGET', k, 'status', 'hold_id', 'user_id', 'expires_at')
if s[1] ~= 'held' or s[2] ~= hid or s[3] ~= uid or tonumber(s[4]) <= tonumber(now_s) then
  return {'fail'}
end
-- unique "constraint": a seat can appear in bookings once
if redis.call('HSETNX', p .. ':bookings', sid, hid) == 0 then return {'fail'} end
redis.call('HSET', k, 'status', 'confirmed')
redis.call('HSET', p .. ':hold:' .. hid, 'status', 'confirmed', 'confirmed_at', now_s)
return {'ok', tonumber(sid), now_s}
"""

RELEASE = LUA_NOW + """
local p, hid, uid = ARGV[1], ARGV[2], ARGV[3]
local now_s = string.format('%.6f', get_now(ARGV[4]))
local sid = redis.call('HGET', p .. ':hold:' .. hid, 'seat_id')
if not sid then return {'fail'} end
local k = p .. ':seat:' .. sid
local s = redis.call('HMGET', k, 'status', 'hold_id', 'user_id', 'expires_at')
if s[1] ~= 'held' or s[2] ~= hid or s[3] ~= uid or tonumber(s[4]) <= tonumber(now_s) then
  return {'fail'}
end
redis.call('HSET', k, 'status', 'available', 'hold_id', '', 'user_id', '', 'expires_at', '0')
redis.call('HSET', p .. ':hold:' .. hid, 'status', 'released', 'released_at', now_s)
return {'ok', now_s}
"""


def _f(v):
    return float(v) if v not in (None, "") else None


class RedisStore(SeatStore):
    name = "redis"

    def __init__(self, url: str = REDIS_URL, prefix: str = "{evt1}", **kw):
        super().__init__(**kw)
        self.url, self.p = url, prefix
        self.r = None

    async def setup(self, reset: bool = False) -> None:
        if self.r is None:
            # Blocking pool: under a 500-request burst, callers queue for a connection instead of
            # failing fast with MaxConnectionsError (found by test_500_users_same_seat).
            pool = aioredis.BlockingConnectionPool.from_url(
                self.url, decode_responses=True, max_connections=100, timeout=30)
            self.r = aioredis.Redis(connection_pool=pool)
            self._hold = self.r.register_script(HOLD)
            self._confirm = self.r.register_script(CONFIRM)
            self._release = self.r.register_script(RELEASE)
        if reset:
            keys = [k async for k in self.r.scan_iter(f"{self.p}:*")]
            if keys:
                await self.r.delete(*keys)
        for i in range(1, self.total_seats + 1):
            await self.r.hsetnx(f"{self.p}:seat:{i}", "status", "available")

    async def close(self) -> None:
        if self.r:
            await self.r.aclose()
            self.r = None

    def _now_arg(self) -> str:
        return "" if self.source_clock else repr(self.clock.now())

    async def hold(self, user_id: str, seat_id: Optional[int] = None) -> Hold:
        hid = self.new_hold_id()
        res = await self._hold(args=[self.p, "any" if seat_id is None else seat_id, user_id,
                                     hid, self._now_arg(), self.ttl, self.total_seats])
        if res[0] == "ok":
            return Hold(hid, int(res[1]), user_id, float(res[2]), float(res[3]))
        raise {"sold_out": SoldOut, "not_found": SeatNotFound,
               "unavailable": SeatUnavailable}[res[0]](str(seat_id))

    async def _rec(self, hold_id) -> Optional[HoldRecord]:
        h = await self.r.hgetall(f"{self.p}:hold:{hold_id}")
        if not h:
            return None
        return HoldRecord(h["hold_id"], int(h["seat_id"]), h["user_id"], float(h["acquired_at"]),
                          float(h["expires_at"]), h["status"], _f(h.get("confirmed_at")),
                          _f(h.get("released_at")))

    async def confirm(self, hold_id: str, user_id: str) -> Booking:
        res = await self._confirm(args=[self.p, hold_id, user_id, self._now_arg()])
        if res[0] == "ok":
            return Booking(int(res[1]), hold_id, user_id, float(res[2]))
        rec = await self._rec(hold_id)
        if diagnose_confirm_failure(rec, user_id, None) == "confirmed":
            return Booking(rec.seat_id, hold_id, user_id, rec.confirmed_at)

    async def release(self, hold_id: str, user_id: str) -> float:
        res = await self._release(args=[self.p, hold_id, user_id, self._now_arg()])
        if res[0] == "ok":
            return float(res[1])
        return diagnose_release_failure(await self._rec(hold_id), user_id, None)

    async def seats(self) -> list[SeatView]:
        if self.source_clock:
            sec, usec = await self.r.time()
            now = sec + usec / 1e6
        else:
            now = self.clock.now()
        pipe = self.r.pipeline()
        for i in range(1, self.total_seats + 1):
            pipe.hgetall(f"{self.p}:seat:{i}")
        out = []
        for i, s in enumerate(await pipe.execute(), start=1):
            if s.get("status") == "confirmed":
                out.append(SeatView(i, "confirmed", s["user_id"]))
            elif s.get("status") == "held" and float(s["expires_at"]) > now:
                out.append(SeatView(i, "held", s["user_id"], float(s["expires_at"])))
            else:
                out.append(SeatView(i, "available"))
        return out

    async def bookings(self) -> list[Booking]:
        out = []
        for sid, hid in (await self.r.hgetall(f"{self.p}:bookings")).items():
            rec = await self._rec(hid)
            out.append(Booking(int(sid), hid, rec.user_id, rec.confirmed_at))
        return sorted(out, key=lambda b: b.seat_id)

    async def hold_history(self) -> list[HoldRecord]:
        return [await self._rec(h) for h in await self.r.smembers(f"{self.p}:holds")]
