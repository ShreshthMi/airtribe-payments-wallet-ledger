"""Drives two real psql sessions side by side and prints the interleaved transcript.

    python scripts/isolation_lab.py postgresql://wallet:wallet@localhost:5432/isolation_lab
    # or, with no local psql, use the one inside the db container:
    ISOLATION_PSQL="docker compose exec db psql -U wallet -d isolation_lab" python scripts/isolation_lab.py

The database must be freshly migrated (python -m app.migrate with that DSN), no other data.
The output (commands + psql's own output) is what docs/isolation.md records.
A statement that blocks on a lock is shown as "(waiting for a lock ...)"; its
result appears when the other session releases the lock.
"""
import os
import re
import shlex
import sys

import pexpect


class Session:
    def __init__(self, name: str, dsn: str, log: list[str]):
        self.name = name
        self.log = log
        self.prompt = re.compile(rf"{name}([*!?]?)=> ")
        env = {**os.environ, "PAGER": "cat", "PSQL_PAGER": "cat"}
        # ISOLATION_PSQL lets you use psql from the db container instead of a local install, e.g.
        # ISOLATION_PSQL="docker compose exec db psql -U wallet -d isolation_lab"
        base = shlex.split(os.environ.get("ISOLATION_PSQL", "")) or ["psql", dsn]
        self.p = pexpect.spawn(base[0], base[1:] + ["-X", "-q", "-v", f"PROMPT1={name}%x=> "],
                               encoding="utf-8", timeout=10, env=env, dimensions=(200, 200))
        self.p.expect(self.prompt)
        self.state = self.p.match.group(1)
        self.pending: str | None = None

    def _clean(self, raw: str, sql: str) -> str:
        raw = re.sub(r"\x1b\[\?2004[hl]", "", raw)
        lines = raw.replace("\r", "").split("\n")
        if lines and lines[0].strip() == sql.strip():
            lines = lines[1:]
        return "\n".join(lines).rstrip()

    def run(self, sql: str, may_block: bool = False) -> None:
        self.log.append(f"{self.name}{self.state}=> {sql}")
        self.p.sendline(sql)
        try:
            self.p.expect(self.prompt, timeout=2 if may_block else 10)
        except pexpect.TIMEOUT:
            if not may_block:
                raise
            self.pending = sql
            self.log.append(f"   ({self.name} is waiting for a lock ...)")
            return
        out = self._clean(self.p.before, sql)
        if out:
            self.log.append(out)
        self.state = self.p.match.group(1)

    def finish(self) -> None:
        """Collect the result of a statement that was blocked."""
        assert self.pending is not None
        self.p.expect(self.prompt, timeout=10)
        out = self._clean(self.p.before, self.pending)
        self.log.append(f"   ({self.name}'s waiting statement returns:)")
        if out:
            self.log.append(out)
        self.state = self.p.match.group(1)
        self.pending = None

    def close(self) -> None:
        self.p.sendline("\\q")
        self.p.close()


def section(title: str, log: list[str]) -> None:
    print(f"\n### {title}\n\n```text")
    print("\n".join(log))
    print("```")


JOIN_SQL = "SELECT u.name, a.name AS wallet, a.balance FROM accounts a JOIN users u ON u.id = a.user_id ORDER BY a.id;"


def main(dsn: str) -> None:
    setup = []
    s = Session("setup", dsn, setup)
    for sql in [
        "INSERT INTO users (name, email, phone) VALUES ('Asha Verma', 'asha@example.com', '+919800000001');",
        "INSERT INTO accounts (kind, user_id, name, balance) VALUES ('user_wallet', 1, 'main', 50000), ('user_wallet', 1, 'savings', 50000);",
        "SELECT id, kind, name, balance FROM accounts ORDER BY id;  -- ids 1-3 are the system accounts",
    ]:
        s.run(sql)
    s.close()
    section("Setup", setup)

    def reset():
        r = []
        x = Session("setup", dsn, r)
        x.run("UPDATE accounts SET balance = 50000 WHERE kind = 'user_wallet'; UPDATE users SET name = 'Asha Verma';")
        x.close()

    # ---- 1. Read Committed --------------------------------------------------
    log: list[str] = []
    a, b = Session("A", dsn, log), Session("B", dsn, log)
    a.run("BEGIN;  -- default: READ COMMITTED")
    a.run("SHOW transaction_isolation;")
    a.run("SELECT balance FROM accounts WHERE id = 4;")
    b.run("UPDATE accounts SET balance = balance - 10000 WHERE id = 4;  -- autocommit")
    a.run("SELECT balance FROM accounts WHERE id = 4;")
    a.run("COMMIT;")
    a.close(); b.close()
    section("Case 1: Read Committed", log)
    reset()

    # ---- 2. Repeatable Read -------------------------------------------------
    log = []
    a, b = Session("A", dsn, log), Session("B", dsn, log)
    a.run("BEGIN ISOLATION LEVEL REPEATABLE READ;")
    a.run("SELECT balance FROM accounts WHERE id = 4;")
    b.run("UPDATE accounts SET balance = balance - 10000 WHERE id = 4;  -- autocommit")
    b.run("SELECT balance FROM accounts WHERE id = 4;")
    a.run("SELECT balance FROM accounts WHERE id = 4;")
    a.run("COMMIT;")
    a.run("SELECT balance FROM accounts WHERE id = 4;  -- new transaction, new snapshot")
    a.close(); b.close()
    section("Case 2: Repeatable Read", log)
    reset()

    # ---- 3a. Serializable, same row ----------------------------------------
    log = []
    a, b = Session("A", dsn, log), Session("B", dsn, log)
    a.run("BEGIN ISOLATION LEVEL SERIALIZABLE;")
    b.run("BEGIN ISOLATION LEVEL SERIALIZABLE;")
    a.run("SELECT balance FROM accounts WHERE id = 4;")
    b.run("SELECT balance FROM accounts WHERE id = 4;")
    a.run("UPDATE accounts SET balance = 50000 - 30000 WHERE id = 4;  -- spend Rs 300 based on what A read")
    b.run("UPDATE accounts SET balance = 50000 - 40000 WHERE id = 4;  -- spend Rs 400 based on what B read", may_block=True)
    a.run("COMMIT;")
    b.finish()
    b.run("ROLLBACK;")
    b.run("SELECT balance FROM accounts WHERE id = 4;")
    a.close(); b.close()
    section("Case 3a: Serializable, both write the same row", log)
    reset()

    # ---- 3b. Serializable, write skew on different rows -------------------
    log = []
    a, b = Session("A", dsn, log), Session("B", dsn, log)
    a.run("BEGIN ISOLATION LEVEL SERIALIZABLE;")
    b.run("BEGIN ISOLATION LEVEL SERIALIZABLE;")
    a.run("SELECT sum(balance) FROM accounts WHERE user_id = 1;  -- rule: keep >= Rs 500 across both wallets")
    b.run("SELECT sum(balance) FROM accounts WHERE user_id = 1;")
    a.run("UPDATE accounts SET balance = balance - 30000 WHERE id = 4;  -- 100000 - 30000 >= 50000, OK")
    b.run("UPDATE accounts SET balance = balance - 30000 WHERE id = 5;  -- B thinks the same")
    a.run("COMMIT;")
    b.run("COMMIT;")
    b.run("SELECT id, name, balance FROM accounts WHERE user_id = 1 ORDER BY id;")
    a.close(); b.close()
    section("Case 3b: Serializable, write skew on two different rows", log)
    reset()

    # ---- 4. Repeatable Read with a join ------------------------------------
    log = []
    a, b = Session("A", dsn, log), Session("B", dsn, log)
    a.run("BEGIN ISOLATION LEVEL REPEATABLE READ;")
    a.run(JOIN_SQL)
    b.run("BEGIN;")
    b.run("UPDATE users SET name = 'Asha V. Rao' WHERE id = 1;")
    b.run("UPDATE accounts SET balance = balance + 25000 WHERE id = 5;")
    b.run("INSERT INTO accounts (kind, user_id, name, balance) VALUES ('user_wallet', 1, 'travel', 7000);")
    b.run("COMMIT;")
    a.run(JOIN_SQL)
    a.run("COMMIT;")
    a.run(JOIN_SQL)
    a.close(); b.close()
    section("Case 4: Repeatable Read with a join", log)
    rr = []
    x = Session("setup", dsn, rr)
    x.run("DELETE FROM accounts WHERE name = 'travel';")
    x.close()
    reset()

    # ---- 5. Repeatable Read refuses a lost update --------------------------
    log = []
    a, b = Session("A", dsn, log), Session("B", dsn, log)
    a.run("BEGIN ISOLATION LEVEL REPEATABLE READ;")
    a.run("SELECT balance FROM accounts WHERE id = 4;")
    b.run("UPDATE accounts SET balance = balance - 10000 WHERE id = 4;  -- autocommit")
    a.run("UPDATE accounts SET balance = balance - 5000 WHERE id = 4;")
    a.run("ROLLBACK;")
    a.close(); b.close()
    section("Case 5 (extra): Repeatable Read refuses to overwrite a concurrent update", log)
    reset()

    # ---- 6. What the app does: Read Committed + SELECT ... FOR UPDATE -----
    log = []
    a, b = Session("A", dsn, log), Session("B", dsn, log)
    a.run("BEGIN;  -- READ COMMITTED")
    b.run("BEGIN;  -- READ COMMITTED")
    a.run("SELECT id, balance FROM accounts WHERE id = 4 FOR UPDATE;")
    b.run("SELECT id, balance FROM accounts WHERE id = 4 FOR UPDATE;", may_block=True)
    a.run("UPDATE accounts SET balance = balance - 30000 WHERE id = 4;")
    a.run("COMMIT;")
    b.finish()
    b.run("-- B re-checks the fresh balance (20000) under its lock and rejects a Rs 400 spend")
    b.run("ROLLBACK;")
    a.close(); b.close()
    section("Case 6 (the fix used by the app): Read Committed + SELECT ... FOR UPDATE", log)
    reset()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "postgresql://wallet:wallet@localhost:5432/isolation_lab")
