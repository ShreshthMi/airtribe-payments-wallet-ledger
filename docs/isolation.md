# Isolation levels: the two-session lab

Everything below is **real `psql` output** from two sessions (prompts `A` and `B`) running side by side against PostgreSQL 15.
The sessions were driven by [`scripts/isolation_lab.py`](../scripts/isolation_lab.py) so the run is reproducible:

```bash
docker compose up -d db
docker compose exec db psql -U wallet -c "CREATE DATABASE isolation_lab"
docker compose run --rm -e DATABASE_URL=postgresql://wallet:wallet@db:5432/isolation_lab api python -m app.migrate
pip install pexpect   # on the host; the lab drives psql from the db container
ISOLATION_PSQL="docker compose exec db psql -U wallet -d isolation_lab" python scripts/isolation_lab.py
docker compose run --rm api python -m scripts.break_it postgresql://wallet:wallet@db:5432/isolation_lab
```

psql's prompt shows the transaction state: `A=>` idle, `A*=>` inside a transaction, `A!=>` inside a failed transaction.
Wallets `4` (main) and `5` (savings) both start at 50,000 paise (Rs 500) before each case.

## Setup

```text
setup=> INSERT INTO users (name, email, phone) VALUES ('Asha Verma', 'asha@example.com', '+919800000001');
setup=> INSERT INTO accounts (kind, user_id, name, balance) VALUES ('user_wallet', 1, 'main', 50000), ('user_wallet', 1, 'savings', 50000);
setup=> SELECT id, kind, name, balance FROM accounts ORDER BY id;  -- ids 1-3 are the system accounts
 id |    kind     |          name          | balance 
----+-------------+------------------------+---------
  1 | system      | Cash-in (top-ups)      |       0
  2 | system      | Cash-out (withdrawals) |       0
  3 | system      | Fee revenue            |       0
  4 | user_wallet | main                   |   50000
  5 | user_wallet | savings                |   50000
(5 rows)
```

## Case 1: Read Committed (the Postgres default)

Session A reads a balance, B updates it and commits, A reads again.

```text
A=> BEGIN;  -- default: READ COMMITTED
A*=> SHOW transaction_isolation;
 transaction_isolation 
-----------------------
 read committed
(1 row)
A*=> SELECT balance FROM accounts WHERE id = 4;
 balance 
---------
   50000
(1 row)
B=> UPDATE accounts SET balance = balance - 10000 WHERE id = 4;  -- autocommit
A*=> SELECT balance FROM accounts WHERE id = 4;
 balance 
---------
   40000
(1 row)
A*=> COMMIT;
```

**Does A see a different value? Yes.** Under Read Committed every *statement* takes a fresh snapshot, so A's second
`SELECT` inside the same transaction sees B's committed write (50000 then 40000). This is a *non-repeatable read*.
It is harmless for a single statement, and dangerous for "read the balance, decide in code, then write", because the
value you decided on can be stale by the time you write.

## Case 2: Repeatable Read

Same steps, but A's transaction is `REPEATABLE READ`.

```text
A=> BEGIN ISOLATION LEVEL REPEATABLE READ;
A*=> SELECT balance FROM accounts WHERE id = 4;
 balance 
---------
   50000
(1 row)
B=> UPDATE accounts SET balance = balance - 10000 WHERE id = 4;  -- autocommit
B=> SELECT balance FROM accounts WHERE id = 4;
 balance 
---------
   40000
(1 row)
A*=> SELECT balance FROM accounts WHERE id = 4;
 balance 
---------
   50000
(1 row)
A*=> COMMIT;
A=> SELECT balance FROM accounts WHERE id = 4;  -- new transaction, new snapshot
 balance 
---------
   40000
(1 row)
```

**What does A see now? The old value (50000) for the whole transaction**, even after B committed 40000. Repeatable Read
takes one snapshot at the transaction's first statement and uses it for every read. A only sees 40000 once it starts a
new transaction.

## Case 3: Serializable

### 3a. Both sessions read a balance, then write the same row based on it

```text
A=> BEGIN ISOLATION LEVEL SERIALIZABLE;
B=> BEGIN ISOLATION LEVEL SERIALIZABLE;
A*=> SELECT balance FROM accounts WHERE id = 4;
 balance 
---------
   50000
(1 row)
B*=> SELECT balance FROM accounts WHERE id = 4;
 balance 
---------
   50000
(1 row)
A*=> UPDATE accounts SET balance = 50000 - 30000 WHERE id = 4;  -- spend Rs 300 based on what A read
B*=> UPDATE accounts SET balance = 50000 - 40000 WHERE id = 4;  -- spend Rs 400 based on what B read
   (B is waiting for a lock ...)
A*=> COMMIT;
   (B's waiting statement returns:)
ERROR:  could not serialize access due to concurrent update
B!=> ROLLBACK;
B=> SELECT balance FROM accounts WHERE id = 4;
 balance 
---------
   20000
(1 row)
```

B's `UPDATE` waits on A's row lock. When A commits, Postgres does not let B overwrite a row that changed after B's
snapshot: **B fails with `ERROR: could not serialize access due to concurrent update` (SQLSTATE 40001)**, its transaction
is aborted (`B!=>`), and it must roll back and retry. Only A's spend (Rs 300) happened; the balance is 20000, not a
lost-update 10000.

### 3b. Write skew: each session writes a *different* row

This is the anomaly that only Serializable catches. The rule "keep at least Rs 500 across both wallets" is checked by
each session against the same snapshot, then each debits a different wallet.

```text
A=> BEGIN ISOLATION LEVEL SERIALIZABLE;
B=> BEGIN ISOLATION LEVEL SERIALIZABLE;
A*=> SELECT sum(balance) FROM accounts WHERE user_id = 1;  -- rule: keep >= Rs 500 across both wallets
  sum   
--------
 100000
(1 row)
B*=> SELECT sum(balance) FROM accounts WHERE user_id = 1;
  sum   
--------
 100000
(1 row)
A*=> UPDATE accounts SET balance = balance - 30000 WHERE id = 4;  -- 100000 - 30000 >= 50000, OK
B*=> UPDATE accounts SET balance = balance - 30000 WHERE id = 5;  -- B thinks the same
A*=> COMMIT;
B*=> COMMIT;
ERROR:  could not serialize access due to read/write dependencies among transactions
DETAIL:  Reason code: Canceled on identification as a pivot, during commit attempt.
HINT:  The transaction might succeed if retried.
B=> SELECT id, name, balance FROM accounts WHERE user_id = 1 ORDER BY id;
 id |  name   | balance 
----+---------+---------
  4 | main    |   20000
  5 | savings |   50000
(2 rows)
```

Neither `UPDATE` blocks (different rows), and A commits. At B's `COMMIT`, Serializable Snapshot Isolation detects the
read/write dependency cycle and **aborts B with `could not serialize access due to read/write dependencies among
transactions`**. Under Read Committed or Repeatable Read both commits would succeed and the user would end with Rs 400,
breaking the rule.

## Case 4: Repeatable Read with a join

Same as case 2, but A's query joins `accounts` and `users`, and B changes rows in **both** tables and inserts a new one.

```text
A=> BEGIN ISOLATION LEVEL REPEATABLE READ;
A*=> SELECT u.name, a.name AS wallet, a.balance FROM accounts a JOIN users u ON u.id = a.user_id ORDER BY a.id;
    name    | wallet  | balance 
------------+---------+---------
 Asha Verma | main    |   50000
 Asha Verma | savings |   50000
(2 rows)
B=> BEGIN;
B*=> UPDATE users SET name = 'Asha V. Rao' WHERE id = 1;
B*=> UPDATE accounts SET balance = balance + 25000 WHERE id = 5;
B*=> INSERT INTO accounts (kind, user_id, name, balance) VALUES ('user_wallet', 1, 'travel', 7000);
B*=> COMMIT;
A*=> SELECT u.name, a.name AS wallet, a.balance FROM accounts a JOIN users u ON u.id = a.user_id ORDER BY a.id;
    name    | wallet  | balance 
------------+---------+---------
 Asha Verma | main    |   50000
 Asha Verma | savings |   50000
(2 rows)
A*=> COMMIT;
A=> SELECT u.name, a.name AS wallet, a.balance FROM accounts a JOIN users u ON u.id = a.user_id ORDER BY a.id;
    name     | wallet  | balance 
-------------+---------+---------
 Asha V. Rao | main    |   50000
 Asha V. Rao | savings |   75000
 Asha V. Rao | travel  |    7000
(3 rows)
```

**Yes, the guarantee still holds across the join.** The snapshot belongs to the transaction, not to a table, so A
keeps seeing the old name, the old balance *and* no new `travel` wallet (no phantom; Postgres' Repeatable Read also
prevents phantoms). The new data appears only in A's next transaction.

## Case 5 (extra): Repeatable Read refuses a lost update

```text
A=> BEGIN ISOLATION LEVEL REPEATABLE READ;
A*=> SELECT balance FROM accounts WHERE id = 4;
 balance 
---------
   50000
(1 row)
B=> UPDATE accounts SET balance = balance - 10000 WHERE id = 4;  -- autocommit
A*=> UPDATE accounts SET balance = balance - 5000 WHERE id = 4;
ERROR:  could not serialize access due to concurrent update
A!=> ROLLBACK;
```

Under Repeatable Read, A may not update a row that someone else changed after A's snapshot: it gets the same 40001
error as case 3a and must retry. Under Read Committed the same `UPDATE` would simply apply to the latest version.

## Case 6: the fix the application uses: Read Committed + `SELECT ... FOR UPDATE`

```text
A=> BEGIN;  -- READ COMMITTED
B=> BEGIN;  -- READ COMMITTED
A*=> SELECT id, balance FROM accounts WHERE id = 4 FOR UPDATE;
 id | balance 
----+---------
  4 |   50000
(1 row)
B*=> SELECT id, balance FROM accounts WHERE id = 4 FOR UPDATE;
   (B is waiting for a lock ...)
A*=> UPDATE accounts SET balance = balance - 30000 WHERE id = 4;
A*=> COMMIT;
   (B's waiting statement returns:)
 id | balance 
----+---------
  4 |   20000
(1 row)
B*=> -- B re-checks the fresh balance (20000) under its lock and rejects a Rs 400 spend
B*=> ROLLBACK;
```

`FOR UPDATE` takes an exclusive row lock, so B **waits** instead of reading a soon-to-be-stale balance. When A commits,
B's `SELECT ... FOR UPDATE` returns the **new** committed value (20000): under Read Committed, a row lock re-reads the
latest version of the row. B then re-checks the balance under its lock and can refuse the spend. No error, no retry.

## Step 2: break it first (no locks)

[`scripts/break_it.py`](../scripts/break_it.py) puts Rs 500 in a fresh wallet and fires 100 concurrent Rs 10 transfers.
The UNSAFE version reads the balance, checks it in Python, then writes `balance = <what I read> - 1000`, with no locks.
The SAFE version is the real `app.ledger.peer_transfer`. Three consecutive runs:

```text
UNSAFE  succeeded=100  failed=  0  stored_balance=  48000  balance_from_ledger= -50000  lost_update_gap= 98000
SAFE    succeeded= 50  failed= 50  stored_balance=      0  balance_from_ledger=      0  lost_update_gap=     0
UNSAFE  succeeded=100  failed=  0  stored_balance=  46000  balance_from_ledger= -50000  lost_update_gap= 96000
SAFE    succeeded= 50  failed= 50  stored_balance=      0  balance_from_ledger=      0  lost_update_gap=     0
UNSAFE  succeeded=100  failed=  0  stored_balance=  48000  balance_from_ledger= -50000  lost_update_gap= 98000
SAFE    succeeded= 50  failed= 50  stored_balance=      0  balance_from_ledger=      0  lost_update_gap=     0
```

The unsafe code let **all 100 transfers through** when only 50 could be afforded. Each transaction read 50000 (or close
to it), so they all passed the check and then overwrote each other's balance: the stored balance ended near Rs 480,
while the ledger shows Rs 1,000 left the wallet, i.e. a computed balance of **-Rs 500 (an overdraft)** and a
**lost-update gap of ~Rs 980** of money that exists in the balance column but not in the books. The
`balance >= 0` CHECK did not save us, because every individual write was non-negative.

## Step 3: the fix, and which isolation level the transfer runs at

The transfer runs at **READ COMMITTED with explicit row locks** (`app/ledger.py`):

1. `BEGIN ISOLATION LEVEL READ COMMITTED` and insert the idempotency key.
2. `SELECT ... FROM accounts WHERE id = $1 FOR UPDATE` for each account, **one at a time in ascending id order**,
   so two opposite transfers (A to B and B to A) can never wait on each other (tested in
   `test_opposite_direction_transfers_do_not_deadlock`).
3. Re-read the balance under the lock and reject with `INSUFFICIENT_FUNDS` if it is too low.
4. Insert the transfer, its balanced ledger entries, update the stored balances, write the audit row.
5. `COMMIT` (the deferred trigger re-checks debits = credits here). Any error before this rolls everything back.

Result: the SAFE line above, and the stampede test passes 20 out of 20 times (exactly 50 succeed, balance ends at 0,
never negative). See the README for why Read Committed + locks rather than Serializable.
