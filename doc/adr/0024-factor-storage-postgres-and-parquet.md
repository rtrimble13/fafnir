# ADR 0024: Factor storage: a `factor` schema in Postgres, and a Parquet store for security-level panels

- Status: Accepted
- Date: 2026-12-02
- Implemented by: migration 0049 (the `factor` schema, fafnir 3.13.0);
  `fafnir.factor.store`, `fafnir factor load` and `fafnir factor verify` (the store
  and the promotion of §3, fafnir 3.19.0); `duk.datasource.factors` and `duk factor`
  (the reads, fafnir 3.21.0). Milestones M2, M6 and M7 of the
  [factor platform roadmap](../plans/factor-platform-roadmap.md)
- Related: [ADR 0003](0003-postgres-now-timescale-later.md) (plain Postgres),
  [ADR 0009](0009-mart-is-the-read-seam.md) (`mart` is the read seam),
  [ADR 0023](0023-factor-data-platform.md) (what is stored),
  [ADR 0026](0026-factor-outputs-load-from-run-artifacts.md) (how it arrives),
  the [sizing report](../plans/factor-platform-sizing.md)
- R-IDs: R2, R3, R4, R6, R9

## Context

The factor model (ADR 0023) produces two very different volumes of data.

**Small.** Factor returns, covariance matrices, index levels, regression
statistics, diagnostics, the registry and the run records. About 45 factors over
about 7,000 sessions is a few hundred thousand rows.

**Large.** One row of values per security per day: raw descriptors, exposures,
specific return and specific risk. The coverage universe is about 5,300 securities
a day, which from 1999 is about 38 million security-dates. With about 25
descriptors and 14 style factors, a *narrow* layout (one row per security, date and
factor) is about 1.5 billion rows.

The server was measured on 2026-12-02:

| Item | Measured |
|---|---|
| CPU, memory | 2 vCPU, 3.7 GiB (1.0 GiB available, swap in use) |
| Database | 29 GB, PostgreSQL 16.16, no columnar extension |
| Data volume | 79 GB, 31 GB used |
| Backup volume | 79 GB, 47 GB used by 14 nightly dumps of about 3.4 GB |
| Cost of a narrow row here | `core.daily_price_y2025`: 629 MB for 3.67M rows, about 171 bytes a row with its indexes |

Three layouts were sized against it:

| Layout | Database growth | Files | Fits the data volume | Fits the backup scheme |
|---|---|---|---|---|
| Narrow rows in Postgres | about 170 GB for one model version; about 230 GB with a prior version kept | — | no | no |
| Compact rows in Postgres: one row per model, security and date, holding an array of values | about 24 GB with a prior version kept | the run artifacts again, about 7 GB | barely, during a backfill | no: float arrays compress poorly, so each of 14 dumps grows by about 8 to 10 GB |
| Hybrid: small tables in Postgres, security-level panels in Parquet files | under 1 GB | about 10 to 15 GB with a prior version kept | yes | yes: the dumps barely change |

A synthetic one-year pilot measured the Parquet figures: 56 bytes per security-date
for 25 descriptors, and 104 bytes for the exposures with specific return, specific
risk and regression weight (float32, zstd, sorted by security then date).

The model's outputs already leave `fu` as Parquet files with a manifest (ADR 0026).
Copying the large ones into Postgres would store them twice.

## Decision

### 1. Small tables in a new `factor` schema

A seventh schema, `factor`, holds everything that is not security-level:

`factor_def`, `model_def`, `model_factor`, `run`, `partition`, `factor_return`,
`regression_stat`, `factor_covariance`, `index_def`, `index_level`, `diagnostic`.

The roadmap gives their columns. Three rules:

- **Model outputs are `double precision`.** They are estimates, not money. The
  fundamental panel's ratios set the precedent (data dictionary, conventions).
- **A covariance matrix is one row per model and date**, its upper triangle packed
  into an array in the order of the model's factor list. At 45 factors that is
  1,035 values a day, which as separate rows would be 7 million rows of key
  overhead for no gain.
- **Every row carries `run_id`**, a foreign key to `factor.run`.

The schema gets its own grants and default privileges, as each schema in migration
0001 does. `fafnir_ingest` writes it. No client reads it directly: readers get
`mart` views over it (ADR 0009), each one a deliberate grant.

### 2. Security-level panels in a Parquet store that fafnir owns

A directory, `[factor] store_dir` in the configuration (default
`/mnt/fafnir-data/factor`), holds two datasets:

```
descriptor/year=YYYY/<run_id>.parquet
exposure/model=<model_id>/year=YYYY/<run_id>.parquet
```

- `descriptor` is model-independent: `security_id`, `date`, one float32 column per
  descriptor, the knowledge date of the fundamental input where one applies, and
  `run_id`.
- `exposure` is per model: `security_id`, `date`, the transformed exposure of each
  style factor, the neutralized exposure where the model orthogonalizes that
  factor (where it does not, the two are equal and one column is stored), the
  industry code, `in_estu`, a bitmask of imputed factors, the regression weight,
  `specific_return`, `specific_risk`, and `run_id`.

Files are zstd-compressed and sorted by `security_id` then `date`, so both read
patterns are cheap: one date for every security prunes to a year and filters on
`date`; a set of securities across dates prunes row groups by their `security_id`
statistics.

"Owns" means four things. fafnir's loader is the only writer. Every file is
registered in `factor.partition` with its path, sha256, row count and date range.
A DQ check compares the directory with the register. And `duk` is the only reader
(M7), so the files are an implementation detail behind the same seam as the
tables.

### 3. A published file is immutable, and promotion is atomic

The loader writes a run's files into a staging directory inside the store, checks
them, and then in one database transaction registers them in `factor.partition`
and marks the run current. After the commit it renames the files into place; a
rename within one filesystem is atomic. A reader resolves files through
`factor.partition`, so it sees the old run's files until the commit and the new
run's after it. A crash between commit and rename is repaired by `fafnir factor
verify`, which finishes or reports the rename; a crash before the commit leaves
only staging files, which the next load removes.

A file is never edited. A corrected day is a new run with new files, and the old
ones are removed under the retention rule (ADR 0026).

### 4. fafnir depends on `pyarrow`

Reading and writing Parquet needs it. It is a runtime dependency of the `fafnir`
distribution from the milestone that first uses it (M3 for the bulk reads'
columnar return, M6 for the store).

### 5. Backups

`pg_dump` covers the `factor` schema with everything else. The Parquet store is
outside the dump. It is copied to the backup volume once, and offsite, by the
existing backup scripts extended to it; because published files are immutable, the
copy is incremental by nature and is not multiplied by the fourteen-dump
retention. The store is also reproducible: each run's manifest names the inputs
and code that produce it again (ADR 0026).

## Consequences

- The design fits the measured server with the headroom the sizing report asks
  for, and scales to the larger factor population that is expected: each further
  50 factors over the full history adds about 4 GB of descriptors and about 10 GB
  per retained model version they enter.
- Security-level factor data cannot be queried with plain SQL in Postgres. `duk`
  serves it, and DuckDB or pyarrow over the files gives SQL to an operator who
  wants it. A join between exposures and a `core` table happens in the client.
- There are two storage media to operate. The register, the verify command and a
  DQ check are what keep them in step.
- R2's "fafnir stores security-level exposures" is met by files that fafnir writes,
  registers, checks, backs up and serves.
- The backup volume reaches about 80% once a copy of the store sits beside the
  dumps. The sizing report recommends growing it to about 120 GB within a year.

## Alternatives considered

- **Narrow tables partitioned by year.** The simplest to query, and the baseline
  the project started from. About 230 GB for the first model and about 600 GB at
  150 factors, on a server whose data volume is 79 GB, with a dump-based backup
  that could not hold one copy.
- **Compact array rows in Postgres.** One database and one backup path, and no
  schema change to add a factor. It fits the data volume only just, breaks the
  nightly dumps unless the schema is excluded from them, and still stores the
  artifacts a second time.
- **TimescaleDB or a columnar extension.** ADR 0003 deferred Timescale; adopting an
  extension for one schema changes the install, the backup and the upgrade path of
  the whole warehouse.
- **A separate analytical database** (DuckDB file, ClickHouse). A second server
  process, or a single-writer file, for data that plain Parquet files serve.
