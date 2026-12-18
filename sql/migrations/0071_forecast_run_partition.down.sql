-- 0071_forecast_run_partition.down.sql
-- Drops the view of every registered forecast file; the register is untouched.

BEGIN;

DROP VIEW mart.v_forecast_run_partition;

COMMIT;
