-- Thresholds remain data; the existing outgoing/time index covers the average.
ALTER TABLE risk_rules ADD COLUMN amount_multiplier INTEGER CHECK (amount_multiplier > 0);

INSERT INTO risk_rules (code, description, action, window_seconds, amount_multiplier)
VALUES ('AMOUNT_SPIKE',
        'Hold amounts above 5 times the completed outgoing transfer average over 30 days; no history means no hit.',
        'hold', 2592000, 5);

UPDATE risk_rules
   SET description = 'First ever transfer to a payee above the threshold is allowed but flagged.'
 WHERE code = 'NEW_PAYEE_LARGE';
