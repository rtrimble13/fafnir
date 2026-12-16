# The morning check

1. **The night ran.** In `ops.ingestion_run`, `source = 'dismal'` since the night
   began, look for:
   - one `indicator-calendar` run and one `indicators` run;
   - their `status`, `rows_inserted` and `params.failed_series`.

   In the journal, the daily unit prints `!! ... failed` for a failed step; you may
   not have journal access (fafnir-dba), so the run rows are the record.
2. **The report.** `indicators report` (or the INDICATORS section of the morning
   email, `doc/nightly_report.md`):
   - **the load**: series loaded, failed or skipped, and their new vintages. A series
     with no new vintage on a night with no release is normal.
   - **releases expected that night**: each one the calendar expected, and whether
     the series brought a vintage. A miss is judged once the series' usual spread
     of lags has passed, so tonight's miss is a flag only on a later night.
   - **quarantined values** (`indicator_rejected`) and **registry drift**
     (`indicator_metadata_drift`, or the file and the registry apart).
   - **the open `indicator_*` flags** and **dorq's shadow** beside them.

   Lines starting `!!` are problems. The command exits 0 whatever it finds.
3. **The registry matches the file.** `indicators status` should show nothing for
   `sync` to do. A difference means a single command (`add`, `retire`,
   `reclassify`) was run and its pull request has not merged, or the file changed
   and was never synced. Say which.
4. **The flags.** The DQ queue, `check_name LIKE 'indicator_%'`, unresolved. They
   are keyed by series code (`security_id` is empty):

   ```sql
   SELECT check_name, severity, record_key->>'series_code' AS code, count(*)
     FROM ops.data_quality_flag
    WHERE check_name LIKE 'indicator_%' AND resolved_at IS NULL AND accepted_at IS NULL
    GROUP BY 1, 2, 3 ORDER BY 1, 3;
   ```

   Triage each by [triage.md](triage.md).
5. **dorq's shadow** (if `[dq] dorq_indicators` is on, or after
   `dq run --indicators-only`). It is `<dorq_shadow_dir>/indicators/<date>.jsonl`.
   - Compare it with the SQL flags; it gates nothing.
   - Its usual true positives are real events: funding spikes and FOMC steps on DFF
     (read as scale shifts), COVID in April 2020, quarterly years in a now-monthly
     series (UMCSENT before 1978), and months a shutdown left unpublished.

## Counting three clean nights (EI-9's exit)

A night is clean when both indicator runs succeeded, every expected release brought
its vintage (or its miss is explained), no series failed, and every new flag is
explained on the issue. Record each night on
[#345](https://github.com/rtrimble13/fafnir/issues/345).
