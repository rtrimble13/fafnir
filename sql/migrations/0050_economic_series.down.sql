-- 0050_economic_series.down.sql
-- Drops the Treasury rate tables and their mart seam. Every stored observation
-- goes with them: reload with `fafnir ingest rates --backfill` after migrating
-- back up (the reload's vintages are estimated, not the observed ones lost here).

BEGIN;

DROP FUNCTION IF EXISTS mart.fn_risk_free(date, date);
DROP FUNCTION IF EXISTS mart.fn_treasury_rate_as_of(date);
DROP VIEW IF EXISTS mart.v_treasury_rate_state;
DROP VIEW IF EXISTS mart.v_treasury_rate;
DROP VIEW IF EXISTS mart.v_treasury_rate_vintage;
DROP TABLE IF EXISTS core.economic_observation;
DROP TABLE IF EXISTS core.economic_series;

DELETE FROM ops.load_watermark WHERE source = 'fred' AND endpoint = 'rates';

COMMIT;
