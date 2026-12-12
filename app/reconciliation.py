"""Nightly reconciliation. Reports problems, never fixes them.

Concurrency:
  * Only one run at a time: connection A starts a transaction and takes
    SELECT ... FOR UPDATE NOWAIT on the job_locks row, holding it for the run.
    A second run gets lock_not_available (55P03) and exits. Within one process
    a second run fails fast even before connecting.
  * All checks run in ONE REPEATABLE READ transaction on connection B, so they
    all see the same snapshot even while transfers keep committing.
  * A and B are dedicated connections (db.connect), opened only after the
    in-process guard, never taken from the request pool: a request that already
    holds a pooled connection must not wait on the pool for two more (that
    deadlocked the pool under 64 concurrent runs).
"""
import json
from contextlib import asynccontextmanager

import asyncpg

from app import db

JOB_NAME = "reconciliation"


class JobAlreadyRunning(Exception):
    pass


# Each check is plain SQL returning rows shaped (entity_type, entity_id, expected, actual, details).
CHECKS: dict[str, str] = {
    # 1. Everything balances: SUM(debits) = SUM(credits) over the whole ledger.
    "total_balance": """
        SELECT 'ledger' AS entity_type, NULL::bigint AS entity_id,
               d AS expected, c AS actual,
               jsonb_build_object('total_debits', d, 'total_credits', c) AS details
          FROM (SELECT COALESCE(SUM(amount) FILTER (WHERE direction = 'debit'), 0)  AS d,
                       COALESCE(SUM(amount) FILTER (WHERE direction = 'credit'), 0) AS c
                  FROM ledger_entries) s
         WHERE d <> c""",

    # 2. Every transfer balances: its debits equal its credits.
    "transfer_balance": """
        SELECT 'transfer', transfer_id,
               SUM(amount) FILTER (WHERE direction = 'debit'),
               SUM(amount) FILTER (WHERE direction = 'credit'),
               jsonb_build_object('entries', COUNT(*))
          FROM ledger_entries
         GROUP BY transfer_id
        HAVING COALESCE(SUM(amount) FILTER (WHERE direction = 'debit'), 0)
            <> COALESCE(SUM(amount) FILTER (WHERE direction = 'credit'), 0)""",

    # 3. Stored balances are right: accounts.balance = credits - debits.
    "stored_balance": """
        SELECT 'account', a.id, COALESCE(x.computed, 0), a.balance,
               jsonb_build_object('kind', a.kind)
          FROM accounts a
          LEFT JOIN (SELECT account_id,
                            SUM(CASE direction WHEN 'credit' THEN amount ELSE -amount END) AS computed
                       FROM ledger_entries GROUP BY account_id) x ON x.account_id = a.id
         WHERE a.balance <> COALESCE(x.computed, 0)""",

    # 4. No overdrafts: no user wallet's COMPUTED balance is below zero.
    "no_overdraft": """
        SELECT 'account', a.id, 0, x.computed, jsonb_build_object('kind', a.kind)
          FROM accounts a
          JOIN (SELECT account_id,
                       SUM(CASE direction WHEN 'credit' THEN amount ELSE -amount END) AS computed
                  FROM ledger_entries GROUP BY account_id) x ON x.account_id = a.id
         WHERE a.kind = 'user_wallet' AND x.computed < 0""",

    # 5a. Every completed/reversed transfer has entries (held/rejected ones must have none).
    "transfer_without_entries": """
        SELECT 'transfer', t.id, NULL::bigint, 0::bigint, jsonb_build_object('status', t.status)
          FROM transfers t
         WHERE t.status IN ('completed', 'reversed')
           AND NOT EXISTS (SELECT 1 FROM ledger_entries e WHERE e.transfer_id = t.id)""",
    "unposted_transfer_with_entries": """
        SELECT 'transfer', t.id, 0::bigint, COUNT(e.id), jsonb_build_object('status', t.status)
          FROM transfers t JOIN ledger_entries e ON e.transfer_id = t.id
         WHERE t.status IN ('held', 'rejected')
         GROUP BY t.id, t.status""",

    # 5b. Every entry has a transfer (the FK guarantees this unless it was bypassed).
    "entry_without_transfer": """
        SELECT 'ledger_entry', e.id, NULL::bigint, NULL::bigint,
               jsonb_build_object('transfer_id', e.transfer_id)
          FROM ledger_entries e
         WHERE NOT EXISTS (SELECT 1 FROM transfers t WHERE t.id = e.transfer_id)""",

    # 6. The entries say what the transfer says: exactly one debit of `amount` on
    #    from_account_id and one credit of `amount` on to_account_id. Catches money
    #    posted to the wrong account, and a transfer row edited after posting.
    "entries_match_transfer": """
        SELECT 'transfer', t.id, t.amount,
               COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'credit' AND e.account_id = t.to_account_id), 0),
               jsonb_build_object(
                   'entries', COUNT(*),
                   'from_account_id', t.from_account_id, 'to_account_id', t.to_account_id,
                   'debit_on_from', COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'debit' AND e.account_id = t.from_account_id), 0),
                   'credit_on_to', COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'credit' AND e.account_id = t.to_account_id), 0),
                   'accounts', jsonb_agg(DISTINCT e.account_id))
          FROM transfers t
          JOIN ledger_entries e ON e.transfer_id = t.id
         GROUP BY t.id
        HAVING COUNT(*) <> 2
            OR COUNT(*) FILTER (WHERE e.direction = 'debit'  AND e.account_id = t.from_account_id AND e.amount = t.amount) <> 1
            OR COUNT(*) FILTER (WHERE e.direction = 'credit' AND e.account_id = t.to_account_id   AND e.amount = t.amount) <> 1""",

    # 7. The status on the transfer is the last status in its audit trail.
    "status_matches_history": """
        SELECT 'transfer', t.id, NULL::bigint, NULL::bigint,
               jsonb_build_object('status', t.status, 'last_history_status', h.to_status)
          FROM transfers t
          LEFT JOIN (SELECT DISTINCT ON (transfer_id) transfer_id, to_status
                       FROM transfer_status_changes
                      ORDER BY transfer_id, id DESC) h ON h.transfer_id = t.id
         WHERE h.to_status IS DISTINCT FROM t.status""",
}

_running_here = False  # one run per process; the job_locks row covers other processes


@asynccontextmanager
async def _connection(pool: asyncpg.Pool | None):
    if pool is not None:              # tests pass their own pool
        async with pool.acquire() as conn:
            yield conn
    else:
        conn = await db.connect()
        try:
            yield conn
        finally:
            await conn.close()


async def run(triggered_by: str, pool: asyncpg.Pool | None = None) -> dict:
    global _running_here
    if _running_here:
        raise JobAlreadyRunning()
    _running_here = True
    try:
        return await _run(triggered_by, pool)
    finally:
        _running_here = False


async def _run(triggered_by: str, pool: asyncpg.Pool | None) -> dict:
    async with _connection(pool) as lock_conn:
        # --- single-run guard, before any other connection is taken -------------
        await lock_conn.execute("BEGIN")
        try:
            await lock_conn.execute(
                "SELECT id FROM job_locks WHERE job_name = $1 FOR UPDATE NOWAIT", JOB_NAME
            )
        except asyncpg.LockNotAvailableError:
            await lock_conn.execute("ROLLBACK")
            raise JobAlreadyRunning() from None

        try:
            async with _connection(pool) as conn:
                run_id = await _checks(conn, triggered_by)
                await lock_conn.execute("UPDATE job_locks SET last_run_at = now() WHERE job_name = $1", JOB_NAME)
                await lock_conn.execute("COMMIT")
                return await get_run(conn, run_id)
        finally:
            if lock_conn.is_in_transaction():
                await lock_conn.execute("ROLLBACK")


async def _checks(conn: asyncpg.Connection, triggered_by: str) -> int:
    run_id = await conn.fetchval(
        "INSERT INTO reconciliation_runs (triggered_by, status) VALUES ($1, 'running') RETURNING id",
        triggered_by,
    )
    counts: dict[str, int] = {}
    try:
        # --- all checks in one snapshot -----------------------------------------
        await conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
        entries_scanned = await conn.fetchval("SELECT count(*) FROM ledger_entries")
        for check_name, sql in CHECKS.items():
            rows = await conn.fetch(sql)
            counts[check_name] = len(rows)
            for r in rows:
                await conn.execute(
                    """INSERT INTO reconciliation_mismatches
                           (run_id, check_name, entity_type, entity_id, expected, actual, details)
                       VALUES ($1, $2, $3, $4, $5, $6, $7)""",
                    run_id, check_name, r[0], r[1], r[2], r[3], r[4],
                )
        total = sum(counts.values())
        await conn.execute(
            """UPDATE reconciliation_runs
                  SET status = $2, finished_at = clock_timestamp(), checks_run = $3,
                      mismatch_count = $4, entries_scanned = $5
                WHERE id = $1""",
            run_id, "passed" if total == 0 else "failed", len(CHECKS), total, entries_scanned,
        )
        await conn.execute("COMMIT")
    except Exception as exc:
        if conn.is_in_transaction():
            await conn.execute("ROLLBACK")
        await conn.execute(
            "UPDATE reconciliation_runs SET status = 'error', finished_at = clock_timestamp(), error = $2 WHERE id = $1",
            run_id, repr(exc),
        )
        raise
    return run_id


async def get_run(conn: asyncpg.Connection, run_id: int) -> dict | None:
    run_row = await conn.fetchrow("SELECT * FROM reconciliation_runs WHERE id = $1", run_id)
    if run_row is None:
        return None
    mismatches = await conn.fetch(
        """SELECT check_name, entity_type, entity_id, expected, actual, details
             FROM reconciliation_mismatches WHERE run_id = $1 ORDER BY id""",
        run_id,
    )
    out = {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in dict(run_row).items()}
    out["mismatches"] = [dict(m) for m in mismatches]
    return json.loads(json.dumps(out, default=str))


async def cleanup_idempotency_keys(pool: asyncpg.Pool | None = None, older_than_hours: int = 24,
                                   batch: int = 10_000) -> int:
    """Delete old keys in batches, so no single statement locks or bloats for long."""
    pool = pool or db.pool()
    deleted = 0
    while True:
        n = await pool.fetchval(
            """WITH d AS (DELETE FROM idempotency_keys
                           WHERE id IN (SELECT id FROM idempotency_keys
                                         WHERE created_at < now() - make_interval(hours => $1)
                                         LIMIT $2)
                       RETURNING 1)
               SELECT count(*) FROM d""",
            older_than_hours, batch,
        )
        deleted += n
        if n < batch:
            return deleted
