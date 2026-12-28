# Operation Fafnir — Forecasts: master roadmap

- Status (2026-12-28): **G1 passed 2026-12-06; Phase 3 (build) started; G2 passed
  2026-12-07; G3, the pilot, is next.** Decisions approved at G0 and the planning set
  at G1, both on 2026-12-06; the ADRs below are *Accepted*. G2: arima-garch v1.4.0
  released, and norn's two-layer cross-check passing in CI on its committed series
  (rtrimble13/norn#50). Since then: VP1's host steps are done (2026-12-19:
  [fafnir#354](https://github.com/rtrimble13/fafnir/issues/354),
  [#355](https://github.com/rtrimble13/fafnir/issues/355)); VM-A0's issues are all
  closed in arima-garch, and their last fixes were released in v1.5.0 (2026-12-27); norn
  is at 0.39.1 and fafnir at 3.86.0; all eleven `duk forecast` commands are built
  (fafnir 3.84.0), and norn's scoring is complete (A8-6, norn#88, 0.38.0). The pilot
  (VM-A11) waits only on the host: `duk forecast` live there (fafnir#365), the dorq
  forecast profile (fafnir#368) and a current norn (0.32.0 is installed). Before
  norn 0.39's CMA model can run, the three yield series added to the inventory for it
  (`DFII5`, `DFII7`, `HQMCB7YR`; fafnir#513) must be loaded there too. The status of each milestone is in
  [forecast-platform-roadmap.md](forecast-platform-roadmap.md) and each repository's
  roadmap.
- This is the one document that covers the whole project. Each repository has its
  own roadmap with the detail:

  | Repository | Its roadmap | Its ADRs |
  |---|---|---|
  | `rtrimble13/fafnir` (this one) | [forecast-platform-roadmap.md](forecast-platform-roadmap.md) | [0037](../adr/0037-forecast-platform.md) to [0044](../adr/0044-duk-forecast-reads.md) |
  | `rtrimble13/norn` (created at VM-A1) | [ROADMAP.md](https://github.com/rtrimble13/norn/blob/main/ROADMAP.md) (drafted here, moved there at VM-A1) | [docs/adr/](https://github.com/rtrimble13/norn/tree/main/docs/adr), 0001 to 0009 |
  | `rtrimble13/arima-garch` | `docs/roadmap.md` | `docs/adr/0001` (its first ADR log) |
  | `rtrimble13/alpha-tango` | `docs/roadmap.md` | `docs/adr/0004` |
  | `rtrimble13/portable` | `docs/roadmap.md` | `docs/adr/0063` |
  | `rtrimble13/fu` | `ROADMAP.md` (a line: what norn reads from fu) | none |

- Companions here: the [open-questions memo](forecast-open-questions.md) (the
  evidence and the owner's decisions), the [test strategy](forecast-platform-test-strategy.md),
  the [sizing report](forecast-platform-sizing.md), and norn's
  [methodology](https://github.com/rtrimble13/norn/blob/main/docs/methodology.md).
- Modelled on the factor expansion's [master roadmap](operation-fafnir-master-roadmap.md).

## Contents

- [Mission](#mission)
- [Conventions](#conventions)
- [Requirements](#requirements)
- [What was decided](#what-was-decided)
- [Phases](#phases)
- [Milestones](#milestones)
- [Dependencies](#dependencies)
- [Gates](#gates)
- [Operator actions](#operator-actions)
- [Independence from the efforts in flight](#independence-from-the-efforts-in-flight)
- [Known limitations](#known-limitations)
- [Names](#names)
- [Requirements traceability](#requirements-traceability)
- [Definition of done](#definition-of-done)

## Mission

Expand fafnir to hold security **return and volatility estimates and forecasts**,
so that it supports backtesting, factor modelling, capital market assumptions
(CMAs) and portfolio optimization. Estimates and forecasts are point in time,
traceable to the run that made them, scored against what actually happened, and
served through `duk`.

At the end:

- **norn**, a new Python package on `fu`'s pattern, computes:
  - realized estimates;
  - volatility forecasts (EWMA, GARCH-t, GJR-skew-t, HAR) with VaR and ES;
  - security-return benchmarks;
  - capital market assumptions with an asset-class covariance;
  - after fu's backfill, factor-based security risk and factor-implied
    expected returns.

  It scores every forecast against its benchmark. It reads only through `duk`
  and writes only run artifacts.
- **fafnir** stores the outputs: small tables in a `forecast` schema, and
  security-level panels in a `forecast/` area of its Parquet store. They are
  loaded by a sibling of the factor loader, checked by SQL and by dorq, and
  served through `duk forecast`, the HTTP API and MCP, with an as-of rule a
  backtest can rely on.
- **arima-garch** is the independent cross-check of the GARCH implementation in
  norn's CI. It gets its first ADR log, a roadmap, and the fixes that make it a
  trustworthy reference.
- **alpha-tango** gains a `risk-and-forecasting` domain of four analyst skills.
  fafnir and norn carry the operations skills.
- **portable** records that `po` and `risky` read forecasts through `duk`, and
  that no forecasting engine lives there.

**Out of scope:**
- security-level covariance (fu's);
- short-horizon alpha models and any second characteristics model (fu's
  territory);
- changes to dorq;
- refactoring the factor platform;
- macro series fetched around fafnir;
- vendor data purchases;
- trade execution.

## Conventions

Fixed here once; the data dictionary and norn's methodology repeat them, never
redefine them.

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
| Model and method | A **model** is the versioned, published bundle (`us_vol_v1` version 2). A **method** is one estimator inside it (EWMA, GJR-skew-t, HAR). A **series** is target × method × horizon set × level, with a role: benchmark or challenger (fafnir ADR 0039) |

## Requirements

The project's own IDs, prefixed so they cannot be confused with the factor
platform's R1–R16:

| ID | Requirement |
|---|---|
| RV1 | Estimates (realized) and forecasts (origin and horizon) of return and volatility at short, intermediate and long horizons |
| RV2 | Minimal look-ahead: walk-forward, point-in-time inputs, survivorship-free, a leakage test |
| RV3 | Accuracy built in: targets stored at maturity, every forecast scored against its benchmark, accuracy stored and served |
| RV4 | Lineage: every row carries its run, and every run records its model version, configuration hash, code versions and input lineage |
| RV5 | `duk` connectivity: CLI, Python, HTTP API and MCP, with a backtest-safe as-of rule |
| RV6 | Statistical diagnostics of forecast accuracy and model fit |
| RV7 | Series added and removed at any time through a registry and lifecycle commands, never a schema change |
| RV8 | Complete documentation |
| RV9 | Automation; agent-operable build and maintenance |
| RV10 | Thoughtful tests |
| RV11 | Roadmaps, ADRs and issues in every affected repository |
| RV12 | Operations skills in fafnir and norn; analyst skills in alpha-tango |
| RV13 | Usable by backtests, factor modelling, CMAs, `po` and `risky` |
| RV14 | Independence from the efforts in flight |
| RV15 | Data quality of inputs and outputs |
| RV16 | Capacity sized, measured and within the host's limits |
| RV17 | Purely additive |

## What was decided

The owner approved these at G0 on 2026-12-06. The evidence and the options are in
the [memo](forecast-open-questions.md). Each is recorded as an ADR in the
repository it binds.

| Question | Decision | ADR |
|---|---|---|
| Q12 Shape | **Phased.** Phase A is independent of the factor platform. Phase B, the factor-based security level, waits on fu's M9. Phase C, the macro inputs, waits on the macro effort | fafnir 0037; norn 0003 |
| Q1 Engine | A new Python engine, **norn**, on fu's pattern; `arch` (pinned) for the GARCH family; arima-garch as the CI cross-check. Confirmed by spikes S1/S2. No variance targeting in v1. The exact skew-t asymmetry weight κ computed and stored per fit. A two-layer cross-check | norn 0002; arima-garch 0001 |
| Q2 Catalog | Trimmed and phased (below). Each family names its benchmark, and a model reaches production only by beating it out of sample | fafnir 0037; norn 0003 |
| Q6 Coverage | Common stock, ETFs and funds while they trade. Aggregates are the market and point-in-time size buckets, plus SIC sectors once fafnir ADR 0028's history is loaded (today's classification is refused). CMA classes as listed below. Realized estimates from 1999; forecast origins from 2001-01-02 | fafnir 0037; norn 0004 |
| Q3 Loading | A new `forecast` schema with `mart.v_forecast_*` views. A sibling store area, `/mnt/fafnir-data/forecast`. A sibling `fafnir forecast` loader that shares only stable helpers. Its own contract, vendored by norn. A series is a registry definition. Store state and derive horizons on read | fafnir 0038, 0039; norn 0006 |
| Q8 Cadence | Daily origins for realized estimates and volatility state. Month-end origins for stored horizons ≥ 63, returns, long horizons, CMAs and covariance. Monthly refits on a rolling window of at most 2,520 sessions (minimum 504), with a daily fixed-parameter filter between them | norn 0005 |
| Q4 / Q4b Quality and evaluation | Input DQ flags are carried on the forecast, never used to drop it. dorq is primary for per-series output anomalies, config-only, in a forecast-only namespace, and never blocks a promotion. Set-based checks, and two interim checks for dorq's gaps, are SQL. Evaluation lives in norn in two layers | fafnir 0042; norn 0007 |
| Q11 / Q11b Delistings | The delisting return is the `total_return` on the rows fu flags `return_imputed`, read through `duk factor specific`. A target spanning a delisting stays **pending** until it is loaded. A fund or ETF that closes gets zero after its last bar. Other uncovered securities are refused and counted | fafnir 0040; norn 0003 |
| Q13 ETFs | In Phase B, look-through for US-equity ETFs from SEC N-PORT (2019 on), with returns-based exposures as cross-check and pre-2019 method | fafnir ADR at VM-B4; norn ADR at VM-B5 |
| Q7 Covariance | Asset-class covariance for the CMAs (Ledoit–Wolf and EWMA), refused if not positive semi-definite. The factor covariance's term structure F(h) in Phase B. No security-level covariance of norn's own | norn 0003 |
| Q9 Dependencies | Phase B on fu M9 and N-PORT. Phase C on the macro effort: inflation, VIX, real growth. Until then, the CMAs use fixed inflation and real-growth assumptions in the model configuration, stated as assumptions | fafnir 0037 |
| Q5 Capacity | Grow **both volumes to 160 GB** before Phase A's production load. No more CPU or memory. Tuned Parquet encoding (dictionary off, BYTE_STREAM_SPLIT, zstd 3) | fafnir 0038, 0043; [sizing](forecast-platform-sizing.md) |
| Q10 Names | `norn`; `forecast`; `duk forecast`; RV, VM-A/B/C, VP | — |

### The catalog by phase

| Family | Phase A | Phase B | Phase C |
|---|---|---|---|
| Realized estimates (security, aggregate) | Trailing total and excess returns at 1, 3, 6, 12, 36 and 60 months. Close-to-close volatility over 21, 63 and 252 sessions. EWMA volatility. Yang–Zhang and Parkinson volatility over 21 and 63 sessions. Downside semideviation | — | — |
| Volatility forecasts (security, aggregate, ETF) | EWMA (benchmark), GARCH(1,1)-t, GJR(1,1)-skew-t and HAR-RV. Horizons 1–252 sessions, derived from stored state. A cap and blend above 63 sessions. VaR and ES at 95% and 99% for 1 and 10 days | The composed security variance x′F(h)x + s²(h) becomes primary where fu covers the security. ETF look-through | VIX as benchmark and HAR regressor for the market |
| Security returns | Benchmarks: the James–Stein shrunk mean and CAPM-implied (rf + Vasicek β × ERP), at 21, 63, 126 and 252 sessions, month-end | Factor-implied returns from factor-premia forecasts, scored against Phase A's benchmarks | — |
| Long horizon (aggregate, asset class) | Volatility at 3, 5 and 10 years. CMAs: equity building blocks with fixed assumptions; Treasuries by yield and roll-down; cash. A reverse-optimization cross-check. Bands | — | Breakeven and survey inflation; real growth |
| Covariance | Asset classes | F(h) | — |
| Scoring | Every family against its benchmark. fu's one-day risk forecasts too, once loaded | Factor-based against univariate | — |

## Phases

- **Phase A**, VM-A0 to VM-A14. Starts at G1 and is independent of the factor
  platform. One exception: scores whose window spans a delisting stay pending
  until fu's backfill is loaded (Q11b). That is a deferral of a few rows, not a
  block.
- **Phase B**, VM-B0 to VM-B6. Starts when fu's M9 is loaded into production and
  `duk factor` is released at that state. Each milestone gets its ADR when it
  starts, since its design depends on the factor data as loaded.
- **Phase C**, VM-C1 to VM-C3. Starts when the macro effort serves the series by
  vintage.

## Milestones

| ID | Milestone | Repository | Depends on | RV-IDs |
|---|---|---|---|---|
| VP1 | Host readiness: grow the backup and data volumes to 160 GB; the root-disk tripwire ([fafnir#331](https://github.com/rtrimble13/fafnir/issues/331)); install norn and its pinned `arch` on the host; restart `fafnir-api` after each release | operator | — (before VM-A11's full load) | RV16 |
| VM-A0 | arima-garch as a reference: exit codes, deterministic fits, the Normal log-likelihood constant, no wall-clock in the model file, full-precision forecasts, a filter-only path, the Ljung–Box investigation; its ADR log and roadmap | arima-garch | — | RV10, RV11 |
| VM-A1 | norn scaffold: repository, package, CI, version gate and release automation, `CLAUDE.md`, the drafted docs moved in, the build and install scripts | norn | G1 | RV9, RV11 |
| VM-A2 | Forecast schema foundations: the `forecast` schema (migration 0059), roles and grants, `mart.v_forecast_*` views, the store area and configuration, the manifest and registry JSON schemas (contract version 1), `fafnir forecast registry sync` | fafnir | G1 | RV4, RV7, RV17 |
| VM-A3 | `panel_bars`: a bulk point-in-time read of adjusted OHLC with a lineage block, added beside the existing panel reads | fafnir | G1 | RV2, RV5 |
| VM-A4 | norn estimation core: the data layer on `duk`, the coverage universe, realized estimators, EWMA, GARCH-t, GJR-skew-t with κ, HAR, aggregates, the walk-forward driver (monthly refit, daily filter, rolling window), the fallback rule, the two-layer cross-check against arima-garch | norn | VM-A1, VM-A3; the cross-check needs VM-A0 | RV1, RV2, RV9 |
| VM-A5 | Returns and CMAs: the security-return benchmarks, asset-class proxies, the CMAs with their stated assumptions and bands, the asset-class covariance, the reverse-optimization cross-check | norn | VM-A4 | RV1, RV13 |
| VM-A6 | Artifacts and runs: the writer, the manifest (contract v1, vendored), run state, `norn backfill` in chunks, `norn run reproduce`, model versions and the series registry export | norn | VM-A2 (contract), VM-A4 | RV4, RV7 |
| VM-A7 | Loader and store: `fafnir forecast load\|runs\|verify\|promote\|purge`, the partition register, structural checks, retention and the backup copy's retention | fafnir | VM-A2, VM-A6 | RV3, RV4, RV15, RV17 |
| VM-A8 | Scoring and diagnostics: realized targets at maturity, the pending rule, the generic evaluation layer and the model layer, accuracy aggregates, fit diagnostics, thresholds; loaded to fafnir | norn, fafnir | VM-A5, VM-A6, VM-A7 | RV3, RV6 |
| VM-A9 | `duk forecast`: reads over a DSN, the HTTP API and MCP; the as-of and provenance rules; horizons derived on read; `doc/duk.md` with worked examples | fafnir | VM-A7 | RV5, RV13 |
| VM-A10 | Output data quality: SQL set-based checks and the two interim checks; the dorq forecast profile in its own namespace; the dorq issues filed | fafnir | VM-A7 | RV15 |
| VM-A11 | Backfill: the pilot (1–3 years, G3), the independent audit (G4), then full history from 2001 (G5, after VP1) | all | VM-A8, VM-A9, VM-A10, G2 | RV1, RV2, RV3, RV16 |
| VM-A12 | Daily automation: the `fafnir-forecasts` unit and its ordering, `monitor.sh` and the morning report, runbooks; the `fafnir-forecasts` skill; norn's `add-series`, `retire-series` and `promote-model` skills | fafnir, norn | VM-A11's pilot | RV9, RV12 |
| VM-A13 | alpha-tango `risk-and-forecasting`: `volatility-outlook`, `capital-market-assumptions`, `expected-return-review`, `forecast-model-health` | alpha-tango | VM-A8, VM-A9 | RV12, RV13 |
| VM-A14 | Phase A handover: documentation complete, the data dictionary gate, the traceability matrix, G6 | all | all of Phase A | RV8, RV11 |
| VM-B0 | Phase B readiness: fu M9 loaded and `duk factor` released at it; Phase B's ADRs written and accepted | fafnir, norn | fu M9 | RV14 |
| VM-B1 | F(h): the factor covariance's horizon term structure from fu's factor returns | norn, fafnir | VM-B0 | RV1 |
| VM-B2 | Specific-volatility models on fu's specific returns; the composed security variance; promotion over the univariate models only by beating them (QLIKE, Diebold–Mariano) | norn, fafnir | VM-B1 | RV1, RV3 |
| VM-B3 | Factor-premia forecasts and factor-implied expected returns, scored against Phase A's benchmarks | norn, fafnir | VM-B0 | RV1, RV13 |
| VM-B4 | SEC N-PORT holdings as a new fafnir source: landing → core, point in time by acceptance date, with a dated map from each ETF to its SEC series and class IDs and a one-quarter trial before the full load; its own ADR | fafnir | VM-B0 | RV2, RV17 |
| VM-B5 | ETF look-through: holdings carried as units, exposures and composed risk, refused below 95% covered weight; returns-based exposures as cross-check and pre-2019 method | norn, fafnir | VM-B2, VM-B4 | RV1, RV13 |
| VM-B6 | Phase B backfill, review and handover | all | VM-B1 to VM-B5 | RV3, RV16 |
| VM-C1 | Breakeven and survey inflation in the CMAs, read by vintage | norn | the macro effort | RV1 |
| VM-C2 | VIX as benchmark and HAR regressor for market volatility | norn | the macro effort | RV1, RV3 |
| VM-C3 | Real-growth inputs to the equity building blocks | norn | the macro effort | RV1 |

dorq, fu, fit and dismal have no milestone:
- **dorq**: its issues (below) are filed at VM-A10 and built in its own time.
- **fu**: nothing changes. norn reads what fu already serves.
- **fit**: not adopted. Bond CMAs use the yield-and-roll-down approximation
  instead.
- **dismal**: belongs to the macro effort.

**Issues** (filed at G1, 2026-12-06), one GitHub milestone per roadmap milestone, labels
`op-forecasts` and `milestone:VM-xx`, `owner:operator` for host actions:

| Repository | Issues | Milestones |
|---|---|---|
| fafnir | #354–#377 (Phase A), #378 (a finding for the factor platform, information only) | VP1, VM-A2, A3, A7, A8, A9, A10, A11, A12, A14 |
| norn | norn#1–norn#45 | VM-A1, A4, A5, A6, A8, A11, A12, A14 |
| arima-garch | #162–#171 | VM-A0 |
| alpha-tango | #15–#18 | VM-A13 |

Phase B's and Phase C's issues are filed at GB and when the macro effort serves its
inputs; the dorq issues D1–D5 by fafnir A10.2.

## Dependencies

```
G1 ─┬─► VM-A1 ─────────────────┐
    ├─► VM-A2 ──────────────┐  │
    ├─► VM-A3 ───────────┐  │  │
    └─► VM-A0 (arima-garch) ─┼──┼──┼──► (VM-A4's cross-check; G2)
                         ▼  │  ▼
                       VM-A4 ──► VM-A5 ──┐
                         └────► VM-A6 ◄──┘ (contract from VM-A2)
                                  │
                          VM-A7 ◄─┘ ──► VM-A9 ──┐
                            │   └────► VM-A10 ──┤
                            └──► VM-A8 ─────────┤
                                                ▼
            VP1 ───────────────────────► VM-A11 (G2, G3, G4, G5) ──► VM-A12 ──► VM-A14 (G6)
                                         VM-A8, VM-A9 ──► VM-A13 ──────────────┘

fu M9 loaded ──► VM-B0 ──► VM-B1 ──► VM-B2 ──► VM-B5 ──► VM-B6
                   ├────► VM-B3 ───────────────────────────┘
                   └────► VM-B4 ──────────────► VM-B5
macro effort ──► VM-C1, VM-C2, VM-C3
```

- **In parallel from G1:** VM-A0, VM-A1, VM-A2 and VM-A3. VM-A4 can start on
  fixture panels before VM-A3 lands, but its exit needs the real read.
- **The longest path:** VM-A1 → VM-A4 → VM-A5 → VM-A6 → VM-A7 → VM-A8 → VM-A11.

## Gates

Work stops at each until the owner approves.

| Gate | Before | What is reviewed |
|---|---|---|
| G0 ✅ 2026-12-06 | any planning document | [the memo](forecast-open-questions.md) |
| G1 ✅ 2026-12-06 | any build, and creating the issues | this roadmap, the per-repository roadmaps, the ADRs, the sizing report, the test strategy, norn's methodology |
| G2 ✅ 2026-12-07 | any backfill | VM-A0's fixes merged and released; norn's two-layer cross-check passing on the committed fixture |
| **G3** Pilot review | the full backfill | 1–3 years of every Phase A family: accuracy against the benchmarks, DQ results (SQL and dorq), the fallback and pending counts, measured size and time against the sizing report |
| **G4** Independent audit | the full backfill | A reviewer who did not write the code (a separate agent session or a person) checks the walk-forward, point-in-time and scoring logic against the methodology |
| **G5** Production load | loading full history into production | explicit confirmation, after VP1's volumes are grown; also any DROP, TRUNCATE or unscoped DELETE or UPDATE at any time |
| **G6** Sign-off | handover | the full-history accuracy report; a run reproduced from its manifest; the traceability matrix with evidence in every row; measured disk, memory and runtime against the sizing report |
| GB | Phase B build | fu M9 in production; Phase B's ADRs accepted; the G3–G6 pattern repeated for Phase B's backfill |

## Operator actions

| Action | Needed by |
|---|---|
| Grow the backup volume to 160 GB, and the data volume to 160 GB | G5 (VM-A11's full load). The backup volume sooner if fu's M9 loads first |
| Keep the root disk above 3 GB free; move dorq's shadow directory if not ([fafnir#331](https://github.com/rtrimble13/fafnir/issues/331)) | ongoing |
| Create the `rtrimble13/norn` repository, private (or let the agent create it) and give the session access | VM-A1 |
| Apply each migration in production, with a logical dump first; upgrade the host after each release; restart `fafnir-api` | VM-A2, VM-A3, VM-A7, VM-A9 |
| Install norn (with `arch` pinned) on the host; `[forecast]` configuration | VM-A11 |
| Run the pilot, the full backfill and the promotions (`fafnir forecast promote`) | VM-A11 |
| Enable the `fafnir-forecasts` timer | VM-A12 |
| Review G3, G4, G5 and G6 | VM-A11, VM-A14 |

Production mutations (migrations, loads and promotions) are the operator's, each
tracked as an `owner:operator` issue that starts with a logical dump.

## Independence from the efforts in flight

| Effort | Rule here |
|---|---|
| dorq validation | No dorq code change. Five issues are filed at VM-A10. The forecast profile is config-only, writes to its own namespace that dorq-efficacy does not sample, and starts at the first production load |
| Factor platform | No refactor of `fafnir factor load`, the store, `duk factor` or fu. The forecast loader copies the pattern and imports only helpers already stable (checksum and manifest validation). Everything factor-derived is Phase B, behind fu M9 |
| Macro expansion | v1 uses only Treasury rates. Inflation, VIX and growth are Phase C, read by vintage through fafnir |
| Shared numbers | ADR and migration numbers are taken when each PR opens. 0037–0044 and 0059 are reserved by this plan (0056 was taken by VM-A3's `panel_bars`; 0057 and 0058 are the indicators effort's, merged first), and renumbered by rebase if another effort takes them first. Nothing merged is renumbered |
| The host | `fafnir-forecasts` runs after `fafnir-dq`, outside the factor unit's 10-minute budget. The backfill runs in chunks outside the nightly window, never at the same time as fu's M9 backfill (ADR 0043) |
| The backup volume | Sized across all four efforts in the [sizing report](forecast-platform-sizing.md) |

## Known limitations

Stated wherever the results are described.

- **Prices are not bitemporal.** A backfill sees data repaired after the fact.
  Live and backfilled forecasts are labelled, and accuracy is reported for each
  separately.
- **DQ flags before the DQ framework existed** cannot be reconstructed as of the
  origin. The backfill sees today's queue.
- **Risk-free vintages** are all `estimated` (ADR 0027).
- **Delisting returns** are fu's imputation, not observed. Targets that span a
  delisting are pending until fu's backfill is loaded. A fund that closes is
  assumed liquidated at NAV.
- **Fund attributes** from ADR 0030's snapshot are point in time only from 2026.
- **Sector aggregates** wait on ADR 0028's history.
- **Asset-class proxies** start between 2001 and 2007, and nothing is spliced.
  Classes without a proxy are absent, and every CMA table says so.
- **CMA inflation and real growth** are fixed assumptions until Phase C.
- **Long horizons** have few independent observations. They are reported as a
  track record over rolling vintages, without significance claims.
- **Ten-day VaR and ES** scale the one-day distribution by the cumulative
  variance, an approximation, and are backtested as such.
- **The reverse-optimization cross-check** uses stated reference weights. fafnir
  has no asset-class market capitalizations.
- **Mutual-fund NAV bars** have no range, so range-based estimators are refused
  for them.
- **arima-garch has no GJR.** The GJR implementation is checked by synthetic
  recovery and by closed forms, not by the cross-check.
- **History starts at the survivorship floor.** No forecast origin before
  2001-01-02.
- **HAR above 21 sessions.** HAR has no closed-form term structure. Horizons above
  21 sessions are served only where norn's methodology stores them at month-end;
  a derived read is refused.
- **Purging a prior model version deletes its live rows for good.** A backfill
  recreates only `backfilled` rows. `fafnir forecast purge` says so and needs
  `--yes`; it is an operator command (fafnir ADR 0038).
- **Superseded runs** stay readable by `--run` only while their files are
  retained (fafnir ADR 0040).
- **Store size** is re-derived in the [sizing report](forecast-platform-sizing.md)
  at 9.3–36.5 GB for the production and prior versions, above the memo's
  6.4–13.2 GB, because realized targets and per-row scores are stored. Both volumes
  at 160 GB still hold the upper end; VM-A11 measures the scores first.

## Names

The one list every document uses. A name changed later is changed here first.

| Kind | Names |
|---|---|
| Repository and package | `rtrimble13/norn`; Python package `norn`; CLI `norn` |
| fafnir schema and views | schema `forecast`; views `mart.v_forecast_*` |
| fafnir commands | `fafnir forecast registry sync\|load\|runs\|verify\|promote\|purge\|nightly\|status` |
| duk | `duk forecast models\|series\|runs\|realized\|vol\|var\|returns\|cma\|covariance\|accuracy\|diagnostics`; flags `--as-of`, `--horizon`, `--model`, `--level`, `--provenance live\|backfilled\|any`, `--run` |
| New bulk read | `panel_bars` (`duk panel bars`) |
| norn commands | `norn compute\|backfill\|score\|diagnose\|run reproduce\|series add\|series retire\|model new\|model publish\|registry export` |
| Configuration | `[forecast] store_dir = /mnt/fafnir-data/forecast`, `artifact_dir = /mnt/fafnir-data/forecast-artifacts`, `norn_state_dir = /mnt/fafnir-data/norn-state`, `norn_work_dir = /mnt/fafnir-data/norn-work`, `artifact_retention_days`; norn's checkout and virtual environment in `/mnt/fafnir-data/norn` |
| Contract | `doc/schemas/forecast-manifest.schema.json`, `doc/schemas/forecast-registry.schema.json`; `contract_version` 1, `registry_version` 1 |
| Units and files | `fafnir-forecasts.service` / `.timer`; `scripts/forecast_update.sh`; `forecast-nightly.json` |
| Skills | fafnir `.claude/skills/fafnir-forecasts/`; norn `add-series`, `retire-series`, `promote-model`; alpha-tango domain `risk-and-forecasting` |
| First model | `us_vol_v1` (volatility), `us_ret_v1` (security-return benchmarks), `us_cma_v1` (CMAs and covariance). Each is a separate model name with its own versions |
| Issue labels | `op-forecasts`, `milestone:VM-xx`, `owner:operator` |

## Requirements traceability

The evidence column is filled as milestones close. VM-A14 completes Phase A's
rows.

| ID | Delivered by | Evidence |
|---|---|---|
| RV1 | VM-A4, VM-A5; VM-B1–B3, VM-B5; VM-C1–C3 | — |
| RV2 | VM-A3, VM-A4 (walk-forward, the leakage test), fafnir ADR 0040 | — |
| RV3 | VM-A8, VM-A7 (stored); VM-A11 (the accuracy report) | — |
| RV4 | VM-A2, VM-A6, VM-A7; the reproduction at G6 | — |
| RV5 | VM-A3 (inputs), VM-A9 (outputs) | — |
| RV6 | VM-A8 | — |
| RV7 | VM-A2 (registry), VM-A6 (lifecycle commands), VM-A12 (skills); exercised end to end on a real series before G6 | — |
| RV8 | every milestone; VM-A14 | — |
| RV9 | VM-A1, VM-A6, VM-A12 | — |
| RV10 | the [test strategy](forecast-platform-test-strategy.md); VM-A0, A3–A9 | — |
| RV11 | this planning set; the issues created at G1 | this document and those it links |
| RV12 | VM-A12, VM-A13 | — |
| RV13 | VM-A5, VM-A9, VM-A13; portable ADR 0063 | — |
| RV14 | this section; [Independence](#independence-from-the-efforts-in-flight) | — |
| RV15 | VM-A10; fafnir ADR 0042 | — |
| RV16 | the [sizing report](forecast-platform-sizing.md); VP1; G6's measurements | — |
| RV17 | every migration additive (checked at each PR: no existing object altered); VM-A2, VM-A3, VM-B4 | — |

## Definition of done

For Phase A. Phases B and C repeat it for what they add.

- Every decision is an *Accepted* ADR, and every roadmap is current.
- The schema, store, loader and nightly unit are live in production.
- The full history from 2001 is loaded, with live forecasts accumulating,
  labelled `live`.
- `duk forecast` serves estimates, forecasts, accuracy and diagnostics over the
  CLI, Python, the HTTP API and MCP. The reads are documented with examples.
- Accuracy is scored nightly against the benchmarks. The owner has signed off
  the full-history accuracy report.
- An agent has added and retired a real series end to end, using the skills.
- The four alpha-tango skills are released, and an agent has used them on real
  data.
- The leakage, reproduction and golden tests pass.
- The data dictionary matches the deployed schema, and the traceability matrix
  has evidence in every row.
- Measured disk, memory and runtime are reported against the sizing report.
