"""Connection pool. Every query in this codebase is raw SQL through asyncpg.

Request handlers take a pooled connection with acquire(), which gives up after
DB_ACQUIRE_TIMEOUT seconds with 503 SERVICE_BUSY instead of queueing forever.
Long jobs (reconciliation, flag explanations) never nest pool acquires inside a
request that already holds one: they open a dedicated connection with connect().
"""
import asyncio
import json
from contextlib import asynccontextmanager

import asyncpg

from app import config
from app.errors import service_busy

_pool: asyncpg.Pool | None = None
_dsn: str | None = None


async def _init_conn(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    await conn.set_type_codec("json", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def create_pool(dsn: str | None = None, **kw) -> asyncpg.Pool:
    return await asyncpg.create_pool(
        dsn or config.DATABASE_URL,
        min_size=kw.get("min_size", config.DB_POOL_MIN),
        max_size=kw.get("max_size", config.DB_POOL_MAX),
        init=_init_conn,
    )


async def init_pool(dsn: str | None = None) -> asyncpg.Pool:
    global _pool, _dsn
    if _pool is None:
        _dsn = dsn or config.DATABASE_URL
        _pool = await create_pool(_dsn)
    return _pool


def pool() -> asyncpg.Pool:
    assert _pool is not None, "pool not initialised"
    return _pool


@asynccontextmanager
async def acquire(timeout: float | None = None):
    """A pooled connection, or 503 SERVICE_BUSY if none frees up in time."""
    p = pool()
    try:
        conn = await p.acquire(timeout=timeout if timeout is not None else config.DB_ACQUIRE_TIMEOUT)
    except asyncio.TimeoutError:
        raise service_busy() from None
    try:
        yield conn
    finally:
        await p.release(conn)


async def connect() -> asyncpg.Connection:
    """A dedicated connection to the same database as the pool. The caller closes it."""
    conn = await asyncpg.connect(_dsn or config.DATABASE_URL)
    await _init_conn(conn)
    return conn


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None
