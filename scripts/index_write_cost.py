"""How much do the ledger_entries indexes cost on writes?

Inserts 100,000 balanced transfers (200,000 entries) inside a transaction that is
rolled back, first with every index, then with each secondary index dropped
(DDL is transactional in Postgres, so nothing is changed permanently).

    python -m scripts.index_write_cost postgresql://wallet:wallet@localhost:5432/perf
"""
import asyncio
import sys
import time

import asyncpg

LOAD = """
WITH t AS (
    INSERT INTO transfers (type, status, amount, from_account_id, to_account_id)
    SELECT 'top_up', 'completed', 100, $1, $2 FROM generate_series(1, 100000)
    RETURNING id)
INSERT INTO ledger_entries (transfer_id, account_id, direction, amount)
SELECT id, $1, 'debit', 100 FROM t UNION ALL SELECT id, $2, 'credit', 100 FROM t"""

VARIANTS = {
    "all indexes": [],
    "without ledger_entries_account_created_idx": ["DROP INDEX ledger_entries_account_created_idx"],
    "without the deferred balance trigger (indexes kept)": ["DROP TRIGGER ledger_entries_balanced ON ledger_entries"],
    "without both secondary indexes (and no balance trigger)": [
        "DROP INDEX ledger_entries_account_created_idx", "DROP INDEX ledger_entries_transfer_idx",
        "DROP TRIGGER ledger_entries_balanced ON ledger_entries"],
}


async def main(dsn):
    conn = await asyncpg.connect(dsn)
    cash_in = await conn.fetchval("SELECT id FROM accounts WHERE system_code = 'cash_in'")
    wallet = await conn.fetchval("SELECT min(id) FROM accounts WHERE kind = 'user_wallet'")
    print("| variant | 200,000 entries + commit-time checks | entries/sec |\n|---|---|---|")
    for name, ddl in VARIANTS.items():
        best = None
        for _ in range(3):
            tr = conn.transaction()
            await tr.start()
            for stmt in ddl:
                await conn.execute(stmt)
            t0 = time.perf_counter()
            await conn.execute(LOAD, cash_in, wallet)
            await conn.execute("SET CONSTRAINTS ALL IMMEDIATE")   # run the deferred balance checks now
            elapsed = time.perf_counter() - t0
            await tr.rollback()
            best = elapsed if best is None else min(best, elapsed)
        print(f"| {name} | {best:.2f} s | {200_000 / best:,.0f} |")
    await conn.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "postgresql://wallet:wallet@localhost:5432/perf"))
