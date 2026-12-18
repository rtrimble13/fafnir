-- 0071_forecast_run_partition.up.sql
-- Every registered forecast file, current or not, for a read pinned to one run
-- (forecast platform milestone VM-A9, #364; ADR 0044 §2, `--run RUN_ID`).
--
-- mart.v_forecast_partition (0059) names the current files only: what a read of the
-- designated rows opens. A pinned read opens the run's own files whether or not its
-- origins are still designated, and refuses with the date a file was removed when
-- `fafnir forecast verify --prune-superseded` or a purge took it from the store. This
-- view adds is_current and removed_at, and leaves the register (forecast.partition)
-- and every other view as they are.

BEGIN;

CREATE VIEW mart.v_forecast_run_partition AS
SELECT p.partition_id, p.run_id, p.dataset, p.model_id, p.year, p.path, p.sha256,
       p.row_count, p.date_from, p.date_to, p.columns, p.is_current, p.removed_at
  FROM forecast.partition p;

COMMENT ON VIEW mart.v_forecast_run_partition IS
    'Every registered forecast Parquet file, current or not, with is_current and '
    'removed_at: what a read pinned to one run (duk --run) opens. A removed file is '
    'no longer in the store. Paths are relative to the store; mart.v_forecast_partition '
    'is the current files only.';

GRANT SELECT ON mart.v_forecast_run_partition TO fafnir_read, fafnir_app, fafnir_ops;

COMMIT;
