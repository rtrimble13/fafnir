-- 0064_vendor_security_key_index.down.sql
-- Reverse of 0064: the index goes. Every read gives the same rows without it.

BEGIN;

DROP INDEX IF EXISTS core.ix_vendor_security_key;

COMMIT;
