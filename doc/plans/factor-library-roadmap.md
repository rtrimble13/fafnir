# Factor library expansion: roadmap

- Status (2026-12-31): **approved by the owner 2026-12-20; FL-0 in progress.** Its
  short-interest archive is built and waits for its host step; its second item, the
  definitions FL-1 needs, is open. FL-1 starts once the factor expansion's full history is loaded
  and its nightly runs (M9, M10 of the
  [master roadmap](operation-fafnir-master-roadmap.md)). Everything after FL-1 follows
  the factor expansion's handover (M12).
- What it is: the follow-on to Operation Fafnir's factor expansion. It grows
  `us_equity_v1` beyond its 14 v1 styles, in batches, through `fu`'s add-factor
  workflow. Each batch that changes the model is a new model version, promoted only by
  the owner (fu ADR 0009).
- The evidence and the full candidate list: the
  [research report](factor-library-research.md) (2026-12-20). This document sets the
  order. The report holds the formulas, the evidence and the reasons for each verdict.
- Repositories: `rtrimble13/fu` (descriptors, evaluation, model versions; its
  `ROADMAP.md` carries fu's part) and `rtrimble13/fafnir` (the data each batch reads,
  the host steps).
- In [projects.toml](projects.toml) as `factor-library`, its milestones prefixed `FL-`.

## Contents

- [Where it sits among the active projects](#where-it-sits-among-the-active-projects)
- [Principles](#principles)
- [Milestones](#milestones)
- [FL-0: Start-now items](#fl-0-start-now-items)
- [FL-1: Batch A, quality and momentum from today's inputs](#fl-1-batch-a-quality-and-momentum-from-todays-inputs)
- [FL-2: The data-layer extension](#fl-2-the-data-layer-extension)
- [FL-3: Batch B, cash-flow value and investment detail](#fl-3-batch-b-cash-flow-value-and-investment-detail)
- [FL-4: A longer lookback](#fl-4-a-longer-lookback)
- [FL-5: New data](#fl-5-new-data)
- [Later, unscheduled](#later-unscheduled)
- [Declined](#declined)
- [Gates](#gates)
- [Verify before building](#verify-before-building)

## Where it sits among the active projects

This work comes after the factor expansion and does not compete with it. The factor
expansion's open gates (the M0b sign-off, the M9 pilot, its review and audit, the full
history, M10's install, M12's handover) come first. So do the indicators, forecasts
and dorq milestones already in flight. Two pieces are pulled forward because waiting
costs something:

1. **A check in the M9 pilot review** (fu's turnover). Before 2004, NASDAQ volume
   double-counts dealer trades (Gao and Ritter 2010; the divisor schedule is
   unverified). fu's Liquidity descriptors divide raw volume by shares with no
   adjustment (`fu.descriptors._turnover`), so pre-2004 Liquidity exposures may be
   biased by exchange. The pilot year (2025) cannot show it; the review decides whether
   the full backfill needs a rule first. Added to the pilot review in the
   [master roadmap](operation-fafnir-master-roadmap.md#gates) and fu's `ROADMAP.md`.
2. **FL-0's short-interest archive.** FINRA was thought to keep only a few rolling
   years online; it serves nine ([measured](#fl-0-start-now-items)), and may drop any
   of them without notice. It is small, cloud-built work. Its one host step (deploy, timer) waits until the
   host is not gating the factor expansion.

**The first FL-1 candidate can also close a factor-expansion requirement.** The master
roadmap's definition of done asks that an agent run add-factor end to end on at least
one real factor (R9). Earnings Quality, FL-1's first candidate, is that factor. Running
it through the workflow evaluates the candidate and gives R9 its evidence in one pass.

## Principles

- **Judged as a risk model.** Candidates are ranked by what `fu factor evaluate`
  reports for incremental R², variance inflation and correlation with the existing
  styles, and by the risk-forecast bias statistics, before IC or quantile spread.
  Published premia are about 58% lower after publication (McLean and Pontiff 2016), and
  a factor that no longer pays can still drive covariance.
- **No new data until the free gains are taken.** FL-1 needs nothing new, and FL-3
  needs only data the warehouse already holds.
- **At most three new styles per model version.** Each adds little R² on its own, and
  several candidates share variance with each other and with v1.
- **Refinements are versions too.** A new descriptor inside an existing style changes
  that style (fu invariant 6). It is evaluated as a variant against the production
  style, recorded in an ADR, and promoted only with a version.
- **Model versions are numbered when made.** Version 2 of `us_equity_v1` is the M9
  pilot's draft (fu 0.23.0). FL-1's version takes the next free number at
  `fu model new`. The research report's "@2" and "@3" mean "FL-1's version" and
  "FL-3's version".
- **Fast factors stay out of the daily risk model.** Trading-horizon signals go to an
  optional fast variant, as MSCI and Axioma separate them, so that v1 attribution stays
  stable.

## Milestones

| ID | Milestone | Repository | Depends on | Status |
|---|---|---|---|---|
| FL-0 | Start-now items: archive FINRA short interest nightly; verify the definitions the research could not | fafnir, fu | — | archive built (3.95.0), its host step open; definitions not started |
| FL-1 | Batch A: four new-style candidates and five descriptor variants from today's inputs; up to three styles promoted in a new model version | fu (host steps fafnir's) | M9 full history loaded; M10 nightly running | not started |
| FL-2 | The data-layer extension: about 25 more statement items and daily open/high/low through `duk` and `fu.data` | fafnir, fu | M12 | not started |
| FL-3 | Batch B: cash-flow value, cash-based profitability, investment detail, the payout redesign, range volatility; a new model version | fu | FL-1's version published; FL-2 | not started |
| FL-4 | The engine's lookback raised to about 1,260 sessions; Long-Term Reversal and the full-window descriptors | fu | FL-3; an ADR; a memory budget inside the daily 2 GB cap | not started |
| FL-5 | Short Interest style; an implied-volatility descriptor with the options expansion | fafnir, fu | FL-0's history (nine years, once loaded); the options expansion | not started |

```
M9 full history + M10 ──► FL-1 ──────────────┐
M12 ─────────────────────► FL-2 ─────────────┴─► FL-3 ──► FL-4
FL-0 (any time) ── history accrues ────────────────────────────► FL-5
options expansion (separate project) ──────────────────────────► FL-5
```

FL-2 can be built while FL-1's candidates are evaluated. FL-4 and FL-5 are independent
of each other.

## FL-0: Start-now items

Neither blocks nor waits on anything.

| Item | Repository | Done when |
|---|---|---|
| **FINRA short-interest archive**: a landing table and `fafnir ingest short-interest` reading FINRA's twice-monthly equity short-interest files; every file kept as published, dated by its publication day (not the settlement day), matched to securities point in time; the history FINRA still serves backfilled once; a nightly (or twice-monthly) step | fafnir | the files from the earliest FINRA serves are landed, with a DQ check for a missing publication |
| **Verify the flagged definitions** in the report's [verification section](factor-library-research.md#verify-these-before-writing-a-descriptor) that FL-1 needs: the accrual, SUE and residual-momentum formulas; Barra's Industry Momentum and Earnings Variability definitions; the Avramov-Kaplanski-Subrahmanyam MAD construction | fu | each FL-1 specification cites the primary source it was checked against |

**What FINRA has online, measured 2026-12-31.** Its pages disagreed (five rolling
years, or one year plus archives, or over-the-counter issues only before 2021). The
files themselves settle it: 216, one for every settlement date from 2017-12-29 to
2026-12-15 with none missing, 4,107,122 rows. Every one covers exchange-listed
securities as well as over-the-counter ones. Nothing earlier is there. No API or key is
needed.

- **Dates.** FINRA publishes on the seventh session after the settlement date, and
  uploads the file up to a week later. The archive dates a position by the first
  (`published_date`) and keeps the evidence of the second (`last_modified`).
- **Uploaded again.** FINRA re-uploaded every file up to mid-2023 on 2023-07-27. Whether
  it changed any is not known. Over five pairs of consecutive files, 96,700 rows, each
  file's "previous position" equals the position in the file before it in all but 21,
  20 of them flagged by FINRA as a revision or a split.
- **Matching.** Of the exchange-listed rows, the ones fafnir's ticker history matches
  hold 95.4% of the shares short on 2017-12-29, 99.0% on 2021-06-15 and 99.7% on
  2026-12-15. The rest are preferreds, warrants and units, which the model does not
  cover, and in the early years companies whose old ticker the history does not hold
  (MYL, SYMC, CTL). Matching happens when the data is read, so a repair of the ticker
  history corrects it without a reload. FL-5 needs that repair for 2018 to 2020.

The design is migration 0076's header; the steps are in
[operations](../operations.md#the-short-interest-archive).

## FL-1: Batch A, quality and momentum from today's inputs

Every candidate is built from the inputs `fu.data` reads today. Run each through
add-factor (specification, research descriptor, hand-checked value, leakage test,
`fu factor evaluate` against the production run, ADR). Then promote the subset that
holds up.

**New-style candidates (promote at most three):**

| Order | Candidate | Family | Main overlap to test |
|---|---|---|---|
| 1 | **Earnings Quality**: cash-flow accruals −(TTM NI − TTM OCF)/average total assets, percent accruals; missing for banks, insurers and brokers | fundamental | Earnings Yield, Investment |
| 2 | **Earnings Momentum**: seasonal-random-walk SUE on EPS and revenue, quarterly ΔROA; as-first-reported q−4 values, dated by knowledge date | fundamental | Momentum |
| 3 | **Industry Momentum**: 126-session return relative to the stock's model industry, excluding the stock | technical | Momentum, Short-Term Reversal |
| 4 | **Earnings Variability**: detrended five-year variability of sales, EPS and operating cash flow per share | fundamental | Residual Volatility, Size, Growth |

**Descriptor variants (each an A/B against the production style):**

- Profitability: ROA, gross margin and asset turnover beside ROE, with ROE's weight
  reduced.
- Momentum: residual momentum (252-session market-model residuals, t−252 to t−21) and
  moving-average distance (MA21/MA200 or MA50/MA200 on total-return prices).
- Short-Term Reversal: an industry-adjusted version and a volatility-scaled version,
  each tested against the current definition rather than added beside it.
- Value: sales-to-price.
- Liquidity: Amihud illiquidity, orthogonalized on Size, after the pilot review's
  NASDAQ volume decision.

**Cheap tests:** Non-linear Beta (a USE4 style) and the Frazzini-Pedersen beta
estimator.

**Two input questions to settle first.** Can a descriptor declare the security's model
industry? If not, Industry Momentum and the industry-adjusted reversal need a small
`fu.data` change. Does `fu.data` serve quarterly values as first reported? SUE's q−4
comparator leaks if it is restated.

**Exit:** each candidate's evaluation report and ADR merged; the owner's decision on
which to promote; if any, the new version drafted, backfilled, compared and promoted
through fafnir-factors' host steps.

## FL-2: The data-layer extension

One change across fafnir and fu that exposes what the warehouse already holds:

- **Statement items** (`ref.statement_line_item`, migration 0035): capital expenditure,
  depreciation and amortization, EBIT, operating income, interest expense, income tax
  expense, R&D, SG&A, share-based compensation, cost of revenue, receivables,
  inventory, payables, cash, current assets and liabilities, deferred revenue,
  retained earnings, net debt issuance, net equity issuance, net income from
  discontinued operations.
- **Prices:** daily open, high and low beside the close.

Each new input enters `fu.library.KNOWN_INPUTS`, the leakage test and the manifest's
lineage in the same change (fu invariants 1 and 4). The read must stay inside the
performance budgets, because it widens the statement and price reads that fu#45
already had to bring under the cap. Measure it on the host shape before FL-3 depends
on it.

## FL-3: Batch B, cash-flow value and investment detail

Needs FL-2. All are descriptors inside existing styles except where noted:

- Earnings Yield: EBITDA/EV and FCF/EV, in yield form.
- Profitability: cash-based operating profitability and Fama-French operating
  profitability. Then re-run Earnings Quality's evaluation, because cash-based
  profitability absorbs much of the accrual signal.
- Earnings Quality (if promoted in FL-1): change in net operating assets.
- Investment: capex growth, inventory growth, net debt issuance.
- **Payout Yield redesign:** Dividend Yield becomes net payout yield (dividends plus
  net buybacks), and the issuance descriptor leaves Investment. This changes two styles
  at once and needs the owner's decision.
- Leverage: interest coverage.
- Earnings Momentum: the quarterly change in tax expense.
- Value: intangible-adjusted book-to-price.
- Residual Volatility: a range-based volatility (Rogers-Satchell or Yang-Zhang).

**Exit:** as FL-1, for a further model version.

## FL-4: A longer lookback

The engine reads 252 sessions (`fu.library.MAX_LOOKBACK_SESSIONS`). Raising it to about
1,260 needs an ADR and a memory budget measured against the daily run's 2 GB cap, which
fu#45 met with about 140 MB to spare. It buys:

- **Long-Term Reversal** as a new style: five years excluding the latest thirteen
  months, orthogonalized on Momentum. It is a style in MSCI's US suite.
- Daniel-Titman composite equity issuance in Investment.
- Residual momentum in its original 36-month form, and the Frazzini-Pedersen beta's
  five-year correlation.

Seasonality also needs it. It stays in the fast variant (below) because its evidence
conflicts.

## FL-5: New data

- **Short Interest style** (days to cover, short ratio, change in short interest) from
  FL-0's archive. The plan was to wait for about three years to accrue; the archive
  opens with nine, so the wait no longer applies. The style has a birth date (January
  2018, the first publication) and is absent before it, never zero-filled.
- **Implied-volatility level and the variance risk premium** as Residual Volatility
  descriptors, when the options expansion (a separate project, out of scope for the
  factor expansion) lands. Coverage is optionable names only, so expect imputation for
  small caps. Skew and IV spreads are alpha signals and do not go into the risk model.

Any paid source (options, Sharadar SF2/SF3, analyst estimates) is the owner's purchase
decision and is not part of this plan's approval.

## Later, unscheduled

- **A fast (trading-horizon) variant**: 1-day and 1-week reversal, abnormal turnover, a
  126-session beta, Seasonality, close-in-range. Only if a short-horizon risk use
  appears.
- **An alpha library outside the risk model**: insider purchases (Form 4), Lazy Prices
  (10-K text changes), earnings-announcement returns. EDGAR access exists, but these are
  signals, not risk factors.
- **Analyst consensus archive**: only if an affordable feed is chosen; point-in-time
  history can only be collected from the day it starts.
- **Macro sensitivities** (rate, credit, dollar, uncertainty betas) are not here. They
  belong to the indicators project's EI-7 diagnostics and its optional EI-L1 macro style.

## Declined

The report's [decline list](factor-library-research.md#twelve-candidates-to-decline),
in short: distress scores as a style, F-score and QMJ composites, downside beta, plain
industry momentum, time-series and volatility-scaled momentum, dollar volume, price
level, zero-return days, skewness and coskewness, ROIC, oil and inflation betas, R&D
intensity and MAX as styles, the full trend factor, ESG. Classic trader indicators
(RSI, MACD, stochastics, Williams %R, CCI, Bollinger bands, ADX, OBV and their kin) are
declined as styles. They are fixed reweightings of past returns that Momentum and
Short-Term Reversal already span. Two ideas from them survive as FL-1 variants: moving-
average distance and volatility-scaled reversal.

## Gates

| Gate | Before | Who |
|---|---|---|
| Promotion | any model version from FL-1 or FL-3 | the owner, on the evaluation reports (fu ADR 0009) |
| Full-history load | each new version's backfill | the owner (as the factor expansion's M9 rule) |
| Engine change | FL-4 | the owner, on its ADR and measured budget |
| Purchase | any paid data in FL-5 or later | the owner |

## Verify before building

The research could not reach MSCI, SSRN, most journals, FINRA or Nasdaq Data Link, so
several vendor definitions, formulas, prices and history depths come from search
extracts or background knowledge. The report lists every one. FL-0's second item
clears those FL-1 needs. Each later milestone clears its own before its specification
is written.
