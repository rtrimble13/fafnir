# ADR 0004: The coverage universe, the aggregates and the asset classes

- Status: Accepted (G1, 2026-12-06)
- Date: 2026-12-06
- Decided at: G0, 2026-12-06 (memo Q6 option 1; Q11b for funds that close; Q13 for
  ETFs in Phase B)
- Related: [ADR 0003](0003-catalog-benchmarks-and-promotion.md),
  [ADR 0005](0005-walk-forward-cadence-and-fallback.md),
  [ADR 0006](0006-data-in-artifacts-out.md); methodology, the coverage, aggregate and
  asset-class sections; fafnir ADR 0016 (the 1998 survivorship floor), ADR 0028
  (point-in-time SIC), ADR 0030 (estimation-universe attributes), ADR 0040 (point-in-time
  rules for forecasts); fu ADR 0003 (fu's coverage universe)
- RV-IDs: RV1, RV2, RV13, RV15

## Context

Three questions decide what norn forecasts: which securities, which aggregates of
them, and which asset classes for the CMAs. Each must be answered with what was known
on each date, or the panels carry look-ahead into every backtest that reads them.

What fafnir holds (memo Q6, Phase 0 note):

- About 5,300 securities a day in the coverage universe with a market cap, and 14,154
  priced on a sample day in 2024; delisted securities are present from 1998.
- `panel_prices` and the risk-free rate start on 1999-01-04.
- Point-in-time market capitalization, so size buckets can be formed as of each date.
- **Point-in-time SIC is not loaded** (fafnir ADR 0028). Sector aggregates on today's
  classification would be look-ahead.
- Fund attributes from ADR 0030's snapshot are point in time only from 2026.
- Asset-class proxies: US equity from the market aggregate (1999); Treasuries from the
  curve (1999); cash from DTB3; international, credit, TIPS, REITs and commodities
  only from ETFs whose inception falls mostly in 2001–2007.
- Mutual-fund NAV bars have open = high = low = close.

## Decision

### Securities

1. **The coverage universe is common stock, ETFs and funds in fafnir's coverage
   while they trade.** A security enters on its first bar and leaves after its last;
   it is never dropped because it later died. Membership is decided from
   `panel_universe` and `panel_prices` as of each origin, in `norn.universe`, and
   nowhere else.
2. **History requirements**, from the security's first bar:

   | Output | Needs |
   |---|---|
   | Realized estimates | the estimator's own window (21, 63 or 252 sessions; 1–60 months) |
   | EWMA and HAR | 63 sessions |
   | GARCH-t and GJR-skew-t | 504 sessions in the fit window ([ADR 0005](0005-walk-forward-cadence-and-fallback.md)) |
   | Security-return benchmarks | 252 sessions |

   A security short of a requirement gets no value for that output, and the
   shortfall is counted by reason. It never gets a value from a shorter window.
3. **Range-based estimators need a range.** Yang–Zhang and Parkinson read adjusted
   OHLC from `panel_bars` (fafnir ADR 0041), which flags a bar with no range
   (`ohlc_degenerate`) and leaves the decision to norn. norn refuses range-based
   estimators, with reason `no_range`, counted and never computed as zero, for a
   security whose attributes make it a fund priced at NAV, and for any window in
   which the share of flagged bars exceeds a limit in the model configuration. A
   stock's occasional one-trade bar is used as printed and counted. Where the
   methodology's HAR realized measure needs a range, the same rule applies to HAR.
4. **Instrument type is today's attribute before 2026.** fafnir holds fund and ETF
   attributes point in time only from ADR 0030's first snapshot. Before it, the type
   is the `*_current` attribute, a known limitation stated in every output's
   documentation and in the manifest's limitations block.

### Aggregates

5. **The cap-weighted market and five point-in-time size buckets.** A member's
   weight in the aggregate's return on session s is its market cap at the close of
   s − 1; bucket membership is set from caps known on the review date and held until
   the next review. Aggregates are of common stock only. The breakpoints and the
   review cadence are in the model configuration and in the methodology's aggregate
   section.
6. **SIC sector aggregates are gated on fafnir ADR 0028's history being loaded and
   reviewed.** Until then `norn.aggregates` refuses to build them: a configuration
   that asks for sectors exits 3 and names the gate. Today's classification is never
   used, flagged or not.
7. **An aggregate's realized target is pending if any member's is pending**
   ([ADR 0003](0003-catalog-benchmarks-and-promotion.md), decision 11).

### Asset classes (the CMAs)

8. **The classes and their proxies** are named in `us_cma_v1`'s configuration, by
   `security_id` where the proxy is a security:

   | Class | Proxy | From |
   |---|---|---|
   | US equity | the market aggregate | 2001 (origins), data from 1999 |
   | US Treasuries, three duration buckets | the Treasury curve, by yield and roll-down | 2001 |
   | Cash | DTB3 through `panel_rates` | 2001 |
   | International developed, emerging, investment-grade credit, high yield, TIPS, REITs, commodities | an ETF each | the ETF's inception plus the model's warm-up |

9. **Nothing is spliced.** A class without a proxy on a date is absent from that
   date's CMAs and covariance, and every CMA table lists the absent classes. The
   covariance is computed only over the classes present on the origin, from the
   window in which all of them have data.

### History

10. **Realized estimates from 1999-01-04; forecast origins from 2001-01-02.** The two
    years between are warm-up. No forecast has an origin before 2001-01-02, which is
    the survivorship floor plus warm-up. The dates are in each model's configuration
    and hashed with it.

## Consequences

- `po`, `risky` and backtests get ETF and fund volatility, which a factor-only security
  level could not give them (memo Q12 option 3).
- Sector aggregates arrive as a new series, through the lifecycle, when fafnir ADR
  0028's history is loaded. That is an addition, not a change to a published version.
- Counting every refusal and shortfall by reason makes coverage auditable: the
  manifest's summary and fafnir's coverage checks (fafnir ADR 0042) compare the counts
  with the universe.
- The CMAs cover fewer classes before 2007 than after, and say so.

## Alternatives considered

- **Sectors on today's SIC now, flagged (Q6 option 2).** A known look-ahead in a
  backtest panel; a flag does not stop a backtest from using it.
- **The ESTU only, without ETFs, US classes only (Q6 option 3).** `po` loses ETF
  coverage and the CMAs lose most classes.
- **Splicing an index history before a proxy ETF lists.** fafnir holds no such index
  point in time, and a splice joins two different return definitions.
- **Every priced security, without a type rule.** Includes warrants, rights and units
  that fafnir ADR 0012 puts out of scope.
