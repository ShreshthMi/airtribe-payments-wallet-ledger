"""Milestone 2 acceptance test: Rs 500 in one wallet, 100 concurrent Rs 10 transfers.

Passes only if exactly 50 succeed, the wallet ends at Rs 0 and is never
negative, and total debits equal total credits. Repeated 20 times.
"""
import asyncio
from collections import Counter

import pytest


@pytest.mark.parametrize("run", range(20))
async def test_stampede(api, pool, run):
    sender, src = await api.user_with_wallet("Stampede Sender", balance=50_000)     # Rs 500
    _, dst = await api.user_with_wallet("Stampede Receiver")

    responses = await asyncio.gather(*[api.transfer(sender, src, dst, 1_000) for _ in range(100)])  # Rs 10 each

    codes = Counter(r.status_code for r in responses)
    assert codes == {201: 50, 422: 50}, codes
    assert all(r.json()["code"] == "INSUFFICIENT_FUNDS" for r in responses if r.status_code == 422)

    # Ends at exactly zero, both stored and computed from the ledger.
    stored = await pool.fetchval("SELECT balance FROM accounts WHERE id = $1", src)
    computed = await pool.fetchval(
        "SELECT SUM(CASE direction WHEN 'credit' THEN amount ELSE -amount END) FROM ledger_entries WHERE account_id = $1",
        src)
    assert stored == 0 and computed == 0
    assert await pool.fetchval("SELECT balance FROM accounts WHERE id = $1", dst) == 50_000

    # Never negative: replay the wallet's entries in commit order and check every running balance.
    min_running = await pool.fetchval(
        """SELECT MIN(running) FROM (
               SELECT SUM(CASE direction WHEN 'credit' THEN amount ELSE -amount END)
                      OVER (ORDER BY id) AS running
                 FROM ledger_entries WHERE account_id = $1) s""",
        src)
    assert min_running == 0

    # Exactly 50 transfers out of the wallet, each with balanced entries.
    assert await pool.fetchval(
        "SELECT count(*) FROM transfers WHERE from_account_id = $1 AND type = 'peer_transfer'", src) == 50
    unbalanced = await pool.fetchval(
        """SELECT count(*) FROM (
               SELECT transfer_id FROM ledger_entries GROUP BY transfer_id
               HAVING SUM(amount) FILTER (WHERE direction = 'debit')
                   <> SUM(amount) FILTER (WHERE direction = 'credit')) x""")
    assert unbalanced == 0

    # Whole ledger: total debits = total credits.
    d, c = await pool.fetchrow(
        """SELECT SUM(amount) FILTER (WHERE direction = 'debit'), SUM(amount) FILTER (WHERE direction = 'credit')
             FROM ledger_entries""")
    assert d == c


async def test_opposite_direction_transfers_do_not_deadlock(api, pool):
    """A->B and B->A at the same time: ascending-id locking means no deadlock."""
    ua, a = await api.user_with_wallet("Lock A", balance=100_000)
    ub, b = await api.user_with_wallet("Lock B", balance=100_000)
    calls = []
    for _ in range(50):
        calls.append(api.transfer(ua, a, b, 100))
        calls.append(api.transfer(ub, b, a, 100))
    responses = await asyncio.gather(*calls)
    assert {r.status_code for r in responses} == {201}, [r.text for r in responses if r.status_code != 201][:3]
    assert await pool.fetchval("SELECT balance FROM accounts WHERE id = $1", a) == 100_000
    assert await pool.fetchval("SELECT balance FROM accounts WHERE id = $1", b) == 100_000
