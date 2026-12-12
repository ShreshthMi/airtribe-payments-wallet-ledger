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
included, so the client can safely retry. So do *transient* errors
(ApiError.retryable: JOB_ALREADY_RUNNING, SERVICE_BUSY, ...): they describe a
passing condition, not an answer, so they are never saved under the key.

Long admin jobs (reconciliation, flag explanations) use run_idempotent_detached
instead: the key is claimed and committed first, the pooled connection is given
back while the job runs on its own dedicated connections, and the response is
saved afterwards. A retry that arrives meanwhile gets 409 IDEMPOTENCY_IN_PROGRESS.
"""
import hashlib
import json
import uuid
from typing import Any, Awaitable, Callable

import asyncpg
from fastapi import Request
from fastapi.responses import Response

from app import db
from app.errors import ApiError

Handler = Callable[[asyncpg.Connection], Awaitable[tuple[int, dict, int | None]]]
Job = Callable[[], Awaitable[tuple[int, Any]]]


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


CLAIM_SQL = """INSERT INTO idempotency_keys
                   (user_id, idempotency_key, request_method, request_path, request_hash, status)
               VALUES ($1, $2, $3, $4, $5, 'in_progress')
               ON CONFLICT ON CONSTRAINT idempotency_keys_user_key DO NOTHING
               RETURNING id"""

SAVE_SQL = """UPDATE idempotency_keys
                 SET status = 'completed', response_code = $2, response_body = $3::text::json,
                     transfer_id = $4, completed_at = now()
               WHERE id = $1"""


async def _claim(conn: asyncpg.Connection, request: Request, user_id: int | None, key: uuid.UUID,
                 req_hash: str) -> int | None:
    """Insert the key row. None means the key was seen before."""
    try:
        return await conn.fetchval(CLAIM_SQL, user_id, key, request.method, request.url.path, req_hash)
    except asyncpg.ForeignKeyViolationError:
        # idempotency_keys.user_id references users: the caller does not exist.
        raise ApiError(404, "USER_NOT_FOUND", f"User {user_id} not found") from None


async def _replay(conn: asyncpg.Connection, user_id: int | None, key: uuid.UUID, req_hash: str) -> Response:
    prior = await conn.fetchrow(
        """SELECT request_hash, status, response_code, response_body::text AS response_body
             FROM idempotency_keys
            WHERE user_id IS NOT DISTINCT FROM $1 AND idempotency_key = $2""",
        user_id, key,
    )
    if prior is None:
        # The first attempt failed with a transient error and gave the key back just now.
        raise ApiError(409, "IDEMPOTENCY_IN_PROGRESS", "The original request is still being processed; retry")
    if prior["request_hash"] != req_hash:
        raise ApiError(
            422, "IDEMPOTENCY_KEY_REUSED",
            "This Idempotency-Key was already used with a different request body",
        )
    if prior["status"] != "completed":  # a detached job is still running under this key
        raise ApiError(409, "IDEMPOTENCY_IN_PROGRESS", "The original request is still being processed")
    return Response(
        prior["response_body"], status_code=prior["response_code"],
        media_type="application/json", headers={"Idempotent-Replayed": "true"},
    )


async def run_idempotent(request: Request, user_id: int | None, body: dict, handler: Handler) -> Response:
    key = parse_key(request)
    req_hash = request_hash(request.method, request.url.path, body)
    request_id = request.state.request_id

    async with db.acquire() as conn:
        await conn.execute("BEGIN ISOLATION LEVEL READ COMMITTED")
        try:
            key_row_id = await _claim(conn, request, user_id, key, req_hash)

            if key_row_id is None:
                # Seen before. Nothing of ours to keep in this transaction.
                await conn.execute("ROLLBACK")
                return await _replay(conn, user_id, key, req_hash)

            await conn.execute("SAVEPOINT handler")
            try:
                status, payload, transfer_id = await handler(conn)
            except ApiError as exc:
                if exc.retryable:
                    raise  # outer handler rolls back the key too: a retry runs again
                await conn.execute("ROLLBACK TO SAVEPOINT handler")
                status, payload, transfer_id = exc.status, error_body(exc, request_id), None

            body_text = render(payload)
            await conn.execute(SAVE_SQL, key_row_id, status, body_text, transfer_id)
            await conn.execute("COMMIT")
        except BaseException:
            if conn.is_in_transaction():
                await conn.execute("ROLLBACK")
            raise

    return Response(body_text, status_code=status, media_type="application/json")


async def run_idempotent_detached(request: Request, user_id: int | None, body: dict, job: Job) -> Response:
    """For long jobs: hold no pooled connection and no transaction while the job runs."""
    key = parse_key(request)
    req_hash = request_hash(request.method, request.url.path, body)
    request_id = request.state.request_id

    async with db.acquire() as conn:
        key_row_id = await _claim(conn, request, user_id, key, req_hash)   # autocommit: visible at once
        if key_row_id is None:
            return await _replay(conn, user_id, key, req_hash)

    try:
        status, payload = await job()
    except ApiError as exc:
        if exc.retryable:
            await _forget(key_row_id)
            raise
        status, payload = exc.status, error_body(exc, request_id)
    except BaseException:
        await _forget(key_row_id)
        raise

    body_text = render(payload)
    async with db.acquire() as conn:
        await conn.execute(SAVE_SQL, key_row_id, status, body_text, None)
    return Response(body_text, status_code=status, media_type="application/json")


async def _forget(key_row_id: int) -> None:
    async with db.acquire() as conn:
        await conn.execute("DELETE FROM idempotency_keys WHERE id = $1 AND status = 'in_progress'", key_row_id)
