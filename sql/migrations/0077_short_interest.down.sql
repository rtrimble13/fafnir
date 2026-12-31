-- 0077_short_interest.down.sql
-- Reverse of 0077: drops the short interest archive and its reads.
--
-- Refuses while the archive holds a file. FINRA keeps a limited history online, so a
-- dropped file may not be there to download again. To roll back a database that holds
-- some, take a logical dump first (scripts/backup_dump.sh), then, as the database
-- owner, empty the tables:
--
--   psql -c "TRUNCATE landing.short_interest, landing.short_interest_file"

BEGIN;

DO $$
DECLARE
    n_files bigint;
BEGIN
    IF to_regclass('landing.short_interest_file') IS NULL THEN
        RETURN;
    END IF;
    SELECT count(*) INTO n_files FROM landing.short_interest_file;
    IF n_files > 0 THEN
        RAISE EXCEPTION
            'cannot roll back 0077: the archive holds % short interest file(s), which '
            'FINRA may no longer serve. Take a dump, then empty it by hand (see this '
            'file''s header).', n_files;
    END IF;
END
$$;

DROP FUNCTION IF EXISTS mart.fn_short_interest_as_of(date);
DROP VIEW IF EXISTS mart.v_short_interest;
DROP VIEW IF EXISTS mart.v_short_interest_versions;
DROP VIEW IF EXISTS mart.v_short_interest_file;
DROP FUNCTION IF EXISTS mart.fn_short_interest_schedule(date, date);
DROP INDEX IF EXISTS core.ix_symbol_xref_share_class;
DROP TABLE IF EXISTS landing.short_interest;
DROP TABLE IF EXISTS landing.short_interest_file;

DELETE FROM ops.load_watermark WHERE source = 'finra' AND endpoint = 'short-interest';

COMMIT;
