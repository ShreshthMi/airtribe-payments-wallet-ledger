"""Optional owner-requested hardening: same-owner rules and operator identity."""
import pytest

from tests.conftest import ADMIN_HEADERS, key


async def test_same_owner_skips_only_payee_and_kyc_rules(api, pool):
    u, src = await api.user_with_wallet(balance=20000000)
    own = await api.wallet(u, 'savings')
    _, other = await api.user_with_wallet()
    same = await api.transfer(u, src, own, 1500000)
    assert same.status_code == 201, same.text
    assert not {'NEW_PAYEE_LARGE', 'UNVERIFIED_KYC_LARGE'} & {f['rule'] for f in same.json()['risk_flags']}
    outside = await api.transfer(u, src, other, 1500000)
    assert outside.status_code == 202
    assert {'NEW_PAYEE_LARGE', 'UNVERIFIED_KYC_LARGE'} <= {f['rule'] for f in outside.json()['risk_flags']}
    large = await api.transfer(u, src, own, 6000000)
    assert large.status_code == 202 and 'LARGE_AMOUNT' in {f['rule'] for f in large.json()['risk_flags']}


@pytest.mark.parametrize('path,body', [
    ('/admin/users/1/kyc', {'kyc_status': 'verified'}),
    ('/admin/transfers/1/release', None),
    ('/admin/transfers/1/reject', {}),
    ('/admin/transfers/1/reverse', {}),
    ('/transfers/1/reverse', {}),
    ('/admin/risk/1/decision', {'decision': 'release'}),
    ('/admin/reconciliation/run', None),
    ('/admin/risk-flags/explain', None),
])
async def test_every_admin_write_requires_identity(client, path, body):
    headers = {'X-Admin-Token': ADMIN_HEADERS['X-Admin-Token'], **key()}
    for identity in (None, '   '):
        if identity is not None:
            headers['X-Admin-Id'] = identity
        response = await client.post(path, headers=headers, json=body)
        assert response.status_code == 400, response.text
        assert response.json()['code'] == 'ADMIN_ID_REQUIRED'
        assert set(response.json()) == {'code', 'message', 'request_id'}


async def test_admin_reads_do_not_require_identity(client):
    response = await client.get('/admin/risk/queue', headers={'X-Admin-Token': ADMIN_HEADERS['X-Admin-Token']})
    assert response.status_code == 200
