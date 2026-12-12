-- 004_transfer_integrity.sql
-- Closes two holes a review found in 001:
--   1. The deferred balance trigger only checked debits = credits = transfers.amount. It never
--      checked WHICH accounts were posted, so a transfer from A to B could credit C and commit.
--   2. transfers itself was mutable: amount, accounts or type could be rewritten after the fact,
--      and status could jump anywhere (or the row could be deleted).
-- 001 is never edited; this migration replaces the trigger function and adds new triggers.

------------------------------------------------------------------------------
-- 1. A posted transfer writes two or more entries; every debit is on its
--    from_account_id, every credit is on its to_account_id, and
--    debits = credits = amount. Still checked at COMMIT (deferred).
------------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION assert_transfer_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    v_debits    BIGINT;
    v_credits   BIGINT;
    v_misposted BIGINT;
    t           RECORD;
BEGIN
    SELECT amount, from_account_id, to_account_id INTO t FROM transfers WHERE id = NEW.transfer_id;

    SELECT COALESCE(SUM(amount) FILTER (WHERE direction = 'debit'), 0),
           COALESCE(SUM(amount) FILTER (WHERE direction = 'credit'), 0),
           COUNT(*) FILTER (WHERE (direction = 'debit'  AND account_id <> t.from_account_id)
                               OR (direction = 'credit' AND account_id <> t.to_account_id))
      INTO v_debits, v_credits, v_misposted
      FROM ledger_entries
     WHERE transfer_id = NEW.transfer_id;

    IF v_debits <> v_credits OR v_debits <> t.amount THEN
        RAISE EXCEPTION 'transfer % is unbalanced: debits=%, credits=%, amount=%',
            NEW.transfer_id, v_debits, v_credits, t.amount
            USING ERRCODE = 'check_violation';
    END IF;
    IF v_misposted > 0 THEN
        RAISE EXCEPTION 'transfer % entries do not match it: debits must be on account %, credits on account %; % entries are not',
            NEW.transfer_id, t.from_account_id, t.to_account_id, v_misposted
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$;

------------------------------------------------------------------------------
-- 2. transfers: what was instructed never changes; status only moves forward
--    along the lifecycle the application uses; rows are never deleted.
--      held      -> completed   (admin release)
--      held      -> rejected    (admin reject, sender cancel)
--      completed -> reversed    (admin reverse)
------------------------------------------------------------------------------
CREATE FUNCTION assert_transfer_update_allowed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.type                 IS DISTINCT FROM OLD.type
    OR NEW.amount               IS DISTINCT FROM OLD.amount
    OR NEW.from_account_id      IS DISTINCT FROM OLD.from_account_id
    OR NEW.to_account_id        IS DISTINCT FROM OLD.to_account_id
    OR NEW.parent_transfer_id   IS DISTINCT FROM OLD.parent_transfer_id
    OR NEW.initiated_by_user_id IS DISTINCT FROM OLD.initiated_by_user_id
    OR NEW.created_at           IS DISTINCT FROM OLD.created_at
    OR NEW.note                 IS DISTINCT FROM OLD.note
    OR NEW.id                   IS DISTINCT FROM OLD.id THEN
        RAISE EXCEPTION 'transfer %: only status and updated_at may change', OLD.id
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status
       AND (OLD.status, NEW.status) NOT IN (('held', 'completed'), ('held', 'rejected'), ('completed', 'reversed')) THEN
        RAISE EXCEPTION 'transfer %: status % -> % is not allowed', OLD.id, OLD.status, NEW.status
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER transfers_guard_update
    BEFORE UPDATE ON transfers
    FOR EACH ROW EXECUTE FUNCTION assert_transfer_update_allowed();
CREATE TRIGGER transfers_no_delete
    BEFORE DELETE ON transfers
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER transfers_no_truncate
    BEFORE TRUNCATE ON transfers
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_mutation();

------------------------------------------------------------------------------
-- 3. The flag explainer reads a wallet's last 10 transfers in both directions.
--    transfers_from_created_idx covers the outgoing side; this covers incoming.
------------------------------------------------------------------------------
CREATE INDEX transfers_to_created_idx ON transfers (to_account_id, created_at DESC);
