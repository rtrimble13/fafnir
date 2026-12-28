# Factor platform: fafnir's roadmap

- Status (2026-12-28): **built through M10's fafnir side; version 4's full history is
  loaded.** Every milestone before M9 is built and released (3.13.0 to 3.23.0). Treasury
  rates and the classification history are loaded and kept current nightly. `fu`'s
  industry census passed the M0b coverage gate on 2026-12-16 (335 of 335 month-ends from
  1999, lowest 99.88%); the owner's M0b sign-off is not recorded. `us_equity_v1`
  version 4, published on 2026-12-21, is loaded as 28 yearly runs, 1999-01-04 to
  2026-12-23. The review of its diagnostics found Symantec's market cap 54 times too large
  until 2011 (#515); it was repaired, and the history recomputed on the host
  (`fu-host backfill-history --recompute`, #503; fu 0.31.0) and loaded, on 2026-12-27.
  The owner's review of the new diagnostics is next (#512). No version
  is in production and the nightly unit is not installed. M12's documentation is written
  (#508 to #511); the checks on real data are in the
  [validation page](../factors/validation.md) (#512). Each milestone ends with a reviewed
  pull request and an update to the status column here.
- Project: Operation Fafnir, the factor expansion. The whole project, across four
  repositories, is in the [master roadmap](operation-fafnir-master-roadmap.md).
  This document is fafnir's part.
- Decisions: ADRs [0023](../adr/0023-factor-data-platform.md) to
  [0029](../adr/0029-factor-pipeline-operations.md).
- Companions: the [test strategy](factor-platform-test-strategy.md) and the
  [sizing report](factor-platform-sizing.md).

## Contents

- [What fafnir builds](#what-fafnir-builds)
- [Requirement IDs](#requirement-ids)
- [Milestones](#milestones)
- [P1 — Host readiness](#p1--host-readiness)
- [M0a — Treasury rates in fafnir](#m0a--treasury-rates-in-fafnir)
- [M0b — Point-in-time classification history](#m0b--point-in-time-classification-history)
- [M2 — Factor schema foundations](#m2--factor-schema-foundations)
- [M3 — Bulk point-in-time panel reads](#m3--bulk-point-in-time-panel-reads)
- [M6 — Loader, store and DQ checks](#m6--loader-store-and-dq-checks)
- [M7 — The duk factor API](#m7--the-duk-factor-api)
- [M8 — Diagnostics storage](#m8--diagnostics-storage)
- [M9 — Backfill](#m9--backfill)
- [M10 — Daily automation and the operations skill](#m10--daily-automation-and-the-operations-skill)
- [M12 — Documentation and handover](#m12--documentation-and-handover)
- [Later](#later)

## What fafnir builds

`fu` (repository `rtrimble13/fu`) computes a Barra-style factor model: on each
trading day it takes every stock's exposures to a set of factors as given and
runs one regression across stocks to estimate that day's return to each factor.
fafnir supplies the model's inputs, stores its outputs with lineage, checks them,
and serves them through `duk`.

Terms used below:

- **Descriptor**: a raw characteristic of a security on a date (book-to-price,
  twelve-month return), before any standardization.
- **Exposure**: a descriptor after winsorizing and standardizing, the number the
  regression uses. *Transformed* is the standardized value; *neutralized* is the
  value after the model removes the part explained by other factors.
- **Estimation universe (ESTU)**: the liquid common stocks the regression is run
  on. The **coverage universe** is the wider set that gets exposures.
- **Run**: one execution of `fu` for a model version over a date range. Its
  **artifact** is the directory of Parquet files and a manifest it writes.
- **Point in time (PIT)**: using only what was known on the date in question.

## Requirement IDs

The project's requirements, cited by ID in every milestone:

| ID | Requirement |
|---|---|
| R1 | A Barra-style cross-sectional factor model |
| R2 | fafnir stores security-level exposures: raw, transformed, neutralized, model version, point-in-time lineage |
| R3 | fafnir stores factor returns |
| R4 | fafnir stores factor-mimicking index levels |
| R5 | `fu` is built |
| R6 | Lineage from any stored value to its source rows, code version and configuration |
| R7 | `duk` serves factor data |
| R8 | Statistical diagnostics for the exposure model and the return model |
| R9 | Factors can be added and removed at any time |
| R10 | Complete documentation, including a data dictionary |
| R11 | Automation; agents build and operate |
| R12 | Tests designed thoughtfully, not excessively |
| R13 | A roadmap and ADRs in every affected repository |
| R14 | `fu` scaffolding as a standalone repository |
| R15 | Skills: six analysis skills in alpha-tango; add-factor and retire-factor in `fu`; daily factor operations in fafnir |
| R16 | Out of scope: options data, and the dorq validation |

## Milestones

| ID | Milestone | Depends on | R-IDs | Status |
|---|---|---|---|---|
| P1 | Host readiness (operator) | — | R11 | done: 4 vCPU / 7.6 GiB; FRED and EDGAR reached from the host; backup volume 158 GB and data volume 157 GB (`/var/lib/fafnir` on `/mnt/fafnir-data` since 2026-12-11), root disk 47% used; the API service restarted after each release |
| M0a | Treasury rates in fafnir | P1 | R1, R6, R10 | built 3.14.0; loaded, nightly (FRED through `dismal`) |
| M0b | Point-in-time classification history | P1 | R1, R2, R6, R10 | built 3.17.0 (fixes to 3.33.1); backfill complete 2026-12-11; map `ff49-v1` loaded; coverage gate passed 2026-12-16 (`fu industries census`, lowest 99.88%); 3 of 5 nightly sessions; the pilots have run on it; the sign-off is not recorded |
| M2 | Factor schema foundations | — | R2, R3, R4, R6, R9 | built 3.13.0 (0049); applied; `us_equity_v1` versions 1 to 4 registered |
| M3 | Bulk point-in-time panel reads | M0a, M0b | R5, R6, R7 | built 3.18.0 (`panel_bars` 3.23.0) |
| M4b | The estimation universe's attributes (fafnir's half) | M0b, M3 | R1, R2, R6, R7, R11 | built 3.20.0 |
| M6 | Loader, store and DQ checks | M2; the artifact contract from `fu` M5 | R2, R3, R4, R6, R11, R12 | built 3.19.0 (fixes to 3.82.1); has loaded the pilots and version 4's full history |
| M7 | The duk factor API | M6 | R7, R10 | built 3.21.0; serves the loaded history; the API service still needs `FAFNIR_FACTOR_STORE` for stock-level reads (#512) |
| M8 | Diagnostics storage (fafnir's part) | M6; `fu` M8 | R8 | built with M6 (`factor.diagnostic`, 3.19.0) |
| M9 | Backfill (fafnir's part) | M0b reviewed, M6, M8 | R2, R3, R4, R6 | in progress (2026-12-28): the map, the universe read (#474), the 4 GB cap (#476), the pilot load fixes (#478, #479) and the lock and window (#482); the pilots reviewed; version 4's full history loaded, 1999 to 2026 (#503), and reviewed; the price fault the review found repaired (#515) and the history recomputed and loaded again (2026-12-27). Next: the owner's review of the new diagnostics, production, and the measurement report |
| M10 | Daily automation and the operations skill | M9 | R11, R15 | fafnir's side built 3.22.0; timer not installed |
| M12 | Documentation and handover (fafnir's part) | all | R10, R13 | in progress (2026-12-25): the guide, the dictionary check, the validation page and this roadmap written (#508 to #511); the sign-off is #512 |

M1, M4, M5 and most of M8 are `fu`'s; M11 is alpha-tango's. They are in the
master roadmap.

Every milestone that adds a migration is at least a minor release
([releasing.md](../releasing.md)). Migration numbers are taken when the pull
request is opened; `sql/migrations/` shows the next free one.

---

## P1 — Host readiness

**Scope.** Operator actions on the warehouse host that later milestones assume.
None is code in this repository. R-IDs: R11.

| Action | Why | Needed by |
|---|---|---|
| Rescale the server to 4 vCPU / 8 GB, disks unchanged | The host has 2 vCPU and 3.7 GiB and is swapping; PostgreSQL is configured for 8 GB (ADR 0029) | M9; advisable before M0b's backfill |
| Restart the `fafnir-api` service | On 2026-12-02 the API answered as 3.10.0 while the installed CLI was 3.12.1, so it is serving older code | M3, M7 |
| A FRED API key in `dismal`'s configuration; `dismal` installed, pinned by version | ADR 0027 | M0a |
| Outbound HTTPS from the host to `api.stlouisfed.org` and `www.sec.gov` | ADR 0027, ADR 0028 | M0a, M0b |
| Grow the backup volume from 80 GB to about 120 GB | It reaches about 80% once the factor store is copied beside the dumps ([sizing report](factor-platform-sizing.md)) | within a year of M9 |
| Free space on the root disk (79% used) | Headroom for a second virtual environment (`fu`) | M10 |

**Exit criteria.** `nproc` and `free -h` show the new size; `duk` over the API
reports the installed version; `dismal fred data DTB3` returns rows on the host;
`curl -I https://www.sec.gov/Archives/edgar/full-index/` succeeds from the host.

---

## M0a — Treasury rates in fafnir

**Status: loaded and kept current nightly** (the table's M0a row). The 2026-12-02
paragraph below is the build record.

**Status (2026-12-02): built in v3.14.0, not yet loaded.** Migration 0050, the
client, the loader, `duk yc -S db`, the `rates` read, the MCP tool, the three DQ
checks and their documentation are in and tested against synthetic `dismal` output
on a local PostgreSQL. No request has reached FRED from this code. The exit
criteria below are the operator's first load (P1) and are all still open.

As built, where it departs from the plan below (each recorded in
[ADR 0027's amendment](../adr/0027-treasury-rates-from-fred.md#amendment-2026-12-02-what-m0a-built)):

- `rf_return` is the bill's holding return, `(1/P)^(days/91) − 1` with
  `P = 1 − rate_pct/100 × 91/360`, not `rate_pct / 100 / 360 × days`.
- `core.economic_observation` has a `vintage_source` column (`observed` or
  `estimated`): FRED's API does not give the day a past value was first published,
  so a backfilled value's vintage is the next weekday after its date.
- The twelve series are inserted by the migration, not by `sql/seeds`.
- `mart.fn_risk_free` also returns `series_code`, `vintage_source` and
  `rate_carried`; there are two more mart views, `mart.v_treasury_rate_vintage`
  (every vintage; what the functions read) and `mart.v_treasury_rate_state` (what
  the lineage block reports).
- The loader reads from ten days behind each series' own last observation, not
  from one endpoint watermark; the watermark records the date every series has
  reached. A series that holds nothing is read whole. Flags: `--estimate-vintage`
  and `--json` were added.
- `rate_gap` is one flag per stretch of missing sessions inside a series' span
  (`warn` up to five sessions, `info` beyond), not one per session after two
  business days; `rate_stale` does not judge a series that holds nothing; the
  loader quarantines a non-rate as `rate_rejected`.
- The `rates` read returns rows and a lineage dict. Arrow tables and the
  `duk panel rates` command are M3's, with `pyarrow`.
- `duk yc -S db` falls back to FMP's curve, with a note on stderr, until the
  warehouse holds rates. It gained `--as-of`.

**Scope.** A stored Treasury curve and a daily risk-free return, loaded nightly
from FRED through `dismal`, read by `duk yc -S db` and by `fu`. Decision:
[ADR 0027](../adr/0027-treasury-rates-from-fred.md). R-IDs: R1, R6, R10, R11.
Depends on: P1 (key, `dismal`, outbound access).

### Tables (one migration)

`core.economic_series` — one row per series.

| Column | Type | Notes |
|---|---|---|
| `series_id` | BIGINT identity, PK | |
| `source` | TEXT NOT NULL | `fred` |
| `series_code` | TEXT NOT NULL | `DTB3`, `DGS10`, …; unique with `source` |
| `title` | TEXT NOT NULL | as the source gives it |
| `units` | TEXT NOT NULL | `percent_per_annum` |
| `frequency` | TEXT NOT NULL | `daily` |
| `quote_convention` | TEXT NOT NULL, CHECK | `bank_discount_act360` (bills, `DTB3`) or `cmt_bond_equivalent` (`DGS*`) |
| `tenor_months` | INTEGER | 1, 3, 6, 12, … 360; NULL for a series with no tenor |
| `yc_tenor` | TEXT | the name `duk yc` prints: `month1`, `month3`, `month6`, `year1`, … `year30`; NULL for `DTB3` |
| `is_risk_free` | BOOLEAN NOT NULL DEFAULT false | exactly one row true (partial unique index); `DTB3` |

`core.economic_observation` — one row per series, date and vintage.

| Column | Type | Notes |
|---|---|---|
| `series_id` | BIGINT FK | |
| `obs_date` | DATE NOT NULL | the day the rate describes |
| `vintage_date` | DATE NOT NULL | the day the source first published this value |
| `value` | NUMERIC | NULL where the source reports a non-trading day explicitly; such rows are not stored |
| `source` | TEXT NOT NULL | |
| `ingestion_run_id` | BIGINT FK → `ops.ingestion_run` | |
| `loaded_at` | TIMESTAMPTZ NOT NULL DEFAULT now() | |
| PK | `(series_id, obs_date, vintage_date)` | a revision is a new row, never an update |

Seed (`sql/seeds/`): the twelve series of ADR 0027 with their conventions.

Mart objects:

- `mart.v_treasury_rate(series_code, yc_tenor, tenor_months, obs_date, value,
  vintage_date)`: the latest vintage of each observation.
- `mart.fn_treasury_rate_as_of(as_of date)`: the same, restricted to vintages
  published on or before `as_of`.
- `mart.fn_risk_free(start date, end date)`: one row per session of
  `ref.trading_calendar`: `trade_date`, `rate_pct` (the latest `DTB3` observation
  whose `vintage_date` is before `trade_date`), `rate_obs_date`, `vintage_date`,
  `days` (calendar days from the previous session to this one) and
  `rf_return = rate_pct / 100 / 360 × days`. Each session's return uses a rate
  already published when the session opened.

Grants follow migration 0001's pattern: `fafnir_ingest` writes `core`; the marts
are readable by every read tier.

### Loader

1. `src/fafnir/sources/fred.py`: runs `dismal fred data <CODE> --start … --json`
   (and its vintage option on a first load), parses rows into
   `(obs_date, value, vintage_date)`. No database import (ADR 0017). A missing
   `dismal` or key raises an error naming it.
2. `src/fafnir/ingest/rates.py`, on the pattern of `ingest/daily_price.py`: for
   each series in `core.economic_series`, read from the watermark (less a
   ten-day overlap, to catch revisions), validate (a date, a finite number,
   percent in a plausible range), `COPY` to a temporary table, insert rows whose
   `(series_id, obs_date, value)` is new with today's vintage, record
   `ops.ingestion_run` through `RunLog`, advance
   `ops.load_watermark('fred', 'rates', 0)`.
3. CLI: `fafnir ingest rates [--series CODE] [--since DATE] [--backfill]
   [--dry-run]`. `--backfill` loads each series from its first observation.
4. `scripts/daily_update.sh`: `upkeep fafnir ingest rates`, before
   `db refresh-marts`. A failure is reported and does not stop the night.

### Readers

- `duk yc -S db`: reads `mart.v_treasury_rate` (and the as-of function with
  `--as-of`), pivoted to the columns `yc` prints today. `--zero-rates`,
  `--tenors`, `--key-rates` and `--interval` work on it as they do on FMP's.
- `rates` in `duk.datasource.db`: the bulk read of ADR 0025, served by
  `mart.fn_risk_free` and `mart.v_treasury_rate`, with a lineage block.
- MCP: `treasury_rates` in the read profile.

### DQ checks

| Check | Flags |
|---|---|
| `rate_gap` | a session with no observation for a series once two business days have passed (bond-market holidays that are equity sessions are accepted by rule, listed in the playbook) |
| `rate_out_of_range` | a value below −1 or above 25 percent, or a one-day change above 1.5 points |
| `rate_stale` | a series whose latest observation is more than five sessions old |

### Tests

Integration tests on a seeded Postgres: a revision becomes a second vintage and
the as-of function returns the first on the earlier date; `fn_risk_free` never
uses a rate published on or after the session; the day-count over a weekend;
`duk yc -S db` against the same fixture over a DSN and over the API. The client is
tested on recorded `dismal` output.

### Documentation

Data dictionary (both tables, the views, the checks catalogue); `duk.md` (`yc`
from the warehouse); `ingestion.md`; `operations.md` (first load, a missing key);
`install_hetzner.md` (`dismal`, the FRED key); DQ playbooks for the three checks.

### Exit criteria

- The twelve series are loaded on the host from their first observation, and the
  nightly has added to them for five consecutive sessions without a flag.
- `duk yc -S db -n 5` prints the curve; `mart.fn_risk_free` returns a row for
  every session from 1998-01-02.
- The risk-free return for 2024 compounds to within 10 basis points of the
  holding return of a 91-day bill bought at the 3-month bill's published annual
  average discount, `(1 / (1 − d̄/100 × 91/360))^(365/91) − 1` (a return against a
  return; the average discount itself is about 28 points lower for 2024 by
  convention alone). Passed on the host's backfill, 4.4 points (ADR 0027).

---

## M0b — Point-in-time classification history

**Status (2026-12-16): the coverage gate passed.** `fu industries census` (fu 0.14.0,
commit 67cea7a, model `us_equity_v1@1`) ran on the host from 2026-12-14 19:12 to
2026-12-16 13:28 UTC: 335 month-ends, 1999-01 to 2026-11, none below 95% of the
estimation universe's market cap classified, lowest 99.88% (2014-08-29), carried
back at most 0.12%. It read French's file by the same sha256 as `ff49-v1`. Left:
nightly sessions 4 and 5 on the company index (2026-12-17 and 12-18; 12-12, 12-15
and 12-16 succeeded, runs 2018, 2050 and 2080) and the owner's sign-off.

**Status (2026-12-11): loaded; the review is in progress.** The backfill read 1993 Q1
to 2026 Q3 (run 1999, 2026-12-11). EDGAR's quarterly indexes for 2012 Q2 to Q4 are
empty, and those quarters were read from the daily indexes (#402, run 2001). From
2026-12-07 EDGAR publishes only the daily `company` index (#407, run 2003 re-read
12-07 to 12-10). The history holds 31,636 intervals for 20,397 securities (4,603
carried back). The industry map `ff49-v1` is French's published `Siccodes49.txt`
(5,054 codes, 49 industries). Four codes in the history are outside it (6189, 9995,
3990, 0900; 226 intervals), for `fu`'s grouping to place. The exit criteria
still open are five nightly sessions on the company index (from 2026-12-11), the
review and its sign-off.

**Status (2026-12-03): built in v3.17.0, not yet loaded.** Migration 0052, the EDGAR
client, the loader, `fafnir classification show` and `map load`, the
`classification` read, six DQ checks and their documentation are in and tested on a
local PostgreSQL against a fake EDGAR, with the parsers held to public headers and
indexes recorded on 2026-12-03 (33 requests, including the oldest and newest 10-K
header of each company in ADR 0028's table). No backfill has run, no map version is
loaded, and the review below has not happened: every exit criterion is open.

As built, where it departs from the plan below (each recorded in
[ADR 0028's amendment](../adr/0028-point-in-time-classification-from-edgar.md#amendment-2026-12-03-what-m0b-built)):

- **No `ff49-v1` seed.** The build could not reach Kenneth French's data library, and
  the SIC ranges are not typed in from memory. `ref.industry_map_version` records
  each version's file, sha256 and provenance (`published`, `grouped`, `draft`);
  `fafnir classification map load` reads French's `Siccodes49` file (or a CSV for
  `fu`'s grouping). Loading the published file was an operator step before M9; it
  was loaded on 2026-12-11 (`ff49-v1`, 5,054 codes, sha256 5d0c29b0…c24827f), and
  the parser read it unchanged.
- **No overlap is a deferred constraint trigger**, not an exclusion constraint
  (`btree_gist`; the warehouse runs no extension).
- **`fn_classification_as_of` does not return `valid_to`.** The interval's end is
  known only after the date; a test caught the as-of answer carrying it.
- `header_layout` has a third value, `none`, and `0000` reads as no code. The 1994
  layout is the code alone (`3571`), not a code inside a description.
- Headers are read by range request and the read stops at the header's end tag
  (`</SEC-HEADER>` or `</IMS-HEADER>`, up to 64 kB). Measured: EDGAR honours the range
  only when the request accepts gzip, so a stop-early read is needed either way.
- The code is read from the header block of the CIK the index listed the filing
  under; a Form 144 names an issuer and an individual.
- Quarterly indexes are read as `form.gz` (5.7 MB against 57 MB for 2024 Q1).
- A day's headers that disagree change the code only if none shows the code in
  force (`build_intervals`).
- Nightly: per CIK, a filing is read when the quarter has no header for it yet, or it
  is a report and the quarter has none; the build step rebuilds the touched CIKs from
  landing rather than "extending or splitting" intervals.
- Six checks, not four: `classification_coverage_low` (under 90% of the coverage
  universe classified today) and `classification_disagrees` (today's filed code
  against Sharadar's row, `info`) were added.
- The read is `duk.datasource.db.classification` (intervals, or as of a date, with a
  lineage block); ADR 0025's `panel_classification` and its Arrow form are M3's.
- 136 quarters from 1993 Q1 to 2026 Q4, not 110.

**Scope.** For every security with a CIK, the history of its SEC-assigned SIC
code, read from EDGAR filing headers; a versioned map from SIC to model
industries; a point-in-time read; a nightly step that keeps it current. Decision:
[ADR 0028](../adr/0028-point-in-time-classification-from-edgar.md). R-IDs: R1, R2,
R6, R10. Depends on: P1 (outbound access to `www.sec.gov`). **The factor backfill
(M9) does not start until this milestone's review is signed off.**

### Tables (one migration)

`landing.edgar_filing_header` — what was read, kept so the history can be rebuilt
without fetching again.

| Column | Type | Notes |
|---|---|---|
| `cik` | TEXT NOT NULL | ten digits, zero-padded |
| `accession_no` | TEXT NOT NULL | PK with `cik` |
| `form_type` | TEXT NOT NULL | |
| `filing_date` | DATE NOT NULL | from the index |
| `sic_code` | TEXT | four digits; NULL when the header has none |
| `sic_description` | TEXT | as written in the header |
| `header_layout` | TEXT NOT NULL | `bracketed` (the code in `[nnnn]`) or `legacy` (mid-1990s headers, the code inside the description) |
| `fetched_at` | TIMESTAMPTZ NOT NULL | |
| `ingestion_run_id` | BIGINT FK | |

`core.security_classification_history` — intervals.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT FK → `core.security` | |
| `scheme` | TEXT NOT NULL, CHECK | `sic` |
| `code` | TEXT NOT NULL | |
| `valid_from` | DATE NOT NULL | inclusive: the filing date at which the code first appears, or the first trade date for a carried-back interval |
| `valid_to` | DATE | inclusive; NULL = open |
| `knowledge_source` | TEXT NOT NULL, CHECK | `filed` or `carried_back` |
| `source` | TEXT NOT NULL | `edgar` |
| `source_ref` | TEXT | the accession number that established the interval |
| `ingestion_run_id` | BIGINT FK | |
| PK | `(security_id, scheme, valid_from)` | plus an exclusion constraint: no overlapping intervals per security and scheme |

`ref.industry_map` — SIC to model industries, versioned.

| Column | Type | Notes |
|---|---|---|
| `map_version` | TEXT NOT NULL | e.g. `ff49-v1` |
| `scheme` | TEXT NOT NULL | `sic` |
| `code` | TEXT NOT NULL | PK with `map_version`, `scheme` |
| `ff49_code` | SMALLINT NOT NULL | Fama-French 49-industry number, by the published SIC ranges |
| `ff49_name` | TEXT NOT NULL | |
| `model_industry` | TEXT NOT NULL | about 30 groups; the grouping is proposed by `fu` from ESTU counts in M4 and stored here as a new `map_version` |

Mart objects: `mart.v_classification_history` (the intervals, without lineage
columns); `mart.fn_classification_as_of(as_of date, map_version text)` returning
`security_id, sic_code, ff49_code, model_industry, valid_from, knowledge_source`.

### Loader

`src/fafnir/sources/edgar.py` (no database import): a declared User-Agent from
configuration (`[edgar] user_agent`, required; the SEC rejects requests without
one), a throttle at 8 requests a second, retries with backoff on 429 and 5xx, and
two calls: fetch a quarterly or daily form index; fetch the first 8 kB of a
submission's `.txt` with a range request and parse the header.

Header parsing handles both layouts found in the 2026-12-02 sample:
`STANDARD INDUSTRIAL CLASSIFICATION:  SERVICES-PREPACKAGED SOFTWARE [7372]`, and
the mid-1990s form where the field holds the code or description without
brackets. A header that yields no four-digit code is stored with `sic_code` NULL
and counted.

`src/fafnir/ingest/classification.py`:

1. **Select.** For each quarter from 1993 Q1, read `form.idx`. Keep filings whose
   CIK belongs to a security in `core.security` or `core.vendor_security`. Per CIK
   and quarter, choose the first 10-K or 10-Q (and their variants), else the first
   filing of any form.
2. **Fetch.** Read each chosen header; write `landing.edgar_filing_header`. The
   watermark is `ops.load_watermark('edgar', 'filing-headers', 0)` holding the
   last completed quarter, so the job resumes.
3. **Build.** Per CIK, order headers by filing date; collapse runs of the same
   code into intervals; a new code opens an interval on its filing date and closes
   the previous one the day before. Map CIK to `security_id` (a CIK shared by
   share classes gives each the same history). Carry the earliest code back to the
   security's first trade date as a `carried_back` interval when trading precedes
   the first filing. Upsert `core.security_classification_history`.
4. **Nightly.** Read the day's `form.idx`, fetch headers for known CIKs, and
   extend or split intervals. An `upkeep` step in `scripts/daily_update.sh`.

CLI: `fafnir ingest classification --backfill [--from YYYYQn] [--to YYYYQn]`,
`--nightly`, `--rebuild` (step 3 from landing only, no fetching), `--dry-run`.
`fafnir classification show <SYMBOL>` prints one security's intervals.

Seed: `ref.industry_map` version `ff49-v1` with the Fama-French 49 SIC ranges;
`model_industry` equals the FF49 name until M4 supplies the grouped version.

### DQ checks

| Check | Flags |
|---|---|
| `classification_missing` | a security in the coverage universe with no interval covering today (info; the count is the coverage statistic) |
| `classification_unmapped` | a stored code absent from the current map version |
| `classification_flip` | a security whose code changes and changes back within four quarters (a likely header error; a person decides) |
| `classification_stale` | a live security with a CIK and no header read in six quarters |

### Tests

The header parser on recorded headers of both layouts, including the seven
companies in ADR 0028's table. Interval building on synthetic sequences: a change,
a change and reversal, a gap in filings, a carried-back start, two share classes
on one CIK. The no-overlap constraint. `fn_classification_as_of` on the day before
and the day of a change. The client's throttle and retry on a fake server. No test
calls the SEC.

### Documentation

Data dictionary; `ingestion.md` (the EDGAR source, fair-access rules);
`operations.md` (running the backfill over several nights, resuming, a rebuild);
`fundamentals.md` (a note that the panel's sector is still today's, and where the
history is); playbooks for the four checks.

### Review (the gate before M9)

A report for the owner, produced from the loaded data
(`scripts/classification_review.sql`, 3.40.0; how to run and read it is in
[operations.md](../operations.md#the-review-before-the-factor-backfill)). The 95% gate
below is measured on `fu`'s estimation universe by `fu industries census` (fu 0.13.0),
since fafnir cannot compute that universe:

- coverage by year: securities in the coverage universe with a `filed` interval,
  with a `carried_back` interval, and with none, by count and by market cap;
- the number of code changes per year, and the 50 largest by market cap, for a
  reading by eye;
- headers with no parseable code, by year and layout;
- unmapped codes;
- twenty changes checked by hand against the companies' histories.

### Exit criteria

- The backfill has completed from 1993 Q1 to the current quarter; the nightly has
  run for five sessions.
- At least 95% of estimation-universe market cap on every month-end from 1999 has
  a `filed` or `carried_back` interval. If the measured figure is lower, the
  shortfall and its cause are reported to the owner before M9, not worked around.
- The owner has signed off the review.

---

## M2 — Factor schema foundations

**Status: built** (migration 0049, fafnir 3.13.0). The migration is applied to
production by the operator with `fafnir db migrate`, as every migration is
([operations.md](../operations.md#applying-migration-0049)). What was built departs
from the sketch below in four places, each recorded where it was decided:

- `factor.current_run` is one row per model and session, unique on the pair, not a
  date range with an exclusion constraint. A range constraint needs the
  `btree_gist` extension and the warehouse runs none (migration 0049's header).
  `model_id` NULL is the descriptor set.
- `factor.model_factor` gained `definition_version`: the factor definition a model
  version was published with. `factor_def` carries only the library's current one.
- `config_hash` is the hash of the model document (family, start date,
  configuration and the factor list), not of `config` alone, so that a changed
  factor set is a changed hash ([operations.md](../operations.md#the-model-hash)).
- Triggers freeze a model version once it leaves `draft`; `model_def.status` and
  `run.superseded_at`, `factor_def.updated_at` and `index_def.created_at` were
  added; `mart.v_factor_current_run` joins the nine views listed.

The registry file's shape and the manifest's are in
[`doc/schemas/`](../schemas/README.md).

**Scope.** The `factor` schema's tables, its roles and grants, the Parquet store's
layout and configuration, and the manifest schema, on a development database
first. No data. Decisions: ADRs 0023, 0024, 0026. R-IDs: R2, R3, R4, R6, R9.
Depends on: nothing; it can run beside M0a and M0b.

### Tables (one migration, with a `.down.sql`)

All model outputs are `double precision`. Every table has a grain COMMENT.

`factor.factor_def` — the factor library.

| Column | Notes |
|---|---|
| `factor_id` BIGINT identity PK | |
| `code` TEXT UNIQUE | `size`, `momentum_12_1`, `ind_banks`, `market` |
| `name`, `description` TEXT | |
| `factor_family` TEXT CHECK | `market`, `industry`, `style`, `technical`, `fundamental`, `statistical` |
| `definition_ref` TEXT | the `fu` module path of the implementation |
| `definition_version` TEXT | |
| `inputs` JSONB | the bulk reads and line items it depends on |
| `lookback_sessions` INTEGER | |
| `first_observed_date` DATE | the first date the factor is fully observed, not imputed |
| `status` TEXT CHECK | `research`, `candidate`, `active`, `deprecated`, `retired` |
| `created_at`, `retired_at` TIMESTAMPTZ | |

`factor.model_def` — one row per model version; immutable once published.

| Column | Notes |
|---|---|
| `model_id` BIGINT identity PK | |
| `name`, `version` TEXT | unique together; `us_equity_v1`, `1` |
| `model_family` TEXT CHECK | `barra_xs`, `statistical_pca` (reserved) |
| `config` JSONB | the full configuration: ESTU rule, weighting, constraints, transformation parameters, delisting rule, risk half-lives, industry `map_version` |
| `config_hash` TEXT UNIQUE | sha256 of the canonical configuration |
| `start_date` DATE | |
| `status` TEXT CHECK | `draft`, `published`, `production`, `superseded`; a partial unique index allows one `production` per `name` |
| `created_at`, `published_at` TIMESTAMPTZ | |

`factor.model_factor` — `model_id`, `factor_id` (PK together), `role`
(`market`, `industry`, `style`), `position` (the column order used in packed
arrays and Parquet), `orthogonalize_against` (factor ids, ordered),
`descriptor_weights` JSONB.

`factor.run` — one row per promoted run.

| Column | Notes |
|---|---|
| `run_id` UUID PK | generated by `fu` |
| `model_id` FK | NULL for a descriptor-only run |
| `run_type` TEXT CHECK | `daily`, `backfill`, `research` |
| `date_from`, `date_to` DATE | |
| `fu_version`, `fu_git_sha`, `config_hash` TEXT | |
| `inputs` JSONB | the lineage blocks of the bulk reads (ADR 0025) |
| `manifest` JSONB | the manifest as loaded |
| `artifact_sha256` TEXT | of the manifest file |
| `row_counts` JSONB | |
| `status` TEXT CHECK | `promoted`, `superseded` |
| `host` TEXT, `started_at`, `finished_at`, `loaded_at` TIMESTAMPTZ | |
| `ingestion_run_id` FK → `ops.ingestion_run` | the load that promoted it |

`factor.partition` — the register of Parquet files: `partition_id` PK,
`run_id` FK, `dataset` (`descriptor`, `exposure`), `model_id` (NULL for
descriptors), `year`, `path` (relative to the store), `sha256`, `row_count`,
`date_from`, `date_to`, `columns` JSONB, `is_current` BOOLEAN.

`factor.current_run` — which run is current for a model and date:
`model_id`, `date_from`, `date_to`, `run_id`; an exclusion constraint forbids
overlapping ranges per model.

`factor.factor_return` — PK `(model_id, factor_id, trade_date)`: `factor_return`,
`std_error`, `t_stat`, `run_id`.

`factor.regression_stat` — PK `(model_id, trade_date)`: `n_obs`, `n_estu`, `r2`,
`adj_r2`, `condition_number`, `run_id`.

`factor.factor_covariance` — PK `(model_id, trade_date)`: `n_factors`,
`packed_upper` DOUBLE PRECISION[] (row-major upper triangle in `model_factor`
position order), `half_life_sessions`, `run_id`.

`factor.index_def` — `index_id` PK, `model_id`, `factor_id`, `method`
(`pure_factor` in v1), `base_date`, `base_level`.

`factor.index_level` — PK `(index_id, trade_date)`: `level`, `index_return`,
`run_id`.

`factor.diagnostic` — PK `(run_id, model_id, trade_date, scope, name, factor_id)`
with `trade_date` and `factor_id` nullable through a surrogate key: `scope`
(`exposure`, `return`, `risk`, `research`), `name`, `value`, `threshold`,
`breached` BOOLEAN.

Mart views (definer rights, never `security_invoker`; ADR 0009):
`mart.v_factor_def`, `mart.v_factor_model`, `mart.v_factor_run`,
`mart.v_factor_return`, `mart.v_factor_regression_stat`,
`mart.v_factor_covariance`, `mart.v_factor_index_level`,
`mart.v_factor_diagnostic`, `mart.v_factor_partition` (current files only).

### Other deliverables

- Schema creation with grants and default privileges for the four roles, tested
  by `test_migrations_least_privilege.py`.
- Configuration: `[factor] store_dir`, `artifact_dir`, `artifact_retention_days`
  in `etc/fafnirrc`.
- `doc/schemas/factor-manifest.schema.json`: the manifest's JSON Schema
  (ADR 0026 §2), version 1. `fu` vendors a copy; a test in each repository checks
  a fixture manifest against it.
- `fafnir factor registry sync <file>`: loads factor and model definitions from a
  file `fu` exports, refusing a change to a published model's configuration.

### Tests

Migration up and down; least privilege; the one-production-model and
non-overlapping-current-run constraints; the registry sync's refusal to edit a
published model.

### Exit criteria

- The migration applies and rolls back on a development database, and CI's
  migration tests pass.
- The data dictionary documents every table and column, and the docs gate passes.
- `fu`'s M1 scaffold validates a fixture manifest against the schema.

---

## M3 — Bulk point-in-time panel reads

**Status (2026-12-16): read on the host by `fu`'s census** (2026-12-14 to 16, about
7.6 minutes a month in all, at fafnir 3.42.1 with #429 and migrations 0063 to 0067).
The exit-criteria timings with `scripts/time_panel_reads.py` are still open.

**Status (2026-12-03): built in v3.18.0, not yet measured on the host.** Migration
0053, `duk.datasource.panels` and `duk panel`. The factor is read per row through
`mart.v_daily_price_adjusted`, not joined by range (migration 0020's rule on its
columns; measured at about 2 seconds a year). Departures and choices are
[ADR 0025's amendment](../adr/0025-bulk-point-in-time-panel-reads.md#amendment-2026-12-03-what-m3-built).
On a synthetic year, locally: one year of `panel_prices` for 5,300 securities in
34 to 36 seconds (450 MB peak), one session in 0.9 seconds; statements over four years
of quarterly versions in 6 to 7 seconds. Open: both exit-criteria timings on the host
(`scripts/time_panel_reads.py`).

**Scope.** The five bulk reads of
[ADR 0025](../adr/0025-bulk-point-in-time-panel-reads.md), each with a lineage
block, as library functions and a `duk panel` command. R-IDs: R5, R6, R7, R11.
Depends on: M0a (`rates`), M0b (`panel_classification`).

### Deliverables

| Read | New `mart` objects | Notes |
|---|---|---|
| `panel_prices(start, end, security_ids=None)` | `mart.fn_total_return_panel(start, end, ids[])`: per security and session, raw close, adjusted close, total return from the previous session's adjusted close, volume, and the market cap columns of `fn_daily_market_cap` | Set-based: the adjustment factor is joined by range, not looked up per row. Served a year at a time. A security's first session has a NULL return. The last trade of a delisted security is the last row; the delisting return is `fu`'s to impute. |
| `panel_statements(items, start, end)` | `mart.v_statement_item_versions`: the three `v_*_versions` views unpivoted to `(security_id, period_type, fiscal_date, item, value, version_no, known_from, known_to, knowledge_source)` for the requested items | Returns every version whose knowledge interval overlaps the range. Share counts stay in the share terms of `known_from` (ADR 0019); the read returns the split factors needed to restate them. |
| `panel_universe(start, end)` | `mart.v_security_universe`: lifecycle (first and last trade date, delisting date and reason, acquirer), exchange, issuer type and category from the feeding vendor, country, trading and reporting currency, share-class role | Columns that are today's state are named `*_current`. |
| `panel_classification(map_version)` | from M0b | Intervals, not a daily panel. |
| `rates(start, end)`, `calendar_days` | from M0a | |

- Each function returns `(pyarrow.Table, lineage: dict)`. The lineage block is
  built by one helper from a declared list of source relations per read.
- `duk panel prices|statements|universe|classification|rates -s … -e … -o DIR`
  writes Parquet and a `lineage.json` beside it; `--json` prints the lineage
  block.
- All five are registered as served reads. Over the HTTP API a request beyond a
  row estimate is refused with a message to use a DSN.
- `pyarrow` joins the runtime dependencies.

### Tests

Integration tests on the seeded Postgres: the total return across a split, a cash
dividend and a spin factor equals the hand-computed figure; a statement version
filed after the range's end is absent; the lineage block names the relations and
the highest `ingestion_run_id` actually present; the same read over a DSN and over
the API returns the same table. A timing test, not in CI, records the cost of one
year of `panel_prices` on the host for the sizing report.

### Exit criteria

- On the host, one year of `panel_prices` for every security returns in under
  60 seconds, and the three statements' key items for all history in under five
  minutes. These are the I/O side of the budgets in the
  [sizing report](factor-platform-sizing.md); if a read misses its figure, the
  cause is reported before M4 depends on it.
- `duk.md` documents the reads and the lineage block with runnable examples.

---

## M4b — The estimation universe's attributes (fafnir's half)

**Status (2026-12-03): built in v3.20.0, not yet run on the host.** Decision:
[ADR 0030](../adr/0030-estimation-universe-attributes-point-in-time.md), the owner's
option 2. R-IDs: R1, R2, R6, R7, R11. Depends on: M0b (the landed headers), M3 (the
read pattern). `fu`'s half is its ADR 0003 amendment (fu 0.4.0).

**Delivered.**

- Migration 0054: `mart.v_security_cik` (each security's CIK, the classification
  loader's rule), `mart.v_security_filing` (every landed header per security),
  `core.security_attribute_snapshot` with `mart.v_security_attribute_snapshot`.
- `duk.datasource.panels.panel_filings` in `fu`'s contract, and
  `panel_attribute_snapshots` in the layout of `fu`'s measurement script; both
  served over the API under the row limit, and in `duk panel`.
- `fafnir ingest attribute-snapshot` (change-only; `--date`, `--dry-run`, `--json`)
  as a nightly upkeep step after the classification, and the
  `attribute_snapshot_stale` check.
- The classification loader's quarter choice prefers 20-F, 40-F and 6-K as it
  prefers 10-K and 10-Q (ADR 0028, amendment).
- Manifest contract version 2 ([ADR 0026, amendment](../adr/0026-factor-outputs-load-from-run-artifacts.md)):
  `market_cap` in the exposure file and the cap-weighted mean checked; the
  `imputed` bit order stated; `config.artifact.transformed_rule` required. Version
  1 still loads. `fu`'s M8 `fu_diagnostics` input and undated diagnostic rows load
  as written.

**Exit criteria.** The first snapshot on the host records every security and the
second records only changes; `panel_filings` for a pilot year returns the landed
forms of the securities `fu` reads; the M9 pilot review includes the ESTU attribute
measurement (master roadmap, gates).

---

## M6 — Loader, store and DQ checks

**Status (2026-12-03): built in v3.19.0, not yet run on the host.**
`fafnir factor load`, `runs`, `verify` (with `--repair` and `--prune-superseded`),
`promote` and `purge`; the store (`fafnir.factor.store`); the nine checks; the
store's copy in the backups; the nightly retention step. No migration. The exit
criterion is met against `fu`'s own artifacts (`test/fixtures/factor`, from `fu`
M5): they load, a second load is a no-op, and every check passes on them.
Departures are in [ADR 0026's](../adr/0026-factor-outputs-load-from-run-artifacts.md)
and [ADR 0029's](../adr/0029-factor-pipeline-operations.md) amendments; the one to
act on was that the exposure file carried no market cap, so the cap-weighted mean of
`factor_standardization` was not checked. Closed in v3.21.0: fu 0.6.0 writes
contract version 2, the fixtures are its runs, the mean is always judged, and
version 1 is refused (ADR 0026, amendment 2026-12-04).

**Scope.** `fafnir factor load` and the commands around it, the Parquet store's
management, and the factor DQ checks. Decisions: ADRs 0024, 0026, 0029. R-IDs:
R2, R3, R4, R6, R11, R12. Depends on: M2, and a fixture artifact from `fu` M5.

### Deliverables

- `src/fafnir/ingest/factors.py` and `src/fafnir/factor/store.py`:
  validate → stage → check → promote (ADR 0026 §3), with the rename and its
  recovery (ADR 0024 §3).
- CLI:
  - `fafnir factor load <artifact-dir> [--dry-run] [--json]`
  - `fafnir factor runs [--model M] [--since D] [--json]`
  - `fafnir factor verify [--repair] [--json]`: the store against
    `factor.partition`; staging leftovers; an unfinished rename.
  - `fafnir factor purge --model M --version V [--dry-run] [--yes]`: removes a
    non-production version's security-level files under the retention rule. An
    operator command.
  - `fafnir factor promote --model M --version V [--dry-run] [--yes]`: makes a
    published version production. An operator command.
- The nine factor checks of ADR 0029 §5 in `src/fafnir/dq/checks.py`, run by the
  loader on staged data and by `fafnir dq run` on stored data; catalogue rows and
  playbooks.
- `scripts/backup_dump.sh` and `scripts/backup_offsite.sh` extended to copy
  published store files.
- Exit codes for `fafnir factor load`, with the same meanings as `fu`'s (its
  ADR 0010) so the nightly script reads one table: `0` loaded, or already loaded;
  `1` unexpected error, including a store or filesystem error; `2` usage error;
  `3` the artifact failed validation (manifest, checksum, schema, registry);
  `4` a DQ check failed on the staged data. `fu`'s own codes go on to `5`
  (a diagnostic threshold was breached) and `6` (a reproduction did not match).
- The artifact the loader accepts is exactly the contract of ADR 0026 §1:
  `manifest.json` with `contract_version` 1, `descriptor/year=YYYY/*.parquet`,
  `exposure/model=<name>.<version>/year=YYYY/*.parquet` (ADR 0026, amendment; the store keeps `model=<model_id>`), `factor_return.parquet`,
  `regression_stat.parquet`, `factor_covariance.parquet`, `index_level.parquet`,
  `diagnostic.parquet`.
- The nightly removes the store files of runs superseded more than 30 days ago
  (ADR 0026 §7), through `fafnir factor verify --prune-superseded`.

### Tests (the loader tests of the test strategy)

Idempotency (load twice, same state); atomicity (a failure injected at each step
leaves no visible change, and after a crash between commit and rename `verify
--repair` completes it); a tampered file is refused; a `run_id` reloaded with
different content is refused; the manifest contract against the shared schema;
each DQ check trips on a fixture built to trip it.

### Exit criteria

The golden fixture artifact from `fu` loads into the test database and store, a
second load is a no-op, and every DQ check passes on it.

---

## M7 — The duk factor API

**Status (2026-12-04): built in v3.21.0, not yet run on the host.** Migration 0055
(`mart.v_factor_model_config`, the configuration a reader needs to apply each style's
declared transformed-value rule), `duk.datasource.factors` (eight served reads),
`duk factor models|exposures|returns|specific|covariance|indices|runs|diagnostics`,
and the MCP tools `factor_models`, `factor_exposures`, `factor_returns`,
`factor_covariance`. Departures, in the [ADR 0026 amendment of
2026-12-04](../adr/0026-factor-outputs-load-from-run-artifacts.md): a migration where
the plan expected none; the store is found by `FAFNIR_FACTOR_STORE` or `[factor]
store_dir` on the serving host; a missing value is served as null; `duk factor runs`
gives each run's code and configuration lineage, its input lineage staying on the
operations tier; a model that declares no transformed-value rule has only its stored
styles' transformed exposures served. Also in v3.21.0: the fixtures are fu 0.6.0's
contract version 2 runs, version 1 is retired, and the load and the reads are
verified end to end on them (`market_cap` and every declared rule). Open on the
host: the exit criterion's development-store run, and the read timing on a year of
real exposure files.

**Scope.** Reads of factor data through `duk`, as library functions, a command
group, served reads over the HTTP API, and MCP tools. R-IDs: R7, R10. Depends on:
M6.

### Deliverables

`duk factor <noun>`, each with `--model NAME[@VERSION]` (default: the production
version), `--json`/`--csv`/`--table`, `-o`, and a provenance header naming the
model version, the as-of date and the run ids the rows came from:

| Command | Returns |
|---|---|
| `duk factor models` | the registry: factors, model versions, status, first observed dates |
| `duk factor exposures SYMBOL… \| --date D` | one or more securities across dates, or the whole cross-section on a date; raw descriptors with `--raw`; transformed and neutralized; industry; `in_estu`; imputation flags |
| `duk factor returns [--factor F] -s -e` | factor returns with standard errors and t-statistics; `--cumulative` |
| `duk factor specific SYMBOL… -s -e` | specific returns and specific risk |
| `duk factor covariance --date D` | the matrix, labelled; `--correlation` |
| `duk factor indices [--factor F] -s -e` | index levels and returns |
| `duk factor runs` | run records and their lineage |
| `duk factor diagnostics [--date D \| --run R]` | stored diagnostics and breaches |

- Security-level reads resolve files through `mart.v_factor_partition` and read
  them with pyarrow, pruning by year and by row-group statistics.
- `--exact` is not offered: these are floating-point estimates, and the help says
  so.
- MCP tools in the read profile: `factor_models`, `factor_exposures`,
  `factor_returns`, `factor_covariance`.
- `duk.md` gains a section with runnable examples; the data dictionary documents
  the Parquet columns as it does tables.

### Tests (the duk contract tests)

Against the golden fixture database and store, over a DSN and over the API: each
command's columns and provenance header; a security with an imputed exposure
shows its flag; a date before a factor's first observed date says so; an unknown
model or version is refused with the nearest names.

### Exit criteria

Every command returns from the fixture in CI and from the host's development
store; `portable` and alpha-tango can read exposures and factor returns for a
list of `security_id`s with no access but `duk`.

---

## M8 — Diagnostics storage

**Scope.** fafnir's part of diagnostics: storing the summaries `fu diagnose`
produces and exposing them. The diagnostics themselves are `fu`'s. R-IDs: R8.
Depends on: M6, `fu` M8.

**Deliverables.** `diagnostic.parquet` loaded into `factor.diagnostic` by the
loader; thresholds carried on each row so a breach is data;
`duk factor diagnostics`; the `factor_imputation_rate` and `factor_return_outlier`
checks reading them where they overlap.

**Exit criteria.** A fixture run's diagnostics load, and a row built to breach its
threshold appears in `duk factor diagnostics --breached`.

---

## M9 — Backfill

**Scope.** fafnir's part of loading the history: the store on the host, the
loads, and the measurements. The order is the master roadmap's: a one-year pilot,
a review, an independent audit of `fu`'s estimation code, then the full history
from 1999. R-IDs: R2, R3, R4, R6. Depends on: M0b signed off, M6, M8, P1's
rescale.

**Deliverables.**

- The migration applied in production (an operator step, proposed with its dry
  run); the store directory created with ownership and permissions.
- The pilot year loaded into the production database and store (no development
  store was made; the pilot versions were never production), with the DQ checks and
  diagnostics reviewed by the owner, and the ESTU attribute measurement
  ([ADR 0030](../adr/0030-estimation-universe-attributes-point-in-time.md)) reviewed
  with them: **the ESTU attribute measurement is reviewed before the full
  backfill**, and a material difference stops it for a decision.
- The full history loaded in yearly artifacts, each a separate load, resumable.
  **A full-history load into production is confirmed by the owner in advance.**
- A measurement report against the [sizing report](factor-platform-sizing.md):
  bytes per security-date by dataset, total store size, database growth, load time
  per year, peak memory of `fu` and of the loader.

**Exit criteria.** `us_equity_v1` is production; every session from 1999-01-04
has a promoted run; all factor DQ checks pass or are explained; measured disk and
memory are reported against the estimates.

---

## M10 — Daily automation and the operations skill

**Scope.** The nightly factor step, its alerting, the runbooks, and the
`fafnir-factors` skill. Decision: ADR 0029. R-IDs: R11, R15. Depends on: M9.

**Status (2026-12-04): fafnir's side built in v3.22.0, not yet run on the host.**
`fafnir factor nightly` and `fafnir factor status` (`src/fafnir/factor/nightly.py`),
`scripts/factor_update.sh`, the `fafnir-factors` unit (22:50 ET, `MemoryMax=2G`),
the monitor's `factors` section and the morning evidence's FACTORS section, the
runbooks in operations.md, releasing.md's "Deploying fu", and the
`.claude/skills/fafnir-factors/` skill. ADR 0029's second amendment records how they
were built. The exit criteria (ten unattended sessions; an injected failure on a
development host recovered by an agent following the skill) need the host and a
production model, so they wait for M9. fu's side (the add-factor and retire-factor
runbooks and skills) is built in fu 0.8.0. The `fafnir-factors` unit is not
installed on the host (2026-12-16).

**Deliverables.**

- `scripts/factor_update.sh`, which acts on exit codes: `fu compute` or the load
  failing (`1` to `4`) stops the step and is an alert; `fu diagnose` exiting `5`
  (a threshold breach) is reported in the summary and the morning email and does
  not undo the load; `etc/systemd/fafnir-factors.{service,timer}.in`
  with `MemoryMax=2G`, ordered after `fafnir-daily` and before `fafnir-dq`;
  `scripts/install_timers.sh` and `etc/crontab.example` updated.
- `scripts/monitor.sh` and the nightly report extended (ADR 0029 §4).
- Runbooks in `operations.md`: a failed nightly factor run; a backfill of a date
  range; a new model version (publish, backfill, compare, promote); restated
  source data; disk pressure in the store; restoring the store from backup.
  Adding and retiring a factor are `fu`'s runbooks, linked from here.
- `.claude/skills/fafnir-factors/SKILL.md` with references: the daily check, the
  triage tree, the commands and what each may be run without asking, the factor
  DQ playbooks.
- `releasing.md`: deploying a new `fu` version to the host.

**Exit criteria.** Ten consecutive sessions run unattended and pass; a failure
injected on a development host is reported by the morning email and recovered by
an agent following the skill.

---

## M12 — Documentation and handover

**Scope.** fafnir's share of the project's closing documentation. R-IDs: R10,
R13.

| Deliverable | Issue | Status |
|---|---|---|
| The pages and roadmaps that called built work unbuilt | #508 | done |
| The data dictionary covers the `factor` schema, the Parquet files, the rate and classification tables, with a CI check that it matches the schema. It stays written by hand: its notes say what a column means, which the DDL does not | #509 | done; `test/fafnir/test_factor_dictionary.py` |
| A "Factor data" guide: what is stored, timing, units and signs, how to read it through `duk`, the inputs' limitations. `architecture.md` and `index.md` | #510 | done; [factors.md](../factors.md), its examples run by `test/duk/test_factor_guide.py` |
| The validation and handover page, and the evidence in the master roadmap's traceability table | #511 | done; [factors/validation.md](../factors/validation.md) |
| The checks on real data (H1 to H6) and the Phase 4 sign-off | #512 | open; the repaired history is loaded (2026-12-27, #515); H1 waits for the owner's review of its new diagnostics, H5 and H6 for production and the nightly; the [validation page](../factors/validation.md) has each |

The methodology guide is `fu`'s (fu#75) and is linked.

**Exit criteria.** The docs gate and the dictionary check pass; the master
roadmap's traceability table has no empty fafnir cell; the Phase 4 sign-off is recorded.

## Later

Not part of this project; recorded so they are not lost.

| Item | Depends on |
|---|---|
| Port the factor DQ checks to dorq | the outcome of dorq's validation ([dorq-efficacy.md](dorq-efficacy.md)), and dorq taking derived data into scope |
| Make the fundamental panel's sector point-in-time | M0b |
| A wider factor library: new styles and descriptors in batches, a data-layer extension, a FINRA short-interest archive ([factor library roadmap](factor-library-roadmap.md), approved 2026-12-20) | M9, M10, M12 |
| Advanced risk adjustments: Newey-West, volatility regime, eigenfactor, Bayesian shrinkage | `fu` |
| A statistical (principal-components) model family | `fu`; the `model_family` field exists |
| Options data | the next expansion |
| Observed delisting returns, float-adjusted share counts, a licensed industry classification | each needs a vendor purchase; documented as limitations |
