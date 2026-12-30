# ADR 0036: Business-cycle regime probabilities are estimated by fu, loaded from its run artifacts, and served as a versioned derived series

- Status: Accepted (2026-12-06, at the owner's Gate B approval of the planning set for
  Operation Fafnir: Economic Indicators; rtrimble13/fafnir#330)
- Date: 2026-12-06
- Implemented by: milestone EI-14 of the
  [indicators roadmap](../plans/indicators-roadmap.md#ei-14--regime-probabilities)
  (fafnir's part). fu's part is fu's ADR 0012.
- Related:
  - [ADR 0026](0026-factor-outputs-load-from-run-artifacts.md): factor outputs are
    loaded from fu's run artifacts. This ADR follows that pattern with a separate
    loader.
  - [ADR 0033](0033-indicator-panels-transforms-and-composites.md): the composites the
    model reads.
  - [ADR 0032](0032-indicator-vintages-and-availability.md): availability.
- R-IDs: EI-R1, EI-R3, EI-R4, EI-R5, EI-R15
- Gate A: Q12, the regime decision
  ([decision brief](../plans/indicators-decision-brief.md#gate-a-decisions))

## Context

The owner chose a statistical regime model: Markov switching on the three composites.
It is estimated in fu, stored in fafnir nightly, and served by `duk macro` and MCP. The
rules of the decision are:

- filtered probabilities only, from as-of panels;
- parameters re-estimated on an expanding window that ends at T;
- smoothed probabilities appear only in evaluation, and are labelled as such;
- NBER dates are used only as labels;
- the model classifies the present and never forecasts (EI-R15).

fu owns estimation and model versions (fu ADR 0009). fafnir owns storage, lineage and
reads. The factor platform already loads fu's run artifacts (ADR 0026). Regime
artifacts differ in shape and cadence, so they get their own loader and tables rather
than a new kind of factor run.

## Decision

1. **The contract is fafnir's.** A new manifest contract,
   `doc/schemas/regime-manifest.schema.json`, is designed here first and copied
   byte-for-byte into fu, as the factor contract is (fu invariant 10). It records:
   - the regime model's name, version and hash;
   - the as-of date T;
   - the composites' derivation version and the vintages read (by lineage block);
   - the estimation window;
   - the optimizer's convergence status;
   - the run's fu version and git commit.

   A run whose optimizer did not converge is written with that status and is never
   loaded.
2. **Tables.** These live in a `regime` group in `core`, beside the indicator tables:
   - `core.regime_model`: the versions, registered from the manifest, immutable;
   - `core.regime_run`: one row per loaded run, with its manifest, artifact hash and
     lineage;
   - `core.regime_probability`: one row per `(model_version, as_of, state)`. It holds
     the filtered probability of the run's reference month, the latest month the
     composites cover as of T, estimated with parameters fitted at T. This follows fu's
     ADR 0012. A run carries no in-sample path: earlier months' filtered
     probabilities, re-filtered with parameters fitted at T, would use parameters
     estimated on data after those months.

   **The real-time path** is the sequence of these rows across as-of dates, exposed
   through the view `mart.v_regime_realtime`. alpha-tango and fu read this series. It
   is free of look-ahead by construction.

3. **Loader.** `fafnir regime load RUN_DIR` validates the manifest against the contract,
   checks that the vintages it names exist and are the ones the composite read would
   return as of T, stages the rows, runs the DQ checks, and promotes. It is idempotent
   by run id and supports `--dry-run`. Smoothed probabilities, if an evaluation artifact
   carries them, are refused by the production loader. They live only in fu's
   evaluation outputs.
4. **Cadence.** The nightly regime step runs only when a composite gained a vintage that
   night. Composites change on the days their members are released, roughly 30 to 60
   as-of dates a year. Each such run re-estimates on the expanding window ending at T.
   The history before the first nightly run comes from a backfill run per historical
   as-of date, executed by the operator.
5. **DQ.**
   - `regime_probability_invalid`: probabilities outside [0, 1], or not summing to 1
     across states within a tolerance.
   - `regime_run_missing`: a composite vintage with no run after it.
   - `regime_input_mismatch`: the manifest's vintages differ from fafnir's as-of read.
6. **Reads.**
   - `duk macro regime [--as-of T | --latest] [--path realtime|run]`;
   - the HTTP API read;
   - an MCP `read` tool, `macro_regime`.

   Every read states "filtered probability; not a forecast" in its lineage block and in
   its MCP description. **No read serves a predicted probability**, the model's
   transition matrix applied forward from T: that is a forecast (EI-R15). The manifest
   may carry the transition matrix as a fitted parameter; the reads do not project
   it.
7. **Promotion.** The owner reviews the first regime model version before it is
   published. That review covers its evaluation against NBER dates, with smoothed and
   filtered paths labelled, and the stability of its parameters across the expanding
   window. Until then the nightly step runs and loads into a non-production model
   version only.

## Consequences

- fafnir gains a second artifact loader. It shares the validation helpers with the
  factor loader and nothing else.
- Regime rows are few: 2 states × one row per run, about 40 to 60 runs a year
  nightly, and about 1,000 to 2,000 runs for the historical backfill: a few thousand
  rows ([sizing report](../plans/indicators-sizing.md#estimate-regime-probabilities)).
- Showing a whole filtered or smoothed path for a review is fu's evaluation command,
  and the output is labelled. It is never loaded.
- The as-of mismatch check ties every regime run to fafnir's own composite vintages, so
  a run computed from different data cannot load.

## Alternatives considered

- **Estimate the regime model in fafnir.** That would put model estimation and
  versioning in the warehouse, which fafnir has never done (ADR 0023).
- **Store each run's full filtered path.** It gives a picture of the history at each
  date, but every earlier month in it is filtered with parameters fitted on later data.
  It is also about a thousand times the rows. The review gets the picture from fu's
  evaluation instead.
- **Load regime runs as a factor run kind.** One loader, but the factor contract would
  have to bend to a time-series output with states.

## Amendment, 2026-12-30: contract version 2, a limit on outliers

- The model document may have `outliers` (rule `limit_to_median_mad`, `max_robust_sd`),
  and a manifest is `contract_version` 2 exactly when it does. The loader reads both
  versions. Nothing else changes: no table, no read, and no version 1 hash or artifact.
- **Why.** After 2020 the first model's contraction state had a standard deviation 2.3
  times its value before, and its latest parameters no longer classify 1981-82, 1990-91
  or 2001 as contractions under the owner's reading rule (fu ADR 0012, amendment of the
  same date). Limiting each month's change restores all of them but 2001.
- `fafnir-host fu regime evaluate` takes `--confirm-months`, fu's rule that a state
  counts from the Nth consecutive month at or above the level.
