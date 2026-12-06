# norn test strategy

Status: planning document, 2026-12-06, drafted in fafnir and moved into norn at VM-A1.
It covers norn's tests. The tests for the `forecast` schema, the loader, the store,
`panel_bars` and `duk forecast` belong to fafnir, and arima-garch's own tests to
arima-garch; the project's
[test strategy](../../forecast-platform-test-strategy.md) says which test lives where.
Requirement served: RV10, "thoughtful tests".

## Principle

Test the things that can silently produce a wrong number. A crash announces itself; a
volatility forecast that is plausible and wrong does not, nor does an accuracy figure
that quietly skipped the securities that died. Skip tests that only restate the code.

Forecasting adds three ways to be silently wrong that a factor model does not have: a
parameter fitted on data after the origin, a target read before its window closed,
and a score that left out a delisting. Tests 4, 5 and 6 exist for them.

## The tests norn writes

The numbers below are norn's. The project strategy numbers the same tests across
repositories; the correspondence is:

| norn | Project | norn | Project |
|---|---|---|---|
| 1 Synthetic recovery | 1 | 6 Scoring correctness | 6 |
| 2 Reference cross-check | 2 | 7 Artifact contract | 9, writing side |
| 3 Closed forms | 3 | 8 Reproduction and determinism | 7, 8 |
| 4 Leakage | 4 | 9 Golden fixture | 12, compute half |
| 5 Walk-forward integrity | 5 | 10 Interface | — |

### 1. Synthetic recovery (the centrepiece)

Simulate series whose truth is known, from fixed seeds, run norn's estimation on them,
and check that it recovers the parameters and the forecasts within tolerances derived
from the sample size, not chosen to pass.

| Process | Checked |
|---|---|
| GARCH(1,1)-t | ω, α, β, ν; the one-session variance path; horizons 1–252 |
| GJR(1,1)-skew-t | ω, α, γ, β, ν, the skew parameter; **κ against a long simulation's E[z²·1{z<0}]**; horizons from the exact persistence α + β + γκ against simulated forward variances |
| HAR-RV | the daily, weekly and monthly coefficients; the 1-, 5- and 21-session forecasts |
| EWMA | the state against a direct recursion |

Variants: a series just above the 504-session minimum; a series with persistence near
one (where the cap and blend must engage); a planted one-session misalignment of
returns, which the test must detect. Together these exercise the fit, the filter, the
timing convention and the term structure.

### 2. The reference cross-check against arima-garch

ADR 0002's two layers, in a CI job of their own that builds `ag` at a pinned
arima-garch release. Blocked until arima-garch's VM-A0 fixes are released.

- **Layer 1, fixed parameters, matched initialisation.** On committed series and
  parameter vectors (GARCH(1,1) under Normal and t): norn's filter started as `ag`
  starts (unconditional variance, ε²₋₁ = 0) against `ag`'s filter-only path, and
  norn's filter started from `arch`'s backcast against `arch`'s `fix()`. Every
  filtered variance and every horizon 1–252 agree to **1e-10 relative**.
- **Layer 2, fit level.** Each tool fits the same series; each tool's parameters are
  evaluated under both likelihood definitions. Under its own definition each tool's
  parameters score at least as well as the other's, within the tolerance recorded in
  ADR 0002. A shortfall is reported per series and is never averaged into a pass.
- **Not covered:** GJR and skew-t, which arima-garch lacks. They rest on tests 1 and 3.

### 3. Closed forms

Identities that hold exactly, checked to machine tolerance:

- **κ = 0.5 for a symmetric t** (and for the Normal), to 1e-12, at several degrees of
  freedom.
- **The term structure.** The GARCH and GJR h-session variance equals the sum of the
  per-session forecasts from the closed form, and converges to the long-run variance;
  EWMA's equals h times the next-session variance; the cap and blend leaves horizons
  up to 63 sessions untouched.
- **Aggregation.** A horizon's variance is the sum of its sessions' variances
  (methodology §2); an aggregate's return is the cap-weighted sum of its members'
  returns on a hand-built example; log and simple returns convert exactly.
- **The served and the scored agree.** The contract's examples carry expected derived
  values (horizons, the blend, VaR and ES); norn's closed forms are held to them, as
  `duk`'s are in fafnir (fafnir ADR 0044), so the number served and the number scored
  cannot drift apart unnoticed.
- **Annualization and quantiles.** √252 scaling when shown; VaR and ES of the fitted
  distribution against numerical integration; the 10-day figures equal the one-day
  distribution scaled by the cumulative variance, as the methodology states.
- **CMAs and covariance.** The CAPM arithmetic, the James–Stein shrinkage and the
  Ledoit–Wolf intensity on small hand examples; geometric and arithmetic forms of a CMA
  agree with the stated relation; a covariance is symmetric and PSD, and a planted
  non-PSD input is refused.

### 4. Point-in-time leakage

Compute outputs up to origin t. Then alter every input dated after t — prices, bars,
rates by publication date, statements known later, universe events, attribute
snapshots, fu's imputed delisting returns for later delistings — and recompute. Outputs at t
and before must be identical, bit for bit. A second form perturbs a statement after
its period end but before its knowledge date, which catches a join on period end. A
third moves a refit's window end one session past the origin and requires the test to
fail.

Every read in `norn.data` is in the test. A check fails if a read is added without
extending it, so a new input path cannot arrive untested (CLAUDE.md, invariant 1).

### 5. Walk-forward integrity

On every row of the golden run: `training_end ≤ origin`; the parameters used at
origin t are those of the latest refit on or before t; refits fall on month-ends;
windows hold at most 2,520 and at least 504 sessions; fallback rows carry a code and a
reason from the closed list, and the planted failed fit falls back by the recorded
rule. The writer's own refusal (exit 4) is tested on a planted violation.

### 6. Scoring correctness

Every statistic of `norn.evaluation.generic` against a hand-computed example committed
with its arithmetic: **QLIKE** and MSE; **Mincer–Zarnowitz** intercept, slope and joint
test; **Diebold–Mariano**; **Kupiec**'s proportion of failures; **Christoffersen**'s
independence and conditional coverage; the methodology's ES backtest; **out-of-sample
R²**; **Clark–West**; Newey–West HAC at a given lag. A test that every caller in
`norn.evaluation.model` passes at least h − 1 lags for an h-session target.

And the rules that decide what is scored:

- **No target before maturity.** A score run with as-of before t + h refuses (exit 4);
  at t + h it scores.
- **Pending.** A target whose window holds a delisting without fu's return is pending,
  not scored and not dropped; adding the return to the fixture resolves it on the next
  score run and changes the accuracy aggregates it touches, and only those.
- **Refused and zero.** A closing fund gets zero after its last bar; another uncovered
  security is refused and counted; an aggregate with a pending member is pending.
- **Denominators.** Every accuracy row carries scored, pending and refused counts; live
  and backfilled are never pooled; flagged-input and fallback rows are reported apart.

### 7. Artifact contract (norn's side)

A run artifact written by norn is validated against the vendored contract: files
present, schemas as declared, checksums and row counts match, every read's lineage
block recorded, encoding as fafnir ADR 0038 states. The vendored schemas' sha256 are
pinned, and fafnir's example manifest and registry validate. `config_hash` reproduces
fafnir's published example hash. fafnir's loader tests the same artifact from its side
(VM-A7), so a change by either repository alone fails a test.

### 8. Reproduction and determinism

`norn run reproduce` on the fixture's manifest matches the original: identical flags,
counts, codes and identifiers; floats within 1e-9 relative. Run twice, a command writes
the same run id and identical bytes, in two separate processes and with one worker
and with four; `arch` fits are byte-identical across processes. A chunked backfill
equals one run within the reproduction tolerance, and an interrupted one resumes to
the same result. Seeds used anywhere are recorded.

### 9. The golden fixture, end to end

One frozen fixture, generated by `scripts/make_golden_fixture.py` from a committed seed
(never edited by hand), committed with its expected outputs. About 50 securities over
about 3 years of XNYS sessions: 504 sessions of warm-up for a fit, then a year of
origins with their month-end refits, so the short horizons mature inside the fixture
and the 126- and 252-session targets are still open at its end. Built to hold the hard
cases:

| Case | What it exercises |
|---|---|
| a 2-for-1 split | the one total-return definition across the split |
| a cash dividend | total versus price return |
| a delisting by bankruptcy, fu's imputed return present | a target spanning a delisting, scored |
| a delisting by merger, fu's return absent | a pending target, then resolved when added |
| an ETF, and a mutual fund with NAV bars | coverage beyond common stock; `no_range` |
| a fund that closes | zero after the last bar |
| a stale stretch with an open DQ flag | the forecast produced and flagged `input_dq`, never dropped; scored apart |
| a planted failed fit | `not_converged` or `nonstationary`, and the fallback rule |
| a security with less than 504 sessions | EWMA and HAR only; history counts |
| the market and size buckets | aggregates and a pending member |
| the risk-free rate, part of the Treasury curve, two asset-class proxies | excess returns; the CMAs and the asset-class covariance |

The generator writes the three sets the project strategy names: the database seed
(with fu's imputed return for the bankruptcy as a factor run artifact made by `fu`
itself, not an imitation), the expected bulk reads norn computes on, and the expected
outputs (the run artifact and the expected `duk forecast` reads, horizons derived on
read included). fafnir copies them byte for byte into its own fixtures and never runs
norn; norn's CI holds its compute to the expected artifact.

The whole pipeline — `compute`, `score`, `diagnose` — runs on it in CI and must match.
A change that moves the golden values is a change that needs a new model version
(ADR 0008). When a deliberate change moves them, the change, the new values and the
reason are in one pull request.

### 10. Interface

One test per CLI command for its JSON shape and exit codes. The lifecycle commands are
tested for what could silently change a number: a research series moving the
production hash, a predecessor model file rewritten, a published version edited, a
benchmark removed while a challenger depends on it, a production series retired
without a replacement. One test that `norn.evaluation.generic` imports nothing else
from norn. One test that only `norn.data` imports `duk`.

## What norn does not write

- Tests of trivial wrappers, getters and argument plumbing.
- Tests of `arch`'s internals. `arch` is checked through norn's outputs (tests 1, 2, 8),
  not re-tested.
- Mock-heavy tests of `duk` or database internals. norn tests at the `norn.data`
  boundary against fixture panels.
- Snapshots of large outputs or of report wording. The golden fixture is deliberately
  small.
- Statistical "accuracy is good" tests on real data in CI. Accuracy is evidence for G3
  and G6, not a test.
- The same check at several layers. A store-side check of what norn computed is
  fafnir's (the project test strategy names the two deliberate repeats: invariants and
  the contract).
- Tests that chase a coverage percentage.

## Budget

The CI suite stays under about three minutes, as fu's does. Simulations use fixed
seeds and the shortest series that gives the stated tolerance; the golden fixture is
computed once per test session and shared (about 50 securities × 13 refits × 2 models,
about a minute on one core); the cross-check job reuses a cached `ag` build, so it is
the comparison, not a C++ build. Anything
slower — a synthetic year of 5,300 securities, the pilot, the full backfill — is a
measured run recorded against the budgets and fafnir's sizing report, not a CI test.

## Beyond CI

- **The pilot (G3)**: accuracy against the benchmarks, fallback and pending counts, DQ
  results, and measured size and time.
- **The independent audit (G4)**: a reviewer who did not write the code checks the
  walk-forward, point-in-time and scoring logic against the methodology. Each finding's
  fix lands with a test that fails on the audited release.
- **Sign-off (G6)**: a real historical run reproduced from its manifest on the host,
  and the full-history accuracy report.
