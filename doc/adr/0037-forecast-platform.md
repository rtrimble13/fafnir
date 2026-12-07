# ADR 0037: Forecast platform: a phased project of estimates, forecasts and their accuracy, built beside the factor platform

- Status: Accepted (G1, 2026-12-06)
- Date: 2026-12-06
- Decided at: G0 ([doc/plans/forecast-open-questions.md](../plans/forecast-open-questions.md),
  Q12, Q2, Q6, Q7, Q9 and Q13)
- To be implemented by: every milestone of the
  [forecast platform roadmap](../plans/forecast-platform-roadmap.md): VM-A0 to VM-A14
  (Phase A), VM-B0 to VM-B6 (Phase B), VM-C1 to VM-C3 (Phase C)
- Related: [ADR 0023](0023-factor-data-platform.md) (the factor platform, the model
  this one is built beside), [ADR 0028](0028-point-in-time-classification-from-edgar.md)
  (the history sector aggregates wait on), ADRs
  [0038](0038-forecast-storage.md) to [0044](0044-duk-forecast-reads.md) (the parts),
  norn ADR 0003 (in norn's [docs/adr/](https://github.com/rtrimble13/norn/tree/main/docs/adr)), the
  [master roadmap](../plans/operation-fafnir-forecasts-master-roadmap.md)
- RV-IDs: RV1, RV2, RV3, RV13, RV14, RV17

## Context

fafnir holds prices, corporate actions, bitemporal fundamentals and Treasury rates
from 1998, and from the factor platform (ADR 0023) a factor model's outputs. It holds
no estimate or forecast of a security's return or volatility. Backtests, capital
market assumptions (CMAs), `po` and `risky` each need one, point in time and with a
record of how accurate it was.

The forecasts are computed outside fafnir, by a new package, `norn`, on `fu`'s
pattern. fafnir's part is the same as for the factor model: supply the inputs, store
the outputs with lineage, check them, and serve them through `duk`.

Two facts shaped the scope. fu's backfill (factor platform M9) has not run, so no
factor history exists to project a security's risk through. And a per-security
univariate forecast is mostly a forecast of specific risk, which the factor model
already models; it is a benchmark and a fallback, not the primary security-level
forecast once the factor history exists (memo, Q12).

## Decision

1. **One project, three phases.**

   | Phase | Milestones | Starts when | Builds |
   |---|---|---|---|
   | A | VM-A0 to VM-A14 | G1 | Everything independent of the factor platform: realized estimates; volatility forecasts for securities, aggregates, asset classes and ETFs; the security-return benchmarks; the CMAs and the asset-class covariance; the store, loader, scoring, checks and `duk forecast` |
   | B | VM-B0 to VM-B6 | fu's M9 is loaded into production and `duk factor` is released at that state (Q12, Q9) | The factor covariance's term structure F(h); specific-volatility models; the composed security variance x′F(h)x + s²(h); factor-implied returns; ETF look-through from SEC N-PORT (Q13) |
   | C | VM-C1 to VM-C3 | the macro effort serves inflation, VIX and real growth by vintage (Q9) | Those series in the CMAs and as the market-volatility benchmark |

   Phase A's one dependency on the factor platform is a deferral, not a block: a
   score whose window spans a delisting stays pending until fu's imputed return is
   loaded ([ADR 0040](0040-forecast-point-in-time-rules.md)).

2. **The catalog, by phase** (Q2). Each family names its benchmark.

   | Family | Phase A | Benchmark | Phase B | Phase C |
   |---|---|---|---|---|
   | Realized estimates | Trailing total and excess returns over 1, 3, 6, 12, 36 and 60 months; close-to-close volatility over 21, 63, 252 sessions; EWMA volatility; Yang–Zhang and Parkinson over 21 and 63; downside semideviation | none: they are measurements | — | — |
   | Volatility forecasts | EWMA, GARCH(1,1)-t, GJR(1,1)-skew-t, HAR-RV; 1–252 sessions derived from stored state, with a cap and blend above 63; VaR and ES at 95% and 99% for 1 and 10 days | EWMA | the composed security variance, primary where fu covers the security; ETF look-through | VIX as benchmark and HAR regressor for the market |
   | Security returns | James–Stein shrunk mean; CAPM-implied (rf + Vasicek β × ERP); 21, 63, 126, 252 sessions, month-end | the shrunk mean | factor-implied returns | — |
   | Long horizon | Aggregate and asset-class volatility at 3, 5, 10 years; CMAs by building blocks (equity), yield and roll-down (Treasuries), cash; a reverse-optimization cross-check; bands | named in norn's methodology; to be confirmed at VM-A5 | — | breakeven and survey inflation; real growth |
   | Covariance | asset classes | — | F(h) | — |

   Later, and not in v1: EGARCH, forecast combinations, filtered historical
   simulation, the Nyblom test, and 1- or 5-day return forecasts. A zero excess
   return is the stated short-horizon return forecast.

3. **The promotion rule.** A model reaches production for a family, horizon and
   level only by beating that family's named benchmark out of sample. For variance
   the loss is QLIKE, compared by a Diebold–Mariano test with HAC standard errors
   (at least h−1 lags). For returns it is the out-of-sample R² against the benchmark
   with the Clark–West test. The owner decides at G3 on the pilot and at G6 on the
   full history. A model that has not beaten its benchmark is stored and scored, and
   is never served as the default. The benchmark always stays computed and scored,
   so the comparison never ends.

4. **Coverage** (Q6).
   - **Securities:** common stock, ETFs and funds in fafnir's coverage universe,
     while they trade. A security needs 252 sessions for the realized estimates, 504
     for a GARCH-family fit, and 63 for EWMA and HAR. Range-based estimators are
     refused for a fund whose bars have no range (ADR 0041).
   - **Aggregates:** the cap-weighted market and five point-in-time size buckets.
     **Sector aggregates are refused until ADR 0028's history is loaded and
     reviewed.** Today's classification is never used in their place.
   - **CMA asset classes:** US equity, US Treasuries in three duration buckets, and
     cash, from 2001; international developed, emerging, investment-grade credit,
     high yield, TIPS, REITs and commodities from their proxy ETF's inception plus a
     warm-up. Nothing is spliced, and every CMA table lists the classes absent.
   - **History:** realized estimates from 1999-01-04. Forecast origins from
     **2001-01-02**, which gives two years of warm-up after the survivorship floor.

5. **Covariance** (Q7). An asset-class covariance for the CMAs, Ledoit–Wolf-shrunk
   monthly sample and EWMA, refused if not positive semi-definite, never repaired.
   F(h) in Phase B. DCC is deferred. **No security-level covariance of norn's own**:
   that is fu's (portable ADR 0058).

6. **Until Phase C**, the CMAs use a fixed inflation and a fixed real-growth
   assumption, set in the model configuration. A change to either is a new model
   version, and every CMA table states them as assumptions, not data.

7. **Conventions**, fixed once in the master roadmap and repeated here unchanged:

   | Item | Convention |
   |---|---|
   | Units | Decimal everywhere (0.012, never 1.2) |
   | Returns | Total returns from fafnir's one definition (`panel_prices.total_return`). Models use **log** total returns, r = ln(1+R). Excess returns subtract ln(1 + `rf_return`) from `mart.fn_risk_free` |
   | Origin | The close of session t. A forecast with origin t uses only data known at that close |
   | Horizon | XNYS sessions: 1, 5, 21, 63, 126, 252; long horizons 3, 5, 10 years = 756, 1,260, 2,520 sessions |
   | Target window | Sessions t+1 … t+h |
   | Variance | Stored, per session, of log returns. A horizon's variance is the sum of its sessions' variances |
   | Annualization | Volatility × √252 when shown. Returns annualized by compounding (geometric). CMAs report the geometric and arithmetic forms |
   | Delisting | A delisting inside the window is part of the realized target, with fu's imputed return (Q11) |
   | Provenance | Every forecast row is `live` (made on its origin's night) or `backfilled` (reconstructed later) |

   Three terms are used precisely in ADRs 0038 to 0044. A **model** is a named,
   versioned configuration (`us_vol_v1`, `us_ret_v1`, `us_cma_v1`); a **model
   version** is immutable once published. A **method** is one estimator inside a
   model version (EWMA, GARCH-t, GJR-skew-t, HAR). A **series** is a registry
   definition: target × method of a model version × horizon set × level, with a
   role, `benchmark` or `challenger`
   ([ADR 0039](0039-forecast-outputs-load-from-run-artifacts.md); norn ADR 0008).

8. **Independence rules** (RV14, RV17).
   - **No dorq code change.** Its gaps are filed as issues at VM-A10
     ([ADR 0042](0042-forecast-data-quality.md)).
   - **No refactor of the factor platform.** The forecast loader copies the factor
     loader's pattern and imports only helpers M9 does not change. Everything
     factor-derived is Phase B.
   - **Additive only.** Every migration creates; none alters an existing object.
     `panel_bars` is a new read beside `panel_prices`, which is unchanged.
   - **Shared numbers** (ADRs 0037–0044, migration 0058; 0056 went to `panel_bars`, 0057 is left to the indicators effort's migration) are taken when each pull
     request opens, and renumbered by rebase if another effort takes them first.
   - **The host** runs the forecast step after `fafnir-dq`, outside the factor
     step's budget, and the backfill never at the same time as fu's
     ([ADR 0043](0043-forecast-pipeline-operations.md)).

## Consequences

- The warehouse gains a second kind of derived data, computed outside this
  repository. Its correctness is norn's; its integrity on arrival, storage, checking
  and serving are fafnir's, exactly as for the factor model.
- The per-security univariate forecasts are built first and kept after Phase B, as
  the benchmark the composed variance must beat and as the only forecast for
  securities fu does not cover.
- The security-return benchmarks accumulate a track record from Phase A, so Phase
  B's factor-implied returns have something to be compared with on day one.
- The known limitations of the inputs become the forecasts' and are stated wherever
  results are described (master roadmap, "Known limitations"): prices are not
  bitemporal; risk-free vintages are all `estimated`; delisting returns are fu's
  imputation; fund attributes are point in time only from 2026; long horizons have
  few independent observations and carry no significance claims.

## Alternatives considered

- **Per-security models as the primary security level, fully independent** (Q12
  option 2). Two security-level risk views would coexist, and `po` would see a
  volatility that disagrees with fu's covariance.
- **Factor-only security level** (Q12 option 3). Cheapest, but nothing to compare
  the factor projection with, and no forecast for funds or non-US-equity ETFs.
- **The full catalog in v1** (Q2 option 2). Combinations, EGARCH, FHS, short return
  forecasts and security-level 3–10-year volatility: more storage, compute and
  scoring for little added value.
- **Volatility only in v1** (Q2 option 3). Fastest to a first output, but `po` and
  the CMAs would wait.
- **Sector aggregates on today's classification now, flagged** (Q6 option 2). A
  known look-ahead in a backtest panel.
- **A narrower universe: the estimation universe only, no ETFs** (Q6 option 3).
  `po` loses ETF coverage and the CMAs lose most classes.
- **DCC-GARCH for the asset classes in v1** (Q7 option 3). Deferred until its cost
  and benefit are measured.

## What this does not decide

- The storage, contract, point-in-time rules, bulk read, data quality, operations
  and reads: ADRs 0038 to 0044.
- The estimators' formulas, the cap and blend rule, and the evaluation statistics:
  norn's methodology ([docs/methodology.md](https://github.com/rtrimble13/norn/blob/main/docs/methodology.md))
  and its ADRs.
- Phase B's and Phase C's designs. Each milestone gets its ADR when it starts,
  because its design depends on the data as loaded. N-PORT ingestion is its own
  fafnir ADR at VM-B4.
