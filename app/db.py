"""Connection pool. Every query in this codebase is raw SQL through asyncpg."""
import json

import asyncpg

from app import config

_pool: asyncpg.Pool | None = None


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
    global _pool
    if _pool is None:
        _pool = await create_pool(dsn)
    return _pool


def pool() -> asyncpg.Pool:
    assert _pool is not None, "pool not initialised"
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None
