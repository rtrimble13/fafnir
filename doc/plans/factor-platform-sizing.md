# Factor platform: sizing report and performance budgets

- Status: planning document, 2026-12-02. Estimates, part measured. Milestone M9
  replaces them with measurements and reports the difference.
- Part of the planning set of the
  [master roadmap](operation-fafnir-master-roadmap.md). The storage decision these
  figures led to is [ADR 0024](../adr/0024-factor-storage-postgres-and-parquet.md);
  the host decision is [ADR 0029](../adr/0029-factor-pipeline-operations.md).

## Contents

- [Summary](#summary)
- [The server, measured](#the-server-measured)
- [How large the factor data is](#how-large-the-factor-data-is)
- [Disk: estimates](#disk-estimates)
- [Disk: growth](#disk-growth)
- [Volume recommendations](#volume-recommendations)
- [Memory](#memory)
- [Performance budgets](#performance-budgets)
- [What M9 must measure](#what-m9-must-measure)

## Summary

| | Today (measured) | After the first model (estimate) |
|---|---|---|
| Database | 29 GB | about 30 GB |
| Factor Parquet store | — | about 10 to 15 GB |
| Data volume, of 79 GB | 31 GB | about 42 to 47 GB |
| Backup volume, of 79 GB | 47 GB | about 60 to 65 GB |
| **fafnir in total** | **about 78 GB** | **about 105 to 110 GB** |
| Growth per year | — | about 6 GB |

Both 80 GB volumes hold the first model. The backup volume should be grown to
about 120 GB within a year. The host needs 8 GB of memory before the factor
pipeline runs on it.

## The server, measured

On 2026-12-02, by the operator on the host:

| Item | Value |
|---|---|
| CPU | 2 vCPU |
| Memory | 3.7 GiB; 1.0 GiB available; 2 GiB swap with 439 MiB in use |
| PostgreSQL | 16.16; extensions `plpgsql` and `pg_stat_statements` only |
| Settings | `shared_buffers` 2 GB, `effective_cache_size` 6 GB, `work_mem` 32 MB, `maintenance_work_mem` 512 MB, `max_wal_size` 4 GB, `max_parallel_workers` 4 |
| Database size | 29 GB |
| Data volume `/mnt/fafnir-data` | 79 GB ext4; 31 GB used; 45 GB free |
| Backup volume `/var/backups/fafnir` | 79 GB ext4; 47 GB used; 29 GB free |
| Root disk | 38 GB; 28 GB used (79%) |

The PostgreSQL settings are the 8 GB profile of
[install_hetzner.md](../install_hetzner.md) on a machine with less than half
that, which is why it swaps.

The largest relations: `landing.fmp_raw` 6.3 GB; `core.income_statement` 2.0 GB;
`ops.data_quality_flag` 2.0 GB; `ops.vendor_correction` 1.3 GB;
`mart.fundamental_panel` 973 MB; each recent year of `core.daily_price` about
0.6 GB.

**What a row costs here.** `core.daily_price_y2025` is 629 MB for 3.67 million
rows: about 171 bytes a row including about 61 bytes of index. That is a narrow
fact row with a two-column key, the shape a one-row-per-factor layout would have.

The 14 nightly dumps on the backup volume are about 3.4 GB each: a compressed
dump is about 12% of the database's size.

## How large the factor data is

- **Security-dates.** The coverage universe is about 5,300 securities a day (the
  fundamental panel holds 1.90 million rows over about 347 month-ends). From
  1999-01-04 to the end of 2026 is about 7,040 sessions. That is about **38
  million security-dates**, growing by about 1.35 million a year.
- **Values per security-date.** About 25 raw descriptors; 14 transformed
  exposures; neutralized exposures for the two factors the model orthogonalizes;
  an industry code; flags; a regression weight; a specific return; a specific
  risk.
- **Small data.** About 45 factors (market, about 30 industries, 14 styles) over
  7,040 sessions is about 320,000 factor returns and as many index levels; one
  packed covariance row per session of 1,035 values; one regression-statistics row
  per session.

### The Parquet pilot

A throwaway pilot wrote one synthetic year (5,300 securities, 252 sessions) as
Parquet: float32, zstd level 9, sorted by security then date. Fundamental
descriptors were made constant between quarterly steps, as real ones are;
exposures were re-standardized daily with realistic persistence, so they change
every day.

| Dataset | Bytes per security-date |
|---|---|
| Descriptors, 25 columns | 56 |
| Exposures with neutralized stored only where it differs (16 columns), plus specific return, specific risk, weight | 104 |
| Exposures with all 28 columns stored, plus the same three | 169 |

Two things follow. Sorting by security makes fundamental descriptors nearly free,
because long runs of equal values compress away. Standardized exposures do not
compress below about 4 to 5 bytes a value, so storing a neutralized column that
equals the transformed one would cost real space; ADR 0024 stores it only where it
differs.

Synthetic data is a guide. Real descriptors have more missing values (smaller) and
real exposures have less regular structure (possibly larger). M9's pilot year
replaces these figures.

## Disk: estimates

For the first model, `us_equity_v1`, 1999 to 2026:

| Item | Estimate | Basis |
|---|---|---|
| Descriptors (model-independent, kept once) | about 2.1 GB | 38M × 56 bytes |
| Exposures, one model version | about 4.0 GB | 38M × 104 bytes |
| Exposures, a second retained version | about 4.0 GB | the same again |
| **Parquet store, production plus one prior version** | **about 10 GB; 10 to 15 GB allowing for the pilot's error** | |
| `factor` schema in Postgres | under 1 GB | factor returns and index levels about 60 MB with indexes; covariance about 7,040 rows × about 8.3 kB = about 60 MB; run records with manifests; diagnostics |
| Treasury rates and classification history | under 0.3 GB | about 200,000 observations; about 100,000 intervals; landing headers about 1 million short rows, about 0.15 GB |
| Backfill working space | 2 to 3 GB, transient | one year's artifact staged beside the store |
| A copy of the store on the backup volume | about 10 to 15 GB | once; files are immutable |
| Growth of each nightly dump | about 0.15 GB | 12% of about 1.2 GB of new database |

Steady state on the data volume is about 11 to 16 GB of new data. With the rule
of twice the steady state for headroom (index builds, staging, WAL), the project
needs about 22 to 32 GB of the 45 GB free.

For comparison, the layouts that were rejected:

| Layout | Database growth for the first model |
|---|---|
| Narrow rows (one per security, date and factor): about 1.5 billion rows at 100 to 120 bytes | about 170 GB; about 230 GB with a prior version |
| Compact array rows (one per model, security and date) | about 15 to 17 GB; about 24 GB with a prior version, and 8 to 10 GB more in each of 14 dumps |

## Disk: growth

At today's universe:

| What grows | Per year | Basis |
|---|---|---|
| Database, existing data | about 2 GB | `daily_price` 0.65 GB measured; statements, landing and ops are estimated, not measured |
| Factor store | about 0.5 GB | 1.35M security-dates × (56 + 2 × 104) bytes |
| `factor` schema | under 0.05 GB | |
| Backups | about 3 to 4 GB | 14 dumps × 12% of 2 GB, plus the store's 0.5 GB |
| **Total** | **about 6 GB** | |

Factors added to the library grow the store by history, not by year:

| For each further 50 factors, back-filled from 1999 | Adds |
|---|---|
| Raw descriptors | about 4 GB (about 2.2 bytes a value on the pilot's mix; price-based descriptors cost more, fundamental ones less) |
| Exposures, per retained model version that includes them | about 10 GB (about 5.5 bytes a value) |

A library of 150 factors of which 50 are in the production model would be about
12 GB of descriptors and about 20 GB of exposures across two versions.

## Volume recommendations

| Volume | Now | After the first model | Recommendation |
|---|---|---|---|
| Data, 79 GB | 31 GB (41%) | about 42 to 47 GB (about 55 to 60%) | No change for the first model. Grow it when the factor library passes about 100 factors, or when use passes 75% |
| Backups, 79 GB | 47 GB (63%) | about 60 to 65 GB (about 80%) | Grow to about 120 GB within a year, or reduce the dump retention from 14 |
| Root, 38 GB | 28 GB (79%) | plus about 1 GB for `fu`'s environment | Clear space before M10 |

Hetzner volumes can be grown while attached. A server disk upgrade cannot be
undone, which is why the rescale of ADR 0029 changes CPU and memory only.

## Memory

| Workload | Estimate | Basis |
|---|---|---|
| One day's regression | negligible | about 3,000 names × 45 factors of doubles is about 1 MB |
| `fu`, nightly run | under 1 GB | a 13-month lookback of returns, volume and cap for 5,300 names is about 50 MB a field |
| `fu`, backfill, one-month chunks with a lookback buffer | 1 to 1.5 GB peak | the timing spike held a whole year plus lookback in float64 at 0.64 GB |
| Loader | under 0.5 GB | files are streamed to the store; small tables are `COPY`ed |
| PostgreSQL | 2 GB of shared buffers plus work memory | as configured |

Memory grows with the chunk, not with the length of the history: the design never
holds a whole exposure history at once.

The host has 1.0 GiB available. The pipeline needs the rescale to 8 GB
(ADR 0029), after which the database's settings match the machine and `fu` runs
under a 2 GB cap with room to spare.

## Performance budgets

Agreed with the owner on 2026-12-02:

| Run | Budget |
|---|---|
| Nightly factor step, end to end: read, compute, write the artifact, load, diagnose | 10 minutes or less |
| Full-history backfill, 1999 to date | 8 hours or less, resumable |
| `fu` memory | hard cap 2 GB (`MemoryMax` on the unit) |

What was measured before agreeing them:

- **Compute.** A timing spike on a synthetic year (5,300 names, 20 styles, 30
  industries): rolling descriptors for the whole panel in 0.44 seconds; winsorize,
  standardize, orthogonalize, the constrained regression, pure-factor weights and
  specific returns at 16 ms a session; 4.6 seconds for the year. Twenty-eight
  years is about two minutes of compute. Real runs add imputation, diagnostics and
  all reading and writing.
- **Reading.** Through the HTTP API, 1,000 securities' market cap for a year took
  15.5 seconds, and one security's adjusted history 1.6 seconds. Reading is the
  bottleneck, which is why the bulk reads exist and run over a local connection
  (ADR 0025).

fafnir's share of the budgets, set here and measured at the milestone named:

| Operation | Target | Measured at |
|---|---|---|
| `panel_prices`, one year, all securities | 60 seconds or less | M3 |
| `panel_statements`, key items, all history | 5 minutes or less | M3 |
| Nightly reads for one session with its lookback | 2 minutes or less | M3 |
| `fafnir factor load`, one session | 1 minute or less | M6 |
| `fafnir factor load`, one year | 10 minutes or less | M6, M9 |
| `duk factor exposures` for one date, all securities | 2 seconds or less | M7 |
| `duk factor exposures` for 100 securities over 5 years | 5 seconds or less | M7 |

Measured at M3 on a synthetic year, locally (4 cores; 5,300 securities, 1.34M
bars a year in a 2.66M-bar table, 148k factor rows, quarterly statements for four
years), with `scripts/time_panel_reads.py`; the host's figures replace these:

| Operation | Measured locally | Note |
|---|---|---|
| `panel_prices`, one year, all securities | 34–36 s; 450 MB peak RSS | About 26 s in the database, of which about 20 s is `mart.fn_daily_market_cap` |
| `panel_prices`, one session / one month | 0.9 s / 3.3 s | The nightly read's price half |
| `panel_statements`, 14 key items, four years | 6.3–7.1 s, 874k rows | All history on the host is about 7 times the versions |
| `panel_universe`, one year | 1.7 s | 5,300 securities; the host's has about 6 times as many |

If a target is missed, the cause is reported before the next milestone depends on
it. The first remedy is in the read (a set-based function, an index, a
materialized intermediate); moving work off the host is the last.

## What M9 must measure

The pilot year, and then the full backfill, report these against the estimates
above:

- bytes per security-date for the descriptor and exposure datasets, on real data;
- the store's total size, and the database's growth, by table;
- the size of one nightly dump before and after;
- wall time per year for the reads, for `fu`, and for the load;
- peak memory (RSS) of `fu` in a nightly run and in one backfill chunk, and of the
  loader;
- PostgreSQL's memory and the host's swap use while a backfill load runs.

A measured figure more than 50% above its estimate is raised with the owner
before the full backfill proceeds.
