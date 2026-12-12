"""Plain-English statement questions, answered from real ledger rows.

  1. The LLM turns the question into JSON (it never sees other users' data and never writes SQL).
  2. Our code validates that JSON strictly. Anything odd -> "I can only answer ...".
  3. We run OUR parameterized query, always filtered to the caller's own accounts
     (user_id comes from the authenticated request, never from the LLM).
  4. We return the number from the database plus the transfer ids behind it.
"""
import json
import re
from datetime import date

import asyncpg

from app.llm import LLM, QUESTION_SYSTEM_PROMPT

UNSUPPORTED = (
    "I can only answer four kinds of questions about your own statement: total sent to a person, "
    "total received, largest transfer, or number of transfers, each for a date range."
)
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'-]{0,59}$")
ALLOWED_KEYS = {"type", "counterparty", "from", "to"}
MAX_RANGE_DAYS = 366 * 5

# Shared range filter: dates are calendar days in IST, inclusive.
_RANGE = """e.created_at >= ($2::date)::timestamp AT TIME ZONE 'Asia/Kolkata'
        AND e.created_at <  ($3::date + 1)::timestamp AT TIME ZONE 'Asia/Kolkata'"""

SQL_SENT_TO = f"""
SELECT e.transfer_id, e.amount
  FROM ledger_entries e
  JOIN accounts mine ON mine.id = e.account_id AND mine.user_id = $1
  JOIN transfers t   ON t.id = e.transfer_id AND t.type = 'peer_transfer' AND t.status = 'completed'
  JOIN accounts cp   ON cp.id = t.to_account_id
  JOIN users u       ON u.id = cp.user_id
 WHERE e.direction = 'debit'
   AND u.id <> $1
   AND u.name ILIKE $4
   AND {_RANGE}
 ORDER BY e.created_at, e.transfer_id"""

SQL_RECEIVED = f"""
SELECT e.transfer_id, e.amount
  FROM ledger_entries e
  JOIN accounts mine ON mine.id = e.account_id AND mine.user_id = $1
  JOIN transfers t   ON t.id = e.transfer_id AND t.type = 'peer_transfer' AND t.status = 'completed'
  JOIN accounts src  ON src.id = t.from_account_id
 WHERE e.direction = 'credit'
   AND src.user_id <> $1
   AND {_RANGE}
 ORDER BY e.created_at, e.transfer_id"""

SQL_LARGEST = f"""
SELECT e.transfer_id, e.amount, e.direction, t.type
  FROM ledger_entries e
  JOIN accounts mine ON mine.id = e.account_id AND mine.user_id = $1
  JOIN transfers t   ON t.id = e.transfer_id
 WHERE {_RANGE}
 ORDER BY e.amount DESC, e.transfer_id
 LIMIT 1"""

SQL_COUNT = f"""
SELECT DISTINCT e.transfer_id
  FROM ledger_entries e
  JOIN accounts mine ON mine.id = e.account_id AND mine.user_id = $1
 WHERE {_RANGE}
 ORDER BY e.transfer_id"""


def validate(raw: str) -> dict | None:
    """Strictly validate the LLM's JSON. Returns None if it is not one of the four supported shapes."""
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict) or not set(data) <= ALLOWED_KEYS:
        return None
    qtype = data.get("type")
    if not isinstance(qtype, int) or isinstance(qtype, bool) or qtype not in (1, 2, 3, 4):
        return None
    try:
        frm = date.fromisoformat(data["from"])
        to = date.fromisoformat(data["to"])
    except (KeyError, TypeError, ValueError):
        return None
    if frm > to or (to - frm).days > MAX_RANGE_DAYS:
        return None
    counterparty = data.get("counterparty")
    if qtype == 1:
        if not isinstance(counterparty, str) or not NAME_RE.match(counterparty.strip()):
            return None
        counterparty = counterparty.strip()
    else:
        counterparty = None
    return {"type": qtype, "counterparty": counterparty, "from": frm, "to": to}


def _rupees(paise: int) -> str:
    return f"₹{paise // 100:,}.{paise % 100:02d}"


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def answer(conn: asyncpg.Connection, llm: LLM, user_id: int, question: str) -> dict:
    raw = await llm.complete(QUESTION_SYSTEM_PROMPT, f"<question>{question}</question>")
    parsed = validate(raw)
    if parsed is None:
        return {"supported": False, "answer": UNSUPPORTED, "value": None, "transfer_ids": []}

    frm, to = parsed["from"], parsed["to"]
    period = f"between {frm.isoformat()} and {to.isoformat()}"
    interpreted = {**parsed, "from": frm.isoformat(), "to": to.isoformat()}

    if parsed["type"] == 1:
        rows = await conn.fetch(SQL_SENT_TO, user_id, frm, to, f"%{_escape_like(parsed['counterparty'])}%")
        total = sum(r["amount"] for r in rows)
        text = f"You sent {_rupees(total)} to {parsed['counterparty']} {period}, across {len(rows)} transfer(s)."
        value, unit, ids = total, "paise", [r["transfer_id"] for r in rows]
    elif parsed["type"] == 2:
        rows = await conn.fetch(SQL_RECEIVED, user_id, frm, to)
        total = sum(r["amount"] for r in rows)
        text = f"You received {_rupees(total)} from other users {period}, across {len(rows)} transfer(s)."
        value, unit, ids = total, "paise", [r["transfer_id"] for r in rows]
    elif parsed["type"] == 3:
        row = await conn.fetchrow(SQL_LARGEST, user_id, frm, to)
        if row is None:
            text, value, ids = f"You had no transfers {period}.", 0, []
        else:
            verb = "out of" if row["direction"] == "debit" else "into"
            text = (f"Your largest transfer {period} was {_rupees(row['amount'])} "
                    f"({row['type'].replace('_', ' ')} {verb} your wallet), transfer #{row['transfer_id']}.")
            value, ids = row["amount"], [row["transfer_id"]]
        unit = "paise"
    else:
        rows = await conn.fetch(SQL_COUNT, user_id, frm, to)
        text = f"You made or received {len(rows)} transfer(s) {period}."
        value, unit, ids = len(rows), "count", [r["transfer_id"] for r in rows]

    return {"supported": True, "answer": text, "value": value, "unit": unit,
            "transfer_ids": ids, "interpreted_as": interpreted}
