import os

from app.models import DEFAULT_HOLD_TTL


def make_store(kind: str, **kw):
    kw.setdefault("ttl", float(os.environ.get("HOLD_TTL_SECONDS", DEFAULT_HOLD_TTL)))
    if kind == "memory":
        from app.stores.memory import MemoryStore
        return MemoryStore(**kw)
    if kind == "naive-memory":
        from app.stores.memory import NaiveMemoryStore
        return NaiveMemoryStore(**kw)
    if kind == "sqlite":
        from app.stores.sqlite_store import SQLiteStore
        return SQLiteStore(path=os.environ.get("SQLITE_PATH", "seats.db"), **kw)
    if kind == "postgres":
        from app.stores.postgres_store import PostgresStore
        return PostgresStore(pool_size=int(os.environ.get("PG_POOL", 20)), **kw)
    if kind == "naive-postgres":
        from app.stores.postgres_store import NaivePostgresStore
        return NaivePostgresStore(pool_size=int(os.environ.get("PG_POOL", 20)), **kw)
    if kind == "redis":
        from app.stores.redis_store import RedisStore
        return RedisStore(**kw)
    raise ValueError(f"unknown store {kind}")
