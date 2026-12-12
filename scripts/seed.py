"""Seed script: 1,000 users, 2,000 wallets, 100,000 transfers (defaults).

    docker compose exec api python -m scripts.seed
    docker compose exec api python -m scripts.seed --users 5000 --transfers 500000   # ~1M ledger entries

Bulk-loads with COPY for speed, but the data is real double-entry data: every
transfer gets balanced ledger entries (the deferred balance trigger still checks
every one at COMMIT), balances are simulated in Python so no wallet ever goes
negative, and stored balances are derived from the entries at the end.
Run it on a freshly migrated database (docker compose down -v to start over).
"""
import argparse
import asyncio
import random
import time
from datetime import datetime, timedelta, timezone

import asyncpg

from app import config

FIRST = ["Asha", "Rahul", "Priya", "Arjun", "Kiran", "Neha", "Vikram", "Ananya", "Rohan", "Isha",
         "Aditya", "Meera", "Karan", "Divya", "Sanjay", "Pooja", "Amit", "Sneha", "Ravi", "Tara"]
LAST = ["Verma", "Sharma", "Iyer", "Patel", "Reddy", "Gupta", "Nair", "Singh", "Rao", "Das",
        "Mehta", "Joshi", "Kulkarni", "Bose", "Menon"]
NOTES = [None, None, None, "dinner", "rent share", "movie tickets", "groceries", "cab", "birthday gift",
         "electricity bill", "trip fund", "coffee", "books", "loan repayment", "chai"]
TOPUP = 10_000_000          # Rs 1,00,000 per wallet to start
WITHDRAWAL_SHARE = 0.03
WITHDRAWAL_FEE = 500


async def seed(conn: asyncpg.Connection, users: int = 1000, wallets_per_user: int = 2,
               transfers: int = 100_000, rng_seed: int = 42, verbose: bool = True) -> dict:
    rng = random.Random(rng_seed)
    t0 = time.perf_counter()
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=181)

    sys_ids = {r["system_code"]: r["id"] for r in await conn.fetch(
        "SELECT system_code, id FROM accounts WHERE kind = 'system'")}

    async with conn.transaction():
        # ---- users and wallets -------------------------------------------------
        base = await conn.fetchval("SELECT COALESCE(max(id), 0) FROM users")
        user_rows = []
        for i in range(1, users + 1):
            n = base + i
            name = f"{FIRST[(i - 1) % len(FIRST)]} {LAST[((i - 1) // len(FIRST) + (i - 1)) % len(LAST)]}"
            user_rows.append((name, f"seed.user{n}@example.com", f"+9198{n:08d}",
                              "verified" if i % 10 else "pending", start))
        await conn.copy_records_to_table("users", records=user_rows,
                                         columns=["name", "email", "phone", "kyc_status", "created_at"])
        user_ids = [r["id"] for r in await conn.fetch("SELECT id FROM users WHERE id > $1 ORDER BY id", base)]

        wallet_names = ["main", "savings"] + [f"wallet{k}" for k in range(3, wallets_per_user + 1)]
        await conn.copy_records_to_table(
            "accounts",
            records=[("user_wallet", uid, wallet_names[k], start) for uid in user_ids for k in range(wallets_per_user)],
            columns=["kind", "user_id", "name", "created_at"],
        )
        wallets = [(r["id"], r["user_id"]) for r in await conn.fetch(
            "SELECT id, user_id FROM accounts WHERE user_id = ANY($1::bigint[]) ORDER BY id", user_ids)]

        # ---- simulate transfers in Python, keeping every wallet >= 0 -----------
        balance = {wid: 0 for wid, _ in wallets}
        owner = dict(wallets)
        wallet_ids = [wid for wid, _ in wallets]
        rows = []  # (type, amount, from, to, user, parent_seq, note, ts)

        for wid in wallet_ids:
            rows.append(("top_up", TOPUP, sys_ids["cash_in"], wid, owner[wid], None, "Initial top-up", start))
            balance[wid] += TOPUP

        span = (now - start - timedelta(days=1)).total_seconds()
        while len(rows) < transfers:
            ts = start + timedelta(days=1, seconds=span * len(rows) / transfers)
            src = rng.choice(wallet_ids)
            if rng.random() < WITHDRAWAL_SHARE and len(rows) < transfers - 1:
                amount = rng.randint(1_000, 200_000)
                if balance[src] < amount + WITHDRAWAL_FEE:
                    continue
                parent = len(rows)
                rows.append(("withdrawal", amount, src, sys_ids["cash_out"], owner[src], None, None, ts))
                rows.append(("fee", WITHDRAWAL_FEE, src, sys_ids["fee_revenue"], owner[src], parent, None, ts))
                balance[src] -= amount + WITHDRAWAL_FEE
            else:
                dst = rng.choice(wallet_ids)
                amount = rng.randint(100, 50_000)
                if dst == src or balance[src] < amount:
                    continue
                rows.append(("peer_transfer", amount, src, dst, owner[src], None, rng.choice(NOTES), ts))
                balance[src] -= amount
                balance[dst] += amount

        # ---- bulk insert with pre-allocated ids --------------------------------
        first_id = await conn.fetchval(
            "SELECT nextval(pg_get_serial_sequence('transfers', 'id'))")
        await conn.fetchval(
            "SELECT setval(pg_get_serial_sequence('transfers', 'id'), $1)", first_id + len(rows) - 1)
        await conn.execute("""CREATE TEMP TABLE seed_transfers (
            id BIGINT, type TEXT, amount BIGINT, from_account_id BIGINT, to_account_id BIGINT,
            initiated_by_user_id BIGINT, parent_transfer_id BIGINT, note TEXT, created_at TIMESTAMPTZ) ON COMMIT DROP""")
        await conn.copy_records_to_table(
            "seed_transfers",
            records=[(first_id + i, t, a, f, to, u, (first_id + p) if p is not None else None, note, ts)
                     for i, (t, a, f, to, u, p, note, ts) in enumerate(rows)],
        )
        await conn.execute("""
            INSERT INTO transfers (id, type, status, amount, from_account_id, to_account_id,
                                   initiated_by_user_id, parent_transfer_id, note, created_at, updated_at)
            OVERRIDING SYSTEM VALUE
            SELECT id, type, 'completed', amount, from_account_id, to_account_id,
                   initiated_by_user_id, parent_transfer_id, note, created_at, created_at
              FROM seed_transfers ORDER BY id""")
        await conn.execute("""
            INSERT INTO ledger_entries (transfer_id, account_id, direction, amount, created_at)
            SELECT id, account_id, direction, amount, created_at FROM (
                SELECT id, from_account_id AS account_id, 'debit'  AS direction, amount, created_at, 1 AS leg FROM seed_transfers
                UNION ALL
                SELECT id, to_account_id,                  'credit',              amount, created_at, 2        FROM seed_transfers
            ) legs ORDER BY id, leg""")
        await conn.execute("""
            INSERT INTO transfer_status_changes (transfer_id, from_status, to_status, changed_by, reason, changed_at)
            SELECT id, NULL, 'completed', 'system:seed', 'seed data', created_at FROM seed_transfers""")
        # Stored balances come from the ledger, never from the simulation.
        await conn.execute("""
            UPDATE accounts a
               SET balance = x.computed, updated_at = now()
              FROM (SELECT account_id,
                           SUM(CASE direction WHEN 'credit' THEN amount ELSE -amount END) AS computed
                      FROM ledger_entries GROUP BY account_id) x
             WHERE x.account_id = a.id""")
    await conn.execute("ANALYZE")

    stats = {
        "users": len(user_ids), "wallets": len(wallet_ids), "transfers": len(rows),
        "ledger_entries": len(rows) * 2, "seconds": round(time.perf_counter() - t0, 1),
    }
    if verbose:
        print(stats)
    return stats


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--users", type=int, default=1000)
    p.add_argument("--wallets-per-user", type=int, default=2)
    p.add_argument("--transfers", type=int, default=100_000)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--dsn", default=config.DATABASE_URL)
    a = p.parse_args()
    conn = await asyncpg.connect(a.dsn)
    try:
        await seed(conn, a.users, a.wallets_per_user, a.transfers, a.seed)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
