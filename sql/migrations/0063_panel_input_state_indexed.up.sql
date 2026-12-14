-- 0063_panel_input_state_indexed.up.sql
-- mart.v_panel_input_state answered from indexes (fu#32; ADR 0025 §3).
--
-- Every bulk read's lineage block reports, per fact table it depends on as a whole,
-- the highest ingestion_run_id, the latest load and the row count, from this view
-- (migration 0053). 0053 computed the three in one aggregate per table, so each
-- read scanned the whole of every table it names: the statement tables, the
-- corporate actions and the adjustment factors. On the host that was about 9 s a
-- call (pg_stat_statements, fu's industry census, 2026-12-14), three calls a month
-- of a backfill.
--
-- The view's rows and types are unchanged. What changes is how each is found:
--
--   - each aggregate is its own scalar subquery, so max() is answered by the
--     planner's min/max rewrite: one probe at the end of a btree index, instead of a
--     scan (a single aggregate that also counts rules that rewrite out);
--   - an index on the columns the maxima read, for the five tables a read names
--     that are large: the three statement tables and core.corporate_action
--     (ingestion_run_id, loaded_at) and core.adjustment_factor (computed_at). The
--     count can then be an index-only scan of the narrowest of them, a few tens of
--     MB rather than the heap of a statement table, which carries every SF1 field.
--
-- The four smaller tables (core.security, core.security_vendor_xref,
-- core.vendor_security, core.vendor_security_event: tens of thousands of rows) are
-- read as before, one subquery per aggregate.
--
-- Each branch still names its relation as a constant, so a read's
-- `WHERE relation = ANY(...)` still leaves the tables it does not name unread.
--
-- The indexes are built inside the migration's transaction (CREATE INDEX, not
-- CONCURRENTLY): writes to the five tables wait until it commits; reads do not.

BEGIN;

-- ---------------------------------------------------------------------------
-- The indexes the maxima are read from
-- ---------------------------------------------------------------------------
CREATE INDEX IF NOT EXISTS ix_income_statement_ingestion_run
    ON core.income_statement (ingestion_run_id);
CREATE INDEX IF NOT EXISTS ix_income_statement_loaded_at
    ON core.income_statement (loaded_at);
CREATE INDEX IF NOT EXISTS ix_balance_sheet_ingestion_run
    ON core.balance_sheet (ingestion_run_id);
CREATE INDEX IF NOT EXISTS ix_balance_sheet_loaded_at
    ON core.balance_sheet (loaded_at);
CREATE INDEX IF NOT EXISTS ix_cash_flow_statement_ingestion_run
    ON core.cash_flow_statement (ingestion_run_id);
CREATE INDEX IF NOT EXISTS ix_cash_flow_statement_loaded_at
    ON core.cash_flow_statement (loaded_at);
CREATE INDEX IF NOT EXISTS ix_corp_action_ingestion_run
    ON core.corporate_action (ingestion_run_id);
CREATE INDEX IF NOT EXISTS ix_corp_action_loaded_at
    ON core.corporate_action (loaded_at);
CREATE INDEX IF NOT EXISTS ix_adjustment_factor_computed_at
    ON core.adjustment_factor (computed_at);

-- ---------------------------------------------------------------------------
-- mart.v_panel_input_state: the same rows, one subquery per aggregate
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.v_panel_input_state AS
SELECT 'core.corporate_action'::text AS relation,
       (SELECT max(ingestion_run_id) FROM core.corporate_action) AS max_ingestion_run_id,
       (SELECT max(loaded_at) FROM core.corporate_action) AS latest_loaded_at,
       (SELECT count(*) FROM core.corporate_action) AS row_count
UNION ALL
SELECT 'core.adjustment_factor', NULL::bigint,
       (SELECT max(computed_at) FROM core.adjustment_factor),
       (SELECT count(*) FROM core.adjustment_factor)
UNION ALL
SELECT 'core.income_statement',
       (SELECT max(ingestion_run_id) FROM core.income_statement),
       (SELECT max(loaded_at) FROM core.income_statement),
       (SELECT count(*) FROM core.income_statement)
UNION ALL
SELECT 'core.balance_sheet',
       (SELECT max(ingestion_run_id) FROM core.balance_sheet),
       (SELECT max(loaded_at) FROM core.balance_sheet),
       (SELECT count(*) FROM core.balance_sheet)
UNION ALL
SELECT 'core.cash_flow_statement',
       (SELECT max(ingestion_run_id) FROM core.cash_flow_statement),
       (SELECT max(loaded_at) FROM core.cash_flow_statement),
       (SELECT count(*) FROM core.cash_flow_statement)
UNION ALL
SELECT 'core.security', NULL::bigint,
       (SELECT max(updated_at) FROM core.security),
       (SELECT count(*) FROM core.security)
UNION ALL
SELECT 'core.security_vendor_xref', NULL::bigint,
       (SELECT max(created_at) FROM core.security_vendor_xref),
       (SELECT count(*) FROM core.security_vendor_xref)
UNION ALL
SELECT 'core.vendor_security',
       (SELECT max(ingestion_run_id) FROM core.vendor_security),
       (SELECT max(loaded_at) FROM core.vendor_security),
       (SELECT count(*) FROM core.vendor_security)
UNION ALL
SELECT 'core.vendor_security_event',
       (SELECT max(ingestion_run_id) FROM core.vendor_security_event),
       (SELECT max(loaded_at) FROM core.vendor_security_event),
       (SELECT count(*) FROM core.vendor_security_event);

COMMENT ON VIEW mart.v_panel_input_state IS
    'Per fact table a bulk read depends on as a whole: the highest ingestion_run_id '
    '(NULL where the table records none), the latest load and the row count. The '
    'lineage block of a bulk read reports it (ADR 0025). One row per relation. 0053; '
    'since 0063 each aggregate is a subquery, the maxima read from indexes.';

GRANT SELECT ON mart.v_panel_input_state TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
