# ADR 0007: Evaluation and diagnostics in two layers, with thresholds outside the model

- Status: Accepted (G1, 2026-12-06)
- Date: 2026-12-06
- Decided at: G0, 2026-12-06 (memo Q4, job 1 option 1 and job 3 option 1; Q4b; Q11b)
- Related: [ADR 0003](0003-catalog-benchmarks-and-promotion.md) (benchmarks,
  promotion, the pending rule), [ADR 0005](0005-walk-forward-cadence-and-fallback.md),
  [ADR 0006](0006-data-in-artifacts-out.md),
  [ADR 0008](0008-versions-registry-and-lifecycle.md); fu ADR 0008 (the pattern and its
  amendment on thresholds); methodology, the scoring and diagnostics sections; fafnir
  ADR 0042 (forecast data quality: SQL checks, dorq, interim checks)
- RV-IDs: RV3, RV6, RV10, RV15

## Context

Accuracy is a requirement, not a report (RV3): every forecast is scored against what
happened and against its benchmark, and the scores are stored and served. Three jobs
were separated in the memo (Q4):

- **Input quality.** An open error-level DQ flag on a bar in a fit window or at the
  origin. The owner chose *produce and flag*: the forecast carries an `input_dq` flag
  and the flag ids in lineage, and is never silently excluded.
- **Output quality.** Per-series anomalies are dorq's, set-based invariants are
  fafnir's SQL and loader checks (fafnir ADR 0042). Neither is norn's code, but norn
  writes what they read.
- **Evaluation and model fit.** In norn, in two layers, as fu ADR 0008 does: a generic
  layer that knows nothing of norn, and a model layer.

Forecast tests are easy to get subtly wrong. Overlapping h-session targets make
errors serially correlated up to lag h − 1, so a test with ordinary standard errors
overstates significance. A target read before its window has closed is look-ahead.
A score that skips delistings is survivorship-biased.

## Decision

### Two layers

1. **`norn.evaluation.generic` takes arrays and returns statistics, and imports
   nothing else from norn.** A test holds it to that. It is extracted into its own
   package when a second consumer appears, not before. It holds:

   | Area | Statistics |
   |---|---|
   | Variance forecasts | QLIKE and MSE losses; Mincer–Zarnowitz regression (intercept, slope, R², joint test) |
   | Comparison | Diebold–Mariano on loss differences |
   | VaR and ES | Kupiec's proportion-of-failures test; Christoffersen's independence and conditional-coverage tests; the ES backtest named in the methodology |
   | Returns | out-of-sample R² against a stated baseline; Clark–West for nested comparisons |
   | Standard errors | HAC (Newey–West) with a lag count the caller must give |

   **Every test on h-session targets uses HAC errors with at least h − 1 lags.** The
   lag count is an argument with no default; the model layer passes at least h − 1
   and records what it used.
2. **`norn.evaluation.model` uses norn's objects.** It builds targets, pairs forecasts
   with them, applies the pending rule, aggregates, and computes fit diagnostics:
   standardized-residual Ljung–Box on z and z², a sign-bias test for the GJR models,
   convergence and fallback rates by reason, the distribution of persistence and κ
   across fits, parameter change between consecutive refits, HAR coefficient signs,
   and term-structure consistency (derived horizons against stored ones where both
   exist).

### Targets and scoring

3. **A target is read only after maturity.** The realized target of a forecast with
   origin t and horizon h is built from sessions t + 1 … t + h, and only by a `norn
   score` run whose as-of date is on or after t + h with that session's data loaded.
   A scoring run that would read an immature target refuses (exit 4).
4. **The pending rule** ([ADR 0003](0003-catalog-benchmarks-and-promotion.md),
   decisions 10 and 11) is applied here, once. A target is scored, pending (with
   `pending_reason` `delisting_return_not_loaded` or `member_pending`) or refused
   (counted by reason, never written as a value); pending targets are re-examined by
   every later score run, and the accuracy aggregates they touch are recomputed, as a
   new run, when they resolve (fafnir ADR 0040 §8).
5. **What is scored.** Every forecast series against its realized target and against
   its benchmark on the same origins and securities; fu's one-day specific-risk and
   factor-implied variance forecasts against the same targets once fu's runs are
   loaded.
6. **Accuracy aggregates** are stored, never per-forecast losses: by series, level,
   horizon, month, provenance (`live`, `backfilled`), `input_dq` (flagged,
   unflagged) and fallback (with, without). Each row carries the number scored, the
   **pending count** and the refused count, so no accuracy figure is read without its
   denominator. Live and backfilled accuracy are never pooled.

### Thresholds

7. **Thresholds are a separate, versioned diagnostics configuration**
   (`DiagnosticsConfig`, version 1), as fu ADR 0008's amendment: a threshold decides
   what is flagged, not what is computed, so it is **outside the model hash**. It is
   **part of the run id**: the artifact records the thresholds and breaches it was
   written with, and the configuration is recorded in the manifest as a
   `norn_diagnostics` input. `norn run reproduce` re-uses the recorded configuration;
   `norn diagnose --diagnostics FILE` re-judges stored values under another without
   changing the artifact.
8. **`norn diagnose` exits 5 on any breach** and lists the breaches in its JSON
   output; that exit code is what raises the alert in fafnir's morning report. First
   thresholds (fallback rate, convergence failure rate, Kupiec and Christoffersen
   rejections, MZ slope far from one, pending share, refused share) are set at VM-A8
   and reviewed on the pilot (G3).
9. **Diagnostics never block a promotion by themselves.** Promotion follows
   [ADR 0003](0003-catalog-benchmarks-and-promotion.md)'s rule and fafnir's structural
   checks. dorq's findings flag and alert, never block (memo Q4b).

### Output rows

10. Rows are summaries in the shape fafnir's `forecast` schema loads (fafnir ADR
    0038): `date` (null for a whole-run statistic), `scope`, `name`, `series`,
    `level`, `horizon`, `value` (null where it does not exist, never NaN),
    `threshold`, `breached` (never null). Nothing is per security.

## Consequences

- Every accuracy figure states its pending and refused counts, and live and
  backfilled are reported apart, as the master's known limitations require.
- The generic layer can be reused by alpha-tango's `forecast-model-health` skill and by
  portable through norn's library, with one implementation of every test.
- Changing a threshold needs no new model version and no recomputation, only a
  re-judgement.
- A forgotten HAC lag cannot happen silently: the argument has no default.

## Alternatives considered

- **Evaluation in fafnir, in SQL and Python (Q4 job 3 option 2).** A second
  implementation of the tests, apart from the code that makes the forecasts.
- **Excluding flagged inputs (Q4 job 1 option 2).** Hides exactly the rows a reviewer
  needs to see; scoring flagged and unflagged apart does the same job openly.
- **Per-forecast losses stored.** About the size of the forecasts again, for numbers
  that are cheap to recompute from the stored targets.
- **Thresholds in the model hash.** Every threshold change would be a full-history
  recomputation.
