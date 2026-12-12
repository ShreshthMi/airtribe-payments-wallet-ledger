-- 001_schema.sql
-- Builds the full wallet ledger schema from an empty PostgreSQL 15+ database.
-- Conventions: plural snake_case tables, singular columns, BIGINT identity PKs,
-- money is always BIGINT paise, timestamps are TIMESTAMPTZ (UTC on the wire).

------------------------------------------------------------------------------
-- users: people who own wallets. email/phone are data we do not control, so
-- they are UNIQUE alternate keys, never the primary key.
------------------------------------------------------------------------------
CREATE TABLE users (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name        TEXT        NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 200),
    email       TEXT        NOT NULL CHECK (position('@' IN email) > 1),
    phone       TEXT        NOT NULL CHECK (phone ~ '^\+?[0-9]{8,15}$'),
    kyc_status  TEXT        NOT NULL DEFAULT 'pending'
                CHECK (kyc_status IN ('pending', 'verified', 'rejected')),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX users_email_key ON users (lower(email));
CREATE UNIQUE INDEX users_phone_key ON users (phone);

------------------------------------------------------------------------------
-- accounts: user wallets AND system accounts in one table, so a ledger entry
-- always has exactly one FK target and the transfer code never branches on
-- "what kind of thing am I posting to".
------------------------------------------------------------------------------
CREATE TABLE accounts (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind        TEXT        NOT NULL CHECK (kind IN ('user_wallet', 'system')),
    user_id     BIGINT      REFERENCES users (id),
    system_code TEXT        UNIQUE CHECK (system_code IN ('cash_in', 'cash_out', 'fee_revenue')),
    name        TEXT        NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 50),
    currency    CHAR(3)     NOT NULL DEFAULT 'INR' CHECK (currency = 'INR'),
    -- Stored balance in paise = SUM(credits) - SUM(debits) of this account's entries.
    balance     BIGINT      NOT NULL DEFAULT 0,
    status      TEXT        NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'frozen', 'closed')),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- A user wallet has an owner and no system code; a system account the reverse.
    CONSTRAINT accounts_owner_matches_kind CHECK (
        (kind = 'user_wallet' AND user_id IS NOT NULL AND system_code IS NULL) OR
        (kind = 'system'      AND user_id IS NULL     AND system_code IS NOT NULL)
    ),
    -- The core money rule: a user wallet can never go below zero.
    CONSTRAINT accounts_user_wallet_non_negative CHECK (kind = 'system' OR balance >= 0),
    CONSTRAINT accounts_user_wallet_name_key UNIQUE (user_id, name)
);

------------------------------------------------------------------------------
-- transfers: the business event. from/to describe the instruction (needed for
-- held transfers, which have no ledger entries yet); ledger_entries are the
-- postings that actually moved money.
------------------------------------------------------------------------------
CREATE TABLE transfers (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    type                 TEXT        NOT NULL
                         CHECK (type IN ('top_up', 'peer_transfer', 'withdrawal', 'fee', 'reversal')),
    status               TEXT        NOT NULL
                         CHECK (status IN ('held', 'completed', 'rejected', 'reversed')),
    amount               BIGINT      NOT NULL CHECK (amount > 0),
    from_account_id      BIGINT      NOT NULL REFERENCES accounts (id),
    to_account_id        BIGINT      NOT NULL REFERENCES accounts (id),
    initiated_by_user_id BIGINT      REFERENCES users (id),
    -- A reversal points to the transfer it undoes; a fee points to the transfer it was charged on.
    parent_transfer_id   BIGINT      REFERENCES transfers (id),
    note                 TEXT        CHECK (length(note) <= 280),
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT transfers_distinct_accounts CHECK (from_account_id <> to_account_id),
    CONSTRAINT transfers_parent_iff_derived CHECK (
        (type IN ('reversal', 'fee')) = (parent_transfer_id IS NOT NULL)
    )
);
-- A transfer can be reversed at most once.
CREATE UNIQUE INDEX transfers_one_reversal_per_original
    ON transfers (parent_transfer_id) WHERE type = 'reversal';
-- Fraud rules: velocity (outgoing count in a window) and new-payee lookups.
CREATE INDEX transfers_from_created_idx ON transfers (from_account_id, created_at DESC);
CREATE INDEX transfers_from_to_idx      ON transfers (from_account_id, to_account_id);
-- Admin review queue.
CREATE INDEX transfers_held_idx ON transfers (created_at) WHERE status = 'held';

------------------------------------------------------------------------------
-- ledger_entries: append-only debit/credit lines. Amount is always positive,
-- direction is stored separately (see docs/schema.md for why).
------------------------------------------------------------------------------
CREATE TABLE ledger_entries (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transfer_id BIGINT      NOT NULL REFERENCES transfers (id),
    account_id  BIGINT      NOT NULL REFERENCES accounts (id),
    direction   TEXT        NOT NULL CHECK (direction IN ('debit', 'credit')),
    amount      BIGINT      NOT NULL CHECK (amount > 0),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Statement: one wallet's entries newest first (also serves cursor pagination).
CREATE INDEX ledger_entries_account_created_idx ON ledger_entries (account_id, created_at DESC, id DESC);
-- Per-transfer balance check and transfer -> entries lookups.
CREATE INDEX ledger_entries_transfer_idx ON ledger_entries (transfer_id);

-- Ledger entries can be inserted, never updated or deleted.
CREATE FUNCTION forbid_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'insufficient_privilege';
END $$;

CREATE TRIGGER ledger_entries_no_update_delete
    BEFORE UPDATE OR DELETE ON ledger_entries
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER ledger_entries_no_truncate
    BEFORE TRUNCATE ON ledger_entries
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_mutation();

-- Every transfer's debits = credits = transfer.amount, checked at COMMIT
-- (deferred, so all legs of a transfer can be inserted first).
CREATE FUNCTION assert_transfer_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    v_debits  BIGINT;
    v_credits BIGINT;
    v_amount  BIGINT;
BEGIN
    SELECT COALESCE(SUM(amount) FILTER (WHERE direction = 'debit'), 0),
           COALESCE(SUM(amount) FILTER (WHERE direction = 'credit'), 0)
      INTO v_debits, v_credits
      FROM ledger_entries
     WHERE transfer_id = NEW.transfer_id;

    SELECT amount INTO v_amount FROM transfers WHERE id = NEW.transfer_id;

    IF v_debits <> v_credits OR v_debits <> v_amount THEN
        RAISE EXCEPTION 'transfer % is unbalanced: debits=%, credits=%, amount=%',
            NEW.transfer_id, v_debits, v_credits, v_amount
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER ledger_entries_balanced
    AFTER INSERT ON ledger_entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION assert_transfer_balanced();

------------------------------------------------------------------------------
-- transfer_status_changes: audit log of every status change (who and when).
------------------------------------------------------------------------------
CREATE TABLE transfer_status_changes (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transfer_id BIGINT      NOT NULL REFERENCES transfers (id),
    from_status TEXT        CHECK (from_status IN ('held', 'completed', 'rejected', 'reversed')),
    to_status   TEXT        NOT NULL CHECK (to_status IN ('held', 'completed', 'rejected', 'reversed')),
    changed_by  TEXT        NOT NULL CHECK (changed_by ~ '^(user|admin|system):.+$'),
    reason      TEXT,
    changed_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX transfer_status_changes_transfer_idx ON transfer_status_changes (transfer_id, changed_at);
CREATE TRIGGER transfer_status_changes_append_only
    BEFORE UPDATE OR DELETE ON transfer_status_changes
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

------------------------------------------------------------------------------
-- idempotency_keys: one row per (user, client key). The UNIQUE constraint is
-- what makes concurrent retries safe. NULLS NOT DISTINCT (PG15+) also covers
-- requests that have no user yet (sign-up) and admin requests.
------------------------------------------------------------------------------
CREATE TABLE idempotency_keys (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id         BIGINT      REFERENCES users (id),
    idempotency_key UUID        NOT NULL,
    request_method  TEXT        NOT NULL,
    request_path    TEXT        NOT NULL,
    request_hash    CHAR(64)    NOT NULL,       -- SHA-256 hex of method + path + canonical body
    status          TEXT        NOT NULL CHECK (status IN ('in_progress', 'completed')),
    response_code   INT,
    response_body   JSON,           -- JSON (not JSONB) keeps the exact bytes we sent, for byte-identical replays
    transfer_id     BIGINT      REFERENCES transfers (id),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at    TIMESTAMPTZ,
    CONSTRAINT idempotency_keys_user_key UNIQUE NULLS NOT DISTINCT (user_id, idempotency_key),
    CONSTRAINT idempotency_keys_completed_has_response CHECK (
        status = 'in_progress' OR (response_code IS NOT NULL AND response_body IS NOT NULL)
    )
);
CREATE INDEX idempotency_keys_created_idx ON idempotency_keys (created_at);

------------------------------------------------------------------------------
-- fee_rules: flat fee per transfer type (only withdrawals by default).
------------------------------------------------------------------------------
CREATE TABLE fee_rules (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transfer_type TEXT        NOT NULL UNIQUE CHECK (transfer_type IN ('peer_transfer', 'withdrawal')),
    flat_amount   BIGINT      NOT NULL CHECK (flat_amount >= 0),
    is_active     BOOLEAN     NOT NULL DEFAULT true,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

------------------------------------------------------------------------------
-- risk_rules / risk_flags: thresholds live in data, not code.
------------------------------------------------------------------------------
CREATE TABLE risk_rules (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code             TEXT        NOT NULL UNIQUE,
    description      TEXT        NOT NULL,
    action           TEXT        NOT NULL CHECK (action IN ('hold', 'flag')),
    amount_threshold BIGINT      CHECK (amount_threshold > 0),
    window_seconds   INT         CHECK (window_seconds > 0),
    max_count        INT         CHECK (max_count > 0),
    is_active        BOOLEAN     NOT NULL DEFAULT true,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE risk_flags (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transfer_id     BIGINT      NOT NULL REFERENCES transfers (id),
    risk_rule_id    BIGINT      NOT NULL REFERENCES risk_rules (id),
    action          TEXT        NOT NULL CHECK (action IN ('hold', 'flag')),  -- action at the time it fired
    details         JSONB       NOT NULL DEFAULT '{}',
    llm_label       TEXT        CHECK (llm_label IN ('likely_ok', 'review', 'likely_fraud')),
    llm_explanation TEXT,
    llm_model       TEXT,
    explained_at    TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT risk_flags_once_per_rule UNIQUE (transfer_id, risk_rule_id)
);
CREATE INDEX risk_flags_unexplained_idx ON risk_flags (created_at) WHERE explained_at IS NULL;

------------------------------------------------------------------------------
-- Nightly reconciliation: single-run lock, one row per run, one per problem.
------------------------------------------------------------------------------
CREATE TABLE job_locks (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_name    TEXT        NOT NULL UNIQUE,
    last_run_at TIMESTAMPTZ
);

CREATE TABLE reconciliation_runs (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    triggered_by   TEXT        NOT NULL,
    status         TEXT        NOT NULL CHECK (status IN ('running', 'passed', 'failed', 'error')),
    started_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at    TIMESTAMPTZ,
    checks_run     INT         NOT NULL DEFAULT 0,
    mismatch_count INT         NOT NULL DEFAULT 0,
    entries_scanned BIGINT,
    error          TEXT
);

CREATE TABLE reconciliation_mismatches (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id      BIGINT      NOT NULL REFERENCES reconciliation_runs (id),
    check_name  TEXT        NOT NULL,
    entity_type TEXT        NOT NULL CHECK (entity_type IN ('ledger', 'transfer', 'account', 'ledger_entry')),
    entity_id   BIGINT,
    expected    BIGINT,
    actual      BIGINT,
    details     JSONB       NOT NULL DEFAULT '{}',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX reconciliation_mismatches_run_idx ON reconciliation_mismatches (run_id);
