"""HTTP reconciliation accepts work before it runs and retains the database job lock."""
import asyncio

import asyncpg

from app import db, reconciliation
from tests.conftest import ADMIN_HEADERS, key


async def test_202_replay_and_report_while_checks_are_running(client, pool, monkeypatch):
    entered, finish = asyncio.Event(), asyncio.Event()
    original = reconciliation._checks

    async def slow(conn, actor, run_id=None):
        entered.set()
        await finish.wait()
        return await original(conn, actor, run_id)

    monkeypatch.setattr(reconciliation, "_checks", slow)
    headers = {**ADMIN_HEADERS, **key()}
    try:
        response = await asyncio.wait_for(client.post('/admin/reconciliation/run', headers=headers), 5)
        assert response.status_code == 202, response.text
        accepted = response.json()
        assert set(accepted) == {'id', 'status'} and accepted['status'] == 'running'
        await asyncio.wait_for(entered.wait(), 5)
        report = await client.get(f"/admin/reconciliation/runs/{accepted['id']}", headers=ADMIN_HEADERS)
        assert report.status_code == 200 and report.json()['status'] == 'running'
        replay = await client.post('/admin/reconciliation/run', headers=headers)
        assert replay.status_code == 202 and replay.content == response.content
        assert replay.headers['Idempotent-Replayed'] == 'true'
        busy_headers = {**ADMIN_HEADERS, **key()}
        busy = await client.post('/admin/reconciliation/run', headers=busy_headers)
        assert busy.status_code == 409 and busy.json()['code'] == 'JOB_ALREADY_RUNNING'
        # The SQL lock, rather than just the process guard, excludes other processes.
        conn = await db.connect()
        try:
            await conn.execute('BEGIN')
            try:
                await conn.execute("SELECT id FROM job_locks WHERE job_name = 'reconciliation' FOR UPDATE NOWAIT")
                assert False, 'background task must retain its lock'
            except asyncpg.LockNotAvailableError:
                pass
            await conn.execute('ROLLBACK')
        finally:
            await conn.close()
    finally:
        finish.set()
        await reconciliation.shutdown()
    report = await client.get(f"/admin/reconciliation/runs/{accepted['id']}", headers=ADMIN_HEADERS)
    assert report.status_code == 200 and report.json()['status'] in ('passed', 'failed')
    assert 'mismatches' in report.json()
    # JOB_ALREADY_RUNNING must not consume this key.
    retry = await client.post('/admin/reconciliation/run', headers=busy_headers)
    assert retry.status_code == 202 and 'Idempotent-Replayed' not in retry.headers
    await reconciliation.shutdown()


async def test_background_failure_is_reported_and_releases_lock(client, pool, monkeypatch):
    async def broken(*args):
        raise RuntimeError('injected check failure')

    monkeypatch.setattr(reconciliation, '_checks', broken)
    response = await client.post('/admin/reconciliation/run', headers={**ADMIN_HEADERS, **key()})
    assert response.status_code == 202
    await reconciliation.shutdown()
    report = await client.get(f"/admin/reconciliation/runs/{response.json()['id']}", headers=ADMIN_HEADERS)
    assert report.status_code == 200
    assert report.json()['status'] == 'error'
    assert 'injected check failure' in report.json()['error']
    assert report.json()['finished_at'] is not None
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT id FROM job_locks WHERE job_name = 'reconciliation' FOR UPDATE NOWAIT")
