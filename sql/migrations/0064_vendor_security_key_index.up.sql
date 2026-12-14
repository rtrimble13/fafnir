-- 0064_vendor_security_key_index.up.sql
-- Find a vendor's rows for a key without walking the vendor's whole master
-- (fafnir#428).
--
-- core.vendor_security's grain is (vendor, vendor_table, vendor_key): Sharadar's
-- TICKERS has one row per table a security is in (stocks, funds, fundamentals,
-- insiders), all with one permaticker. Its two indexes are the primary key, in that
-- order, and (vendor, ticker). The readers join it the other way, on (vendor,
-- vendor_key) from core.security_vendor_xref, without naming the table:
--
--   - mart.v_security_universe (0053): each security's Sharadar category and
--     exchange, for duk's panel_universe;
--   - mart.v_security_cik (0054): each security's Sharadar CIK, behind
--     mart.v_security_filing and duk's panel_filings;
--   - the dq checks, the recheck, the vendor reconciliation, the Sharadar price
--     loader and the repository's link reads.
--
-- With vendor_table between the two, the primary key serves `vendor = 'sharadar'`
-- only, so each lookup reads every Sharadar row's index entry (61,530 on the host)
-- and filters on the key: about 1.2 ms a security, measured on 2,000 securities on
-- 2026-12-14. Over the universe view that is about 12 s for fu's monthly read of
-- 10,000 securities, and about 40 s for all 34,694; for the CIK view, every security
-- it is asked about.
--
-- Not unique: one permaticker has a row per table. A few MB on a 61k-row table. Built
-- inside the migration's transaction (CREATE INDEX, not CONCURRENTLY): writes to
-- core.vendor_security (`ingest sharadar-master`) wait the second it takes; reads
-- do not.

BEGIN;

CREATE INDEX IF NOT EXISTS ix_vendor_security_key
    ON core.vendor_security (vendor, vendor_key);

COMMENT ON INDEX core.ix_vendor_security_key IS
    'A vendor''s rows for one key, every table (fafnir#428): the readers join on '
    '(vendor, vendor_key) from core.security_vendor_xref without vendor_table.';

COMMIT;
