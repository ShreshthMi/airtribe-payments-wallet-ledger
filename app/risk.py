"""Fraud rules. Each rule is a query (or a check on the already-locked source row)
that runs INSIDE the transfer transaction, before commit. Thresholds come from
the risk_rules table, never from code.

Index that keeps each rule fast:
  LARGE_AMOUNT      no query (compares the request amount)
  UNVERIFIED_KYC_LARGE no query (KYC status is read with the ownership check)
  NEW_WALLET_LARGE  no query (uses the source row we already locked FOR UPDATE)
  VELOCITY          transfers_from_created_idx (from_account_id, created_at DESC)
  AMOUNT_SPIKE      transfers_from_created_idx (from_account_id, created_at DESC)
  NEW_PAYEE_LARGE   transfers_from_to_idx      (from_account_id, to_account_id)
"""
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field

import asyncpg

OUTFLOW_TYPES = ("peer_transfer", "withdrawal")
AMOUNT_SPIKE_SQL = """SELECT avg(amount) FROM transfers
    WHERE from_account_id = $1 AND status = 'completed'
      AND created_at >= now() - make_interval(secs => $2)
      AND type = ANY($3::text[])"""


@dataclass
class Fired:
    rule_id: int
    code: str
    action: str
    details: dict = field(default_factory=dict)


async def evaluate(
    conn: asyncpg.Connection,
    *,
    transfer_type: str,
    source: asyncpg.Record,
    to_account_id: int,
    amount: int,
    kyc_status: str | None = None,
    same_owner: bool = False,
    timings: dict | None = None,
) -> list[Fired]:
    rules = await conn.fetch(
        """SELECT id, code, action, amount_threshold, window_seconds, max_count, amount_multiplier
             FROM risk_rules WHERE is_active ORDER BY id"""
    )
    fired: list[Fired] = []
    for r in rules:
        started = time.perf_counter()
        hit: dict | None = None

        if r["code"] == "LARGE_AMOUNT":
            if amount >= r["amount_threshold"]:
                hit = {"amount": amount, "threshold": r["amount_threshold"]}

        elif r["code"] == "UNVERIFIED_KYC_LARGE":
            if not same_owner and kyc_status != "verified" and amount >= r["amount_threshold"]:
                hit = {"kyc_status": kyc_status, "amount": amount, "threshold": r["amount_threshold"]}

        elif r["code"] == "NEW_WALLET_LARGE":
            age = int((datetime.now(timezone.utc) - source["created_at"]).total_seconds())
            if age < r["window_seconds"] and amount >= r["amount_threshold"]:
                hit = {"wallet_age_seconds": age, "amount": amount, "threshold": r["amount_threshold"]}

        elif r["code"] == "VELOCITY":
            # We hold the FOR UPDATE lock on the source wallet, so every earlier
            # outflow from it has either committed (and is counted) or is still
            # waiting behind us. The count cannot be raced.
            recent = await conn.fetchval(
                """SELECT count(*)
                     FROM transfers
                    WHERE from_account_id = $1
                      AND created_at > now() - make_interval(secs => $2)
                      AND type = ANY($3::text[])""",
                source["id"], r["window_seconds"], list(OUTFLOW_TYPES),
            )
            if recent + 1 > r["max_count"]:
                hit = {"count_in_window": recent + 1, "window_seconds": r["window_seconds"], "max_count": r["max_count"]}

        elif r["code"] == "AMOUNT_SPIKE":
            average = await conn.fetchval(
                AMOUNT_SPIKE_SQL, source["id"], r["window_seconds"], list(OUTFLOW_TYPES),
            )
            if average is not None and amount > average * r["amount_multiplier"]:
                hit = {"amount": amount, "average_amount_paise": str(average),
                       "multiplier": r["amount_multiplier"], "window_seconds": r["window_seconds"]}

        elif r["code"] == "NEW_PAYEE_LARGE":
            if not same_owner and transfer_type == "peer_transfer" and amount > r["amount_threshold"]:
                paid_before = await conn.fetchval(
                    """SELECT EXISTS (
                           SELECT 1 FROM transfers
                            WHERE from_account_id = $1 AND to_account_id = $2 AND status = 'completed')""",
                    source["id"], to_account_id,
                )
                if not paid_before:
                    hit = {"amount": amount, "threshold": r["amount_threshold"], "first_payment_to": to_account_id}

        if timings is not None:
            timings[r["code"]] = timings.get(r["code"], 0.0) + (time.perf_counter() - started)
        if hit is not None:
            fired.append(Fired(r["id"], r["code"], r["action"], hit))
    return fired


async def record_flags(conn: asyncpg.Connection, transfer_id: int, fired: list[Fired]) -> None:
    for f in fired:
        await conn.execute(
            """INSERT INTO risk_flags (transfer_id, risk_rule_id, action, details)
               VALUES ($1, $2, $3, $4)""",
            transfer_id, f.rule_id, f.action, f.details,
        )
