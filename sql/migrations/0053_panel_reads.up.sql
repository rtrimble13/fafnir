-- 0053_panel_reads.up.sql
-- The bulk point-in-time panel reads of ADR 0025 (factor platform milestone M3).
--
-- fu reads the warehouse through duk, a universe at a time. These are the mart
-- objects those reads stand on; the reads themselves are duk.datasource.panels.
--
--   mart.v_daily_price_lineage (VIEW)
--       The raw close and volume of every bar with the load that wrote it
--       (ingestion_run_id, loaded_at). mart.v_daily_price_raw leaves the lineage
--       columns out (0020); a bulk read must report the highest run in the rows it
--       returned (ADR 0025 §3), so they are exposed here, and nowhere a reader of
--       prices meets them by accident. No source column: the vendor stays out of
--       the marts (ADR 0009).
--
--   mart.fn_total_return_panel(start_date, end_date, security_ids)
--       Per security and session in the range: raw close, adjusted close, the
--       factors, volume, the total return from the previous bar's adjusted close,
--       how many NYSE sessions that return spans, and the market cap of
--       mart.fn_daily_market_cap with the count's fiscal_date and known_from.
--       security_ids NULL is every security with a bar in the range.
--
--       The return is adj_close(t) / adj_close(previous bar) - 1, both adjusted
--       closes read under today's factors. A later action multiplies both by the
--       same factor, so it does not move an earlier return; a split, a dividend or
--       a spin factor between the two bars is in the ratio of their factors, so the
--       return is total.
--
--       The factors come through mart.v_daily_price_adjusted, the one view that
--       depends on core.adjustment_factor's numeric columns (0020's rule: 0013 had
--       to drop it to re-type them, and every further dependent would have to be
--       dropped too). Its lookup is per row and costs about 2 seconds for a year of
--       every security, measured; a set-based join by range was not worth a second
--       dependent.
--
--       The previous bar is the security's last bar before t, even across a gap:
--       sessions_spanned says how many NYSE sessions the return
--       covers (1 for consecutive sessions), and the caller decides what a return
--       over a gap is worth. A security's first bar has a NULL return, and so does
--       a bar whose previous bar is more than 400 days earlier: nothing is
--       fabricated across a gap that long. No delisting return is computed here.
--
--   mart.v_statement_item_versions (VIEW)
--       The three statements' versions unpivoted: one row per version and line
--       item, with SF1's share factor as the income statement's item
--       share_factor. A NULL value is kept: a later version that blanks an item
--       must replace the earlier value in an as-of join, not leave it standing.
--       Share counts stay in the share terms of known_from (ADR 0019); a reader
--       restates them with the splits since.
--
--   mart.v_security_universe (VIEW)
--       One row per security: its lifecycle events (first and last trade date,
--       delisting date and reason, acquirer), and the attributes fafnir holds only
--       as of today, each named *_current so it is never read as history:
--       exchange, asset type, fund flags, country, trading and reporting currency,
--       the feeding vendor's category and exchange. share_class_role says whether
--       a security holds its own statements (own), is a class whose issuer's other
--       class holds them (secondary: statements_security_id names it), or neither.
--
--   mart.v_panel_input_state (VIEW)
--       Per fact table, what identifies its state: the highest ingestion_run_id,
--       the latest load and the row count. The lineage block reports the tables a
--       read depends on as a whole (the corporate actions behind every adjusted
--       close, for instance) from here.
--
-- The functions read mart views and ref only, are STABLE and never SECURITY
-- DEFINER; the views have definer rights and no security_invoker (ADR 0009).
-- Grants are repeated below, as 0050 and 0052 do. EXECUTE on the function is
-- revoked from PUBLIC and granted to the readers.

BEGIN;

-- ---------------------------------------------------------------------------
-- mart.v_daily_price_lineage
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_daily_price_lineage AS
SELECT p.security_id, p.trade_date, p.close, p.volume, p.ingestion_run_id,
       p.loaded_at
  FROM core.daily_price p;

COMMENT ON VIEW mart.v_daily_price_lineage IS
    'RAW close and volume per bar with the load that wrote it (ingestion_run_id, '
    'loaded_at), for the bulk reads'' lineage block (ADR 0025, 0053). Grain: '
    '(security_id, trade_date). Prices are as traded; mart.v_daily_price_raw is the '
    'reader''s view.';

-- ---------------------------------------------------------------------------
-- mart.fn_total_return_panel
-- ---------------------------------------------------------------------------
CREATE FUNCTION mart.fn_total_return_panel(
    start_date date, end_date date, security_ids bigint[] DEFAULT NULL
)
RETURNS TABLE (
    security_id      bigint,
    trade_date       date,
    close_raw        numeric,
    close_adj        numeric,
    price_factor     numeric,
    volume           bigint,
    volume_factor    numeric,
    total_return     double precision,
    prev_trade_date  date,
    sessions_spanned integer,
    currency         text,
    shares_outstanding numeric,
    share_factor     numeric,
    market_cap       numeric,
    mcap_fiscal_date date,
    mcap_known_from  date,
    ingestion_run_id bigint,
    loaded_at        timestamptz
)
LANGUAGE sql STABLE PARALLEL SAFE
AS $fn$
WITH
bars AS MATERIALIZED (
    -- The raw bar with its load, and today's factors for it from the adjusted view.
    -- Both read core.daily_price with the same bounds, so both prune to the range's
    -- partitions.
    SELECT l.security_id AS sid, l.trade_date AS d, l.close, l.volume,
           a.price_factor AS pf, a.volume_factor AS vf,
           l.ingestion_run_id AS run, l.loaded_at AS la
      FROM mart.v_daily_price_lineage l
      JOIN mart.v_daily_price_adjusted a
        ON a.security_id = l.security_id AND a.trade_date = l.trade_date
     WHERE l.trade_date >= fn_total_return_panel.start_date
       AND l.trade_date <= fn_total_return_panel.end_date
       AND a.trade_date >= fn_total_return_panel.start_date
       AND a.trade_date <= fn_total_return_panel.end_date
       AND (fn_total_return_panel.security_ids IS NULL
            OR l.security_id = ANY (fn_total_return_panel.security_ids))
),
secs AS MATERIALIZED (
    SELECT DISTINCT b.sid FROM bars b
),
prior AS MATERIALIZED (
    -- Each security's last bar before the range, within 400 days: the base of the
    -- range's first return. An index probe per security, not a scan.
    SELECT s.sid, pr.trade_date AS d, pr.close_raw AS close, pr.price_factor AS pf
      FROM secs s
     CROSS JOIN LATERAL (
            SELECT a.trade_date, a.close_raw, a.price_factor
              FROM mart.v_daily_price_adjusted a
             WHERE a.security_id = s.sid
               AND a.trade_date < fn_total_return_panel.start_date
               AND a.trade_date >= fn_total_return_panel.start_date - 400
             ORDER BY a.trade_date DESC
             LIMIT 1) pr
),
allbars AS (
    SELECT b.sid, b.d, b.close, b.volume, b.pf, b.vf, b.run, b.la, true AS in_range
      FROM bars b
    UNION ALL
    SELECT p.sid, p.d, p.close, NULL::bigint, p.pf, NULL::numeric, NULL::bigint,
           NULL::timestamptz, false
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
    -- sessions on or before it: n(t) - n(previous bar) is the sessions a return spans.
    SELECT g.day::date AS d,
           (sum(CASE WHEN c.trade_date IS NOT NULL THEN 1 ELSE 0 END)
               OVER (ORDER BY g.day))::integer AS n
      FROM generate_series(fn_total_return_panel.start_date - 400,
                           fn_total_return_panel.end_date::timestamp,
                           interval '1 day') AS g(day)
      LEFT JOIN ref.trading_calendar c
        ON c.exchange_code = 'NYSE' AND c.is_open AND c.trade_date = g.day::date
),
mc AS (
    SELECT m.*
      FROM mart.fn_daily_market_cap(
             ARRAY(SELECT s.sid FROM secs s),
             fn_total_return_panel.start_date, fn_total_return_panel.end_date) m
)
SELECT s.sid,
       s.d,
       s.close,
       s.close * s.pf,
       s.pf,
       s.volume,
       s.vf,
       ((s.close * s.pf) / NULLIF(s.padj, 0) - 1)::double precision,
       s.pd,
       CASE WHEN s.pd IS NOT NULL THEN dt.n - dp.n END,
       mc.currency,
       mc.shares_outstanding,
       mc.share_factor,
       mc.market_cap,
       mc.fiscal_date,
       mc.known_from,
       s.run,
       s.la
  FROM seq s
  LEFT JOIN days dt ON dt.d = s.d
  LEFT JOIN days dp ON dp.d = s.pd
  LEFT JOIN mc ON mc.security_id = s.sid AND mc.trade_date = s.d
 WHERE s.in_range
 ORDER BY s.sid, s.d
$fn$;

COMMENT ON FUNCTION mart.fn_total_return_panel(date, date, bigint[]) IS
    'Per security and bar in [start_date, end_date]: raw and adjusted close, the '
    'factors, volume, the total return from the previous bar''s adjusted close '
    '(NULL for a first bar, or one whose previous bar is over 400 days earlier), '
    'the NYSE sessions it spans (1 for consecutive sessions), and the market cap of '
    'mart.fn_daily_market_cap with its count''s fiscal_date and known_from, with the '
    'load that wrote the bar. security_ids NULL: every security with a bar in the '
    'range. No delisting return. ADR 0025, migration 0053.';

-- ---------------------------------------------------------------------------
-- mart.v_statement_item_versions
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_statement_item_versions AS
SELECT t.security_id, 'income'::text AS statement, t.period_type,
       t.fiscal_date, t.fiscal_year, t.fiscal_period, u.item, u.value, t.version_no,
       t.known_from, t.known_to, t.knowledge_source, t.reported_currency,
       t.loaded_at, t.superseded_at, t.ingestion_run_id
  FROM core.income_statement t
 CROSS JOIN LATERAL (
    VALUES ('revenue', t.revenue::numeric),
           ('cost_of_revenue', t.cost_of_revenue::numeric),
           ('gross_profit', t.gross_profit::numeric),
           ('research_and_development', t.research_and_development::numeric),
           ('selling_general_and_administrative', t.selling_general_and_administrative::numeric),
           ('operating_expenses', t.operating_expenses::numeric),
           ('operating_income', t.operating_income::numeric),
           ('interest_expense', t.interest_expense::numeric),
           ('ebit', t.ebit::numeric),
           ('income_before_tax', t.income_before_tax::numeric),
           ('income_tax_expense', t.income_tax_expense::numeric),
           ('consolidated_income', t.consolidated_income::numeric),
           ('net_income_noncontrolling', t.net_income_noncontrolling::numeric),
           ('net_income_discontinued', t.net_income_discontinued::numeric),
           ('net_income', t.net_income::numeric),
           ('preferred_dividends', t.preferred_dividends::numeric),
           ('net_income_common', t.net_income_common::numeric),
           ('weighted_average_shares', t.weighted_average_shares::numeric),
           ('weighted_average_shares_diluted', t.weighted_average_shares_diluted::numeric)
 ) AS u(item, value)
UNION ALL
SELECT t.security_id, 'balance_sheet'::text AS statement, t.period_type,
       t.fiscal_date, t.fiscal_year, t.fiscal_period, u.item, u.value, t.version_no,
       t.known_from, t.known_to, t.knowledge_source, t.reported_currency,
       t.loaded_at, t.superseded_at, t.ingestion_run_id
  FROM core.balance_sheet t
 CROSS JOIN LATERAL (
    VALUES ('cash_and_equivalents', t.cash_and_equivalents::numeric),
           ('investments_current', t.investments_current::numeric),
           ('investments_noncurrent', t.investments_noncurrent::numeric),
           ('investments_total', t.investments_total::numeric),
           ('receivables', t.receivables::numeric),
           ('inventory', t.inventory::numeric),
           ('tax_assets', t.tax_assets::numeric),
           ('total_current_assets', t.total_current_assets::numeric),
           ('property_plant_equipment_net', t.property_plant_equipment_net::numeric),
           ('goodwill_and_intangibles', t.goodwill_and_intangibles::numeric),
           ('total_noncurrent_assets', t.total_noncurrent_assets::numeric),
           ('total_assets', t.total_assets::numeric),
           ('payables', t.payables::numeric),
           ('deferred_revenue', t.deferred_revenue::numeric),
           ('deposit_liabilities', t.deposit_liabilities::numeric),
           ('debt_current', t.debt_current::numeric),
           ('debt_noncurrent', t.debt_noncurrent::numeric),
           ('total_debt', t.total_debt::numeric),
           ('tax_liabilities', t.tax_liabilities::numeric),
           ('total_current_liabilities', t.total_current_liabilities::numeric),
           ('total_noncurrent_liabilities', t.total_noncurrent_liabilities::numeric),
           ('total_liabilities', t.total_liabilities::numeric),
           ('accumulated_other_comprehensive_income', t.accumulated_other_comprehensive_income::numeric),
           ('retained_earnings', t.retained_earnings::numeric),
           ('total_equity_parent', t.total_equity_parent::numeric),
           ('shares_outstanding', t.shares_outstanding::numeric)
 ) AS u(item, value)
UNION ALL
SELECT t.security_id, 'cash_flow'::text AS statement, t.period_type,
       t.fiscal_date, t.fiscal_year, t.fiscal_period, u.item, u.value, t.version_no,
       t.known_from, t.known_to, t.knowledge_source, t.reported_currency,
       t.loaded_at, t.superseded_at, t.ingestion_run_id
  FROM core.cash_flow_statement t
 CROSS JOIN LATERAL (
    VALUES ('net_cash_operating', t.net_cash_operating::numeric),
           ('depreciation_amortization', t.depreciation_amortization::numeric),
           ('share_based_compensation', t.share_based_compensation::numeric),
           ('capital_expenditure', t.capital_expenditure::numeric),
           ('net_cash_business_acquisitions', t.net_cash_business_acquisitions::numeric),
           ('net_cash_investment_acquisitions', t.net_cash_investment_acquisitions::numeric),
           ('net_cash_investing', t.net_cash_investing::numeric),
           ('net_debt_issuance', t.net_debt_issuance::numeric),
           ('net_equity_issuance', t.net_equity_issuance::numeric),
           ('dividends_paid', t.dividends_paid::numeric),
           ('net_cash_financing', t.net_cash_financing::numeric),
           ('fx_effect_on_cash', t.fx_effect_on_cash::numeric),
           ('net_change_in_cash', t.net_change_in_cash::numeric)
 ) AS u(item, value)

UNION ALL
SELECT t.security_id, 'income'::text AS statement, t.period_type,
       t.fiscal_date, t.fiscal_year, t.fiscal_period, 'share_factor'::text AS item,
       -- 0042's rule: cast only what is a number; a vendor's text is never trusted.
       CASE WHEN btrim(t.extra #>> '{vendor_metric,sharefactor}')
                 ~ '^[0-9]*\.?[0-9]+([eE][-+]?[0-9]+)?$'
            THEN NULLIF(btrim(t.extra #>> '{vendor_metric,sharefactor}')::numeric, 0)
       END AS value,
       t.version_no, t.known_from, t.known_to, t.knowledge_source,
       t.reported_currency, t.loaded_at, t.superseded_at, t.ingestion_run_id
  FROM core.income_statement t;

COMMENT ON VIEW mart.v_statement_item_versions IS
    'Every version of every period of the three statements, one row per line item '
    '(statement, item), with SF1''s share factor as the income item share_factor. A '
    'NULL value is kept: a later version that blanks an item replaces the earlier '
    'value in an as-of join. In force at D: superseded_at IS NULL AND known_from <= D '
    'AND (known_to IS NULL OR D < known_to). Share counts in the share terms of '
    'known_from (ADR 0019). Grain: (security_id, statement, period_type, '
    'fiscal_date, version_no, loaded_at, item). 0053.';

-- ---------------------------------------------------------------------------
-- mart.v_security_universe
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_security_universe AS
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

-- ---------------------------------------------------------------------------
-- mart.v_panel_input_state
-- ---------------------------------------------------------------------------
CREATE VIEW mart.v_panel_input_state AS
SELECT 'core.corporate_action'::text AS relation, max(ingestion_run_id) AS max_ingestion_run_id,
       max(loaded_at) AS latest_loaded_at, count(*) AS row_count
  FROM core.corporate_action
UNION ALL
SELECT 'core.adjustment_factor', NULL::bigint, max(computed_at), count(*)
  FROM core.adjustment_factor
UNION ALL
SELECT 'core.income_statement', max(ingestion_run_id), max(loaded_at), count(*)
  FROM core.income_statement
UNION ALL
SELECT 'core.balance_sheet', max(ingestion_run_id), max(loaded_at), count(*)
  FROM core.balance_sheet
UNION ALL
SELECT 'core.cash_flow_statement', max(ingestion_run_id), max(loaded_at), count(*)
  FROM core.cash_flow_statement
UNION ALL
SELECT 'core.security', NULL::bigint, max(updated_at), count(*)
  FROM core.security
UNION ALL
SELECT 'core.security_vendor_xref', NULL::bigint, max(created_at), count(*)
  FROM core.security_vendor_xref
UNION ALL
SELECT 'core.vendor_security', max(ingestion_run_id), max(loaded_at), count(*)
  FROM core.vendor_security
UNION ALL
SELECT 'core.vendor_security_event', max(ingestion_run_id), max(loaded_at), count(*)
  FROM core.vendor_security_event;

COMMENT ON VIEW mart.v_panel_input_state IS
    'Per fact table a bulk read depends on as a whole: the highest ingestion_run_id '
    '(NULL where the table records none), the latest load and the row count. The '
    'lineage block of a bulk read reports it (ADR 0025). One row per relation. 0053.';

GRANT SELECT ON mart.v_daily_price_lineage,
                mart.v_statement_item_versions, mart.v_security_universe,
                mart.v_panel_input_state
    TO fafnir_read, fafnir_app, fafnir_ops;
REVOKE ALL ON FUNCTION mart.fn_total_return_panel(date, date, bigint[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mart.fn_total_return_panel(date, date, bigint[])
    TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
