# ADR 0027: Treasury rates from FRED, loaded through `dismal`

- Status: Accepted
- Date: 2026-12-02
- Implemented by: migration 0050, `fafnir.sources.fred`, `fafnir.ingest.rates`
  (`fafnir ingest rates`), `duk yc -S db`, the `rates` read and the MCP tool
  `treasury_rates` (v3.14.0; milestone M0a of the
  [factor platform roadmap](../plans/factor-platform-roadmap.md#m0a--treasury-rates-in-fafnir)).
  Built and tested against synthetic `dismal` output; the first load on the host
  has not run. See the [amendment](#amendment-2026-12-02-what-m0a-built)
- Reverses: the roadmap entry of 2026-10-30 that left economic series unplanned and
  `duk yc` on FMP's treasury rates ([extending.md](../extending.md#roadmap))
- Related: [ADR 0017](0017-vendor-access-is-one-library-not-a-distribution-per-vendor.md)
  (vendor access is a library in `fafnir.sources`),
  [ADR 0023](0023-factor-data-platform.md) (the model that needs a risk-free rate),
  [ADR 0025](0025-bulk-point-in-time-panel-reads.md) (the `rates` read)
- R-IDs: R1, R6, R10, R11

## Context

The warehouse holds no interest rates. `duk yc` reads FMP's treasury endpoint
live, and fails where no FMP key is set. On 2026-10-30 the roadmap recorded
economic series as not planned.

The factor model needs a risk-free rate: beta and residual volatility are measured
on returns in excess of it, and attribution reports returns against it. A rate
fetched live at run time cannot serve a model whose runs must be reproducible: the
run has to read a stored series, with a load it can name in its manifest
(ADR 0025). The owner therefore made treasury rate data in fafnir a dependency of
the factor project.

Three sources were considered: FRED (the St. Louis Fed's database), which
publishes the Treasury's daily constant-maturity yields and the secondary-market
bill rates from 1962, free, with every revision kept as a *vintage* in its ALFRED
archive; the one-month bill rate in Kenneth French's data library, which is the
series academic factor studies use but is published weeks in arrears; and FMP,
which `duk yc` reads today and which counts against FMP's monthly bandwidth.

The owner's `dismal` command-line tool (repository `rtrimble13/dismal`) already
reads FRED, with vintages.

## Decision

### 1. FRED is the source, read through `dismal`

fafnir loads these daily series:

| Series | What it is | From |
|---|---|---|
| `DTB3` | 3-month Treasury bill, secondary market, discount basis | 1954 |
| `DGS1MO`, `DGS3MO`, `DGS6MO` | constant-maturity yields, bills | 2001, 1981, 1981 |
| `DGS1`, `DGS2`, `DGS3`, `DGS5`, `DGS7`, `DGS10`, `DGS20`, `DGS30` | constant-maturity yields, notes and bonds | 1962 to 1977 by tenor |

The list is rows in a reference table. Adding a series is data.

`fafnir.sources.fred` is the client (ADR 0017): it runs `dismal fred data` as a
subprocess and parses its JSON. It imports nothing from the database layer. FRED's
API key is read by `dismal` from its own configuration on the host.

### 2. A tidy pair of tables, as `extending.md` sketched

- `core.economic_series`: one row per series (code, source, title, units,
  frequency, quote convention, tenor in months where it has one).
- `core.economic_observation`: one row per series, observation date and vintage:
  `value NUMERIC`, `vintage_date`, `source`, `ingestion_run_id`, `loaded_at`.

A rate is an observed fact, stored exactly (`NUMERIC`) in the units the source
publishes, percent per annum. The first load of a series stores the current value
of every date with the vintage FRED reports; each night stores new dates and any
revision as a new vintage. Treasury yields are almost never revised, and the
vintage column costs little, but it is what lets a read say what was known on a
date.

`mart.v_treasury_rate` exposes the series to readers, and `mart.fn_risk_free`
returns the daily risk-free return.

### 3. The risk-free return, and when a rate is known

The risk-free rate for the factor model is `DTB3`. A bill discount rate *d*
(percent, ACT/360) becomes a daily simple return of
`(d / 100) / 360 × (calendar days to the next session)`. The rule is recorded on
the series row and applied in one place, `mart.fn_risk_free`.

FRED publishes a day's rate on the next business day. The rate for session t is
therefore the latest observation published on or before t−1's close, which in
practice is the rate observed on t−1 or the session before it. `mart.fn_risk_free`
returns, for each session, the rate used, the observation date it came from and
its vintage, so the lag is visible and nothing after t−1 is read.

### 4. `duk yc` reads the warehouse

`duk yc -S db` reads `mart.v_treasury_rate`, with the tenor names it already uses
(`month1` … `year30`). `duk yc -S fmp` is unchanged. The default source for `yc`
becomes the warehouse once the series are loaded, as it is for every other
command.

### 5. Nightly, with the rest

`fafnir ingest rates` runs in `scripts/daily_update.sh` as an upkeep step: a
failure is reported and does not stop the night. Three DQ checks cover the series:
a session with no observation after the publication lag, a value outside a
plausible band, and a series that has stopped advancing.

## Consequences

- The warehouse holds its first non-equity data. The tables are general, so other
  FRED, BLS or BEA series are later rows and a loader call, not a new design.
- The host needs outbound access to `api.stlouisfed.org`, a FRED API key, and
  `dismal` installed. These are operator actions (milestone P1).
- fafnir's nightly gains a dependency on a second repository's tool. It is pinned
  by version in the install instructions, and the client fails with a message
  naming it when it is absent.
- `portable` reads treasury yields through `duk -S live yc` today; it can move to
  the warehouse read when it chooses.
- The one-month bill, the academic convention, starts only in 2001 as `DGS1MO`.
  `DTB3` covers the whole model history from 1999, which is why it is the
  risk-free series. The comparison against Kenneth French's factors in Phase 4
  uses his own risk-free column where it needs one.

## Alternatives considered

- **Kenneth French's risk-free series.** The convention in the literature, and
  monthly-compounded to daily. It is published with a lag of weeks, so a daily run
  would carry the last value forward and later restate.
- **FMP's treasury endpoint, stored.** Already integrated. It spends FMP's
  bandwidth nightly, has no vintages, and makes the secondary vendor a dependency
  of the model.
- **Call FRED's API directly from `fafnir.sources`.** One fewer dependency. It
  would be a second FRED client beside the one the owner maintains.
- **A dedicated `core.treasury_rate` table.** Simpler names. The general pair costs
  the same and was already the documented shape for economic series.

## Amendment (2026-12-02): what M0a built

Building the milestone changed four things in this decision. Each is the rule now.

### 1. The risk-free return is the bill's holding return, not the simple form

§3 stated `(d / 100) / 360 × days`. `mart.fn_risk_free` computes instead the return
of holding the bill: a 3-month bill at bank discount *d* percent is taken as a
91-day bill priced at `P = 1 − d/100 × 91/360`, and the return for *n* calendar days
is `(1/P)^(n/91) − 1`. The simple form reads a discount on face value as if it
were a yield on the price paid, and so understates what the bill returns: at 5.22
percent the two differ by about 0.7 percent of the return (0.00014598 against
0.00014500 a day), roughly 3.5 basis points a year. Stated approximations: every bill is treated as having 91 days to run,
and the yield as flat over the days a return covers.

### 2. When a rate became known is recorded with how it is known

FRED's API returns today's value of a past date, not the day it was first
published, and `dismal`'s `--as-of` asks for one date's view, not every vintage.
"The vintage FRED reports" (§2) is therefore not available for a backfill. Each
row of `core.economic_observation` carries `vintage_source`:

- `observed`: the load saw the value within seven days of the day it describes;
  the vintage is the load's date in US Eastern time. Every revision is `observed`
  on the day it was seen.
- `estimated`: the value was older when first seen (a backfill, a catch-up); the
  vintage is the next weekday after the day it describes, which is when the
  Federal Reserve's release carries it. A holiday on that weekday is not modelled,
  so the estimate can be one day early.

A rebuilt warehouse therefore dates its history by the rule, where the original
dated recent values by observation. The two agree except where a nightly load ran
late.

### 3. The series rows are in the migration, not in `sql/seeds`

A host is upgraded with `fafnir db migrate` alone, and a rollback of 0050 drops the
table: the rows have to come back on the way up. Adding a series is a later
migration's `INSERT`, still data and not a design.

### 4. A missing stretch is one flag, and a never-loaded series is not stale

`rate_gap` flags a stretch of consecutive sessions with no observation once, keyed
by its first and last session: `warn` up to five sessions, `info` beyond, because a
long stretch is the source not publishing a tenor (the Treasury has stopped and
restarted issuing some), not a missed load. Only sessions before a series' latest
observation are judged. `rate_stale` judges only a series that holds observations;
one that has never been loaded is a step not taken, recorded by the failed run.
A value that is not a rate at all is quarantined by the loader as `rate_rejected`.

### Not verified

No request has reached FRED from this code: the build environment had neither
network access to it nor a key. What the first `fafnir ingest rates --backfill
--dry-run` on the host must confirm: that `dismal fred data --raw --meta` answers
in the shape tested; each series' title, units and first observation (the "From"
column in §1 is from memory, and `DTB3`, `DGS3`, `DGS7` and `DGS20` are not in
`dismal`'s bundled catalogue); and the roadmap's exit check on the 2024 return.

### The 2024 check, on the host's backfill (2026-12-05)

Read through `duk.datasource.panels.panel_rates` from the host's API (fafnir
3.22.1, `core.economic_observation` through ingestion run 1904). Every session from
1999 to 2026 has a rate and a return; none is NULL; one or two a year are carried
over a bond-market holiday (Columbus Day, Veterans Day). Before 2026 every vintage is
`estimated`, as §2 expects of a backfill.

The roadmap first stated the check as "within 10 basis points of the bill's published
annual average". That compares a return with a bank-discount rate, and they differ
by more than ten points for reasons that are not errors: ACT/360 against a calendar
year, a discount on face against a yield on price, and daily compounding. For 2024
the average discount over the 240 days published is 4.976 percent; the session
returns compound to 5.252 percent, 28 points above it. The check is restated as like
for like: the holding return of a 91-day bill bought at the average discount,
`(1 / (1 − d̄/100 × 91/360))^(365/91) − 1`, is 5.208 percent, and the compounded
return is 4.4 points above it (it also covers 368 calendar days, the return to the
first session of 2025; scaled to 366 the gap is about 1.5 points). The check passes.
2023 (5.283 against 5.308) and 2025 (4.236 against 4.234) agree as closely.
