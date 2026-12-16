-- 0054_filings_and_attribute_snapshot.up.sql
-- Milestone M4b of the factor platform (ADR 0030): what fu's estimation universe
-- needs to stop judging a security by its attributes as of today.
--
-- 1. mart.v_security_cik: each security's CIK, by the rule the classification
--    loader already applies (ADR 0028 §1; fafnir.db.repository
--    .classification_securities): the CIK of the security's Sharadar row, through
--    its open link or else its latest, wins (ADR 0016: Sharadar is the identity
--    authority); the master's core.security.cik stands in for a security Sharadar
--    does not describe. Ten digits, zero-padded.
-- 2. mart.v_security_filing: every EDGAR filing header landed (migration 0052),
--    once per security its CIK belongs to. duk's panel_filings reads it; fu derives
--    a security's SEC filer status (10-K/10-Q family = domestic filer; 20-F, 40-F,
--    6-K = foreign private issuer) on each date from it (fu ADR 0003, amendment).
-- 3. core.security_attribute_snapshot: the attributes fafnir holds only as of
--    today, recorded nightly when they change, so their history accrues from the
--    first snapshot on. A slowly changing history: one row per security for the
--    first snapshot, then a row only on a day the tuple differs from the
--    security's latest row. Written by `fafnir ingest attribute-snapshot`.
--    mart.v_security_attribute_snapshot exposes it.
--
-- POINT IN TIME. A filing header is dated by EDGAR's index (its filing_date); a
-- snapshot row by the day fafnir recorded it. Neither is ever dated earlier than
-- that, so a reader cutting at a date sees only what was known by it. History
-- before the first snapshot does not exist and is not inferred.

BEGIN;

-- ---------------------------------------------------------------------------
-- mart.v_security_cik
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_security_cik AS
SELECT security_id, coalesce(vendor_cik, master_cik) AS cik,
       CASE WHEN vendor_cik IS NOT NULL THEN 'sharadar' ELSE 'master' END
           AS cik_source,
       (vendor_cik IS NOT NULL AND master_cik IS NOT NULL
        AND vendor_cik <> master_cik) AS cik_conflict
  FROM (
    SELECT s.security_id,
           CASE WHEN btrim(s.cik) ~ '^[0-9]{1,10}$'
                THEN lpad(ltrim(btrim(s.cik), '0'), 10, '0') END AS master_cik,
           (SELECT CASE WHEN btrim(v.cik) ~ '^[0-9]{1,10}$'
                        THEN lpad(ltrim(btrim(v.cik), '0'), 10, '0') END
              FROM core.security_vendor_xref x
              JOIN core.vendor_security v
                ON v.vendor = x.vendor AND v.vendor_key = x.vendor_key
             WHERE x.security_id = s.security_id
               AND x.vendor = 'sharadar'
               AND btrim(v.cik) ~ '^[0-9]{1,10}$'
             ORDER BY (x.valid_to IS NULL) DESC, x.valid_from DESC, v.vendor_table
             LIMIT 1) AS vendor_cik
      FROM core.security s
  ) c
 WHERE coalesce(vendor_cik, master_cik) IS NOT NULL
   AND coalesce(vendor_cik, master_cik) <> '0000000000';

COMMENT ON VIEW mart.v_security_cik IS
    'Each security''s SEC CIK: its Sharadar row''s (open link, else latest) or, '
    'for a security Sharadar does not describe, the master''s. Ten digits, '
    'zero-padded. cik_conflict marks a security whose two sources differ. The rule '
    'of fafnir.db.repository.classification_securities (ADR 0028). Today''s link: '
    'a CIK is an issuer''s for life, so it is not dated. Grain: security_id. '
    'ADR 0030, migration 0054.';
COMMENT ON COLUMN mart.v_security_cik.cik_source IS
    'sharadar: the CIK came from the security''s Sharadar row. master: from '
    'core.security.cik, Sharadar holding none.';

-- ---------------------------------------------------------------------------
-- mart.v_security_filing
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_security_filing AS
SELECT k.security_id, h.cik, h.filing_date, h.form_type, h.accession_no,
       h.ingestion_run_id, h.fetched_at
  FROM landing.edgar_filing_header h
  JOIN mart.v_security_cik k ON k.cik = h.cik;

COMMENT ON VIEW mart.v_security_filing IS
    'Every EDGAR filing header fafnir has landed (migration 0052), once for each '
    'security its CIK belongs to (mart.v_security_cik). form_type is as EDGAR''s '
    'index writes it; filing_date is the index''s date. Not every filing a company '
    'made: the classification loader lands at most one header per CIK and quarter '
    'from the quarterly indexes, preferring a status-bearing form (the 10-K and '
    '10-Q family, 20-F, 40-F, 6-K), and the nightly adds one when the quarter has '
    'none. Grain: (security_id, cik, accession_no). ADR 0030, migration 0054.';

-- ---------------------------------------------------------------------------
-- core.security_attribute_snapshot
-- ---------------------------------------------------------------------------
CREATE TABLE core.security_attribute_snapshot (
    security_id      BIGINT NOT NULL REFERENCES core.security (security_id),
    snapshot_date    DATE NOT NULL,
    exchange_code    TEXT,
    vendor_category  TEXT,
    trading_currency TEXT,
    is_etf           BOOLEAN,
    is_fund          BOOLEAN,
    ingestion_run_id BIGINT REFERENCES ops.ingestion_run (ingestion_run_id),
    recorded_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (security_id, snapshot_date)
);

COMMENT ON TABLE core.security_attribute_snapshot IS
    'The attributes fafnir holds only as of today, recorded as they change (ADR '
    '0030). A security''s first row is its state on the first snapshot; a later '
    'row is written only on a day the five attributes differ from its latest row. '
    'A row holds from its snapshot_date until the security''s next row. Nothing '
    'before the first snapshot is known. The values are exactly '
    'mart.v_security_universe''s *_current columns on that day. Grain: '
    '(security_id, snapshot_date).';
COMMENT ON COLUMN core.security_attribute_snapshot.snapshot_date IS
    'The day the state was recorded: the snapshot run''s date in US Eastern time.';
COMMENT ON COLUMN core.security_attribute_snapshot.exchange_code IS
    'core.security.exchange_code that day (exchange_code_current).';
COMMENT ON COLUMN core.security_attribute_snapshot.vendor_category IS
    'The category of the security''s Sharadar row that day (vendor_category_current).';
COMMENT ON COLUMN core.security_attribute_snapshot.trading_currency IS
    'core.security.currency that day (trading_currency_current).';
COMMENT ON COLUMN core.security_attribute_snapshot.is_etf IS
    'core.security.is_etf that day (is_etf_current).';
COMMENT ON COLUMN core.security_attribute_snapshot.is_fund IS
    'core.security.is_fund that day (is_fund_current).';
COMMENT ON COLUMN core.security_attribute_snapshot.ingestion_run_id IS
    'The snapshot run that recorded the row.';

CREATE INDEX ix_security_attribute_snapshot_date
    ON core.security_attribute_snapshot (snapshot_date);

CREATE VIEW mart.v_security_attribute_snapshot AS
SELECT security_id, snapshot_date, exchange_code, vendor_category,
       trading_currency, is_etf, is_fund, ingestion_run_id, recorded_at
  FROM core.security_attribute_snapshot;

COMMENT ON VIEW mart.v_security_attribute_snapshot IS
    'The read seam over core.security_attribute_snapshot (ADR 0030): each '
    'security''s exchange, vendor category, trading currency and fund and ETF flags '
    'as recorded, a row per change. Grain: (security_id, snapshot_date).';

GRANT SELECT ON mart.v_security_cik, mart.v_security_filing,
                mart.v_security_attribute_snapshot
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
