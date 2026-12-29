# ADR 0044: `duk forecast`: reads of estimates, forecasts and accuracy, with horizons derived on read

- Status: Accepted (G1, 2026-12-06)
- Status note (2026-12-18): `cma` and `covariance` built in fafnir 3.71.0, on VM-A7's
  small tables (3.70.0). Decision 2's method rule applies to `cma` **class by
  class**, because a cma version's challengers cover different classes (equity's
  building blocks, the Treasuries' yield and roll-down, cash's path). A named
  method serves its series. Otherwise each class is served by its one active
  challenger, else by the benchmark, with a note naming the classes, and two
  active challengers for one class are refused. The reverse-optimization
  cross-check is never served as a CMA (migration 0068). `covariance` reads one
  month-end; the method rule picks `lw` or `ewma`. `returns` waited on norn's
  `us_ret_v1` (below).
- Status note (2026-12-29, fafnir 3.90.0, norn#107): the class-by-class rule of `cma`
  no longer falls back to the benchmark beside active challengers. The CMAs' benchmark
  is each class's past average, so a class none covers, or an origin where a class's
  forecast was refused, was answered with a past average under the name of a CMA, and
  the answer for one date could differ from the same date's in a range. Such a class
  now has no row and is named in a note, and the past average is read by name
  (`:trailing`). A version with no active challenger still serves the benchmark, with
  the note. The CMAs are reported and not tested (norn ADR 0003, decision 7), so their
  challengers become active by the owner's recorded review (norn ADR 0008, amendment
  of 2026-12-29), not by beating the benchmark.
- Status note (2026-12-18, fafnir 3.72.0): `--run RUN_ID` built for `realized`,
  `vol`, `var`, `cma` and `covariance`. A pinned read opens the run's own files
  through `mart.v_forecast_run_partition` (migration 0071), current or not, and
  refuses a removed one with its date. The small tables hold the designated run's
  rows only (ADR 0040 §4), so `cma`, `covariance` and the class and aggregate
  volatility read a pinned run at the origins it is still designated for, and
  refuse otherwise, saying why (a research run is never designated). `vol
  --aggregate|--class` (or `--level`) serves a cma version's stored long horizons
  (756, 1,260 and 2,520 sessions at month-ends) by the same class-by-class method
  rule as `cma`; their daily volatility waits on a run that writes
  `aggregate_state`.
- Status note (2026-12-25, fafnir 3.84.0): `returns` built, on norn 0.33.0's
  `us_ret_v1`; the eleven commands are complete. Decision 2's method rule is applied
  as written: that version holds two benchmarks (norn ADR 0003) and no challenger, so
  a read that names no method is refused and lists both. `exp_return_ann` is the
  expected simple return at an annual rate, exp((exp_log_return + ½ pred_sd²) · 252/h)
  − 1, derived on read; every other column is stored.
- Date: 2026-12-06
- Decided at: G0 ([doc/plans/forecast-open-questions.md](../plans/forecast-open-questions.md),
  Q3 (f), Q10 and Q2)
- To be implemented by: milestone VM-A9 of the
  [forecast platform roadmap](../plans/forecast-platform-roadmap.md)
- Related: [ADR 0008](0008-remote-duk-access-and-mcp.md) (remote `duk` and MCP),
  [ADR 0009](0009-mart-is-the-read-seam.md), [ADR 0021](0021-http-api-and-api-keys.md)
  (the HTTP API), [ADR 0026](0026-factor-outputs-load-from-run-artifacts.md)'s
  amendment of 2026-12-04 (`duk factor`, the precedent),
  [ADR 0038](0038-forecast-storage.md) (what is stored and what is derived),
  [ADR 0040](0040-forecast-point-in-time-rules.md) (the as-of and provenance rules),
  norn's [methodology](https://github.com/rtrimble13/norn/blob/main/docs/methodology.md) (the cap and blend rule)
- RV-IDs: RV5, RV13

## Context

Backtests, the CMAs, `po`, `risky` and alpha-tango's analyst skills read forecasts
through `duk`, over a DSN on the host, the HTTP API, or MCP (RV5). `duk factor`
(`duk.datasource.factors`) already reads a model's outputs from `mart` views and a
Parquet store, serves each read over both transports, mirrors the reads as MCP
tools, and refuses a request over the API's size guard. That is the pattern here.

Two things are new. Most horizons are not stored: they are derived on read from the
stored state (ADR 0038 §3). And a forecast read has point-in-time rules that a
backtest relies on (ADR 0040).

## Decision

1. **A `duk forecast` command group** with these subcommands, each a read in a new
   module, `duk.datasource.forecasts`, mirroring `duk.datasource.factors`:

   | Command | Read | Returns |
   |---|---|---|
   | `models` | `forecast_models` | model versions, status, methods, `config_hash` and configuration as published |
   | `series` | `forecast_series` | series definitions, role (benchmark or challenger), lifecycle status |
   | `runs` | `forecast_runs` | run records: type, origins, norn version and commit, `config_hash`, status |
   | `realized` | `forecast_realized` | realized estimates and, with a flag, matured targets |
   | `vol` | `forecast_vol` | variance and volatility by horizon |
   | `var` | `forecast_var` | VaR and ES at 95% and 99%, 1 and 10 days |
   | `returns` | `forecast_returns` | security-return forecasts with their predictive standard deviation |
   | `cma` | `forecast_cma` | CMAs, geometric and arithmetic, with bands and stated assumptions |
   | `covariance` | `forecast_covariance` | the asset-class covariance, unpacked |
   | `accuracy` | `forecast_accuracy` | accuracy aggregates, live and backfilled separately, with pending and refused counts |
   | `diagnostics` | `forecast_diagnostics` | fit diagnostics and their thresholds |

   Each read is `@_served`, so the HTTP API answers it, and each is mirrored as an
   MCP tool in `fafnir_mcp.tools` under the read profile, as the `factor_*` tools
   are. A read reaches only `mart.v_forecast_*` views and the store; the store is
   the serving host's (`[forecast] store_dir`, or an environment variable on the
   factor reads' pattern), never a path a client sends.

2. **Flags**, the same on every read where they apply:
   - `--model NAME[@VERSION][:METHOD]`. Without a version, the production version.
     Without a method: the version's one active challenger for the target, level
     and horizon (it beat the benchmark to be there, ADR 0039 §7); where there is
     none, the benchmark, named in a note; where there are several, the read is
     refused and lists them. A candidate of a draft version is read only by naming
     it.
   - `--level security|aggregate|asset_class`; securities by symbol, and dates by
     `--date`, `-s/--start-date` and `-e/--end-date`, as `duk factor` takes them.
   - `--horizon H[,H...]` in sessions (1, 5, 21, 63, 126, 252, 756, 1260, 2520).
     A horizon outside the series' horizon set, or neither stored nor derivable for
     the origins read, is refused, never interpolated.
   - `--as-of D`: origins ≤ D and nothing depending on a later session, by
     ADR 0040 §5.
   - `--provenance live|backfilled|any`, **default `any`**: the designated row of
     ADR 0040 §4 whatever its provenance. Provenance is always a column, so an
     `any` read shows which rows are live.
   - `--run RUN_ID`: that run's rows, not the designated ones; a superseded run is
     readable while its files are retained, and a read past retention is refused
     with the date the files were removed.

3. **Output.** The output options `duk factor` takes (`--table`, `--csv`,
   `--json`, `-o`), written as it writes them. Every row carries its lineage
   columns: `run_id`, the model name and version, `config_hash`, the method,
   `provenance`, and `input_dq` where the family has it. Every read heads its output with a provenance block on
   `duk factor`'s pattern: the model version, dates, run ids, the as-of and
   provenance rules applied, and notes on what the rows cannot say (ADR 0040 §6;
   a horizon above 63 sessions blended; the benchmark served where no challenger is
   active).
   Missing is null, never NaN.

4. **Horizons are derived in one module**, `duk.datasource.forecast_horizons`,
   pure functions over float64 with no I/O:
   - the closed forms of ADR 0038 §3: E[σ²_{t+k}] = V_L + φ^{k−1}(σ²_{t+1} − V_L),
     φ = α + β + γκ, the h-session sum, and EWMA as φ = 1;
   - the **cap and blend above 63 sessions** as norn's methodology defines it, from
     the blend state stored at the latest month-end with `training_end ≤` origin;
   - VaR and ES from the horizon's mean (zero excess, the risk-free return) and
     variance and the stored standardized
     constants;
   - the parameters used for an origin are the latest refit with
     `training_end ≤` origin, never a later one.

   The module is tested against closed-form cases, against simulation for the
   GJR-skew-t persistence (κ), and against the example rows of the contract.
   norn computes the same closed forms for scoring and for its term-structure
   diagnostic (its `volatility/garch.py`). The contract's examples carry expected
   derived values, and both repositories' tests hold their implementation to them,
   so the number served and the number scored cannot drift apart unnoticed.

5. **Size guard.** Each read's guard estimates rows from its arguments, before
   anything is read, as `duk.datasource.panels` does: securities (6,000 when none
   are named) × origins × horizons. Over `API_PANEL_ROWS` (250,000) the API refuses
   with a message to read over a database connection; MCP tools return at most their
   cap and say what was cut.

6. **Refusals rather than empty frames.** A read with nothing to return says why and
   exits non-zero: an unknown model, version, method or series (with the nearest
   names); a horizon not available; a level the series does not cover (a sector
   aggregate before ADR 0028's history is loaded); an as-of date before the first
   origin; no production version yet; a run whose files are past retention; or
   `--provenance live` before the first live night. A target that is pending is
   returned as pending, with its reason, never as a missing row.

7. **Documentation.** `doc/duk.md` gains the group, with worked examples: a
   backtest read with `--as-of`, the same with `--provenance live`, a pinned `--run`,
   a 252-session volatility and its blend note, and an accuracy read.

## Consequences

- One code path computes every derived horizon a reader sees; norn's copy for
  scoring is held to the same expected values by the contract's examples.
- A new reader can backtest on the designated rows by default and choose the
  strict live-only reading where it exists, without knowing the store.
- The served surface grows by eleven reads and their MCP tools, each a deliberate
  `mart` grant through its view.
- A change to the closed forms or the blend is a change to served numbers. It is
  released with fafnir, and a run's manifest records the fafnir version its inputs
  were read with.

## Alternatives considered

- **Store every horizon and read it** (Q3 option 3). Several times the storage.
- **Derive horizons in SQL.** Possible for the closed forms, but the blend and the
  distribution constants belong with the code norn tests; a second copy in SQL could
  drift.
- **Default `--provenance live`.** The strictest reading, but empty before the first
  production night and for every origin before it; a backtest over history would
  get nothing by default. `any` with provenance always shown is the useful default.
- **Return an empty table for a request with no rows.** Indistinguishable from "no
  forecast was made", the silently wrong answer the warehouse refuses everywhere.
