-- 0073_security_cik_change.down.sql
-- Reverse of 0073: drop ops.security_cik_change.
--
-- The CIKs it recorded stay on core.security as set; what is lost is the record of
-- who set them and why, and the hold, so the next FMP security-master load may
-- write the vendor's CIK over them again.

BEGIN;

DROP TABLE IF EXISTS ops.security_cik_change;

COMMIT;
