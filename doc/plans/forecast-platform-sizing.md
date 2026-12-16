# Forecast platform: sizing report and performance budgets

- Status: planning document, 2026-12-06. Estimates, part measured (spikes S1 and
  S4, and the operator's host measurements of 2026-12-06). VM-A11's pilot replaces
  them with measurements and reports the difference at G3.
- Part of the planning set of the
  [master roadmap](operation-fafnir-forecasts-master-roadmap.md). The evidence and
  the owner's decision (Q5) are in the [open-questions memo](forecast-open-questions.md).
  The storage decision these figures led to is
  [ADR 0038](../adr/0038-forecast-storage.md); the host decision is
  [ADR 0043](../adr/0043-forecast-pipeline-operations.md). Modelled on the
  [factor platform's sizing report](factor-platform-sizing.md), whose projections
  are carried into the totals below.
- Every figure says whether it is **measured** (and where) or **estimated** (and
  from what). Where this report adjusts a figure the memo gave the owner, both are
  shown.

## Contents

- [Summary](#summary)
- [The server, measured](#the-server-measured)
- [How large the forecast data is](#how-large-the-forecast-data-is)
- [Disk: measured bytes](#disk-measured-bytes)
- [Disk: estimates](#disk-estimates)
- [Disk: growth](#disk-growth)
- [The server's total, every effort included](#the-servers-total-every-effort-included)
- [Volume recommendations](#volume-recommendations)
- [Memory](#memory)
- [CPU and runtime](#cpu-and-runtime)
- [Performance budgets](#performance-budgets)
- [What VM-A11 must measure](#what-vm-a11-must-measure)

## Summary

"After Phase A" counts every effort on the host: the factor platform's first
model (its M9 backfill loaded), the forecast platform's Phase A, and dorq's shadow
files where stated. Volumes are shown at today's size and at the 160 GB the owner
decided.

| | Today (measured 2026-12-06) | After Phase A (estimate) |
|---|---|---|
| Database | 29 GB | about 32 GB: the factor platform about +1 GB, the `forecast` schema about +1.7 GB |
| Factor Parquet store | — | 10 to 15 GB (the factor report) |
| Forecast Parquet store, production plus one prior version | — | **9 to 37 GB**: 5.5 to 11.3 GB for the datasets S4 measured, the rest for the realized targets and per-row scores of ADR 0038, which no spike wrote (the memo's 6.4 to 13.2 GB counted the first part only; see [Disk: estimates](#disk-estimates)) |
| Data volume `/mnt/fafnir-data` | 31 GB of 79 GB (41%) | 53 to 85 GB; 62 to 94 GB if dorq's shadow files move here. **33 to 59% of 160 GB** |
| Backup volume `/var/backups/fafnir` | 47 GB of 79 GB (63%) | 72 to 104 GB: **91 to 132% of 79 GB, so it does not fit**; 45 to 65% of 160 GB |
| Root disk | 30 GB of 38 GB (84%), 5.9 GB free | unchanged by this project: nothing of it goes on the root disk |
| Memory | 7 GiB; 4 GiB available | norn under a 2 GB cap, never at the same time as `fu`'s backfill |
| CPU | 4 vCPU | full backfill about 9 to 18 h of compute on 4 cores (up to about 23 h, see [CPU](#cpu-and-runtime)); a night in seconds; a month-end night 2 to 4 min |
| Growth per year | — | about 7 to 8 GB on the host: about 6 GB from the factor report, 0.5 to 2.1 GB from forecasts |

Grow both volumes to 160 GB before G5 (VP1); the decision holds at the upper end
of every range here. No more CPU or memory. The largest figure no spike measured is
the per-row scores; VM-A11 measures it first. The root disk is a separate operator
item ([fafnir#331](https://github.com/rtrimble13/fafnir/issues/331)).

## The server, measured

By the operator on the host, 2026-12-06, against the factor report's figures of
2026-12-02:

| Item | 2026-12-02 (factor report) | 2026-12-06 |
|---|---|---|
| CPU | 2 vCPU | **4 vCPU** |
| Memory | 3.7 GiB; 1.0 GiB available; swapping | **7 GiB**; 3 GiB used, 4 GiB available; 1 GiB swap, unused |
| Database | 29 GB | 29 GB |
| Data volume `/mnt/fafnir-data` | 79 GB; 31 GB used | 79 GB; 31 GB used; 44 GB free (41%) |
| Backup volume `/var/backups/fafnir` | 79 GB; 47 GB used | 79 GB; 47 GB used; 29 GB free (63%) |
| Root disk | 38 GB; 28 GB used (79%) | 38 GB; **30 GB used; 5.9 GB free (84%)** |

What changed, and what it means here:

- **The rescale of ADR 0029 is done**: 4 vCPU and 8 GB (7 GiB usable). The
  PostgreSQL settings recorded on 2026-12-02 (the 8 GB profile: `shared_buffers`
  2 GB, `effective_cache_size` 6 GB) were not re-measured; they now match the
  machine, and the host no longer swaps.
- **The data volume has not grown**, which is consistent with `fu`'s M9 backfill not
  having been loaded. The factor platform's +11 to 16 GB is still ahead.
- **The root disk grew 2 GB in four days.** The operator found:

  | Path | Size | Note |
  |---|---|---|
  | `/var/lib/fafnir/dorq-shadow/statements` | 9.2 GB | dorq's nightly whole-history statement shadow writes one JSONL file a night, and nothing removes them. The likely growth |
  | `/var/lib/fafnir/landing/sharadar` | 5.4 GB | |
  | `/home/claude` | 4.9 GB | |
  | journal | 29 MB | no stale PostgreSQL directory |

  The shadow files are the dorq efficacy study's evidence, and `fafnir dq compare`
  and `fafnir dq sample` do not read `.gz`, so removing or compressing them is the
  dorq effort's decision. The owner decided a closeout issue for that effort: keep
  the nights the efficacy cycles used and delete the rest when shadow ends; move the
  directory to the data volume if the root disk falls under 3 GB free.
- **Nothing of this project goes on the root disk.** The store
  (`/mnt/fafnir-data/forecast`), the artifacts (`/mnt/fafnir-data/forecast-artifacts`),
  norn's state (`/mnt/fafnir-data/norn-state`), its working files and `TMPDIR`
  (`/mnt/fafnir-data/norn-work`) and the dorq forecast output
  (`/mnt/fafnir-data/forecast-dq`) are on the data volume, and the nightly refuses to
  start if any resolves to the root filesystem (ADR 0043 §7). norn's virtual
  environment (estimated 0.5 to 1 GB with `numpy`, `scipy`, `pandas` and `arch`; not
  measured) is code, not data, and ADR 0043 does not place it: this report
  recommends the data volume for it too, so that the root disk carries nothing of
  this project's. The root disk's tripwire (keep 3 GB free) is VP1's and the
  operator's.
- **The CPU.** S1 and S4 ran on a 4 vCPU Xeon at 2.3 GHz, scoring about 5.0 on the
  spike's `cpu_bench.py`. The host has the same vCPU count; its benchmark was made
  optional by the owner, so the spike's times are used unscaled and VM-A11
  measures the host.

## How large the forecast data is

### Security-dates

| Scope | Security-dates, 1999 to 2026 | Per year at today's universe | Source |
|---|---|---|---|
| The coverage universe (securities with a market cap, about 5,300 a day) | about **38 M** | about 1.35 M | the factor report |
| Every priced security | about **78.6 M** | about 3.0 to 3.6 M | S4: one-session counts of priced securities on seven dates (9,387 in June 1999; 13,083 in June 2019; 14,154 on 2024-06-03; 11,908 on 2026-12-04), interpolated and integrated over 252 sessions a year |

Q6's scope is common stock, ETFs and funds while they trade. That lies between the
two rows: it adds ETFs and funds to the coverage universe, but not every priced
instrument. **This report plans for the upper bound** (every priced security), and
VM-A11 counts the real scope. Forecast origins start in 2001, two years after the
realized estimates; the estimates below do not take credit for that, which makes
them about 7% high for the forecast columns.

### Values per security-date (LEAN, the decided layout)

ADR 0038 stores state and derives horizons on read (Q3(f)). What is stored per
security-date in the daily panel, as S4 wrote it:

| Group | Values | Precision |
|---|---|---|
| Trailing total and excess returns at 21, 63, 126, 252 and 756 sessions | 10 | float32 |
| Close-to-close volatility over 21, 63, 252 sessions; EWMA variance; downside semideviation; Yang–Zhang and Parkinson over 21 and 63 | 9 | float32 |
| Next-session variance for GARCH(1,1)-t and GJR(1,1)-skew-t; HAR-RV at 1, 5, 21 sessions | 5 | float32 in S4 |
| Flags (input DQ) and model state | 2 | small integers |

Two things the catalog decided and S4 did not write, and that this report adds:

- the 60-month (1,260-session) total and excess returns: two more float32 values;
- the owner's precision rule (Q5; ADR 0038 §4): float64 for the state horizons are
  derived from (the next-session EWMA, GARCH-t and GJR-skew-t variances), float32
  for the rest. ADR 0038 §3's table lists the next-session variance as float32; this
  report sizes the float64 case, the larger, until the two are reconciled.

ADR 0038 §2 also lays the store out in datasets, two of which S4 did not write at
all, and keeps two of them once rather than per model version:

| Dataset (ADR 0038 §2) | Kept | Written by S4 |
|---|---|---|
| `estimate/`: realized estimates | once per definition version, outside any model version | yes |
| `state/`, `param/`, `horizon/`: next-session variances, HAR's horizons, parameters, month-end stored horizons and return forecasts | per model version | yes |
| `target/`: realized targets at maturity | once | **no** |
| `score/`: per-row losses | per model version | **no** |

Every horizon of the GARCH family and EWMA (1 to 252 sessions), and VaR and ES at
95% and 99% for 1 and 10 days, are derived on read in `duk` from the state and the
parameters (ADR 0044). S4's FULL set stored them instead: 74 values per
security-date. It is shown below only to explain why it was rejected.

### Month-end rows and parameters

- **Month-end rows.** One row per security and month-end, about 25 values: the
  security-return benchmarks (shrunk mean and CAPM-implied at 21, 63, 126 and 252
  sessions, each with its predictive standard deviation) and the stored-horizon
  volatility blends above 63 sessions. Float32.
- **Parameters.** One row per security, model and refit: GARCH-t, GJR-skew-t (with
  its κ, one more value than S4 wrote) and HAR. About 12 values, float64, written at
  each month-end refit.

### Aggregates and small data

The market, five point-in-time size buckets, SIC sectors once ADR 0028's history
is loaded (about 10), and the CMA asset classes (about 12): about 28 levels, stored
in Postgres. CMAs, the asset-class covariance (about 12 × 12 per month-end and
method), runs, diagnostics and accuracy aggregates are small tables.

## Disk: measured bytes

**S4, 2026-12-06** (measured). 500 securities drawn at random from the 14,154
priced on 2024-06-03; the year 2024 computed with real `arch` fits (6,093 GARCH-t
and 6,093 GJR-skew-t at 13 month-ends, filtered daily between them); adjusted OHLC
read for 150 of them, one security at a time, through `price_history`. Written with
`pyarrow`, sorted by security then date, zstd.

The figures below are for **the 150 securities with OHLC**, because every
security in production has its range-based columns filled (except mutual funds,
whose NAV bars carry no range and whose range-based estimators are refused, never
computed as zero). Over all 500, where 350 had those columns empty, the LEAN row is
about 10% smaller.

**Encoding**, bytes per daily security-date, float32:

| Set | `fu`'s writer defaults (dictionary on) | zstd 3 | zstd 9 | zstd 19 | Dictionary off, zstd 3 | **Dictionary off, BYTE_STREAM_SPLIT, zstd 3** | The same, zstd 9 |
|---|---|---|---|---|---|---|---|
| LEAN daily row (26 values) | 123.8 | 123.8 | 123.7 | 122.3 | 82.5 | **70.6** | 69.7 |
| FULL daily row (74 values) | 379.2 | 379.2 | 379.1 | 374.3 | 252.5 | **211.6** | 209.6 |
| Month-end rows, spread over the daily rows | 6.2 | | | | 4.6 | **4.1** | 4.0 |
| Parameters (float64), spread over the daily rows | 12.3 | | | | | **9.2** | |
| **LEAN in total** | **142** | | | | | **84** | |
| FULL in total | 398 | | | | | 225 | |

- **zstd level.** Level 9 saves about 1% over level 3; level 19 about 1% more at
  much higher cost. Level 3 is decided.
- **Dictionary encoding on float columns** is the largest cost. Turning it off
  saves a third (123.8 to 82.5 bytes); BYTE_STREAM_SPLIT saves a further 14%; the
  two together 43%. The memo's "about 40%" is the combined figure. This may also
  apply to the factor store, whose writer uses the same defaults; it is passed to
  the factor platform as a finding and not changed here.
- **Caveat: row groups.** Every S4 file was written as **one row group** of
  37,170 to 124,329 rows. A Parquet writer keeps a dictionary per column chunk and
  falls back to plain encoding once the dictionary page reaches its size limit
  (1 MB in `pyarrow`). S4's float columns never reached that limit, so they were
  dictionary-encoded throughout, the worst case for nearly distinct floats.
  Production files hold a year of the whole scope (1.4 to 3.6 M rows) in larger row
  groups, which fall back to plain encoding part of the way through each chunk, so
  the default's penalty there is probably smaller than measured. **The tuned
  figures do not depend on this**; the size of the saving does. VM-A11 measures it
  with the production writer.

**Precision**, LEAN daily row, bytes per security-date:

| | Defaults | Tuned |
|---|---|---|
| float32 | 123.8 | 70.6 |
| float64 | 210.4 | 153.4 |
| float64 ÷ float32 | 1.70 | 2.17 |

Per value, tuned: about 2.0 to 3.4 bytes in float32 and 4.3 to 7.1 bytes in
float64. Hence the owner's rule: float32 for panel values, which carry far more
precision than the estimates do, and float64 only for parameters and the state
that every derived horizon is computed from.

**The planning figures**, by dataset, bytes per security-date, tuned:

| Dataset | Bytes | Measured or estimated |
|---|---|---|
| Realized estimates (`estimate/`), kept once | **about 58** | measured: S4's realized columns, 52.3 B (EWMA is counted with the state), plus the 60-month total and excess returns at the 756-session columns' measured 2.7 B each |
| Forecast state, HAR horizons, parameters with κ, month-end rows (`state/`, `param/`, `horizon/`), per version | **about 43** | measured: the three next-session variances in float64, 20.0 B (against 9.0 B in float32); HAR, 9.0 B; parameters, 9.2 B; month-end rows, 4.1 B; κ estimated under 0.5 B |
| *S4's LEAN as written, for comparison* | *84* | *the first two rows less the 60-month returns and in float32 state* |
| Realized targets (`target/`), kept once | **about 30** | estimated: about 10 float32 values (volatility at six horizons, returns at four) at S4's measured 2.0 to 3.4 B a value |
| Per-row scores (`score/`), per version | **36 to 145** | estimated: from 12 values (four methods × 1, 5 and 21 sessions × one loss) to 48 (four methods × six horizons × QLIKE and squared error), at about 3 B a value. norn's methodology fixes which; VM-A11 measures it first |

## Disk: estimates

For the three first models (`us_vol_v1`, `us_ret_v1`, `us_cma_v1`), 1999 to 2026.
Each range runs from the coverage universe (38 M security-dates) and the smaller
score set, to every priced security (78.6 M) and the larger.

**The store, production plus one prior version.** Datasets kept once count once;
datasets kept per version count twice:

| What is counted | Bytes per security-date | Store |
|---|---|---|
| Memo: S4's LEAN, the whole row twice | 84 × 2 = 168 | 6.4 to 13.2 GB |
| The datasets S4 wrote, in ADR 0038's layout | 58 + 2 × 43 = 144 | 5.5 to 11.3 GB |
| **Every dataset, with targets and scores** | **58 + 30 + 2 × (43 + 36 to 145) = 246 to 464** | **9.3 to 36.5 GB** |

Keeping the realized estimates once (ADR 0038 §2) saves about 14% of what the
memo counted; the two datasets no spike wrote add more than that back, and the
per-row scores are most of the range. If VM-A11 finds them at the upper end, the
volumes below still hold them; the choice of which losses to keep per row, against
which can be recomputed from the state and the targets, is norn's methodology's.

| Item | Estimate | Basis |
|---|---|---|
| **Parquet store, production plus one prior version** | **9.3 to 36.5 GB** | above |
| One version of every dataset | 6.3 to 21.7 GB | 167 to 276 B per security-date |
| FULL layout (every horizon stored), rejected | 30 to 62 GB at defaults (the memo); 17 to 35 GB tuned, before targets and scores | 398 B and 225 B per security-date, twice |
| `forecast` schema in Postgres | about 1.7 GB | below |
| Backfill working space | about 1 GB, transient | one year's artifact (up to 3.6 M security-dates at up to 276 B, about 1 GB) staged beside the store, and norn's working files |
| Artifacts kept after the backfill's loads | up to one version, 6.3 to 21.7 GB, transient | ADR 0038 §5 keeps a loaded run's artifact directory 30 days, and the backfill's chunks are loaded within days of each other, so all of them can be present at once. Either the backfill's procedure removes a chunk's artifact once its load is verified, or the headroom below carries them for 30 days |
| A draft version during a promotion | 3.0 to 14.8 GB, transient | one more set of the per-version datasets, 79 to 188 B per security-date, until the old prior is purged |

**Postgres, about 1.7 GB, plus about 0.06 GB a year** (estimated in the memo; S4
wrote no Postgres rows). The row counts below are what those figures imply at
about 171 bytes a row, the cost of a narrow `core.daily_price` row including its
index (measured for the factor report); ADR 0038's layout decides the real ones:

| Table group | Estimate | Rows implied | Assumption |
|---|---|---|---|
| Aggregate daily state and estimates | 1.0 GB | about 6 M | about 28 levels × 7,040 sessions × about 30 values, one narrow row a value |
| Aggregate month-end forecasts | 0.4 GB | about 2.3 M | about 28 levels × about 335 month-ends × about 250 values (horizons × models × statistics) |
| Accuracy aggregates | 0.2 GB | about 1.2 M | family × model × horizon × level × month, split live and backfilled, flagged and unflagged |
| CMAs, asset-class covariance, runs, manifests, diagnostics | under 0.2 GB | | |

Aggregate targets and per-row scores are not in these figures: about 28 levels
against 5,300 to 14,000 securities, they would add a few percent.

**Dumps.** A compressed dump is about 12% of the database (3.4 GB for 29 GB,
measured for the factor report). The `forecast` schema adds about 0.2 GB to each,
about 2.9 GB across the 14 kept.

**The backup copy of the store**, and why it must follow purges. The factor
store's copy (`scripts/backup_dump.sh`) uses `rsync --ignore-existing`: a file is
copied once and never removed, so every version ever published stays on the backup
volume. Copied unchanged, that pattern would grow the backup by a whole set of
per-version datasets (3.0 to 14.8 GB) at each promotion of a volatility model,
without limit. ADR 0038 §6 therefore makes the forecast area's copy a mirror
driven by the partition register: a file purged from the store leaves the copy
once it has been unregistered longer than the dumps' 14-day retention, so every
dump still kept can be restored with its files, and each removal is recorded. Its
steady size is the store's, 9.3 to 36.5 GB, plus at most 14 days of what was
purged. (The factor store's copy keeps its own rule; whether it should change is
the factor platform's question.)

**Headroom.** On the factor report's rule of twice the steady state (staging,
index builds, WAL, a draft version, the backfill's artifacts), Phase A needs about
22 to 76 GB of the data volume and about 24 to 79 GB of the backup volume.

## Disk: growth

**Per year**, at today's universe (1.35 to 3.6 M security-dates a year):

| What grows | Per year | Basis |
|---|---|---|
| Forecast store | 0.2 to 1.0 GB | 167 to 276 B per security-date: only production grows nightly; the prior version is frozen |
| `forecast` schema | about 0.06 GB | the memo |
| Dumps | about 0.01 GB | 14 × 12% of 0.06 GB |
| The store's backup copy | 0.2 to 1.0 GB | the same as the store |
| **Forecasts in total** | **0.5 to 2.1 GB** | |
| Everything else on the host | about 6 GB | the factor report: the database, the factor store, its backups |
| **The host in total** | **about 7 to 8 GB** | |

**Per new model version** (RV7: models and series change without a schema
change, but a new version of a model is a new set of rows):

| A new version of | Adds while it is draft | After the old prior is purged |
|---|---|---|
| `us_vol_v1`'s model (the daily state, parameters and per-row scores) | 3.0 to 14.8 GB on the data volume, and on the backup until the purge passes the 14-day window | unchanged: production plus one prior |
| `us_ret_v1`'s model (the month-end return rows) | about 0.15 to 0.3 GB (about 4 B per security-date), plus its month-end scores | unchanged |
| `us_cma_v1`'s model (Postgres only) | under 0.01 GB | unchanged |
| A new definition version of the realized estimates | 2.2 to 4.6 GB (58 B per security-date), kept until the old definition is purged | unchanged |
| A new series in a model's registry | about 3 B per float32 value per security-date: 0.1 to 0.25 GB a value, per version | |

The memo gave "about 6.6 GB for each new model version" on the backup. That held
under the `--ignore-existing` pattern; with the copy following purges (ADR 0038 §6)
it is transient, not cumulative.

## The server's total, every effort included

The four efforts that share the host: the factor platform, the forecast platform,
dorq's validation and the macro expansion. The macro expansion's series are a few
thousand rows each and are not sized here; its own plan sizes them.

**Data volume:**

| | Now | Factor platform (its report) | Forecasts, Phase A | dorq's shadow, if moved here | Total |
|---|---|---|---|---|---|
| Memo (S4's LEAN) | 31 GB | +11 to 16 GB | +6.4 to 13.2 GB store, +1.7 GB Postgres | +9.2 GB | 50 to 62 GB; 59 to 71 GB with dorq's files |
| **Planning (every dataset)** | 31 GB | +11 to 16 GB | +9.3 to 36.5 GB store, +1.7 GB Postgres | +9.2 GB | **53 to 85 GB; 62 to 94 GB with dorq's files** |
| Share of 79 GB | | | | | 67 to 108%; 79 to 119% |
| Share of 160 GB | | | | | **33 to 53%; 39 to 59%** |

**Backup volume:**

| | Now | Factor platform (its report) | Forecasts, Phase A | Total |
|---|---|---|---|---|
| Memo (S4's LEAN) | 47 GB | +13 to 18 GB | +6.4 to 13.2 GB copy, +2.9 GB dumps | 69 to 81 GB |
| **Planning (every dataset)** | 47 GB | +13 to 18 GB | +9.3 to 36.5 GB copy, +2.9 GB dumps | **72 to 104 GB** |
| Share of 79 GB | | | | **91 to 132%: does not fit** |
| Share of 160 GB | | | | **45 to 65%** |

With Phase A's headroom on top (twice its steady state), the data volume's upper
case is about 123 GB, 133 GB with dorq's files, of 160 GB.

dorq's shadow directory grew the root disk by about 2 GB in four days. If it moved
to the data volume without the closeout's retention rule, it would grow that
volume at the same rate; the closeout issue is what makes the 9.2 GB above a
ceiling rather than a starting point.

The factor store's backup copy accumulates every factor version it ever published
(`--ignore-existing`); each factor model version adds about 4 GB of exposures to
the backup for good (the factor report). That is outside this project and is
noted for the factor platform.

## Volume recommendations

**The owner's decision (Q5, 2026-12-06): grow both volumes to 160 GB before
G5**, VP1's first item.

| Volume | Now | After Phase A | Decision | Reasoning |
|---|---|---|---|---|
| Backup, 79 GB | 47 GB (63%) | 72 to 104 GB | **160 GB**, before G5; sooner if `fu`'s M9 loads first | It does not fit at 79 GB even at the memo's figures. The factor report already wanted about 120 GB within a year. At 160 GB, 56 to 88 GB stay free: more than ten years of the backup's growth (about 4 to 5 GB a year) |
| Data, 79 GB | 31 GB (41%) | 53 to 85 GB; 62 to 94 GB with dorq's files | **160 GB**, before G5 | At 79 GB it is 67 to 108% full before dorq's files, a year's growth or any headroom. At 160 GB it is at most 59% full with every effort and dorq's files, and the backfill's transient artifacts and a draft version fit in what is left |
| Root, 38 GB | 30 GB (84%), 5.9 GB free | unchanged by this project | **A separate operator item** ([fafnir#331](https://github.com/rtrimble13/fafnir/issues/331)): keep 3 GB free; move dorq's shadow directory to the data volume if not | Not this project's growth, but a shared host risk. Nothing of norn's or the store's is placed there |

Hetzner volumes can be grown while attached, and growing one is not undone. No
change of CPU or memory: the backfill fits in chunks on 4 vCPU and the nightly
step fits in minutes.

## Memory

Nothing in the spikes measured memory. These are estimates; VM-A11 measures them.

| Workload | Estimate | Basis |
|---|---|---|
| One GARCH-family fit | a few MB | a window of at most 2,520 log returns and the optimizer's working arrays |
| One norn worker process, baseline | 150 to 250 MB | Python with `numpy`, `scipy`, `pandas` and `arch` imported; not measured |
| norn, an ordinary night | under 1 GB | one session's cross-section for the realized estimators with their lookback (up to 1,260 sessions for 60-month returns), and the stored state for the daily filter. Read by security batch: a whole 1,260-session panel of every priced security would be about 0.14 GB a field in float64, about 0.9 GB for six fields |
| norn, a month-end refit night, 4 workers | 1 to 1.5 GB peak | four baselines plus a security batch's window: 500 securities × 2,520 sessions × 6 fields in float64 is about 60 MB |
| norn, one backfill chunk (one year of origins) | 1 to 1.5 GB peak | the same, with one chunk's output staged before it is written |
| Loader (`fafnir forecast load`) | under 0.5 GB | files streamed to the store; small tables `COPY`ed |
| PostgreSQL | 2 GB of shared buffers plus work memory | as configured |

**The cap, as ADR 0043 §3 proposes it** (confirmed at VM-A11):

- `fafnir-forecasts.service` runs under `MemoryMax=2G`, the factor step's cap, which
  covers all of norn's worker processes in the unit; this report proposes the same
  cap for each backfill chunk (for example through `systemd-run --scope`), since a
  chunk holds the same working set;
- memory grows with the security batch and the chunk, never with the length of
  the history, as in `fu`;
- norn's backfill never runs at the same time as `fu`'s M9 backfill, and the
  nightly units run one after another (`fafnir-daily`, `fafnir-factors`,
  `fafnir-dq`, then `fafnir-forecasts`), so the host's peak is PostgreSQL plus one
  2 GB-capped job: about 5 to 5.5 GB of the 7 GiB.

The models are small: S1's fits take 20 to 57 ms each on series of 1,250 and 2,500
observations, and their state is a handful of floats per security.

## CPU and runtime

### Per fit (S1, measured)

`arch` 9.0.0 on the spike machine (4 vCPU Xeon at 2.3 GHz), 50 real series, one
process, median milliseconds per fit:

| Model | 1,250 observations | 2,500 observations |
|---|---|---|
| GARCH(1,1)-t | 21.8 | 19.8 |
| GJR(1,1)-t | 28.1 | 26.2 |
| GJR(1,1)-skew-t | 34.1 | 50.8 |

Four processes, throughput: GARCH-t about 200 fits a second, GJR-t 133 to 144,
GJR-skew-t 89 to 102. That is near-linear scaling on 4 cores (GARCH-t 4.0 times one
process). For about 1.6 M fits per model (about 312 month-ends × about 5,300
securities): about **2.2 h, 3.2 h and 4.4 to 5 h** on 4 cores.

The daily fixed-parameter update: `arch`'s `fix()` and a one-step forecast take 1.8
to 2.9 ms a series (10 to 15 s for 5,300); the O(1) recursion from the stored state
takes about **6 µs**, and matched `arch`'s forecast. norn uses the recursion.

`ag fit` cannot skip its bootstrap diagnostics: 0.85 to 1.8 s a fit, 4 to 9.5 days
for the backfill. That is why arima-garch is the cross-check and not the engine.

### Per security-year (S4, measured)

The year 2024 for 500 securities (493 security-years), one core, 489 s in all:

| Step | Seconds | Share |
|---|---|---|
| GJR-skew-t refits (6,093) | 243.1 | 50% |
| GARCH-t refits (6,093) | 136.2 | 28% |
| Derived horizons, VaR and ES (FULL) | 95.0 | 19% |
| Daily filter | 7.6 | 2% |
| HAR | 6.1 | 1% |
| Rolling realized estimators | 1.2 | under 1% |

That is **about 1.0 s per security-year, three quarters of it refits**.
Non-convergence was 0.2% (GARCH-t) and 0.4% (GJR-skew-t).

The production design derives horizons on read, so norn does not pay the 19%:
**about 0.80 s per security-year** without it. Two caveats, both estimated:

- S4's fit windows were at most about 1,000 sessions (it read 2021 to 2024). Production
  refits use up to 2,520. S1 shows GARCH-t no slower at 2,500 observations, and
  GJR-skew-t about 1.5 times slower. At production windows the figure could be up
  to **about 1.05 s per security-year**.
- It excludes reading and loading.

### The backfill

| Scope | Security-years | One core, at 0.80 s | 4 cores | 4 cores, at up to 1.05 s |
|---|---|---|---|---|
| Coverage universe | about 151,000 | about 34 h | **about 9 h** | about 11 h |
| Every priced security | about 312,000 | about 70 h | **about 18 h** | about 23 h |

That is compute only, assuming S1's near-linear scaling holds on the host. It runs
in **chunks of one calendar year of origins** (26 chunks, 2001 to 2026), each
resumable, outside the nightly window and never at the same time as `fu`'s M9
backfill (ADR 0043). One chunk is about 18 to 47 min of compute on 4 cores (up to
about 62 min at production windows), plus its reads and its load.

### A night

- **An ordinary night**: seconds of compute. The daily filter is microseconds a
  series from the stored state; the realized estimators are one session's
  cross-section; HAR's coefficients are fixed between refits; scoring is the rows
  whose horizons matured that night.
- **A month-end refit night**: both GARCH-family refits cost about 62 ms a
  security together (S4), so 1.4 min on 4 cores for 5,300 securities and 3.7 min
  for 14,154; HAR, the CMAs and the asset-class covariance add seconds. That is
  **about 2 to 4 min**, up to about 5 min at production windows.

### Reads observed through the HTTP API

The spikes read through fafnir's served API (a `mart`-only role, at most 250,000
rows a request). norn on the host reads over a local DSN, so these are not its
budget, but they are the only read times measured so far:

| Read | Time | Source |
|---|---|---|
| `panel_prices`, one session, every priced security (about 9,000 to 13,000 rows) | 21.7 to 43.7 s | S4, six dates |
| `panel_prices`, 50 securities × 3 years (32,000 to 38,000 rows) | 14.3 to 19.2 s a request | S4, ten requests |
| One security's adjusted history (`price_history`) | 1.6 s | the factor report |
| 1,000 securities' market cap for a year | 15.5 s | the factor report |

The one-session read through the API took about 25 to 50 times the factor report's local
measurement of `panel_prices` for one session (0.9 s, on a synthetic table). Whether
the gap is the network and the API's encoding or the host's database (the local
figure was dominated by `mart.fn_daily_market_cap`) is not known. VM-A3 measures
`panel_bars` and `panel_prices` on the host over the DSN before norn's nightly read
depends on them.

## Performance budgets

For agreement at G1. The unit's limits are ADR 0043 §3's; the rest are proposed
here.

| Run | Budget | Basis |
|---|---|---|
| `fafnir-forecasts`, any night, end to end: plan, compute, load, promote, score, checks, summary | 15 minutes or less (ADR 0043) | seconds of compute on an ordinary night; 2 to 4 min on a month-end refit night, up to about 5 at production windows |
| `TimeoutStartSec` on the unit | 30 minutes (ADR 0043): a guard against a hung read, not the budget | |
| One backfill chunk (one calendar year of origins, every family): read, compute, write, load | 2 hours or less on 4 cores, resumable | 18 to 47 min of compute (ADR 0043 says about 20 to 40), up to about 62 at production windows, plus the reads and a one-year load |
| Full backfill, 2001 to date | 24 hours of chunk time or less in total, over several days; no chunk starts between 22:00 and 01:00 ET or between 03:45 and 05:30 ET (ADR 0043 §6) | 9 to 18 h of compute, up to about 23 h |
| norn's memory | `MemoryMax=2G` on the unit (ADR 0043) and on each backfill chunk | [Memory](#memory) |
| Loader memory | under 0.5 GB | |

fafnir's share, set here and measured at the milestone named:

| Operation | Target | Measured at |
|---|---|---|
| `panel_bars`, one year, every security in scope, over the DSN | 60 seconds or less (`panel_prices`' target) | VM-A3 |
| The nightly read for one session with its lookback (up to 1,260 sessions for the realized estimators) | 2 minutes or less | VM-A3, VM-A11 |
| A month-end refit's read of its window (up to 2,520 sessions), unless norn's state carries it | 5 minutes or less | VM-A3, VM-A11 |
| `fafnir forecast load`, one session | 1 minute or less | VM-A7 |
| `fafnir forecast load`, one year | 10 minutes or less | VM-A7, VM-A11 |
| `duk forecast vol` for one date, every security, horizons derived on read | 2 seconds or less over the DSN | VM-A9 |
| `duk forecast vol` for 100 securities over 5 years, one horizon | 5 seconds or less over the DSN | VM-A9 |
| `duk forecast realized` for one date, every security | 2 seconds or less over the DSN | VM-A9 |
| `duk forecast cma`, `covariance`, `accuracy`, `diagnostics` and the aggregate reads (Postgres) | 1 second or less over the DSN | VM-A9 |
| Any of the above through the HTTP API | within twice its DSN figure, and within the API's 250,000-row limit | VM-A9 |

If a target is missed, the cause is reported before the next milestone depends on
it. The first remedy is in the read (a set-based function, an index, a partition
layout); moving work off the host is the last.

## What VM-A11 must measure

The pilot (1 to 3 years, G3), and then the full backfill (G5), report each of
these against the estimate it replaces:

| Measure | Replaces |
|---|---|
| The security-dates in Q6's real scope, per year and in total | 38 to 78.6 M; 1.35 to 3.6 M a year |
| Bytes per security-date for each dataset of ADR 0038 §2, on real data, written by the production writer with the tuned encoding and production row groups | realized estimates about 58 B and the per-version state about 43 B (from S4's 84 B on 500 securities × one year) |
| **The realized targets and the per-row scores**, which no spike wrote: measured first, in the pilot's first chunk | about 30 B; 36 to 145 B |
| The dictionary-encoding saving at production row-group sizes | 33% (dictionary off), 43% (with BYTE_STREAM_SPLIT), measured on one row group |
| The store's size, production plus one prior version | 9.3 to 36.5 GB |
| The `forecast` schema's size, by table, and its growth per session | 1.7 GB; 0.06 GB a year |
| One nightly dump's size before and after | +0.2 GB |
| The backup copy's size, and that a purge leaves it after the 14-day window | the store's size |
| `artifact_dir`'s peak during the backfill | up to one version, 6.3 to 21.7 GB |
| Seconds per security-year by step (refit, filter, realized, HAR, write), at production windows on the host | 0.80 s, up to 1.05 s |
| Wall time per backfill chunk, split into read, compute, write and load | 2 hours or less |
| The full backfill's total chunk time | 9 to 18 h of compute (up to 23 h), 24 h budget |
| An ordinary night and a month-end night, end to end | seconds and 2 to 4 min of compute; the 15-minute budget |
| Peak RSS of norn on an ordinary night, a month-end night and a backfill chunk; of the loader | under 1 GB; 1 to 1.5 GB; 1 to 1.5 GB; under 0.5 GB |
| PostgreSQL's memory and the host's swap while a chunk loads | no swap |
| The host's CPU benchmark, if the operator runs it | the spike machine's score of about 5.0 |
| `panel_bars` and the nightly reads on the host over the DSN | the targets above |
| `duk forecast` latencies over the DSN and the API | the targets above |
| Non-convergence and fallback rates per model | 0.2% (GARCH-t), 0.4% (GJR-skew-t) in S4's year |
| The root disk's free space through the backfill | above 3 GB, unchanged by this project |

A measured figure more than 50% above its estimate is raised with the owner before
the full backfill proceeds (G3).
