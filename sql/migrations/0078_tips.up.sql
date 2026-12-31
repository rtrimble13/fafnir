-- 0078_tips.up.sql
-- Treasury inflation-protected securities (ADR 0046; Operation Longevity LP-5).
--
-- The warehouse held CPI and the Treasury curve and no TIPS. A ladder of TIPS held
-- to maturity needs each issue's terms, the reference CPI its principal follows,
-- and a price. All are facts Treasury publishes, stored as published:
--
--   core.tips_security       One row per CUSIP: coupon, dated date, maturity and the
--                            reference CPI on the dated date, which every index
--                            ratio of the issue divides by. Written once; a source
--                            that later says otherwise is flagged, not obeyed.
--   core.tips_auction        One row per CUSIP and issue date: the first auction and
--                            every reopening, with its result.
--   core.tips_reference_cpi  One row per calendar day: the reference CPI in force,
--                            and the day Treasury published it. Stored rather than
--                            derived from CPI-U: for December 2025 and January 2026
--                            Treasury used a substitute for the October 2025 CPI,
--                            which was never published.
--   core.tips_price          One row per CUSIP and day: Treasury's (FedInvest) buy,
--                            sell and end-of-day price, per 100 of par, clean and
--                            before inflation adjustment. Only the days whose file a
--                            person saved and loaded.
--   core.tips_real_curve     One row per day and version: the parameters of the
--                            Federal Reserve Board's fitted real yield curve.
--   core.tips_price_estimate One row per CUSIP, day and version: a price INFERRED from
--                            that curve, for every issue every business day. Kept
--                            apart from core.tips_price so that neither can be taken
--                            for the other.
--
-- Two things are derived and not stored: the index ratio (mart.fn_tips_index_ratio,
-- Treasury's own cut and rounding) and the real yield (duk.tips_math).
--
-- Point in time: an issue is known from its first auction's day (first_known_on), a
-- reopening from its auction's, a reference CPI from published_on, a price from the
-- day it is for, a curve or an estimate from known_on (a later version is a new row).
-- The reads filter on these.
--
-- Privileges: the core tables take 0001's and 0021's default privileges. The mart
-- views have definer rights and no security_invoker, as 0050's.

BEGIN;

CREATE TABLE core.tips_security (
    cusip                TEXT PRIMARY KEY,
    security_type        TEXT NOT NULL,
    original_term        TEXT NOT NULL,
    coupon_pct           NUMERIC NOT NULL,
    dated_date           DATE NOT NULL,
    original_issue_date  DATE NOT NULL,
    maturity_date        DATE NOT NULL,
    ref_cpi_dated_date   NUMERIC NOT NULL,
    first_known_on       DATE NOT NULL,
    source               TEXT NOT NULL,
    ingestion_run_id     BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_tips_security_cusip CHECK (cusip ~ '^[0-9A-Z]{9}$'),
    CONSTRAINT ck_tips_security_type CHECK (security_type IN ('Note', 'Bond')),
    CONSTRAINT ck_tips_security_coupon CHECK (coupon_pct >= 0),
    CONSTRAINT ck_tips_security_ref_cpi CHECK (ref_cpi_dated_date > 0),
    CONSTRAINT ck_tips_security_dates
        CHECK (dated_date <= original_issue_date AND original_issue_date < maturity_date)
);

COMMENT ON TABLE core.tips_security IS
    'Treasury inflation-protected securities. Grain: cusip. Every issue since the '
    'first (1997), matured ones included. Written once from the first auction''s '
    'record (ADR 0046).';
COMMENT ON COLUMN core.tips_security.security_type IS 'Note or Bond, as Treasury files it.';
COMMENT ON COLUMN core.tips_security.original_term IS 'The term when first issued: 5-Year, 10-Year, 30-Year.';
COMMENT ON COLUMN core.tips_security.coupon_pct IS
    'The real coupon, percent a year, paid semi-annually on inflation-adjusted principal.';
COMMENT ON COLUMN core.tips_security.dated_date IS
    'The original dated date: interest and indexation run from it. A reopening''s own '
    'dated date (the last coupon before it) is not this one.';
COMMENT ON COLUMN core.tips_security.original_issue_date IS 'The day the first auction settled.';
COMMENT ON COLUMN core.tips_security.ref_cpi_dated_date IS
    'The reference CPI on the original dated date, as published: the divisor of every '
    'index ratio of the issue.';
COMMENT ON COLUMN core.tips_security.first_known_on IS
    'The day of the first auction, when the coupon was set: a read as of an earlier '
    'date does not return the issue.';
COMMENT ON COLUMN core.tips_security.source IS 'Who supplied the row: fiscaldata.';

CREATE TABLE core.tips_auction (
    cusip             TEXT NOT NULL REFERENCES core.tips_security (cusip),
    issue_date        DATE NOT NULL,
    announced_on      DATE NOT NULL,
    auction_date      DATE NOT NULL,
    is_reopening      BOOLEAN NOT NULL,
    high_yield_pct    NUMERIC NOT NULL,
    adjusted_price    NUMERIC NOT NULL,
    index_ratio       NUMERIC NOT NULL,
    par_awarded       NUMERIC NOT NULL,
    source            TEXT NOT NULL,
    ingestion_run_id  BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (cusip, issue_date),
    CONSTRAINT ck_tips_auction_dates
        CHECK (announced_on <= auction_date AND auction_date <= issue_date),
    CONSTRAINT ck_tips_auction_amounts
        CHECK (adjusted_price > 0 AND index_ratio > 0 AND par_awarded > 0)
);

CREATE UNIQUE INDEX ux_tips_auction_original
    ON core.tips_auction (cusip) WHERE NOT is_reopening;

COMMENT ON TABLE core.tips_auction IS
    'Each auction of a TIPS. Grain: (cusip, issue_date). Exactly one row per issue is '
    'the original auction; the rest are reopenings.';
COMMENT ON COLUMN core.tips_auction.issue_date IS 'The day the auction settled: a reopening''s own issue date.';
COMMENT ON COLUMN core.tips_auction.high_yield_pct IS 'The real yield the auction stopped at, percent a year.';
COMMENT ON COLUMN core.tips_auction.adjusted_price IS
    'The price paid per 100 of par, clean, after inflation adjustment.';
COMMENT ON COLUMN core.tips_auction.index_ratio IS 'Treasury''s index ratio on issue_date.';
COMMENT ON COLUMN core.tips_auction.par_awarded IS 'Par awarded in all, US dollars.';

CREATE TABLE core.tips_reference_cpi (
    index_date        DATE PRIMARY KEY,
    ref_cpi           NUMERIC NOT NULL,
    published_on      DATE NOT NULL,
    source_file       TEXT NOT NULL,
    source            TEXT NOT NULL,
    ingestion_run_id  BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_tips_reference_cpi_value CHECK (ref_cpi > 0)
);

COMMENT ON TABLE core.tips_reference_cpi IS
    'The daily reference CPI of 31 CFR 356, Appendix B, as Treasury published it. '
    'Grain: index_date. From 2008-05-01, where Treasury''s feed starts, to the end of '
    'the month after the last CPI release.';
COMMENT ON COLUMN core.tips_reference_cpi.ref_cpi IS
    'Five decimals, on the 1982-84=100 base, from CPI-U not seasonally adjusted, as '
    'first published, three and two months before.';
COMMENT ON COLUMN core.tips_reference_cpi.published_on IS
    'The day Treasury published it, from the name of its file: the day of the CPI release.';
COMMENT ON COLUMN core.tips_reference_cpi.source_file IS 'Treasury''s file: CPI_YYYYMMDD.xml.';

CREATE TABLE core.tips_price (
    cusip             TEXT NOT NULL REFERENCES core.tips_security (cusip),
    price_date        DATE NOT NULL,
    buy               NUMERIC,
    sell              NUMERIC,
    end_of_day        NUMERIC,
    source            TEXT NOT NULL,
    source_sha256     TEXT NOT NULL,
    ingestion_run_id  BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (cusip, price_date),
    CONSTRAINT ck_tips_price_some
        CHECK (buy IS NOT NULL OR sell IS NOT NULL OR end_of_day IS NOT NULL),
    CONSTRAINT ck_tips_price_positive
        CHECK (coalesce(buy, 1) > 0 AND coalesce(sell, 1) > 0
               AND coalesce(end_of_day, 1) > 0)
);

CREATE INDEX ix_tips_price_date ON core.tips_price (price_date);

COMMENT ON TABLE core.tips_price IS
    'Treasury''s daily prices of TIPS (FedInvest). Grain: (cusip, price_date). Only '
    'the days whose file was loaded: a missing day is a file not loaded, not a closed '
    'market.';
COMMENT ON COLUMN core.tips_price.buy IS
    'What a government account pays to buy, per 100 of par, clean, before inflation '
    'adjustment. NULL where Treasury posts 0: it does not sell an issue that matures soon.';
COMMENT ON COLUMN core.tips_price.sell IS 'What a government account is paid when it sells, on the same terms.';
COMMENT ON COLUMN core.tips_price.end_of_day IS
    'The closing price, on the same terms. NULL in a file saved before Treasury posted it.';
COMMENT ON COLUMN core.tips_price.source_sha256 IS 'SHA-256 of the file the row came from.';

CREATE TABLE core.tips_real_curve (
    curve_date        DATE NOT NULL,
    known_on          DATE NOT NULL,
    known_on_source   TEXT NOT NULL,
    beta0             NUMERIC NOT NULL,
    beta1             NUMERIC NOT NULL,
    beta2             NUMERIC NOT NULL,
    beta3             NUMERIC,
    tau1              NUMERIC NOT NULL,
    tau2              NUMERIC,
    source            TEXT NOT NULL,
    ingestion_run_id  BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (curve_date, known_on),
    CONSTRAINT ck_tips_real_curve_known
        CHECK (known_on >= curve_date AND known_on_source IN ('observed', 'estimated')),
    CONSTRAINT ck_tips_real_curve_whole
        CHECK (tau1 > 0 AND coalesce(tau2, 1) > 0 AND (beta3 IS NULL) = (tau2 IS NULL))
);

COMMENT ON TABLE core.tips_real_curve IS
    'The Federal Reserve Board''s fitted TIPS yield curve (Gurkaynak, Sack and Wright), '
    'as its parameters. Grain: (curve_date, known_on); the latest known_on is the '
    'current fit. From 1999-01-04; an input to core.tips_price_estimate.';
COMMENT ON COLUMN core.tips_real_curve.known_on IS
    'The day fafnir first held this version, or for the first load the Tuesday the '
    'Fed''s schedule would have posted it (known_on_source).';
COMMENT ON COLUMN core.tips_real_curve.known_on_source IS
    'observed: the night it was loaded. estimated: from the Fed''s weekly schedule.';

CREATE TABLE core.tips_price_estimate (
    cusip             TEXT NOT NULL REFERENCES core.tips_security (cusip),
    price_date        DATE NOT NULL,
    known_on          DATE NOT NULL,
    known_on_source   TEXT NOT NULL,
    price             NUMERIC NOT NULL,
    method            TEXT NOT NULL,
    curve_date        DATE NOT NULL,
    ingestion_run_id  BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    loaded_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (cusip, price_date, known_on),
    CONSTRAINT ck_tips_price_estimate_price CHECK (price > 0),
    CONSTRAINT ck_tips_price_estimate_known
        CHECK (known_on >= price_date AND known_on_source IN ('observed', 'estimated')),
    CONSTRAINT ck_tips_price_estimate_method
        CHECK ((method = 'curve' AND curve_date = price_date)
               OR (method = 'curve_shifted' AND curve_date < price_date))
);

CREATE INDEX ix_tips_price_estimate_date ON core.tips_price_estimate (price_date);

COMMENT ON TABLE core.tips_price_estimate IS
    'A price INFERRED for each outstanding TIPS on each business day from the Federal '
    'Reserve Board''s fitted real yield curve: not a quote, and not evidence of whether '
    'an issue is rich or cheap. Grain: (cusip, price_date, known_on); the latest '
    'known_on is the current estimate (ADR 0046).';
COMMENT ON COLUMN core.tips_price_estimate.price IS
    'Per 100 of par, clean, before inflation adjustment, as core.tips_price''s.';
COMMENT ON COLUMN core.tips_price_estimate.known_on IS
    'The day this estimate could first be read: a later version is a new row.';
COMMENT ON COLUMN core.tips_price_estimate.known_on_source IS
    'observed: the night it was computed. estimated: for the first load, the day the '
    'Fed''s weekly schedule would have posted its curve.';
COMMENT ON COLUMN core.tips_price_estimate.method IS
    'curve: the Fed''s curve for the day. curve_shifted: the last curve posted, moved '
    'by Treasury''s daily real yields since (DFII5, 7, 10, 20, 30).';
COMMENT ON COLUMN core.tips_price_estimate.curve_date IS 'The day of the curve used.';

-- ---------------------------------------------------------------------------
-- The mart read seam (ADR 0009)
-- ---------------------------------------------------------------------------
CREATE FUNCTION mart.fn_tips_index_ratio(p_ref_cpi numeric, p_ref_cpi_dated_date numeric)
RETURNS numeric
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
    SELECT round(trunc(p_ref_cpi / p_ref_cpi_dated_date, 6), 5)
$$;

COMMENT ON FUNCTION mart.fn_tips_index_ratio(numeric, numeric) IS
    'Treasury''s index ratio: the reference CPI on a date over that on the issue''s '
    'dated date, cut to six decimals and rounded to five (31 CFR 356, Appendix B).';

CREATE VIEW mart.v_tips_security AS
SELECT cusip, security_type, original_term, coupon_pct, dated_date,
       original_issue_date, maturity_date, ref_cpi_dated_date, first_known_on
  FROM core.tips_security;

CREATE VIEW mart.v_tips_auction AS
SELECT cusip, issue_date, announced_on, auction_date, is_reopening, high_yield_pct,
       adjusted_price, index_ratio, par_awarded
  FROM core.tips_auction;

CREATE VIEW mart.v_tips_reference_cpi AS
SELECT index_date, ref_cpi, published_on, source_file
  FROM core.tips_reference_cpi;

CREATE VIEW mart.v_tips_price AS
SELECT cusip, price_date, buy, sell, end_of_day, source, source_sha256
  FROM core.tips_price;

CREATE VIEW mart.v_tips_price_estimate AS
SELECT cusip, price_date, known_on, known_on_source, price, method, curve_date
  FROM core.tips_price_estimate;

CREATE VIEW mart.v_tips_state AS
SELECT 'core.tips_security'::text AS relation, count(*) AS row_count,
       max(ingestion_run_id) AS max_ingestion_run_id, max(loaded_at) AS latest_loaded_at
  FROM core.tips_security
UNION ALL
SELECT 'core.tips_auction', count(*), max(ingestion_run_id), max(loaded_at)
  FROM core.tips_auction
UNION ALL
SELECT 'core.tips_reference_cpi', count(*), max(ingestion_run_id), max(loaded_at)
  FROM core.tips_reference_cpi
UNION ALL
SELECT 'core.tips_price', count(*), max(ingestion_run_id), max(loaded_at)
  FROM core.tips_price
UNION ALL
SELECT 'core.tips_price_estimate', count(*), max(ingestion_run_id), max(loaded_at)
  FROM core.tips_price_estimate;

COMMENT ON VIEW mart.v_tips_security IS 'Each TIPS issue''s terms. Grain: cusip.';
COMMENT ON VIEW mart.v_tips_auction IS 'Each auction of a TIPS. Grain: (cusip, issue_date).';
COMMENT ON VIEW mart.v_tips_reference_cpi IS
    'The daily reference CPI as Treasury published it. Grain: index_date.';
COMMENT ON VIEW mart.v_tips_price IS
    'Treasury''s daily TIPS prices, clean, before inflation adjustment. Grain: '
    '(cusip, price_date).';
COMMENT ON VIEW mart.v_tips_price_estimate IS
    'Prices INFERRED from the Fed''s fitted real yield curve, every version. Grain: '
    '(cusip, price_date, known_on). Not quotes.';
COMMENT ON VIEW mart.v_tips_state IS
    'Per TIPS table: its rows, highest ingestion run and latest load, for a read''s '
    'lineage block (ADR 0025).';

GRANT SELECT ON mart.v_tips_security, mart.v_tips_auction, mart.v_tips_reference_cpi,
                mart.v_tips_price, mart.v_tips_price_estimate, mart.v_tips_state
    TO fafnir_read, fafnir_app, fafnir_ops;
REVOKE ALL ON FUNCTION mart.fn_tips_index_ratio(numeric, numeric) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mart.fn_tips_index_ratio(numeric, numeric)
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
