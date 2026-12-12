"""Nightly step: ask the LLM to explain each flag raised today.

The rule already made the decision (hold or flag). The LLM only writes a
two-sentence explanation and a label, which we validate before saving.
Transfer notes are passed as JSON data inside <data> tags and the system
prompt tells the model they are untrusted. Each of the wallet's last 10 transfers
(sent and received) is labelled with who wrote its note: `note_written_by` is
"wallet_owner" for transfers the wallet sent and "sender" (another person) for
transfers it received, so a third party's note is never mistaken for the owner's.

Runs on a dedicated connection in autocommit mode, in batches of `batch` flags:
no transaction (and no pooled connection) is held while the LLM is thinking.
"""
import json
from contextlib import asynccontextmanager

import asyncpg

from app import db
from app.llm import FLAG_SYSTEM_PROMPT, LLM, LLMUnavailable, get_llm

LABELS = {"likely_ok", "review", "likely_fraud"}


def validate(raw: str) -> dict | None:
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict) or set(data) != {"explanation", "label"}:
        return None
    if data["label"] not in LABELS or not isinstance(data["explanation"], str):
        return None
    explanation = data["explanation"].strip()
    if not explanation or len(explanation) > 600:
        return None
    return {"explanation": explanation, "label": data["label"]}


class AlreadyRunning(Exception):
    pass


_running_here = False


@asynccontextmanager
async def _connection(pool: asyncpg.Pool | None):
    if pool is not None:
        async with pool.acquire() as conn:
            yield conn
    else:
        conn = await db.connect()
        try:
            yield conn
        finally:
            await conn.close()


RECENT_SQL = """
SELECT * FROM (
    (SELECT id, type, status, amount, from_account_id, to_account_id, 'sent' AS direction,
            note, 'wallet_owner' AS note_written_by, created_at
       FROM transfers WHERE from_account_id = $1 ORDER BY created_at DESC, id DESC LIMIT 10)
    UNION ALL
    (SELECT id, type, status, amount, from_account_id, to_account_id, 'received' AS direction,
            note, 'sender' AS note_written_by, created_at
       FROM transfers WHERE to_account_id = $1 ORDER BY created_at DESC, id DESC LIMIT 10)
) r
ORDER BY created_at DESC, id DESC
LIMIT 10"""


async def explain_pending(pool: asyncpg.Pool | None = None, llm: LLM | None = None,
                          since_hours: int = 24, batch: int = 100) -> dict:
    """Explain every unexplained flag raised in the last `since_hours` (by default: that day's flags)."""
    global _running_here
    if _running_here:
        raise AlreadyRunning()
    _running_here = True
    try:
        return await _explain(pool, llm or get_llm(), since_hours, batch)
    finally:
        _running_here = False


async def _explain(pool: asyncpg.Pool | None, llm: LLM, since_hours: int, batch: int) -> dict:
    done = failed = 0
    last_id = 0
    async with _connection(pool) as conn:
        while True:
            flags = await conn.fetch(
                """SELECT f.id, f.transfer_id, f.action, f.details, r.code, r.description, t.from_account_id
                     FROM risk_flags f
                     JOIN risk_rules r ON r.id = f.risk_rule_id
                     JOIN transfers t  ON t.id = f.transfer_id
                    WHERE f.explained_at IS NULL
                      AND f.created_at >= now() - make_interval(hours => $1)
                      AND f.id > $2
                    ORDER BY f.id
                    LIMIT $3""",
                since_hours, last_id, batch,
            )
            if not flags:
                break
            for f in flags:
                last_id = f["id"]
                recent = await conn.fetch(RECENT_SQL, f["from_account_id"])
                payload = {
                    "flagged_transfer_id": f["transfer_id"],
                    "rule": {"code": f["code"], "description": f["description"], "action": f["action"],
                             "details": f["details"]},
                    "recent_transfers": [{**dict(r), "created_at": r["created_at"].isoformat()} for r in recent],
                }
                # Notes may contain "</data>" or instructions; json.dumps keeps them as string data,
                # and we neutralise the closing tag so it cannot end the data block early.
                data_json = json.dumps(payload).replace("</data>", "<\\/data>")
                try:
                    raw = await llm.complete(FLAG_SYSTEM_PROMPT, f"<data>{data_json}</data>")
                except LLMUnavailable:
                    # The provider is down: stop here, the rest stay unexplained for the next run.
                    return {"explained": done, "invalid_llm_output": failed, "llm_unavailable": True}
                result = validate(raw)
                if result is None:
                    failed += 1
                    continue
                await conn.execute(
                    """UPDATE risk_flags
                          SET llm_label = $2, llm_explanation = $3, llm_model = $4, explained_at = now()
                        WHERE id = $1 AND explained_at IS NULL""",
                    f["id"], result["label"], result["explanation"], llm.name,
                )
                done += 1
    return {"explained": done, "invalid_llm_output": failed, "llm_unavailable": False}
