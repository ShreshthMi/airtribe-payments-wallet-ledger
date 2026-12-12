"""Test setup: a throwaway database built from migrations, the real app in-process.

Requests go through httpx's ASGI transport, but every request still runs its own
real Postgres transaction on its own pooled connection, so asyncio.gather()
produces genuinely concurrent transactions against the database.
"""
import os
import uuid

import asyncpg
import httpx
import pytest

from app import db
from app.migrate import migrate

ADMIN_DSN = os.environ.get("TEST_ADMIN_DSN", "postgresql://wallet:wallet@localhost:5432/wallet")
TEST_DSN = os.environ.get("TEST_DATABASE_URL", "postgresql://wallet:wallet@localhost:5432/wallet_test")
ADMIN_HEADERS = {"X-Admin-Token": "dev-admin-token", "X-Admin-Id": "test-admin"}


def dsn_for(name: str) -> str:
    return TEST_DSN.rsplit("/", 1)[0] + "/" + name


async def recreate_database(name: str) -> str:
    admin = await asyncpg.connect(ADMIN_DSN)
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()
    dsn = dsn_for(name)
    await migrate(dsn)
    return dsn


@pytest.fixture(scope="session")
async def pool():
    dsn = await recreate_database(TEST_DSN.rsplit("/", 1)[1])
    p = await db.init_pool(dsn)
    yield p
    await db.close_pool()


@pytest.fixture(scope="session")
async def client(pool):
    from app.main import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=60) as c:
        yield c


def key() -> dict:
    return {"Idempotency-Key": str(uuid.uuid4())}


class Api:
    """Small helpers so tests read like the scenario they describe."""

    def __init__(self, client: httpx.AsyncClient):
        self.c = client

    async def user(self, name: str = "Test User") -> int:
        n = uuid.uuid4().int % 10**10
        r = await self.c.post("/users", headers=key(),
                              json={"name": name, "email": f"{n}@test.example", "phone": f"+91{n:010d}"})
        assert r.status_code == 201, r.text
        return r.json()["id"]

    async def wallet(self, user_id: int, name: str = "main") -> int:
        r = await self.c.post(f"/users/{user_id}/wallets", headers={**key(), "X-User-Id": str(user_id)},
                              json={"name": name})
        assert r.status_code == 201, r.text
        return r.json()["id"]

    async def topup(self, user_id: int, wallet_id: int, amount: int) -> dict:
        r = await self.c.post(f"/wallets/{wallet_id}/topup", headers={**key(), "X-User-Id": str(user_id)},
                              json={"amount": amount})
        assert r.status_code == 201, r.text
        return r.json()

    async def user_with_wallet(self, name: str = "Test User", balance: int = 0) -> tuple[int, int]:
        uid = await self.user(name)
        wid = await self.wallet(uid)
        if balance:
            await self.topup(uid, wid, balance)
        return uid, wid

    def transfer(self, user_id: int, src: int, dst: int, amount: int, note=None, idem=None):
        return self.c.post("/transfers", headers={"Idempotency-Key": idem or str(uuid.uuid4()), "X-User-Id": str(user_id)},
                           json={"from_wallet_id": src, "to_wallet_id": dst, "amount": amount, "note": note})


@pytest.fixture(scope="session")
def api(client) -> Api:
    return Api(client)
