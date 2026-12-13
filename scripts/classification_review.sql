-- classification_review.sql -- the M0b review: the report the owner signs off before
-- the factor backfill (doc/plans/factor-platform-roadmap.md, "Review (the gate before
-- M9)"; ADR 0028).
--
-- From the loaded history (core.security_classification_history), the headers it was
-- built from (landing.edgar_filing_header) and the published map (ref.industry_map):
--
--   0. what is loaded, and whether the 3.35.0 rebuild has run: no interval may rest on
--      a form that was not public on its filing date (UPLOAD, CORRESP, DRS, DRSLTR);
--   1. coverage on each year's last NYSE session: securities in the coverage universe
--      with a `filed` interval, a `carried_back` one, and none, by count and by market
--      cap;
--   2. code changes per year, and the 50 largest by market cap on the change date, for
--      a reading by eye;
--   3. headers with no code, by year and layout, and how many keep a code in the
--      field's text that a rebuild reads (code_of_landed, 3.35.0);
--   4. codes the published map leaves out;
--   5. twenty changes to check by hand against the companies' filings, each with the
--      EDGAR links of the filing that set the new code and of the one before.
--
-- The coverage universe here is fu's (fu ADR 0003) as fafnir can state it in SQL: a
-- security with a raw bar on the session and a positive market cap on it
-- (mart.fn_daily_market_cap, so a balance-sheet count was known), that holds its own
-- statements (mart.v_security_universe.share_class_role = 'own') and is not a fund or
-- an ETF by today's flags. The gate itself is judged on fu's estimation universe,
-- which only fu computes: `fu industries census` (fu 0.13.0) reports the share of
-- ESTU market cap with an interval on every month-end. Section 1 is the wider view.
--
-- Usage, on the host:
--   psql "${FAFNIR_DSN}" -X -f scripts/classification_review.sql
--   psql "${FAFNIR_DSN}" -X -v seed=second -f scripts/classification_review.sql
-- `seed` picks another hand-check sample (default m0b); the sample is otherwise the
-- same on every run over the same history.
--
-- Read-only: SELECTs and temporary tables. Any role that reads core, ref, landing and
-- mart (fafnir_ops, fafnir_read). It computes market cap for every security on 34
-- year-ends and for every changing security over its change's year: allow ten minutes
-- or so. The statement timeout is lifted for this session only.

\set ON_ERROR_STOP on
\set QUIET on
\pset footer off
\if :{?seed}
\else
\set seed m0b
\endif
SET statement_timeout = 0;

\echo '== 0. what is loaded'
SELECT count(*) AS intervals,
       count(DISTINCT security_id) AS securities,
       count(*) FILTER (WHERE knowledge_source = 'filed') AS filed,
       count(*) FILTER (WHERE knowledge_source = 'carried_back') AS carried_back,
       min(valid_from) AS first_from,
       max(valid_from) AS last_from,
       max(loaded_at) AS last_loaded
  FROM core.security_classification_history
 WHERE scheme = 'sic';

SELECT count(*) AS headers_landed,
       count(*) FILTER (WHERE sic_code IS NULL) AS without_code,
       min(filing_date) AS first_filed,
       max(filing_date) AS last_filed
  FROM landing.edgar_filing_header;

SELECT map_version, provenance, codes, source_file, loaded_at
  FROM ref.industry_map_version
 ORDER BY loaded_at;

-- The landed header behind each interval's filing. An accession can be landed under
-- more than one CIK (a filing with several filers): one is kept, the lowest.
CREATE TEMP TABLE review_ref AS
SELECT DISTINCT ON (f.accession_no) f.accession_no, f.cik, f.form_type
  FROM landing.edgar_filing_header f
 WHERE f.accession_no IN (SELECT source_ref FROM core.security_classification_history
                           WHERE scheme = 'sic' AND source_ref IS NOT NULL)
 ORDER BY f.accession_no, f.cik;
CREATE UNIQUE INDEX ON review_ref (accession_no);
ANALYZE review_ref;

\echo ''
\echo '-- intervals resting on a form not public on its filing date (0 once the 3.35.0 rebuild has run)'
SELECT f.form_type, count(*) AS intervals, count(DISTINCT h.security_id) AS securities
  FROM core.security_classification_history h
  JOIN review_ref f ON f.accession_no = h.source_ref
 WHERE h.scheme = 'sic'
   AND upper(btrim(f.form_type)) ~ '^(UPLOAD|CORRESP|DRS(/A)?|DRSLTR)$'
 GROUP BY f.form_type
 ORDER BY intervals DESC;

-- The published map the sections name industries by: the latest one loaded.
CREATE TEMP TABLE review_map AS
SELECT m.code, m.ff49_code, m.ff49_name
  FROM ref.industry_map m
 WHERE m.scheme = 'sic'
   AND m.map_version = (SELECT map_version FROM ref.industry_map_version
                         WHERE provenance = 'published'
                         ORDER BY loaded_at DESC, map_version DESC LIMIT 1);

-- Securities that can be in the coverage universe, by today's attributes.
CREATE TEMP TABLE review_own AS
SELECT u.security_id
  FROM mart.v_security_universe u
 WHERE u.share_class_role = 'own'
   AND NOT coalesce(u.is_etf_current, false)
   AND NOT coalesce(u.is_fund_current, false);
CREATE UNIQUE INDEX ON review_own (security_id);
ANALYZE review_own;

\echo ''
\echo '== 1. coverage on each year''s last NYSE session (market cap in USD billions)'
CREATE TEMP TABLE review_year_end AS
SELECT extract(year FROM c.trade_date)::int AS year, max(c.trade_date) AS session
  FROM ref.trading_calendar c
 WHERE c.exchange_code = 'NYSE' AND c.is_open
   AND c.trade_date >= DATE '1993-01-01'
   AND c.trade_date <= CURRENT_DATE
 GROUP BY 1;

CREATE TEMP TABLE review_cover AS
SELECT y.year, y.session, mc.security_id, mc.market_cap,
       h.knowledge_source
  FROM review_year_end y
 CROSS JOIN LATERAL mart.fn_daily_market_cap(
        ARRAY(SELECT p.security_id FROM core.daily_price p
               JOIN review_own o ON o.security_id = p.security_id
              WHERE p.trade_date = y.session),
        y.session, y.session) mc
  LEFT JOIN core.security_classification_history h
    ON h.security_id = mc.security_id AND h.scheme = 'sic'
   AND h.valid_from <= y.session
   AND (h.valid_to IS NULL OR h.valid_to >= y.session)
 WHERE mc.market_cap > 0;

SELECT year, session,
       count(*) AS securities,
       count(*) FILTER (WHERE knowledge_source = 'filed') AS filed,
       count(*) FILTER (WHERE knowledge_source = 'carried_back') AS carried_back,
       count(*) FILTER (WHERE knowledge_source IS NULL) AS none,
       round(100.0 * count(knowledge_source) / count(*), 1) AS pct_classified,
       round(sum(market_cap) / 1e9, 0) AS cap_bn,
       round(100.0 * sum(market_cap) FILTER (WHERE knowledge_source = 'filed')
             / sum(market_cap), 2) AS pct_cap_filed,
       round(100.0 * sum(market_cap) FILTER (WHERE knowledge_source = 'carried_back')
             / sum(market_cap), 2) AS pct_cap_carried_back,
       round(100.0 * coalesce(sum(market_cap) FILTER (WHERE knowledge_source IS NULL), 0)
             / sum(market_cap), 2) AS pct_cap_none
  FROM review_cover
 GROUP BY year, session
 ORDER BY year;

\echo ''
\echo '-- the 15 largest securities with no interval on the latest year-end'
SELECT r.security_id, s.primary_symbol AS symbol, s.company_name, s.cik,
       round(r.market_cap / 1e9, 1) AS cap_bn
  FROM review_cover r
  JOIN core.security s ON s.security_id = r.security_id
 WHERE r.knowledge_source IS NULL
   AND r.year = (SELECT max(year) FROM review_cover)
 ORDER BY r.market_cap DESC
 LIMIT 15;

\echo ''
\echo '== 2. code changes per year'
-- A change: an interval that follows another of the same security with another code.
CREATE TEMP TABLE review_change AS
SELECT h.security_id, h.valid_from AS changed_on, h.code AS new_code,
       h.source_ref AS new_ref, p.code AS old_code, p.source_ref AS old_ref,
       p.valid_from AS old_from
  FROM core.security_classification_history h
  JOIN LATERAL (
        SELECT q.code, q.source_ref, q.valid_from
          FROM core.security_classification_history q
         WHERE q.security_id = h.security_id AND q.scheme = h.scheme
           AND q.valid_from < h.valid_from
         ORDER BY q.valid_from DESC
         LIMIT 1) p ON TRUE
 WHERE h.scheme = 'sic' AND p.code <> h.code;

SELECT extract(year FROM changed_on)::int AS year,
       count(*) AS changes,
       count(DISTINCT security_id) AS securities,
       count(*) FILTER (WHERE left(old_code, 2) <> left(new_code, 2)) AS across_2_digit,
       count(*) FILTER (WHERE om.ff49_code IS DISTINCT FROM nm.ff49_code) AS across_ff49
  FROM review_change c
  LEFT JOIN review_map om ON om.code = c.old_code
  LEFT JOIN review_map nm ON nm.code = c.new_code
 GROUP BY 1
 ORDER BY 1;

-- Market cap on each change date: the last bar on or before it, within ten days. One
-- read per year over that year's changing securities.
CREATE TEMP TABLE review_change_cap AS
WITH years AS (
    SELECT extract(year FROM changed_on)::int AS year,
           array_agg(DISTINCT security_id) AS ids,
           min(changed_on) - 10 AS lo, max(changed_on) AS hi
      FROM review_change
     GROUP BY 1
),
caps AS (
    SELECT mc.security_id, mc.trade_date, mc.market_cap
      FROM years y
     CROSS JOIN LATERAL mart.fn_daily_market_cap(y.ids, y.lo, y.hi) mc
     WHERE mc.market_cap > 0
)
SELECT DISTINCT ON (c.security_id, c.changed_on)
       c.security_id, c.changed_on, k.trade_date AS cap_date, k.market_cap
  FROM review_change c
  JOIN caps k
    ON k.security_id = c.security_id
   AND k.trade_date <= c.changed_on AND k.trade_date >= c.changed_on - 10
 ORDER BY c.security_id, c.changed_on, k.trade_date DESC;
CREATE INDEX ON review_change_cap (security_id, changed_on);

\echo ''
\echo '-- the 50 largest changes by market cap on the change date (USD billions)'
SELECT c.changed_on, s.primary_symbol AS symbol, left(s.company_name, 32) AS company,
       c.old_code || ' ' || coalesce(om.ff49_name, '?') AS old,
       c.new_code || ' ' || coalesce(nm.ff49_name, '?') AS new,
       round(k.market_cap / 1e9, 1) AS cap_bn,
       f.form_type AS form, c.new_ref AS filing
  FROM review_change c
  JOIN review_change_cap k USING (security_id, changed_on)
  JOIN core.security s ON s.security_id = c.security_id
  LEFT JOIN review_map om ON om.code = c.old_code
  LEFT JOIN review_map nm ON nm.code = c.new_code
  LEFT JOIN review_ref f ON f.accession_no = c.new_ref
 ORDER BY k.market_cap DESC, c.security_id
 LIMIT 50;

\echo ''
\echo '== 3. headers with no code, by year and layout'
SELECT extract(year FROM filing_date)::int AS year, header_layout,
       count(*) AS headers,
       count(*) FILTER (WHERE sic_description ~ '\[\s*[0-9]{4}') AS code_in_text
  FROM landing.edgar_filing_header
 WHERE sic_code IS NULL
 GROUP BY 1, 2
 ORDER BY 1, 2;

\echo ''
\echo '== 4. codes the published map leaves out'
SELECT h.code, count(*) AS intervals, count(DISTINCT h.security_id) AS securities,
       string_agg(DISTINCT s.primary_symbol, ' ' ORDER BY s.primary_symbol)
           FILTER (WHERE s.primary_symbol IS NOT NULL) AS symbols
  FROM core.security_classification_history h
  JOIN core.security s ON s.security_id = h.security_id
 WHERE h.scheme = 'sic'
   AND NOT EXISTS (SELECT 1 FROM review_map m WHERE m.code = h.code)
 GROUP BY h.code
 ORDER BY intervals DESC;

\echo ''
\echo '== 5. twenty changes to check by hand, seed' :seed
-- Among changes of securities worth USD 300 million or more on the date: a
-- deterministic sample, the same for a seed on the same history. Each line's two links
-- are the filing that set the new code and the one that set the old.
SELECT c.changed_on, s.primary_symbol AS symbol, left(s.company_name, 32) AS company,
       c.old_code || ' -> ' || c.new_code AS codes,
       coalesce(om.ff49_name, '?') || ' -> ' || coalesce(nm.ff49_name, '?') AS ff49,
       round(k.market_cap / 1e9, 2) AS cap_bn,
       f.form_type AS form,
       'https://www.sec.gov/Archives/edgar/data/' || ltrim(f.cik, '0') || '/'
           || replace(c.new_ref, '-', '') || '/' || c.new_ref || '-index.htm' AS new_filing,
       'https://www.sec.gov/Archives/edgar/data/' || ltrim(g.cik, '0') || '/'
           || replace(c.old_ref, '-', '') || '/' || c.old_ref || '-index.htm' AS old_filing
  FROM review_change c
  JOIN review_change_cap k USING (security_id, changed_on)
  JOIN core.security s ON s.security_id = c.security_id
  LEFT JOIN review_map om ON om.code = c.old_code
  LEFT JOIN review_map nm ON nm.code = c.new_code
  LEFT JOIN review_ref f ON f.accession_no = c.new_ref
  LEFT JOIN review_ref g ON g.accession_no = c.old_ref
 WHERE k.market_cap >= 3e8
 ORDER BY md5(:'seed' || ':' || c.security_id || ':' || c.changed_on)
 LIMIT 20;
