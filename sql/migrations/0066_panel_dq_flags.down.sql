-- 0066_panel_dq_flags.down.sql
-- Drops the bulk read of data-quality flags on bars (ADR 0042 §1). It holds no
-- data: duk panel dq-flags stops working, the queue is unchanged.

BEGIN;

DROP FUNCTION IF EXISTS mart.fn_dq_flags_panel(date, date, bigint[], text);
DROP VIEW IF EXISTS mart.v_dq_flag_bar;
DROP INDEX IF EXISTS ops.ix_dq_flag_bar;
DROP FUNCTION IF EXISTS ops.dq_flag_bar_date(jsonb);

COMMIT;
