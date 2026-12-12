"""Nightly step: ask the LLM to explain each flag raised today.

The rule already made the decision (hold or flag). The LLM only writes a
two-sentence explanation and a label, which we validate before saving.
Transfer notes are passed as JSON data inside <data> tags and the system
prompt tells the model they are untrusted.
"""
import json

import asyncpg

from app import db
from app.llm import FLAG_SYSTEM_PROMPT, LLM, get_llm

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


async def explain_pending(pool: asyncpg.Pool | None = None, llm: LLM | None = None, since_hours: int = 24) -> dict:
    pool = pool or db.pool()
    llm = llm or get_llm()
    done = failed = 0
    async with pool.acquire() as conn:
        flags = await conn.fetch(
            """SELECT f.id, f.transfer_id, f.action, f.details, r.code, r.description, t.from_account_id
                 FROM risk_flags f
                 JOIN risk_rules r ON r.id = f.risk_rule_id
                 JOIN transfers t  ON t.id = f.transfer_id
                WHERE f.explained_at IS NULL
                  AND f.created_at >= now() - make_interval(hours => $1)
                ORDER BY f.id""",
            since_hours,
        )
        for f in flags:
            recent = await conn.fetch(
                """SELECT id, type, status, amount, from_account_id, to_account_id, note, created_at
                     FROM transfers
                    WHERE from_account_id = $1 OR to_account_id = $1
                    ORDER BY created_at DESC, id DESC
                    LIMIT 10""",
                f["from_account_id"],
            )
            payload = {
                "flagged_transfer_id": f["transfer_id"],
                "rule": {"code": f["code"], "description": f["description"], "action": f["action"],
                         "details": f["details"]},
                "recent_transfers": [{**dict(r), "created_at": r["created_at"].isoformat()} for r in recent],
            }
            # Notes may contain "</data>" or instructions; json.dumps keeps them as string data,
            # and we neutralise the closing tag so it cannot end the data block early.
            data_json = json.dumps(payload).replace("</data>", "<\\/data>")
            result = validate(await llm.complete(FLAG_SYSTEM_PROMPT, f"<data>{data_json}</data>"))
            if result is None:
                failed += 1
                continue
            await conn.execute(
                """UPDATE risk_flags
                      SET llm_label = $2, llm_explanation = $3, llm_model = $4, explained_at = now()
                    WHERE id = $1""",
                f["id"], result["label"], result["explanation"], llm.name,
            )
            done += 1
    return {"explained": done, "invalid_llm_output": failed}
