-- 0068_forecast_cma_section_8_6.down.sql
-- Returns forecast.cma to 0059's shape and drops the reverse-optimization cross-check.
--
-- forecast.cma_implied and its view are dropped with their rows: load the runs again
-- from their artifacts after migrating up. forecast.cma goes back to one row per
-- class, horizon, origin and statistic, with band_low and band_high: the down
-- migration refuses over rows that shape cannot hold (an outcome quantile, an
-- assumption band, or equity's second series), which have to be unloaded first.

BEGIN;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM forecast.cma
         WHERE statistic NOT IN ('exp_return_geo', 'exp_return_arith', 'volatility')
    ) OR EXISTS (
        SELECT 1 FROM forecast.cma
         GROUP BY model_id, asset_class_id, origin_date, horizon_sessions, statistic
        HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION
            'forecast.cma holds rows 0059''s shape cannot hold (an outcome quantile, an '
            'assumption band or a second series for a class). Unload those runs first.';
    END IF;
END
$$;

DROP VIEW IF EXISTS mart.v_forecast_cma_implied;
DROP TABLE IF EXISTS forecast.cma_implied;

ALTER TABLE forecast.cma DROP CONSTRAINT ck_cma_statistic;
ALTER TABLE forecast.cma
    ADD CONSTRAINT ck_cma_statistic CHECK (statistic IN
        ('exp_return_geo', 'exp_return_arith', 'volatility', 'band_low', 'band_high'));
ALTER TABLE forecast.cma DROP CONSTRAINT cma_pkey;
ALTER TABLE forecast.cma
    ADD PRIMARY KEY (model_id, asset_class_id, origin_date, horizon_sessions, statistic);

COMMENT ON TABLE forecast.cma IS
    'Capital market assumptions. Grain: (model_id, asset_class_id, origin_date, '
    'horizon_sessions, statistic). Holds the designated run''s rows only. Every row '
    'states its assumptions: until Phase C inflation and real growth are fixed in the '
    'model configuration, and are assumptions, not data (ADR 0037 §6).';
COMMENT ON COLUMN forecast.cma.series_id IS 'The method: ac_cma_building_block, ac_cma_yield_rolldown, ac_cma_cash.';
COMMENT ON COLUMN forecast.cma.statistic IS 'exp_return_geo | exp_return_arith | volatility | band_low | band_high.';
COMMENT ON COLUMN forecast.cma.value IS
    'Annual, decimal (0.06 is 6%). The band is around exp_return_geo. Finite.';
COMMENT ON COLUMN forecast.cma.assumptions IS
    'The building blocks and every stated assumption: inflation and real_growth (fixed, '
    'from the config, until Phase C), yield, roll-down, valuation term, band coverage; '
    'source "assumption" on each non-data input.';

COMMIT;
