-- 0053_panel_reads.down.sql
-- Drops the mart objects of the bulk panel reads (ADR 0025). They hold no data:
-- the reads stop working, and nothing else is lost.

BEGIN;

DROP VIEW IF EXISTS mart.v_panel_input_state;
DROP VIEW IF EXISTS mart.v_security_universe;
DROP VIEW IF EXISTS mart.v_statement_item_versions;
DROP FUNCTION IF EXISTS mart.fn_total_return_panel(date, date, bigint[]);
DROP VIEW IF EXISTS mart.v_daily_price_lineage;

COMMIT;
