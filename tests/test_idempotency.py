"""Milestone 3 acceptance tests: never charge twice."""
import asyncio
import uuid

from tests.conftest import key


async def count_transfers(pool, src):
    return await pool.fetchval("SELECT count(*) FROM transfers WHERE from_account_id = $1", src)


async def test_same_request_five_times_in_a_row(api, pool):
    u, src = await api.user_with_wallet("Idem Seq", balance=100_000)
    _, dst = await api.user_with_wallet("Idem Seq Dst")
    k = str(uuid.uuid4())
    responses = [await api.transfer(u, src, dst, 2_500, note="lunch", idem=k) for _ in range(5)]

    assert await count_transfers(pool, src) == 1
    assert {r.status_code for r in responses} == {201}
    assert len({r.content for r in responses}) == 1, "all 5 responses must be byte-identical"
    assert [r.headers.get("Idempotent-Replayed") for r in responses] == [None] + ["true"] * 4
    assert await pool.fetchval("SELECT balance FROM accounts WHERE id = $1", src) == 97_500


async def test_same_key_ten_times_in_parallel(api, pool):
    u, src = await api.user_with_wallet("Idem Par", balance=100_000)
    _, dst = await api.user_with_wallet("Idem Par Dst")
    k = str(uuid.uuid4())
    responses = await asyncio.gather(*[api.transfer(u, src, dst, 1_000, idem=k) for _ in range(10)])

    assert await count_transfers(pool, src) == 1
    assert {r.status_code for r in responses} == {201}
    assert len({r.content for r in responses}) == 1
    assert await pool.fetchval("SELECT balance FROM accounts WHERE id = $1", src) == 99_000


async def test_same_key_different_amount_is_rejected(api, pool):
    u, src = await api.user_with_wallet("Idem Diff", balance=100_000)
    _, dst = await api.user_with_wallet("Idem Diff Dst")
    k = str(uuid.uuid4())
    first = await api.transfer(u, src, dst, 1_000, idem=k)
    second = await api.transfer(u, src, dst, 9_000, idem=k)

    assert first.status_code == 201
    assert second.status_code == 422
    assert second.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert set(second.json()) == {"code", "message", "request_id"}
    assert await count_transfers(pool, src) == 1
    assert await pool.fetchval("SELECT balance FROM accounts WHERE id = $1", src) == 99_000


async def test_missing_or_bad_key_is_400(api, client):
    u, src = await api.user_with_wallet("Idem Missing", balance=10_000)
    body = {"from_wallet_id": src, "to_wallet_id": src + 1, "amount": 1}
    r = await client.post("/transfers", headers={"X-User-Id": str(u)}, json=body)
    assert r.status_code == 400 and r.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    r = await client.post("/transfers", headers={"X-User-Id": str(u), "Idempotency-Key": "not-a-uuid"}, json=body)
    assert r.status_code == 400 and r.json()["code"] == "IDEMPOTENCY_KEY_INVALID"


async def test_failed_request_replays_the_same_failure(api, pool):
    """A retry of a request that failed for business reasons gets the same answer,
    even if the wallet has since been topped up (the key's first response wins)."""
    u, src = await api.user_with_wallet("Idem Fail", balance=500)
    _, dst = await api.user_with_wallet("Idem Fail Dst")
    k = str(uuid.uuid4())
    first = await api.transfer(u, src, dst, 1_000, idem=k)
    await api.topup(u, src, 10_000)
    again = await api.transfer(u, src, dst, 1_000, idem=k)
    assert first.status_code == again.status_code == 422
    assert first.content == again.content
    assert await count_transfers(pool, src) == 0


async def test_keys_are_scoped_per_user(api, client, pool):
    """Two users may pick the same UUID; each gets their own transfer."""
    k = str(uuid.uuid4())
    u1, w1 = await api.user_with_wallet("Scope One", balance=10_000)
    u2, w2 = await api.user_with_wallet("Scope Two", balance=10_000)
    r1 = await api.transfer(u1, w1, w2, 100, idem=k)
    r2 = await api.transfer(u2, w2, w1, 100, idem=k)
    assert r1.status_code == r2.status_code == 201
    assert r1.json()["id"] != r2.json()["id"]


async def test_every_error_has_one_shape(api, client):
    u, w = await api.user_with_wallet("Shape", balance=100)
    for r in [
        await client.get(f"/wallets/{w}/balance"),                                       # 401
        await client.get(f"/wallets/{w}/balance", headers={"X-User-Id": str(u + 1)}),   # 403
        await client.get("/wallets/999999999/balance", headers={"X-User-Id": str(u)}),  # 404
        await client.post("/transfers", headers={**key(), "X-User-Id": str(u)}, json={"amount": -5}),  # 400
        await client.get("/no/such/route"),                                               # 404 (router)
        await client.delete(f"/wallets/{w}/balance"),                                     # 405
    ]:
        assert set(r.json()) == {"code", "message", "request_id"}, r.text
