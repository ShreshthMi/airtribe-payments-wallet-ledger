-- 002_reference_data.sql
-- Rows the platform cannot run without: system accounts, fee and risk rules, job locks.

INSERT INTO accounts (kind, system_code, name) VALUES
    ('system', 'cash_in',     'Cash-in (top-ups)'),
    ('system', 'cash_out',    'Cash-out (withdrawals)'),
    ('system', 'fee_revenue', 'Fee revenue');

INSERT INTO fee_rules (transfer_type, flat_amount) VALUES
    ('withdrawal', 500);   -- Rs 5 flat fee per withdrawal

INSERT INTO risk_rules (code, description, action, amount_threshold, window_seconds, max_count) VALUES
    ('LARGE_AMOUNT',
     'A single transfer at or above the threshold is held for manual review.',
     'hold', 5000000, NULL, NULL),                       -- Rs 50,000
    ('NEW_WALLET_LARGE',
     'A wallet younger than window_seconds sending at or above the threshold is held.',
     'hold', 2000000, 86400, NULL),                      -- Rs 20,000 within 24h of opening
    ('VELOCITY',
     'More than max_count outgoing transfers from one wallet within window_seconds is allowed but flagged.',
     'flag', NULL, 60, 20),
    ('NEW_PAYEE_LARGE',
     'First ever transfer to a payee at or above the threshold is allowed but flagged.',
     'flag', 1000000, NULL, NULL);                       -- Rs 10,000

INSERT INTO job_locks (job_name) VALUES ('reconciliation');
