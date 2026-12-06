# ADR 0003: The catalog by phase, each family's benchmark, and how a model is promoted

- Status: Accepted (G1, 2026-12-06)
- Date: 2026-12-06
- Decided at: G0, 2026-12-06 (memo Q12 option 1, Q2 catalog 1, Q7 option 1, Q11 (a),
  Q11b option 1, Q13 option 1)
- Related: [ADR 0004](0004-coverage-universe-aggregates-and-asset-classes.md),
  [ADR 0005](0005-walk-forward-cadence-and-fallback.md),
  [ADR 0007](0007-evaluation-and-diagnostics.md),
  [ADR 0008](0008-versions-registry-and-lifecycle.md); methodology, the sections on
  each family and on scoring; fafnir ADR 0037 (the platform), ADR 0040 (point-in-time
  rules and the delisting return); fu ADR 0003 (fu's imputed delisting return)
- RV-IDs: RV1, RV3, RV13, RV14

## Context

The original catalog was broad: combinations, EGARCH, filtered historical simulation,
one- and five-day return forecasts, security-level volatility at 3–10 years. The memo
(Q2) trimmed it to what has a use and a benchmark. Q12 then split it: anything built
on fu's factor model waits for fu's backfill (M9), so it cannot be in Phase A without
breaking independence (RV14). The macro series (inflation, VIX, growth) wait for the
macro effort (Q9).

A forecast without a benchmark is unfalsifiable: a GARCH model that loses to EWMA out
of sample adds cost and noise. A per-security historical mean is close to useless as
an expected return (about 9.5% a year of standard error for a 30%-volatility stock
over ten years), so Phase A's return forecasts are benchmarks themselves, built so
their track records exist before Phase B's factor-implied returns are compared with
them.

## Decision

### The catalog

1. **Phase A** (VM-A4, VM-A5), independent of the factor platform:

   | Family | Series | Benchmark | Model name |
   |---|---|---|---|
   | Realized estimates (security, aggregate) | Trailing total and excess returns at 1, 3, 6, 12, 36, 60 months; close-to-close volatility over 21, 63, 252 sessions; EWMA volatility (λ = 0.94); Yang–Zhang and Parkinson volatility over 21 and 63 sessions; downside semideviation | none: estimates, not forecasts | model-independent ([ADR 0008](0008-versions-registry-and-lifecycle.md)) |
   | Volatility (security, aggregate, asset class, ETF) | GARCH(1,1)-t, GJR(1,1)-skew-t, HAR-RV; horizons 1–252 sessions derived from stored state; cap and blend above 63; VaR and ES at 95% and 99% for 1 and 10 days | **EWMA** | `us_vol_v1` |
   | Security returns | James–Stein shrunk mean; CAPM-implied (rf + Vasicek β × ERP); 21, 63, 126, 252 sessions, month-end, each with its predictive standard deviation | both are benchmarks; zero excess return is the stated forecast below 21 sessions | `us_ret_v1` |
   | Long horizon and CMAs (aggregate, asset class) | Volatility at 3, 5, 10 years; equity by building blocks with fixed inflation and real-growth assumptions; Treasuries by yield and roll-down; cash; a reverse-optimization cross-check; bands | the class's trailing historical figures, as a track record | `us_cma_v1` |
   | Covariance (asset classes) | EWMA | **Ledoit–Wolf-shrunk sample** | `us_cma_v1` |
   | Scoring of fu's one-day risk forecasts | fu's specific risk and factor-implied variance, once fu's runs are loaded | EWMA | read, not produced |

2. **Phase B** (VM-B1 to VM-B5), after fu's M9 is loaded: the factor covariance's
   horizon term structure F(h); specific-volatility models on fu's specific returns;
   the composed security variance x′F(h)x + s²(h), which becomes the primary security
   volatility where fu covers the security; factor-premia forecasts and
   factor-implied expected returns, scored against Phase A's return benchmarks; ETF
   look-through for US-equity ETFs from SEC N-PORT. Each Phase B series names the fu
   model version it reads. Each Phase B milestone writes its own ADR when it starts.
3. **Phase C** (VM-C1 to VM-C3), after the macro effort serves its series by vintage:
   breakeven and survey inflation in the CMAs; VIX as the market's volatility
   benchmark and a HAR regressor; real-growth inputs. Until then the CMAs' inflation
   and real growth are fixed numbers in `us_cma_v1`'s configuration, stated as
   assumptions in every CMA table; changing one is a new model version.
4. **Later, not planned:** EGARCH, forecast combinations, filtered historical
   simulation, Nyblom stability tests, DCC for asset classes.

### Benchmarks and promotion

5. **Every forecast family names its benchmark, and the benchmark is always computed**
   in every version of its model, at every level the family covers. A benchmark is
   never removed while a challenger depends on it for its score.
6. **A challenger is served as the default only after beating its benchmark out of
   sample** (fafnir ADR 0037 §3). Beating is judged per family, horizon and level, on
   an evaluation report ([ADR 0007](0007-evaluation-and-diagnostics.md)) over
   out-of-sample origins: for volatility, QLIKE compared by a Diebold–Mariano test on
   HAC errors with at least h − 1 lags; for returns, out-of-sample R² against the
   benchmark with the Clark–West test. The owner decides at G3 on the pilot and at G6
   on the full history. A challenger that has beaten its benchmark becomes `active`
   in a model version published after that evidence
   ([ADR 0008](0008-versions-registry-and-lifecycle.md)); one that has not is still
   computed, stored and scored, and is **never served as the default** — the
   benchmark is. The benchmark stays computed and scored beside every challenger, so
   the comparison never ends. A model can therefore be the default at the aggregate
   level and not at the security level, or at 21 sessions and not at 252.
7. **Long horizons and CMAs are reported, not tested.** With few independent
   observations, the 3–10-year figures and the CMAs carry a track record over rolling
   vintages, without significance claims. `us_cma_v1` is published on the owner's
   review of that record and of the reverse-optimization cross-check, not on a test;
   the evaluation report states this.

### Covariance

8. **norn's only covariance is between asset classes** in Phase A: the Ledoit–Wolf
   shrunk monthly sample and EWMA, each checked positive semi-definite and **refused,
   never repaired**, if it is not. Phase B adds F(h) from fu's factor covariance.
   norn produces **no security-level covariance**: that is fu's.

### Delisting returns, from norn's side

9. **A realized target includes the delisting return.** A delisting inside a target
   window is part of the realized return, with fu's imputed return, read through
   `duk factor specific` as the `total_return` on the row fu flags `return_imputed`,
   from fu's production model's current run, recorded in the target's lineage
   (fafnir ADR 0040 §8). norn has no second
   implementation of fu's rule.
10. **The pending rule.** A target whose window contains a delisting for which fu's
    imputed return is not loaded is **pending**: not scored, not dropped. When fu's
    return is loaded, the next `norn score` scores it and recomputes the affected
    accuracy aggregates. Every accuracy result states its pending count.
11. **Securities fu does not cover.** A fund or ETF that closes gets a zero return
    after its last bar (liquidated at net asset value). Any other uncovered security
    whose window contains its delisting is **refused**: not scored, and counted by
    reason. An aggregate target with a pending member is pending. **An aggregate
    target with a refused member is refused too**, counted, with the member named in
    its lineage (fafnir ADR 0040 §8 leaves this choice to norn). Nothing is imputed
    for the member and the aggregate is not reweighted without it. How often this
    refuses aggregate targets is measured on the pilot (G3); if it is material, the
    rule is revisited by an amendment, not by a quiet change.

## Consequences

- Phase A builds the track records Phase B's models must beat, before Phase B exists.
- Every promotion is backed by a stored, reproducible evaluation report.
- Until fu's M9 is loaded, scores spanning a delisting are pending. That defers a few
  security rows and any aggregate containing one; it blocks no milestone.
- A losing challenger still costs its compute and storage. That is the price of a
  comparison that never ends, and the reason a challenger with no prospect is removed
  in a new version through the lifecycle rather than kept indefinitely.

## Alternatives considered

- **The full original catalog in v1 (Q2 option 2).** More storage, compute and scoring
  for little added value.
- **Volatility only in v1 (Q2 option 3).** `po` and the CMAs would wait.
- **Per-security models as the primary security level (Q12 option 2).** Two
  security-level risk views, one disagreeing with fu's covariance.
- **Scoring through delistings without the return, flagged (Q11b option 2).** An
  interim accuracy record biased in a known direction.
- **The delisting rule reimplemented in fafnir or norn (Q11 (b), (c)).** Two
  implementations of one rule.
