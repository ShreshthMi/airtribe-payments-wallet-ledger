"""The money path.

Every function here takes a connection that is ALREADY inside a transaction
(opened by app.idempotency.run_idempotent, READ COMMITTED). Nothing here
commits: the caller commits once the transfer, its ledger entries, the stored
balances, the audit row and the idempotency response are all written. If any
step raises, the caller rolls everything back.

Locking rules (deadlock avoidance):
  1. If a transfer row needs locking (release / reject / reverse), lock it first.
  2. Then lock account rows with SELECT ... FOR UPDATE, one at a time,
     in ascending account id order (lock_accounts below).
Every code path follows the same order, so no two transactions can wait on
each other in a cycle.
"""
from dataclasses import dataclass

import asyncpg

from app import risk
from app.errors import ApiError, forbidden, insufficient_funds, not_found


@dataclass(frozen=True)
class Leg:
    account_id: int
    direction: str  # 'debit' | 'credit'
    amount: int


# --------------------------------------------------------------------------
# Building blocks
# --------------------------------------------------------------------------
_SYSTEM_IDS: dict[str, int] = {}


async def system_account_id(conn: asyncpg.Connection, code: str) -> int:
    """System account ids never change after migration 002, so cache them (one less query per transfer)."""
    if code not in _SYSTEM_IDS:
        account_id = await conn.fetchval("SELECT id FROM accounts WHERE system_code = $1", code)
        if account_id is None:
            raise RuntimeError(f"system account {code!r} missing; did migrations run?")
        _SYSTEM_IDS[code] = account_id
    return _SYSTEM_IDS[code]


async def lock_accounts(conn: asyncpg.Connection, account_ids) -> dict[int, asyncpg.Record]:
    """Take row locks on accounts, strictly in ascending id order."""
    locked: dict[int, asyncpg.Record] = {}
    for account_id in sorted(set(account_ids)):
        row = await conn.fetchrow(
            """SELECT id, kind, user_id, balance, status, created_at
                 FROM accounts
                WHERE id = $1
                  FOR UPDATE""",
            account_id,
        )
        if row is None:
            raise not_found(f"Account {account_id}")
        locked[account_id] = row
    return locked


def check_funds(locked: dict[int, asyncpg.Record], legs: list[Leg]) -> None:
    """Re-check balances while holding the locks. System accounts may go negative."""
    net: dict[int, int] = {}
    for leg in legs:
        net[leg.account_id] = net.get(leg.account_id, 0) + (leg.amount if leg.direction == "credit" else -leg.amount)
    for account_id, delta in net.items():
        acct = locked[account_id]
        if acct["kind"] == "user_wallet":
            # Frozen or closed wallets can neither send nor receive.
            if acct["status"] != "active":
                raise ApiError(422, "ACCOUNT_NOT_ACTIVE", f"Account {account_id} is {acct['status']}")
            if acct["balance"] + delta < 0:
                raise insufficient_funds(account_id, acct["balance"], -delta)


async def insert_transfer(
    conn: asyncpg.Connection,
    *,
    type: str,
    status: str,
    amount: int,
    from_account_id: int,
    to_account_id: int,
    actor: str,
    initiated_by_user_id: int | None = None,
    parent_transfer_id: int | None = None,
    note: str | None = None,
    reason: str | None = None,
) -> int:
    transfer_id = await conn.fetchval(
        """INSERT INTO transfers (type, status, amount, from_account_id, to_account_id,
                                  initiated_by_user_id, parent_transfer_id, note)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
           RETURNING id""",
        type, status, amount, from_account_id, to_account_id,
        initiated_by_user_id, parent_transfer_id, note,
    )
    await conn.execute(
        """INSERT INTO transfer_status_changes (transfer_id, from_status, to_status, changed_by, reason)
           VALUES ($1, NULL, $2, $3, $4)""",
        transfer_id, status, actor, reason,
    )
    return transfer_id


async def change_status(
    conn: asyncpg.Connection, transfer_id: int, from_status: str, to_status: str, actor: str, reason: str | None
) -> None:
    updated = await conn.fetchval(
        """UPDATE transfers
              SET status = $3, updated_at = now()
            WHERE id = $1 AND status = $2
        RETURNING id""",
        transfer_id, from_status, to_status,
    )
    if updated is None:
        raise ApiError(409, "INVALID_STATUS_TRANSITION", f"Transfer {transfer_id} is not {from_status}")
    await conn.execute(
        """INSERT INTO transfer_status_changes (transfer_id, from_status, to_status, changed_by, reason)
           VALUES ($1, $2, $3, $4, $5)""",
        transfer_id, from_status, to_status, actor, reason,
    )


async def post_entries(conn: asyncpg.Connection, transfer_id: int, legs: list[Leg]) -> None:
    """Write the balanced ledger lines and move the stored balances.

    Caller must already hold FOR UPDATE locks on every account in `legs`.
    The deferred constraint trigger ledger_entries_balanced re-checks at COMMIT
    that debits = credits = transfer.amount.
    """
    for leg in legs:
        await conn.execute(
            """INSERT INTO ledger_entries (transfer_id, account_id, direction, amount)
               VALUES ($1, $2, $3, $4)""",
            transfer_id, leg.account_id, leg.direction, leg.amount,
        )
    net: dict[int, int] = {}
    for leg in legs:
        net[leg.account_id] = net.get(leg.account_id, 0) + (leg.amount if leg.direction == "credit" else -leg.amount)
    for account_id in sorted(net):
        await conn.execute(
            "UPDATE accounts SET balance = balance + $2, updated_at = now() WHERE id = $1",
            account_id, net[account_id],
        )


def two_legs(from_account_id: int, to_account_id: int, amount: int) -> list[Leg]:
    return [Leg(from_account_id, "debit", amount), Leg(to_account_id, "credit", amount)]


async def _wallet_owned_by(conn: asyncpg.Connection, wallet_id: int, user_id: int,
                           block_rejected_kyc: bool = True) -> asyncpg.Record:
    row = await conn.fetchrow(
        """SELECT a.id, a.kind, a.user_id, u.kyc_status
             FROM accounts a LEFT JOIN users u ON u.id = a.user_id
            WHERE a.id = $1""",
        wallet_id,
    )
    if row is None or row["kind"] != "user_wallet":
        raise not_found(f"Wallet {wallet_id}")
    if row["user_id"] != user_id:
        raise forbidden()
    # A user whose KYC was rejected cannot add or send money (they may still withdraw what they have).
    if block_rejected_kyc and row["kyc_status"] == "rejected":
        raise ApiError(403, "KYC_REJECTED", "KYC was rejected; only withdrawals are allowed")
    return row


async def _withdrawal_fee(conn: asyncpg.Connection) -> int:
    fee = await conn.fetchval(
        "SELECT flat_amount FROM fee_rules WHERE transfer_type = 'withdrawal' AND is_active"
    )
    return fee or 0


async def transfer_view(conn: asyncpg.Connection, transfer_id: int) -> dict:
    t = await conn.fetchrow(
        """SELECT id, type, status, amount, from_account_id, to_account_id,
                  parent_transfer_id, note, created_at
             FROM transfers WHERE id = $1""",
        transfer_id,
    )
    flags = await conn.fetch(
        """SELECT r.code AS rule, f.action
             FROM risk_flags f JOIN risk_rules r ON r.id = f.risk_rule_id
            WHERE f.transfer_id = $1 ORDER BY f.id""",
        transfer_id,
    )
    return {
        "id": t["id"],
        "type": t["type"],
        "status": t["status"],
        "amount": t["amount"],
        "from_account_id": t["from_account_id"],
        "to_account_id": t["to_account_id"],
        "parent_transfer_id": t["parent_transfer_id"],
        "note": t["note"],
        "created_at": t["created_at"].isoformat(),
        "risk_flags": [dict(f) for f in flags],
    }


# --------------------------------------------------------------------------
# Operations
# --------------------------------------------------------------------------
async def top_up(conn: asyncpg.Connection, *, user_id: int, wallet_id: int, amount: int) -> tuple[int, dict, int]:
    await _wallet_owned_by(conn, wallet_id, user_id)
    cash_in = await system_account_id(conn, "cash_in")
    legs = two_legs(cash_in, wallet_id, amount)

    locked = await lock_accounts(conn, [cash_in, wallet_id])
    check_funds(locked, legs)

    transfer_id = await insert_transfer(
        conn, type="top_up", status="completed", amount=amount,
        from_account_id=cash_in, to_account_id=wallet_id,
        actor=f"user:{user_id}", initiated_by_user_id=user_id,
    )
    await post_entries(conn, transfer_id, legs)
    return 201, await transfer_view(conn, transfer_id), transfer_id


async def peer_transfer(
    conn: asyncpg.Connection, *, user_id: int, from_wallet_id: int, to_wallet_id: int, amount: int, note: str | None
) -> tuple[int, dict, int]:
    if from_wallet_id == to_wallet_id:
        raise ApiError(400, "SAME_ACCOUNT", "Source and destination must differ")
    owner = await _wallet_owned_by(conn, from_wallet_id, user_id)
    dest = await conn.fetchrow("SELECT id, kind FROM accounts WHERE id = $1", to_wallet_id)
    if dest is None or dest["kind"] != "user_wallet":
        raise not_found(f"Wallet {to_wallet_id}")
    legs = two_legs(from_wallet_id, to_wallet_id, amount)

    # 1. Lock both wallets, ascending id.  2. Re-read balance under the lock.
    locked = await lock_accounts(conn, [from_wallet_id, to_wallet_id])
    check_funds(locked, legs)

    # 3. Fraud rules run inside this transaction, before any money moves.
    fired = await risk.evaluate(
        conn, transfer_type="peer_transfer", source=locked[from_wallet_id],
        to_account_id=to_wallet_id, amount=amount, kyc_status=owner["kyc_status"],
        same_owner=locked[from_wallet_id]["user_id"] == locked[to_wallet_id]["user_id"],
    )
    status = "held" if any(f.action == "hold" for f in fired) else "completed"

    transfer_id = await insert_transfer(
        conn, type="peer_transfer", status=status, amount=amount,
        from_account_id=from_wallet_id, to_account_id=to_wallet_id,
        actor=f"user:{user_id}", initiated_by_user_id=user_id, note=note,
        reason=("held by risk rules: " + ", ".join(f.code for f in fired if f.action == "hold")) if status == "held" else None,
    )
    await risk.record_flags(conn, transfer_id, fired)

    # 4. Held transfers move no money until an admin releases them.
    if status == "completed":
        await post_entries(conn, transfer_id, legs)
    return (202 if status == "held" else 201), await transfer_view(conn, transfer_id), transfer_id


async def withdraw(conn: asyncpg.Connection, *, user_id: int, wallet_id: int, amount: int) -> tuple[int, dict, int]:
    owner = await _wallet_owned_by(conn, wallet_id, user_id)
    cash_out = await system_account_id(conn, "cash_out")
    fee_revenue = await system_account_id(conn, "fee_revenue")
    fee = await _withdrawal_fee(conn)

    legs = two_legs(wallet_id, cash_out, amount)
    fee_legs = two_legs(wallet_id, fee_revenue, fee) if fee else []

    locked = await lock_accounts(conn, [wallet_id, cash_out, fee_revenue])
    check_funds(locked, legs + fee_legs)

    fired = await risk.evaluate(
        conn, transfer_type="withdrawal", source=locked[wallet_id], to_account_id=cash_out, amount=amount,
        kyc_status=owner["kyc_status"],
    )
    status = "held" if any(f.action == "hold" for f in fired) else "completed"
    transfer_id = await insert_transfer(
        conn, type="withdrawal", status=status, amount=amount,
        from_account_id=wallet_id, to_account_id=cash_out,
        actor=f"user:{user_id}", initiated_by_user_id=user_id,
        reason=("held by risk rules: " + ", ".join(f.code for f in fired if f.action == "hold")) if status == "held" else None,
    )
    await risk.record_flags(conn, transfer_id, fired)
    if status == "completed":
        await post_entries(conn, transfer_id, legs)
        if fee:
            fee_id = await insert_transfer(
                conn, type="fee", status="completed", amount=fee,
                from_account_id=wallet_id, to_account_id=fee_revenue,
                actor=f"user:{user_id}", initiated_by_user_id=user_id, parent_transfer_id=transfer_id,
            )
            await post_entries(conn, fee_id, fee_legs)
    return (202 if status == "held" else 201), await transfer_view(conn, transfer_id), transfer_id


async def _lock_transfer(conn: asyncpg.Connection, transfer_id: int) -> asyncpg.Record:
    row = await conn.fetchrow(
        """SELECT id, type, status, amount, from_account_id, to_account_id, initiated_by_user_id
             FROM transfers WHERE id = $1
              FOR UPDATE""",
        transfer_id,
    )
    if row is None:
        raise not_found(f"Transfer {transfer_id}")
    return row


async def release_held(conn: asyncpg.Connection, *, transfer_id: int, admin: str,
                       reason: str | None = None) -> tuple[int, dict, int]:
    t = await _lock_transfer(conn, transfer_id)
    if t["status"] != "held":
        raise ApiError(409, "INVALID_STATUS_TRANSITION", f"Transfer {transfer_id} is {t['status']}, not held")
    legs = two_legs(t["from_account_id"], t["to_account_id"], t["amount"])
    fee_legs: list[Leg] = []
    fee_revenue = None
    if t["type"] == "withdrawal":
        fee = await _withdrawal_fee(conn)
        if fee:
            fee_revenue = await system_account_id(conn, "fee_revenue")
            fee_legs = two_legs(t["from_account_id"], fee_revenue, fee)

    ids = [t["from_account_id"], t["to_account_id"]] + ([fee_revenue] if fee_revenue else [])
    locked = await lock_accounts(conn, ids)
    # Short of funds, or a wallet frozen right now: refuse the release (422) and leave the
    # transfer held. The condition may pass (a top-up, an unfreeze), and then a release with a
    # new key succeeds. Rejecting stays an explicit decision: admin /reject or sender /cancel.
    check_funds(locked, legs + fee_legs)

    await change_status(conn, transfer_id, "held", "completed", f"admin:{admin}", reason or "released after review")
    await post_entries(conn, transfer_id, legs)
    if fee_legs:
        fee_id = await insert_transfer(
            conn, type="fee", status="completed", amount=fee_legs[0].amount,
            from_account_id=t["from_account_id"], to_account_id=fee_revenue,
            actor=f"admin:{admin}", initiated_by_user_id=t["initiated_by_user_id"], parent_transfer_id=transfer_id,
        )
        await post_entries(conn, fee_id, fee_legs)
    return 200, await transfer_view(conn, transfer_id), transfer_id


async def reject_held(conn: asyncpg.Connection, *, transfer_id: int, admin: str, reason: str | None) -> tuple[int, dict, int]:
    t = await _lock_transfer(conn, transfer_id)
    if t["status"] != "held":
        raise ApiError(409, "INVALID_STATUS_TRANSITION", f"Transfer {transfer_id} is {t['status']}, not held")
    await change_status(conn, transfer_id, "held", "rejected", f"admin:{admin}", reason or "rejected after review")
    return 200, await transfer_view(conn, transfer_id), transfer_id


async def cancel_held(conn: asyncpg.Connection, *, transfer_id: int, user_id: int) -> tuple[int, dict, int]:
    """The sender can withdraw their own held transfer instead of waiting for a review."""
    t = await _lock_transfer(conn, transfer_id)
    if t["initiated_by_user_id"] != user_id:
        raise forbidden()
    if t["status"] != "held":
        raise ApiError(409, "INVALID_STATUS_TRANSITION", f"Transfer {transfer_id} is {t['status']}, not held")
    await change_status(conn, transfer_id, "held", "rejected", f"user:{user_id}", "cancelled by sender")
    return 200, await transfer_view(conn, transfer_id), transfer_id


async def reverse(conn: asyncpg.Connection, *, transfer_id: int, admin: str, reason: str | None) -> tuple[int, dict, int]:
    """Undo a completed transfer with a NEW transfer pointing at it. Entries are never edited."""
    t = await _lock_transfer(conn, transfer_id)
    if t["status"] != "completed" or t["type"] not in ("top_up", "peer_transfer", "withdrawal"):
        raise ApiError(409, "NOT_REVERSIBLE", f"Transfer {transfer_id} ({t['type']}, {t['status']}) cannot be reversed")
    legs = two_legs(t["to_account_id"], t["from_account_id"], t["amount"])
    locked = await lock_accounts(conn, [t["from_account_id"], t["to_account_id"]])
    check_funds(locked, legs)

    reversal_id = await insert_transfer(
        conn, type="reversal", status="completed", amount=t["amount"],
        from_account_id=t["to_account_id"], to_account_id=t["from_account_id"],
        actor=f"admin:{admin}", parent_transfer_id=transfer_id, note=reason,
    )
    await post_entries(conn, reversal_id, legs)
    await change_status(conn, transfer_id, "completed", "reversed", f"admin:{admin}", reason or "reversed")
    return 201, await transfer_view(conn, reversal_id), reversal_id
