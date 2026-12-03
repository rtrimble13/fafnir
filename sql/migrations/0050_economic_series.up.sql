-- 0050_economic_series.up.sql
-- Treasury rates in the warehouse (ADR 0027; factor platform milestone M0a).
--
-- The warehouse held no interest rates: `duk yc` read FMP live. The factor model
-- needs a risk-free rate it can name a load for (ADR 0025), so the Treasury curve
-- and the 3-month bill rate are stored, from FRED, read through `dismal`.
--
--   core.economic_series
--       One row per series: its code at the source, what it measures, the quote
--       convention that turns its number into a return, and for a Treasury yield
--       its tenor and the name `duk yc` prints it under. Exactly one row may be the
--       risk-free series. Rows are reference data, inserted below; a further
--       series is a row added the same way, by a later migration.
--
--   core.economic_observation
--       One row per series, observation date and vintage. `value` is exactly what
--       the source published, in the series' units (percent per annum for every
--       series seeded here). A revision is a new row with a later vintage_date,
--       never an update, so a read can ask what was known on a date.
--       vintage_source says how the vintage is known:
--         observed   the day fafnir first saw the value (a nightly load);
--         estimated  the next weekday after obs_date (a backfill: FRED's API gives
--                    the current value of a past date, not the day it was first
--                    published; the Federal Reserve's H.15 release publishes a
--                    day's rates on the next business day).
--       An explicit non-trading day at the source ("." in FRED) is not stored.
--
--   mart.v_treasury_rate_vintage (VIEW)   every vintage of every observation.
--   mart.v_treasury_rate (VIEW)           the latest vintage of each observation.
--   mart.fn_treasury_rate_as_of(date)     the latest vintage published on or before
--                                         the date; nothing published after it.
--   mart.fn_risk_free(date, date)         one row per NYSE session: the risk-free
--                                         rate in force and the session's return.
--   mart.v_treasury_rate_state (VIEW)     per series, the highest ingestion_run_id
--                                         and latest load: the input state a bulk
--                                         read's lineage block reports (ADR 0025).
--
-- The risk-free return (one place: mart.fn_risk_free)
--   The rate for session t is the latest observation of the risk-free series whose
--   vintage_date is BEFORE t: a rate already published when the session opened. In
--   steady state that is the rate observed two sessions back (observed on t-2,
--   published on t-1). Nothing dated or published on or after t is read.
--   A 3-month bill quoted at bank discount d percent (ACT/360) is taken as a 91-day
--   bill: price per 1 of face P = 1 - d/100 * 91/360. Held to maturity it returns
--   1/P - 1 over 91 days; the return for n calendar days is (1/P)^(n/91) - 1, and
--   a session's n runs from the previous session to it (3 over a weekend). This
--   amends ADR 0027 §3, which stated the simple form d/100/360 * n.
--   Approximations, stated: every bill is treated as having 91 days to run, and
--   the yield is assumed flat over the days the return covers.
--   rate_carried is true when the rate's observation date is older than two
--   sessions back: a day the bond market was closed and the stock market was not
--   (Columbus Day, Veterans Day), or a late load. The last rate is carried, and
--   said to be. With no rate published before the session, rate and return are
--   NULL: never zero.
--
-- The mart functions read mart views and ref only, are STABLE and never SECURITY
-- DEFINER (ADR 0009's status note; 0042). The views have definer rights and no
-- security_invoker: a mart-only role has no USAGE on core.
--
-- Privileges: the two core tables take 0001's and 0021's default privileges
-- (fafnir_ingest writes; fafnir_read and fafnir_ops read). The mart views take
-- mart's; the grants are repeated below, as 0042 did. EXECUTE on the functions is
-- revoked from PUBLIC and granted to the read roles, as 0036 and 0042.

BEGIN;

-- ---------------------------------------------------------------------------
-- core.economic_series
-- ---------------------------------------------------------------------------
CREATE TABLE core.economic_series (
    series_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source           TEXT NOT NULL,
    series_code      TEXT NOT NULL,
    title            TEXT NOT NULL,
    units            TEXT NOT NULL,
    frequency        TEXT NOT NULL,
    quote_convention TEXT NOT NULL,
    tenor_months     INTEGER,
    yc_tenor         TEXT,
    is_risk_free     BOOLEAN NOT NULL DEFAULT FALSE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ux_economic_series_code UNIQUE (source, series_code),
    CONSTRAINT ck_economic_series_convention
        CHECK (quote_convention IN ('bank_discount_act360', 'cmt_bond_equivalent')),
    CONSTRAINT ck_economic_series_tenor
        CHECK (tenor_months IS NULL OR tenor_months > 0),
    -- The return rule in mart.fn_risk_free is the bank-discount one.
    CONSTRAINT ck_economic_series_risk_free
        CHECK (NOT is_risk_free OR quote_convention = 'bank_discount_act360')
);

CREATE UNIQUE INDEX ux_economic_series_one_risk_free
    ON core.economic_series (is_risk_free) WHERE is_risk_free;
CREATE UNIQUE INDEX ux_economic_series_yc_tenor
    ON core.economic_series (yc_tenor) WHERE yc_tenor IS NOT NULL;

COMMENT ON TABLE core.economic_series IS
    'Economic series the warehouse stores. Grain: series_id (one row per source and '
    'series code). Reference data, inserted by the migration that adds a series '
    '(0050 for the Treasury set; ADR 0027).';
COMMENT ON COLUMN core.economic_series.source IS 'Who publishes it to fafnir: fred.';
COMMENT ON COLUMN core.economic_series.series_code IS
    'The series id at the source: DTB3, DGS10.';
COMMENT ON COLUMN core.economic_series.title IS
    'The title, as the source gives it; the loader refreshes it from the source.';
COMMENT ON COLUMN core.economic_series.units IS
    'The units of value: percent_per_annum for every series seeded.';
COMMENT ON COLUMN core.economic_series.frequency IS 'daily for every series seeded.';
COMMENT ON COLUMN core.economic_series.quote_convention IS
    'bank_discount_act360: a bill rate on a discount basis, ACT/360 (DTB3). '
    'cmt_bond_equivalent: a constant-maturity yield on an investment basis (DGS*).';
COMMENT ON COLUMN core.economic_series.tenor_months IS
    'The tenor in months (1 to 360). NULL for a series that has none.';
COMMENT ON COLUMN core.economic_series.yc_tenor IS
    'The column duk yc prints the series under: month1, month3, ... year30. NULL '
    'for a series outside the curve (DTB3).';
COMMENT ON COLUMN core.economic_series.is_risk_free IS
    'The series mart.fn_risk_free reads. At most one row.';
COMMENT ON COLUMN core.economic_series.created_at IS 'When the row was first written.';
COMMENT ON COLUMN core.economic_series.updated_at IS
    'When the row last changed (a title refreshed from the source).';

-- The twelve Treasury series of ADR 0027. Here and not in sql/seeds: the loader
-- and mart.fn_risk_free need them, a host is upgraded with `fafnir db migrate`
-- alone, and a rollback that drops the table must bring them back on the way up.
-- The titles of the eight series in dismal's bundled FRED catalogue are FRED's
-- own. DTB3, DGS3, DGS7 and DGS20 are not in that catalogue: their titles follow
-- the same pattern and are replaced by the source's on the first load, which also
-- refuses a series whose units at the source are not percent.
INSERT INTO core.economic_series
    (source, series_code, title, units, frequency, quote_convention,
     tenor_months, yc_tenor, is_risk_free)
VALUES
    ('fred', 'DTB3',   '3-Month Treasury Bill Secondary Market Rate, Discount Basis',
     'percent_per_annum', 'daily', 'bank_discount_act360',   3, NULL,      TRUE),
    ('fred', 'DGS1MO', 'Market Yield on U.S. Treasury Securities at 1-Month Constant Maturity, Quoted on an Investment Basis',
     'percent_per_annum', 'daily', 'cmt_bond_equivalent',    1, 'month1',  FALSE),
    ('fred', 'DGS3MO', 'Market Yield on U.S. Treasury Securities at 3-Month Constant Maturity, Quoted on an Investment Basis',
     'percent_per_annum', 'daily', 'cmt_bond_equivalent',    3, 'month3',  FALSE),
    ('fred', 'DGS6MO', 'Market Yield on U.S. Treasury Securities at 6-Month Constant Maturity, Quoted on an Investment Basis',
     'percent_per_annum', 'daily', 'cmt_bond_equivalent',    6, 'month6',  FALSE),
    ('fred', 'DGS1',   'Market Yield on U.S. Treasury Securities at 1-Year Constant Maturity, Quoted on an Investment Basis',
     'percent_per_annum', 'daily', 'cmt_bond_equivalent',   12, 'year1',   FALSE),
    ('fred', 'DGS2',   'Market Yield on U.S. Treasury Securities at 2-Year Constant Maturity, Quoted on an Investment Basis',
     'percent_per_annum', 'daily', 'cmt_bond_equivalent',   24, 'year2',   FALSE),
    ('fred', 'DGS3',   'Market Yield on U.S. Treasury Securities at 3-Year Constant Maturity, Quoted on an Investment Basis',
     'percent_per_annum', 'daily', 'cmt_bond_equivalent',   36, 'year3',   FALSE),
    ('fred', 'DGS5',   'Market Yield on U.S. Treasury Securities at 5-Year Constant Maturity, Quoted on an Investment Basis',
     'percent_per_annum', 'daily', 'cmt_bond_equivalent',   60, 'year5',   FALSE),
    ('fred', 'DGS7',   'Market Yield on U.S. Treasury Securities at 7-Year Constant Maturity, Quoted on an Investment Basis',
     'percent_per_annum', 'daily', 'cmt_bond_equivalent',   84, 'year7',   FALSE),
    ('fred', 'DGS10',  'Market Yield on U.S. Treasury Securities at 10-Year Constant Maturity, Quoted on an Investment Basis',
     'percent_per_annum', 'daily', 'cmt_bond_equivalent',  120, 'year10',  FALSE),
    ('fred', 'DGS20',  'Market Yield on U.S. Treasury Securities at 20-Year Constant Maturity, Quoted on an Investment Basis',
     'percent_per_annum', 'daily', 'cmt_bond_equivalent',  240, 'year20',  FALSE),
    ('fred', 'DGS30',  'Market Yield on U.S. Treasury Securities at 30-Year Constant Maturity, Quoted on an Investment Basis',
     'percent_per_annum', 'daily', 'cmt_bond_equivalent',  360, 'year30',  FALSE);

-- ---------------------------------------------------------------------------
-- core.economic_observation
-- ---------------------------------------------------------------------------
CREATE TABLE core.economic_observation (
    series_id        BIGINT NOT NULL REFERENCES core.economic_series (series_id),
    obs_date         DATE NOT NULL,
    vintage_date     DATE NOT NULL,
    vintage_source   TEXT NOT NULL,
    value            NUMERIC NOT NULL,
    source           TEXT NOT NULL,
    ingestion_run_id BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (series_id, obs_date, vintage_date),
    CONSTRAINT ck_economic_observation_vintage_source
        CHECK (vintage_source IN ('observed', 'estimated')),
    -- A value cannot be published before the day it describes.
    CONSTRAINT ck_economic_observation_vintage_after
        CHECK (vintage_date >= obs_date)
);

CREATE INDEX ix_economic_observation_vintage
    ON core.economic_observation (series_id, vintage_date, obs_date);

COMMENT ON TABLE core.economic_observation IS
    'Observations of economic series. Grain: (series_id, obs_date, vintage_date). '
    'A revision is a new row with a later vintage_date, never an update (ADR 0027).';
COMMENT ON COLUMN core.economic_observation.obs_date IS 'The day the value describes.';
COMMENT ON COLUMN core.economic_observation.vintage_date IS
    'The day the value became known: see vintage_source.';
COMMENT ON COLUMN core.economic_observation.vintage_source IS
    'observed: the day fafnir first saw the value (US Eastern date of the load). '
    'estimated: the next weekday after obs_date, for a value loaded in a backfill, '
    'whose first publication day the source''s API does not give.';
COMMENT ON COLUMN core.economic_observation.value IS
    'The value exactly as published, in the series'' units.';
COMMENT ON COLUMN core.economic_observation.source IS 'Who supplied the row: fred.';
COMMENT ON COLUMN core.economic_observation.ingestion_run_id IS
    'The load that wrote the row (ops.ingestion_run).';
COMMENT ON COLUMN core.economic_observation.loaded_at IS 'When the row was written.';

-- ---------------------------------------------------------------------------
-- The mart read seam (ADR 0009). Definer rights; never security_invoker.
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_treasury_rate_vintage AS
SELECT s.series_code,
       s.yc_tenor,
       s.tenor_months,
       s.quote_convention,
       s.is_risk_free,
       o.obs_date,
       o.value,
       o.vintage_date,
       o.vintage_source
  FROM core.economic_observation o
  JOIN core.economic_series s USING (series_id)
 WHERE s.quote_convention IN ('bank_discount_act360', 'cmt_bond_equivalent');

COMMENT ON VIEW mart.v_treasury_rate_vintage IS
    'Every vintage of every Treasury rate observation. Grain: (series_code, '
    'obs_date, vintage_date). Percent per annum, as published.';

CREATE VIEW mart.v_treasury_rate AS
SELECT DISTINCT ON (series_code, obs_date)
       series_code, yc_tenor, tenor_months, obs_date, value, vintage_date,
       vintage_source
  FROM mart.v_treasury_rate_vintage
 ORDER BY series_code, obs_date, vintage_date DESC;

COMMENT ON VIEW mart.v_treasury_rate IS
    'Treasury rates, the latest vintage of each observation. Grain: (series_code, '
    'obs_date). Percent per annum. Today''s knowledge: for what was known on a date '
    'use mart.fn_treasury_rate_as_of.';

CREATE VIEW mart.v_treasury_rate_state AS
SELECT s.series_code,
       s.yc_tenor,
       s.tenor_months,
       'core.economic_observation'::text AS relation,
       count(o.obs_date)        AS observations,
       min(o.obs_date)          AS first_obs_date,
       max(o.obs_date)          AS last_obs_date,
       max(o.ingestion_run_id)  AS max_ingestion_run_id,
       max(o.loaded_at)         AS latest_loaded_at
  FROM core.economic_series s
  LEFT JOIN core.economic_observation o USING (series_id)
 WHERE s.quote_convention IN ('bank_discount_act360', 'cmt_bond_equivalent')
 GROUP BY s.series_code, s.yc_tenor, s.tenor_months;

COMMENT ON VIEW mart.v_treasury_rate_state IS
    'Per Treasury series, including one that holds nothing yet: its tenor, how '
    'many observations it holds and over what dates, and what identifies their '
    'state: the fact table they are in (relation), the highest ingestion_run_id '
    'and the latest load. Grain: series_code. The lineage block of a bulk read reports it '
    '(ADR 0025), so a mart-only reader can name the input state.';

CREATE FUNCTION mart.fn_treasury_rate_as_of(p_as_of date)
RETURNS TABLE (
    series_code    text,
    yc_tenor       text,
    tenor_months   integer,
    obs_date       date,
    value          numeric,
    vintage_date   date,
    vintage_source text
)
LANGUAGE sql STABLE PARALLEL SAFE
AS $$
    SELECT DISTINCT ON (v.series_code, v.obs_date)
           v.series_code, v.yc_tenor, v.tenor_months, v.obs_date, v.value,
           v.vintage_date, v.vintage_source
      FROM mart.v_treasury_rate_vintage v
     WHERE v.vintage_date <= p_as_of
     ORDER BY v.series_code, v.obs_date, v.vintage_date DESC
$$;

COMMENT ON FUNCTION mart.fn_treasury_rate_as_of(date) IS
    'Treasury rates as known on a date: for each observation the latest vintage '
    'published on or before it, and no observation first published after it.';

CREATE FUNCTION mart.fn_risk_free(p_start date, p_end date)
RETURNS TABLE (
    trade_date     date,
    series_code    text,
    rate_pct       numeric,
    rate_obs_date  date,
    vintage_date   date,
    vintage_source text,
    rate_carried   boolean,
    days           integer,
    rf_return      numeric
)
LANGUAGE sql STABLE PARALLEL SAFE
AS $$
    WITH sessions AS (
        SELECT c.trade_date,
               lag(c.trade_date)    OVER (ORDER BY c.trade_date) AS prev_session,
               lag(c.trade_date, 2) OVER (ORDER BY c.trade_date) AS prev_session_2
          FROM ref.trading_calendar c
         WHERE c.exchange_code = 'NYSE' AND c.is_open
           -- Far enough back for the two sessions before p_start.
           AND c.trade_date BETWEEN p_start - 14 AND p_end
    )
    SELECT s.trade_date,
           r.series_code,
           r.value                                   AS rate_pct,
           r.obs_date                                AS rate_obs_date,
           r.vintage_date,
           r.vintage_source,
           r.obs_date < s.prev_session_2             AS rate_carried,
           (s.trade_date - s.prev_session)           AS days,
           -- A 91-day bill at bank discount d: P = 1 - d/100 * 91/360, and the
           -- return over n calendar days is (1/P)^(n/91) - 1.
           power(1 / (1 - r.value / 100 * 91 / 360),
                 (s.trade_date - s.prev_session)::numeric / 91) - 1 AS rf_return
      FROM sessions s
      LEFT JOIN LATERAL (
            -- The latest observation already published when the session opened,
            -- at its latest vintage that was: nothing dated or published on or
            -- after trade_date.
            SELECT v.series_code, v.obs_date, v.value, v.vintage_date,
                   v.vintage_source
              FROM mart.v_treasury_rate_vintage v
             WHERE v.is_risk_free
               AND v.vintage_date < s.trade_date
             ORDER BY v.obs_date DESC, v.vintage_date DESC
             LIMIT 1) r ON TRUE
     WHERE s.trade_date BETWEEN p_start AND p_end
     ORDER BY s.trade_date
$$;

COMMENT ON FUNCTION mart.fn_risk_free(date, date) IS
    'The risk-free rate and return per NYSE session. The rate is the latest '
    'observation of the risk-free series published before the session (vintage_date '
    '< trade_date); the return is (1/P)^(days/91) - 1 with P = 1 - rate/100*91/360 '
    'and days the calendar days from the previous session. rate_carried marks a '
    'rate observed more than two sessions back. NULL rate and return where no rate '
    'had been published; days is NULL on the calendar''s first session.';

GRANT SELECT ON mart.v_treasury_rate_vintage, mart.v_treasury_rate,
                mart.v_treasury_rate_state
    TO fafnir_read, fafnir_app, fafnir_ops;
REVOKE ALL ON FUNCTION mart.fn_treasury_rate_as_of(date) FROM PUBLIC;
REVOKE ALL ON FUNCTION mart.fn_risk_free(date, date) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mart.fn_treasury_rate_as_of(date)
    TO fafnir_read, fafnir_app, fafnir_ops;
GRANT EXECUTE ON FUNCTION mart.fn_risk_free(date, date)
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
