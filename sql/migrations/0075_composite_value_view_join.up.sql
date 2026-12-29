-- 0075_composite_value_view_join.up.sql
-- Say in mart.v_indicator_composite_value that a stored value's vintage row is the
-- same series', so a read of one month uses ux_indicator_vintage.
--
-- 0062 joined the vintage on vintage_id alone. indicator_id is on both tables, and the
-- view's code comes from the value's, so a filter on code never reached the vintage's
-- indicator_id: one month of one composite read far more than its own rows. An as-of
-- read asks once per month (mart.fn_indicator_composite_value), so one date of
-- EI_COINCIDENT took about a minute and a regime backfill of 2,535 dates about 45
-- hours. With the condition, 60 months took 0.02 s where they took 12 s, with the same
-- rows (production, 2026-12-29).
--
-- No row changes: no stored value's indicator_id differs from its vintage's. The
-- columns are 0062's.

BEGIN;

CREATE OR REPLACE VIEW mart.v_indicator_composite_value AS
SELECT v.vintage_id, s.code, v.obs_date, v.period_end, v.realtime_start,
       v.available_on, v.value_text, v.value, v.derivation_version,
       x.members_present, x.members_total, x.null_reason, x.computation_id
  FROM core.indicator_composite_value x
  JOIN core.indicator_vintage v
    ON v.vintage_id = x.vintage_id
   AND v.indicator_id = x.indicator_id  -- 0075: lets a filter on code use the index
  JOIN core.indicator_series s ON s.indicator_id = x.indicator_id;

GRANT SELECT ON mart.v_indicator_composite_value TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
