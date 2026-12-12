"""Tiny migration runner: applies migrations/NNN_*.sql in order, once each."""
import asyncio
import pathlib
import sys

import asyncpg

from app import config

MIGRATIONS_DIR = pathlib.Path(__file__).resolve().parent.parent / "migrations"


async def migrate(dsn: str | None = None) -> list[str]:
    conn = await asyncpg.connect(dsn or config.DATABASE_URL)
    applied_now: list[str] = []
    try:
        # Serialise concurrent runners (API and worker both start at boot).
        await conn.execute("SELECT pg_advisory_lock(727274)")
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
                   version    TEXT PRIMARY KEY,
                   applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"""
        )
        done = {r["version"] for r in await conn.fetch("SELECT version FROM schema_migrations")}
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name in done:
                continue
            async with conn.transaction():
                await conn.execute(path.read_text())
                await conn.execute("INSERT INTO schema_migrations (version) VALUES ($1)", path.name)
            applied_now.append(path.name)
    finally:
        await conn.execute("SELECT pg_advisory_unlock(727274)")
        await conn.close()
    return applied_now


async def _wait_and_migrate() -> None:
    for attempt in range(60):
        try:
            applied = await migrate()
            print(f"migrations applied: {applied or 'none (up to date)'}")
            return
        except (OSError, asyncpg.CannotConnectNowError) as exc:
            print(f"waiting for database ({exc.__class__.__name__}), attempt {attempt + 1}")
            await asyncio.sleep(1)
    sys.exit("database never became available")


if __name__ == "__main__":
    asyncio.run(_wait_and_migrate())
