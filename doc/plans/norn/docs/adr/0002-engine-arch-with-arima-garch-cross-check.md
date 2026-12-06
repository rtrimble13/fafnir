# ADR 0002: `arch` is the GARCH engine, and arima-garch cross-checks it in CI

- Status: Proposed (accepted at G1)
- Date: 2026-12-06
- Decided at: G0, 2026-12-06 (memo Q1, option D′; Q1 reconfirmation, sub-decisions
  Q1-a to Q1-d, after spikes S1 and S2)
- Related: [ADR 0001](0001-package-and-release.md),
  [ADR 0005](0005-walk-forward-cadence-and-fallback.md) (refits and the filter),
  [ADR 0007](0007-evaluation-and-diagnostics.md), [test strategy](../test-strategy.md);
  methodology, the volatility-model and term-structure sections; arima-garch ADR 0001
  (its role as a reference); fafnir ADR 0031
- RV-IDs: RV1, RV2, RV10, RV11

## Context

The Phase A catalog has three GARCH-family models: GARCH(1,1) with Student-t errors,
GJR(1,1) with Hansen's skewed-t, and, for the cap and blend above 63 sessions, their
long-run variances. EWMA and HAR are simple enough to write in norn. The GARCH family
needs a maximum-likelihood fit that is correct, deterministic and fast enough for
about 1.6 M fits per model in the backfill.

The spikes of 2026-12-06 (memo, "Q1 — reconfirmation") measured both candidates on
50 real securities (2010–2024, from `panel_prices`) and 20 simulated GARCH-t series:

| Question | `arch` 9.0.0 | arima-garch `493d6c9` (`ag`) |
|---|---|---|
| Models | GARCH, GJR, EGARCH; t, Hansen skew-t, GED | GARCH(p,q); Normal or t |
| Degrees of freedom | estimated | fixed by the user |
| Fit time, one core | GARCH-t ~20 ms; GJR-t ~28 ms; GJR-skew-t 34–57 ms | library as fast; `ag fit` 0.85–1.8 s (bootstrap cannot be skipped) |
| Backfill on 4 cores | ~2.2 h, ~3.2 h, ~4.4–5 h per model | 4–9.5 days through the CLI |
| Recovery on simulated GARCH-t | bias ≤ 0.004, RMSE ~0.014–0.022 | equivalent |
| Parameters on real series | agree in median to ~1e-3 | |
| Log-likelihood | agree within 1e-3 relative on all 50, once `ag`'s missing −½·log 2π per observation is added | |
| Long horizons | 30 of 50 differ by > 1% at some horizon; worst 47% at 252 sessions | |
| Determinism | byte-identical across runs and processes | differs at ~1e-5 (clock-seeded restarts) |
| Exit codes | n/a (library) | always 0 |
| Variance targeting | **absent** | absent |

Two findings shape the decision beyond the choice of tool:

- **The long-horizon gaps are not errors.** `arch` starts the variance recursion from
  a backcast; `ag` from the unconditional variance with ε²₋₁ = 0. Each tool's
  parameters maximise its own likelihood, and the forecast gaps track the difference
  in persistence (correlation 0.83). Comparing fitted forecasts would test the
  initialisation, not the code. The one genuine disagreement was `ag`'s: a local
  optimum, worse under both definitions.
- **`arch`'s analytic multi-step GJR forecast assumes a symmetric distribution.** It
  uses 0.5 for the asymmetry weight. Under a skewed-t the weight is
  κ = E[z²·1{z<0}], which is not 0.5, so every horizon beyond one session would be
  silently wrong.

## Decision

1. **`arch`, pinned to one exact version, fits the GARCH family.** The pin is in
   `pyproject.toml` and recorded in every manifest (`code.arch_version`). An upgrade is
   a pull request that re-runs the cross-check, the synthetic recovery and the golden
   test, and a release of at least a minor version. If the golden values move, it is
   also a new model version ([ADR 0008](0008-versions-registry-and-lifecycle.md)).
2. **norn owns everything after the fit.** The daily fixed-parameter filter, the
   stored state, κ, the term structure, the cap and blend, VaR and ES are norn's
   code, written from the methodology. `arch` is called to estimate parameters and
   nothing else in production; its forecast functions are not used for stored values.
3. **No variance targeting in v1.** Persistence near one is controlled by the cap and
   blend rule above 63 sessions (methodology, the long-horizon section), whose numbers
   are in the model configuration. A variance-targeted variant would be a new model
   family with its own ADR.
4. **κ is computed for each fit and stored with its parameters.** For GJR-skew-t, norn
   computes κ = E[z²·1{z<0}] numerically from the fit's skew-t parameters and stores
   it in `security_param` beside them. Every horizon is derived from the exact
   persistence α + β + γκ, on read in `duk` (fafnir ADR 0038) and in norn's own
   scoring. For a symmetric distribution κ = 0.5 exactly, which is a test.
5. **Fit-level checks are norn's.** A fit is accepted only if it converged, its
   persistence is below one, and its parameters are inside the bounds stated in the
   model configuration; otherwise the fallback rule applies
   ([ADR 0005](0005-walk-forward-cadence-and-fallback.md)). `arch`'s convergence flag
   is read, never assumed.
6. **arima-garch is the independent cross-check, in two layers, in CI.**
   - **Layer 1, fixed parameters.** For a committed set of series and parameter
     vectors (GARCH(1,1) under Normal and t), norn's filter run with arima-garch's
     initialisation and `ag`'s filter-only path (VM-A0) agree on every filtered
     variance and every horizon's forecast, 1 to 252 sessions, to **1e-10
     relative**. norn's filter run with `arch`'s backcast agrees with `arch` at the
     same parameters (`fix()`) to the same tolerance. The initialisation is matched,
     so any difference is code.
   - **Layer 2, fit level.** On the same series, each tool fits; then each tool's
     parameters are evaluated under **both** likelihood definitions. Under its own
     definition a tool's parameters must score at least as well as the other's,
     within a stated tolerance (proposed 1e-6 relative to the log-likelihood, fixed
     when VM-A4 is built). A shortfall by either tool is a **finding**: reported by
     series, never averaged away, and either explained in an issue or a failure.
   - **What it cannot cover.** arima-garch has no GJR and no skewed-t. GJR-skew-t is
     checked by synthetic recovery, closed forms and the κ tests
     ([test strategy](../test-strategy.md)), not by the cross-check.
   - **How it runs.** CI builds `ag` at a pinned arima-garch release (cached by tag)
     and runs both layers in a job of its own, required for merge. The cross-check
     cannot run before VM-A0's fixes are released: exit codes, a deterministic restart
     seed, the Normal log-likelihood constant, no wall-clock in the model file,
     full-precision forecasts and a filter-only path. It is blocked by VM-A0 and is a
     G2 criterion.

## Consequences

- One pinned third-party dependency on the critical path, checked by an independent
  implementation on every pull request.
- norn's own recursion is the stored truth; `arch` is a fitter. The cost is that norn
  maintains the filter and the term structure, and tests them against closed forms.
- κ adds one float64 column to `security_param` and one numerical integral per
  GJR-skew-t fit, negligible beside the fit.
- Long-horizon forecasts depend on the initialisation when persistence is near one.
  That is stated in the methodology and is why the cap and blend rule exists.
- arima-garch gains a clear, lasting role, its first ADR log and a roadmap (VM-A0).
  Its six defects found in Phase 0 are filed as its issues after G1, never patched
  from norn.

## Alternatives considered

- **arima-garch as the engine, `arch` as the oracle (Q1 option B).** About ten changes
  on the critical path before G2, a subprocess per fit, and features `arch` already
  has. Neither revert condition of Q1 held: `arch` was not wrong where `ag` was right,
  and it fits the backfill in hours.
- **Variance targeting as a small `arch` subclass (Q1-b option 2).** Its own
  closed-form tests and a second fitting path for a problem the cap and blend already
  bound. Deferred.
- **Simulation forecasts for GJR-skew-t (Q1-c option 2).** Slow, seed-dependent, and
  not derivable on read.
- **Dropping skew-t (Q1-c option 3).** Loses the asymmetry that motivates GJR's VaR.
- **Comparing fitted forecasts directly with a loose tolerance (Q1-d option 2).** It
  would hide the initialisation difference rather than control it, and a 47% gap would
  need a tolerance that hides real errors too.
- **Implementing the GARCH likelihood in norn.** A third implementation, with none of
  `arch`'s years of use.
