# Wallet ledger — demo flow (raw footage, silent): narration cue sheet

Video: `demo_flow_silent.mp4`, 1280x720 H.264, no audio, 2:57 (177.1 s).

Every step below is a real HTTP request sent by the recorded browser page to the running API (through a pass-through proxy on :8100 that forwards `/api/*` unchanged to `localhost:8000`). Status codes and bodies are exactly what the API returned. The request block on screen is drawn as `curl ... localhost:8000/...`; that is the equivalent call. Timestamps are when the step appears; the response shows about 1.5 s later. Amounts are integer paise (100 paise = ₹1).

| # | Time | Request | Status |
|---|---|---|---|
| — | 0:00 | Title card | — |
| 1 | 0:05 | `POST /users` | **201** |
| 2 | 0:11 | `POST /users` | **201** |
| 3 | 0:17 | `POST /users/1090/wallets` | **201** |
| 4 | 0:24 | `POST /users/1091/wallets` | **201** |
| 5 | 0:30 | `POST /wallets/2092/topup` | **201** |
| 6 | 0:36 | `POST /transfers` | **201** |
| 7 | 0:42 | `GET /transfers/101366` | **200** |
| 8 | 0:55 | `POST /transfers` | **201** |
| 9 | 1:02 | `POST /transfers` | **201** (`idempotent-replayed: true`) |
| 10 | 1:09 | `POST /transfers` | **422** |
| 11 | 1:16 | `POST /transfers` | **202** |
| 12 | 1:24 | `GET /admin/transfers?status=held&limit=10` | **200** |
| 13 | 1:43 | `POST /admin/transfers/101368/release` | **200** |
| 14 | 1:51 | `GET /wallets/2092/balance` | **200** |
| 15 | 1:58 | `GET /wallets/2092/statement?limit=5` | **200** |
| 16 | 2:20 | `POST /admin/reconciliation/run` | **200** |
| 17 | 2:28 | `POST /users/1090/statement/ask` | **200** |
| 18 | 2:37 | Captured terminal output: `docker compose exec -T api python -m scripts.stampede_http --runs 3` (run 2026-12-12 16:07:33 UTC) | exit 0 |
| — | 2:44 | Closing summary card | — |

## Step by step

**[0:00] Title card** — "Wallet ledger — demo flow (raw footage, silent)".

1. **[0:05] Create user Asha**
   - Request: `POST /users` — headers `Idempotency-Key: 00bce7a7-bdc6-4cce-b98f-53fb378aebaf`
   - Body: `{"name": "Asha Verma", "email": "asha.1979751@demo.in", "phone": "+919801979751"}`
   - Real status: **201**
   - Response highlights: id=1090

2. **[0:11] Create user Rahul**
   - Request: `POST /users` — headers `Idempotency-Key: 31e3dcb3-e65f-468a-b49c-870624b990f8`
   - Body: `{"name": "Rahul Sharma", "email": "rahul.1979751@demo.in", "phone": "+919701979751"}`
   - Real status: **201**
   - Response highlights: id=1091

3. **[0:17] Open Asha's wallet**
   - Request: `POST /users/1090/wallets` — headers `X-User-Id: 1090`, `Idempotency-Key: ec7c2e24-4005-4007-b9c2-cf5a5e0eb1f2`
   - Body: `{"name": "main"}`
   - Real status: **201**
   - Response highlights: id=2092; status="active"; balance=0

4. **[0:24] Open Rahul's wallet**
   - Request: `POST /users/1091/wallets` — headers `X-User-Id: 1091`, `Idempotency-Key: 4983fe98-6815-4a19-bada-e2dc86d09c48`
   - Body: `{"name": "main"}`
   - Real status: **201**
   - Response highlights: id=2093; status="active"; balance=0

5. **[0:30] Top up Asha's wallet with ₹1,00,000**
   - Request: `POST /wallets/2092/topup` — headers `X-User-Id: 1090`, `Idempotency-Key: 5f42b9cc-e465-409a-91a1-4baa297ed96a`
   - Body: `{"amount": 10000000}`
   - Real status: **201**
   - Response highlights: id=101365; status="completed"; amount=10000000

6. **[0:36] Peer transfer: Asha → Rahul, ₹500 "dinner"**
   - Request: `POST /transfers` — headers `X-User-Id: 1090`, `Idempotency-Key: 501e7ce5-05c6-4516-a906-997bc774f4cf`
   - Body: `{"from_wallet_id": 2092, "to_wallet_id": 2093, "amount": 50000, "note": "dinner"}`
   - Real status: **201**
   - Response highlights: id=101366; status="completed"; amount=50000

7. **[0:42] Read transfer #101366**
   - Request: `GET /transfers/101366` — headers `X-User-Id: 1090`
   - Real status: **200**
   - Response highlights: id=101366; status="completed"; amount=50000; 2 entries

8. **[0:55] Transfer ₹10 with Idempotency-Key K**
   - Request: `POST /transfers` — headers `X-User-Id: 1090`, `Idempotency-Key: ca5dd113-ee6f-4b1e-867f-93c4a49796b4`
   - Body: `{"from_wallet_id": 2092, "to_wallet_id": 2093, "amount": 1000}`
   - Real status: **201**
   - Response highlights: id=101367; status="completed"; amount=1000

9. **[1:02] Retry: SAME key K, SAME body**
   - Request: `POST /transfers` — headers `X-User-Id: 1090`, `Idempotency-Key: ca5dd113-ee6f-4b1e-867f-93c4a49796b4`
   - Body: `{"from_wallet_id": 2092, "to_wallet_id": 2093, "amount": 1000}`
   - Real status: **201**, response header `idempotent-replayed: true`
   - Response highlights: id=101367; status="completed"; amount=1000
   - On-screen note: Body byte-identical to the previous step's response (checked by this page): true

10. **[1:09] SAME key K, DIFFERENT amount (₹99.99)**
   - Request: `POST /transfers` — headers `X-User-Id: 1090`, `Idempotency-Key: ca5dd113-ee6f-4b1e-867f-93c4a49796b4`
   - Body: `{"from_wallet_id": 2092, "to_wallet_id": 2093, "amount": 9999}`
   - Real status: **422**
   - Response highlights: code="IDEMPOTENCY_KEY_REUSED"

11. **[1:16] Large transfer: ₹60,000 Asha → Rahul**
   - Request: `POST /transfers` — headers `X-User-Id: 1090`, `Idempotency-Key: 2be14f98-d16d-4593-81f6-13b9abe06f0c`
   - Body: `{"from_wallet_id": 2092, "to_wallet_id": 2093, "amount": 6000000}`
   - Real status: **202**
   - Response highlights: id=101368; status="held"; amount=6000000; risk_flags=LARGE_AMOUNT,NEW_WALLET_LARGE,UNVERIFIED_KYC_LARGE

12. **[1:24] Admin review queue**
   - Request: `GET /admin/transfers?status=held&limit=10` — headers `X-Admin-Token: dev-admin-token`, `X-Admin-Id: demo`
   - Real status: **200**
   - Response highlights: held ids=101043,101082,101368

13. **[1:43] Admin releases held transfer #101368**
   - Request: `POST /admin/transfers/101368/release` — headers `X-Admin-Token: dev-admin-token`, `X-Admin-Id: demo`, `Idempotency-Key: 9266a6d1-049f-409e-83ef-920f2a3fe9aa`
   - Real status: **200**
   - Response highlights: id=101368; status="completed"; amount=6000000; risk_flags=LARGE_AMOUNT,NEW_WALLET_LARGE,UNVERIFIED_KYC_LARGE

14. **[1:51] Asha's balance**
   - Request: `GET /wallets/2092/balance` — headers `X-User-Id: 1090`
   - Real status: **200**
   - Response highlights: balance=3949000
   - On-screen note: balance 3949000 paise = ₹39,490

15. **[1:58] Asha's statement (history)**
   - Request: `GET /wallets/2092/statement?limit=5` — headers `X-User-Id: 1090`
   - Real status: **200**
   - Response highlights: 4 entries

16. **[2:20] Run reconciliation now**
   - Request: `POST /admin/reconciliation/run` — headers `X-Admin-Token: dev-admin-token`, `X-Admin-Id: demo`, `Idempotency-Key: b41ce1c7-6937-4661-b1f6-f9d7a5589096`
   - Real status: **200**
   - Response highlights: id=6; status="passed"; mismatch_count=0; entries_scanned=202728; checks_run=7

17. **[2:28] Ask the statement a question**
   - Request: `POST /users/1090/statement/ask` — headers `X-User-Id: 1090`, `Idempotency-Key: 58430afe-1c60-41eb-9290-57d949b2a8a4`
   - Body: `{"question": "How much did I send to Rahul this month?"}`
   - Real status: **200**
   - Response highlights: answer="You sent ₹60,510.00 to Rahul between 2026-12-01 and 2026-12-12, across 3 transfer(s)."

18. **[2:37] Concurrency stampede (captured terminal output)**
   - Command (run from the repo dir at 2026-12-12 16:07:33 UTC, before recording): `docker compose exec -T api python -m scripts.stampede_http --runs 3`
   - Output shown on screen:

```
run  1: 50 succeeded, 50 INSUFFICIENT_FUNDS, balance 0, never negative (1294 ms for 100 requests)
run  2: 50 succeeded, 50 INSUFFICIENT_FUNDS, balance 0, never negative (686 ms for 100 requests)
run  3: 50 succeeded, 50 INSUFFICIENT_FUNDS, balance 0, never negative (596 ms for 100 requests)
reconciliation run 4: passed, 202712 entries, 0 mismatches
```

**[2:44] Closing summary card** — table of the status codes observed above.

