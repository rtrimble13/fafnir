-- 0056_panel_bars.down.sql
-- Drops the bulk read of adjusted open, high, low and close (ADR 0041). It holds
-- no data: duk panel bars stops working, and nothing else is lost or changed.

BEGIN;

DROP FUNCTION IF EXISTS mart.fn_bars_panel(date, date, bigint[]);

COMMIT;
