-- 0069_indicator_published_within_period.down.sql
-- Reverse of 0069: the column goes, and with it the inventory's declaration. The
-- next `dq run` flags the surveys' in-period vintages again
-- (available_before_period_end), as before 0069.

BEGIN;

ALTER TABLE core.indicator_series DROP COLUMN published_within_period;

COMMIT;
