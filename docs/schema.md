# Schema design

The schema was designed from the requirements before any application code. The migrations that build it from an empty
database are [`migrations/001_schema.sql`](../migrations/001_schema.sql) (tables, constraints, indexes, triggers) and
[`migrations/002_reference_data.sql`](../migrations/002_reference_data.sql) (system accounts, fee and risk rules, job lock rows).
Later migrations add to them without editing them: [`003`](../migrations/003_kyc_risk_rule.sql) adds the KYC risk rule and
[`004`](../migrations/004_transfer_integrity.sql) tightens transfer integrity (see section 5).

Conventions: plural `snake_case` table names, singular column names, a system-generated `BIGINT GENERATED ALWAYS AS
IDENTITY` primary key on every table, money as `BIGINT` paise (never float), times as `TIMESTAMPTZ`.

## 1. Noun list: what became a table and why

Every noun from the requirements, and whether we need to store extra information about it.

| Noun in the requirements | Table? | Why |
|---|---|---|
| user | **`users`** | We store name, email, phone and KYC status for each, and wallets point to them. |
| name, email, phone | column | Direct attributes of one user, nothing more to store about them. |
| KYC status | column (`users.kyc_status`, CHECK-constrained) | A single value per user from a fixed set. A lookup table would add a join for three fixed values; a CHECK gives the same integrity. |
| wallet | **`accounts`** (`kind = 'user_wallet'`) | Has its own attributes (name, currency, balance, status) and is what ledger entries post to. |
| main wallet / savings wallet | column (`accounts.name`) | Just a label on a wallet; `UNIQUE (user_id, name)`. |
| currency | column (`accounts.currency`, CHECK = 'INR') | One value per wallet, only INR. A `currencies` table is the natural next step if a second currency arrives. |
| system account (cash-in, cash-out, fee revenue) | **`accounts`** (`kind = 'system'`) | Same table as wallets: see "Why one accounts table" below. `system_code` identifies each one. |
| transfer | **`transfers`** | The business event: type, status, amount, created time, plus source/destination and an optional parent. |
| transfer type (top-up, peer, withdrawal, fee, reversal) | column (CHECK) | Fixed set of five values that drive code paths. |
| transfer status | column (CHECK) | `held`, `completed`, `rejected`, `reversed`. |
| ledger entry (debit / credit) | **`ledger_entries`** | Each transfer has 2+ of them, each with its own account, direction and amount. Append-only. |
| debit / credit | column (`ledger_entries.direction`) | Attribute of an entry. |
| reversal "points to the original" | column (`transfers.parent_transfer_id`, self-FK) | A reversal is itself a transfer; it only needs a reference to the one it undoes. |
| balance | column (`accounts.balance`) | Stored *and* derivable from entries; see the README for the trade-off. |
| idempotency key | **`idempotency_keys`** | We must store the user, the key, the request hash, status and the saved response. |
| statement | no table | It is a query: one account's ledger entries, newest first. |
| nightly job / report of every mismatch | **`reconciliation_runs`**, **`reconciliation_mismatches`** | One row per run (start, end, status, counts) and one per problem (check, id, expected, actual). |
| only one run at a time | **`job_locks`** | One row per job to `SELECT ... FOR UPDATE NOWAIT` on. |
| fraud rule (thresholds "in a table, not in code") | **`risk_rules`** | Thresholds, windows, action (hold or flag) and on/off live in data. |
| flag / held for review / LLM explanation and label | **`risk_flags`** | One row per rule that fired on a transfer, plus the LLM's explanation and label. |
| audit log ("who changed it and when") | **`transfer_status_changes`** | One row per status change of a transfer: from, to, who, why, when. Append-only. |
| fee | **`fee_rules`** + transfers of type `fee` | The fee amount is configuration (data); each charge is a `fee` transfer whose `parent_transfer_id` is the withdrawal. |
| admin | no table | Admins are identified by a token and named in `changed_by` (`admin:<id>`); a staff/roles model is out of scope. |
| question / answer (statement Q&A) | no table | Answers are computed on demand from the ledger; the request/response is kept only in `idempotency_keys`. |

## 2. Tables and attributes

```
users                    (id PK, name, email UQ(lower), phone UQ, kyc_status, created_at, updated_at)
accounts                 (id PK, kind, user_id FK->users NULL, system_code UQ NULL, name, currency, balance,
                          status, created_at, updated_at, UQ(user_id, name))
transfers                (id PK, type, status, amount, from_account_id FK->accounts, to_account_id FK->accounts,
                          initiated_by_user_id FK->users NULL, parent_transfer_id FK->transfers NULL, note,
                          created_at, updated_at)
ledger_entries           (id PK, transfer_id FK->transfers, account_id FK->accounts, direction, amount, created_at)
transfer_status_changes  (id PK, transfer_id FK->transfers, from_status, to_status, changed_by, reason, changed_at)
idempotency_keys         (id PK, user_id FK->users NULL, idempotency_key UUID, request_method, request_path,
                          request_hash, status, response_code, response_body, transfer_id FK->transfers NULL,
                          created_at, completed_at, UQ NULLS NOT DISTINCT (user_id, idempotency_key))
fee_rules                (id PK, transfer_type UQ, flat_amount, is_active, updated_at)
risk_rules               (id PK, code UQ, description, action, amount_threshold, window_seconds, max_count,
                          is_active, updated_at)
risk_flags               (id PK, transfer_id FK->transfers, risk_rule_id FK->risk_rules, action, details,
                          llm_label, llm_explanation, llm_model, explained_at, created_at, UQ(transfer_id, risk_rule_id))
job_locks                (id PK, job_name UQ, last_run_at)
reconciliation_runs      (id PK, triggered_by, status, started_at, finished_at, checks_run, mismatch_count,
                          entries_scanned, error)
reconciliation_mismatches(id PK, run_id FK->reconciliation_runs, check_name, entity_type, entity_id, expected,
                          actual, details, created_at)
```

## 3. Cardinality decisions (both sides) and where the foreign key goes

| Pair | From the left | From the right | Result | FK placed on |
|---|---|---|---|---|
| users : accounts | a user has 0..many wallets | a wallet belongs to exactly 1 user; a system account to none | 1 : M (optional on the account side for system accounts) | `accounts.user_id` (nullable, CHECK ties it to `kind`) |
| transfers : ledger_entries | a transfer has 2..many entries (0 while held/rejected) | an entry belongs to exactly 1 transfer | 1 : M | `ledger_entries.transfer_id` |
| accounts : ledger_entries | an account has 0..many entries | an entry posts to exactly 1 account | 1 : M | `ledger_entries.account_id` |
| accounts : transfers (source) | an account is the source of 0..many transfers | a transfer has exactly 1 source | 1 : M | `transfers.from_account_id` |
| accounts : transfers (destination) | an account receives 0..many transfers | a transfer has exactly 1 destination | 1 : M | `transfers.to_account_id` |
| transfers : transfers (reversal) | a transfer is reversed by at most 1 reversal | a reversal reverses exactly 1 transfer | 1 : 0..1 | `transfers.parent_transfer_id`, made 1:1 by the partial unique index `transfers_one_reversal_per_original` |
| transfers : transfers (fee) | a withdrawal has 0..1 fee transfers | a fee belongs to exactly 1 transfer | 1 : 0..1 | `transfers.parent_transfer_id` |
| users : transfers (initiator) | a user initiates 0..many transfers | a transfer is initiated by 0..1 user (admin reversals have none) | 1 : M | `transfers.initiated_by_user_id` |
| transfers : transfer_status_changes | a transfer has 1..many status changes | a change belongs to exactly 1 transfer | 1 : M | `transfer_status_changes.transfer_id` |
| transfers : risk_rules (via risk_flags) | a transfer can trip 0..many rules | a rule can fire on 0..many transfers | **M : N** | mapping table **`risk_flags`** (with its own attributes: action, details, LLM label and explanation) |
| users : idempotency_keys | a user has 0..many keys | a key belongs to 0..1 user (sign-up and admin requests have none) | 1 : M | `idempotency_keys.user_id` |
| transfers : idempotency_keys | a transfer is created by 0..1 key | a key produced 0..1 transfer | 1 : 0..1 | `idempotency_keys.transfer_id` |
| reconciliation_runs : reconciliation_mismatches | a run finds 0..many mismatches | a mismatch belongs to exactly 1 run | 1 : M | `reconciliation_mismatches.run_id` |

`transfers` keeps `from_account_id` / `to_account_id` even though the entries also say which accounts moved: a **held**
transfer has no entries yet (it moves no money until released), so the requested source and destination must live on
the transfer itself. The entries are the postings that actually happened. They must agree: the commit-time trigger
refuses a transfer unless every debit is on `from_account_id`, every credit is on `to_account_id`, and debits = credits =
`amount` (two or more entries); the transfer row cannot be rewritten afterwards; and reconciliation reports any
disagreement that got in anyway, for example with triggers bypassed (`entries_match_transfer` for the accounts,
`transfer_balance` for the amounts).

## 4. ER diagram

```mermaid
erDiagram
    users ||--o{ accounts : "owns (wallets)"
    users ||--o{ transfers : initiates
    users ||--o{ idempotency_keys : sends
    accounts ||--o{ ledger_entries : "posted to"
    accounts ||--o{ transfers : "from_account_id"
    accounts ||--o{ transfers : "to_account_id"
    transfers ||--o{ ledger_entries : "has 2+ when posted"
    transfers |o--o| transfers : "parent_transfer_id (reversal / fee)"
    transfers ||--|{ transfer_status_changes : "audit log"
    transfers ||--o{ risk_flags : "flagged by"
    risk_rules ||--o{ risk_flags : fires
    transfers |o--o| idempotency_keys : "created by"
    reconciliation_runs ||--o{ reconciliation_mismatches : finds

    users {
        bigint id PK
        text name
        text email UK
        text phone UK
        text kyc_status
    }
    accounts {
        bigint id PK
        text kind "user_wallet | system"
        bigint user_id FK "NULL for system"
        text system_code UK "cash_in | cash_out | fee_revenue"
        text name
        char currency "INR"
        bigint balance "paise, >= 0 for wallets"
        text status
    }
    transfers {
        bigint id PK
        text type
        text status
        bigint amount "paise, > 0"
        bigint from_account_id FK
        bigint to_account_id FK
        bigint initiated_by_user_id FK
        bigint parent_transfer_id FK
        text note
        timestamptz created_at
    }
    ledger_entries {
        bigint id PK
        bigint transfer_id FK
        bigint account_id FK
        text direction "debit | credit"
        bigint amount "paise, > 0"
        timestamptz created_at
    }
    transfer_status_changes {
        bigint id PK
        bigint transfer_id FK
        text from_status
        text to_status
        text changed_by
        timestamptz changed_at
    }
    idempotency_keys {
        bigint id PK
        bigint user_id FK
        uuid idempotency_key
        char request_hash
        text status
        int response_code
        json response_body
        bigint transfer_id FK
    }
    risk_rules {
        bigint id PK
        text code UK
        text action "hold | flag"
        bigint amount_threshold
        int window_seconds
        int max_count
        bool is_active
    }
    risk_flags {
        bigint id PK
        bigint transfer_id FK
        bigint risk_rule_id FK
        text action
        text llm_label
        text llm_explanation
    }
    fee_rules {
        bigint id PK
        text transfer_type UK
        bigint flat_amount
    }
    job_locks {
        bigint id PK
        text job_name UK
    }
    reconciliation_runs {
        bigint id PK
        text status
        timestamptz started_at
        timestamptz finished_at
        int mismatch_count
    }
    reconciliation_mismatches {
        bigint id PK
        bigint run_id FK
        text check_name
        bigint entity_id
        bigint expected
        bigint actual
    }
```

## 5. Let the database protect you

| Rule | Enforced by |
|---|---|
| Ledger amounts are positive, direction stored separately | `ledger_entries.amount BIGINT CHECK (amount > 0)` + `direction CHECK IN ('debit','credit')` |
| A user wallet's balance never goes below zero | `accounts_user_wallet_non_negative CHECK (kind = 'system' OR balance >= 0)`; system accounts may go negative |
| A wallet has an owner, a system account does not | `accounts_owner_matches_kind` CHECK |
| Ledger entries can be inserted but never updated or deleted | `BEFORE UPDATE OR DELETE` row trigger and `BEFORE TRUNCATE` statement trigger raising an error (`forbid_mutation`) |
| A posted transfer has two or more entries: debits only on `from_account_id`, credits only on `to_account_id`, debits = credits = `amount` | `DEFERRABLE INITIALLY DEFERRED` constraint trigger `ledger_entries_balanced`, checked at COMMIT (function redefined in 004) |
| A transfer's instruction (type, amount, accounts, parent, initiator, note, created_at) never changes; status only moves `held -> completed`, `held -> rejected` or `completed -> reversed`; transfers are never deleted | `BEFORE UPDATE` trigger `transfers_guard_update`, `BEFORE DELETE` / `BEFORE TRUNCATE` triggers (`forbid_mutation`), all in 004 |
| A transfer is reversed at most once | partial unique index `transfers_one_reversal_per_original` |
| Reversals and fees always point to a parent, nothing else does | `transfers_parent_iff_derived` CHECK |
| Idempotency key unique per user | `UNIQUE NULLS NOT DISTINCT (user_id, idempotency_key)` (PG 15 feature: NULL users, i.e. sign-up and admin calls, are deduplicated too) |
| Audit log is append-only | same `forbid_mutation` trigger on `transfer_status_changes` |
| Money is never fractional or floating | every amount and balance column is `BIGINT` paise |

**Positive amounts + separate direction, not signed amounts.** We store `amount > 0` and `direction`. The CHECK then
catches a whole class of bugs (a zero or negative amount is always wrong), "sum of debits = sum of credits" reads exactly
like the accounting rule, and statements can show debit/credit columns without inferring them from a sign. The cost is a
`CASE direction` in balance queries; signed amounts would make balances a plain `SUM` but let a sign error silently turn
a debit into a credit.

## 6. Indexes, each for a real query

| Index | Query it serves |
|---|---|
| `ledger_entries (account_id, created_at DESC, id DESC)` | wallet statement newest first, OFFSET and cursor pagination, statement Q&A |
| `ledger_entries (transfer_id)` | the deferred balance trigger at every commit; transfer detail; reconciliation |
| `transfers (from_account_id, created_at DESC)` | VELOCITY fraud rule |
| `transfers (from_account_id, to_account_id)` | NEW_PAYEE_LARGE fraud rule |
| `transfers (created_at) WHERE status = 'held'` | admin review queue (partial, so it stays tiny) |
| `idempotency_keys (created_at)` | nightly deletion of keys older than 24 hours |
| `risk_flags (created_at) WHERE explained_at IS NULL` | nightly LLM explanation step (partial) |
| unique indexes on email, phone, `(user_id, name)`, `(user_id, idempotency_key)` | integrity, and the lookups they imply |

Every index slows writes; see [`docs/performance.md`](performance.md) for the measured cost.

## 7. Normal forms

All tables are in BCNF: every non-key attribute depends on the whole key and only on the key, and every determinant is a
candidate key. The two places that look like duplication are deliberate and explained:

* `accounts.balance` is derivable from `ledger_entries` (a cached aggregate, kept for O(1) balance reads and the
  non-negative CHECK). The nightly job proves it matches.
* `risk_flags.action` repeats `risk_rules.action`, but it records the action **at the time the rule fired**; rules can
  be edited later, and history must not change with them.
