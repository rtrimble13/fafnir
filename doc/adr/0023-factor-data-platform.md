# ADR 0023: A factor data platform: a Barra-style daily cross-sectional model, stored with lineage

- Status: Accepted
- Date: 2026-12-02
- Implemented by: migration 0049 (the `factor` schema, fafnir 3.13.0); the rest not
  yet. Milestones M2, M6 and M7 of the
  [factor platform roadmap](../plans/factor-platform-roadmap.md)
- Supersedes: phase 2 of [duk-screen.md](../plans/duk-screen.md) (`mart.fn_price_factors`
  and `mart.price_factor_panel`), which is not built. Migration number 0049 is no
  longer reserved for it.
- Related: [ADR 0019](0019-derived-metrics-not-vendor-metrics.md) (the fundamental
  panel, which stays), [ADR 0024](0024-factor-storage-postgres-and-parquet.md) (where the data
  lives), [ADR 0025](0025-bulk-point-in-time-panel-reads.md) (how the model reads),
  [ADR 0026](0026-factor-outputs-load-from-run-artifacts.md) (how its outputs
  arrive), the [master roadmap](../plans/operation-fafnir-master-roadmap.md)
- R-IDs: R1, R2, R3, R4, R6, R9

## Context

fafnir holds prices, corporate actions and bitemporal fundamentals for US equities
from 1998, the dead included. The next expansion adds factor data, so that the
warehouse supports trading-strategy research, performance attribution and risk
analysis.

"Factor" has meant three things in this repository, and they need separating:

- An **adjustment factor** (ADR 0001): the multiplier that turns a raw price into an
  adjusted one. Nothing here concerns it.
- The **fundamental panel** (`mart.fundamental_panel`, ADR 0019): about forty
  ratios per security per month-end, such as earnings yield and return on equity.
  These are raw company characteristics. Nothing is standardized, and no return is
  attributed to any of them.
- A **factor model**: a statement that each day's stock returns are explained by a
  small set of common factors, with an estimated return for each factor on each
  day. This is new.

Two families of factor model are in common use. A *time-series* model
(Fama-French) builds portfolios by sorting stocks and regresses each stock's
returns on the portfolios' returns to estimate the stock's exposures. A
*cross-sectional* model (Barra) does the reverse: each stock's exposures are
computed from its characteristics and are taken as given, and one regression across
all stocks on each day estimates that day's factor returns. The requirement is the
second (R1). A third family, *statistical* models, extracts unnamed factors from
the returns themselves by principal components; it is not wanted now.

The model itself is computed outside fafnir, by `fu` (the factor utility,
repository `rtrimble13/fu`). fafnir's part is to supply its inputs, store its
outputs with lineage, check them, and serve them through `duk`.

## Decision

### 1. One model family now, and a field for the next

fafnir stores the outputs of a **Barra-style daily cross-sectional model**. Every
model definition carries a `model_family`. The only family built is `barra_xs`;
`statistical_pca` is a reserved value, so a principal-components model can be added
later as rows, without a schema change.

The first model is `us_equity_v1`: a market factor, about thirty industry factors
and fourteen style factors, estimated every session from 1999-01-04. Its
methodology is `fu`'s to define and is recorded in `fu`'s ADRs; the conventions
that bind fafnir are these:

- **Timing.** Exposures are stamped with the date they are known, the close of
  session t−1, and explain total returns over session t. Nothing dated after t−1
  enters an exposure for t.
- **Units.** Returns are decimals (0.01 is one percent). Exposures are standardized
  scores, dimensionless.
- **Calendar.** `ref.trading_calendar`, the NYSE sessions.

### 2. What fafnir stores

| Output | Grain | Requirement |
|---|---|---|
| Raw descriptor values (the characteristic before any standardization) | security, date, descriptor | R2 |
| Transformed exposure (winsorized, standardized) and neutralized exposure (after the model's orthogonalization) | model, security, date, factor | R2 |
| Industry membership, estimation-universe flag, imputation flags, regression weight | model, security, date | R2 |
| Specific return (the part of a stock's return the factors do not explain) and specific risk forecast | model, security, date | performance and risk attribution |
| Factor returns, with standard error and t-statistic | model, factor, date | R3 |
| Factor covariance matrix | model, date | risk attribution |
| Factor-mimicking index levels | index, date | R4 |
| Regression statistics and diagnostics | model, date; run | R8 |
| The factor registry, model definitions, and one record per run | — | R6, R9 |

Every stored value carries a `run_id`. The run record links to the `fu` version and
git commit, the configuration hash, and the state of each input that was read
(ADR 0025). That chain is the lineage (R6).

### 3. Descriptors are model-independent; exposures are not

A raw descriptor depends only on the factor's definition and the source data. A
transformed exposure also depends on the model's estimation universe and
weighting, and a neutralized exposure on the whole model. So raw descriptors are
stored once, outside any model version, and only the model-dependent values repeat
when a model version is added.

Adding a factor to the library is a registry row and data. It is never a schema
change (R9). Adding a factor to a *model* changes every other factor's estimated
return, because the regression is multivariate, so it creates a new model version
(ADR 0026).

### 4. The fundamental panel stays; the price-factor panel is not built

`mart.fundamental_panel` remains what it is: the screening panel behind `duk fa`
and `duk sc`, month-end, unstandardized. ADR 0019's rule that a metric is defined
once still holds inside it.

`fu` defines every descriptor its models use, from statements and prices, in its
own code under version control. The two are different products: a screen asks for a
company's ratio as a number, a model for a standardized exposure with lineage. A
descriptor that exists in both (book-to-price, say) is tested for agreement at
month-ends, so the two definitions cannot drift apart unnoticed.

The price-factor panel proposed in `duk-screen.md` phase 2 (twelve-month momentum,
volatility, beta, average dollar volume as a materialized view) is superseded.
Those quantities become `fu` descriptors, daily and with lineage, read through the
factor API (ADR 0024, and M7 of the roadmap).

## Consequences

- The warehouse gains a new kind of data, derived by a program outside this
  repository. Its correctness is `fu`'s; its integrity on arrival, its storage and
  its serving are fafnir's.
- Known limits of the inputs become known limits of the model, and are stated in
  the methodology guide: the survivorship floor of 1998 (ADR 0016); delisting
  returns that are imputed, not observed; a market cap that steps at filing dates
  and has no float adjustment; restatement history before 2026 that reads as first
  reported (ADR 0018); and spin-off adjustments that depend on operator rows.
- `equity-screening` 0.2 in alpha-tango, which waited on the price-factor panel,
  now waits on the factor API instead.
- Two prerequisites follow from what the model needs and the warehouse lacks: a
  risk-free rate ([ADR 0027](0027-treasury-rates-from-fred.md)) and a
  point-in-time industry classification
  ([ADR 0028](0028-point-in-time-classification-from-edgar.md)).

## Alternatives considered

- **Extend the fundamental panel into the factor store.** It is a materialized view
  computed in SQL at month-ends. A daily model with standardization, imputation and
  a constrained regression does not belong in SQL, and a view carries no run
  lineage.
- **Build the price-factor panel as planned, and have `fu` read it.** Two
  definitions of momentum and beta, one in SQL and one in `fu`, with only one of
  them versioned alongside the model.
- **Statistical (principal-components) factors as well, now.** Not required; the
  `model_family` field keeps the option at the cost of one column.
- **Monthly exposures and returns.** About a twentieth of the data, but no daily
  attribution and no daily risk forecast.
