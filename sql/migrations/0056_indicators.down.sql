-- 0056_indicators.down.sql
-- Reverse of 0056: drops the indicator registry and its storage.
--
-- Refuses while the registry holds anything: an event, a landed document or a
-- vintage. Dropping them would delete the indicators' whole revision history and
-- the record of every registry change, which nothing can bring back but a dump
-- (ADR 0031: this is why series rows are not in migrations). To roll back a
-- database that holds indicator data, take a logical dump first
-- (scripts/backup_dump.sh), then, as the database owner, empty the tables:
--
--   psql -c "TRUNCATE core.indicator_vintage, landing.economic_payload,
--            core.indicator_release_date, core.indicator_classification,
--            core.indicator_lifecycle, core.indicator_event, core.indicator_series,
--            core.indicator_release, core.nber_turn_announcement"
--
-- The Treasury tables of 0050 are not touched, here or in the up migration.

BEGIN;

DO $$
DECLARE
    n_events   bigint;
    n_landing  bigint;
    n_vintages bigint;
BEGIN
    IF to_regclass('core.indicator_event') IS NULL THEN
        RETURN;
    END IF;
    SELECT count(*) INTO n_events FROM core.indicator_event;
    SELECT count(*) INTO n_landing FROM landing.economic_payload;
    SELECT count(*) INTO n_vintages FROM core.indicator_vintage;
    IF n_events + n_landing + n_vintages > 0 THEN
        RAISE EXCEPTION
            'cannot roll back 0056: the indicator tables hold % event(s), % landed '
            'document(s) and % vintage(s). Take a dump, then empty them by hand (see '
            'this file''s header).', n_events, n_landing, n_vintages;
    END IF;
END
$$;

DROP FUNCTION IF EXISTS core.fn_indicator_purge(text, text, text, text);
DROP TABLE IF EXISTS core.nber_turn_announcement;
DROP TABLE IF EXISTS core.indicator_vintage;
DROP TABLE IF EXISTS core.indicator_release_date;
DROP TABLE IF EXISTS landing.economic_payload;
DROP TABLE IF EXISTS core.indicator_classification;
DROP TABLE IF EXISTS core.indicator_lifecycle;
DROP TABLE IF EXISTS core.indicator_event;
DROP TABLE IF EXISTS core.indicator_series;
DROP TABLE IF EXISTS core.indicator_release;
DROP FUNCTION IF EXISTS core.tg_indicator_classification_in_order();
DROP FUNCTION IF EXISTS core.tg_indicator_lifecycle_in_order();
DROP FUNCTION IF EXISTS core.tg_indicator_append_only();
DROP FUNCTION IF EXISTS core.tg_indicator_event_immutable();
DROP FUNCTION IF EXISTS core.tg_indicator_series_guard();

COMMIT;
