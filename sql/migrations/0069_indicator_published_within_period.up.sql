-- 0069_indicator_published_within_period.up.sql
-- A series the inventory declares published within its own period (ADR 0035,
-- amendment of 2026-12-09, decision 3; amendment of 2026-12-15 on surveys).
--
-- indicator_vintage_chain calls a vintage known before its period ended
-- (available_before_period_end) an error: for most series it can only be a loader
-- or source fault. A survey is the exception: the University of Michigan's
-- sentiment and the Philadelphia Fed's manufacturing survey publish their month
-- before it ends (on the core load, 264 and 139 of ALFRED's vintages, 1 to 16 days
-- before month end). The owner decided on 2026-12-09 that such a series is exempted
-- by a rule declared in the inventory, never by loosening the check. This column is
-- that rule's place in the registry. It writes no row: `fafnir indicators sync`
-- sets it from the reviewed inventory, as every other registry field.

BEGIN;

ALTER TABLE core.indicator_series
    ADD COLUMN published_within_period BOOLEAN NOT NULL DEFAULT false;

COMMENT ON COLUMN core.indicator_series.published_within_period IS
    'The source publishes an observation before its period ends (a survey whose '
    'month closes early), as the reviewed inventory declares it. Then '
    'indicator_vintage_chain accepts a vintage known on or after the observation''s '
    'own date and before its period end, and still flags one known before the '
    'period began. false for every other series (ADR 0035, amendment of 2026-12-15 on surveys).';

COMMIT;
