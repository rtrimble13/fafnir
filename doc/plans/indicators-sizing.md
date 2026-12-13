# Economic indicators: sizing report

- Status: **Approved at Gate B, 2026-12-06.** This report is part of
  [Operation Fafnir: Economic Indicators](operation-fafnir-indicators-master-roadmap.md).
- Labels:
  - **MEASURED** means counted on 2026-12-05 from ALFRED's public pages (see the
    [current-state survey](indicators-current-state.md#measurements)).
  - **ESTIMATE** means derived from those counts. An estimate stays labelled as one
    until the EI-8 pilot measures it.
  - **UNVERIFIED** means nobody has checked it.
- The owner's decision (Gate A, Q5): no volume grows for this project; the pilot
  measures.

## Measured

| Series | Frequency | Vintages | Observations now | Snapshot rows | Change-only rows | Rows per observation |
|---|---|---|---|---|---|---|
| PAYEMS | monthly, heavily revised | 862 | 1,055 | 528,176 | 13,697 | 13.0 |
| GDPC1 | quarterly, comprehensive revisions | 421 | 319 | 102,737 | 4,190 | 13.1 |
| ICSA | weekly | 909 (from 2009) | 3,126 | 2,423,312 | 7,811 | 2.5 |
| T10Y3M | daily, rarely revised | 3,174 (from 2014) | 11,233 | 30,569,579 | 11,236 | 1.0 |

Change-only rows are ALFRED's realtime periods, the representation ADR 0032 adopts.

The host held 165,983 Treasury observations in `core.economic_observation` on
2026-12-05 (MEASURED, run 1904). The Treasury tables are not touched by this project.

## Measured: the full core load (2026-12-12)

The pilot (run 2024, five series) and the full core load (run 2027, the other 22
fetched series) were measured with `fafnir indicators pilot-review` over the 31 core
series ([#343](https://github.com/rtrimble13/fafnir/issues/343),
[#344](https://github.com/rtrimble13/fafnir/issues/344)). They replace the core column
of the estimate below:

| Item | MEASURED, core (27 fetched series) | The estimate it replaces |
|---|---|---|
| Vintage rows | 1,231,127 | about 0.3 million |
| `core.indicator_vintage`, table and indexes | 255 MB (`pg_total_relation_size`) | about 0.06 GB |
| Landing, backfill | 101 documents; 180 MB received, 16.8 MB stored (12.3 bytes per realtime period after JSONB and TOAST compression, 140 received) | about 0.03 GB |
| Backfill wall time | 24 s for the pilot's five series; 8 min 48 s for the other 22 (paced at 1 s between dismal calls) | not estimated |
| dismal's installed size | 227 MB (`/opt/dismal`) | UNVERIFIED |

- **Why the rows are four times the estimate:** NFCI alone holds 943,056 rows, 77% of
  the table. The Chicago Fed re-estimates the whole weekly index every week, so each
  of its vintages restates decades. The estimate's "2.5 rows per weekly observation"
  (ICSA) does not hold for it. Without NFCI the other 26 series hold 288,071 rows,
  near the estimate.
- **The host has room:** the database moved to its own 157 GB disk
  (`/var/lib/fafnir`, 31% used on 2026-12-13), and the root disk is 40% used.
- **Nightly growth** is not yet measured: EI-9's three nights record it.

## Estimate: vintage storage

T10Y3M, T10Y2Y and T10YFF are derived on read and store no rows (ADR 0033 §4).
`TOTALSL_PI` is also derived on read.

| Item | Core: 27 fetched series | With the 12 extended series | Basis |
|---|---|---|---|
| Vintage rows | about 0.3 million | about 0.5 million | 13 rows per monthly or quarterly observation (PAYEMS, an upper bound for most series), 2.5 per weekly observation, about 1 per daily observation (DFF) |
| Table and indexes | about 0.06 GB | about 0.1 GB | 171 bytes a row measured on fafnir's narrow facts (factor sizing), plus about 40 bytes for availability, release and landing references, plus `value_text` |
| Landing, backfill | about 0.03 GB | about 0.05 GB | about 103 bytes of JSON per realtime period, before JSONB and TOAST compression |
| Landing, nightly | under 0.1 GB a year | under 0.15 GB a year | incremental reads from each series' watermark |
| Registry, classification, calendar, audit | under 0.01 GB | under 0.01 GB | thousands of rows |

## Estimate: composites

Composites are stored as change-only `derived` vintages (ADR 0033 §5). A composite is
recomputed on each date a member gains a vintage.

- **As-of dates.** About 40 a year per composite: roughly one release date per member a
  month, and members share release dates. Since ALFRED's coverage this gives about
  1,000 to 2,000 as-of dates per composite. A full backfill from 1960 by lag rule adds
  dates, but most of them change few rows.
- **Rows changed per as-of date.** A revision to month m changes the index level at
  every month after m, because the index is cumulated. An ordinary release revises the
  last two or three months, so it changes those months and the new one, about 4 rows.
  An annual or benchmark revision can change decades, so up to about 800 rows.
- **Upper bound.** 3 composites × 2,000 as-of dates × 4 rows, plus about 20 benchmark
  rewrites a year × 800 rows × 3 composites since coverage, gives about 0.5 to 1 million
  rows, or about 0.1 to 0.2 GB. This is the most uncertain line in this report, and the
  pilot measures it.
- **If it runs large:** store the composite's monthly change rather than its level. A
  revision then changes only the months it touches, and the level is cumulated on read.
  That is a derivation-version decision, made at EI-13 on the pilot's measurement.

## Estimate: regime probabilities

ADR 0036 and fu's ADR 0012  store, per run, only the filtered
probability of the reference month: 2 rows per run.

- Runs happen only on days a composite gained a vintage: about 40 to 60 a year.
- The historical backfill of the real-time path is one run per past as-of date, about
  1,000 to 2,000 runs.
- In total: a few thousand rows, under 0.01 GB. The run manifests in `core.regime_run`
  are larger than the probabilities, at a few KB each.

## Compute and memory

| Step | Estimate | Basis |
|---|---|---|
| Loader, per series | well under 0.2 GB of memory | one series' response at a time |
| Nightly load | about 30 dismal calls, minutes | under FRED's 120 requests a minute (DOCUMENTED in dismal; live UNVERIFIED) |
| Backfill, core | under an hour of requests | 27 series, each a few chunked requests (dismal ADR 0022) |
| Composite update, nightly | seconds | three composites, 800 months, only on release days |
| Composite backfill | minutes | about 2,000 as-of dates × 3 composites |
| Regime run (fu), nightly | seconds to a minute | one Markov-switching fit on about 800 monthly observations; UNVERIFIED until fu's EI-14 times it |
| Regime backfill (fu) | about 1,000 to 2,000 fits; UNVERIFIED, timed at EI-14 | fu runs on the host after the factor step (fafnir ADR 0029) |

## Against the volumes, stacked on the factor platform

| Volume | Factor platform projection ([its sizing](factor-platform-sizing.md)) | This project | Recommendation |
|---|---|---|---|
| Data, 79 GB | about 42 to 47 GB | +0.2 GB core; about +0.4 GB with composites at their upper bound | No change |
| Backup, 79 GB | about 60 to 65 GB; grow to about 120 GB within a year | +0.2 to 1 GB in 14 dumps | No change beyond the factor platform's own recommendation |
| Root, 38 GB at 79% | +1 GB for fu; "clear space before M10" | +0.2 GB for dismal's environment and cache (UNVERIFIED size) | No growth. The root disk is the only pressure point, so dismal's install and cache must have a bound |

## What the pilot measures

At the EI-8 pilot review, the operator records:

- `df -h` and `free -h` on the host;
- rows and bytes (`pg_total_relation_size`) of the vintage and landing tables after
  six series, scaled to 27;
- the backfill's wall time per series;
- the landing bytes per realtime period after JSONB compression;
- dismal's installed size.

`fafnir indicators pilot-review` reports the middle three from the warehouse, and
this report's estimates beside them
([operations.md](../operations.md#fafnir-indicators-pilot-review)). The scale-up is
linear: each table's rows and bytes × 27 ÷ the series it holds. The first and the
last are the shell's, recorded beside its output.

At EI-13 and EI-14 the operator measures the composite and regime rows actually stored.
Each measurement replaces its estimate in this report, labelled MEASURED.
