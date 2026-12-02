# ADR 0027: Treasury rates from FRED, loaded through `dismal`

- Status: Accepted
- Date: 2026-12-02
- Implemented by: not yet; milestone M0a of the
  [factor platform roadmap](../plans/factor-platform-roadmap.md#m0a--treasury-rates-in-fafnir)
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
