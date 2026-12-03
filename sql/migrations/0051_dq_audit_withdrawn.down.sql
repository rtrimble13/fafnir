-- 0051_dq_audit_withdrawn.down.sql
-- Drops the withdrawal of audit cycles (0051). A withdrawn cycle counts again, and
-- `dq compare --audit --pool` again refuses a window that skips it.

BEGIN;

ALTER TABLE ops.dq_audit_cycle
    DROP CONSTRAINT IF EXISTS ck_dq_audit_cycle_withdrawn,
    DROP COLUMN IF EXISTS withdrawn_reason,
    DROP COLUMN IF EXISTS withdrawn_by,
    DROP COLUMN IF EXISTS withdrawn_at;

COMMIT;
