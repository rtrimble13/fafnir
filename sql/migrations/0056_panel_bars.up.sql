-- 0056_panel_bars.up.sql
-- The bulk point-in-time read of adjusted open, high, low and close (ADR 0041;
-- forecast platform milestone VM-A3).
--
-- Range-based volatility estimators (Parkinson, Garman-Klass, Rogers-Satchell,
-- Yang-Zhang) and HAR on range-based realized variance need each session's open,
-- high and low as well as its close. mart.v_daily_price_adjusted adjusts all four,
-- but a security at a time; mart.fn_total_return_panel (0053) reads a universe at a
-- time but returns only the close. This adds a read beside it and changes nothing
-- that exists: fn_total_return_panel, its views and their grants are untouched.
--
--   mart.fn_bars_panel(start_date, end_date, security_ids)
--       Per security and bar in the range: open, high, low and close, each raw
--       value times the bar's cumulative price factor (the factor
--       mart.v_daily_price_adjusted applies, read through it); the raw close and
--       the factor; raw volume; the previous bar's date and its adjusted close; the
--       NYSE sessions from the previous bar to this one; and ohlc_degenerate, true
--       where the raw open, high, low and close are all equal. security_ids NULL is
--       every security with a bar in the range.
--
--       The previous bar is fn_total_return_panel's, by the same query: the
--       security's last bar before t, even across a gap, and for the range's first
--       bar its last bar before the range within 400 days (an index probe per
--       security). sessions_spanned is 1 for consecutive sessions. So close_adj,
--       prev_trade_date and sessions_spanned equal fn_total_return_panel's on every
--       bar, and prev_close_adj is the base of its total_return.
--
--       ohlc_degenerate is computed on the adjusted values: each is the exact
--       NUMERIC product of the raw value and the same positive factor (0013 removed
--       the rounding; core.adjustment_factor's ck_adj_factor_positive keeps the
--       factor above zero), so the adjusted four are equal exactly when the raw four
--       are. A mutual fund's NAV bar has open = high = low = close; so does a stock
--       that printed one trade. The flag says the bar has no range and decides
--       nothing: the reader refuses a range estimator for a fund, not this read.
--
--       Adjusted levels are under today's factors and move when a later action is
--       loaded; ratios within a bar, and between a bar and the previous bar's
--       adjusted close, do not (ADR 0041, the adjustment caveat).
--
--       The factor is read per row through mart.v_daily_price_adjusted, the one view
--       that depends on core.adjustment_factor's numeric columns (0020's rule): this
--       adds no second dependent of them.
--
-- The function reads mart views and ref only, is STABLE and never SECURITY
-- DEFINER (ADR 0009). EXECUTE is revoked from PUBLIC and granted to the readers,
-- as 0053 does for fn_total_return_panel.

BEGIN;

CREATE FUNCTION mart.fn_bars_panel(
    start_date date, end_date date, security_ids bigint[] DEFAULT NULL
)
RETURNS TABLE (
    security_id      bigint,
    trade_date       date,
    open_adj         numeric,
    high_adj         numeric,
    low_adj          numeric,
    close_adj        numeric,
    close_raw        numeric,
    price_factor     numeric,
    volume           bigint,
    prev_trade_date  date,
    prev_close_adj   numeric,
    sessions_spanned integer,
    ohlc_degenerate  boolean,
    ingestion_run_id bigint,
    loaded_at        timestamptz
)
LANGUAGE sql STABLE PARALLEL SAFE
AS $fn$
WITH
bars AS MATERIALIZED (
    -- The raw bar with its load, and today's adjusted open, high and low and the
    -- factor from the adjusted view. Both read core.daily_price with the same
    -- bounds, so both prune to the range's partitions.
    SELECT l.security_id AS sid, l.trade_date AS d, l.close, l.volume,
           a.open AS o, a.high AS h, a.low AS lo, a.close AS c,
           a.price_factor AS pf,
           l.ingestion_run_id AS run, l.loaded_at AS la
      FROM mart.v_daily_price_lineage l
      JOIN mart.v_daily_price_adjusted a
        ON a.security_id = l.security_id AND a.trade_date = l.trade_date
     WHERE l.trade_date >= fn_bars_panel.start_date
       AND l.trade_date <= fn_bars_panel.end_date
       AND a.trade_date >= fn_bars_panel.start_date
       AND a.trade_date <= fn_bars_panel.end_date
       AND (fn_bars_panel.security_ids IS NULL
            OR l.security_id = ANY (fn_bars_panel.security_ids))
),
secs AS MATERIALIZED (
    SELECT DISTINCT b.sid FROM bars b
),
prior AS MATERIALIZED (
    -- Each security's last bar before the range, within 400 days: the previous bar
    -- of the range's first. An index probe per security, not a scan.
    SELECT s.sid, pr.trade_date AS d, pr.close_raw AS close, pr.price_factor AS pf
      FROM secs s
     CROSS JOIN LATERAL (
            SELECT a.trade_date, a.close_raw, a.price_factor
              FROM mart.v_daily_price_adjusted a
             WHERE a.security_id = s.sid
               AND a.trade_date < fn_bars_panel.start_date
               AND a.trade_date >= fn_bars_panel.start_date - 400
             ORDER BY a.trade_date DESC
             LIMIT 1) pr
),
allbars AS (
    SELECT b.sid, b.d, b.close, b.volume, b.o, b.h, b.lo, b.c, b.pf, b.run, b.la,
           true AS in_range
      FROM bars b
    UNION ALL
    SELECT p.sid, p.d, p.close, NULL::bigint, NULL::numeric, NULL::numeric,
           NULL::numeric, NULL::numeric, p.pf, NULL::bigint, NULL::timestamptz,
           false
      FROM prior p
),
seq AS (
    SELECT a.*,
           lag(a.d) OVER w             AS pd,
           lag(a.close * a.pf) OVER w  AS padj
      FROM allbars a
    WINDOW w AS (PARTITION BY a.sid ORDER BY a.d)
),
days AS MATERIALIZED (
    -- Every date from the earliest previous bar to the end, numbered by the NYSE
    -- sessions on or before it: n(t) - n(previous bar) is the sessions spanned.
    -- fn_total_return_panel's numbering, held as one array indexed by the day's
    -- offset from start_date - 400. Joined as a table instead, as that function
    -- joins it, the plan duk's server-side cursor gets (cursor_tuple_fraction)
    -- scans it once per bar in a nested loop: measured on a synthetic year of
    -- every security, 83-102 s through duk against 15-16 s with the array.
    SELECT array_agg(n.n ORDER BY n.d) AS n
      FROM (SELECT g.day::date AS d,
                   (sum(CASE WHEN c.trade_date IS NOT NULL THEN 1 ELSE 0 END)
                       OVER (ORDER BY g.day))::integer AS n
              FROM generate_series(fn_bars_panel.start_date - 400,
                                   fn_bars_panel.end_date::timestamp,
                                   interval '1 day') AS g(day)
              LEFT JOIN ref.trading_calendar c
                ON c.exchange_code = 'NYSE' AND c.is_open
               AND c.trade_date = g.day::date) n
)
SELECT s.sid,
       s.d,
       s.o,
       s.h,
       s.lo,
       s.close * s.pf,
       s.close,
       s.pf,
       s.volume,
       s.pd,
       s.padj,
       CASE WHEN s.pd IS NOT NULL
            THEN days.n[s.d - (fn_bars_panel.start_date - 400) + 1]
               - days.n[s.pd - (fn_bars_panel.start_date - 400) + 1] END,
       (s.o = s.h AND s.h = s.lo AND s.lo = s.c),
       s.run,
       s.la
  FROM seq s
 CROSS JOIN days
 WHERE s.in_range
 ORDER BY s.sid, s.d
$fn$;

COMMENT ON FUNCTION mart.fn_bars_panel(date, date, bigint[]) IS
    'Per security and bar in [start_date, end_date]: open, high, low and close '
    'adjusted by the bar''s cumulative price factor (today''s factors, as '
    'mart.v_daily_price_adjusted applies them), the raw close and the factor, raw '
    'volume, the previous bar''s date and adjusted close (the last bar before t; for '
    'the range''s first bar, within 400 days), the NYSE sessions from it (1 for '
    'consecutive sessions), and ohlc_degenerate (raw open, high, low and close all '
    'equal: a NAV bar, or a single trade), with the load that wrote the bar. The '
    'previous bar is mart.fn_total_return_panel''s. security_ids NULL: every '
    'security with a bar in the range. ADR 0041, migration 0056.';

REVOKE ALL ON FUNCTION mart.fn_bars_panel(date, date, bigint[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mart.fn_bars_panel(date, date, bigint[])
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
