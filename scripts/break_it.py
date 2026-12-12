"""Milestone 2, Step 2 then Step 3: break it first, then fix it with row locks.

    python -m scripts.break_it postgresql://wallet:wallet@localhost:5432/isolation_lab

Puts Rs 500 in a fresh wallet and fires 100 concurrent Rs 10 transfers, twice:
  * UNSAFE: read the balance, check it in Python, write the new balance. No locks.
  * SAFE:   the real app.ledger.peer_transfer (SELECT ... FOR UPDATE in id order).
"""
import asyncio
import sys
import uuid

from app import ledger
from app.db import create_pool
from app.errors import ApiError

N, AMOUNT, START = 100, 1_000, 50_000


async def make_wallets(pool):
    async with pool.acquire() as c:
        n = uuid.uuid4().int % 10**9
        uid = await c.fetchval("INSERT INTO users (name, email, phone) VALUES ('Lab', $1, $2) RETURNING id",
                               f"lab{n}@x.com", f"+91{n:010d}")
        src = await c.fetchval("INSERT INTO accounts (kind, user_id, name) VALUES ('user_wallet', $1, 'src') RETURNING id", uid)
        dst = await c.fetchval("INSERT INTO accounts (kind, user_id, name) VALUES ('user_wallet', $1, 'dst') RETURNING id", uid)
        async with c.transaction():
            await ledger.top_up(c, user_id=uid, wallet_id=src, amount=START)
        return uid, src, dst


async def unsafe_transfer(pool, src, dst) -> bool:
    async with pool.acquire() as conn:
        async with conn.transaction():                       # READ COMMITTED, no row locks
            bal = await conn.fetchval("SELECT balance FROM accounts WHERE id = $1", src)
            if bal < AMOUNT:                                 # check in application code
                return False
            await asyncio.sleep(0.001)                       # the gap every real service has (network, logic)
            t = await conn.fetchval(
                """INSERT INTO transfers (type, status, amount, from_account_id, to_account_id)
                   VALUES ('peer_transfer', 'completed', $1, $2, $3) RETURNING id""", AMOUNT, src, dst)
            await conn.execute("INSERT INTO ledger_entries (transfer_id, account_id, direction, amount) VALUES ($1,$2,'debit',$3)", t, src, AMOUNT)
            await conn.execute("INSERT INTO ledger_entries (transfer_id, account_id, direction, amount) VALUES ($1,$2,'credit',$3)", t, dst, AMOUNT)
            await conn.execute("UPDATE accounts SET balance = $2 WHERE id = $1", src, bal - AMOUNT)   # write what we computed
            await conn.execute("UPDATE accounts SET balance = balance + $2 WHERE id = $1", dst, AMOUNT)
            return True


async def safe_transfer(pool, uid, src, dst) -> bool:
    async with pool.acquire() as conn:
        try:
            async with conn.transaction():
                await ledger.peer_transfer(conn, user_id=uid, from_wallet_id=src, to_wallet_id=dst, amount=AMOUNT, note=None)
            return True
        except ApiError:
            return False


async def report(pool, label, results, src):
    stored = await pool.fetchval("SELECT balance FROM accounts WHERE id = $1", src)
    computed = await pool.fetchval(
        "SELECT SUM(CASE direction WHEN 'credit' THEN amount ELSE -amount END)::bigint FROM ledger_entries WHERE account_id = $1", src)
    ok = sum(results)
    print(f"{label:7} succeeded={ok:3}  failed={N - ok:3}  stored_balance={stored:7}  "
          f"balance_from_ledger={computed:7}  lost_update_gap={stored - computed:6}")


async def main(dsn):
    pool = await create_pool(dsn, min_size=10, max_size=60)
    try:
        uid, src, dst = await make_wallets(pool)
        await report(pool, "UNSAFE", await asyncio.gather(*[unsafe_transfer(pool, src, dst) for _ in range(N)]), src)
        uid, src, dst = await make_wallets(pool)
        await report(pool, "SAFE", await asyncio.gather(*[safe_transfer(pool, uid, src, dst) for _ in range(N)]), src)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "postgresql://wallet:wallet@localhost:5432/isolation_lab"))
