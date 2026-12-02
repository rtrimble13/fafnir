-- 0049_factor_schema.down.sql
-- Drops the factor schema (0049) and its mart views.
--
-- This removes the registry, every run record with its manifest, the factor
-- returns, covariance, index levels and diagnostics, and the register of the
-- Parquet store. The Parquet files themselves are on disk under
-- `[factor] store_dir` and are not touched; without factor.partition nothing
-- reads them. To get the data back after a rollback: migrate, run
-- `fafnir factor registry sync` with the file fu exports, and load the runs again
-- from their artifacts (kept 30 days after a load; ADR 0026 §7). A run whose
-- artifact is gone has to be recomputed. Before rolling back a warehouse that
-- holds promoted runs, take a dump of the schema:
--   pg_dump -n factor -Fc fafnir > factor-schema.dump
--
-- The schema's default privileges go with it: PostgreSQL removes them when the
-- schema is dropped.

BEGIN;

DROP VIEW IF EXISTS mart.v_factor_current_run;
DROP VIEW IF EXISTS mart.v_factor_partition;
DROP VIEW IF EXISTS mart.v_factor_diagnostic;
DROP VIEW IF EXISTS mart.v_factor_index_level;
DROP VIEW IF EXISTS mart.v_factor_covariance;
DROP VIEW IF EXISTS mart.v_factor_regression_stat;
DROP VIEW IF EXISTS mart.v_factor_return;
DROP VIEW IF EXISTS mart.v_factor_run;
DROP VIEW IF EXISTS mart.v_factor_model;
DROP VIEW IF EXISTS mart.v_factor_def;

DROP SCHEMA IF EXISTS factor CASCADE;

COMMIT;
