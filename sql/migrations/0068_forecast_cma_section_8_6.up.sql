-- 0068_forecast_cma_section_8_6.up.sql
-- The capital market assumptions as norn's methodology §8.6 and §8.8 make them
-- (forecast platform milestone VM-A5; norn#21, norn#23; the owner's decision of
-- 2026-12-15).
--
-- forecast.cma (0059) held one band per class, horizon and origin, and one row per
-- class: methodology §8.6 has two kinds of band, never merged, and US equity two
-- totals that share every block. This migration:
--
--   forecast.cma
--       puts series_id in the primary key, so each of equity's totals is a series
--       of its own (ac_cma_building_block, the full total, and
--       ac_cma_building_block_exval, without the valuation term), and replaces
--       band_low and band_high with the statistics of the two kinds: outcome_p05,
--       outcome_p25, outcome_p75 and outcome_p95, the quantiles of the realized
--       annualized geometric return if the CMA were exactly right
--       (`cma_band_probs`); and assumption_low and assumption_high, the range of
--       equity's geometric return as inflation and real growth move and the
--       valuation term runs from none to full. It refuses to run over a band_low or
--       band_high row, which has no place in the new statistics.
--
--   forecast.cma_implied
--       the reverse-optimization cross-check (§8.8): per model, series, class and
--       month-end, the stated reference weight, whether the origin's Ledoit-Wolf
--       matrix holds the class, the weight it was given (the stated weights of the
--       classes held, renormalized) and the implied annual arithmetic excess return
--       Pi = delta Sigma w. A table of its own, so that an implied return is never
--       read as a CMA.
--
--   mart.v_forecast_cma_implied
--       the cross-check with the model, series and class named.
--
-- The schema's default privileges (0059) give the loader and the operations role
-- the new table; mart's give the read roles the view, granted here as well.

BEGIN;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM forecast.cma WHERE statistic IN ('band_low', 'band_high')) THEN
        RAISE EXCEPTION
            'forecast.cma holds band_low or band_high rows; they have no place in '
            'methodology section 8.6''s statistics. Unload those runs before migrating.';
    END IF;
END
$$;

ALTER TABLE forecast.cma DROP CONSTRAINT cma_pkey;
ALTER TABLE forecast.cma
    ADD PRIMARY KEY (model_id, series_id, asset_class_id, origin_date, horizon_sessions, statistic);
ALTER TABLE forecast.cma DROP CONSTRAINT ck_cma_statistic;
ALTER TABLE forecast.cma
    ADD CONSTRAINT ck_cma_statistic CHECK (statistic IN
        ('exp_return_geo', 'exp_return_arith', 'volatility', 'outcome_p05', 'outcome_p25',
         'outcome_p75', 'outcome_p95', 'assumption_low', 'assumption_high'));

COMMENT ON TABLE forecast.cma IS
    'Capital market assumptions. Grain: (model_id, series_id, asset_class_id, '
    'origin_date, horizon_sessions, statistic): US equity has two series, its full '
    'total and its total without the valuation term (norn methodology §8.2). Holds the '
    'designated run''s rows only. Every row states its assumptions: until Phase C '
    'inflation and real growth are fixed in the model configuration, and are '
    'assumptions, not data (ADR 0037 §6). Two kinds of band, never merged (§8.6): '
    'outcome quantiles, which describe randomness, and equity''s assumption band.';
COMMENT ON COLUMN forecast.cma.series_id IS
    'The method: ac_cma_building_block (equity''s full total), '
    'ac_cma_building_block_exval (without the valuation term), ac_cma_yield_rolldown, '
    'ac_cma_cash; ac_cma_trailing, the benchmark, every class''s trailing history '
    '(norn methodology §8.9).';
COMMENT ON COLUMN forecast.cma.statistic IS
    'exp_return_geo | exp_return_arith | volatility | outcome_p05 | outcome_p25 | '
    'outcome_p75 | outcome_p95 | assumption_low | assumption_high. The outcome '
    'quantiles are of the realized annualized geometric return over the horizon if the '
    'CMA were exactly right, under iid lognormal returns; the assumption band, '
    'equity''s alone, is the range of exp_return_geo as inflation and real growth move '
    'by the configured step and the valuation term runs from none to full.';
COMMENT ON COLUMN forecast.cma.value IS
    'Annual, decimal (0.06 is 6%). outcome_p25 <= exp_return_geo <= outcome_p75, and '
    'assumption_low <= exp_return_geo <= assumption_high. Finite.';
COMMENT ON COLUMN forecast.cma.assumptions IS
    'The building blocks and every stated assumption: inflation and real_growth (fixed, '
    'from the config, until Phase C), yield, roll-down, valuation term, the outcome '
    'bands'' probabilities, the setting behind each end of the assumption band; source '
    '"assumption" on each non-data input.';

CREATE TABLE forecast.cma_implied (
    model_id          BIGINT  NOT NULL REFERENCES forecast.model_def (model_id),
    series_id         BIGINT  NOT NULL REFERENCES forecast.series_def (series_id),
    asset_class_id    BIGINT  NOT NULL REFERENCES forecast.asset_class_def (asset_class_id),
    origin_date       DATE    NOT NULL,
    reference_weight  DOUBLE PRECISION NOT NULL
                      CONSTRAINT ck_cma_implied_reference_weight
                      CHECK (reference_weight >= 0 AND reference_weight <= 1),
    in_matrix         BOOLEAN NOT NULL,
    weight            DOUBLE PRECISION
                      CONSTRAINT ck_cma_implied_weight CHECK (weight >= 0 AND weight <= 1),
    implied_excess    DOUBLE PRECISION
                      CONSTRAINT ck_cma_implied_excess_finite
                      CHECK (implied_excess > '-Infinity'::float8
                             AND implied_excess < 'Infinity'::float8),
    delta             DOUBLE PRECISION NOT NULL
                      CONSTRAINT ck_cma_implied_delta
                      CHECK (delta > 0 AND delta < 'Infinity'::float8),
    run_id            UUID    NOT NULL REFERENCES forecast.run (run_id),
    provenance        TEXT    NOT NULL
                      CONSTRAINT ck_cma_implied_provenance CHECK (provenance IN ('live', 'backfilled')),
    CONSTRAINT ck_cma_implied_held CHECK (
        in_matrix = (weight IS NOT NULL) AND in_matrix = (implied_excess IS NOT NULL)
    ),
    PRIMARY KEY (model_id, series_id, asset_class_id, origin_date)
);

CREATE INDEX ix_cma_implied_run ON forecast.cma_implied (run_id);

COMMENT ON TABLE forecast.cma_implied IS
    'The reverse-optimization cross-check (norn methodology §8.8): the annual '
    'arithmetic excess returns that make the stated reference weights mean-variance '
    'optimal under the origin''s Ledoit-Wolf covariance, Pi = delta Sigma w. Grain: '
    '(model_id, series_id, asset_class_id, origin_date), month-end, one row per class '
    'the weights name, held by the matrix or not. Reported beside the CMAs, never in '
    'their place. Holds the designated run''s rows only.';
COMMENT ON COLUMN forecast.cma_implied.model_id IS 'The model version (us_cma_v1).';
COMMENT ON COLUMN forecast.cma_implied.series_id IS 'The cross-check''s series: ac_ro_implied.';
COMMENT ON COLUMN forecast.cma_implied.asset_class_id IS 'The asset class.';
COMMENT ON COLUMN forecast.cma_implied.origin_date IS 'The origin, a month-end session.';
COMMENT ON COLUMN forecast.cma_implied.reference_weight IS
    'The weight the model configuration states for the class (ro_reference_weights).';
COMMENT ON COLUMN forecast.cma_implied.in_matrix IS
    'Whether the origin''s covariance holds the class. A class it does not hold (absent, '
    'or excluded for a short history) is listed with no weight and no implied return.';
COMMENT ON COLUMN forecast.cma_implied.weight IS
    'The weight used: the stated weights of the classes held, renormalized to one. '
    'NULL when the matrix does not hold the class.';
COMMENT ON COLUMN forecast.cma_implied.implied_excess IS
    'Pi for the class: an annual arithmetic excess return over cash, implied, never a '
    'CMA. NULL when the matrix does not hold the class.';
COMMENT ON COLUMN forecast.cma_implied.delta IS 'The risk aversion used (ro_delta).';
COMMENT ON COLUMN forecast.cma_implied.run_id IS 'The run that produced the row.';
COMMENT ON COLUMN forecast.cma_implied.provenance IS 'live | backfilled: the run''s for this origin.';

CREATE VIEW mart.v_forecast_cma_implied AS
SELECT c.model_id, m.name AS model_name, m.version AS model_version, c.series_id,
       s.code AS series_code, c.asset_class_id, a.code AS asset_class_code,
       c.origin_date, c.reference_weight, c.in_matrix, c.weight, c.implied_excess,
       c.delta, c.run_id, c.provenance
  FROM forecast.cma_implied c
  JOIN forecast.model_def m ON m.model_id = c.model_id
  JOIN forecast.series_def s ON s.series_id = c.series_id
  JOIN forecast.asset_class_def a ON a.asset_class_id = c.asset_class_id;

COMMENT ON VIEW mart.v_forecast_cma_implied IS
    'The reverse-optimization cross-check per model version, class and month-end, with '
    'the class''s code: implied returns beside the CMAs, never in their place.';

GRANT SELECT ON mart.v_forecast_cma_implied TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
