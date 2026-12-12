# Wallet ledger: demo flow — cue sheet

Video: `demo.mp4`, 1280x720 H.264, no audio, 3:06 (186.2 s).

Application code: `b29d2fa81a0f006b97d9c458e7f2c3d5bbe481f7` (`wallet-ledger`).

Fresh database: `docker compose down -v && docker compose up --build -d`; PostgreSQL 15.20, Python 3.12.

The final commits add only this recording and documentation. The Q&A uses the default offline mock LLM; no live Anthropic call was made.

Every step below is a real HTTP request sent by the recorded browser page to the running API (through a pass-through proxy on :8100 that forwards `/api/*` unchanged to `localhost:8000`). Status codes and bodies are exactly what the API returned. The request block on screen is drawn as `curl ... localhost:8000/...`; that is the equivalent call. Timestamps are when the step appears; the response shows about 1.5 s later. Amounts are integer paise (100 paise = ₹1).

| # | Time | Request | Status |
|---|---|---|---|
| — | 0:00 | Title card | — |
| 1 | 0:05 | `POST /users` | **201** |
| 2 | 0:11 | `POST /users` | **201** |
| 3 | 0:17 | `POST /users/1/wallets` | **201** |
| 4 | 0:24 | `POST /users/2/wallets` | **201** |
| 5 | 0:30 | `POST /transfers/topup` | **201** |
| 6 | 0:36 | `POST /transfers` | **201** |
| 7 | 0:43 | `GET /transfers/2` | **200** |
| 8 | 0:56 | `POST /transfers` | **201** |
| 9 | 1:02 | `POST /transfers` | **201** (`idempotent-replayed: true`) |
| 10 | 1:10 | `POST /transfers` | **422** |
| 11 | 1:16 | `POST /transfers` | **202** |
| 12 | 1:26 | `GET /admin/risk/queue?limit=10` | **200** |
| 13 | 1:52 | `POST /admin/risk/4/decision` | **200** |
| 14 | 2:02 | `GET /wallets/4/balance` | **200** |
| 15 | 2:09 | `GET /wallets/4/statement?limit=5` | **200** |
| 16 | 2:31 | `POST /admin/reconciliation/run` | **202** |
| 17 | 2:38 | `GET /admin/reconciliation/runs/1` | **200** |
| 18 | 2:45 | `POST /users/1/statement/ask` | **200** |
| — | 2:54 | Closing summary card | — |

## Step by step

**[0:00] Title card** — "Wallet ledger: demo flow".

1. **[0:05] Create user Asha**
   - Request: `POST /users` — headers `Idempotency-Key: 0b2e55e5-4060-46e3-8b9e-cb4e0e7f4b86`
   - Body: `{"name": "Asha Verma", "email": "asha.4813667@demo.in", "phone": "+919804813667"}`
   - Real status: **201**
   - Response highlights: id=1

2. **[0:11] Create user Rahul**
   - Request: `POST /users` — headers `Idempotency-Key: 4ac77891-eb17-4e80-94d5-7a95a8f93f9c`
   - Body: `{"name": "Rahul Sharma", "email": "rahul.4813667@demo.in", "phone": "+919704813667"}`
   - Real status: **201**
   - Response highlights: id=2

3. **[0:17] Open Asha's wallet**
   - Request: `POST /users/1/wallets` — headers `X-User-Id: 1`, `Idempotency-Key: e50a7078-e739-41f3-bc3a-d74dfc01fac7`
   - Body: `{"name": "main"}`
   - Real status: **201**
   - Response highlights: id=4; status="active"; balance=0

4. **[0:24] Open Rahul's wallet**
   - Request: `POST /users/2/wallets` — headers `X-User-Id: 2`, `Idempotency-Key: 915cd3d0-e05a-4d5a-b32f-8160067dfa7e`
   - Body: `{"name": "main"}`
   - Real status: **201**
   - Response highlights: id=5; status="active"; balance=0

5. **[0:30] Top up Asha's wallet with ₹1,00,000**
   - Request: `POST /transfers/topup` — headers `X-User-Id: 1`, `Idempotency-Key: 69f55af1-2cba-4310-aa27-db8b5f674e9e`
   - Body: `{"wallet_id": 4, "amount": 10000000}`
   - Real status: **201**
   - Response highlights: id=1; status="completed"; amount=10000000

6. **[0:36] Peer transfer: Asha → Rahul, ₹500 "dinner"**
   - Request: `POST /transfers` — headers `X-User-Id: 1`, `Idempotency-Key: 859cc992-695b-4272-b0d0-5403eee7dc5c`
   - Body: `{"from_wallet_id": 4, "to_wallet_id": 5, "amount": 50000, "note": "dinner"}`
   - Real status: **201**
   - Response highlights: id=2; status="completed"; amount=50000

7. **[0:43] Read transfer #2**
   - Request: `GET /transfers/2` — headers `X-User-Id: 1`
   - Real status: **200**
   - Response highlights: id=2; status="completed"; amount=50000; 2 entries

8. **[0:56] Transfer ₹10 with Idempotency-Key K**
   - Request: `POST /transfers` — headers `X-User-Id: 1`, `Idempotency-Key: 666245d0-bc1f-404f-b7f8-943383dcbc94`
   - Body: `{"from_wallet_id": 4, "to_wallet_id": 5, "amount": 1000}`
   - Real status: **201**
   - Response highlights: id=3; status="completed"; amount=1000

9. **[1:02] Retry: SAME key K, SAME body**
   - Request: `POST /transfers` — headers `X-User-Id: 1`, `Idempotency-Key: 666245d0-bc1f-404f-b7f8-943383dcbc94`
   - Body: `{"from_wallet_id": 4, "to_wallet_id": 5, "amount": 1000}`
   - Real status: **201**, response header `idempotent-replayed: true`
   - Response highlights: id=3; status="completed"; amount=1000
   - On-screen note: Body byte-identical to the previous step's response (checked by this page): true

10. **[1:10] SAME key K, DIFFERENT amount (₹99.99)**
   - Request: `POST /transfers` — headers `X-User-Id: 1`, `Idempotency-Key: 666245d0-bc1f-404f-b7f8-943383dcbc94`
   - Body: `{"from_wallet_id": 4, "to_wallet_id": 5, "amount": 9999}`
   - Real status: **422**
   - Response highlights: code="IDEMPOTENCY_KEY_REUSED"

11. **[1:16] Large transfer: ₹60,000 Asha → Rahul**
   - Request: `POST /transfers` — headers `X-User-Id: 1`, `Idempotency-Key: f192e2d8-7cd1-4329-99f0-622a46ca1e10`
   - Body: `{"from_wallet_id": 4, "to_wallet_id": 5, "amount": 6000000}`
   - Real status: **202**
   - Response highlights: id=4; status="held"; amount=6000000; risk_flags=LARGE_AMOUNT,NEW_WALLET_LARGE,UNVERIFIED_KYC_LARGE,AMOUNT_SPIKE

12. **[1:26] Admin review queue**
   - Request: `GET /admin/risk/queue?limit=10` — headers `X-Admin-Token: dev-admin-token`, `X-Admin-Id: demo`
   - Real status: **200**
   - Response highlights: held ids=4

13. **[1:52] Admin releases held transfer #4**
   - Request: `POST /admin/risk/4/decision` — headers `X-Admin-Token: dev-admin-token`, `X-Admin-Id: demo`, `Idempotency-Key: 3bbc4575-fe8a-4e9d-99fc-96da2c21f3ac`
   - Body: `{"decision": "release", "reason": "reviewed for demo"}`
   - Real status: **200**
   - Response highlights: id=4; status="completed"; amount=6000000; risk_flags=LARGE_AMOUNT,NEW_WALLET_LARGE,UNVERIFIED_KYC_LARGE,AMOUNT_SPIKE

14. **[2:02] Asha's balance**
   - Request: `GET /wallets/4/balance` — headers `X-User-Id: 1`
   - Real status: **200**
   - Response highlights: balance=3949000
   - On-screen note: balance 3949000 paise = ₹39,490

15. **[2:09] Asha's statement (history)**
   - Request: `GET /wallets/4/statement?limit=5` — headers `X-User-Id: 1`
   - Real status: **200**
   - Response highlights: 4 entries

16. **[2:31] Start reconciliation**
   - Request: `POST /admin/reconciliation/run` — headers `X-Admin-Token: dev-admin-token`, `X-Admin-Id: demo`, `Idempotency-Key: 097e4c71-6653-461b-b377-1b9ee476408a`
   - Real status: **202**
   - Response highlights: id=1; status="running"

17. **[2:38] Reconciliation report #1**
   - Request: `GET /admin/reconciliation/runs/1` — headers `X-Admin-Token: dev-admin-token`, `X-Admin-Id: demo`
   - Real status: **200**
   - Response highlights: id=1; status="passed"; mismatch_count=0; entries_scanned=8; checks_run=9

18. **[2:45] Ask the statement a question**
   - Request: `POST /users/1/statement/ask` — headers `X-User-Id: 1`, `Idempotency-Key: a29abc67-bc0d-4bec-ac58-f876f595368e`
   - Body: `{"question": "How much did I send to Rahul this month?"}`
   - Real status: **200**
   - Response highlights: answer="You sent ₹60,510.00 to Rahul between 2026-12-01 and 2026-12-12, across 3 transfer(s)."

**[2:54] Closing summary card** — table of the status codes observed above.

