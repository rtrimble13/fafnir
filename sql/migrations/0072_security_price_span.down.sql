-- 0072_security_price_span.down.sql
-- Reverse of 0072: mart.v_security_lifecycle probes core.daily_price again (0034's
-- definition), and the span, its triggers and functions, and the reported-currency
-- index are dropped.
--
-- Nothing is lost that the bars do not hold: the span is derived from them. What is
-- lost is the speed of the universe read (#473).

BEGIN;

CREATE OR REPLACE VIEW mart.v_security_lifecycle AS
SELECT
    s.security_id,
    s.primary_symbol                                         AS symbol,
    s.company_name,
    s.source                                                 AS minted_by,
    s.is_actively_trading,
    (SELECT min(p.trade_date) FROM core.daily_price p
      WHERE p.security_id = s.security_id)                   AS first_trade_date,
    (SELECT max(p.trade_date) FROM core.daily_price p
      WHERE p.security_id = s.security_id)                   AS last_trade_date,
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
    'One row per security: when it traded, who minted it, and for one that stopped '
    'trading, the vendor''s terminal event (acquired, merged away, liquidated, '
    'delisted) and the acquirer. Survivorship-complete from 1998-01-01 (ADR 0016).';

DROP TRIGGER IF EXISTS tr_daily_price_span_insert ON core.daily_price;
DROP TRIGGER IF EXISTS tr_daily_price_span_update ON core.daily_price;
DROP TRIGGER IF EXISTS tr_daily_price_span_delete ON core.daily_price;
DROP TRIGGER IF EXISTS tr_daily_price_span_truncate ON core.daily_price;
DROP FUNCTION IF EXISTS core.price_span_after_insert();
DROP FUNCTION IF EXISTS core.price_span_after_update();
DROP FUNCTION IF EXISTS core.price_span_after_delete();
DROP FUNCTION IF EXISTS core.price_span_after_truncate();
DROP FUNCTION IF EXISTS core.price_span_recompute(bigint[]);
DROP TABLE IF EXISTS core.security_price_span;
DROP INDEX IF EXISTS core.ix_income_statement_latest_currency;

COMMIT;
