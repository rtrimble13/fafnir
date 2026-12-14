# ADR 0040: Forecast point-in-time rules: origins, provenance, the as-of read, and targets that span a delisting

- Status: Accepted (G1, 2026-12-06)
- Status note (2026-12-14, #361): **§1's loader check, §3 and §4 built** in fafnir
  3.42.0 (VM-A7, A7.1): `training_end` checked against every origin a parameter set
  serves, provenance assigned from the loader's promotion time, and the designation
  written in the promote transaction.
- Date: 2026-12-06
- Decided at: G0 ([doc/plans/forecast-open-questions.md](../plans/forecast-open-questions.md),
  Q11, Q11b, Q4 (job 1) and Q8)
- To be implemented by: milestones VM-A4 (norn's walk-forward), VM-A7 (the loader's
  checks and the designation), VM-A8 (targets and the pending rule) and VM-A9 (the
  reads) of the [forecast platform roadmap](../plans/forecast-platform-roadmap.md)
- Related: [ADR 0018](0018-bitemporal-fundamentals.md) (knowledge dates),
  [ADR 0025](0025-bulk-point-in-time-panel-reads.md) (the lineage blocks),
  [ADR 0026](0026-factor-outputs-load-from-run-artifacts.md) §6 (the factor
  platform's "latest run is current", which this departs from),
  [ADR 0038](0038-forecast-storage.md), [ADR 0039](0039-forecast-outputs-load-from-run-artifacts.md),
  [ADR 0042](0042-forecast-data-quality.md), [ADR 0044](0044-duk-forecast-reads.md),
  norn ADR 0003 (in norn's [docs/adr/](https://github.com/rtrimble13/norn/tree/main/docs/adr))
- RV-IDs: RV2, RV3, RV4, RV5

## Context

A forecast is used to backtest a strategy. A backtest that reads a number it could
not have had at the time is wrong in a way no test of the number itself can catch.
This ADR fixes the rules that make the stored forecasts safe for that use, and says
plainly what they cannot promise.

The factor platform keeps only the current run of each session (ADR 0026 §6): a
recomputed day replaces the old one. That suits a model whose purpose is today's
attribution. It does not suit forecasts, whose value is the record of what was
forecast when. And fafnir's prices are not bitemporal: a repaired bar replaces the
old one, so a forecast reconstructed later sees the repair.

## Decision

1. **The origin.** A forecast with origin t is made after the close of session t
   and uses only data known at that close. Every parameter set records
   `training_end`, the last session its fit used, and `training_end ≤ t` for every
   row it serves. A daily filtered state at t uses the parameters of the latest refit
   with `training_end ≤ t`. The loader refuses a run that breaks either rule (exit 4).

2. **Forecasts are never overwritten.** A recomputation whose inputs, code or
   configuration differ is a new run, with its own `run_id` and rows; norn derives
   the id from all of them, so an identical re-run is the same run and loading it
   again changes nothing (norn ADR 0006). Earlier runs' rows stay, and stay readable by `run_id` while
   their files are retained (ADR 0038 §5). The run record and manifest stay always.

3. **Provenance, on every row, assigned by the loader.**
   - A row is **`live`** when its run is a `daily` run and was promoted before the
     open of the session after its origin (09:30 ET on t+1): it was in the
     warehouse when a strategy trading at that open could have read it.
   - Every other row is **`backfilled`**: a backfill run, a research run, or a
     nightly run that caught up a missed origin after that open.

   Provenance is decided per run and origin, so a nightly run that catches up two
   origins can hold one of each. The manifest states what norn claims; the loader
   applies this rule with its own promotion time, never norn's clock, stores a
   failed `live` claim as `backfilled`, and never upgrades a claim (ADR 0039 §2).
   It is recorded in the designation table, not in the immutable files.

4. **The designated row.** For each model version, series and origin:
   - if any run with a `live` row for that origin exists, the designated row is
     from the **latest-promoted live run** (a re-run on the same night corrects the
     first; both were in time);
   - otherwise it is from the **current backfill run**: the latest-promoted
     `backfill` run covering that origin.

   `research` runs are never designated. A backfill run is `superseded` for an
   origin when a later run is designated for it. Because a live row must be
   promoted before the next open, **a live designation is final once that open
   has passed**; a backfilled designation can change when a later backfill covers
   the origin.

5. **The as-of read.** `--as-of D` returns, for each model version and series, the
   designated rows with origin t ≤ D, and nothing whose content depends on a later
   session:
   - no row with an origin after D;
   - no derived horizon computed from parameters refitted after D: the parameters
     used are those with `training_end ≤ t`;
   - no realized target, score or accuracy aggregate whose window ends after D
     (t + h > D);
   - no accuracy aggregate that includes a score maturing after D.

   `--provenance live` keeps only live rows, `backfilled` only backfilled rows, and
   `any` (the default) the designated row whatever its provenance. Provenance is
   always a column. `--run R` reads run R's rows instead of the designated ones.

6. **What "as of" cannot promise.** As of is on the origin axis, not the load axis.
   - **It is not what fafnir held on D.** A backfilled row for an origin before D
     was made later, from data as it stood when it was made: repaired bars, restated
     actions, statements known later only where `mart` already keys them by
     knowledge date (ADR 0018). Prices have no history of their own repairs.
   - **It is not stable for backfilled origins.** A later backfill run changes which
     row is designated. Pin `--run` to reproduce a read exactly.
   - **Only live rows are point in time on both axes**, and they exist only from the
     first production night. Accuracy is reported for live and backfilled rows
     separately, always.

7. **Realized targets read only after t+h has closed.** A target over sessions
   t+1 … t+h is computed only once session t+h's price load is complete (the
   nightly's measured rule, [ADR 0043](0043-forecast-pipeline-operations.md)), and
   is stamped with its maturity date. It is never read early and never extrapolated
   from part of its window.

8. **The delisting rule** (Q11, Q11b). A forecast is never dropped because its
   security later died.
   - **A security fu covers.** A target whose window contains the security's
     delisting includes the delisting return as fu imputes it: the `total_return` on the row fu flags
     `return_imputed`, read through `duk factor specific`, from fu's production model's current run.
     The fu run it came from is recorded in the target's lineage. Until fu's run for
     the delisting session is loaded, the target is **pending**: neither scored nor
     dropped.
   - **A fund or ETF that closes** gets a zero return on every session after its
     last bar: a liquidation at net asset value.
   - **Any other uncovered security** (fu's runs for those sessions are loaded and
     do not hold it) has its target **refused**, and the refusal is counted, never
     imputed.
   - **When a pending target's delisting return is loaded**, the target is computed
     and scored, and every accuracy aggregate it enters is recomputed as a new run.
   - **An aggregate target with a pending member is pending.** How an aggregate
     treats a refused member is norn ADR 0003's to state; whichever it is, the
     count is stated in every accuracy report and the choice is never silent.

   Every accuracy report states the pending and refused counts. How a window
   shortened by a delisting is measured is norn's methodology's.

9. **Input data-quality flags are carried, not used to exclude.** A forecast whose
   fit window or origin holds a bar with an open error-level flag is still produced.
   Its row carries `input_dq = true`, and the flag ids are in the run's lineage.
   Scoring reports flagged and unflagged rows separately. ADR 0042 §1 states the rule
   and its backfill limitation.

## Consequences

- The store holds every run of every origin, not only the current one. The storage
  cost is the superseded backfill runs' files for their retention period, measured
  in the sizing report.
- The designation is a table the loader writes in its promote transaction, so the
  reads join it, as `duk factor` joins the current run.
- A night that fails and is caught up the next day produces backfilled rows for
  the missed origin. That is the honest label, and the morning report counts it.
- Phase A scores spanning a delisting wait on fu's M9. Until then the pending count
  grows, and every accuracy report shows it.

## Known limitations

- Prices are not bitemporal; a backfill sees repaired data.
- DQ flags before the DQ framework existed cannot be reconstructed as of the origin.
- Risk-free vintages are all `estimated` (ADR 0027).
- Delisting returns are fu's imputation, not observed; a closed fund is assumed
  liquidated at NAV.
- Fund attributes from ADR 0030's snapshot are point in time only from 2026.
- No forecast origin before 2001-01-02.

## Alternatives considered

- **The factor platform's rule: the latest run is current, superseded files
  removed.** It erases the record of what was forecast when.
- **Full bitemporal reads (as known at a load time).** Backfilled history would be
  invisible to every as-of date before its load, so a backtest could not use it.
  `--provenance live` gives the strict reading where it exists.
- **Score without the delisting return, flagged, and re-score later** (Q11b
  option 2). An interim accuracy record biased in a known direction.
- **Defer all security and aggregate scoring to fu's M9** (Q11b option 3).
- **Move the imputation rule into a `mart` function** (Q11 option b). Two
  implementations of one rule; the owner chose fu's alone.
- **Exclude a security whose inputs are flagged** (Q4 job 1, option 2). Silent
  survivorship of a different kind.
