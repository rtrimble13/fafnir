-- 0066_panel_dq_flags.up.sql
-- The bulk point-in-time read of data-quality flags on bars (ADR 0042 §1; forecast
-- platform milestone VM-A3, issue A3.3, fafnir#395).
--
-- norn marks a forecast input_dq when its origin or fit window holds a bar with an
-- error-level flag open at the origin, and lists the flag ids. The only read of
-- flags so far is per security and open only (mart.v_security_dq_open, inside
-- company_summary). This adds a read of every flag on a bar in a range, open or
-- since resolved, so that a reader at origin t applies "open as of t" itself:
-- detected_at <= t and (resolved_at IS NULL or resolved_at > t), with no look-ahead.
--
--   ops.dq_flag_bar_date(record_key)
--       The bar a flag's record_key names: its trade_date (gap, outlier, dorq_*) or
--       date (price_*), as a date; NULL for any other key or for text that is not a
--       real calendar date. IMMUTABLE and never raising: it is the expression of
--       the index below, so an error here would abort the insert of a flag.
--
--   ix_dq_flag_bar
--       (bar date, security_id) over the flags on core.daily_price with a security:
--       a read of a range is an index range scan, not a pass over the whole queue
--       (1.56 M rows, 1.95 GB on 2026-10-31). Built in the migration's transaction:
--       it blocks writes to the queue for the seconds it takes, so apply it outside
--       the nightly.
--
--   mart.v_dq_flag_bar
--       One row per flag on a bar: flag_id, security_id, trade_date, check_name,
--       severity, detected_at, resolved_at. A definer-rights view (ADR 0009), the
--       only way a mart reader sees resolved flags. It carries no detail (a raw
--       exception string for adjustment_failed), no record_key beyond the date, and
--       none of the human judgements (resolved_by, resolution_note, accepted_*,
--       judgement_basis): resolved_at alone. A flag "on a bar" is one whose
--       table_name is core.daily_price, whose security_id is set, and whose key
--       names a date. stale (last_date), sparse_coverage, the vendor_* checks and
--       the cohort rows (no security) are not on a bar and are not here.
--
--   mart.fn_dq_flags_panel(start_date, end_date, security_ids, min_severity)
--       The flags on bars in [start_date, end_date], of security_ids (NULL: every
--       security), at min_severity or above (info < warn < error; default error).
--       A price_* flag repeats once per re-detection (the watermark counts them),
--       so one bar can carry several rows of one check: each is its own flag_id.
--
-- The function reads the mart view only, is STABLE and never SECURITY DEFINER.
-- EXECUTE is revoked from PUBLIC and granted to the readers, as 0056 does for
-- fn_bars_panel; SELECT on the view comes from mart's default privileges (0001).
-- ops.dq_flag_bar_date keeps PUBLIC's EXECUTE: a view's functions run with the
-- reader's rights, and it parses a date out of a key, reading nothing.

BEGIN;

CREATE FUNCTION ops.dq_flag_bar_date(record_key jsonb)
RETURNS date
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
AS $fn$
SELECT CASE
         WHEN k ~ '^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$'
              AND substr(k, 1, 4) <> '0000'
         THEN CASE
                -- make_date(y, m, 1) cannot fail here, and adding d - 1 days stays in
                -- the month only for a real day: 2025-02-30 is NULL, not an error.
                WHEN extract(month FROM make_date(substr(k, 1, 4)::int,
                                                  substr(k, 6, 2)::int, 1)
                                        + (substr(k, 9, 2)::int - 1))
                     = substr(k, 6, 2)::int
                THEN make_date(substr(k, 1, 4)::int, substr(k, 6, 2)::int,
                               substr(k, 9, 2)::int)
              END
       END
  FROM (SELECT COALESCE(record_key ->> 'trade_date', record_key ->> 'date') AS k) s
$fn$;

COMMENT ON FUNCTION ops.dq_flag_bar_date(jsonb) IS
    'The bar a data-quality flag''s record_key names (trade_date, else date) as a '
    'date; NULL for another key or text that is not a calendar date. Never raises: '
    'the expression of ix_dq_flag_bar. Migration 0066.';

CREATE INDEX ix_dq_flag_bar
    ON ops.data_quality_flag (ops.dq_flag_bar_date(record_key), security_id)
 WHERE table_name = 'core.daily_price' AND security_id IS NOT NULL;

CREATE VIEW mart.v_dq_flag_bar AS
SELECT f.dq_flag_id                       AS flag_id,
       f.security_id,
       ops.dq_flag_bar_date(f.record_key) AS trade_date,
       f.check_name,
       f.severity,
       f.detected_at,
       f.resolved_at
  FROM ops.data_quality_flag f
 WHERE f.table_name = 'core.daily_price'
   AND f.security_id IS NOT NULL
   AND ops.dq_flag_bar_date(f.record_key) IS NOT NULL;

COMMENT ON VIEW mart.v_dq_flag_bar IS
    'Data-quality flags on a bar (core.daily_price, a security, a dated key), open '
    'or resolved, with when each was detected and resolved: what a reader needs to '
    'apply "open as of t" itself (ADR 0042 §1). Never detail, record_key or the '
    'human judgements. Migration 0066.';
COMMENT ON COLUMN mart.v_dq_flag_bar.flag_id IS 'ops.data_quality_flag.dq_flag_id.';
COMMENT ON COLUMN mart.v_dq_flag_bar.trade_date IS
    'The bar: record_key''s trade_date, else its date.';
COMMENT ON COLUMN mart.v_dq_flag_bar.resolved_at IS
    'When the flag was closed; NULL while open. A reopened flag is open again.';

CREATE FUNCTION mart.fn_dq_flags_panel(
    start_date date,
    end_date date,
    security_ids bigint[] DEFAULT NULL,
    min_severity text DEFAULT 'error'
)
RETURNS TABLE (
    flag_id     bigint,
    security_id bigint,
    trade_date  date,
    check_name  text,
    severity    text,
    detected_at timestamptz,
    resolved_at timestamptz
)
LANGUAGE sql STABLE PARALLEL SAFE
AS $fn$
SELECT v.flag_id, v.security_id, v.trade_date, v.check_name, v.severity,
       v.detected_at, v.resolved_at
  FROM mart.v_dq_flag_bar v
 WHERE v.trade_date >= fn_dq_flags_panel.start_date
   AND v.trade_date <= fn_dq_flags_panel.end_date
   AND (fn_dq_flags_panel.security_ids IS NULL
        OR v.security_id = ANY (fn_dq_flags_panel.security_ids))
   AND array_position(ARRAY['info', 'warn', 'error'], v.severity)
       >= array_position(ARRAY['info', 'warn', 'error'], fn_dq_flags_panel.min_severity)
 ORDER BY v.security_id, v.trade_date, v.flag_id
$fn$;

COMMENT ON FUNCTION mart.fn_dq_flags_panel(date, date, bigint[], text) IS
    'The data-quality flags on bars in [start_date, end_date], open or resolved, of '
    'security_ids (NULL: every security), at min_severity (info, warn or error; '
    'default error) or above: flag_id, security_id, trade_date, check_name, '
    'severity, detected_at, resolved_at. A reader at t applies "open as of t" from '
    'the two times. ADR 0042 §1, migration 0066.';

REVOKE ALL ON FUNCTION mart.fn_dq_flags_panel(date, date, bigint[], text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mart.fn_dq_flags_panel(date, date, bigint[], text)
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
