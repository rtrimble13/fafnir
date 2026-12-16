-- 0067_universe_share_class_probes.up.sql
-- mart.v_security_universe's share class found per security, by index probe
-- (fafnir#428).
--
-- The view (0053) decides each security's share_class_role and
-- statements_security_id from a CTE, `holders`: every security holding income
-- statements, with its normalised CIK. A CTE named twice is materialised, so each
-- read built all of it (17,755 rows on the host, an EXISTS into
-- core.income_statement per security) before it could look at the securities it was
-- asked about, then scanned it once per security for the other classes of the
-- same CIK. With 0064 in place that is still most of a read: duk's panel_universe
-- asks for 100 securities at a time, and the view took 4.0 s for 100 recent
-- securities and 7.2 s for 3,000 of 1999 (host, 2026-12-14). Asked for every
-- security, or by a subquery the planner cannot see through, it ran past 30 s.
--
-- The rows are unchanged. What changes is how each security's class is found:
--
--   - own: an EXISTS into core.income_statement for that security (its index on
--     security_id);
--   - secondary: the other securities of the same normalised CIK, found through
--     0023's ix_security_cik_normalised, each with that same EXISTS; exactly one
--     of them holding statements makes this one secondary, as before.
--
-- The same 100 securities now take 0.17 s, the 3,000 0.6 s. On the host the two
-- definitions agree on share_class_role and statements_security_id for every one
-- of the 34,694 securities, and row for row, every column, on the samples timed.
--
-- The CIK is normalised as 0023's index has it, ltrim(btrim(cik), '0'), so the
-- index serves the lookup; a CIK that is blank or all zeros matches nothing, as
-- 0053's NULLIF did. The column list, names and types are 0053's: CREATE OR
-- REPLACE keeps the grants and the comment is restated.

BEGIN;

CREATE OR REPLACE VIEW mart.v_security_universe AS
SELECT
    l.security_id,
    l.first_trade_date,
    l.last_trade_date,
    l.delisted_date,
    l.delist_reason,
    l.delist_event_date,
    l.acquirer_security_id,
    l.survivorship_complete_from,
    CASE WHEN h.is_holder THEN 'own'
         WHEN o.holder IS NOT NULL THEN 'secondary'
         ELSE 'none' END                                    AS share_class_role,
    CASE WHEN h.is_holder THEN s.security_id
         ELSE o.holder END                                  AS statements_security_id,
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
CROSS JOIN LATERAL (
    -- Holds statements of its own.
    SELECT EXISTS (SELECT 1 FROM core.income_statement i
                    WHERE i.security_id = s.security_id) AS is_holder
) h
LEFT JOIN LATERAL (
    -- A secondary class: exactly one other class of the same CIK holds statements.
    -- The CIK as ix_security_cik_normalised (0023) has it, so the index finds them.
    SELECT CASE WHEN count(*) = 1 THEN min(o.security_id) END AS holder
      FROM core.security o
     WHERE NOT h.is_holder
       AND o.cik IS NOT NULL
       AND ltrim(btrim(o.cik), '0') = ltrim(btrim(s.cik), '0')
       AND ltrim(btrim(s.cik), '0') <> ''
       AND o.security_id <> s.security_id
       AND EXISTS (SELECT 1 FROM core.income_statement i
                    WHERE i.security_id = o.security_id)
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
     WHERE i.security_id = CASE WHEN h.is_holder THEN s.security_id ELSE o.holder END
       AND i.superseded_at IS NULL
     ORDER BY i.known_from DESC, i.fiscal_date DESC
     LIMIT 1
) rc ON TRUE;

COMMENT ON VIEW mart.v_security_universe IS
    'One row per security for the bulk reads: lifecycle events with their dates '
    '(first and last trade, delisting date and reason, acquirer), the share-class '
    'role (own statements, secondary class of an issuer whose other class holds '
    'them, or none) and the attributes fafnir holds only as of today, each named '
    '*_current: never history. Grain: security_id. ADR 0025, migration 0053; since '
    '0067 the share class is found per security by index probe.';

COMMIT;
