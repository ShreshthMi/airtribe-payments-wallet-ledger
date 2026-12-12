"""Reproduce review performance checks on a dedicated 500k-transfer seed database.

Usage: python -m scripts.review_performance postgresql://wallet:wallet@localhost:5432/wallet_perf
Only the incoming index is temporarily dropped, in a rolled-back transaction.
"""
import asyncio
import sys
import time

from app import db, flag_explainer, risk


async def explain(conn, title, sql, *args):
    await conn.fetch(sql, *args)  # warm each query before collecting its plan
    rows = await conn.fetch('EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) ' + sql, *args)
    print(f'\n### {title}\n\n```text\n' + '\n'.join(r[0] for r in rows) + '\n```')


async def main(dsn):
    conn = await db.create_pool(dsn, min_size=1, max_size=1)
    try:
        async with conn.acquire() as c:
            print(await c.fetchval('SELECT version()'))
            print(dict(await c.fetchrow('SELECT (SELECT count(*) FROM transfers) AS transfers, (SELECT count(*) FROM ledger_entries) AS entries')))
            busy = await c.fetchval("SELECT from_account_id FROM transfers WHERE type='peer_transfer' GROUP BY 1 ORDER BY count(*) DESC LIMIT 1")
            other = await c.fetchval('SELECT to_account_id FROM transfers WHERE from_account_id=$1 LIMIT 1', busy)
            print(f'wallet={busy}, recipient={other}; 200 warm evaluations under source row lock')
            await explain(c, 'AMOUNT_SPIKE', risk.AMOUNT_SPIKE_SQL, busy, 2592000, list(risk.OUTFLOW_TYPES))
            timings = {}
            reps = 200
            async with c.transaction():
                src = await c.fetchrow('SELECT * FROM accounts WHERE id=$1 FOR UPDATE', busy)
                start = time.perf_counter()
                for _ in range(reps):
                    await risk.evaluate(c, transfer_type='peer_transfer', source=src, to_account_id=other,
                                        amount=2000000, kyc_status='verified', timings=timings)
                total = (time.perf_counter() - start) / reps * 1000
            print('\n| Rule | ms added per transfer |\n|---|---|')
            for code, seconds in timings.items():
                print(f'| {code} | {seconds / reps * 1000:.3f} |')
            print(f'| All rules, including risk_rules load | {total:.3f} |')
            tr = c.transaction()
            await tr.start()
            try:
                await c.execute('DROP INDEX transfers_to_created_idx')
                old_sql = '''SELECT id,type,status,amount,from_account_id,to_account_id,note,created_at
                    FROM transfers WHERE from_account_id=$1 OR to_account_id=$1
                    ORDER BY created_at DESC,id DESC LIMIT 10'''
                await explain(c, 'F11 before: original OR query, no incoming index', old_sql, busy)
                await explain(c, 'F11 two-sided UNION query, no incoming index', flag_explainer.RECENT_SQL, busy)
            finally:
                await tr.rollback()
            await explain(c, 'F11 after: two-sided UNION query with transfers_to_created_idx', flag_explainer.RECENT_SQL, busy)
            assert await c.fetchval("SELECT to_regclass('transfers_to_created_idx')") is not None
    finally:
        await conn.close()


if __name__ == '__main__':
    asyncio.run(main(sys.argv[1]))
