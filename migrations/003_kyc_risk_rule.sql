-- 003_kyc_risk_rule.sql
-- KYC status now matters: a user who is not yet verified cannot move large amounts
-- without a review. Threshold lives in data like every other rule.
INSERT INTO risk_rules (code, description, action, amount_threshold) VALUES
    ('UNVERIFIED_KYC_LARGE',
     'A user whose KYC is not verified sending at or above the threshold is held for review.',
     'hold', 1000000);                                   -- Rs 10,000
