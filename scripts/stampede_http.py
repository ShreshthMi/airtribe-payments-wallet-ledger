"""The stampede, over real HTTP, against a running server (e.g. docker compose up).

    python -m scripts.stampede_http --base-url http://localhost:8000 --runs 20

Each run: Rs 500 in a fresh wallet, 100 concurrent Rs 10 POST /transfers over
separate HTTP connections to uvicorn (2 worker processes in compose). Checks:
exactly 50 x 201 and 50 x 422 INSUFFICIENT_FUNDS, balance 0, statement shows 50
debits and no negative running balance, and a reconciliation run passes.
Exits non-zero on the first failed check.
"""
import argparse
import asyncio
import sys
import time
import uuid
from collections import Counter

import httpx

ADMIN = {"X-Admin-Token": "dev-admin-token", "X-Admin-Id": "stampede"}


def k() -> dict:
    return {"Idempotency-Key": str(uuid.uuid4())}


async def make_user(c: httpx.AsyncClient, name: str, balance: int) -> tuple[int, int]:
    n = uuid.uuid4().int % 10**10
    u = (await c.post("/users", headers=k(), json={"name": name, "email": f"{n}@stampede.test", "phone": f"+91{n:010d}"})).json()["id"]
    w = (await c.post(f"/users/{u}/wallets", headers={**k(), "X-User-Id": str(u)}, json={"name": "main"})).json()["id"]
    if balance:
        r = await c.post(f"/wallets/{w}/topup", headers={**k(), "X-User-Id": str(u)}, json={"amount": balance})
        assert r.status_code == 201, r.text
    return u, w


async def one_run(c: httpx.AsyncClient, run: int) -> None:
    u, src = await make_user(c, "Http Sender", 50_000)
    _, dst = await make_user(c, "Http Receiver", 0)
    t0 = time.perf_counter()
    rs = await asyncio.gather(*[
        c.post("/transfers", headers={**k(), "X-User-Id": str(u)},
               json={"from_wallet_id": src, "to_wallet_id": dst, "amount": 1_000})
        for _ in range(100)])
    ms = (time.perf_counter() - t0) * 1000
    codes = Counter(r.status_code for r in rs)
    assert codes == {201: 50, 422: 50}, f"run {run}: {codes}"
    assert all(r.json()["code"] == "INSUFFICIENT_FUNDS" for r in rs if r.status_code == 422)
    bal = (await c.get(f"/wallets/{src}/balance", headers={"X-User-Id": str(u)})).json()["balance"]
    assert bal == 0, f"run {run}: balance {bal}"
    entries = (await c.get(f"/wallets/{src}/statement?limit=100", headers={"X-User-Id": str(u)})).json()["entries"]
    running, lowest = 0, 0
    for e in sorted(entries, key=lambda e: e["entry_id"]):
        running += e["signed_amount"]
        lowest = min(lowest, running)
    assert lowest == 0 and running == 0 and sum(e["direction"] == "debit" for e in entries) == 50, f"run {run}"
    print(f"run {run:2}: 50 succeeded, 50 INSUFFICIENT_FUNDS, balance 0, never negative ({ms:.0f} ms for 100 requests)")


async def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--base-url", default="http://localhost:8000")
    p.add_argument("--runs", type=int, default=20)
    a = p.parse_args()
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=0)
    async with httpx.AsyncClient(base_url=a.base_url, timeout=60, limits=limits) as c:
        for run in range(1, a.runs + 1):
            await one_run(c, run)
        accepted = await c.post("/admin/reconciliation/run", headers={**ADMIN, **k()})
        assert accepted.status_code == 202, accepted.text
        rec = accepted.json()
        deadline = time.monotonic() + 60
        while rec["status"] == "running":
            assert time.monotonic() < deadline, rec
            await asyncio.sleep(0.05)
            report = await c.get(f"/admin/reconciliation/runs/{rec['id']}", headers=ADMIN)
            assert report.status_code == 200, report.text
            rec = report.json()
        assert rec["status"] == "passed", rec
        print(f"reconciliation run {rec['id']}: passed, {rec['entries_scanned']} entries, 0 mismatches")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
