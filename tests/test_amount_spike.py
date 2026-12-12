"""Part A: exact spike boundary, history window/status, configuration, and payee boundary."""
import pytest

from app import db, risk
from scripts.seed import seed
from tests.conftest import recreate_database


async def test_spike_no_history_exact_boundary_and_above(api, pool):
    u, src = await api.user_with_wallet(balance=100000)
    _, dst = await api.user_with_wallet()
    first = await api.transfer(u, src, dst, 1000)
    assert first.status_code == 201 and not first.json()['risk_flags']
    exact = await api.transfer(u, src, dst, 5000)
    assert exact.status_code == 201  # exactly 5 x 1000 does not fire
    # Completed average is now 3000; strictly above 15000 is held.
    above = await api.transfer(u, src, dst, 15001)
    assert above.status_code == 202
    assert 'AMOUNT_SPIKE' in {f['rule'] for f in above.json()['risk_flags']}
    assert await pool.fetchval('SELECT count(*) FROM ledger_entries WHERE transfer_id=$1', above.json()['id']) == 0
    assert await pool.fetchval('SELECT balance FROM accounts WHERE id=$1', src) == 94000


@pytest.fixture(scope='module')
async def history_pool():
    dsn = await recreate_database('wallet_risk_history_test')
    p = await db.create_pool(dsn, min_size=1, max_size=2)
    async with p.acquire() as conn:
        await seed(conn, users=10, transfers=1000, verbose=False)
    yield p
    await p.close()


async def test_spike_excludes_old_uncompleted_incoming_fees_and_topups(history_pool):
    async with history_pool.acquire() as conn:
        src = await conn.fetchrow("SELECT * FROM accounts WHERE kind='user_wallet' ORDER BY id LIMIT 1")
        dst = await conn.fetchval("SELECT id FROM accounts WHERE kind='user_wallet' AND id<>$1 LIMIT 1", src['id'])
        # This isolated seeded DB has history spread across 181 days. Pin all outgoing history
        # outside the window, then add controlled unposted instructions and one completed outflow.
        async with conn.transaction():
            await conn.execute('SET LOCAL session_replication_role=replica')
            await conn.execute("UPDATE transfers SET created_at=now()-interval '31 days' WHERE from_account_id=$1", src['id'])
            await conn.execute("""INSERT INTO transfers(type,status,amount,from_account_id,to_account_id,parent_transfer_id,created_at)
                VALUES ('peer_transfer','held',1,$1,$2,NULL,now()),
                       ('peer_transfer','rejected',1,$1,$2,NULL,now()),
                       ('peer_transfer','reversed',1,$1,$2,NULL,now()),
                       ('fee','completed',1,$1,$2,(SELECT min(id) FROM transfers WHERE type='withdrawal'),now()),
                       ('peer_transfer','completed',1,$2,$1,NULL,now())""", src['id'], dst)
        flags = await risk.evaluate(conn, transfer_type='peer_transfer', source=src, to_account_id=dst, amount=10000)
        assert 'AMOUNT_SPIKE' not in {f.code for f in flags}
        async with conn.transaction():
            await conn.execute('SET LOCAL session_replication_role=replica')
            await conn.execute("""INSERT INTO transfers(type,status,amount,from_account_id,to_account_id)
                VALUES ('withdrawal','completed',1000,$1,$2)""", src['id'], dst)
        flags = await risk.evaluate(conn, transfer_type='peer_transfer', source=src, to_account_id=dst, amount=5001)
        assert 'AMOUNT_SPIKE' in {f.code for f in flags}
        async with conn.transaction():
            await conn.execute("UPDATE risk_rules SET amount_multiplier=6 WHERE code='AMOUNT_SPIKE'")
            flags = await risk.evaluate(conn, transfer_type='peer_transfer', source=src, to_account_id=dst, amount=5001)
            assert 'AMOUNT_SPIKE' not in {f.code for f in flags}


@pytest.mark.parametrize('amount,flagged', [(1000000, False), (1000001, True)])
async def test_new_payee_large_is_strictly_above_threshold(api, pool, amount, flagged):
    u, src = await api.user_with_wallet(balance=2000000)
    _, dst = await api.user_with_wallet()
    await pool.execute("UPDATE users SET kyc_status='verified' WHERE id=$1", u)
    result = await api.transfer(u, src, dst, amount)
    assert result.status_code == 201
    assert ('NEW_PAYEE_LARGE' in {f['rule'] for f in result.json()['risk_flags']}) == flagged
