"""HTTP API. Auth is simplified (see README assumptions):
  * callers identify with X-User-Id
  * admin endpoints need X-Admin-Token (and X-Admin-Id names the admin for the audit log)
"""
import base64
import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated

import asyncpg
from fastapi import FastAPI, Header, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from app import config, db, flag_explainer, ledger, reconciliation, statement_qa
from app.errors import ApiError, forbidden, not_found
from app.idempotency import error_body, run_idempotent, run_idempotent_detached
from app.llm import LLMUnavailable, get_llm

MAX_AMOUNT = 10**12  # sanity cap: 10^12 paise = Rs 1,000 crore
INT64_MAX = 2**63 - 1  # every id is a Postgres BIGINT (and OFFSET takes a BIGINT)

Id = Annotated[int, Path(ge=1, le=INT64_MAX)]


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init_pool()
    yield
    await reconciliation.shutdown()
    await db.close_pool()


app = FastAPI(title="Wallet Ledger", lifespan=lifespan)


# --------------------------------------------------------------------------
# Request id + one error shape everywhere
# --------------------------------------------------------------------------
@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    request.state.request_id = request.headers.get("X-Request-Id") or str(uuid.uuid4())
    response = await call_next(request)
    response.headers["X-Request-Id"] = request.state.request_id
    return response


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return JSONResponse(error_body(exc, request.state.request_id), status_code=exc.status)


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(exc.status_code, "HTTP_ERROR")
    return JSONResponse({"code": code, "message": str(exc.detail), "request_id": request.state.request_id},
                        status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    msg = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
    return JSONResponse({"code": "VALIDATION_ERROR", "message": msg, "request_id": request.state.request_id}, status_code=400)


@app.exception_handler(asyncpg.DataError)                    # SQLSTATE class 22, e.g. a NUL byte in text
@app.exception_handler(asyncpg.exceptions._base.DataError)  # client side, e.g. an int beyond BIGINT
async def data_error_handler(request: Request, exc: Exception):
    return JSONResponse({"code": "VALIDATION_ERROR", "message": "A value in the request is out of range or not allowed",
                         "request_id": request.state.request_id}, status_code=400)


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception):
    return JSONResponse(
        {"code": "INTERNAL_ERROR", "message": "Something went wrong; it is safe to retry with the same Idempotency-Key",
         "request_id": getattr(request.state, "request_id", None)},
        status_code=500,
    )


# --------------------------------------------------------------------------
# Auth helpers
# --------------------------------------------------------------------------
def caller(x_user_id: str | None) -> int:
    if not x_user_id or not (x_user_id.isascii() and x_user_id.isdigit()) or not 1 <= int(x_user_id) <= INT64_MAX:
        raise ApiError(401, "UNAUTHENTICATED", "Send X-User-Id")
    return int(x_user_id)


def admin(token: str | None, admin_id: str | None) -> str:
    if token != config.ADMIN_TOKEN:
        raise ApiError(401, "UNAUTHENTICATED", "Admin token required")
    return admin_id or "unknown"


def admin_write(token: str | None, admin_id: str | None) -> str:
    admin(token, admin_id)
    if not admin_id or not admin_id.strip():
        raise ApiError(400, "ADMIN_ID_REQUIRED", "Send X-Admin-Id for an admin write")
    return admin_id.strip()


async def wallet_for_caller(conn, wallet_id: int, user_id: int):
    row = await conn.fetchrow(
        "SELECT id, user_id, name, currency, balance, status, created_at FROM accounts WHERE id = $1 AND kind = 'user_wallet'",
        wallet_id,
    )
    if row is None:
        raise not_found(f"Wallet {wallet_id}")
    if row["user_id"] != user_id:
        raise forbidden()
    return row


# --------------------------------------------------------------------------
# Bodies
# --------------------------------------------------------------------------
class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("*")
    @classmethod
    def no_nul_bytes(cls, v):
        # Postgres text cannot hold U+0000; refuse it here instead of failing in the database.
        if isinstance(v, str) and "\x00" in v:
            raise ValueError("must not contain NUL characters")
        return v


class CreateUser(Strict):
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(min_length=3, max_length=254)
    phone: str = Field(pattern=r"^\+?[0-9]{8,15}$")


class CreateWallet(Strict):
    name: str = Field(min_length=1, max_length=50)


class Amount(Strict):
    amount: StrictInt = Field(gt=0, le=MAX_AMOUNT)


class WalletAmount(Amount):
    wallet_id: StrictInt = Field(ge=1, le=INT64_MAX)


class CreateTransfer(Strict):
    from_wallet_id: StrictInt = Field(ge=1, le=INT64_MAX)
    to_wallet_id: StrictInt = Field(ge=1, le=INT64_MAX)
    amount: StrictInt = Field(gt=0, le=MAX_AMOUNT)
    note: str | None = Field(default=None, max_length=280)


class AdminReason(Strict):
    reason: str | None = Field(default=None, max_length=280)


class RiskDecision(AdminReason):
    decision: str = Field(pattern="^(release|reverse|reject)$")


class Question(Strict):
    question: str = Field(min_length=3, max_length=500)


class KycUpdate(Strict):
    kyc_status: str = Field(pattern="^(pending|verified|rejected)$")


# --------------------------------------------------------------------------
# Users and wallets
# --------------------------------------------------------------------------
@app.get("/health")
async def health():
    async with db.acquire() as conn:
        await conn.fetchval("SELECT 1")
    return {"status": "ok"}


def _user_json(r) -> dict:
    return {"id": r["id"], "name": r["name"], "email": r["email"], "phone": r["phone"],
            "kyc_status": r["kyc_status"], "created_at": r["created_at"].isoformat()}


def _wallet_json(r) -> dict:
    return {"id": r["id"], "user_id": r["user_id"], "name": r["name"], "currency": r["currency"],
            "balance": r["balance"], "status": r["status"], "created_at": r["created_at"].isoformat()}


@app.post("/users", status_code=201)
async def create_user(body: CreateUser, request: Request):
    async def handler(conn):
        exists = await conn.fetchval(
            "SELECT 1 FROM users WHERE lower(email) = lower($1) OR phone = $2", body.email, body.phone
        )
        if exists:
            raise ApiError(409, "USER_EXISTS", "A user with this email or phone already exists")
        try:
            row = await conn.fetchrow(
                """INSERT INTO users (name, email, phone) VALUES ($1, $2, $3)
                   RETURNING id, name, email, phone, kyc_status, created_at""",
                body.name, body.email, body.phone,
            )
        except asyncpg.UniqueViolationError:  # lost a race with a concurrent sign-up
            raise ApiError(409, "USER_EXISTS", "A user with this email or phone already exists") from None
        return 201, _user_json(row), None

    return await run_idempotent(request, None, body.model_dump(), handler)


@app.get("/users/{user_id}")
async def get_user(user_id: Id, x_user_id: str | None = Header(None)):
    if caller(x_user_id) != user_id:
        raise forbidden()
    async with db.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM users WHERE id = $1", user_id)
    if row is None:
        raise not_found("User")
    return _user_json(row)


@app.post("/admin/users/{user_id}/kyc")
async def set_kyc(user_id: Id, body: KycUpdate, request: Request,
                  x_admin_token: str | None = Header(None), x_admin_id: str | None = Header(None)):
    admin_write(x_admin_token, x_admin_id)

    async def handler(conn):
        row = await conn.fetchrow(
            "UPDATE users SET kyc_status = $2, updated_at = now() WHERE id = $1 RETURNING *", user_id, body.kyc_status
        )
        if row is None:
            raise not_found("User")
        return 200, _user_json(row), None

    return await run_idempotent(request, None, body.model_dump(), handler)


@app.post("/users/{user_id}/wallets", status_code=201)
async def create_wallet(user_id: Id, body: CreateWallet, request: Request, x_user_id: str | None = Header(None)):
    if caller(x_user_id) != user_id:
        raise forbidden()

    async def handler(conn):
        try:
            row = await conn.fetchrow(
                """INSERT INTO accounts (kind, user_id, name) VALUES ('user_wallet', $1, $2)
                   RETURNING id, user_id, name, currency, balance, status, created_at""",
                user_id, body.name,
            )
        except Exception as exc:  # unique (user_id, name)
            if getattr(exc, "sqlstate", None) == "23505":
                raise ApiError(409, "WALLET_EXISTS", f"You already have a wallet named {body.name!r}") from None
            if getattr(exc, "sqlstate", None) == "23503":
                raise not_found("User") from None
            raise
        return 201, _wallet_json(row), None

    return await run_idempotent(request, user_id, body.model_dump(), handler)


@app.get("/users/{user_id}/wallets")
async def list_wallets(user_id: Id, x_user_id: str | None = Header(None)):
    if caller(x_user_id) != user_id:
        raise forbidden()
    async with db.acquire() as conn:
        rows = await conn.fetch(
            """SELECT id, user_id, name, currency, balance, status, created_at
                 FROM accounts WHERE user_id = $1 ORDER BY id""",
            user_id,
        )
    return {"wallets": [_wallet_json(r) for r in rows]}


@app.get("/wallets/{wallet_id}/balance")
async def get_balance(wallet_id: Id, x_user_id: str | None = Header(None)):
    async with db.acquire() as conn:
        w = await wallet_for_caller(conn, wallet_id, caller(x_user_id))
    return {"wallet_id": w["id"], "balance": w["balance"], "currency": w["currency"]}


def _encode_cursor(created_at: datetime, entry_id: int) -> str:
    return base64.urlsafe_b64encode(json.dumps([created_at.isoformat(), entry_id]).encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        ts, entry_id = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        c_ts, c_id = datetime.fromisoformat(ts), int(entry_id)
    except Exception:
        raise ApiError(400, "INVALID_CURSOR", "cursor is not valid") from None
    if not 1 <= c_id <= INT64_MAX or c_ts.tzinfo is None:
        raise ApiError(400, "INVALID_CURSOR", "cursor is not valid")
    return c_ts, c_id


STATEMENT_COLUMNS = """
SELECT e.id, e.transfer_id, e.direction, e.amount, e.created_at,
       t.type, t.status, t.note, t.from_account_id, t.to_account_id
  FROM ledger_entries e
  JOIN transfers t ON t.id = e.transfer_id"""


@app.get("/wallets/{wallet_id}/statement")
async def statement(
    wallet_id: Id,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=INT64_MAX),
    cursor: str | None = None,
    x_user_id: str | None = Header(None),
):
    async with db.acquire() as conn:
        await wallet_for_caller(conn, wallet_id, caller(x_user_id))
        if cursor:
            # Keyset pagination: seeks straight into the (account_id, created_at DESC, id DESC) index.
            c_ts, c_id = _decode_cursor(cursor)
            rows = await conn.fetch(
                STATEMENT_COLUMNS + """
                 WHERE e.account_id = $1 AND (e.created_at, e.id) < ($2, $3)
                 ORDER BY e.created_at DESC, e.id DESC
                 LIMIT $4""",
                wallet_id, c_ts, c_id, limit,
            )
        else:
            rows = await conn.fetch(
                STATEMENT_COLUMNS + """
                 WHERE e.account_id = $1
                 ORDER BY e.created_at DESC, e.id DESC
                 LIMIT $2 OFFSET $3""",
                wallet_id, limit, offset,
            )
    entries = [{
        "entry_id": r["id"], "transfer_id": r["transfer_id"], "type": r["type"], "status": r["status"],
        "direction": r["direction"], "amount": r["amount"],
        "signed_amount": r["amount"] if r["direction"] == "credit" else -r["amount"],
        "counterparty_account_id": r["from_account_id"] if r["direction"] == "credit" else r["to_account_id"],
        "note": r["note"], "created_at": r["created_at"].isoformat(),
    } for r in rows]
    next_cursor = _encode_cursor(rows[-1]["created_at"], rows[-1]["id"]) if len(rows) == limit else None
    return {"wallet_id": wallet_id, "entries": entries, "limit": limit,
            "offset": None if cursor else offset, "next_cursor": next_cursor}


# --------------------------------------------------------------------------
# Money movement (every one goes through run_idempotent -> app.ledger)
# --------------------------------------------------------------------------
@app.post("/wallets/{wallet_id}/topup", status_code=201)
async def topup(wallet_id: Id, body: Amount, request: Request, x_user_id: str | None = Header(None)):
    user_id = caller(x_user_id)
    return await run_idempotent(
        request, user_id, body.model_dump(),
        lambda conn: ledger.top_up(conn, user_id=user_id, wallet_id=wallet_id, amount=body.amount),
    )


@app.post("/wallets/{wallet_id}/withdraw", status_code=201)
async def withdraw(wallet_id: Id, body: Amount, request: Request, x_user_id: str | None = Header(None)):
    user_id = caller(x_user_id)
    return await run_idempotent(
        request, user_id, body.model_dump(),
        lambda conn: ledger.withdraw(conn, user_id=user_id, wallet_id=wallet_id, amount=body.amount),
    )


@app.post("/transfers/topup", status_code=201)
async def transfer_topup(body: WalletAmount, request: Request, x_user_id: str | None = Header(None)):
    # Preserve wallet_id in the canonical body used by the existing handler.
    return await topup(body.wallet_id, body, request, x_user_id)


@app.post("/transfers/withdraw", status_code=201)
async def transfer_withdraw(body: WalletAmount, request: Request, x_user_id: str | None = Header(None)):
    return await withdraw(body.wallet_id, body, request, x_user_id)


@app.post("/transfers", status_code=201)
async def create_transfer(body: CreateTransfer, request: Request, x_user_id: str | None = Header(None)):
    user_id = caller(x_user_id)
    return await run_idempotent(
        request, user_id, body.model_dump(),
        lambda conn: ledger.peer_transfer(
            conn, user_id=user_id, from_wallet_id=body.from_wallet_id, to_wallet_id=body.to_wallet_id,
            amount=body.amount, note=body.note,
        ),
    )


@app.post("/transfers/{transfer_id}/cancel")
async def cancel_transfer(transfer_id: Id, request: Request, x_user_id: str | None = Header(None)):
    user_id = caller(x_user_id)
    return await run_idempotent(request, user_id, {"transfer_id": transfer_id},
                                lambda conn: ledger.cancel_held(conn, transfer_id=transfer_id, user_id=user_id))


@app.get("/transfers/{transfer_id}")
async def get_transfer(transfer_id: Id, x_user_id: str | None = Header(None),
                       x_admin_token: str | None = Header(None)):
    async with db.acquire() as conn:
        t = await conn.fetchrow(
            """SELECT t.id, fa.user_id AS from_user, ta.user_id AS to_user
                 FROM transfers t
                 JOIN accounts fa ON fa.id = t.from_account_id
                 JOIN accounts ta ON ta.id = t.to_account_id
                WHERE t.id = $1""",
            transfer_id,
        )
        if t is None:
            raise not_found("Transfer")
        is_admin = x_admin_token == config.ADMIN_TOKEN
        viewer = None if is_admin else caller(x_user_id)
        if not is_admin and viewer not in (t["from_user"], t["to_user"]):
            raise forbidden()
        is_sender = viewer is not None and viewer == t["from_user"]
        view = await ledger.transfer_view(conn, transfer_id)
        view["entries"] = [dict(r) for r in await conn.fetch(
            "SELECT id, account_id, direction, amount FROM ledger_entries WHERE transfer_id = $1 ORDER BY id",
            transfer_id)]
        view["status_history"] = [
            {**dict(r), "changed_at": r["changed_at"].isoformat()} for r in await conn.fetch(
                """SELECT from_status, to_status, changed_by, reason, changed_at
                     FROM transfer_status_changes WHERE transfer_id = $1 ORDER BY id""", transfer_id)]
    if not (is_admin or is_sender):
        # The receiver sees what happened to the money, not why the sender was reviewed or by whom.
        view["risk_flags"] = []
        view["status_history"] = [{"to_status": h["to_status"], "changed_at": h["changed_at"]}
                                  for h in view["status_history"]]
    return view


# --------------------------------------------------------------------------
# Statement Q&A
# --------------------------------------------------------------------------
@app.post("/users/{user_id}/statement/ask")
async def ask(user_id: Id, body: Question, request: Request, x_user_id: str | None = Header(None)):
    if caller(x_user_id) != user_id:
        raise forbidden()  # you can only ask about your own statement

    async def handler(conn):
        try:
            return 200, await statement_qa.answer(conn, get_llm(), user_id, body.question), None
        except LLMUnavailable:
            raise ApiError(503, "LLM_UNAVAILABLE", "The assistant is unavailable; retry shortly") from None

    return await run_idempotent(request, user_id, body.model_dump(), handler)


# --------------------------------------------------------------------------
# Admin
# --------------------------------------------------------------------------
@app.get("/admin/transfers")
async def admin_list_transfers(status: str = Query("held", pattern="^(held|completed|rejected|reversed)$"),
                               limit: int = Query(50, ge=1, le=200),
                               x_admin_token: str | None = Header(None), x_admin_id: str | None = Header(None)):
    admin(x_admin_token, x_admin_id)
    async with db.acquire() as conn:
        rows = await conn.fetch(
        """SELECT t.id, t.type, t.status, t.amount, t.from_account_id, t.to_account_id, t.note, t.created_at,
                  COALESCE(array_agg(r.code) FILTER (WHERE r.code IS NOT NULL), '{}') AS rules
             FROM transfers t
             LEFT JOIN risk_flags f ON f.transfer_id = t.id
             LEFT JOIN risk_rules r ON r.id = f.risk_rule_id
            WHERE t.status = $1
            GROUP BY t.id
            ORDER BY t.created_at
            LIMIT $2""",
            status, limit,
        )
    return {"transfers": [{**dict(r), "created_at": r["created_at"].isoformat()} for r in rows]}


@app.post("/admin/transfers/{transfer_id}/release")
async def admin_release(transfer_id: Id, request: Request,
                        x_admin_token: str | None = Header(None), x_admin_id: str | None = Header(None)):
    who = admin_write(x_admin_token, x_admin_id)
    return await run_idempotent(request, None, {"transfer_id": transfer_id},
                                lambda conn: ledger.release_held(conn, transfer_id=transfer_id, admin=who))


@app.post("/admin/transfers/{transfer_id}/reject")
async def admin_reject(transfer_id: Id, body: AdminReason, request: Request,
                       x_admin_token: str | None = Header(None), x_admin_id: str | None = Header(None)):
    who = admin_write(x_admin_token, x_admin_id)
    return await run_idempotent(request, None, body.model_dump(),
                                lambda conn: ledger.reject_held(conn, transfer_id=transfer_id, admin=who, reason=body.reason))


@app.post("/admin/transfers/{transfer_id}/reverse", status_code=201)
@app.post("/transfers/{transfer_id}/reverse", status_code=201)
async def admin_reverse(transfer_id: Id, body: AdminReason, request: Request,
                        x_admin_token: str | None = Header(None), x_admin_id: str | None = Header(None)):
    who = admin_write(x_admin_token, x_admin_id)
    return await run_idempotent(request, None, body.model_dump(),
                                lambda conn: ledger.reverse(conn, transfer_id=transfer_id, admin=who, reason=body.reason))


@app.get("/admin/risk/queue")
async def admin_risk_queue(limit: int = Query(50, ge=1, le=200),
                           x_admin_token: str | None = Header(None), x_admin_id: str | None = Header(None)):
    admin(x_admin_token, x_admin_id)
    async with db.acquire() as conn:
        rows = await conn.fetch(
            """SELECT t.id, t.type, t.status, t.amount, t.from_account_id, t.to_account_id, t.note, t.created_at,
                      COALESCE(jsonb_agg(jsonb_build_object(
                          'id', f.id, 'rule', r.code, 'action', f.action, 'details', f.details,
                          'llm_label', f.llm_label, 'llm_explanation', f.llm_explanation) ORDER BY f.id)
                          FILTER (WHERE f.id IS NOT NULL), '[]'::jsonb) AS risk_flags
                 FROM transfers t
                 LEFT JOIN risk_flags f ON f.transfer_id = t.id
                 LEFT JOIN risk_rules r ON r.id = f.risk_rule_id
                WHERE t.status = 'held'
                   OR (t.status = 'completed' AND EXISTS (
                       SELECT 1 FROM risk_flags allowed WHERE allowed.transfer_id = t.id AND allowed.action = 'flag'))
                GROUP BY t.id ORDER BY t.created_at, t.id LIMIT $1""", limit,
        )
    return {"transfers": [json.loads(json.dumps(dict(r), default=str)) for r in rows]}


@app.post("/admin/risk/{transfer_id}/decision")
async def admin_risk_decision(transfer_id: Id, body: RiskDecision, request: Request,
                              x_admin_token: str | None = Header(None), x_admin_id: str | None = Header(None)):
    who = admin_write(x_admin_token, x_admin_id)
    if body.decision == "release":
        handler = lambda conn: ledger.release_held(conn, transfer_id=transfer_id, admin=who, reason=body.reason)
    else:
        # A held transfer posted no money: "reverse" means reject, not a reversal posting.
        handler = lambda conn: ledger.reject_held(conn, transfer_id=transfer_id, admin=who, reason=body.reason)
    return await run_idempotent(request, None, body.model_dump(), handler)


@app.post("/admin/reconciliation/run", status_code=202)
async def admin_run_reconciliation(request: Request, x_admin_token: str | None = Header(None),
                                   x_admin_id: str | None = Header(None)):
    who = admin_write(x_admin_token, x_admin_id)

    async def job():
        try:
            return 202, await reconciliation.start(f"admin:{who}")
        except reconciliation.JobAlreadyRunning:
            raise ApiError(409, "JOB_ALREADY_RUNNING", "A reconciliation run is already in progress") from None

    # Detached: no pooled connection or open transaction is held while the checks run.
    return await run_idempotent_detached(request, None, {}, job)


@app.get("/admin/reconciliation/runs/{run_id}")
async def admin_get_run(run_id: Id, x_admin_token: str | None = Header(None), x_admin_id: str | None = Header(None)):
    admin(x_admin_token, x_admin_id)
    async with db.acquire() as conn:
        result = await reconciliation.get_run(conn, run_id)
    if result is None:
        raise not_found("Run")
    return result


@app.post("/admin/risk-flags/explain")
async def admin_explain_flags(request: Request, x_admin_token: str | None = Header(None),
                              x_admin_id: str | None = Header(None)):
    admin_write(x_admin_token, x_admin_id)

    async def job():
        try:
            return 200, await flag_explainer.explain_pending()
        except flag_explainer.AlreadyRunning:
            raise ApiError(409, "JOB_ALREADY_RUNNING", "Flag explanations are already running") from None

    # Detached: the LLM calls run with no pooled connection or transaction held.
    return await run_idempotent_detached(request, None, {}, job)


@app.get("/admin/risk-flags")
async def admin_list_flags(limit: int = Query(50, ge=1, le=200), x_admin_token: str | None = Header(None),
                           x_admin_id: str | None = Header(None)):
    admin(x_admin_token, x_admin_id)
    async with db.acquire() as conn:
        rows = await conn.fetch(
        """SELECT f.id, f.transfer_id, r.code AS rule, f.action, f.details, f.llm_label, f.llm_explanation,
                  f.llm_model, f.explained_at, f.created_at
             FROM risk_flags f JOIN risk_rules r ON r.id = f.risk_rule_id
            ORDER BY f.id DESC LIMIT $1""",
            limit,
        )
    return {"flags": [json.loads(json.dumps(dict(r), default=str)) for r in rows]}
