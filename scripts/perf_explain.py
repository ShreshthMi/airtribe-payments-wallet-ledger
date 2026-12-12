"""EXPLAIN ANALYZE every reconciliation check, every fraud-rule query and both
pagination styles, against a large ledger (seed it first with
`python -m scripts.seed --transfers 500000` for ~1M ledger entries).

    python -m scripts.perf_explain postgresql://wallet:wallet@localhost:5432/perf

It also creates one "hot" wallet with 120,000 entries so OFFSET 100000 is meaningful.
"""
import asyncio
import re
import sys
import time

import asyncpg

from app import risk
from app.reconciliation import CHECKS


async def explain(conn, title, sql, *args):
    rows = await conn.fetch(f"EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) {sql}", *args)
    plan = "\n".join(r[0] for r in rows)
    ms = re.search(r"Execution Time: ([\d.]+) ms", plan).group(1)
    print(f"\n#### {title} ({ms} ms)\n\n```text\n{plan}\n```")


async def main(dsn):
    conn = await asyncpg.connect(dsn)
    n = await conn.fetchval("SELECT count(*) FROM ledger_entries")
    print(f"ledger_entries: {n:,}")

    hot = await conn.fetchval("SELECT id FROM accounts WHERE name = 'hot' AND kind = 'user_wallet'")
    if hot is None:
        uid = await conn.fetchval("SELECT min(id) FROM users")
        hot = await conn.fetchval("INSERT INTO accounts (kind, user_id, name) VALUES ('user_wallet', $1, 'hot') RETURNING id", uid)
        cash_in = await conn.fetchval("SELECT id FROM accounts WHERE system_code = 'cash_in'")
        async with conn.transaction():
            await conn.execute("""
                WITH t AS (
                    INSERT INTO transfers (type, status, amount, from_account_id, to_account_id, created_at)
                    SELECT 'top_up', 'completed', 100, $1, $2, now() - make_interval(secs => g)
                      FROM generate_series(1, 120000) g
                    RETURNING id, created_at)
                INSERT INTO ledger_entries (transfer_id, account_id, direction, amount, created_at)
                SELECT id, $1, 'debit', 100, created_at FROM t
                UNION ALL SELECT id, $2, 'credit', 100, created_at FROM t""", cash_in, hot)
            await conn.execute("UPDATE accounts SET balance = balance + 12000000 WHERE id = $1", hot)
            await conn.execute("UPDATE accounts SET balance = balance - 12000000 WHERE id = $1", cash_in)
        await conn.execute("ANALYZE")
        n = await conn.fetchval("SELECT count(*) FROM ledger_entries")
        print(f"ledger_entries after hot wallet: {n:,}")

    print("\n### Reconciliation checks")
    for name, sql in CHECKS.items():
        await explain(conn, name, sql)

    print("\n### Statement pagination (hot wallet, 120,000 entries)")
    stmt = """SELECT e.id, e.transfer_id, e.direction, e.amount, e.created_at, t.type, t.status, t.note
                FROM ledger_entries e JOIN transfers t ON t.id = e.transfer_id"""
    await explain(conn, "OFFSET 0", stmt + " WHERE e.account_id = $1 ORDER BY e.created_at DESC, e.id DESC LIMIT 20 OFFSET 0", hot)
    await explain(conn, "OFFSET 100000", stmt + " WHERE e.account_id = $1 ORDER BY e.created_at DESC, e.id DESC LIMIT 20 OFFSET 100000", hot)
    c_ts, c_id = await conn.fetchrow(
        "SELECT created_at, id FROM ledger_entries WHERE account_id = $1 ORDER BY created_at DESC, id DESC OFFSET 99999 LIMIT 1", hot)
    await explain(conn, "Cursor at the same position (keyset on created_at, id)",
                  stmt + " WHERE e.account_id = $1 AND (e.created_at, e.id) < ($2, $3) ORDER BY e.created_at DESC, e.id DESC LIMIT 20",
                  hot, c_ts, c_id)

    print("\n### Fraud rule queries")
    busy = await conn.fetchval(
        "SELECT from_account_id FROM transfers WHERE type = 'peer_transfer' GROUP BY 1 ORDER BY count(*) DESC LIMIT 1")
    other = await conn.fetchval("SELECT to_account_id FROM transfers WHERE from_account_id = $1 LIMIT 1", busy)
    await explain(conn, "VELOCITY", """SELECT count(*) FROM transfers
        WHERE from_account_id = $1 AND created_at > now() - make_interval(secs => 60)
          AND type = ANY('{peer_transfer,withdrawal}'::text[])""", busy)
    await explain(conn, "NEW_PAYEE_LARGE", """SELECT EXISTS (SELECT 1 FROM transfers
        WHERE from_account_id = $1 AND to_account_id = $2 AND status = 'completed')""", busy, other)

    # Time the whole rule evaluation as the transfer runs it (inside a transaction, wallet locked).
    timings: dict[str, float] = {}
    reps = 200
    src = await conn.fetchrow("SELECT id, kind, user_id, balance, status, created_at FROM accounts WHERE id = $1", busy)
    t0 = time.perf_counter()
    for _ in range(reps):
        await risk.evaluate(conn, transfer_type="peer_transfer", source=src, to_account_id=other,
                            amount=2_000_000, timings=timings)
    total = (time.perf_counter() - t0) / reps * 1000
    print("\n#### Time each rule adds to one transfer (mean of 200 runs, incl. the round trip)\n")
    print("| rule | ms |\n|---|---|")
    for code, secs in timings.items():
        print(f"| {code} | {secs / reps * 1000:.3f} |")
    print(f"| all rules incl. loading risk_rules | {total:.3f} |")
    await conn.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "postgresql://wallet:wallet@localhost:5432/perf"))
