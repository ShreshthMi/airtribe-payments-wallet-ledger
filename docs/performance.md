# Performance: query plans, pagination and the cost of indexes

The original plans below came from a laptop-class PostgreSQL 15 container, against a database seeded with
`python -m scripts.seed --transfers 500000` (**1,000,000 ledger entries**) plus one "hot" wallet with 120,000 entries
added by [`scripts/perf_explain.py`](../scripts/perf_explain.py) (1,240,000 entries in total). Reproduce with:

```bash
python -m scripts.seed --dsn postgresql://wallet:wallet@localhost:5432/perf --transfers 500000
python -m scripts.perf_explain postgresql://wallet:wallet@localhost:5432/perf
python -m scripts.index_write_cost postgresql://wallet:wallet@localhost:5432/perf
```

## Summary: which reconciliation checks can afford a full scan?

| Check | Time on 1.24M entries | Plan | Needs an index? |
|---|---|---|---|
| `total_balance` (all debits = all credits) | 81 ms | parallel seq scan + aggregate | **No.** It must read every entry by definition; a full scan is the cheapest way. |
| `transfer_balance` (GROUP BY transfer HAVING debits <> credits) | 633 ms | index scan on `ledger_entries_transfer_idx` feeding a GroupAggregate | **No** for the nightly job (a hash aggregate over a seq scan is a similar cost). The index exists for the *write path*: the deferred balance trigger looks up one transfer's entries at every commit, and that must not scan. |
| `stored_balance` (stored vs computed per account) | 127 ms | parallel seq scan, hash aggregate by account, hash join to 2,003 accounts | **No.** Every entry contributes to some account's sum. |
| `no_overdraft` | 135 ms | same shape as above | **No.** |
| `transfer_without_entries` | 261 ms | anti-join, parallel seq scans | **No** (a nightly anti-join over both tables). |
| `unposted_transfer_with_entries` | 29 ms | seq scan of transfers filtered to held/rejected, then index probe on `ledger_entries_transfer_idx` | Benefits from the transfer index; could use the partial `transfers_held_idx` if held transfers were frequent. |
| `entry_without_transfer` | 221 ms | anti-join, parallel seq scans | **No.** |

The original seven checks together take about 1.5 s on 1.24M entries inside one REPEATABLE READ transaction. That is comfortably
a nightly job, so the full scans are the right choice: an index would only add write cost to every transfer for a query
that runs once a day and reads everything anyway. At 100M+ entries the next step would be incremental reconciliation
(check only entries since the last clean run, plus per-day checkpoint balances), not more indexes.

## Statement pagination: OFFSET vs cursor

| Query (hot wallet, 120,000 entries, page size 20) | Time | Plan |
|---|---|---|
| `ORDER BY created_at DESC, id DESC LIMIT 20 OFFSET 0` | **0.12 ms** | Index Scan on `ledger_entries_account_created_idx`, stops after 20 rows |
| `... LIMIT 20 OFFSET 100000` | **151 ms** | Bitmap scan of all 120,000 entries, hash join to transfers, **external merge sort spilling to disk**, then throw away 100,000 rows |
| Cursor: `WHERE (created_at, id) < ($ts, $id) ... LIMIT 20` at the same position | **0.16 ms** | Index Scan on `ledger_entries_account_created_idx` with an Index Cond on the row comparison, stops after 20 rows |

**Why OFFSET gets slow:** Postgres cannot jump to "row 100,001". It has to produce the first 100,020 rows in order and
discard 100,000 of them, so the cost grows linearly with the page number. With a deep offset the planner even gives up
on the ordered index walk (it would mean 100,020 random heap visits plus 100,020 transfer lookups) and instead sorts the
whole wallet, which here spilled 8 MB to disk. **Why the cursor is fast:** the row comparison `(created_at, id) < (...)`
matches the index order exactly, so Postgres seeks straight to the position and reads 20 entries; page 5,000 costs the
same as page 1. The API supports both: `?offset=` (as specified) and `?cursor=` (the `next_cursor` returned by every
page). Cursor pages are also stable when new entries arrive, while OFFSET pages shift and can show duplicates.

## Fraud rules: index used and time added per transfer

Current PostgreSQL 15.20 Compose measurement on 500,000 transfers; 200 warm evaluations under
source row lock, including asyncpg round trips. Full new plans and timings are appended below.

| Rule | Index that keeps it fast | Time added per transfer |
|---|---|---|
| `LARGE_AMOUNT` | none (compares the request) | <0.001 ms |
| `UNVERIFIED_KYC_LARGE` | none (already-read KYC) | <0.001 ms |
| `NEW_WALLET_LARGE` | none (locked source row) | 0.001 ms |
| `VELOCITY` | `transfers_from_created_idx` | 0.065 ms |
| `NEW_PAYEE_LARGE` | `transfers_from_to_idx` | 0.033 ms |
| `AMOUNT_SPIKE` | `transfers_from_created_idx` | 0.093 ms (0.045 ms in EXPLAIN) |
| **All six, including rule loading** | | **0.237 ms** |

## The cost of indexes on writes

[`scripts/index_write_cost.py`](../scripts/index_write_cost.py) inserts 100,000 balanced transfers (200,000 entries) in a
transaction that is rolled back, with different indexes and triggers dropped inside the transaction.
Re-measured 2026-12-12 on PostgreSQL 15.20 / arm64 under Compose, a dedicated 500,000-transfer /
1,000,000-entry seed; best of three for each variant, including commit-time checks.
The incoming transfer index stays present in every variant:

| variant | 200,000 entries + commit-time checks | entries/sec |
|---|---|---|
| all indexes | 7.07 s | 28,295 |
| without ledger_entries_account_created_idx | 6.69 s | 29,887 |
| without the deferred balance trigger (indexes kept) | 4.21 s | 47,504 |
| without both secondary indexes (and no balance trigger) | 3.81 s | 52,538 |

* The statement index `ledger_entries_account_created_idx` adds about **5.7% elapsed time** relative to the no-statement-index baseline on this bulk insert
  (`7.07 / 6.69 - 1`; sequential keys),
  more under real random-account traffic. It is worth it: without it every statement page and every Q&A query would scan.
* The biggest write cost is the **deferred balance trigger** (about 40% of this insert time), which re-sums each transfer's
  entries at commit. We keep it because it makes an unbalanced transfer impossible to commit even if application code
  has a bug. At much higher volume it could become a statement-level check or move to the nightly job.
* Indexes we deliberately did **not** add: `ledger_entries (direction)` (two values, useless), `ledger_entries (created_at)`
  on its own (only the nightly job reads by time, and it scans anyway), and anything on `transfers.note`.

## Original EXPLAIN ANALYZE output (historical baseline)


### Reconciliation checks

#### total_balance (80.776 ms)

```text
Subquery Scan on s (actual time=76.974..80.718 rows=0 loops=1)
  Buffers: shared hit=5937 read=5652
  ->  Finalize Aggregate (actual time=76.972..80.714 rows=0 loops=1)
        Filter: (COALESCE(sum(ledger_entries.amount) FILTER (WHERE (ledger_entries.direction = 'debit'::text)), '0'::numeric) <> COALESCE(sum(ledger_entries.amount) FILTER (WHERE (ledger_entries.direction = 'credit'::text)), '0'::numeric))
        Rows Removed by Filter: 1
        Buffers: shared hit=5937 read=5652
        ->  Gather (actual time=76.654..80.691 rows=3 loops=1)
              Workers Planned: 2
              Workers Launched: 2
              Buffers: shared hit=5937 read=5652
              ->  Partial Aggregate (actual time=68.835..68.836 rows=1 loops=3)
                    Buffers: shared hit=5937 read=5652
                    ->  Parallel Seq Scan on ledger_entries (actual time=0.026..29.091 rows=413333 loops=3)
                          Buffers: shared hit=5937 read=5652
Planning:
  Buffers: shared hit=6
Planning Time: 0.315 ms
Execution Time: 80.776 ms
```

#### transfer_balance (633.314 ms)

```text
GroupAggregate (actual time=633.275..633.276 rows=0 loops=1)
  Group Key: transfer_id
  Filter: (COALESCE(sum(amount) FILTER (WHERE (direction = 'debit'::text)), '0'::numeric) <> COALESCE(sum(amount) FILTER (WHERE (direction = 'credit'::text)), '0'::numeric))
  Rows Removed by Filter: 620000
  Buffers: shared hit=241241 read=11226 written=6562
  ->  Index Scan using ledger_entries_transfer_idx on ledger_entries (actual time=0.212..244.339 rows=1240000 loops=1)
        Buffers: shared hit=241241 read=11226 written=6562
Planning Time: 0.138 ms
Execution Time: 633.314 ms
```

#### stored_balance (127.442 ms)

```text
Hash Right Join (actual time=124.438..127.146 rows=0 loops=1)
  Hash Cond: (ledger_entries.account_id = a.id)
  Filter: ((a.balance)::numeric <> COALESCE((sum(CASE ledger_entries.direction WHEN 'credit'::text THEN ledger_entries.amount ELSE (- ledger_entries.amount) END)), '0'::numeric))
  Rows Removed by Filter: 2004
  Buffers: shared hit=8638 read=3025
  ->  Finalize GroupAggregate (actual time=119.465..125.670 rows=2004 loops=1)
        Group Key: ledger_entries.account_id
        Buffers: shared hit=8635 read=2970
        ->  Gather Merge (actual time=119.450..123.327 rows=6012 loops=1)
              Workers Planned: 2
              Workers Launched: 2
              Buffers: shared hit=8635 read=2970
              ->  Sort (actual time=115.371..115.607 rows=2004 loops=3)
                    Sort Key: ledger_entries.account_id
                    Sort Method: quicksort  Memory: 205kB
                    Buffers: shared hit=8635 read=2970
                    Worker 0:  Sort Method: quicksort  Memory: 205kB
                    Worker 1:  Sort Method: quicksort  Memory: 205kB
                    ->  Partial HashAggregate (actual time=113.906..114.745 rows=2004 loops=3)
                          Group Key: ledger_entries.account_id
                          Batches: 1  Memory Usage: 625kB
                          Buffers: shared hit=8619 read=2970
                          Worker 0:  Batches: 1  Memory Usage: 625kB
                          Worker 1:  Batches: 1  Memory Usage: 625kB
                          ->  Parallel Seq Scan on ledger_entries (actual time=0.016..33.370 rows=413333 loops=3)
                                Buffers: shared hit=8619 read=2970
  ->  Hash (actual time=0.863..0.864 rows=2004 loops=1)
        Buckets: 2048  Batches: 1  Memory Usage: 134kB
        Buffers: shared hit=3 read=55
        ->  Seq Scan on accounts a (actual time=0.101..0.427 rows=2004 loops=1)
              Buffers: shared hit=3 read=55
Planning:
  Buffers: shared hit=94 read=4
Planning Time: 0.904 ms
Execution Time: 127.442 ms
```

#### no_overdraft (135.087 ms)

```text
Hash Join (actual time=130.764..134.732 rows=0 loops=1)
  Hash Cond: (ledger_entries.account_id = a.id)
  Buffers: shared hit=8789 read=2874
  ->  Finalize GroupAggregate (actual time=126.570..134.013 rows=1 loops=1)
        Group Key: ledger_entries.account_id
        Filter: (sum(CASE ledger_entries.direction WHEN 'credit'::text THEN ledger_entries.amount ELSE (- ledger_entries.amount) END) < '0'::numeric)
        Rows Removed by Filter: 2003
        Buffers: shared hit=8731 read=2874
        ->  Gather Merge (actual time=126.552..131.775 rows=6012 loops=1)
              Workers Planned: 2
              Workers Launched: 2
              Buffers: shared hit=8731 read=2874
              ->  Sort (actual time=122.563..122.768 rows=2004 loops=3)
                    Sort Key: ledger_entries.account_id
                    Sort Method: quicksort  Memory: 205kB
                    Buffers: shared hit=8731 read=2874
                    Worker 0:  Sort Method: quicksort  Memory: 205kB
                    Worker 1:  Sort Method: quicksort  Memory: 205kB
                    ->  Partial HashAggregate (actual time=121.038..121.922 rows=2004 loops=3)
                          Group Key: ledger_entries.account_id
                          Batches: 1  Memory Usage: 625kB
                          Buffers: shared hit=8715 read=2874
                          Worker 0:  Batches: 1  Memory Usage: 625kB
                          Worker 1:  Batches: 1  Memory Usage: 625kB
                          ->  Parallel Seq Scan on ledger_entries (actual time=0.021..35.211 rows=413333 loops=3)
                                Buffers: shared hit=8715 read=2874
  ->  Hash (actual time=0.696..0.699 rows=2001 loops=1)
        Buckets: 2048  Batches: 1  Memory Usage: 118kB
        Buffers: shared hit=58
        ->  Seq Scan on accounts a (actual time=0.033..0.308 rows=2001 loops=1)
              Filter: (kind = 'user_wallet'::text)
              Rows Removed by Filter: 3
              Buffers: shared hit=58
Planning:
  Buffers: shared hit=3
Planning Time: 0.273 ms
Execution Time: 135.087 ms
```

#### transfer_without_entries (260.526 ms)

```text
Gather (actual time=252.717..260.458 rows=0 loops=1)
  Workers Planned: 2
  Workers Launched: 2
  Buffers: shared hit=10566 read=10555, temp read=6898 written=6984
  ->  Parallel Hash Anti Join (actual time=248.193..248.253 rows=0 loops=3)
        Hash Cond: (t.id = e.transfer_id)
        Buffers: shared hit=10566 read=10555, temp read=6898 written=6984
        ->  Parallel Seq Scan on transfers t (actual time=0.036..32.672 rows=206667 loops=3)
              Filter: (status = ANY ('{completed,reversed}'::text[]))
              Buffers: shared hit=1601 read=7777
        ->  Parallel Hash (actual time=114.271..114.272 rows=413333 loops=3)
              Buckets: 262144  Batches: 16  Memory Usage: 5152kB
              Buffers: shared hit=8811 read=2778, temp written=4040
              ->  Parallel Seq Scan on ledger_entries e (actual time=0.025..48.889 rows=413333 loops=3)
                    Buffers: shared hit=8811 read=2778
Planning:
  Buffers: shared hit=61 read=7
Planning Time: 1.227 ms
Execution Time: 260.526 ms
```

#### unposted_transfer_with_entries (29.393 ms)

```text
GroupAggregate (actual time=25.947..29.335 rows=0 loops=1)
  Group Key: t.id
  Buffers: shared hit=1697 read=7681
  ->  Sort (actual time=25.945..29.333 rows=0 loops=1)
        Sort Key: t.id
        Sort Method: quicksort  Memory: 25kB
        Buffers: shared hit=1697 read=7681
        ->  Nested Loop (actual time=25.935..29.322 rows=0 loops=1)
              Buffers: shared hit=1697 read=7681
              ->  Gather (actual time=25.933..29.320 rows=0 loops=1)
                    Workers Planned: 2
                    Workers Launched: 2
                    Buffers: shared hit=1697 read=7681
                    ->  Parallel Seq Scan on transfers t (actual time=22.715..22.716 rows=0 loops=3)
                          Filter: (status = ANY ('{held,rejected}'::text[]))
                          Rows Removed by Filter: 206667
                          Buffers: shared hit=1697 read=7681
              ->  Index Scan using ledger_entries_transfer_idx on ledger_entries e (never executed)
                    Index Cond: (transfer_id = t.id)
Planning:
  Buffers: shared hit=29 read=1
Planning Time: 0.372 ms
Execution Time: 29.393 ms
```

#### entry_without_transfer (221.297 ms)

```text
Gather (actual time=214.320..221.243 rows=0 loops=1)
  Workers Planned: 2
  Workers Launched: 2
  Buffers: shared hit=10854 read=10267, temp read=7329 written=7404
  ->  Parallel Hash Anti Join (actual time=210.119..210.125 rows=0 loops=3)
        Hash Cond: (e.transfer_id = t.id)
        Buffers: shared hit=10854 read=10267, temp read=7329 written=7404
        ->  Parallel Seq Scan on ledger_entries e (actual time=0.028..39.333 rows=413333 loops=3)
              Buffers: shared hit=8907 read=2682
        ->  Parallel Hash (actual time=51.500..51.502 rows=206667 loops=3)
              Buckets: 262144  Batches: 8  Memory Usage: 5120kB
              Buffers: shared hit=1793 read=7585, temp written=1896
              ->  Parallel Seq Scan on transfers t (actual time=0.019..22.329 rows=206667 loops=3)
                    Buffers: shared hit=1793 read=7585
Planning:
  Buffers: shared hit=20
Planning Time: 0.399 ms
Execution Time: 221.297 ms
```

### Statement pagination (hot wallet, 120,000 entries)

#### OFFSET 0 (0.116 ms)

```text
Limit (actual time=0.060..0.085 rows=20 loops=1)
  Buffers: shared hit=84
  ->  Nested Loop (actual time=0.059..0.082 rows=20 loops=1)
        Buffers: shared hit=84
        ->  Index Scan using ledger_entries_account_created_idx on ledger_entries e (actual time=0.019..0.023 rows=20 loops=1)
              Index Cond: (account_id = '2004'::bigint)
              Buffers: shared hit=4
        ->  Index Scan using transfers_pkey on transfers t (actual time=0.001..0.001 rows=1 loops=20)
              Index Cond: (id = e.transfer_id)
              Buffers: shared hit=80
Planning:
  Buffers: shared hit=38
Planning Time: 0.414 ms
Execution Time: 0.116 ms
```

#### OFFSET 100000 (151.198 ms)

```text
Limit (actual time=146.102..150.199 rows=20 loops=1)
  Buffers: shared hit=3731 read=7489, temp read=986 written=989
  ->  Gather Merge (actual time=126.616..146.513 rows=100020 loops=1)
        Workers Planned: 2
        Workers Launched: 2
        Buffers: shared hit=3731 read=7489, temp read=986 written=989
        ->  Sort (actual time=122.362..125.327 rows=33740 loops=3)
              Sort Key: e.created_at DESC, e.id DESC
              Sort Method: external merge  Disk: 3120kB
              Buffers: shared hit=3731 read=7489, temp read=986 written=989
              Worker 0:  Sort Method: external merge  Disk: 2568kB
              Worker 1:  Sort Method: external merge  Disk: 2200kB
              ->  Parallel Hash Join (actual time=85.415..107.959 rows=40000 loops=3)
                    Hash Cond: (t.id = e.transfer_id)
                    Buffers: shared hit=3701 read=7489
                    ->  Parallel Seq Scan on transfers t (actual time=0.029..21.774 rows=206667 loops=3)
                          Buffers: shared hit=1889 read=7489
                    ->  Parallel Hash (actual time=17.727..17.729 rows=40000 loops=3)
                          Buckets: 131072  Batches: 1  Memory Usage: 9536kB
                          Buffers: shared hit=1716
                          ->  Parallel Bitmap Heap Scan on ledger_entries e (actual time=1.260..6.846 rows=40000 loops=3)
                                Recheck Cond: (account_id = '2004'::bigint)
                                Heap Blocks: exact=434
                                Buffers: shared hit=1716
                                ->  Bitmap Index Scan on ledger_entries_account_created_idx (actual time=3.634..3.634 rows=120000 loops=1)
                                      Index Cond: (account_id = '2004'::bigint)
                                      Buffers: shared hit=594
Planning:
  Buffers: shared hit=20
Planning Time: 0.277 ms
Execution Time: 151.198 ms
```

#### Cursor at the same position (keyset on created_at, id) (0.164 ms)

```text
Limit (actual time=0.034..0.072 rows=20 loops=1)
  Buffers: shared hit=85
  ->  Nested Loop (actual time=0.033..0.068 rows=20 loops=1)
        Buffers: shared hit=85
        ->  Index Scan using ledger_entries_account_created_idx on ledger_entries e (actual time=0.017..0.024 rows=20 loops=1)
              Index Cond: ((account_id = '2004'::bigint) AND (ROW(created_at, id) < ROW('2026-12-11 06:33:51.731271+00'::timestamp with time zone, '1220000'::bigint)))
              Buffers: shared hit=5
        ->  Index Scan using transfers_pkey on transfers t (actual time=0.002..0.002 rows=1 loops=20)
              Index Cond: (id = e.transfer_id)
              Buffers: shared hit=80
Planning:
  Buffers: shared hit=20
Planning Time: 0.479 ms
Execution Time: 0.164 ms
```

### Fraud rule queries

#### VELOCITY (0.188 ms)

```text
Aggregate (actual time=0.155..0.156 rows=1 loops=1)
  Buffers: shared hit=1 read=2
  ->  Index Scan using transfers_from_created_idx on transfers (actual time=0.153..0.153 rows=0 loops=1)
        Index Cond: ((from_account_id = '219'::bigint) AND (created_at > (now() - '00:01:00'::interval)))
        Filter: (type = ANY ('{peer_transfer,withdrawal}'::text[]))
        Buffers: shared hit=1 read=2
Planning:
  Buffers: shared hit=5
Planning Time: 0.186 ms
Execution Time: 0.188 ms
```

#### NEW_PAYEE_LARGE (0.053 ms)

```text
Result (actual time=0.036..0.036 rows=1 loops=1)
  Buffers: shared hit=3 read=1
  InitPlan 1 (returns $0)
    ->  Index Scan using transfers_from_to_idx on transfers (actual time=0.034..0.034 rows=1 loops=1)
          Index Cond: ((from_account_id = '219'::bigint) AND (to_account_id = '2'::bigint))
          Filter: (status = 'completed'::text)
          Buffers: shared hit=3 read=1
Planning:
  Buffers: shared hit=2
Planning Time: 0.144 ms
Execution Time: 0.053 ms
```

#### Time each rule adds to one transfer (mean of 200 runs, incl. the round trip)

| rule | ms |
|---|---|
| LARGE_AMOUNT | 0.001 |
| NEW_WALLET_LARGE | 0.003 |
| VELOCITY | 0.282 |
| NEW_PAYEE_LARGE | 0.190 |
| all rules incl. loading risk_rules | 0.655 |

## Review measurement: Part A rules (PostgreSQL 15.20)

2026-12-12, Docker Compose on arm64, Python 3.12, a dedicated seed of 500,000 transfers /
1,000,000 ledger entries, 1,000 users / 2,000 wallets. Wallet 219, recipient 2;
200 warm evaluations inside a transaction holding the source row lock. Values rounded to
0.000 ms mean less than 0.001 ms, not zero cost. No live LLM calls.

### AMOUNT_SPIKE

```text
Aggregate (actual time=0.028..0.029 rows=1 loops=1)
  Buffers: shared hit=51
  ->  Bitmap Heap Scan on transfers (actual time=0.009..0.025 rows=48 loops=1)
        Recheck Cond: ((from_account_id = '219'::bigint) AND (created_at >= (now() - '720:00:00'::interval)))
        Filter: ((type = ANY ('{peer_transfer,withdrawal}'::text[])) AND (status = 'completed'::text))
        Heap Blocks: exact=48
        Buffers: shared hit=51
        ->  Bitmap Index Scan on transfers_from_created_idx (actual time=0.005..0.005 rows=48 loops=1)
              Index Cond: ((from_account_id = '219'::bigint) AND (created_at >= (now() - '720:00:00'::interval)))
              Buffers: shared hit=3
Planning:
  Buffers: shared hit=2
Planning Time: 0.046 ms
Execution Time: 0.045 ms
```

| Rule | ms added per transfer |
|---|---|
| LARGE_AMOUNT | 0.000 |
| NEW_WALLET_LARGE | 0.001 |
| VELOCITY | 0.065 |
| NEW_PAYEE_LARGE | 0.033 |
| UNVERIFIED_KYC_LARGE | 0.000 |
| AMOUNT_SPIKE | 0.093 |
| All rules, including risk_rules load | 0.237 |

## F11: recent incoming and outgoing transfers, before and after

Same PostgreSQL 15.20 Compose seed: exactly 500,000 transfers / 1,000,000 ledger entries.
Reproduce with `python -m scripts.review_performance <dsn>` against a dedicated seeded database.
Each query was warmed once; full EXPLAIN ANALYZE / BUFFERS follows. The index is dropped only
inside a rolled-back transaction and its restoration is asserted. No planner switches were forced.
The original OR query without an incoming index took 12.804 ms; the new UNION query without that
index took 13.571 ms; with `transfers_to_created_idx` it took 0.059 ms. The same query
therefore sped up about 230×, reducing buffer touches from 7,880 to 28. These are local query
measurements, not a throughput guarantee. The incoming index's separate write cost remains unmeasured.

### F11 before: original OR query, no incoming index

```text
Limit (actual time=11.084..12.784 rows=10 loops=1)
  Buffers: shared hit=3321 read=4545
  ->  Gather Merge (actual time=11.083..12.782 rows=10 loops=1)
        Workers Planned: 2
        Workers Launched: 2
        Buffers: shared hit=3321 read=4545
        ->  Sort (actual time=9.704..9.705 rows=9 loops=3)
              Sort Key: created_at DESC, id DESC
              Sort Method: top-N heapsort  Memory: 27kB
              Buffers: shared hit=3321 read=4545
              Worker 0:  Sort Method: top-N heapsort  Memory: 27kB
              Worker 1:  Sort Method: top-N heapsort  Memory: 27kB
              ->  Parallel Seq Scan on transfers (actual time=0.083..9.594 rows=187 loops=3)
                    Filter: ((from_account_id = '219'::bigint) OR (to_account_id = '219'::bigint))
                    Rows Removed by Filter: 166480
                    Buffers: shared hit=3233 read=4545
Planning:
  Buffers: shared hit=2
Planning Time: 0.074 ms
Execution Time: 12.804 ms
```

### F11 two-sided UNION query, no incoming index

```text
Limit (actual time=11.849..13.536 rows=10 loops=1)
  Buffers: shared hit=3527 read=4353
  ->  Merge Append (actual time=11.848..13.534 rows=10 loops=1)
        Sort Key: transfers.created_at DESC, transfers.id DESC
        Buffers: shared hit=3527 read=4353
        ->  Limit (actual time=0.024..0.026 rows=6 loops=1)
              Buffers: shared hit=14
              ->  Incremental Sort (actual time=0.024..0.025 rows=6 loops=1)
                    Sort Key: transfers.created_at DESC, transfers.id DESC
                    Presorted Key: transfers.created_at
                    Full-sort Groups: 1  Sort Method: quicksort  Average Memory: 26kB  Peak Memory: 26kB
                    Buffers: shared hit=14
                    ->  Index Scan using transfers_from_created_idx on transfers (actual time=0.012..0.019 rows=11 loops=1)
                          Index Cond: (from_account_id = '219'::bigint)
                          Buffers: shared hit=14
        ->  Limit (actual time=11.822..13.506 rows=5 loops=1)
              Buffers: shared hit=3513 read=4353
              ->  Gather Merge (actual time=11.822..13.505 rows=5 loops=1)
                    Workers Planned: 2
                    Workers Launched: 2
                    Buffers: shared hit=3513 read=4353
                    ->  Sort (actual time=8.798..8.799 rows=8 loops=3)
                          Sort Key: transfers_1.created_at DESC, transfers_1.id DESC
                          Sort Method: top-N heapsort  Memory: 27kB
                          Buffers: shared hit=3513 read=4353
                          Worker 0:  Sort Method: top-N heapsort  Memory: 27kB
                          Worker 1:  Sort Method: top-N heapsort  Memory: 27kB
                          ->  Parallel Seq Scan on transfers transfers_1 (actual time=0.032..8.717 rows=86 loops=3)
                                Filter: (to_account_id = '219'::bigint)
                                Rows Removed by Filter: 166580
                                Buffers: shared hit=3425 read=4353
Planning:
  Buffers: shared hit=4
Planning Time: 0.110 ms
Execution Time: 13.571 ms
```

### F11 after: two-sided UNION query with transfers_to_created_idx

```text
Limit (actual time=0.035..0.037 rows=10 loops=1)
  Buffers: shared hit=28
  ->  Merge Append (actual time=0.034..0.036 rows=10 loops=1)
        Sort Key: transfers.created_at DESC, transfers.id DESC
        Buffers: shared hit=28
        ->  Limit (actual time=0.014..0.015 rows=6 loops=1)
              Buffers: shared hit=14
              ->  Incremental Sort (actual time=0.014..0.014 rows=6 loops=1)
                    Sort Key: transfers.created_at DESC, transfers.id DESC
                    Presorted Key: transfers.created_at
                    Full-sort Groups: 1  Sort Method: quicksort  Average Memory: 26kB  Peak Memory: 26kB
                    Buffers: shared hit=14
                    ->  Index Scan using transfers_from_created_idx on transfers (actual time=0.007..0.010 rows=11 loops=1)
                          Index Cond: (from_account_id = '219'::bigint)
                          Buffers: shared hit=14
        ->  Limit (actual time=0.020..0.020 rows=5 loops=1)
              Buffers: shared hit=14
              ->  Incremental Sort (actual time=0.020..0.020 rows=5 loops=1)
                    Sort Key: transfers_1.created_at DESC, transfers_1.id DESC
                    Presorted Key: transfers_1.created_at
                    Full-sort Groups: 1  Sort Method: quicksort  Average Memory: 26kB  Peak Memory: 26kB
                    Buffers: shared hit=14
                    ->  Index Scan using transfers_to_created_idx on transfers transfers_1 (actual time=0.006..0.008 rows=11 loops=1)
                          Index Cond: (to_account_id = '219'::bigint)
                          Buffers: shared hit=14
Planning:
  Buffers: shared hit=4
Planning Time: 0.065 ms
Execution Time: 0.059 ms
```
