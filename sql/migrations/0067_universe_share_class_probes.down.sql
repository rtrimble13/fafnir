-- 0067_universe_share_class_probes.down.sql
-- Reverse of 0067: mart.v_security_universe as 0053 wrote it, the share class from
-- the materialised `holders` CTE. The view's rows are the same either way; reads
-- of it are slow again (fafnir#428).

BEGIN;

CREATE OR REPLACE VIEW mart.v_security_universe AS
WITH holders AS (
    -- Securities holding statements of their own, with their issuer's CIK.
    SELECT s.security_id, NULLIF(ltrim(btrim(s.cik), '0'), '') AS cik
      FROM core.security s
     WHERE EXISTS (SELECT 1 FROM core.income_statement i
                    WHERE i.security_id = s.security_id)
)
SELECT
    l.security_id,
    l.first_trade_date,
    l.last_trade_date,
    l.delisted_date,
    l.delist_reason,
    l.delist_event_date,
    l.acquirer_security_id,
    l.survivorship_complete_from,
    CASE WHEN h.security_id IS NOT NULL THEN 'own'
         WHEN o.holder IS NOT NULL THEN 'secondary'
         ELSE 'none' END                                    AS share_class_role,
    coalesce(h.security_id, o.holder)                       AS statements_security_id,
    l.minted_by,
    s.primary_symbol                                        AS symbol_current,
    s.company_name                                          AS company_name_current,
    s.exchange_code                                         AS exchange_code_current,
    s.asset_type                                            AS asset_type_current,
    s.is_etf                                                AS is_etf_current,
    s.is_fund                                               AS is_fund_current,
    s.is_actively_trading                                   AS is_actively_trading_current,
    s.country                                               AS country_current,
    s.currency                                              AS trading_currency_current,
    rc.reported_currency                                    AS reported_currency_current,
    v.category                                              AS vendor_category_current,
    v.exchange                                              AS vendor_exchange_current,
    s.cik                                                   AS cik_current
FROM mart.v_security_lifecycle l
JOIN core.security s ON s.security_id = l.security_id
LEFT JOIN holders h ON h.security_id = l.security_id
LEFT JOIN LATERAL (
    -- A secondary class: exactly one other class of the same CIK holds statements.
    SELECT CASE WHEN count(*) = 1 THEN min(o.security_id) END AS holder
      FROM holders o
     WHERE h.security_id IS NULL
       AND o.cik = NULLIF(ltrim(btrim(s.cik), '0'), '')
       AND o.security_id <> s.security_id
) o ON TRUE
LEFT JOIN LATERAL (
    -- The feeding vendor's row: Sharadar's stocks row, else funds.
    SELECT vs.category, vs.exchange
      FROM core.security_vendor_xref x
      JOIN core.vendor_security vs
        ON vs.vendor = x.vendor AND vs.vendor_key = x.vendor_key
     WHERE x.security_id = s.security_id AND x.vendor = 'sharadar'
     ORDER BY (x.valid_to IS NULL) DESC, x.valid_from DESC,
              (vs.vendor_table = 'stocks') DESC, (vs.vendor_table = 'funds') DESC
     LIMIT 1
) v ON TRUE
LEFT JOIN LATERAL (
    SELECT i.reported_currency
      FROM core.income_statement i
     WHERE i.security_id = coalesce(h.security_id, o.holder)
       AND i.superseded_at IS NULL
     ORDER BY i.known_from DESC, i.fiscal_date DESC
     LIMIT 1
) rc ON TRUE;

COMMENT ON VIEW mart.v_security_universe IS
    'One row per security for the bulk reads: lifecycle events with their dates '
    '(first and last trade, delisting date and reason, acquirer), the share-class '
    'role (own statements, secondary class of an issuer whose other class holds '
    'them, or none) and the attributes fafnir holds only as of today, each named '
    '*_current: never history. Grain: security_id. ADR 0025, migration 0053.';

COMMIT;
