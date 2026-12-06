# Operation Fafnir — Forecasts: open questions (Phase 1 memo)

- Status: **Complete. Gate G0 passed 2026-12-06** (approved by the owner). The
  planning set built from these decisions is the
  [master roadmap](operation-fafnir-forecasts-master-roadmap.md) and the documents
  it links.
- Started: 2026-12-05. Branch `claude/sweet-keller-p1hpf0`.
- Each question: the decision, the evidence, the options, a recommendation, and
  **the owner's decision with its date**. Spike results are recorded here; spike
  code is throwaway and is never merged.

## Contents

- [Phase 0: discovery note](#phase-0-discovery-note)
- [Spikes](#spikes)
- [Q12 — Security level on the factor model? (added 2026-12-06)](#q12--security-level-on-the-factor-model-added-2026-12-06)
- [Q13 — ETFs through their holdings? (added 2026-12-06)](#q13--etfs-through-their-holdings-added-2026-12-06)
- [Q1 — Engine: is arima-garch the right tool?](#q1--engine-is-arima-garch-the-right-tool)
- [Q2 — The catalog of estimates and forecasts](#q2--the-catalog-of-estimates-and-forecasts)
- [Q6 — Coverage, levels and history](#q6--coverage-levels-and-history)
- [Q3 — Loading](#q3--how-outputs-are-loaded-into-fafnir-asked-in-batch-3)
- [Q8 — Cadence](#q8--cadence-asked-in-batch-3)
- [Q10 — Names](#q10--names-asked-in-batch-3)
- [Q4 — Diagnostics and DQ](#q4--diagnostics-and-data-quality-asked-in-batch-4)
- [Q4b — dorq primary](#q4b--making-dorq-primary-workable-follow-up-to-q4-asked-in-batch-5)
- [Q9 — Dependencies](#q9--dependencies-on-the-in-flight-efforts-asked-in-batch-4)
- [Q1 — reconfirmation](#q1--reconfirmation-asked-in-batch-6)
- [Q5 — Capacity](#q5--capacity-asked-once-s4-and-the-operators-measurements-are-in)
- [Q11 — Delisting returns (added in Phase 0)](#q11--delisting-returns-added-in-phase-0)
- [Q11b — Phase A scoring before M9](#q11b--phase-a-scoring-before-m9-follow-up-to-q11-asked-in-batch-3)
- [Q7 — Covariance and correlation](#q7--covariance-and-correlation-asked-in-batch-2)
- [Decisions log](#decisions-log)

---

## Phase 0: discovery note

Checked on 2026-12-05 against `main` of every repository (fafnir 3.22.4 at
`77f6b5e`). The live API reports **3.22.1**, so the host is three patch releases
behind `main`.

**Confirmed.** The layers (landing, core, mart, ref, ops, meta, plus `factor`
from migration 0049), with `mart` as the read seam (ADR 0009). Unadjusted prices
with adjustment on read (ADR 0001/0004/0015). The 1998 survivorship floor (ADR
0016). Bitemporal SF1 (ADR 0018/0019). SFP funds. The factor pattern: panel reads
with lineage (ADR 0025), run artifacts (0026), Postgres plus Parquet (0024), and
`fafnir-factors` after `fafnir-daily` and before `fafnir-dq`, with `MemoryMax=2G`,
a 1 h timeout and a 10-minute budget (0029). ADR 0022 releases. Next free numbers:
**ADR 0031**, **migration 0056**. `mart.fn_risk_free` is loaded on the host:
7,024 sessions from 1999-01-04 to 2026-12-04, every row with `vintage_source =
estimated`. This was read over the API.

**Corrected.**
- The host rescale (P1) is **done**: ADR 0029 records it, and dorq-efficacy calls
  2026-12-03 "the first ordinary night on the 8 GB host". The sizing report and
  both roadmaps still say otherwise, and the vCPU count is not recorded.
- `factor-platform-roadmap.md`'s status table still lists most milestones as "not
  started", while their sections say built (M0a–M10's fafnir side). **M9
  (backfill) and M12 (handover) are open**, and fu's M9 is "not started".
- fafnir has **no CHANGELOG**: releases are GitHub releases.
- fu is **0.8.1**, not 0.8.0.
- ADR 0028's point-in-time SIC is "**not yet loaded or reviewed**". ADR 0030's
  attributes are point in time only from now on; look-ahead is accepted for v1.
- `panel_prices` has **no open, high or low**: only raw and adjusted close.
  Adjusted OHLC exists per security in `mart.v_daily_price_adjusted` (`duk ph
  --adj`).
- **fafnir has no delisting return.** Only fu imputes one, and it reaches fafnir
  only as `return_imputed` in fu's loaded specific panel (see Q11).
- The only macro data is Treasury rates. `core.economic_series` is CHECK-limited
  to two Treasury quote conventions, so CPI or VIX needs a migration (the macro
  effort's).
- dorq is 0.18.0, still in M7: its strict precision was 0.378 against a 0.85 bar,
  and recall is not met. It reads no Parquet. Its stale-value checks (DQ5xx)
  **apply only to OHLCV**, not to point series.
- alpha-tango has no "golden fixture". It has synthetic JSON fixtures plus manual
  "golden cases".
- portable `po`'s "supplied" expected returns have no format yet, and the `po`
  stub's help text still cites portopt, which contradicts its ADR 0061.

**arima-garch (v1.3.0, `493d6c9`).** All seven review defects are **closed**, and
each fix was checked in the code:

| # | Fixed by | Note |
|---|---|---|
| 128 | #148 | |
| 129 | #147 | |
| 130 | #146 | |
| 131 | #145 | |
| 134 | #150 | |
| 135 | #149 | |
| 140 | #156, #159 | MA invertibility is reported, not enforced |

No issues are open. Phase 0 found **unfiled defects on this project's path**:
- **The CLI always exits 0.** CLI11 discards the callbacks' return value, and
  `main` returns 0 (`src/cli/main.cpp:41,180`).
- **Fits are not reproducible.** `Engine::fit` sets the optimizer seed to 0, which
  means `std::random_device` (`src/api/Engine.cpp:44`, `Optimizer.cpp:294`).
- **ARIMA(0,0,0) has no mean term.**
- **Student-t degrees of freedom are fixed by the user, not estimated**, and are
  left out of AIC/BIC.
- **The model JSON omits the distribution**, so a simulation from a saved model is
  Normal.
- **A failed save or write is only a warning.**

**Blockers.**
1. Survivorship-free scoring needs a delisting return that only fu produces (Q11).
2. Sector and peer aggregates need point-in-time SIC, which is not loaded (ADR
   0028).
3. Range-based estimators need a new, additive bulk OHLC read.
4. arima-garch, as it stands, cannot be a production engine: exit codes,
   determinism, the missing mean and fixed df.

None of these blocks Phase 1.

## Spikes

**Owner's decision (2026-12-06):** the spikes run in the cloud container, reading
through fafnir's API. The operator only re-measures the host. S1/S2 and S3 started
2026-12-06. S4 waits on Q3(f) and Q8.

Throwaway, read-only, in a scratch directory, never merged. Real data is read
only through fafnir's served reads (the HTTP API, a `mart`-only role, at most
250,000 rows a request), and results stay in scratch. Nothing touches the
production host without the operator.

| Spike | For | What | Needs from the operator |
|---|---|---|---|
| S1 timing | Q1(d), Q5 | Fit time per series at 1,250 and 2,500 observations for GARCH(1,1)-t and GJR(1,1)-t, in arima-garch (built here) and in Python `arch`; 4 cores here, extrapolated to the host | The host's vCPU count and a light CPU benchmark run there, to scale the result |
| S2 cross-check | Q1(e) | arima-garch against `arch` on simulated series and on about 50 real securities: parameters, log-likelihood, 1–252-step variance, within stated tolerances | Nothing |
| S3 dorq | Q4 | The current dorq binary, built here unchanged, over volatility-forecast series exported as log point series, with injected faults (×100, stale run, gaps, zero or negative, spike) | Nothing |
| S4 size pilot | Q3(f), Q5 | Lean and full designs written to Parquet for about 500 securities over one real year, read through the API; bytes per security-date extrapolated | Re-measure the host: `df -h` on the three volumes, database size, `nproc`, `free -g`. Optionally, the same pilot over a DSN for the full universe |

## Q12 — Security level on the factor model? (added 2026-12-06)

The owner raised this question after batch 1 was drafted. Batch 1 is re-asked in
its light. It is asked first, because Q1, Q2, Q6 and Q9, and the independence rule
of the prompt's §3, depend on it.

**Decision.** Should security-level volatility and expected-return forecasts be
built on fu's factor model (projected through exposures), on per-security models,
or on both?

**For the factor model.**
- **One risk model.** `po` and `risky` take their security covariance from fu
  (portable ADR 0058). A volatility from separate univariate models would disagree
  with the variances in that matrix, so a portfolio would have two risks.
- **Pooling.** About 45 factor series plus exposures replace 5,300 noisy
  estimates, and short histories borrow from the cross-section. fu already falls
  back to a structural specific risk.
- **Expected returns.** A per-security historical mean is close to useless: a
  stock with 30% volatility and ten years of data has a standard error on its mean
  of about 9.5% a year. Exposures × factor premia estimate a few dozen premia from
  the whole cross-section.
- **Cost.** GARCH-family models on about 45 factor series, not about 1.6 M
  per-security fits per model. Security figures derive on read from exposures,
  F(h) and s²(h).
- **No duplicate.** The prompt already gives security-level covariance to fu.

**Against, or what it does not solve.**
- **Specific risk is most of a single name's variance.** A factor projection of
  one stock is therefore mostly fu's specific-risk model. That model is an EWMA
  with an 84-session half-life, at a one-day horizon, and it is slow to react to
  events. The per-security volatility model does not go away: it moves onto the
  specific returns.
- **fu's risk model is a first version.** It forecasts one session ahead only. It
  has no Newey–West, eigenfactor or volatility-regime adjustment, and no
  horizon-dependent bias statistic (fu methodology §9).
- **Coverage.** fu covers primary share classes with statements. Funds and ETFs
  are excluded (methodology §3); see Q13.
- **Timing.** fu's backfill (M9) has not started, so fafnir holds no factor
  history to project. A factor-based security level waits on M9, which reverses
  RV14 for that part of the project.
- **Factor premia are the hard part.** Naive premia (historical means) reduce
  largely to β × ERP plus an industry mean, close to the CAPM benchmark. Style
  premia are noisy and have decayed after publication. Factor-implied returns
  still have to beat their benchmark out of sample.

**Evidence still missing.** The decisive comparison scores, at 1, 21 and 63
sessions on the same securities:
- x′F(h)x + s²(h);
- per-security GARCH and HAR;
- EWMA.

It needs fu's pilot year from M9. Until then, this rests on the models'
documented behaviour, not on a measurement here.

**Options.**

| | Option |
|---|---|
| **1** | **Phased (recommended).** **Phase A**, independent of the factor platform: realized estimates; volatility for aggregates, asset classes and ETFs; per-security univariate volatility, as the benchmark and as the only route for securities fu does not cover; the security-return benchmarks (shrunk mean, CAPM-implied), so their track records exist before anything is compared with them; the CMAs; and the whole store, loader, scoring and `duk` infrastructure. **Phase B**, after fu's M9 is loaded: the factor covariance's term structure F(h); specific-volatility models (GARCH, HAR or EWMA on fu's specific returns); the security variance composed as x′F(h)x + s²(h); factor-premia forecasts and factor-implied expected returns; and ETF look-through (Q13). Phase A's scoring also gives fu's own risk forecasts the out-of-sample, multi-horizon accuracy record they lack |
| 2 | **Per-security, fully independent** (the prompt's original framing). Univariate models at the security level, with a factor-based security level only as an optional later milestone. Two security-level risk views would coexist |
| 3 | **Factor-only security level.** Phase A without any per-security models: aggregates, asset classes, CMAs and infrastructure only. The security level comes only from fu after M9, and ETFs only by look-through. Cheapest, but nothing to compare the factor projection with, and no forecasts for funds or for ETFs that are not US equity |

**Recommendation: 1.** It changes the prompt in two ways, each recorded as an ADR
at Phase 2. Security-level outputs from factor data move to Phase B, behind M9,
which is the prompt's own rule for such outputs. And the per-security univariate
models become benchmarks and fallbacks, not the security level's primary forecast.

**Owner's decision (2026-12-06): option 1, phased.** Phase A is independent of the factor platform. Phase B (the factor-based security level, factor-implied returns, and ETF look-through if Q13 agrees) waits on fu's M9 being loaded.

## Q13 — ETFs through their holdings? (added 2026-12-06)

**Decision.** Should an ETF's risk and return forecasts be built by looking
through to its holdings and projecting them on the factor model?

**Evidence.**
- **fafnir holds no fund holdings today.** The vendor assessment
  (`fafnir-vendor-assessment.md` §3.6 and item 12) recommends SEC **N-PORT**,
  which is free, over any vendor tier. fafnir already lands EDGAR headers
  (ADR 0030) and resolves CUSIP and ISIN to a `security_id`.
- **N-PORT's reach.**
  - It covers registered (1940 Act) funds only. It does not cover grantor trusts
    such as physical gold or commodity pools, nor ETNs.
  - Structured data starts in **2019**. Before that, N-Q filings are not machine
    readable.
  - Public holdings are about 60 days old when released. The exact cadence under
    the SEC's later N-PORT amendments is to be confirmed.
  - The knowledge date is the filing's acceptance date, so the holdings are point
    in time.
- **Weights.** Holdings can be carried forward as units that drift with prices
  between filings. This is the method portable's `.bmk` already uses (portable
  ADR 0050).
- **What look-through can cover.** Only **US-equity** ETFs: broad, sector, style
  and dividend funds, whose holdings sit in fu's coverage universe. It cannot cover
  international, fixed-income or commodity funds, nor leveraged, inverse or
  swap-based funds, whose holdings are derivatives.
- **The alternative is returns-based.** Exposures are estimated by regressing the
  ETF's returns on fu's factor returns over a trailing window. This works for any
  US-equity ETF with history, including before 2019, but with 45 factors it is
  noisy and needs constraints or shrinkage.

**The rule, either way.**
- Look-through is used only when the covered weight is at or above a stated
  threshold (for example 95%). Otherwise it is refused, and the ETF keeps its
  univariate forecast, flagged.
- The ETF's specific variance is w′Dw plus a stated residual for cash, fees and
  uncovered holdings.

**Options.**

| | Option |
|---|---|
| **1** | **Phase B, US-equity ETFs only (recommended).** Holdings-based from N-PORT (2019 on), with returns-based exposures as the cross-check and as the method before 2019. Every other ETF keeps univariate forecasts. N-PORT ingestion is a new fafnir source, landing → core by the vendor-loader pattern, in its own milestone and ADR |
| 2 | Returns-based only, no new source. Cheaper, and it has history from inception, but the exposures are less precise and lag style drift |
| 3 | No look-through. ETFs stay univariate. Simplest, with the inconsistency with fu's covariance stated |

**Recommendation: 1**, sequenced after Phase B's core. Asked in batch 2; it
depends on Q12.

**Owner's decision (2026-12-06): option 1.** N-PORT look-through for US-equity ETFs in Phase B, with returns-based exposures as the cross-check and the pre-2019 method. N-PORT ingestion is a new fafnir source with its own milestone and ADR.

## Q1 — Engine: is arima-garch the right tool?

**Decision.** Which software estimates and forecasts the GARCH family, and where
the rest of the engine lives.

**Evidence (Phase 0; S1 and S2 to confirm).** arima-garch has plain GARCH(p,q)
only, with Normal or Student-t errors. It lacks the following:
- GJR and EGARCH;
- skewed-t and GED;
- variance targeting;
- df estimation;
- a mean term at ARIMA(0,0,0);
- standard errors or a Hessian;
- quantile and VaR output;
- warm starts;
- a batch mode or bindings;
- a filter-only CLI path;
- deterministic fits;
- working exit codes.

Its optimizer is Nelder–Mead with a penalty for stationarity, and `ag fit` always
runs a bootstrap diagnostic (3 × 1,000 replications under t). On the other side,
Python's `arch` (Sheppard) has GARCH, GJR (`o=1`), EGARCH, Student-t, Hansen
skewed-t, GED, standard errors, analytic multi-step forecasts, fixed-parameter
filtering and starting values. It is the most widely used reference
implementation. Whether its variance-targeting support suits us is to be confirmed
in S2. The rest of the engine (realized estimators, EWMA, HAR, returns, CMAs,
scoring, artifacts) is Python on fu's pattern under every option except A.

**Options.**

| | Option | Cost and risk |
|---|---|---|
| A | arima-garch alone | Everything above, plus all of the non-GARCH work, in C++. Rejected |
| B | Python engine; arima-garch as the GARCH engine, fixed and extended; `arch` as the test oracle | About 10 arima-garch changes on the critical path before G2. A subprocess per series, or new bindings, for about 1.6 M fits per model. Two implementations of every model to keep in step |
| C | Extend fu | Breaks fu's scope and invariants (a factor model). Rejected |
| **D′** | **Python engine; `arch` as the GARCH engine; arima-garch as the independent cross-check in CI** (a reversed oracle) | One third-party dependency, pinned. arima-garch needs only the fixes that make it a trustworthy reference (determinism, exit codes, mean term, df estimation), and they are off the critical path. It keeps a clear role and gets an ADR log and roadmap |

**Under Q12 option 1**, per-security GARCH on total returns becomes a benchmark
and fallback. GARCH-family models also run on about 45 factor series and on
specific returns in Phase B. The compute pressure drops, so the choice turns more
on correctness and maintenance than on speed. That favours D′ further.

**Recommendation: D′, confirmed by S1 and S2.** Revert to B only if S2 shows
`arch` is materially wrong somewhere arima-garch is right, or if S1 shows `arch`
cannot fit the backfill into a reasonable window on the host. The prompt's
hypothesis was B, with an oracle "unless the spike shows arima-garch cannot be
brought to standard at a reasonable cost". Phase 0 already shows the gap is large,
and that the oracle is the more complete tool.

**Owner's decision (2026-12-06): D′.** A Python engine on fu's pattern, `arch` for the GARCH family, and arima-garch as the independent cross-check in CI. Conditional on S1 and S2: if either finds what the recommendation names as a reason to revert, Q1 is reopened, not silently changed.

## Q2 — The catalog of estimates and forecasts

**Decision.** The families, horizons, levels, cadence and promotion benchmark for
v1.

**Evidence.**
- fafnir supports these today, through the bulk reads:
  - close-to-close total returns, with splits, dividends and spin-offs;
  - the risk-free rate per session;
  - point-in-time market capitalization;
  - bitemporal SF1, for CMA building blocks at the aggregate level;
  - the Treasury curve, DGS1MO through DGS30.
- Range-based estimators (Parkinson, Garman–Klass, Rogers–Satchell, Yang–Zhang)
  and HAR on range-based realized variance need adjusted OHLC in a **new bulk
  read**. That read is additive, in fafnir.
- fu already stores beta and residual volatility, as style descriptors, and a
  daily specific risk. Do not duplicate them.
- `po` wants μ and σ, through "supplied". Backtests want point-in-time panels.
  CMAs want 5–10-year asset-class figures.
- Inflation expectations, VIX and factor premia wait on the other efforts (Q9).

**Options.**
1. **The v1 catalog, trimmed (recommended):**
   - **Realized estimates**, stored, as of t:
     - trailing total and excess returns over 1, 3, 6, 12, 36 and 60 months;
     - close-to-close volatility over 21, 63 and 252 sessions;
     - EWMA volatility (λ = 0.94);
     - Yang–Zhang and Parkinson volatility, over 21 and 63 sessions;
     - downside semideviation.
   - **Volatility forecasts**, security and aggregate:
     - EWMA as the benchmark;
     - GARCH(1,1)-t and GJR(1,1)-skew-t;
     - HAR-RV.

     Stored as next-day variance plus parameters, with 1–252 sessions derived
     (Q3(f)). Above 63 sessions, blended toward a peer-shrunk long-run variance
     by a fixed rule. VaR/ES at 95% and 99%, for 1 and 10 days, from the fitted
     distribution.
   - **Security return forecasts**, 21, 63, 126 and 252 sessions, month-end:
     - the shrunk historical mean (James–Stein toward the peer mean) as the
       benchmark;
     - CAPM-implied, rf + shrunk β × ERP.

     Each is stored with its predictive standard deviation. No 1- or 5-day
     return "signal": zero excess return is the stated forecast.
   - **Long horizon, 3, 5 and 10 years.** Aggregate and asset-class volatility
     and CMAs, month-end. The CMAs are:
     - equity by building blocks, with a stated inflation stand-in until the
       macro effort lands;
     - Treasuries by starting yield plus roll-down;
     - cash;
     - a reverse-optimization cross-check;
     - bands around each.
   - **Asset-class covariance** for the CMAs (Q7).
   - **Later:**
     - EGARCH;
     - combinations;
     - filtered historical simulation;
     - Nyblom;
     - factor-implied returns (Q9).
2. **The prompt's full catalog in v1.** That includes combinations, EGARCH, FHS,
   1- and 5-day return forecasts, and security-level 3–10-year volatility. It
   costs more storage, compute and scoring for little added value.
3. **Volatility only in v1.** Realized estimates and volatility forecasts, with
   returns and CMAs in a v2. This is the smallest and fastest to the first useful
   output, but `po` and the CMAs wait.

**Under Q12 option 1**, catalog 1 is split by phase.
- **Phase A:**
  - realized estimates;
  - volatility forecasts at aggregate, asset-class and ETF level, and
    per-security univariate volatility as the benchmark and fallback;
  - the security-return benchmarks (shrunk mean, CAPM-implied);
  - the CMAs and asset-class covariance;
  - scoring of fu's own one-day risk forecasts once its runs are loaded.
- **Phase B:**
  - F(h) and specific-volatility models;
  - the composed security variance, which becomes the primary security-level
    volatility;
  - factor-premia forecasts and factor-implied expected returns, the primary
    security-level return forecast, scored against Phase A's benchmarks;
  - ETF look-through (Q13).

**Recommendation: 1.** Horizons are 1, 5, 21, 63, 126 and 252 sessions, and 3, 5
and 10 years. Each family names its benchmark, and a model is promoted only if it
beats that benchmark out of sample.

**Owner's decision (2026-12-06): catalog 1, trimmed and phased** as restated under Q12.

## Q6 — Coverage, levels and history

**Decision.** The securities, aggregates and asset classes covered, and the date
from which forecasts start.

**Evidence.**
- The coverage universe is about 5,300 securities a day, with delisted securities
  kept from 1998.
- Panel reads and fu start on 1999-01-04, and rates are loaded from that day.
- PIT SIC is not loaded (ADR 0028), so sector and industry aggregates, and peer
  shrinkage, would use today's classification until it is. Size buckets can use
  PIT market capitalization now.
- Asset-class proxies:
  - US equity: the market aggregate, from 1999;
  - Treasuries: the curve, from 1999;
  - cash: DTB3;
  - international, credit, TIPS, REITs and commodities: SFP ETFs with inception
    dates mostly in 2001–2007, to be measured.

  Before their ETFs list, those classes have no proxy. Nothing is spliced.

**Options.**
1. **Recommended:**
   - **Securities.** Common stock, ETFs and funds in fafnir's coverage universe
     while they trade. A security needs 252 sessions of history for the
     estimates, and 504 for a GARCH fit; EWMA and HAR start at 63.
   - **Aggregates.** The cap-weighted market, five PIT size buckets, and SIC
     sectors. The sectors are gated on ADR 0028's load, with today's
     classification refused, not used.
   - **CMA asset classes.**
     - US equity and US Treasuries, at three duration buckets, plus cash, from
       2001.
     - International developed, emerging, investment-grade credit, high yield,
       TIPS, REITs and commodities, each from its proxy's inception plus warm-up.
     - The gaps are stated in every CMA table.
   - **History.** Realized estimates from 1999. Forecast origins from
     **2001-01-02**, which gives two years of warm-up.
2. **The same coverage, but sector aggregates on today's SIC now**, flagged as
   look-ahead. This is faster, but it is a known look-ahead in a backtest panel.
3. **Narrower:** the ESTU only, without ETFs, and US asset classes only for CMAs.
   This is cheaper, but `po` loses ETF coverage and the CMAs lose most classes.

**Under Q12 option 1**, Phase B's factor-based security level covers fu's
coverage universe from fu's first risk forecast. That is 252 complete sessions
after 1999-01-04, so about 2000, later for a style absent early. Phase A's
univariate coverage is as above.

**Recommendation: 1.**

**Owner's decision (2026-12-06): option 1.** Broad coverage. Sector aggregates are gated on ADR 0028's load, and today's classification is refused. Realized estimates from 1999; forecast origins from 2001-01-02.

## Q3 — How outputs are loaded into fafnir (asked in batch 3)

**Decision.** The schema, the store, the loader, the artifact contract, the
registry, and what is stored rather than derived on read.

**Evidence.**
- The factor platform's path is built:
  - `src/fafnir/factor/`: `artifact.py`, `store.py`, `checks.py`, `registry.py`
    and `nightly.py`;
  - migration 0049's `factor` schema, written by `fafnir_ingest` and read by
    `fafnir_ops`;
  - `mart.v_factor_*` views;
  - the store under `/mnt/fafnir-data/factor`, partitioned by year, zstd, and
    registered in `factor.partition`;
  - retention by ADR 0026 §7;
  - an rsync copy to the backup volume.
- It is still in flight: M9 has not run. The prompt forbids refactoring what M9
  depends on.
- fu vendors fafnir's contract byte for byte (fu invariant 10). That is the model
  for the engine's copy.
- Under Q12, Phase B adds outputs keyed to an fu model version: F(h), composed
  security variance and look-through exposures. The registry must record that
  dependency.

**Options, as one set.**

| | Option |
|---|---|
| **1** | **Recommended.** (a) a new schema `forecast` (the name confirmed in Q10), with the same role split as `factor`, and `mart.v_forecast_*` views as the read seam. (b) A sibling area `/mnt/fafnir-data/forecast`, with its own partition registry, under the same retention rule: production plus one prior version. (c) A sibling `fafnir forecast load\|runs\|verify\|promote\|purge` that copies the factor loader's pattern and imports only helpers that M9 does not change, such as checksum and manifest validation, if they are already stable. Generalizing the two loaders is a later item, after M12. (d) Its own manifest and registry JSON schemas in fafnir, with their own `contract_version`, vendored by the engine. (e) **"Series" means a definition, not an instrument.** A series is a target × model × horizon set × level row in the registry. Instruments enter and leave by the coverage rule (Q6), never by registration. Adding or retiring a series is a registry change plus a lifecycle command. Retiring stops production and keeps history. Purging is a separate operator act. A Phase B series names the fu model version it reads. (f) **Store state, derive horizons.** For the GARCH family and EWMA, store the next-session variance and the parameters, and derive every horizon's variance and quantiles on read in `duk` from closed forms. Store horizons only where there is no closed form: HAR at 5 and 21 sessions, shrunk long-run blends, return forecasts and CMAs. S4 measures the bytes and confirms the layout |
| 2 | The same, but extend the `factor` schema and generalize its loader now. Less code, but it touches code M9 depends on, and the prompt forbids that |
| 3 | The same as 1, but store every horizon. Simpler reads, several times the storage (Q5), and no derive-on-read |

**Owner's decision (2026-12-06): option 1.** A `forecast` schema with `mart.v_forecast_*` views; a sibling store area and loader; its own contract; a series is a registry definition; store state and derive horizons on read, with the layout confirmed by S4.

## Q8 — Cadence (asked in batch 3)

**Decision.** How often forecasts are produced and refitted, and over what window.

**Evidence.**
- Under Q3(f), a derived horizon costs nothing to store. Daily origins for
  GARCH-family horizons up to 252 sessions are as cheap as daily next-session
  variance.
- Month-end origins cut stored-horizon storage about 21-fold.
- GARCH parameters are stable month to month. A daily filter with fixed
  parameters is cheap, and S1 times it.
- The nightly window is shared: `fafnir-factors` runs from 22:50 against a
  10-minute budget, and `fafnir-dq` from 23:00.
- Expanding windows let old regimes dominate. Very short windows make GARCH
  persistence estimates unstable.

**Options.**

| | Option |
|---|---|
| **1** | **Recommended.** **Daily origins:** realized estimates, and volatility forecasts of every derived horizon up to 252 sessions (the stored state is daily). **Month-end origins:** stored-horizon methods at 63 sessions and over, security-return forecasts, long-horizon (3–10-year) figures, CMAs and asset-class covariance. **Refits:** month-end, on a rolling window of up to 2,520 sessions (10 years) with a minimum of 504; a daily filter with fixed parameters between refits; HAR re-estimated at month-end on the same window. **Scoring:** nightly as horizons mature; accuracy aggregates by month. **Backfill:** the same schedule, replayed, labelled as backfilled |
| 2 | Everything daily. Largest storage and compute, and daily intermediate-horizon return forecasts that overlap heavily and add little |
| 3 | Everything month-end, including short-horizon volatility. Smallest, but no daily volatility for `risky` or for backtests that rebalance more often |

**Owner's decision (2026-12-06): option 1.** Daily volatility and realized estimates; month-end for the rest; monthly refits on a rolling window of up to 2,520 sessions (minimum 504) with a daily fixed-parameter filter; nightly scoring.

## Q10 — Names (asked in batch 3)

**Decision.** The engine repository's name, the schema, the `duk` command group and
the project's ID prefixes.

**Evidence.**
- The ecosystem's names are short: `fu`, `po`, `pt`, `duk`, `fit`.
- fafnir is from Norse myth. The Norns are the figures who know what is to come.
- `duk`'s newer groups are full words (`factor`, `panel`); its older ones are two
  letters (`ph`, `yc`, `mc`).
- The factor platform uses R1–R16 for requirements and M0–M12 for milestones.

**Options.**

| | Option |
|---|---|
| **1** | **Recommended.** Engine repository `norn`; schema `forecast`; `duk forecast`, beside `duk factor`; requirements **RV1–RV17** (and RV18+ as added); milestones **VM-A1…** for Phase A and **VM-B1…** for Phase B; operator items **VP1…** |
| 2 | Engine repository `fc`; schema `fc`; `duk fc`; RV and VM numbered flat |
| 3 | The owner's own names (answer "Other") |

**Owner's decision (2026-12-06): option 1.** Engine repository `norn`; schema `forecast`; `duk forecast`; RV-nn requirements, VM-A/VM-B milestones, VP operator items. Creating the `norn` repository is a Phase 3 act, after G1.

## Q4 — Diagnostics and data quality (asked in batch 4)

**Decision.** For each of the prompt's three jobs: what checks are built, and where.

**S3 result (2026-12-06).**
- **Setup.** dorq 0.18.0-dev at `fc8e382`, built out of tree, unchanged. It ran
  over EWMA(0.94) volatility-forecast series for 20 large caps, 2015–2024, about
  49.5k values and 197 series-years. Each fault type was injected into its own
  copy.
- **Value-level faults: caught.** Every ×100 value or era, zero or negative value,
  and ×5 one-day spike was caught at error severity. That held with defaults and
  with a config-only point-series profile (log transform, positivity, bounds
  0.01–3.0, daily XNYS).
- **No false positives at warn or above** on the clean series. At info there were
  about 2.9 per series-year, mostly DQ209 "probably a real move".
- **Missed.**
  - **Stale runs** (10 repeated sessions): 0 of 6. DQ501 applies to OHLCV only.
    Wrapping the values as fake bars caught them, but raised 33 false positives.
  - **A single missing session**: info only (p ≈ 0.31). It reached error only by
    bending the coverage priors.
  - **One ×100 era of five** ended on a real volatility jump. dorq proposed
    rescaling the clean side.
- **dorq's real edge** is telling a reverting spike from a real jump. The clean
  data held real ×4.2 and ×2.5 one-day moves, so a fixed ratio threshold cannot
  separate them. For EWMA series, one deterministic SQL rule does the same:
  day-over-day ratio ≥ √λ. For GARCH or range-based series it does not.
- **Issues for dorq,** filed after G1, never patched here:
  1. stale runs for point series;
  2. a "complete" coverage mode for computed series;
  3. the plausibility term should decide which side of an unpaired DQ202 era to
     rescale;
  4. `--isolated` silently ignores `--config`;
  5. one DQ108 finding per run of out-of-bounds values.

**Job 1, input DQ.** fafnir keeps flags with `detected_at` and `resolved_at`, so
"open at the origin" can be read for **live** runs. For the backfill there is no
flag state before the DQ framework existed: it sees today's repaired data, and
that is stated as a known limitation (invariant 7).

**Options.**

*Job 1: an open error-level flag on a bar inside the fit window or at the origin.*
- 1. **Recommended:** **produce and flag.** The forecast row carries an
  `input_dq` flag and the flag's ids in lineage. It is never silently excluded.
  Scoring reports flagged and unflagged rows separately.
- 2. Exclude the security at that origin, counted.
- 3. Proceed, with no flag.

*Job 2: output DQ.*
- 1. **Recommended:** **SQL checks are primary**, in fafnir's check framework
  (ADR 0029's precedent). They are:
  - values are finite;
  - variances are greater than zero;
  - bounds;
  - coverage counted against the universe and the XNYS calendar;
  - runs of three or more repeated values;
  - the EWMA √λ floor;
  - term-structure consistency;
  - asset-class covariance is positive semi-definite;
  - manifests agree with the rows.

  **dorq runs in shadow** with the config-only profile, on daily volatility
  series, for its spike-versus-jump judgement. It starts only after dorq's own
  bars cutover decision (dorq-efficacy), so it takes nothing from that
  validation. The five issues are filed after G1.
- 2. SQL only. File the issues and revisit dorq after its cutover.
- 3. dorq primary for per-series anomalies. This needs issues 1 and 2 built in
  dorq first, which this project may not do.

*Job 3: forecast evaluation and model fit.*
- 1. **Recommended:** in norn's diagnostics module, in two layers, as fu ADR 0008
  does:
  - a generic forecast-evaluation layer that imports nothing else from norn;
  - a model-specific layer.

  The catalog is §7.5–7.6, with HAC errors with at least h−1 lags in every test.
  Results are loaded into fafnir as aggregates, computed nightly. Thresholds live
  in a diagnostics configuration outside the model hash, as fu does, and alert
  through the morning report.
- 2. The same, but computed in fafnir (SQL and Python) rather than in the engine.

**Owner's decision (2026-12-06):**
- **Job 1: option 1**, produce and flag.
- **Job 2: option 3, dorq primary** for per-series anomalies, against the memo's
  recommendation.
- **Job 3: option 1**, in norn, in two layers.

Job 2's choice raises Q4b.

## Q4b — Making dorq primary workable (follow-up to Q4, asked in batch 5)

**What "dorq primary" cannot cover.**
- (i) **The set-based invariants.** Covariance positive semi-definite, manifest
  agreeing with the rows, coverage counted against the universe, and
  term-structure consistency across columns. These are not per-series anomalies,
  and dorq has no way to express them.
- (ii) **The two gaps S3 measured.** Stale runs on point series, and a single
  missing session. Closing them needs dorq code, which this project may not
  write. They would be dorq issues 1 and 2.
- (iii) **dorq is not yet validated.** It is 0.378 strict precision on bars
  against a 0.85 bar. If a dorq error could block a nightly promotion, a false
  positive would stall production.

**Options, interim cover.**
1. **Recommended.**
   - (i) stays in the loader's checks and fafnir's SQL framework, because dorq
     cannot do it.
   - For (ii), two narrow interim SQL checks, stale runs of three or more and
     sessions missing against the calendar. Each is tagged for retirement when
     dorq ships the matching issue.
   - dorq runs with the config-only profile from the first production load. Its
     findings go to a forecast-only flag namespace that dorq-efficacy's sampling
     does not draw, so its validation is untouched.
2. No interim checks. Accept the two gaps until dorq ships. Stale runs and
   single gaps would go undetected in the meantime.
3. Start dorq only after its bars cutover decision. SQL covers everything until
   then.

**Options, gating.**
1. **Recommended.** dorq findings flag rows and alert; they never block a
   promotion. Promotion is gated only by the loader's structural checks. This is
   revisited once dorq meets its own cutover bar.
2. An error-level dorq finding blocks the run's promotion.

**Owner's decision (2026-12-06):**
- **Cover: option 1.** Set-based checks in the loader and SQL. Two interim SQL
  checks (stale runs, missing sessions), tagged for retirement when dorq ships
  the features. dorq from the first production load, in a forecast-only flag
  namespace.
- **Gating: option 1.** dorq flags and alerts and never blocks a promotion;
  revisited at dorq's cutover.

## Q9 — Dependencies on the in-flight efforts (asked in batch 4)

**Already decided.**
- Every factor-platform dependency is in Phase B (Q12).
- N-PORT is a new fafnir source in Phase B (Q13).
- Delisting returns come from fu (Q11, Q11b).

**Still open:** the macro-dependent milestones.
- fafnir holds only Treasury rates. `core.economic_series` is CHECK-limited to
  two Treasury quote conventions, so CPI, breakevens or VIX arrive only by the
  macro effort's migration.
- Until then, the equity building-block CMA needs an inflation stand-in, and its
  real-growth term needs one too. Nothing in fafnir provides either point in
  time.

**Options.**
1. **Recommended:** a **Phase C**, waiting on the macro effort and read by
   vintage, with three milestones:
   - (i) breakeven inflation and survey expectations in the CMAs;
   - (ii) VIX as the benchmark and a HAR regressor for market volatility;
   - (iii) real-growth inputs.

   Until (i), the CMA uses a **fixed inflation assumption and real-growth
   assumption set in the model configuration**. Every CMA table states them as
   assumptions, not data, and a change to them is a new model version.
2. Phase C with (i) only. VIX and growth are dropped.
3. No macro milestones. The fixed assumptions stay.

**Owner's decision (2026-12-06): option 1.** Phase C waits on the macro effort, read by vintage: breakeven and survey inflation, VIX, and real growth. Until then the CMAs use fixed inflation and real-growth assumptions set in the model configuration, stated as assumptions in every table.

## Q5 — Capacity (asked once S4 and the operator's measurements are in)

- S4 started 2026-12-06.
**The host, re-measured by the operator on 2026-12-06:**

| Item | 2026-12-02 (sizing report) | 2026-12-06 |
|---|---|---|
| CPU | 2 vCPU | **4 vCPU** |
| Memory | 3.7 GiB, swapping | **7 GiB**; 3 used, 4 available; 1 GiB swap, unused |
| Database | 29 GB | 29 GB |
| Data volume `/mnt/fafnir-data` | 79 GB, 31 GB used | 79 GB, 31 GB used, 44 GB free (41%) |
| Backup volume `/var/backups/fafnir` | 79 GB, 47 GB used | 79 GB, 47 GB used, 29 GB free (63%) |
| Root disk | 38 GB, 28 GB used (79%) | 38 GB, **30 GB used, 5.9 GB free (84%)** |

- The rescale to 4 vCPU / 8 GB is confirmed.
- The data volume has not grown, which is consistent with fu's backfill (M9) not
  having been loaded. The factor platform's projection of +11–16 GB is still
  ahead of us.
- **The root disk grew 2 GB in four days and is at 84%.** That is not this
  project's, but it is a shared host risk. It goes to the operator as a separate
  item, never into the forecast store, which is on the data volume.
- **What is growing on the root disk** (operator, 2026-12-06):
  - `/var/lib/fafnir/dorq-shadow/statements`, 9.2 GB. dorq's nightly
    whole-history statement shadow writes one JSONL file a night, and nothing
    retains or removes them. This is the likely growth.
  - `/var/lib/fafnir/landing/sharadar`, 5.4 GB.
  - `/home/claude`, 4.9 GB.
  - There is no stale PostgreSQL directory, and the journal is 29 MB.
  - The shadow files are the dorq efficacy study's evidence, and `fafnir dq
    compare` and `fafnir dq sample` do not read `.gz`. Deleting or compressing
    them is therefore the dorq effort's decision, not this project's.
  - Remedies offered to the operator: move the shadow directory, and optionally
    the Sharadar landing files, to the data volume; or pause the statements
    shadow until a retention rule exists.
- **Requirement for this project:** nothing of norn's or the forecast store's goes
  on the root disk. The store, the artifacts, norn's state and its working files
  all go on `/mnt/fafnir-data`. Q5's sizing counts any dorq shadow growth that
  moves to the data volume against the shared total.
**S4 result (2026-12-06).**
- **Sample.** 500 securities drawn at random from the 14,154 with a bar on
  2024-06-03. Year 2024 measured, with real arch fits: 6,093 GARCH-t and 6,093
  GJR-skew-t at 13 month-ends, filtered daily between them. Non-convergence was
  0.2% and 0.4%. Adjusted OHLC was read for 150 securities through
  `price_history`.
- **Universe.** 14,154 securities were priced on that day, 5,476 of them with a
  market cap (the coverage universe).
  - Over 1999–2026 that is about **78.6 M security-dates for every priced
    security**, against the sizing report's 38 M for the coverage universe.
  - Q6's scope, the coverage universe plus ETFs and funds, lies between the two.
    The upper bound is planned for.
  - Mutual-fund NAV bars have open = high = low = close, so range-based
    estimators are refused for them, never computed as zero.
- **Bytes**, float32, zstd:

  | Set | fu's writer defaults | Dictionary off, BYTE_STREAM_SPLIT |
  |---|---|---|
  | LEAN (26 daily values, plus month-end rows and parameters) | 142 B per security-date | **84 B** |
  | FULL (74 daily values, plus the same) | 398 B | 225 B |

  - zstd level 9 gains nothing over level 3.
  - Dictionary encoding on float columns costs about 40%. That may also apply to
    the factor store; it is passed to the factor platform as a finding, not
    changed here.
- **Store size**, production plus one prior version:
  - LEAN tuned: **6.4 GB** (coverage universe) to **13.2 GB** (every priced
    security).
  - FULL at defaults: 30–62 GB, which does not fit.
  - Growth is 0.2–0.6 GB a year, plus about 6.6 GB for each new model version.
- **Backup.** The factor store's copy uses `rsync --ignore-existing`
  (`scripts/backup_dump.sh`), which never follows a purge. Every version ever
  published therefore stays on the backup volume. Copying that pattern unchanged
  would make the backup grow by each version, so Phase 2 must decide the backup
  retention for the forecast area.
- **Postgres.** About 1.7 GB, plus 0.06 GB a year:
  - aggregate daily state, 1.0 GB;
  - aggregate month-end forecasts, 0.4 GB;
  - accuracy aggregates, 0.2 GB;
  - CMAs, runs and diagnostics, under 0.2 GB.

  Dumps grow about 0.2 GB each, or about 2.9 GB across the 14 kept.
- **Compute.**
  - About 1.0 s per security-year on one core, three quarters of it refits.
  - **Backfill:** about 34 h single core for the coverage universe and about
    70 h for every priced security. That is **about 9–18 h on the host's 4
    cores**, so it runs in chunks outside the nightly window, never at the same
    time as fu's M9 backfill.
  - **Nightly:** seconds on an ordinary night. On a month-end refit night, about
    2–4 min on 4 cores.

**The server's total, every effort included** (data volume 79 GB, backup volume 79
GB):

| | Now | Factor platform (its sizing report) | Forecasts, LEAN tuned | Total |
|---|---|---|---|---|
| Data volume | 31 GB | +11–16 GB | +6–13 GB store, +1.7 GB Postgres | **50–62 GB (63–78%)** |
| Backup volume | 47 GB | +13–18 GB | +6–13 GB copy, +3 GB dumps | **69–81 GB (87–103%)** |

On the data volume, add dorq's shadow files (9+ GB) if they move there. Growth is
about 7 GB a year, plus about 6.6 GB per new forecast model version on the backup.

**Recommendation.**
- **Yes, grow both volumes before Phase A's backfill load** (gate G5):
  - the **backup volume to 160 GB**: it does not fit otherwise, and the factor
    report already wanted 120 GB within a year;
  - the **data volume to 160 GB**: 78% before dorq's files and a year's growth
    is too close.
- **No more CPU or memory.** The backfill fits in chunks on 4 vCPU, and the
  nightly step fits in minutes.
- The root disk is a separate operator item.

**Owner's decision (2026-12-06):**
- **Volumes:** grow both the backup and the data volume to **160 GB** before
  Phase A's backfill load (G5).
- **CPU and memory:** no more.
- **Store encoding:** dictionary off and BYTE_STREAM_SPLIT on float columns, zstd
  level 3. Float32 panel values; float64 parameters and the state horizons are
  derived from.
- **dorq shadow files:** a short closeout issue for the dorq effort. Keep the
  nights the efficacy cycles used and delete the rest when shadow ends. Move the
  directory to the data volume if the root disk has under 3 GB free. The S1 CPU benchmark on the host
  is optional; the host has the same vCPU count as the spike machine.

## Q1 — reconfirmation (asked in batch 6)

**S1/S2 result (2026-12-06).**
- **Setup.** arch 9.0.0 (Python 3.13) against arima-garch `493d6c9`, built out of
  tree. Data: 50 real securities, 2010–2024, from `panel_prices` (lineage:
  `core.daily_price` up to ingestion run 415), plus 20 simulated GARCH-t series.
  Host: 4 vCPU Xeon @ 2.3 GHz, CPU score about 5.0 by `cpu_bench.py`.
- **Speed.**
  - Per fit, single core: arch GARCH-t took about 20 ms, GJR-t about 28 ms and
    GJR-skew-t 34–57 ms.
  - For about 1.6 M fits per model on 4 cores: about 2.2 h, 3.2 h and 4.4–5 h.
  - The daily fixed-parameter update takes about 10–15 s for 5,300 series, or
    microseconds from the stored state.
  - **`ag fit` cannot skip its bootstrap diagnostics:** 0.85–1.8 s a fit, 4–9.5
    days for the backfill. The `ag` library without them is as fast as arch.
- **Recovery** on simulated GARCH-t: arch and `ag` are equivalent. Bias is ≤ 0.004
  and RMSE about 0.014–0.022 on every parameter.
- **Agreement on 50 real series.**
  - Parameters agree in median to about 1e-3. Log-likelihoods agree within 1e-3
    relative for all 50, after correcting `ag`'s Normal log-likelihood, which
    omits −½·log 2π per observation.
  - **Long-horizon forecasts do not agree.** Thirty series differ by more than 1%
    at some horizon (28 of 50 at 63–252 sessions under t). The cause is the
    likelihood definitions: arch starts the recursion from a backcast; `ag`
    starts from an unconditional value with ε²₋₁ = 0. Each tool's parameters
    maximise its own definition, and the gaps track the difference in α+β
    (correlation 0.83). The worst case was a 47% gap at 252 sessions, with
    persistence 0.9917 against 0.9966.
  - **One genuine `ag` miss.** On one series under Normal errors, `ag` converged
    to a local optimum that is worse under both definitions.
- **arima-garch defects, confirmed by experiment.**
  - Every handler failure exits 0, with the error printed on stdout.
  - Repeated fits differ at about 1e-5, because of a clock-seeded restart RNG.
  - The model JSON embeds a wall-clock time.
  - Forecasts are written at six significant digits.
  - The Normal log-likelihood constant is missing.
  - Unverified: Ljung–Box on squared residuals after a fit looks like it runs on
    unstandardised residuals.
- **arch features.**
  - Confirmed: GJR, EGARCH (multi-step by simulation only), Hansen skew-t, GED,
    `fix()`, starting values, the backcast argument, and analytic GARCH and GJR
    forecasts.
  - **Missing: variance targeting.**
  - **Caution:** GJR's analytic multi-step forecast assumes a symmetric
    distribution (asymmetry weight 0.5). Under skew-t that weight is
    E[z²·1{z<0}], which is not 0.5, so the multi-step forecast would be silently
    wrong.
  - Fits are byte-identical across runs and processes.

**What this means.**
- Neither revert condition named in the Q1 recommendation holds. arch was not
  wrong anywhere `ag` was right; the one real disagreement was `ag`'s. And arch
  fits the backfill in hours. **D′ stands.**
- Three sub-decisions follow:
  - variance targeting;
  - the GJR-skew-t term structure;
  - how the CI cross-check is defined, given that fitted forecasts legitimately
    differ by initialisation.
- Methodology note for Phase 2: the initialisation of the variance recursion
  moves long-horizon forecasts materially when persistence is near 1. That
  supports the Q2 cap and blend rule above 63 sessions, which must be stated with
  numbers.

**Options.**

*Q1-a: confirm the engine.*
1. **Recommended:** **confirm D′.**
2. Reopen Q1.

*Q1-b: variance targeting.*
1. **Recommended:** **not in v1.** Persistence is controlled by the Q2 cap and
   blend rule instead.
2. Implement it as a small arch volatility subclass in norn, with its own
   closed-form tests.

*Q1-c: the GJR-skew-t multi-step forecast.*
1. **Recommended:** norn computes κ = E[z²·1{z<0}] for each fit's skew-t
   parameters, numerically, and stores it with the parameters. Every horizon is
   derived from the exact persistence α + β + γκ, on read under Q3(f). A test
   checks κ = 0.5 for a symmetric t, and checks against simulation for a skewed
   one.
2. Use simulation forecasts for GJR-skew-t. Slow, and not derivable on read.
3. Drop skew-t. GJR-t only.

*Q1-d: the arima-garch cross-check in CI.*
1. **Recommended:** two layers.
   - **At fixed parameters**, the filtered variances and every horizon's
     forecast agree to 1e-10 relative, with matched initialisation.
   - **At fit level**, each tool's parameters are evaluated under both
     likelihood definitions. A material shortfall by either tool is a finding,
     never averaged away.

   The arima-garch defects are filed as issues after G1. The exit code, the
   restart seed, the Normal constant, the JSON timestamp and forecast precision
   come first: the cross-check depends on them. The Ljung–Box question goes in
   as an investigation.
2. Compare fitted forecasts directly, with a looser tolerance. This would hide
   the initialisation difference rather than control it.

**Owner's decision (2026-12-06): confirmed, with all three sub-decisions.**
- `arch`, pinned, is the engine.
- No variance targeting in v1.
- The exact skew-t asymmetry weight κ is computed and stored for each fit.
- A two-layer CI cross-check against arima-garch. Its issues are filed after G1.

## Q11 — Delisting returns (added in Phase 0)

Invariant 2 (§5) requires horizons that span a delisting to be scored "with the
delisting return included as fafnir and `fu` impute it". fafnir imputes none. fu's
imputed return exists in fafnir only inside a loaded fu run, as `return_imputed`
in `duk factor specific`. That ties scoring to the factor platform, whose backfill
(M9) has not started, and conflicts with independence (RV14).

The options are:
- (a) read fu's imputed return through `duk factor`, so scoring through delistings
  waits on M9;
- (b) move the imputation rule into fafnir as a `mart` function both use. That is
  a shared change, coordinated by issue with the factor platform;
- (c) the engine applies fu's published rule (fu ADR 0003) itself. That is a
  second implementation, which invariant 3 forbids in spirit.

**Under Q12 option 1** this matters in Phase A. The per-security benchmark
forecasts and the security-return benchmarks are scored before M9 runs, and a
score that silently skips delistings is survivorship-biased (invariant 2). So (a)
would make Phase A's security-level scoring wait on M9 after all.

**Recommendation: (b), done additively.**
- fafnir adds a `mart` function that applies fu ADR 0003's published rule. The
  rule is a delisting return by venue and reason, placed by fu methodology §4.
- Nothing existing changes, and fu is not edited.
- A test in fafnir checks the function against fu's `return_imputed` rows once a
  fu run is loaded.
- An issue in fu proposes adopting the function at its next model version, which
  is a new version under fu ADR 0009. Until then, the two implementations of one
  rule are held equal by that test.
- This is a shared change, so it is coordinated by issue with the factor
  platform, never by editing its code.

**Owner's decision (2026-12-06): (a).** The delisting return is read through
`duk factor specific`: the `total_return` on the rows fu flags `return_imputed`
(a boolean). There is one implementation of the
rule, fu's. Consequence: any score whose horizon spans a delisting waits on fu's
M9 being loaded. How Phase A behaves until then is Q11b.

## Q11b — Phase A scoring before M9 (follow-up to Q11, asked in batch 3)

**Decision.** What Phase A does with a realized target whose window contains a
delisting while fu's imputed return is unavailable. The same question covers a
security that fu never covers: funds and ETFs, and securities without statements.

**Evidence.**
- Invariant 2 forbids dropping a forecast because the security later died.
- Invariant 8 forbids reading a target before it is complete.
- Aggregate realized returns, such as the cap-weighted market, include members
  that delist, so their targets are affected too, though the effect is diluted.
- A fund or ETF that closes is usually liquidated at net asset value, which
  argues for a delisting return of zero after the last bar. That is a rule fu
  does not state, because fu excludes funds.

**Options.**

| | Option |
|---|---|
| **1** | **Recommended.** A target whose window contains a delisting stays **pending**, not scored and not dropped, until fu's imputed return for that security is loaded. It is then scored, and the accuracy aggregates are recomputed. Every accuracy report states the pending count. For securities fu does not cover, the rule is stated and recorded. For funds and ETFs it is a zero return after the last bar, as for a liquidation at net asset value. Any other uncovered security is refused, and the refusal is counted, not imputed. Aggregates: an aggregate target containing a pending member is pending too |
| 2 | Score now without the delisting return, flagged "survivorship-incomplete", and re-score once M9 is loaded. Faster numbers, but an interim accuracy record that is biased in a known direction |
| 3 | Defer all security-level and aggregate scoring to after M9. Phase A scores asset classes only |

**Owner's decision (2026-12-06): option 1.** Targets that span a delisting stay pending until fu's imputed return is loaded, and are then scored, with the accuracy aggregates recomputed. The pending count is stated in every accuracy report. A fund or ETF that closes gets a zero return after its last bar. Other uncovered securities are refused and counted. An aggregate with a pending member is pending.



## Q7 — Covariance and correlation (asked in batch 2)

**Decision.** Which covariance forecasts this project produces.

**Evidence.**
- Security-level covariance is fu's (portable ADR 0058).
- Under Q12 option 1, Phase B composes security variance from F(h). Producing the
  factor covariance's horizon term structure F(h) is therefore this project's, and
  fu's one-session F is its input.
- The CMAs need an asset-class correlation matrix over about 10–15 classes. The
  monthly history is short for the post-2001 proxies (Q6), which argues for
  shrinkage.

**Options.**

| | Option |
|---|---|
| **1** | **Recommended.** Asset-class covariance for the CMAs: Ledoit–Wolf-shrunk monthly sample and EWMA, with DCC deferred unless S1 shows it is cheap. It is checked positive semi-definite and refused, not repaired, if it fails, as `po` does. Phase B adds the term structure F(h) of fu's factor covariance. There is no security-level covariance of this project's own |
| 2 | Asset-class covariance only. Leave F(h) to fu's own roadmap |
| 3 | Add DCC-GARCH for asset classes in v1 |

**Owner's decision (2026-12-06): option 1.** Asset-class covariance for the CMAs, Ledoit–Wolf-shrunk and EWMA, refused if not positive semi-definite. Phase B adds F(h). DCC is deferred.

## Decisions log

| Question | Decision | Date | Decided by |
|---|---|---|---|
| Q12 | Phased: Phase A independent now; Phase B (factor-based security level, factor-implied returns) after fu M9 | 2026-12-06 | owner |
| Q1 | D′: Python engine, `arch` for the GARCH family, arima-garch as CI cross-check; conditional on S1/S2 | 2026-12-06 | owner |
| Q2 | Catalog 1, trimmed and split into Phases A and B | 2026-12-06 | owner |
| Q6 | Broad coverage; sectors gated on ADR 0028; realized from 1999, forecasts from 2001-01-02 | 2026-12-06 | owner |
| Spikes | Run in the container via fafnir's API; operator re-measures the host | 2026-12-06 | owner |
| Q11 | Delisting return from fu's `return_imputed` via `duk factor`; scoring across a delisting waits on M9 (see Q11b) | 2026-12-06 | owner |
| Q13 | N-PORT look-through, US-equity ETFs, Phase B; returns-based cross-check | 2026-12-06 | owner |
| Q7 | Asset-class covariance (Ledoit–Wolf, EWMA), PSD or refused; F(h) in Phase B; DCC deferred | 2026-12-06 | owner |
| Q11b | Delisting-spanning targets pending until fu's return is loaded; funds zero after last bar; others refused and counted | 2026-12-06 | owner |
| Q3 | `forecast` schema, sibling store and loader, own contract, series = registry definition, store state and derive horizons | 2026-12-06 | owner |
| Q8 | Daily vol and realized; month-end rest; monthly refit on ≤2,520-session rolling window, daily filter | 2026-12-06 | owner |
| Q10 | `norn`, `forecast`, `duk forecast`, RV / VM-A / VM-B / VP | 2026-12-06 | owner |
| Q4 | Input DQ: produce and flag. Output DQ: dorq primary for per-series anomalies (see Q4b). Evaluation: in norn, two layers | 2026-12-06 | owner |
| Q4b | Interim SQL for set-based checks and dorq's two gaps; dorq flags in its own namespace, never blocks promotion | 2026-12-06 | owner |
| Q1 (reconfirmed) | `arch` confirmed by S1/S2; no variance targeting in v1; exact skew-t κ per fit; two-layer cross-check | 2026-12-06 | owner |
| Q5 | Grow both volumes to 160 GB before G5; no more CPU or memory; tuned Parquet encoding | 2026-12-06 | owner |
| Q9 | Phase C on the macro effort (inflation, VIX, growth); fixed stated assumptions until then | 2026-12-06 | owner |
