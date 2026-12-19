-- 0072_security_price_span.up.sql
-- Each security's first and last trade date, stored and kept by triggers; and a
-- covering index for the universe's reported currency (#473).
--
-- duk's panel_universe reads mart.v_security_universe 100 securities at a time, and
-- fu's factor step makes that read for about 16,000 securities a chunk: 246 s on the
-- host on 2026-12-18, once a year of a backfill and once every night. EXPLAIN
-- (ANALYZE, BUFFERS) on a cold batch of 100 (2026-12-19) gave 2,016 ms, 1,739 ms of
-- it I/O; the same batch warm took 125 ms. Two parts of the view made the cold reads:
--
--   - first_trade_date and last_trade_date (0034): a min() and a max() over
--     core.daily_price for each security. The table has a partition a year, and each
--     probe is a Merge Append over every partition's primary-key index: 1,127 ms of
--     the batch (56%).
--   - reported_currency_current (0067's rc lateral): the latest in-force income
--     statement of each security, ordered by known_from DESC, fiscal_date DESC. No
--     index gives that order for one security (ix_income_statement_pit has
--     period_type second), so every version was fetched and sorted to keep one:
--     585 ms (29%).
--
-- What changes:
--
--   1. ix_income_statement_latest_currency: the lateral's order, with the column it
--      returns, so it is one index-only probe a security.
--   2. core.security_price_span: one row per security with a bar, its first and last
--      trade date. Statement-level triggers on core.daily_price keep it, in the same
--      transaction as the write, whichever of the writers made it (the loads,
--      backfills, prices set/delete/shift/rescale, merges, split-history):
--        - INSERT (including the insert half of INSERT ... ON CONFLICT): the new
--          rows widen the span, one grouped aggregate a statement;
--        - UPDATE: the new rows widen it; a (security, date) the statement removed
--          that was an end of a span has that security's span recomputed;
--        - DELETE: a security whose first or last bar the statement removed has its
--          span recomputed, or loses its row when no bar is left;
--        - TRUNCATE of core.daily_price: the table is emptied.
--      A recompute locks the span rows first and then reads the bars, so a write
--      that committed meanwhile is seen; each statement in plpgsql reads a new
--      snapshot under READ COMMITTED. Rows are locked in security order.
--      What no trigger on core.daily_price sees -- a TRUNCATE or a DETACH of one
--      partition -- `fafnir db price-span --repair` finds and repairs; the weekly
--      reconcile runs it (scripts/reconcile.sh).
--   3. mart.v_security_lifecycle reads the stored span. Its rows are unchanged: the
--      span is the min and max a probe would return, and a security with no bar has
--      no row, so a LEFT JOIN gives NULL as the probes did.
--
-- Applying it takes a SHARE ROW EXCLUSIVE lock on core.daily_price (reads go on,
-- writes wait) while the span is built from about 86 million bars, and builds the
-- index on core.income_statement (writes to it wait). Apply it outside the nightly
-- window. Nothing is read from a vendor.
--
-- The functions are SECURITY INVOKER, as every function here: each writer of
-- core.daily_price writes the span with its own privileges, which the default
-- privileges of 0001 grant on every core table (fafnir_ingest).

BEGIN;

LOCK TABLE core.daily_price IN SHARE ROW EXCLUSIVE MODE;

-- 1. The reported currency's probe.
CREATE INDEX IF NOT EXISTS ix_income_statement_latest_currency
    ON core.income_statement (security_id, known_from DESC, fiscal_date DESC)
    INCLUDE (reported_currency)
    WHERE superseded_at IS NULL;

-- 2. The span.
CREATE TABLE IF NOT EXISTS core.security_price_span (
    security_id      bigint PRIMARY KEY
                     REFERENCES core.security (security_id) ON DELETE CASCADE,
    first_trade_date date   NOT NULL,
    last_trade_date  date   NOT NULL,
    CONSTRAINT ck_security_price_span_order CHECK (first_trade_date <= last_trade_date)
);

COMMENT ON TABLE core.security_price_span IS
    'Each security''s first and last trade date in core.daily_price, kept by '
    'statement-level triggers on it (0072, #473). Derived: `fafnir db price-span` '
    'compares it with the bars, --repair rewrites the rows that differ.';

-- Recompute the spans of `ids` from the bars: lock their rows (security order),
-- then read the bars in a statement that sees any write committed meanwhile.
CREATE OR REPLACE FUNCTION core.price_span_recompute(ids bigint[])
RETURNS void
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    IF ids IS NULL OR cardinality(ids) = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM core.security_price_span sp
      WHERE sp.security_id = ANY (ids)
      ORDER BY sp.security_id
      FOR UPDATE;
    DELETE FROM core.security_price_span sp
     WHERE sp.security_id = ANY (ids)
       AND NOT EXISTS (SELECT 1 FROM core.daily_price p
                        WHERE p.security_id = sp.security_id);
    INSERT INTO core.security_price_span AS sp
           (security_id, first_trade_date, last_trade_date)
    SELECT f.security_id, f.first_d, f.last_d
      FROM (SELECT i AS security_id,
                   (SELECT min(p.trade_date) FROM core.daily_price p
                     WHERE p.security_id = i) AS first_d,
                   (SELECT max(p.trade_date) FROM core.daily_price p
                     WHERE p.security_id = i) AS last_d
              FROM unnest(ids) AS i) f
     WHERE f.first_d IS NOT NULL
     ORDER BY f.security_id
    ON CONFLICT (security_id) DO UPDATE
       SET first_trade_date = EXCLUDED.first_trade_date,
           last_trade_date  = EXCLUDED.last_trade_date
     WHERE (sp.first_trade_date, sp.last_trade_date)
           IS DISTINCT FROM (EXCLUDED.first_trade_date, EXCLUDED.last_trade_date);
END;
$$;

CREATE OR REPLACE FUNCTION core.price_span_after_insert()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    INSERT INTO core.security_price_span AS sp
           (security_id, first_trade_date, last_trade_date)
    SELECT n.security_id, min(n.trade_date), max(n.trade_date)
      FROM new_rows n
     GROUP BY n.security_id
     ORDER BY n.security_id
    ON CONFLICT (security_id) DO UPDATE
       SET first_trade_date = LEAST(sp.first_trade_date, EXCLUDED.first_trade_date),
           last_trade_date  = GREATEST(sp.last_trade_date, EXCLUDED.last_trade_date)
     WHERE EXCLUDED.first_trade_date < sp.first_trade_date
        OR EXCLUDED.last_trade_date > sp.last_trade_date;
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION core.price_span_after_update()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
DECLARE
    ends bigint[];
BEGIN
    -- The rows as they now stand widen their spans.
    INSERT INTO core.security_price_span AS sp
           (security_id, first_trade_date, last_trade_date)
    SELECT n.security_id, min(n.trade_date), max(n.trade_date)
      FROM new_rows n
     GROUP BY n.security_id
     ORDER BY n.security_id
    ON CONFLICT (security_id) DO UPDATE
       SET first_trade_date = LEAST(sp.first_trade_date, EXCLUDED.first_trade_date),
           last_trade_date  = GREATEST(sp.last_trade_date, EXCLUDED.last_trade_date)
     WHERE EXCLUDED.first_trade_date < sp.first_trade_date
        OR EXCLUDED.last_trade_date > sp.last_trade_date;
    -- A (security, date) the statement moved away from (a shift, a merge) that was
    -- an end of a span. An update of a bar's values removes none: nothing to do.
    SELECT array_agg(g.security_id ORDER BY g.security_id) INTO ends
      FROM (SELECT v.security_id
              FROM (SELECT o.security_id, o.trade_date FROM old_rows o
                    EXCEPT
                    SELECT n.security_id, n.trade_date FROM new_rows n) v
              JOIN core.security_price_span sp ON sp.security_id = v.security_id
             GROUP BY v.security_id, sp.first_trade_date, sp.last_trade_date
            HAVING min(v.trade_date) <= sp.first_trade_date
                OR max(v.trade_date) >= sp.last_trade_date) g;
    PERFORM core.price_span_recompute(ends);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION core.price_span_after_delete()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
DECLARE
    ends bigint[];
BEGIN
    SELECT array_agg(g.security_id ORDER BY g.security_id) INTO ends
      FROM (SELECT o.security_id
              FROM old_rows o
              JOIN core.security_price_span sp ON sp.security_id = o.security_id
             GROUP BY o.security_id, sp.first_trade_date, sp.last_trade_date
            HAVING min(o.trade_date) <= sp.first_trade_date
                OR max(o.trade_date) >= sp.last_trade_date) g;
    PERFORM core.price_span_recompute(ends);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION core.price_span_after_truncate()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    DELETE FROM core.security_price_span;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS tr_daily_price_span_insert ON core.daily_price;
CREATE TRIGGER tr_daily_price_span_insert
    AFTER INSERT ON core.daily_price
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION core.price_span_after_insert();

DROP TRIGGER IF EXISTS tr_daily_price_span_update ON core.daily_price;
CREATE TRIGGER tr_daily_price_span_update
    AFTER UPDATE ON core.daily_price
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION core.price_span_after_update();

DROP TRIGGER IF EXISTS tr_daily_price_span_delete ON core.daily_price;
CREATE TRIGGER tr_daily_price_span_delete
    AFTER DELETE ON core.daily_price
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION core.price_span_after_delete();

DROP TRIGGER IF EXISTS tr_daily_price_span_truncate ON core.daily_price;
CREATE TRIGGER tr_daily_price_span_truncate
    AFTER TRUNCATE ON core.daily_price
    FOR EACH STATEMENT EXECUTE FUNCTION core.price_span_after_truncate();

-- The span as it stands, built under the lock so no write falls between it and the
-- triggers.
SET LOCAL enable_partitionwise_aggregate = on;
INSERT INTO core.security_price_span (security_id, first_trade_date, last_trade_date)
SELECT p.security_id, min(p.trade_date), max(p.trade_date)
  FROM core.daily_price p
 GROUP BY p.security_id
ON CONFLICT (security_id) DO UPDATE
   SET first_trade_date = EXCLUDED.first_trade_date,
       last_trade_date  = EXCLUDED.last_trade_date;

ANALYZE core.security_price_span;

-- 3. The lifecycle view reads the span. 0034's definition otherwise, column for
-- column; CREATE OR REPLACE keeps the grants.
CREATE OR REPLACE VIEW mart.v_security_lifecycle AS
SELECT
    s.security_id,
    s.primary_symbol                                         AS symbol,
    s.company_name,
    s.source                                                 AS minted_by,
    s.is_actively_trading,
    span.first_trade_date,
    span.last_trade_date,
    s.delisted_date,
    ev.action                                                AS delist_reason,
    ev.event_date                                            AS delist_event_date,
    CASE WHEN ev.action IN ('acquisitionby', 'mergerto')
         THEN NULLIF(ev.contra_ticker, 'N/A') END            AS acquirer_ticker,
    CASE WHEN ev.action IN ('acquisitionby', 'mergerto')
         THEN NULLIF(ev.contra_name, 'N/A') END              AS acquirer_name,
    CASE WHEN ev.action IN ('acquisitionby', 'mergerto')
         THEN (SELECT ax.security_id FROM core.security_vendor_xref ax
                WHERE ax.vendor = 'sharadar'
                  AND ax.vendor_key = ev.contra_vendor_key
                  AND ax.valid_to IS NULL) END               AS acquirer_security_id,
    DATE '1998-01-01'                                        AS survivorship_complete_from
FROM core.security s
LEFT JOIN core.security_price_span span ON span.security_id = s.security_id
LEFT JOIN LATERAL (
    SELECT x.vendor, x.vendor_key
      FROM core.security_vendor_xref x
     WHERE x.security_id = s.security_id AND x.vendor = 'sharadar'
     ORDER BY (x.valid_to IS NULL) DESC, x.valid_from DESC
     LIMIT 1
) link ON TRUE
LEFT JOIN LATERAL (
    SELECT e.action, e.event_date, e.contra_ticker, e.contra_name,
           e.contra_vendor_key
      FROM core.vendor_security_event e
     WHERE e.vendor = link.vendor AND e.vendor_key = link.vendor_key
       AND e.action IN ('acquisitionby', 'mergerto', 'bankruptcyliquidation',
                        'regulatorydelisting', 'voluntarydelisting', 'delisted')
       AND e.event_date >= (
             SELECT max(t.event_date) - 30
               FROM core.vendor_security_event t
              WHERE t.vendor = link.vendor AND t.vendor_key = link.vendor_key
                AND t.action IN ('acquisitionby', 'mergerto',
                                 'bankruptcyliquidation', 'regulatorydelisting',
                                 'voluntarydelisting', 'delisted'))
     ORDER BY (e.action = 'delisted'), e.event_date DESC, e.action
     LIMIT 1
) ev ON s.delisted_date IS NOT NULL OR NOT s.is_actively_trading;

COMMENT ON VIEW mart.v_security_lifecycle IS
    'One row per security: when it traded (core.security_price_span), who minted '
    'it, and for one that stopped trading, the vendor''s terminal event (acquired, '
    'merged away, liquidated, delisted) and the acquirer. Survivorship-complete from '
    '1998-01-01 (ADR 0016).';

COMMIT;
