-- 0063_panel_input_state_indexed.down.sql
-- Reverse of 0063: mart.v_panel_input_state as 0053 wrote it (one aggregate per
-- table), and the indexes 0063 added go. The view's rows are the same either way.

BEGIN;

CREATE OR REPLACE VIEW mart.v_panel_input_state AS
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

DROP INDEX IF EXISTS core.ix_adjustment_factor_computed_at;
DROP INDEX IF EXISTS core.ix_corp_action_loaded_at;
DROP INDEX IF EXISTS core.ix_corp_action_ingestion_run;
DROP INDEX IF EXISTS core.ix_cash_flow_statement_loaded_at;
DROP INDEX IF EXISTS core.ix_cash_flow_statement_ingestion_run;
DROP INDEX IF EXISTS core.ix_balance_sheet_loaded_at;
DROP INDEX IF EXISTS core.ix_balance_sheet_ingestion_run;
DROP INDEX IF EXISTS core.ix_income_statement_loaded_at;
DROP INDEX IF EXISTS core.ix_income_statement_ingestion_run;

COMMIT;
