# norn methodology

> **Status: draft for the norn repository**, written in fafnir during planning
> (2026-12-06) and moved into `rtrimble13/norn` at VM-A1. Phase A's methods in full;
> Phases B and C outlined, to be specified in their ADRs. Where an accepted ADR
> disagrees, the ADR governs and this document is corrected in the same pull request.
> Every number that changes an output is in [Appendix A](#appendix-a-version-1-parameters),
> named in the text by its configuration key (`ewma_lambda`).

## 1. What norn computes and what it does not

norn turns fafnir's point-in-time prices, rates and statements into four families of
numbers, each stamped with an origin (the close it was known at) and, for forecasts, a
horizon. It scores every forecast against what happened and against its benchmark (§9),
and diagnoses every fit (§10).

| Family | What | Levels | Model name |
|---|---|---|---|
| Realized estimates | trailing returns; close-to-close, EWMA, range-based and downside volatility | security, aggregate | none (definition-versioned) |
| Volatility forecasts | EWMA (benchmark), GARCH(1,1)-t, GJR(1,1)-skew-t, HAR-RV; 1–252 sessions; VaR and ES | security, aggregate, ETF proxy | `us_vol_v1` |
| Security-return benchmarks | James–Stein shrunk mean; CAPM-implied; 21–252 sessions, month-end, with a predictive standard deviation | security | `us_ret_v1` |
| Long horizon | volatility at 3, 5, 10 years; CMAs; bands; asset-class covariance; reverse-optimization cross-check | aggregate, asset class | `us_cma_v1` |

**What norn does not compute.** No security-level covariance: that is fu's (portable ADR
0058); norn's only covariances are between asset classes (§8.7) and, in Phase B, the term
structure F(h) of fu's factor covariance (§12). No alpha models: Phase A's return
forecasts are benchmarks, so that anything later claiming to forecast returns has
something honest to beat; below 21 sessions the stated excess-return forecast is zero
(§7.4). No macro forecasts: inflation and real growth are fixed, stated assumptions until
Phase C. No repair: a matrix that is not positive semi-definite, a failed fit, a short
window is refused or replaced only by the recorded fallback rule, and counted; nothing is
clipped, zero-filled or interpolated silently.

## 2. Conventions

### 2.1 The project's conventions

Copied from the master roadmap; this document repeats them and never redefines them.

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

### 2.2 Symbols

Defined once here and used with these meanings throughout.

| Symbol | Meaning |
|---|---|
| t, s, m | the origin session; a session; a calendar month (XNYS sessions only) |
| h, k, Y | a horizon in sessions; a step 1 … h in the target window; a horizon in years, h = 252·Y |
| n_s | `sessions_spanned` of the bar at s (1 for consecutive sessions) |
| R_s, r_s | `panel_prices.total_return` at s (simple, decimal); r_s = ln(1 + R_s) |
| ρ_s | ln(1 + `rf_return`_s), the session's log risk-free return |
| x_s | r_s − ∑ ρ over the n_s sessions the bar spans: the excess log return |
| O_s, H_s, L_s, C_s | adjusted open, high, low, close from `panel_bars` |
| σ²_{t+k\|t} | the conditional variance of x_{t+k} given information at the close of t |
| V_t(h) | ∑_{k=1}^{h} σ²_{t+k\|t}, the horizon's variance |
| ε_s, z_s | the GARCH residual x_s − μ and its standardized value ε_s / σ_s |
| ω, α, β, γ, μ; ν, ζ | GARCH-family parameters in decimal units; Student-t degrees of freedom and Hansen's skewness (`lambda` in arch) |
| κ | E[z²·1{z<0}], the asymmetry weight |
| φ, V_L | persistence α + β + γκ; the model's long-run variance ω / (1 − φ) |
| V̄ | the peer-shrunk long-run per-session variance (§6.10) |
| λ; a | an EWMA decay; a tail probability (0.05 or 0.01) |
| μ_Y, s²_Y | an expected annualized log return; the annualized variance of log returns |

### 2.3 Returns

- **Log total return** r_s = ln(1 + R_s), with R_s fafnir's `close_adj / previous
  close_adj − 1`. norn never rebuilds a return from prices and dividends.
- **Excess log return** x_s = r_s − ∑ ρ_j over the n_s sessions j the bar's return covers.
  `rf_return` is the simple return of a 91-day bill at the DTB3 rate published before the
  session, over the calendar days since the previous session (fafnir migration 0050). If
  `rf_return` is NULL, x_s is NULL, never r_s.
- **Cumulative** returns are sums of log returns, stored as such; the simple form exp(∑) −
  1 is derived on read.
- **Variance is of excess log returns** in every model and target. The risk-free return is
  known a session ahead; ignoring its variance changes a variance by about 10⁻⁴ relative,
  stated, not corrected.

### 2.4 Origin, target window, maturity

The origin is the close of session t; an input is usable at t only if dated on or before
t and knowable then (§3.5). The target window is sessions t+1 … t+h of the XNYS calendar,
traded or not. A target **matures** at the close of t+h and is read only by a scoring run
as of t+h or later with that session loaded (§9.2). A **month-end** is the last XNYS
session of a calendar month.

### 2.5 Variance per session and horizon aggregation

Each model stores σ²_{t+1|t} and implies σ²_{t+k|t} for k > 1 (§6); a horizon's variance
is V_t(h) = ∑_{k=1}^{h} σ²_{t+k|t}. The sum assumes serially uncorrelated daily excess
returns: an assumption, tested by Ljung–Box on z (§10) and stated (§14).

### 2.6 Annualization

Volatility: σ_ann(h) = √(252 · V_t(h)/h). Returns: an expected h-session log return M(h)
is annualized geometrically, exp(M(h) · 252/h) − 1, only for h ≥ 252; a return over less
than a year is never annualized.

### 2.7 Geometric and arithmetic forms (CMAs)

A CMA is computed as an expected annualized **log** return μ_Y and an annualized log
variance s²_Y = 252 · V_t(h)/h at h = 252·Y. Under the lognormal assumption that the
annual log return is N(μ_Y, s²_Y), norn reports the **geometric** form (the compound
growth rate, the median outcome) G_Y = exp(μ_Y) − 1 and the **arithmetic** form (the
expected one-year simple return) A_Y = exp(μ_Y + s²_Y/2) − 1. A ≈ G + s²/2 is their
first-order approximation; norn computes the exact forms and never the approximation. A
building block stated as a rate is converted to ln(1 + rate) before summing (§8.2).

## 3. Inputs and point-in-time rules

### 3.1 Reads

norn reads fafnir only through `duk`, only in `norn.data` (ADR 0006). Every read returns a
lineage block, copied into the manifest.

| Read | What norn takes | Notes |
|---|---|---|
| `panel_prices` | `total_return`, `prev_trade_date`, `sessions_spanned`, `close_raw`, `close_adj`, `volume`, `market_cap`, `mcap_known_from` | the one definition of return; market cap point in time |
| `panel_bars` (new, VM-A3, fafnir ADR 0035) | adjusted O, H, L, C on today's factors, `ohlc_degenerate` | for the range estimators and HAR's realized measure |
| `panel_rates` | `rf_return`, `rate_pct`, `vintage_date`, `days` | DTB3 per session, published before the session |
| `treasury_rates` (`duk yc --as-of`) | DGS1MO–DGS30, each at its latest vintage on or before the origin | **has no lineage block today**; one is added in fafnir at VM-A5, or the curve read is refused as an input |
| `panel_universe` | first and last trade dates, delisting date, reason and event date, share-class role, the `*_current` attributes | lifecycle events carry their dates |
| `panel_attribute_snapshots` | instrument attributes point in time, from fafnir ADR 0030's first snapshot (2026) | before it, `*_current` (§11.4) |
| `panel_statements` | the SF1 items of §8.2, every version with `known_from`, `known_to` | joined as of each origin in memory |
| `panel_classification` | SIC intervals | sector aggregates only, gated on fafnir ADR 0028 (§4.4) |
| `factor_specific` (`duk factor specific`) | rows with `return_imputed` true: fu's imputed delisting return | targets only (§9.1), never an input to a forecast |
| the XNYS calendar | sessions, month-ends, window ends | |

### 3.2 Valid one-session returns

A return is **valid one-session** when the bar exists, `total_return` is not NULL, n_s =
1, −1 < R_s ≤ `return_screen_upper` (5.0, fu's screen) and `rf_return` is not NULL. A
return above the screen is a data error: excluded everywhere, flagged and counted, and a
cumulative window containing it is refused (`screened_return`). A NULL `rf_return`
excludes the session wherever excess returns are used.

### 3.3 Gap returns (n_s > 1)

A return across a halt or a missing session is the return over n_s sessions, not a
one-session return. It is:

- **excluded** from every daily model's likelihood, from the daily filter's update (§6.4)
  and from every realized estimate built from daily returns or ranges (§5), each exclusion
  counted (`gap_returns`, `gap_sessions`);
- **included** in cumulative returns (§5.1, §7.1, the return targets of §9.1);
- in **variance targets**, excluded from the sum of squares, with the forecast restricted
  to the sessions the sum covers (§9.1);
- in **aggregates**, entered on the member's reopening session with its carried weight
  (§4.3), so the aggregate's return stays a one-session return.

A forecast within `gap_recent_sessions` (5) sessions after a gap return is flagged
`gap_recent`: the move across the gap did not update the state. A NULL `total_return`
(previous bar more than 400 days earlier) is missing, not a gap; a cumulative window that
needs it is refused (`return_missing`).

### 3.4 Halts, first bars, stale prices

A first bar has no return; history counts start there. Full-session halts are gap returns
(§3.3); intraday halts are invisible. More than `stale_run_max` (10) consecutive valid
returns exactly zero inside a fit window refuses the fit (`stale_input`, ADR 0005);
realized estimates are produced and flagged.

### 3.5 Point-in-time rules

| Input | Usable at origin t when |
|---|---|
| A bar and its return | trade date ≤ t |
| `rf_return` | its session ≤ t (its rate was published before the session) |
| A Treasury yield | its vintage date ≤ t (fafnir's `as_of` read) |
| Market cap | `mcap_known_from` ≤ t, as `panel_prices` already serves it |
| A statement value | `known_from` ≤ t < `known_to` (or `known_to` NULL) |
| A delisting | its event dates ≤ t, for membership; its return is a target, never an input |
| Classification | the interval containing t, with `knowledge_source = filed` (§4.4) |
| Fitted parameters | `training_end` ≤ t (ADR 0005) |
| A peer or cross-sectional statistic | computed at t from inputs usable at t |

Input DQ: an open error-level flag on a bar in a fit window or at the origin is carried
as `input_dq`, ids in lineage, never used to drop the row (memo Q4).

### 3.6 Bars

`panel_bars` serves adjusted O, H, L, C on today's factors, so a split or dividend leaves
the overnight ratio O_s/C_{s−1} clean, as it leaves the adjusted close. A bar has **no
range** (counted by cause) when `ohlc_degenerate` is true (open = high = low = close, as a
fund's NAV: `no_range`); when a price is ≤ 0, H_s < max(O_s, C_s) or L_s > min(O_s, C_s)
(`bad_range`); or when |ln(C_s / `close_adj`_s)| > 10⁻⁹ against `panel_prices`
(`bar_mismatch`: both reads must describe the same bar).

The overnight log return is defined from the total return, so that range and
close-to-close estimators describe one return: o_s = r_s − c_s, with intraday terms u_s =
ln(H_s/O_s), d_s = ln(L_s/O_s), c_s = ln(C_s/O_s). Range terms are of log total returns
(§2.3).

## 4. Coverage universe and aggregates

### 4.1 The coverage universe and eligibility

A security is **covered** at origin t when it is common stock, an ETF or a fund in
fafnir's coverage, has a bar on t, and t lies between its first and last bar (ADR 0004).
Its type is read from `panel_attribute_snapshots` from the first snapshot and from the
`*_current` attributes before (§11.4); the vendor categories mapped to each type are fixed
in configuration at VM-A4. Eligibility, in valid one-session returns since the first bar:

| Output | Requirement |
|---|---|
| A realized estimate over n sessions | `min_valid_fraction` (0.90) of the window's sessions valid |
| Trailing return over m months | a bar on or before the anchor (§5.1); no missing or screened return inside |
| EWMA forecast | 63 valid returns (`history_min_ewma_har`) |
| HAR | 63 valid returns and `har_min_obs` (40) usable rows per regression (§6.8) |
| GARCH-t, GJR-skew-t | 504 valid returns in the fit window (`history_min_garch`) |
| Security-return benchmarks | 252 sessions since the first bar and 12 monthly returns |

A security short of a requirement gets no value for that output, never one from a shorter
window, and the shortfall is counted by reason.

### 4.2 Aggregate members

Aggregates are of **common stock only** (ETFs and funds would double count and have no
market cap in fafnir). A member for session s is, at the close of s − 1, covered common
stock with `share_class_role = own` (the primary class carries the issuer's whole cap),
trading in USD, with point-in-time market cap > 0.

### 4.3 Aggregate returns

- **The market** is cap-weighted over all members: R_{A,s} = ∑_i w_{i,s} R_{i,s}, w_{i,s}
  = MC_{i,s−1} / ∑_j MC_{j,s−1}.
- **A halted member** keeps its weight with its last price carried (zero return), and its
  gap return enters in full on the session it reopens: the index's own buy-and-hold
  return.
- **Size buckets:** five, by count quintile of members' market cap at each month-end (ties
  by `security_id`; bucket 1 smallest), effective from the next session until the next
  month-end, cap-weighted within. Count quintiles put microcaps in buckets 1–2; NYSE
  breakpoints are not available point in time (exchange is `*_current`).
- **Aggregates have no range:** range estimators are refused for them (`no_range`), and
  HAR's measure is the squared return (§6.8).
- **A member that delists** gives two versions of each aggregate, because what is known at
  the origin and what is scored differ:
  - the **input aggregate**, for every estimate and forecast, is point in time: a member's
    last bar is its last return and its weight is then redistributed. The delisting
    return, known only later and only as fu's imputation, is not in it. This omits small
    cap-weighted delisting losses (§14), the price of keeping Phase A's inputs independent
    of fu (RV14);
  - the **target aggregate**, for scoring only, includes fu's `return_imputed` on fu's
    landing session with the member's carried weight; a window containing a delisting
    whose imputed return is not loaded is **pending** (ADR 0003, decision 11).

### 4.4 Sectors

SIC sector aggregates wait until fafnir ADR 0028's history is loaded and reviewed; a
configuration asking for them exits 3 and names the gate, and today's classification is
never used. The ADR that adds them decides `carried_back` intervals. Until then every peer
group (§6.10, §7) is the size bucket.

## 5. Realized estimates

Model-independent measurements at the close of t, with a `definition_version`, from
1999-01-04; each needs `min_valid_fraction` of its window valid, divisor n_v.

### 5.1 Trailing returns

For m ∈ {1, 3, 6, 12, 36, 60} months, the anchor a is the last session on or before t's
date minus m calendar months; the return is ∑ r over every bar in (a, t], gap returns
included, and the excess form subtracts ∑ ρ over (a, t]. Refused if the security has no
bar on or before a, or a return inside is missing or screened. Stored as cumulative log
returns; the annualized form exp(∑r · 12/m) − 1 exists only for m ≥ 12.

### 5.2 Close-to-close volatility

For n ∈ {21, 63, 252}: σ̂²_CC = (1/n_v) ∑ x_s² over the valid one-session returns among
the last n sessions. **Zero mean:** over these windows a daily mean of a few basis points
is far below its own standard error, and the zero-mean form is the one the forecasts and
targets use (RiskMetrics 1996).

### 5.3 EWMA volatility

σ²_{t+1} = λσ²_t + (1 − λ)x_t², zero mean, λ = `ewma_lambda` = 0.94 (RiskMetrics 1996).
Seeded at the 63rd valid return with the mean of x² over those 63; the seed's weight 63
sessions later is 0.94⁶³ ≈ 0.02. Carried unchanged across a gap (§6.4). The realized EWMA
estimate is this σ²_{t+1}, the same number as the EWMA forecast's state, published in the
realized family under its own window rule.

### 5.4 Range-based estimators

For n ∈ {21, 63}, over the window's valid one-session bars with a range (§3.6); fewer than
`min_valid_fraction` such bars refuses the window (`no_range`).

- **Parkinson (1980):** σ̂²_P = (1/(4 ln 2 · n_v)) ∑ (ln(H_s/L_s))².
- **Garman–Klass (1980):** σ̂²_GK = (1/n_v) ∑ [½(ln(H_s/L_s))² − (2 ln 2 − 1) c_s²].
- **Rogers–Satchell (1991):** σ̂²_RS = (1/n_v) ∑ [u_s(u_s − c_s) + d_s(d_s − c_s)].
- **Yang–Zhang (2000):** σ̂²_YZ = σ̂²_o + k σ̂²_c + (1 − k) σ̂²_RS, with σ̂²_o = (1/(n_v −
  1)) ∑ (o_s − ō)², σ̂²_c = (1/(n_v − 1)) ∑ (c_s − c̄)² and k = 0.34/(1.34 + (n_v +
  1)/(n_v − 1)) (`yz_alpha` = 1.34); k = 0.139 at n_v = 21.

Parkinson, Garman–Klass and Rogers–Satchell measure the open-to-close session only and are
labelled so; Yang–Zhang adds the overnight term and is the one comparable with §5.2. All
are biased low by discrete sampling of the high and low (stated). Stored: Yang–Zhang and
Parkinson; the other two are components. One factor adjusts all four prices of a bar and
o_s comes from the total return, so split and ex-dividend days add no artificial overnight
jump.

### 5.5 Downside semideviation

For n ∈ {63, 252} (`semidev_windows`), target **zero excess return**: σ̂²_D = (1/n_v) ∑
min(x_s, 0)², divided by all valid observations (Sortino and van der Meer 1991).

## 6. Volatility forecasts

### 6.1 The models

| Series | Variance recursion | Innovation | Benchmark role |
|---|---|---|---|
| EWMA | σ²_{t+1} = λσ²_t + (1−λ)x_t² | Normal (for VaR) | **the benchmark** |
| GARCH(1,1)-t | σ²_{t+1} = ω + α ε_t² + β σ²_t | Student t, ν estimated | challenger |
| GJR(1,1)-skew-t | σ²_{t+1} = ω + (α + γ·1{ε_t<0}) ε_t² + β σ²_t | Hansen skewed t, ν and ζ estimated | challenger |
| HAR-RV | direct regressions, §6.8 | none | challenger |

### 6.2 EWMA

The state of §5.3; flat term structure, V_t(h) = hσ²_{t+1}. The benchmark is never capped
or blended: it is the square-root-of-time rule the challengers must beat.

### 6.3 Fitting GARCH-t and GJR-skew-t

- **Engine:** `arch`, pinned (ADR 0002): `ConstantMean`, `GARCH(p=1, o=0|1, q=1)`,
  `StudentsT` or `SkewStudent`, maximum likelihood. `arch` estimates parameters only; norn
  owns the filter, the state and every horizon.
- **Data:** the fit window's valid one-session excess returns in session order (§6.9).
  Removing gap, screened and missing returns concatenates the returns either side of a
  gap, for the fit only; norn's filter respects the gap (§6.4).
- **Mean: `ConstantMean`, estimated jointly**, rather than S2's demeaning: under t and
  skew-t errors the likelihood's location resists the outliers that dominate a sample
  mean; the likelihood stays exact instead of treating an estimated mean as known; and
  arima-garch gains a mean term at ARIMA(0,0,0) in VM-A0, so layer 2 of the cross-check
  compares the same model. μ enters ε_s = x_s − μ and is **never** a return forecast
  (§6.11, §7.4).
- **Scaling:** the optimizer sees y = 100·x; μ = μ₁₀₀/100, ω = ω₁₀₀/10⁴, the rest are
  scale-free; the stored log-likelihood is in decimal units, LL = LL₁₀₀ + T ln 100.
- **Initialization, arch's backcast:** ε²₀ = σ²₀ = b = ∑_{j<τ} w_j ε_j², w_j ∝ 0.94^j
  normalized, τ = min(75, T); GJR's asymmetric term starts at ½b. (arch 9.0.0 as read;
  confirmed against the pin at VM-A4 and enforced by layer 1 of the cross-check.) It moves
  long horizons materially near unit persistence (S2); §6.6 bounds that.
- **Constraints, arch's:** ω > 0, α ≥ 0, α + γ ≥ 0, β ≥ 0, α + ½γ + β < 1 (the symmetric
  weight ½, hence norn's own check of φ, §6.7); ν ∈ (2.05, 500) for t and (2.05, 300) for
  skew-t; ζ ∈ (−1, 1).
- **Determinism:** arch's own starting values, no warm start (a fit depends only on its
  window), at most `fit_maxiter` (1,000) iterations; byte-identical across runs (S2).

### 6.4 The daily filter and the stored state

At each refit norn runs **its own** recursion with the accepted parameters from arch's
backcast b over the fit window, then forward one session a day until the next refit; the
state stored for origin t is σ²_{t+1|t}. A valid one-session return updates the state by
the model's recursion. A session without one (no bar, a gap or screened return) advances
it by its expectation, σ²_{s+1} = ω + φσ²_s (EWMA: unchanged). Layer 1 of the cross-check
holds this filter equal to arch's `fix()` on gap-free series to 10⁻¹⁰ relative (ADR 0002).

### 6.5 The asymmetry weight κ and the term structure

For a standardized innovation z (mean 0, variance 1), κ = E[z²·1{z<0}]; κ = ½ for any
symmetric distribution. Hansen's skewed t with (ν, ζ) has density

```text
f(z) = b c [1 + ((b z + A) / (1 − ζ))² / (ν − 2)]^(−(ν+1)/2)   for z < −A/b
f(z) = b c [1 + ((b z + A) / (1 + ζ))² / (ν − 2)]^(−(ν+1)/2)   for z ≥ −A/b
```

with c = Γ((ν+1)/2)/(√(π(ν−2)) Γ(ν/2)), A = 4ζc(ν−2)/(ν−1), b = √(1 + 3ζ² − A²). κ is
computed per fit by adaptive quadrature over (−∞, −A/b) and (−A/b, 0) to `kappa_tol`
(10⁻¹⁰) and stored with the parameters; tests check κ = ½ at ζ = 0 to 10⁻¹² and κ against
a seeded simulation of 10⁷ draws at skewed values. GARCH-t has γ = 0.

Since E_t[ε²_{t+j}·1{ε_{t+j}<0}] = κσ²_{t+j|t}, for k ≥ 2 σ²_{t+k|t} = ω + φσ²_{t+k−1|t}
with **φ = α + β + γκ**, and with V_L = ω/(1 − φ):

```text
σ²_{t+k|t} = V_L + φ^(k−1) (σ²_{t+1|t} − V_L)
V_t(h)     = h V_L + (σ²_{t+1|t} − V_L) (1 − φ^h) / (1 − φ)
```

This is the exact term structure **for h ≤ 63**. arch's analytic GJR forecast uses ½ in
place of κ and is not used (memo S1/S2). A deviation's half-life is ln ½/ln φ.

### 6.6 The persistence cap and the long-horizon blend (h > 63)

Near unit persistence V_L = ω/(1 − φ) is ill-conditioned: fits differing only in
initialization disagreed by up to 47% at 252 sessions in S2 (persistence 0.9917 against
0.9966). And one security's ten years say little about its long-run level. Above 63
sessions every challenger's term structure is therefore capped and blended, in a closed
form (derivable on read, fafnir ADR 0032) whose cumulative variance always increases with
h.

**Cap.** φ_d = min(φ, `phi_cap`), `phi_cap` = 0.995 (half-life 138 sessions). When it
binds, V_{L,d} = V̄ (§6.10) replaces V_L, and the row is flagged `persistence_capped`;
otherwise V_{L,d} = V_L.

**Blend.** For k > 63:

```text
σ²_{t+k} = (1 − w_k) m_k + w_k V̄                          k > 63
m_k      = V_{L,d} + φ_d^{k−1} (σ²_{t+1|t} − V_{L,d})
w_k      = 1 − δ^{k−63}                                     δ = blend_delta = 0.998
```

Each such session's variance is a convex combination of positive numbers, so V_t(h)
increases with h even where the cap makes the per-session rate jump at k = 64. With j = h
− 63 and V_t(63) from §6.5, uncapped:

```text
V_t(h) = V_t(63) + j V̄ + (V_{L,d} − V̄) · δ (1 − δ^j) / (1 − δ)
                 + (σ²_{t+1|t} − V_{L,d}) · δ φ_d^63 (1 − (δ φ_d)^j) / (1 − δ φ_d)
```

The weight on V̄ is 0.12 at k = 126, 0.32 at 252, 0.75 at 756, 0.91 at 1,260 and 0.99 at
2,520 (half-life 346 sessions).

**Why these numbers.** Up to 63 sessions the fitted model is untouched: the current state
dominates (φ^62 ≈ 0.73 even at the cap), and that is where conditional models earn their
keep. The cap takes persistence above 0.995 (S2's worst
case fitted 0.9966) out of the horizons where initialization gaps compound, and leaves
ordinary daily equity fits (about 0.97–0.99) alone. δ = 0.998 takes a third of each session's variance at one year,
three quarters at three years and nearly all at ten from the shrunk long-run level, as
cross-sectional pooling and slow mean reversion of volatility suggest. The values are a
priori; the pilot (G3) validates them walk-forward against the uncapped model and EWMA at
126 and 252 sessions, and they change only by a new model version (§11.2).

**Which rows.** Every challenger row, fallback rows included: a row carrying the EWMA
state has φ = 1, so above 63 it uses φ_d = `phi_cap` and V̄. The EWMA benchmark is never
capped or blended (§6.2). HAR, with no per-session path, is blended on its stored
cumulative horizons: V_t(h) = (1 − w̄_h) V_HAR(h) + w̄_h h V̄, with w̄_h = (1/h)
∑_{k=64}^{h} w_k. A daily origin uses the latest month-end's V̄.

### 6.7 Fit acceptance and the fallback rule

A fit is **accepted** only if every check passes. Reason codes are ADR 0005's closed list;
three conditions need codes it lacks, proposed here (marked *) for ADR 0005 before VM-A4,
since an unknown condition is never mapped to the nearest code.

| Check | Fails when | Reason |
|---|---|---|
| History | fewer than 504 valid one-session returns in the window | `insufficient_history` |
| Stale prices | §3.4 | `stale_input` |
| Convergence | arch's `convergence_flag` ≠ 0 | `not_converged` |
| Finite | a non-finite log-likelihood, parameter, κ or state | `non_finite` |
| Stationarity | φ = α + β + γκ ≥ 1 (κ = ½ for t) | `nonstationary` |
| Degrees of freedom | ν̂ ≤ `nu_min_accept` = 2.10: within 0.05 of arch's bound 2.05, a boundary solution with barely a finite variance | `bound` |
| Skewness | \|ζ̂\| ≥ `zeta_max_accept` = 0.99 | `bound` |
| Intercept | ω̂ ≤ `omega_min` = 10⁻¹² (decimal units) | `bound` |
| Hessian | arch's parameter covariance non-finite, not positive definite or not computable | `hessian`* |

φ in (`phi_cap`, 1) is accepted and flagged (§6.6). An unaccepted refit follows ADR 0005:
(1) the previous accepted parameters, if at most `fallback_max_age_months` (3) old, are
carried forward and filtered; else (2) the EWMA state is served under the challenger's
series; else (3) no value. Rows under (1) or (2) carry `fallback` and the reason. HAR's
own cases are in §6.8.

### 6.8 HAR-RV (Corsi 2009)

**Realized measure.** For a valid one-session bar with a range, RV_s = o_s² + GK_s, the
squared overnight return plus the Garman–Klass term GK_s = ½(ln(H_s/L_s))² − (2 ln 2 −
1)c_s². Without a range, and for aggregates, RV_s = x_s², flagged; if more than
`har_degenerate_switch` (10%) of the window's bars lack a range, the whole window uses
x_s² (one proxy per window; funds always). **Regressors:** RV^(d)_s = RV_s, RV^(w)_s =
mean of RV over s−4 … s, RV^(m)_s = mean over s−21 … s, each over the valid sessions among
its lags; a row missing more than one monthly lag is unusable.

**Direct regressions**, for h ∈ {1, 5, 21} (daily state) and {63, 126, 252} (month-end,
stored per fafnir ADR 0032), by OLS on the rows whose target window lies inside the fit
window:

```text
(1/h) ∑_{k=1..h} RV_{s+k} = b₀ + b_d RV^(d)_s + b_w RV^(w)_s + b_m RV^(m)_s + e_{s,h}
V_HAR(h) = h · (b̂₀ + b̂_d RV^(d)_t + b̂_w RV^(w)_t + b̂_m RV^(m)_t)
```

Coefficients are re-estimated at each month-end (§6.9) and held fixed between. Failures:
fewer than `har_min_obs` (40) usable rows → no value for that horizon
(`insufficient_history`); X′X condition number above `har_cond_max` (10¹²) → §6.7's steps
(1)–(2), reason `singular_design`*; **a forecast ≤ 0 or non-finite is never clipped**:
that origin and horizon take the EWMA state, flagged `nonpositive_forecast`*. HAR has no
distribution, so no VaR or ES in v1.

Q6 lets HAR start at 63 sessions; with 22 monthly lags that window gives about 41 rows at
h = 1 and 21 at h = 21, so `har_min_obs` delays HAR at h = 21 to about 82 sessions, and at
h ≥ 63 until the window supplies 40 rows. Stated, not hidden.

### 6.9 Walk-forward schedule

GARCH-t, GJR-skew-t and HAR are **refit** at each month-end t_m on the most recent
`fit_window_max` (2,520) sessions ending at t_m, needing 504 valid returns; the fit serves
origin t_m itself (it uses nothing after it) and records `training_start` and
`training_end` = t_m. Origins t_m + 1 … t_{m+1} − 1 are **filtered daily** with fixed
parameters (§6.4). Before the first month-end with 504 valid returns, GARCH-family rows
are served by the fallback rule (`insufficient_history`) from the EWMA state once it
exists. Forecast origins start 2001-01-02; earlier fits only supply state. A test asserts
`training_end ≤ origin` on every stored row (ADR 0005).

### 6.10 The long-run anchor V̄ and its peer shrinkage

At each month-end, per security, from the fit window's valid one-session returns:

- V^LR_i = (1/N_i) ∑ x_s², the own long-run variance (zero mean, as §5.2);
- V^peer, the median of V^LR_j over the security's size bucket (sector once §4.4 allows);
- ln V̄_i = (1 − s_i) ln V^LR_i + s_i ln V^peer, with the empirical-Bayes intensity s_i =
  v_i/(v_i + τ²) clamped to [`shrink_lr_min`, 1] = [0.20, 1], where v_i = (k̂_i − 1)/N_i
  is the delta-method sampling variance of ln V^LR_i (k̂_i the sample kurtosis, clamped to
  [3, 30]) and τ² = max(0, Var_peer(ln V^LR) − mean_peer(v)) the dispersion of true levels
  (τ² = 0 gives s_i = 1).

Shrinking in logs keeps V̄ positive and matches the median as centre. The floor 0.20 says
sampling error understates the error of a ten-year level used for ten years: regimes
change; the pilot validates it. ETFs, funds and stock without a bucket take s_i = 0,
flagged `no_peer`. Aggregates and asset-class proxies have no peer and use an expanding
window from their first return (`lr_window_aggregate`), since their long horizons want all
the history there is. V̄ and s_i are set at each month-end refit and stored with its parameters in
`security_param` (norn ADR 0006).

### 6.11 VaR and ES

For a ∈ {0.05, 0.01}, losses positive in log-return units (simple form 1 − exp(−VaR) on
read). **Mean: zero excess** (§7.4), not the fitted μ, a ten-year average about as large
as its standard error. **Standardized constants**, stored per fit (fafnir ADR 0032): q_a
the a-quantile of z and e_a = −E[z | z ≤ q_a]:

- Normal (EWMA): q_a = Φ⁻¹(a); e_a = φ_N(Φ⁻¹(a))/a.
- Student t: with t_a = t_ν⁻¹(a) and density g_ν, q_a = √((ν−2)/ν) t_a and e_a =
  √((ν−2)/ν) · [g_ν(t_a)/a] · (ν + t_a²)/(ν − 1) (McNeil, Frey and Embrechts 2015).
- Hansen skew-t: q_a from the inverse distribution function; e_a = −(1/a) ∫ z f(z) dz over
  z ≤ q_a by quadrature (10⁻¹⁰), tested against the t form at ζ = 0.

**One day:** VaR_a = −(F_t(1) + q_a σ_{t+1|t}), ES_a = e_a σ_{t+1|t} − F_t(1), with F_t(h)
the risk-free log return over the horizon (§7.4). **Ten days, labelled an
approximation:** the same constants times √V_t(10), about F_t(10); it ignores the change of shape under
aggregation and is backtested as what it is (§9.4). Fallback rows take the Normal
constants, flagged.

## 7. Security-return benchmarks

`us_ret_v1`, month-end, h ∈ {21, 63, 126, 252}: the **expected cumulative log total
return** over t+1 … t+h, its excess form, and a predictive standard deviation. Both
methods are benchmarks (ADR 0003).

### 7.1 Monthly returns

A monthly log return sums the month's bar returns, gap returns included (assigned to the
month of the session they end on); the excess form subtracts the month's ∑ ρ; the simple
excess return is exp(∑ r) − exp(∑ ρ). A month with a missing or screened return is
missing. **Expected risk-free return over a window:** the DTB3 rate d_t in force for t
held flat, P_t = 1 − d_t/100 · 91/360 (fafnir's bill rule), F_t(h) = (date(t+h) − date(t))
· ln(1/P_t)/91 over calendar days.

### 7.2 James–Stein shrunk mean

Over the last `js_window_months` (60) monthly excess log returns, at least 12: m̂_i, the
sample mean, and s²_i = σ̂²_i/T_i its sampling variance. Within the peer group p (size
bucket, common stock): m̄_p the equal-weighted mean of m̂_j and τ²_p = max(0, Var_p(m̂_j)
− mean_p(s²_j)). The heteroskedastic positive-part James–Stein form (Efron and Morris
1975) is

μ̂_i = m̄_p + (1 − B_i)(m̂_i − m̄_p), B_i = s²_i/(s²_i + τ²_p) clamped to
[`js_intensity_min`, `js_intensity_max`] = [0.50, 1.00] (τ²_p = 0 gives B_i = 1),

per month, and M_JS(h) = F_t(h) + μ̂_i · h·12/252, already a log expectation. The floor
means own history never carries more than half the weight: for a 30%-volatility stock over
60 months s_i is about 1.1% a month (13% a year), far above the dispersion of true means,
so B_i is near 1 almost always. The peer group is point in time but conditions on survival
through the window, which biases past means up (§14). **ETFs and funds** have no peer of
like securities in v1 (bond, equity, leveraged and commodity funds would shrink toward one
another): refused (`no_peer`); they get the CAPM-implied benchmark only.

### 7.3 CAPM-implied, with a Vasicek β

**β:** OLS of the monthly simple excess return on the input market aggregate's, over the
last `beta_window_months` (60) months, at least 12, giving β̂_i and se_i (simple returns,
because the CAPM is about expected simple returns). **Vasicek (1973):** β_i = (β̄/S² +
β̂_i/se²_i)/(1/S² + 1/se²_i), with β̄ and S² the equal-weighted mean and variance of β̂
across the cross-section at t, computed separately for common stock and for ETFs and funds
pooled. S² includes sampling noise, so the prior is a little wide; that is Vasicek's
practical form, stated.

**ERP:** from `us_cma_v1` at the same month-end, at `erp_cma_horizon` (3 years) in the
**ex-valuation** form (§8.2), with μ_m, s²_m the market's and μ_c cash's: ERP_a(h) =
exp((μ_m + s²_m/2) h/252) − exp(μ_c h/252). Ex-valuation because the valuation term exists
only from about 2014 and the benchmark must have one definition over the whole backfill.

**Expected log return.** E[1 + R_i(h)] = exp(F_t(h)) + β_i ERP_a(h), and under the
lognormal assumption M_CAPM(h) = ln(exp(F_t(h)) + β_i ERP_a(h)) − ½V_i(h), V_i(h) the
predictive variance (§7.5). The −½V term is not optional: for a 60%-volatility stock it is
−18% a year, and without it an arithmetic forecast would be scored against a log target. A
non-positive argument is refused (`non_finite`). `us_ret_v1` reads `us_vol_v1` and
`us_cma_v1`; its configuration names their versions and is hashed with them.

### 7.4 Short horizons: zero excess

Below 21 sessions the stated forecast of expected excess log return is **zero**, M(h) =
F_t(h): used as VaR's mean (§6.11) and as the baseline of R²_OS (§9.5), and not stored,
being determined by the risk-free rate.

### 7.5 Predictive standard deviation

sd_i(h) = √V_i(h) from `us_vol_v1`'s GARCH-t series as served (fallback rows included,
flagged; capped and blended above 63): a fixed source, so the benchmark does not change
when a promotion does. Parameter uncertainty in μ̂ and β is excluded; the interval is too
narrow by that amount, which coverage (§9.5) measures.

## 8. Capital market assumptions

`us_cma_v1`, month-end, Y ∈ {3, 5, 10}. Every CMA table lists the fixed assumptions as
assumptions, the classes absent at the origin, and each figure's components.

### 8.1 Classes and proxies

| Class | Proxy | Expected return in v1 |
|---|---|---|
| US equity | the input market aggregate (§4.3) | building blocks (§8.2) |
| US Treasuries, short / intermediate / long | constant-maturity buckets at `treasury_key_maturities` 2, 5 and 20 years, from the curve | yield and roll-down (§8.3) |
| Cash | DTB3 | path to a long-run level (§8.4) |
| International developed, emerging, investment-grade credit, high yield, TIPS, REITs, commodities | one ETF each (candidates: EFA, EEM, LQD, HYG, TIP, IYR, DBC), `security_id` and first bar confirmed through `duk` at VM-A5 | **none**: fafnir holds no yields, spreads or foreign fundamentals for them |

The long bucket uses DGS20, not DGS30, because FRED's 30-year series has no values from
February 2002 to February 2006; VM-A5 confirms DGS20 is continuous from 1999 through `duk
yc`. Nothing is spliced: a class enters on its proxy's first bar plus warm-up and is
absent before. The ETF-proxied classes carry volatility, covariance and the
reverse-optimization implied return (§8.8), labelled as implied, never as a CMA.

### 8.2 US equity: building blocks (Grinold and Kroner 2002)

Over the aggregate members (§4.2) at month-end t, statements as known at t:

| Block | Definition | SF1 line item (`ref.statement_line_item`) |
|---|---|---|
| Dividend yield DY_t | −∑ DIV_i / ∑ MC_i | `cash_flow.dividends_paid` (`ncfdiv`; outflow negative) |
| Net buyback yield NBY_t | −∑ NEI_i / ∑ MC_i | `cash_flow.net_equity_issuance` (`ncfcommon`; buyback negative) |
| Earnings, for EY | ∑ NI_i | `income.net_income_common` (`netinccmn`) |

DIV, NEI and NI are trailing-twelve-month sums of the four latest fiscal quarters known at
t, the latest ending at most `ttm_max_age_months` (15) before t: fu's written TTM rule,
re-implemented and checked against fu's at VM-A5. Non-USD reporters are excluded (no FX in
fafnir), counted. A block whose members with a value hold less than `cma_min_cap_coverage`
(0.90) of the members' cap is refused; numerator and denominator cover the same members.

**Fixed assumptions**, stated in every CMA table as assumptions, not data, set by the
owner at VM-A5, each change a new model version: π, inflation, `cma_inflation` = 0.025,
and g, real growth of **aggregate** earnings (the share count is in NBY),
`cma_real_growth` = 0.020 — **both PLACEHOLDERS, not recommendations**.

**Valuation.** fafnir holds no CPI, so the earnings yield uses **nominal** ten-year
average earnings, scaled to the total-return index as in Jivraj and Shiller's total-return
CAPE (fafnir has total returns, not a price-only index): EY_m = ∑ NI / ∑ MC at month-end
m; e_m = EY_m · I_m, I the input market's total-return index; EY10_t = mean(e over the
last 120 month-ends) / I_t (`ey_window_months`); the long-run level EY*_t = exp(mean of ln
EY10 over all month-ends ≤ t), needing `ey_lr_min_months` (60) values; reversion linear in
logs over T_rev = `ey_reversion_years` (10): ln EY_T = ln EY10_t + min(1, Y/T_rev)(ln
EY*_t − ln EY10_t). The annualized term v_Y = (1/Y) ln(EY10_t / EY_T) = (min(1,
Y/T_rev)/Y) ln(EY10_t / EY*_t) is negative when the market is expensive.

```text
μ_Y = ln(1 + DY_t) − ln(1 − NBY_t) + ln(1 + g) + ln(1 + π) + v_Y
```

the Grinold–Kroner identity in logs, exact under constant yields, growth and share-count
change. Two totals are stored: **full** and **ex-valuation** (without v_Y). SF1 knowledge
starts about 1999, so EY10 exists from about 2009 and EY* from about 2014: before then the
full total is refused (`valuation_history_short`) and the ex-valuation total covers every
origin. EY* comes from at most one or two post-1999 regimes, and nominal averaging lags
current earnings by about five years of nominal growth; sharing the definition, the
long-run level cancels that bias only insofar as nominal growth was steady (§14). **Size
buckets** get their blocks and EY10 as descriptive estimates but **no total**: migration
between buckets makes a bucket's earnings growth unidentifiable, and an invented growth
per bucket would be a fudge.

### 8.3 Treasuries: yield and roll-down (an approximation)

For key maturity M, from the curve as known at t, interpolated linearly in maturity
between the DGS tenors present: y_M the bond-equivalent par yield, y_cc = 2 ln(1 + y_M/2),
D_M = (1/y_M)(1 − (1 + y_M/2)^{−2M}) the modified duration of a semiannual par bond, and
RD_M = D_M (y_M − y_{M−1}) the gain from ageing a year down an unchanged curve. μ_Y = y_cc
+ RD_M for every Y, **labelled an approximation**: static curve, no convexity, no change
of duration; the yield-only figure is shown beside it. **Monthly returns** (for volatility
and covariance): a par bond with coupon y_{M,m−1} repriced at month-end m at the
interpolated yield for maturity M − 1/12, semiannual discounting with fractional periods,
accrued coupon included; return = dirty price − 1 (after Swinkels 2019).

### 8.4 Cash

r₀ = ln(1/P_t) · 365/91 from the DTB3 rate in force at t (§7.1), reverting exponentially
to r_LR with time constant τ_c: μ_Y = r_LR + (r₀ − r_LR)(τ_c/Y)(1 − e^{−Y/τ_c}), with r_LR
= `cma_cash_long_run` = 0.030 and τ_c = `cma_cash_tau_years` = 2.0 — **PLACEHOLDERS for
the owner at VM-A5**. The matching-maturity DGS yield is shown beside it. Cash's monthly
return is ∏(1 + `rf_return`) − 1.

### 8.5 Long-horizon volatility

US equity and the ETF proxies: V_t(h) at 756, 1,260 and 2,520 sessions by §6.6, from the
GJR-skew-t series as served (fallback rows take φ_d = `phi_cap`), with V̄ over an
expanding window and no peer; at these horizons w_k ≥ 0.75, so the figure is mostly the
long-history variance with the current state decaying into it. Treasury buckets and cash:
12 × the sample variance of monthly log returns, expanding. s²_Y = 252 · V_t(h)/h. No
serial correlation over years is assumed (§14).

### 8.6 Geometric, arithmetic and bands

G_Y and A_Y per §2.7. **Bands**, two kinds, never merged: **outcome bands**, the quantiles
of the realized annualized geometric return if the CMA were exactly right under iid
lognormal returns, Q_p = exp(μ_Y + z_p s_Y/√Y) − 1 for p ∈ {0.05, 0.25, 0.75, 0.95}
(`cma_band_probs`: central 50% and 90%), which describe randomness, not uncertainty about
μ_Y; and **assumption bands**, the range of G_Y as π and g each move by
±`cma_assumption_band` (0.01) and the valuation term runs from none to full, with the
setting behind each end.

### 8.7 Asset-class covariance

Over the classes present at t except cash (the risk-free asset), from monthly log total
returns, annualized ×12. A class with fewer than `cov_min_months` (60) returns is excluded
and listed; the window is common, from the latest inception among those included.

- **Ledoit–Wolf (2004), constant correlation, the benchmark (ADR 0003):** demeaned returns
  y, sample S (divisor T), mean sample correlation r̄, target f_ii = s_ii, f_ij = r̄√(s_ii
  s_jj); Σ̂_LW = δ*F + (1 − δ*)S, δ* = max(0, min(1, (π̂ − ρ̂)/(γ̂T))) with π̂ = ∑_{ij}
  (1/T)∑_t (y_it y_jt − s_ij)², γ̂ = ∑_{ij} (f_ij − s_ij)², ρ̂ = ∑_i π̂_ii + ∑_{i≠j}
  (r̄/2)(√(s_jj/s_ii) θ̂_ii,ij + √(s_ii/s_jj) θ̂_jj,ij), θ̂_ii,ij = (1/T)∑_t (y_it² −
  s_ii)(y_it y_jt − s_ij).
- **EWMA, the challenger:** finite-window and normalized, so no seed: Σ̂_E = ∑_{j<T} λ_m^j
  y_{t−j} y′_{t−j} / ∑_{j<T} λ_m^j, demeaned with the same weights, λ_m =
  `cov_ewma_lambda` = 0.97 (RiskMetrics monthly; half-life about 23 months).
- **PSD, refused not repaired:** in float64 the symmetrized matrix needs λ_min ≥
  −`psd_tol` · λ_max (10⁻¹²) and every variance > 0; otherwise it is refused for the
  origin, counted, never eigenvalue-clipped.

Its diagonal and §8.5's volatilities are different estimates; their ratio is reported.

### 8.8 Reverse-optimization cross-check

Π = δ_RO Σ̂_LW w_ref, the annual arithmetic excess returns that make the reference weights
mean-variance optimal (Black and Litterman 1992; He and Litterman 1999). `ro_delta` (2.5)
and `ro_reference_weights` are **PLACEHOLDERS for the owner at VM-A5**: fafnir has no
asset-class market caps. Absent classes are dropped and the weights renormalized,
disclosed. Π is reported **beside** each class's A_Y − A_cash, never in its place, with
the CMA's own implied δ, (A_equity − A_cash)/s²_equity.

## 9. Scoring and evaluation

### 9.1 Realized targets

For origin t and horizon h, from sessions t+1 … t+h:

- **Variance:** RV^sq = ∑ x² over the window's valid one-session returns, and the range
  proxy RV^rg = ∑ (o² + GK) where every such bar has a range (§6.8). Gap returns are
  excluded (§3.3), and the forecast is restricted to the same sessions: V^c = ∑_{k
  covered} σ²_{t+k|t}, or n_c V_HAR(h)/h. A window whose covered sessions are below
  `target_min_coverage` (0.90) of h is refused (`gap_in_window`), counted.
- **Return:** the cumulative log total return over the window, every bar's return
  including gaps, and its excess form.
- **A delisting in the window:** if the last bar falls inside it, fu's imputed return
  (`return_imputed`) is one more return, whatever its landing session, and nothing
  follows; for variance its square stands for the sessions after the last bar, which then
  count as covered. **Pending** until fu's value is loaded. A closing fund or ETF gets
  zero after its last bar; another uncovered security is refused, counted. Aggregates use
  the target aggregate (§4.3).
- **Long horizons:** the realized annualized log return over Y years and the realized
  volatility from monthly returns.

### 9.2 Maturity and the pending rule

A target is built only by a `norn score` run with as-of ≥ t+h and t+h loaded (invariant 9;
earlier refuses, exit 4). Status `scored`, `pending` (re-examined by every later run;
accuracy recomputed when it resolves) or `refused` (with reason). Every accuracy row
carries the three counts; live and backfilled are never pooled.

### 9.3 Volatility measures

- **QLIKE** (Patton 2011): L_Q = RV/σ̂² − ln(RV/σ̂²) − 1, reported where RV > 0; model
  comparisons use L_Q′ = ln σ̂² + RV/σ̂², which differs by a term common to both models
  and exists at RV = 0. QLIKE and MSE = (RV − σ̂²)² are robust to proxy noise in Patton's
  sense; QLIKE is primary.
- **Mincer–Zarnowitz** (1969): RV = c₀ + c₁σ̂² + e, in levels and logs; HAC Wald test of
  c₀ = 0, c₁ = 1.
- **Bias statistic:** b = standard deviation of z = X(h)/√V(h) over non-overlapping
  origins, X(h) the window's cumulative excess log return; 1 ± √(2/T) (Menchero, Wang and
  Orr 2012).
- **Diebold–Mariano** (1995): per origin, the cross-sectional mean d̄_t of L_Q′(A) −
  L_Q′(B) over securities both models scored (absorbing cross-sectional correlation); DM =
  mean(d̄)/√(Ω̂_NW/T), Newey–West (1987) with Bartlett kernel and lag ℓ = max(ℓ_min,
  ⌊4(T/100)^{2/9}⌋) (Newey and West 1994), with the Harvey–Leybourne–Newbold (1997)
  correction and t_{T−1} critical values.
- **HAC lag floor ℓ_min** = the number of origin steps over which target windows overlap:
  h − 1 for daily origins, ⌈h/21⌉ − 1 for month-end origins. This is ADR 0007's "at least
  h − 1 lags" in units of the origin grid, passed explicitly (the generic layer has no
  default) and recorded.

### 9.4 VaR and ES backtests

Hits I_t = 1{X_{t+1} < −VaR_t}, N of T (ten-day on non-overlapping origins). **Kupiec
(1995):** LR_POF = −2 ln[(1−a)^{T−N} a^N] + 2 ln[(1−N/T)^{T−N}(N/T)^N] ~ χ²(1).
**Christoffersen (1998):** independence from the hit transition counts, χ²(1); conditional
coverage LR_POF + LR_ind, χ²(2). **ES, Acerbi–Székely Z2 (2014):** Z2 = ∑ X_{t+1} I_t/(T a
ES_t) + 1, zero under the null and negative when ES understates the tail; p-value
simulated under each origin's forecast distribution (`es_sim_draws` 10,000, seed
recorded). **PIT:** u_t = F_t(x_{t+1}); Kolmogorov–Smirnov against U(0,1); **Berkowitz
(2001):** y_t = Φ⁻¹(u_t), AR(1) y_t − μ = ϱ(y_{t−1} − μ) + e_t, LR of (μ, σ², ϱ) = (0, 1,
0), χ²(3).

### 9.5 Return measures

On month-end origins, forecast M̂ and realized cumulative log return y:

- **R²_OS** (Campbell and Thompson 2008) = 1 − ∑(y − M̂)²/∑(y − M̂_base)², baseline
  stated: zero excess (§7.4) for each benchmark; the James–Stein benchmark for the
  CAPM-implied and for Phase B.
- **Clark–West (2007)**, baseline nested in the model: f = (y − M̂_base)² − [(y − M̂)² −
  (M̂_base − M̂)²], one-sided HAC t-test of mean f > 0; for a non-nested pair (CAPM
  against James–Stein) DM on squared errors beside it.
- **MSFE, MAE**; **IC and rank IC** (cross-sectional Pearson and Spearman of forecast and
  realized excess per origin), mean with a HAC t-statistic, and **decay** over the k-th
  following non-overlapping window, k = 1 … 4.
- **Hit rate** of the sign of excess, **Pesaran–Timmermann** (1992): PT = (P̂ −
  P*)/√(V̂(P̂) − V̂(P*)), P* = p_y p_x + (1 − p_y)(1 − p_x).
- **Interval coverage** of M̂ ± z·sd for z ∈ {1, 1.96} against 0.683 and 0.95.

### 9.6 Long horizons

CMAs and 3–10-year volatility are scored on rolling month-end vintages: errors, mean error
and RMSE, with Newey–West (lag 12Y − 1) and Hansen–Hodrick (1980) errors **reported
without significance claims** (a ten-year target from 2001 has about two independent
observations by 2026), against the trailing figure over the previous Y years (or since
inception, labelled).

### 9.7 Slices

- **Regime:** the input market's 63-session volatility at t (§5.2) ranked against its own
  history to t, expanding: **crisis** at or above the `regime_crisis_pctile` (0.80)
  quantile, **calm** below, **unclassified** with fewer than 252 values.
- **Size:** the bucket at t; `no_bucket` for ETFs and funds. **Liquidity:** month-end
  quintile of 63-session median dollar volume (`close_raw` × `volume`); `no_volume` for
  NAV-only funds. **Sector** once §4.4 allows.
- Also provenance, `input_dq` and fallback (with, without).

Grain: model × series × horizon × level × slice × month of origin, stored as aggregates,
never per forecast (ADR 0007).

### 9.8 The promotion rule

The sample is every out-of-sample origin from 2001-01-02, as served (fallback rows
included; fit-only beside). A volatility challenger beats EWMA at a level and horizon when
(1) its mean QLIKE is lower; (2) the one-sided DM test rejects at `promote_alpha` (0.05);
(3) its mean QLIKE is lower in at least `promote_slice_share` (0.70) of the regime × size
cells (2 × 5 for securities, 2 for aggregates) with at least `promote_slice_min_origins`
(24) origin months; and (4) in no cell is it worse with one-sided DM p < 0.05. A return
model beats its baseline when R²_OS > 0 and Clark–West p < 0.05, with (3)–(4) on squared
error. Covariance and CMAs are reported, not tested (ADR 0003). The owner decides at G3
and G6; the rule is evidence, not a switch. These numbers are evaluation configuration,
outside the model hash.

## 10. Model-fit diagnostics

Per fit, in `norn.evaluation.model`, on z_s = ε_s/σ_s over the fit window: **Ljung–Box**
(1978) on z and z² at `lb_lags` {10, 22}, Q = T(T+2)∑_{j≤L} ρ̂_j²/(T − j) against χ²(L)
with no correction for estimated parameters (stated; autocorrelation in z also questions
§2.5); **ARCH-LM** (Engle 1982), T·R² of z² on 5 lags, χ²(5); **Engle–Ng** (1993) sign and
size bias, z² on 1{z_{s−1}<0}, 1{z_{s−1}<0}z_{s−1} and 1{z_{s−1}≥0}z_{s−1}, three t-tests
and the joint χ²(3); **KS** on the PIT of z; **parameter checks:** positivity, φ and
half-life ln ½/ln φ, ν > 2 (ν > 4 reported), |ζ|, convergence and iterations, and the
condition number of the correlation matrix of arch's parameter covariance. **Across
fits:** convergence and fallback rates by reason; distributions of φ, κ and ν; parameter
change between refits; HAR coefficient signs; the `persistence_capped` share;
term-structure consistency where stored and derived horizons coexist. **Nyblom** (1989):
deferred (ADR 0003).

Stored as aggregates by model × level × month (rejection rates, quantiles); per fit only
for aggregates and asset classes. Thresholds live in `DiagnosticsConfig`, outside the
model hash and inside the run id (ADR 0007), set at VM-A8 and reviewed at G3.

## 11. Look-ahead controls

### 11.1 Nothing selected on the full sample

Orders, distributions, windows, λ, the cap and blend, the shrinkage floors and every CMA
assumption are fixed before any forecast is evaluated; no security's model is chosen by
its own full-history fit. Peer statistics, breakpoints, β priors, regime percentiles and
long-run levels are computed at each origin from inputs usable then (§3.5).

### 11.2 Changing a number after looking

The pilot (G3) is a look at out-of-sample results. If a hashed parameter changes after it,
that is a new model version whose pilot origins are labelled **in-sample** in every
accuracy report, and promotion (§9.8) is judged outside them.

### 11.3 The leakage test

For an origin t*, perturb every input dated after t*: returns and ranges, rates, curve
vintages, statement versions with `known_from` > t*, universe and delisting events, fu's
imputed returns. Every output with origin ≤ t* and every target whose window ends by t*
must be byte-identical; an injected look-ahead (a fit window ending at t* + 1) must fail
the test. A new input path joins the test in the same commit.

### 11.4 Residual look-ahead, known and stated

Instrument type, fund flags, currency and exchange are current-only before fafnir ADR
0030's first snapshot (2026), so coverage and aggregate membership read today's values.
Prices are not bitemporal; pre-framework DQ flags are today's; risk-free vintages are
`estimated`; statement restatements before fafnir's 2026 SF1 backfill are dated to it;
fu's delisting return uses reasons recorded later, in targets only.

## 12. Phase B outline

Each item is **to be specified in its ADR at VM-B0**, once fu's M9 is loaded; nothing here
binds those ADRs.

- **F(h) (VM-B1):** per-factor EWMA and GARCH-family variances on fu's factor returns with
  §6.5–6.6's term structure, a correlation model (EWMA; DCC deferred), F(h) = D(h)^½ C
  D(h)^½ with C held over the horizon, PSD checked; benchmark fu's F × h.
- **Specific variance (VM-B2):** EWMA, GARCH and HAR on fu's specific returns, fu's
  structural fallback for short histories; s²(h) by §6.
- **Composed variance:** x′F(h)x + s²(h), fu's exposures at the origin held over the
  horizon (drift stated); primary only where it beats the univariate models (§9.8).
- **Factor premia and factor-implied returns (VM-B3):** per-factor premia (shrunk
  pure-factor means, or zero, by family), x′π(h), scored against §7 by R²_OS and
  Clark–West.
- **ETF look-through (VM-B5):** N-PORT units, refused below 95% covered weight, w′Dw plus
  a stated residual; returns-based exposures as cross-check and before 2019.

## 13. Phase C outline

Each a new version of `us_cma_v1` or `us_vol_v1`, read by vintage, in its own ADR:
**VM-C1** breakeven and survey inflation replace `cma_inflation`; **VM-C2** VIX as the
market's volatility benchmark (VIX² scaled to h, scored with its variance risk premium in
it) and as a HAR regressor; **VM-C3** real-growth inputs replace `cma_real_growth`.

## 14. Known limitations

**From the master roadmap:** prices are not bitemporal (live and backfilled accuracy
reported apart); DQ flags before the DQ framework are today's queue; risk-free vintages
are all `estimated`; delisting returns are fu's imputation, pending until loaded, and a
closing fund is assumed liquidated at NAV; fund attributes are point in time only from
2026; sector aggregates wait on fafnir ADR 0028; asset-class proxies start between 2001
and 2007, nothing is spliced and absent classes are listed; CMA inflation and real growth
are fixed until Phase C; long horizons are a track record without significance; ten-day
VaR and ES scale the one-day distribution; the reverse-optimization check uses stated
weights; NAV bars have no range; arima-garch has no GJR; no origin before 2001-01-02.

**Added by this methodology:** horizon aggregation assumes serially uncorrelated daily
returns, and long horizons no mean reversion over years (§2.5, §8.5); the input
aggregates omit delisting returns, which targets include (§4.3); the fit concatenates
returns across gaps while the filter respects them (§6.3–6.4); arch's GJR stationarity
bound uses ½, so some fits it accepts fall back as non-stationary under κ (§6.7); three
range estimators omit the overnight move, all are biased low by discrete sampling, and
aggregates have none (§5.4); HAR is thin at short histories (§6.8); predictive standard
deviations exclude parameter uncertainty (§7.5); the CAPM's log conversion assumes
lognormal returns and Vasicek's prior is a little wide (§7.3); return benchmarks
condition on survival through their window (§7.2); in the building blocks,
`dividends_paid` includes preferred and other distributions, `net_equity_issuance`
misses stock-financed dilution and may include preferred (confirmed at VM-A5), non-USD
reporters are excluded, and the valuation term starts about 2014 with a long-run level
from a short post-1999, nominal history (§8.2); Treasuries assume a static curve, no
convexity and constant-maturity par yields, with a 20-year long bucket (§8.3); variance
targets with gaps below 90% coverage are refused, slightly under-representing halted
securities, counted (§9.1); the curve read has no lineage block today (§3.1).

## 15. References

- Acerbi, C. and Székely, B. (2014). Backtesting expected shortfall. *Risk*, December.
- Berkowitz, J. (2001). Testing density forecasts, with applications to risk management. *Journal of Business & Economic Statistics* 19(4), 465–474.
- Black, F. and Litterman, R. (1992). Global portfolio optimization. *Financial Analysts Journal* 48(5), 28–43.
- Bollerslev, T. (1986). Generalized autoregressive conditional heteroskedasticity. *Journal of Econometrics* 31(3), 307–327.
- Bollerslev, T. (1987). A conditionally heteroskedastic time series model for speculative prices and rates of return. *Review of Economics and Statistics* 69(3), 542–547.
- Campbell, J. Y. and Thompson, S. B. (2008). Predicting excess stock returns out of sample: can anything beat the historical average? *Review of Financial Studies* 21(4), 1509–1531.
- Christoffersen, P. F. (1998). Evaluating interval forecasts. *International Economic Review* 39(4), 841–862.
- Clark, T. E. and West, K. D. (2007). Approximately normal tests for equal predictive accuracy in nested models. *Journal of Econometrics* 138(1), 291–311.
- Corsi, F. (2009). A simple approximate long-memory model of realized volatility. *Journal of Financial Econometrics* 7(2), 174–196.
- Diebold, F. X. and Mariano, R. S. (1995). Comparing predictive accuracy. *Journal of Business & Economic Statistics* 13(3), 253–263.
- Efron, B. and Morris, C. (1975). Data analysis using Stein's estimator and its generalizations. *Journal of the American Statistical Association* 70(350), 311–319.
- Engle, R. F. (1982). Autoregressive conditional heteroscedasticity with estimates of the variance of United Kingdom inflation. *Econometrica* 50(4), 987–1007.
- Engle, R. F. and Ng, V. K. (1993). Measuring and testing the impact of news on volatility. *Journal of Finance* 48(5), 1749–1778.
- Garman, M. B. and Klass, M. J. (1980). On the estimation of security price volatilities from historical data. *Journal of Business* 53(1), 67–78.
- Glosten, L. R., Jagannathan, R. and Runkle, D. E. (1993). On the relation between the expected value and the volatility of the nominal excess return on stocks. *Journal of Finance* 48(5), 1779–1801.
- Grinold, R. C. and Kroner, K. F. (2002). The equity risk premium: analyzing the long-run prospects for the stock market. *Investment Insights* 5(3), Barclays Global Investors.
- Hansen, B. E. (1994). Autoregressive conditional density estimation. *International Economic Review* 35(3), 705–730.
- Hansen, L. P. and Hodrick, R. J. (1980). Forward exchange rates as optimal predictors of future spot rates: an econometric analysis. *Journal of Political Economy* 88(5), 829–853.
- Harvey, D., Leybourne, S. and Newbold, P. (1997). Testing the equality of prediction mean squared errors. *International Journal of Forecasting* 13(2), 281–291.
- He, G. and Litterman, R. (1999). The intuition behind Black–Litterman model portfolios. Goldman Sachs Investment Management Research.
- James, W. and Stein, C. (1961). Estimation with quadratic loss. *Proceedings of the Fourth Berkeley Symposium on Mathematical Statistics and Probability* 1, 361–379.
- Jivraj, F. and Shiller, R. J. (2017). The many colours of CAPE. Yale International Center for Finance working paper.
- J.P. Morgan and Reuters (1996). *RiskMetrics — Technical Document*, 4th edition.
- Kupiec, P. H. (1995). Techniques for verifying the accuracy of risk measurement models. *Journal of Derivatives* 3(2), 73–84.
- Ledoit, O. and Wolf, M. (2004). Honey, I shrunk the sample covariance matrix. *Journal of Portfolio Management* 30(4), 110–119.
- Ljung, G. M. and Box, G. E. P. (1978). On a measure of lack of fit in time series models. *Biometrika* 65(2), 297–303.
- McNeil, A. J. and Frey, R. (2000). Estimation of tail-related risk measures for heteroscedastic financial time series: an extreme value approach. *Journal of Empirical Finance* 7(3–4), 271–300.
- McNeil, A. J., Frey, R. and Embrechts, P. (2015). *Quantitative Risk Management: Concepts, Techniques and Tools*, revised edition. Princeton University Press.
- Menchero, J., Wang, J. and Orr, D. J. (2012). Improving risk forecasts for optimized portfolios. *Financial Analysts Journal* 68(3), 40–50.
- Mincer, J. and Zarnowitz, V. (1969). The evaluation of economic forecasts. In J. Mincer (ed.), *Economic Forecasts and Expectations*, NBER, 3–46.
- Newey, W. K. and West, K. D. (1987). A simple, positive semi-definite, heteroskedasticity and autocorrelation consistent covariance matrix. *Econometrica* 55(3), 703–708.
- Newey, W. K. and West, K. D. (1994). Automatic lag selection in covariance matrix estimation. *Review of Economic Studies* 61(4), 631–653.
- Nyblom, J. (1989). Testing for the constancy of parameters over time. *Journal of the American Statistical Association* 84(405), 223–230.
- Parkinson, M. (1980). The extreme value method for estimating the variance of the rate of return. *Journal of Business* 53(1), 61–65.
- Patton, A. J. (2011). Volatility forecast comparison using imperfect volatility proxies. *Journal of Econometrics* 160(1), 246–256.
- Pesaran, M. H. and Timmermann, A. (1992). A simple nonparametric test of predictive performance. *Journal of Business & Economic Statistics* 10(4), 461–465.
- Rogers, L. C. G. and Satchell, S. E. (1991). Estimating variance from high, low and closing prices. *Annals of Applied Probability* 1(4), 504–512.
- Sheppard, K. *arch*: ARCH models and other tools for financial econometrics in Python. Software; the version is pinned by ADR 0002 (9.0.0 in spikes S1/S2).
- Sortino, F. A. and van der Meer, R. (1991). Downside risk. *Journal of Portfolio Management* 17(4), 27–31.
- Swinkels, L. (2019). Treasury bond return data starting in 1962. *Data* 4(3), 91.
- Vasicek, O. A. (1973). A note on using cross-sectional information in Bayesian estimation of security betas. *Journal of Finance* 28(5), 1233–1239.
- Yang, D. and Zhang, Q. (2000). Drift-independent volatility estimation based on high, low, open, and close prices. *Journal of Business* 73(3), 477–491.

## Appendix A: Version-1 parameters

The contents of each model's configuration. **Scope:** `def` — a realized-estimate or
target definition (`definition_version`); `vol`, `ret`, `cma` — in the hash of
`us_vol_v1`, `us_ret_v1`, `us_cma_v1`; `eval` — evaluation configuration, outside every
model hash. A change to any `def` or model-scoped value is a new definition or model
version (ADR 0008). **PLACEHOLDER** marks a value the owner sets at VM-A5; it is not a
recommendation and is never published as one.

| Name | Value | Scope | Where used | Rationale |
|---|---|---|---|---|
| `calendar` | XNYS | all | §2 | the master's convention |
| `sessions_per_year` | 252 | all | §2.6 | the master's convention |
| `realized_start` | 1999-01-04 | def | §5 | first panel and rate session (Q6) |
| `forecast_origin_start` | 2001-01-02 | vol, ret, cma | §6.9 | survivorship floor plus two years' warm-up (Q6) |
| `return_screen_upper` | 5.0 | def, vol, ret | §3.2 | fu's screen; one rule across the ecosystem |
| `min_valid_fraction` | 0.90 | def | §4.1, §5 | refuse a window mostly missing rather than estimate from scraps |
| `stale_run_max` | 10 sessions | vol | §3.4 | ten exact zero returns in a row is a stale price, not a quiet stock |
| `gap_recent_sessions` | 5 | vol | §3.3 | a week after a gap the unseen move may still matter |
| `trailing_return_months` | 1, 3, 6, 12, 36, 60 | def | §5.1 | the catalog |
| `cc_vol_windows` | 21, 63, 252 | def | §5.2 | the catalog |
| `range_vol_windows` | 21, 63 | def | §5.4 | the catalog |
| `semidev_windows` | 63, 252 | def | §5.5 | the catalog leaves windows open; one quarter and one year |
| `ewma_lambda` | 0.94 | def, vol | §5.3, §6.2 | RiskMetrics daily; the catalog's value |
| `ewma_seed_n` | 63 | def, vol | §5.3 | the EWMA history floor (Q6) |
| `yz_alpha` | 1.34 | def | §5.4 | Yang–Zhang's k = 0.34/(α + (n+1)/(n−1)) |
| `history_min_ewma_har` | 63 | vol | §4.1 | Q6 |
| `history_min_garch` | 504 | vol | §4.1, §6.9 | Q6, Q8 |
| `history_min_returns` | 252 sessions, 12 months | ret | §4.1, §7 | ADR 0004 |
| `fit_window_max` | 2,520 sessions | vol | §6.9 | Q8 |
| `refit_schedule` | each month-end | vol | §6.9 | Q8 |
| `arch_version` | pinned by ADR 0002 | vol | §6.3 | determinism; an upgrade may be a new version |
| `garch_mean` | ConstantMean, joint | vol | §6.3 | §6.3's reasons |
| `fit_scale` | 100 | vol | §6.3 | optimizer conditioning; converted back exactly |
| `backcast` | arch's: 75 residuals, weights 0.94^j | vol | §6.3 | as used in the likelihood; confirmed at VM-A4 |
| `fit_maxiter` | 1,000 | vol | §6.3 | ample against S4's 0.2–0.4% non-convergence; confirmed at VM-A4 |
| `kappa_tol` | 10⁻¹⁰ absolute | vol | §6.5, §6.11 | far below float32 storage precision |
| `nu_min_accept` | 2.10 | vol | §6.7 | within 0.05 of arch's 2.05 bound is a boundary solution |
| `zeta_max_accept` | 0.99 | vol | §6.7 | arch's bound is ±1 |
| `omega_min` | 10⁻¹² (decimal²) | vol | §6.7 | V_L of zero is not a model |
| `fallback_max_age_months` | 3 | vol | §6.7 | ADR 0005 (proposed there) |
| `phi_cap` | 0.995 | vol, cma | §6.6 | half-life 138 sessions; removes S2's worst regime from long horizons |
| `blend_start_h` | 63 | vol, cma | §6.6 | the master: cap and blend above 63 |
| `blend_delta` | 0.998 | vol, cma | §6.6 | blend half-life 346 sessions: w = 0.32 at 1 y, 0.75 at 3 y, 0.99 at 10 y |
| `shrink_lr_min` | 0.20 | vol, cma | §6.10 | sampling error understates the error of a long-run level |
| `kurtosis_clamp` | [3, 30] | vol | §6.10 | keeps the sampling-variance estimate finite and not below Normal |
| `lr_window_security` | the fit window (≤ 2,520) | vol | §6.10 | the same history the fit uses |
| `lr_window_aggregate` | expanding from first return | vol, cma | §6.10, §8.5 | long horizons want all history |
| `peer_group` | size bucket (sector after ADR 0028) | vol, ret | §6.10, §7.2 | Q6 |
| `har_lags` | 1, 5, 22 | vol | §6.8 | Corsi (2009) |
| `har_horizons` | 1, 5, 21 daily; 63, 126, 252 month-end | vol | §6.8 | fafnir ADR 0032 |
| `har_min_obs` | 40 rows | vol | §6.8 | ten rows per coefficient |
| `har_cond_max` | 10¹² | vol | §6.8 | a singular design is refused, not solved |
| `har_degenerate_switch` | 0.10 | vol | §6.8 | one consistent proxy per window |
| `var_levels` | a = 0.05, 0.01 | vol | §6.11 | the catalog |
| `var_horizons` | 1, 10 sessions | vol | §6.11 | the catalog |
| `size_buckets` | 5, count quintiles, month-end | vol, ret, cma | §4.3 | Q6 |
| `js_window_months` | 60 | ret | §7.2 | the catalog |
| `js_intensity_min`, `js_intensity_max` | 0.50, 1.00 | ret | §7.2 | own history never carries more than half the weight |
| `beta_window_months` | 60 | ret | §7.3 | the catalog |
| `erp_cma_horizon` | 3 years, ex-valuation | ret | §7.3 | the shortest CMA horizon; one definition over the whole backfill |
| `return_sd_source` | `us_vol_v1` GARCH-t as served | ret | §7.5 | fixed, not "the promoted model" |
| `return_horizons` | 21, 63, 126, 252 | ret | §7 | the catalog |
| `cma_horizons` | 3, 5, 10 years | cma | §8 | the catalog |
| `cma_inflation` | 0.025 **PLACEHOLDER** | cma | §8.2 | owner at VM-A5; Phase C replaces it |
| `cma_real_growth` | 0.020 **PLACEHOLDER** | cma | §8.2 | owner at VM-A5; aggregate, not per share |
| `cma_min_cap_coverage` | 0.90 | cma | §8.2 | a block from a tenth of the market is refused |
| `ttm_max_age_months` | 15 | cma | §8.2 | fu's rule, re-implemented |
| `ey_window_months` | 120 | cma | §8.2 | the ten-year average of CAPE |
| `ey_lr_min_months` | 60 | cma | §8.2 | a long-run level from fewer than five years is refused |
| `ey_reversion_years` | 10 | cma | §8.2 | full reversion over the longest horizon |
| `treasury_key_maturities` | 2, 5, 20 years | cma | §8.3 | three duration buckets; DGS30's 2002–2006 gap avoided |
| `cma_cash_long_run` | 0.030 **PLACEHOLDER** | cma | §8.4 | owner at VM-A5 |
| `cma_cash_tau_years` | 2.0 **PLACEHOLDER** | cma | §8.4 | owner at VM-A5 |
| `cma_band_probs` | 0.05, 0.25, 0.75, 0.95 | cma | §8.6 | central 50% and 90% outcome bands |
| `cma_assumption_band` | ±0.01 | cma | §8.6 | one point on π and g |
| `cov_min_months` | 60 | cma | §8.7 | the brief's minimum; fewer is excluded and disclosed |
| `cov_ewma_lambda` | 0.97 monthly | cma | §8.7 | RiskMetrics monthly; half-life about 23 months |
| `psd_tol` | 10⁻¹² relative | cma | §8.7 | float64 noise, not a repair |
| `ro_delta` | 2.5 **PLACEHOLDER** | cma | §8.8 | He and Litterman's value; owner at VM-A5 |
| `ro_reference_weights` | US equity 0.40, intl developed 0.15, emerging 0.05, Treasuries 0.05 / 0.10 / 0.05 (short / intermediate / long), IG credit 0.10, high yield 0.03, TIPS 0.03, REITs 0.02, commodities 0.02 — **PLACEHOLDER** | cma | §8.8 | owner at VM-A5; fafnir has no class market caps |
| `target_min_coverage` | 0.90 | def | §9.1 | a variance target mostly missing is refused |
| `es_sim_draws` | 10,000, seed recorded | eval | §9.4 | Z2 p-values |
| `lb_lags` | 10, 22 | eval | §10 | two weeks and a month |
| `archlm_lags` | 5 | eval | §10 | one week |
| `regime_crisis_pctile` | 0.80 | eval | §9.7 | the top fifth of market volatility, walk-forward |
| `regime_min_values` | 252 | eval | §9.7 | a percentile needs a year of values |
| `promote_alpha` | 0.05 | eval | §9.8 | one-sided |
| `promote_slice_share` | 0.70 | eval | §9.8 | consistent, not one regime's luck |
| `promote_slice_min_origins` | 24 months | eval | §9.8 | a cell too small to judge does not vote |
