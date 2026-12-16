-- 0051_dq_audit_withdrawn.up.sql
-- A cycle can be withdrawn from the cutover gate (#267).
--
-- A cycle is drawn from an ordinary night (doc/audit/coordinator.md). Night
-- 2026-12-02 turned out not to be one: fafnir-daily was OOM-killed inside the
-- Sharadar price load, and fafnir-dq and the dorq shadow ran on the partial
-- warehouse. Its cycle had been drawn and verified before that was found. Its labels
-- are true about what was stored, so they stay, but the gate should not read it,
-- and `dq compare --audit ... --pool` refuses a window that skips a stored cycle (so
-- that no window is chosen around a bad one). Withdrawing records the decision on
-- the cycle, with who and why: the pool then steps over it and says so, and refuses
-- to pool it by name.
--
--   ops.dq_audit_cycle.withdrawn_at, withdrawn_by, withdrawn_reason
--       Set together by `fafnir dq audit withdraw CYCLE -m REASON`; cleared together
--       by `--undo`. NULL: the cycle counts.

BEGIN;

ALTER TABLE ops.dq_audit_cycle
    ADD COLUMN withdrawn_at     TIMESTAMPTZ,
    ADD COLUMN withdrawn_by     TEXT,
    ADD COLUMN withdrawn_reason TEXT,
    ADD CONSTRAINT ck_dq_audit_cycle_withdrawn CHECK (
        (withdrawn_at IS NULL AND withdrawn_by IS NULL AND withdrawn_reason IS NULL)
        OR (withdrawn_at IS NOT NULL AND withdrawn_by IS NOT NULL
            AND length(btrim(withdrawn_reason)) > 0)
    );

COMMENT ON COLUMN ops.dq_audit_cycle.withdrawn_at IS
    'When the cycle was withdrawn from the cutover gate (`dq audit withdraw`). NULL: '
    'it counts. Its labels stay; the pool steps over it and names it.';
COMMENT ON COLUMN ops.dq_audit_cycle.withdrawn_reason IS
    'Why it was withdrawn (required), shown wherever the gate passes over it.';

COMMIT;
