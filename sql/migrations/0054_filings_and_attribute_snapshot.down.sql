-- 0054_filings_and_attribute_snapshot.down.sql
-- Drops the filing and CIK views and the attribute snapshot. The snapshot is
-- history that cannot be re-created: every row recorded since the first snapshot
-- goes with it. Dump first.

BEGIN;

DROP VIEW IF EXISTS mart.v_security_attribute_snapshot;
DROP TABLE IF EXISTS core.security_attribute_snapshot;
DROP VIEW IF EXISTS mart.v_security_filing;
DROP VIEW IF EXISTS mart.v_security_cik;

COMMIT;
