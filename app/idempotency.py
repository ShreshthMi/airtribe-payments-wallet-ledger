"""Idempotency-Key handling for every POST.

The flow, all inside ONE database transaction:

    BEGIN ISOLATION LEVEL READ COMMITTED
    INSERT INTO idempotency_keys ... ON CONFLICT DO NOTHING      <- claim the key first
      -> nothing inserted? we have seen this key: ROLLBACK, then
         same hash   -> replay the saved status code + body exactly
         other hash  -> 422 IDEMPOTENCY_KEY_REUSED, no money moves
    SAVEPOINT handler
    ... the operation (transfer, ledger entries, balances, audit) ...
      -> business error (e.g. INSUFFICIENT_FUNDS): ROLLBACK TO SAVEPOINT,
         the error response itself is saved, so a retry gets the same answer
    UPDATE idempotency_keys SET status='completed', response_code, response_body
    COMMIT

If two requests with the same key arrive at the same instant, the second
INSERT blocks on the unique index until the first commits, then sees the
conflict and replays. Unexpected errors (5xx) roll everything back, key
included, so the client can safely retry.
"""
import hashlib
import json
import uuid
from typing import Awaitable, Callable

import asyncpg
from fastapi import Request
from fastapi.responses import Response

from app import db
from app.errors import ApiError

Handler = Callable[[asyncpg.Connection], Awaitable[tuple[int, dict, int | None]]]


def request_hash(method: str, path: str, body: dict) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{method} {path}\n{canonical}".encode()).hexdigest()


def render(payload: dict) -> str:
    """The exact response bytes. Saved on the key row and replayed verbatim."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def parse_key(request: Request) -> uuid.UUID:
    raw = request.headers.get("Idempotency-Key")
    if not raw:
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "Every POST needs an Idempotency-Key header (a UUID)")
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise ApiError(400, "IDEMPOTENCY_KEY_INVALID", "Idempotency-Key must be a UUID") from None


def error_body(exc: ApiError, request_id: str) -> dict:
    return {"code": exc.code, "message": exc.message, "request_id": request_id}


async def run_idempotent(request: Request, user_id: int | None, body: dict, handler: Handler) -> Response:
    key = parse_key(request)
    req_hash = request_hash(request.method, request.url.path, body)
    request_id = request.state.request_id

    async with db.pool().acquire() as conn:
        await conn.execute("BEGIN ISOLATION LEVEL READ COMMITTED")
        try:
            key_row_id = await conn.fetchval(
                """INSERT INTO idempotency_keys
                       (user_id, idempotency_key, request_method, request_path, request_hash, status)
                   VALUES ($1, $2, $3, $4, $5, 'in_progress')
                   ON CONFLICT ON CONSTRAINT idempotency_keys_user_key DO NOTHING
                   RETURNING id""",
                user_id, key, request.method, request.url.path, req_hash,
            )

            if key_row_id is None:
                # Seen before. Nothing of ours to keep in this transaction.
                await conn.execute("ROLLBACK")
                prior = await conn.fetchrow(
                    """SELECT request_hash, status, response_code, response_body::text AS response_body
                         FROM idempotency_keys
                        WHERE user_id IS NOT DISTINCT FROM $1 AND idempotency_key = $2""",
                    user_id, key,
                )
                if prior["request_hash"] != req_hash:
                    raise ApiError(
                        422, "IDEMPOTENCY_KEY_REUSED",
                        "This Idempotency-Key was already used with a different request body",
                    )
                if prior["status"] != "completed":  # cannot normally happen: key and response commit together
                    raise ApiError(409, "IDEMPOTENCY_IN_PROGRESS", "The original request is still being processed")
                return Response(
                    prior["response_body"], status_code=prior["response_code"],
                    media_type="application/json", headers={"Idempotent-Replayed": "true"},
                )

            await conn.execute("SAVEPOINT handler")
            try:
                status, payload, transfer_id = await handler(conn)
            except ApiError as exc:
                await conn.execute("ROLLBACK TO SAVEPOINT handler")
                status, payload, transfer_id = exc.status, error_body(exc, request_id), None

            body_text = render(payload)
            await conn.execute(
                """UPDATE idempotency_keys
                      SET status = 'completed', response_code = $2, response_body = $3::text::json,
                          transfer_id = $4, completed_at = now()
                    WHERE id = $1""",
                key_row_id, status, body_text, transfer_id,
            )
            await conn.execute("COMMIT")
        except BaseException:
            if conn.is_in_transaction():
                await conn.execute("ROLLBACK")
            raise

    return Response(body_text, status_code=status, media_type="application/json")
