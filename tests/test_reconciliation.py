"""Milestone 4 acceptance test.

Seed 10,000 transfers, then corrupt the data directly in the database:
  (a) change one entry's amount, (b) delete one credit, (c) change one stored balance.
The job must report exactly those three problems and nothing else.

Each corruption shows up in every check that it genuinely breaks:
  (a) entry amount on wallet W1 of transfer T1 -> transfer_balance[T1], stored_balance[W1],
                                                  entries_match_transfer[T1] (credit no longer = amount)
  (b) credit of transfer T2 on wallet W2 deleted -> transfer_balance[T2], stored_balance[W2],
                                                  entries_match_transfer[T2] (one entry, not two)
  (c) stored balance of wallet W3 changed        -> stored_balance[W3]
  (a)+(b) together also unbalance the whole ledger -> one total_balance row.
That is 8 rows. (Before migration 004 added entries_match_transfer it was 6.)
The test asserts that set exactly: no other transfer, account or check appears.
"""
import asyncio

import asyncpg
import pytest

from app import reconciliation
from app.db import create_pool
from scripts.seed import seed
from tests.conftest import recreate_database


@pytest.fixture(scope="module")
async def recon_pool():
    dsn = await recreate_database("wallet_recon_test")
    p = await create_pool(dsn, min_size=2, max_size=5)
    async with p.acquire() as conn:
        await seed(conn, users=200, wallets_per_user=2, transfers=10_000, verbose=False)
    yield p
    await p.close()


async def test_clean_ledger_passes(recon_pool):
    result = await reconciliation.run("test", pool=recon_pool)
    assert result["status"] == "passed"
    assert result["mismatch_count"] == 0
    assert result["checks_run"] == len(reconciliation.CHECKS)
    assert await recon_pool.fetchval("SELECT count(*) FROM transfers") == 10_000


async def test_reports_exactly_the_three_corruptions(recon_pool):
    async with recon_pool.acquire() as conn:
        # Pick three different peer transfers / wallets.
        t1, w1, e1 = await conn.fetchrow(
            """SELECT e.transfer_id, e.account_id, e.id FROM ledger_entries e JOIN transfers t ON t.id = e.transfer_id
                WHERE t.type = 'peer_transfer' AND e.direction = 'credit' ORDER BY e.id LIMIT 1""")
        t2, w2, e2 = await conn.fetchrow(
            """SELECT e.transfer_id, e.account_id, e.id FROM ledger_entries e JOIN transfers t ON t.id = e.transfer_id
                WHERE t.type = 'peer_transfer' AND e.direction = 'credit'
                  AND e.account_id <> $1 AND e.transfer_id <> $2 ORDER BY e.id DESC LIMIT 1""", w1, t1)
        w3 = await conn.fetchval(
            "SELECT id FROM accounts WHERE kind = 'user_wallet' AND id NOT IN ($1, $2) ORDER BY id LIMIT 1", w1, w2)

        # Corrupt the data behind the application's back. The append-only and FK
        # triggers would refuse this, so the test bypasses them the way an attacker
        # or a bad manual fix with superuser rights would.
        async with conn.transaction():
            await conn.execute("SET LOCAL session_replication_role = replica")
            await conn.execute("UPDATE ledger_entries SET amount = amount + 777 WHERE id = $1", e1)   # (a)
            await conn.execute("DELETE FROM ledger_entries WHERE id = $1", e2)                       # (b)
            await conn.execute("UPDATE accounts SET balance = balance + 12345 WHERE id = $1", w3)    # (c)

    result = await reconciliation.run("test", pool=recon_pool)
    assert result["status"] == "failed"

    found = {(m["check_name"], m["entity_id"]) for m in result["mismatches"]}
    assert found == {
        ("total_balance", None),
        ("transfer_balance", t1), ("transfer_balance", t2),
        ("stored_balance", w1), ("stored_balance", w2), ("stored_balance", w3),
        ("entries_match_transfer", t1), ("entries_match_transfer", t2),
    }
    assert result["mismatch_count"] == 8

    by_key = {(m["check_name"], m["entity_id"]): m for m in result["mismatches"]}
    assert by_key[("stored_balance", w3)]["actual"] - by_key[("stored_balance", w3)]["expected"] == 12345
    assert by_key[("stored_balance", w1)]["expected"] - by_key[("stored_balance", w1)]["actual"] == 777

    # One row per run and one row per problem were saved.
    run_row = await recon_pool.fetchrow("SELECT * FROM reconciliation_runs WHERE id = $1", result["id"])
    assert run_row["status"] == "failed" and run_row["finished_at"] is not None
    assert await recon_pool.fetchval(
        "SELECT count(*) FROM reconciliation_mismatches WHERE run_id = $1", result["id"]) == 8

    # The job reports but never fixes: data is still corrupted afterwards.
    assert await recon_pool.fetchval("SELECT count(*) FROM ledger_entries WHERE id = $1", e2) == 0


async def test_only_one_run_at_a_time(recon_pool):
    async with recon_pool.acquire() as holder:
        await holder.execute("BEGIN")
        await holder.execute("SELECT 1 FROM job_locks WHERE job_name = 'reconciliation' FOR UPDATE")
        with pytest.raises(reconciliation.JobAlreadyRunning):
            await reconciliation.run("test", pool=recon_pool)
        await holder.execute("ROLLBACK")


async def test_concurrent_runs_one_wins(recon_pool):
    results = await asyncio.gather(*[reconciliation.run("test", pool=recon_pool) for _ in range(3)],
                                   return_exceptions=True)
    ok = [r for r in results if isinstance(r, dict)]
    busy = [r for r in results if isinstance(r, reconciliation.JobAlreadyRunning)]
    assert len(ok) >= 1 and len(ok) + len(busy) == 3


async def test_ledger_entries_are_append_only(recon_pool):
    async with recon_pool.acquire() as conn:
        entry_id = await conn.fetchval("SELECT min(id) FROM ledger_entries")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("UPDATE ledger_entries SET amount = 1 WHERE id = $1", entry_id)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("DELETE FROM ledger_entries WHERE id = $1", entry_id)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("TRUNCATE ledger_entries CASCADE")


async def test_unbalanced_transfer_cannot_commit(recon_pool):
    async with recon_pool.acquire() as conn:
        w = await conn.fetchval("SELECT id FROM accounts WHERE kind = 'user_wallet' LIMIT 1")
        cash_in = await conn.fetchval("SELECT id FROM accounts WHERE system_code = 'cash_in'")
        with pytest.raises(asyncpg.CheckViolationError, match="unbalanced"):
            async with conn.transaction():
                t = await conn.fetchval(
                    """INSERT INTO transfers (type, status, amount, from_account_id, to_account_id)
                       VALUES ('top_up', 'completed', 100, $1, $2) RETURNING id""", cash_in, w)
                await conn.execute(
                    "INSERT INTO ledger_entries (transfer_id, account_id, direction, amount) VALUES ($1, $2, 'debit', 100)",
                    t, cash_in)
                await conn.execute(
                    "INSERT INTO ledger_entries (transfer_id, account_id, direction, amount) VALUES ($1, $2, 'credit', 90)",
                    t, w)


async def test_wallet_balance_cannot_go_negative(recon_pool):
    async with recon_pool.acquire() as conn:
        w = await conn.fetchval("SELECT id FROM accounts WHERE kind = 'user_wallet' LIMIT 1")
        with pytest.raises(asyncpg.CheckViolationError, match="accounts_user_wallet_non_negative"):
            await conn.execute("UPDATE accounts SET balance = -1 WHERE id = $1", w)
