# Stand-to's queries

Run each through `sql_read`. Replace `:since` with the `started=` time of
`fafnir-daily` from the collector's UNITS section, as a timestamp literal with its
zone (for example `'2026-12-17 22:30:00 America/New_York'`). Each is bounded, so
none should reach the read role's `statement_timeout`.

## Last night's loads, against their usual run time

```sql
WITH usual AS (
    SELECT source, endpoint,
           percentile_cont(0.5) WITHIN GROUP (
               ORDER BY extract(epoch FROM finished_at - started_at) / 60) AS median_min
      FROM ops.ingestion_run
     WHERE started_at >= :since - interval '8 days' AND started_at < :since
       AND finished_at IS NOT NULL AND status = 'success'
     GROUP BY 1, 2)
SELECT r.ingestion_run_id, r.source, r.endpoint, r.status,
       r.started_at, r.finished_at,
       round((extract(epoch FROM r.finished_at - r.started_at) / 60)::numeric, 1) AS minutes,
       round(u.median_min::numeric, 1) AS usual_minutes,
       r.rows_inserted, r.rows_updated, r.rows_quarantined, r.error_message
  FROM ops.ingestion_run r
  LEFT JOIN usual u USING (source, endpoint)
 WHERE r.started_at >= :since
 ORDER BY r.started_at;
```

A run with `finished_at` empty is still going or died without closing its row; the
UNITS section says which. The factor step writes no `ops.ingestion_run` row: its run
time is the `fafnir-factors` unit's in the UNITS section.

## DQ conditions: new since the night began, and already open

```sql
WITH open_conditions AS (
    SELECT check_name, severity, security_id, record_key,
           min(detected_at) AS first_seen, count(*) AS flags
      FROM ops.data_quality_flag
     WHERE resolved_at IS NULL AND accepted_at IS NULL
     GROUP BY 1, 2, 3, 4)
SELECT check_name, severity,
       count(*) FILTER (WHERE first_seen >= :since) AS new_conditions,
       count(*) FILTER (WHERE first_seen <  :since) AS prior_conditions,
       count(DISTINCT security_id) FILTER (WHERE first_seen >= :since) AS new_securities,
       sum(flags) AS open_flags
  FROM open_conditions
 GROUP BY 1, 2
 ORDER BY new_conditions DESC, prior_conditions DESC;
```

A condition is a check on one record. New conditions on many securities on one date
are usually one cause (fafnir-dba, "the triage loop"): say so rather than listing
them. Name the never-auto-resolve checks (`dq_triage` returns
`never_auto_resolve`) apart.

## Closed overnight

```sql
SELECT check_name,
       count(*) FILTER (WHERE resolved_at >= :since AND accepted_at IS NULL) AS resolved,
       count(*) FILTER (WHERE accepted_at >= :since) AS accepted,
       string_agg(DISTINCT coalesce(resolved_by, accepted_by), ', ') AS by_whom
  FROM ops.data_quality_flag
 WHERE resolved_at >= :since OR accepted_at >= :since
 GROUP BY 1
 ORDER BY 2 DESC, 3 DESC;
```

An accepted flag is also resolved (migration 0024), hence the split. Most
overnight closures are the DQ run's own rechecks; a name other than the
pipeline's is a person or an agent, and worth a line.

## The database's size

```sql
SELECT pg_size_pretty(pg_database_size(current_database())) AS database;

SELECT n.nspname AS schema,
       pg_size_pretty(sum(pg_total_relation_size(c.oid))) AS size
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('r', 'm')
   AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
 GROUP BY 1
 ORDER BY sum(pg_total_relation_size(c.oid)) DESC
 LIMIT 8;
```

The Parquet stores are on `/mnt/fafnir-data` and show in the DISK section, not here.
