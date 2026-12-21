"""HTTP API. Pick the data source with STORE=memory|sqlite|postgres|redis.

    POST /holds                       {"user_id": "...", "seat_id": 7}   -> 201 hold
    POST /holds                       {"user_id": "..."}                  -> 201 any free seat
    POST /holds/{hold_id}/confirm     {"user_id": "..."}                  -> 200 booking
    POST /holds/{hold_id}/release     {"user_id": "..."}                  -> 200 {released_at}
    GET  /seats                                                           -> seat map
    GET  /bookings                                                        -> confirmed seats
    GET  /admin/holds                                                     -> audit log
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.models import BookingError
from app.stores import make_store


class HoldIn(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)
    seat_id: Optional[int] = Field(default=None, ge=1)


class UserIn(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)


def create_app(store=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        s = store or make_store(os.environ.get("STORE", "postgres"))
        await s.setup(reset=False)
        app.state.store = s
        yield
        await s.close()

    app = FastAPI(title="Seat booking", lifespan=lifespan)

    @app.exception_handler(BookingError)
    async def booking_error(_: Request, e: BookingError):
        return JSONResponse({"error": e.code, "detail": str(e)}, status_code=e.http_status)

    @app.get("/health")
    async def health(req: Request):
        return {"ok": True, "store": req.app.state.store.name, "pid": os.getpid()}

    @app.get("/seats")
    async def seats(req: Request):
        return [s.to_dict() for s in await req.app.state.store.seats()]

    @app.post("/holds", status_code=201)
    async def hold(body: HoldIn, req: Request):
        return (await req.app.state.store.hold(body.user_id, body.seat_id)).to_dict()

    @app.post("/holds/{hold_id}/confirm")
    async def confirm(hold_id: str, body: UserIn, req: Request):
        return (await req.app.state.store.confirm(hold_id, body.user_id)).to_dict()

    @app.post("/holds/{hold_id}/release")
    async def release(hold_id: str, body: UserIn, req: Request):
        t = await req.app.state.store.release(hold_id, body.user_id)
        return {"hold_id": hold_id, "released_at": t}

    @app.get("/bookings")
    async def bookings(req: Request):
        return [b.to_dict() for b in await req.app.state.store.bookings()]

    @app.get("/admin/holds")
    async def holds(req: Request):
        return [h.__dict__ for h in await req.app.state.store.hold_history()]

    return app


app = create_app()
