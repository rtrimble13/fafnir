-- 0059_forecast_schema.down.sql
-- Drops the forecast schema (0059) and its mart views.
--
-- This removes the registry, every run record with its manifest, the designation,
-- the small results, the targets and accuracy, and the register of the forecast
-- store. The Parquet files themselves are on disk under `[forecast] store_dir` and
-- are not touched; without forecast.partition nothing reads them. To get the data
-- back after a rollback: migrate, run `fafnir forecast registry sync` with the file
-- norn exports, and load the runs again from their artifacts (kept
-- `[forecast] artifact_retention_days` after a load; ADR 0038 §5). A run whose
-- artifact is gone has to be recomputed, and a recomputed run is backfilled: a
-- live row cannot be made again. Before rolling back a warehouse that holds
-- promoted runs, take a dump of the schema:
--   pg_dump -n forecast -Fc fafnir > forecast-schema.dump
--
-- Dropping the schema drops its foreign keys to core.security and
-- ops.ingestion_run, and with them the internal triggers PostgreSQL keeps on those
-- tables for the keys. The schema's default privileges go with it too.

BEGIN;

DROP VIEW IF EXISTS mart.v_forecast_diagnostic;
DROP VIEW IF EXISTS mart.v_forecast_accuracy;
DROP VIEW IF EXISTS mart.v_forecast_pending_target;
DROP VIEW IF EXISTS mart.v_forecast_aggregate_target;
DROP VIEW IF EXISTS mart.v_forecast_asset_class_covariance;
DROP VIEW IF EXISTS mart.v_forecast_cma;
DROP VIEW IF EXISTS mart.v_forecast_aggregate_forecast;
DROP VIEW IF EXISTS mart.v_forecast_aggregate_state;
DROP VIEW IF EXISTS mart.v_forecast_param;
DROP VIEW IF EXISTS mart.v_forecast_partition;
DROP VIEW IF EXISTS mart.v_forecast_designated_run;
DROP VIEW IF EXISTS mart.v_forecast_run;
DROP VIEW IF EXISTS mart.v_forecast_asset_class_def;
DROP VIEW IF EXISTS mart.v_forecast_aggregate_def;
DROP VIEW IF EXISTS mart.v_forecast_series;
DROP VIEW IF EXISTS mart.v_forecast_model;

DROP SCHEMA IF EXISTS forecast CASCADE;

COMMIT;
