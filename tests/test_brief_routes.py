"""The brief's section 9 paths preserve existing money and admin semantics."""
import pytest

from tests.conftest import ADMIN_HEADERS, key


async def test_topup_body_wallet_id_is_part_of_idempotency(api, client, pool):
    u, w = await api.user_with_wallet()
    other = await api.wallet(u, 'other')
    headers = {**key(), 'X-User-Id': str(u)}
    first = await client.post('/transfers/topup', headers=headers, json={'wallet_id': w, 'amount': 10000})
    assert first.status_code == 201, first.text
    replay = await client.post('/transfers/topup', headers=headers, json={'wallet_id': w, 'amount': 10000})
    assert replay.content == first.content and replay.headers['Idempotent-Replayed'] == 'true'
    reused = await client.post('/transfers/topup', headers=headers, json={'wallet_id': other, 'amount': 10000})
    assert reused.status_code == 422 and reused.json()['code'] == 'IDEMPOTENCY_KEY_REUSED'
    assert await pool.fetchval('SELECT balance FROM accounts WHERE id=$1', w) == 10000
    assert await pool.fetchval('SELECT balance FROM accounts WHERE id=$1', other) == 0


async def test_withdraw_body_path_charges_fee(api, client, pool):
    u, w = await api.user_with_wallet(balance=10000)
    response = await client.post('/transfers/withdraw', headers={**key(), 'X-User-Id': str(u)},
                                 json={'wallet_id': w, 'amount': 1000})
    assert response.status_code == 201, response.text
    assert await pool.fetchval('SELECT balance FROM accounts WHERE id=$1', w) == 8500


async def test_brief_reverse_path_is_admin_only(api, client, pool):
    u, w = await api.user_with_wallet(balance=10000)
    _, dst = await api.user_with_wallet()
    t = (await api.transfer(u, w, dst, 1000)).json()
    path = f"/transfers/{t['id']}/reverse"
    refused = await client.post(path, headers={**key(), 'X-User-Id': str(u)}, json={})
    assert refused.status_code == 401
    response = await client.post(path, headers={**ADMIN_HEADERS, **key()}, json={'reason': 'operator correction'})
    assert response.status_code == 201 and response.json()['parent_transfer_id'] == t['id']
    assert await pool.fetchval('SELECT balance FROM accounts WHERE id=$1', w) == 10000


async def test_risk_queue_has_held_and_flagged_allowed_transfers(api, client, pool):
    u, src = await api.user_with_wallet(balance=20000000)
    _, dst = await api.user_with_wallet()
    await pool.execute("UPDATE users SET kyc_status='verified' WHERE id=$1", u)
    await pool.execute("UPDATE accounts SET created_at=now()-interval '31 days' WHERE id=$1", src)
    allowed = await api.transfer(u, src, dst, 1100000)
    assert allowed.status_code == 201
    held = await api.transfer(u, src, dst, 6000000)
    assert held.status_code == 202
    assert (await client.get('/admin/risk/queue')).status_code == 401
    result = await client.get('/admin/risk/queue?limit=200', headers=ADMIN_HEADERS)
    assert result.status_code == 200
    queue = {t['id']: t for t in result.json()['transfers']}
    assert queue[allowed.json()['id']]['status'] == 'completed'
    assert 'NEW_PAYEE_LARGE' in {f['rule'] for f in queue[allowed.json()['id']]['risk_flags']}
    assert queue[held.json()['id']]['status'] == 'held'


@pytest.mark.parametrize('decision', ['release', 'reverse', 'reject'])
async def test_risk_decision_releases_or_rejects_without_reversal_postings(api, client, pool, decision):
    u, src = await api.user_with_wallet(balance=10000000)
    _, dst = await api.user_with_wallet()
    held = (await api.transfer(u, src, dst, 6000000)).json()
    path = f"/admin/risk/{held['id']}/decision"
    body = {'decision': decision, 'reason': 'manual decision'}
    assert (await client.post(path, headers=key(), json=body)).status_code == 401
    headers = {**ADMIN_HEADERS, **key()}
    result = await client.post(path, headers=headers, json=body)
    assert result.status_code == 200, result.text
    assert result.json()['status'] == ('completed' if decision == 'release' else 'rejected')
    assert await pool.fetchval('SELECT count(*) FROM ledger_entries WHERE transfer_id=$1', held['id']) == (2 if decision == 'release' else 0)
    assert await pool.fetchval('SELECT reason FROM transfer_status_changes WHERE transfer_id=$1 ORDER BY id DESC LIMIT 1', held['id']) == body['reason']
    replay = await client.post(path, headers=headers, json=body)
    assert replay.content == result.content and replay.headers['Idempotent-Replayed'] == 'true'
    body['decision'] = 'reject' if decision == 'release' else 'release'
    assert (await client.post(path, headers=headers, json=body)).status_code == 422
