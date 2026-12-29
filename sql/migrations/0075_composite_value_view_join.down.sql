-- 0075_composite_value_view_join.down.sql
-- Reverse of 0075: the view as 0062 defined it. Same rows, slower.

BEGIN;

CREATE OR REPLACE VIEW mart.v_indicator_composite_value AS
SELECT v.vintage_id, s.code, v.obs_date, v.period_end, v.realtime_start,
       v.available_on, v.value_text, v.value, v.derivation_version,
       x.members_present, x.members_total, x.null_reason, x.computation_id
  FROM core.indicator_composite_value x
  JOIN core.indicator_vintage v USING (vintage_id)
  JOIN core.indicator_series s ON s.indicator_id = x.indicator_id;

GRANT SELECT ON mart.v_indicator_composite_value TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
