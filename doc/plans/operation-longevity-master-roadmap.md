# Operation Longevity Planning: master roadmap

- Status (2026-12-27): **LP-0 done and G1 passed 2026-12-25; LP-1 built the same day.**
  The decisions are in portable ADR 0068 and in the portable, fit and
  alpha-tango roadmaps, and every milestone has its issue. `spend budget`
  shipped in portable 0.36.0 (LP-1,
  [portable#131](https://github.com/rtrimble13/portable/pull/131)). Next in portable
  is LP-2 ([portable#125](https://github.com/rtrimble13/portable/issues/125)); LP-3
  and LP-6 can start beside it. LP-5 was built on 2026-12-31 and waits for its load on
  the host.
- This is the one document that covers the whole project. Each repository has its
  own roadmap with the detail:

  | Repository | Its roadmap | Its ADRs |
  |---|---|---|
  | `rtrimble13/portable` | `docs/roadmap.md` | [`docs/adr/0068`](https://github.com/rtrimble13/portable/blob/main/docs/adr/0068-spend-the-arva-budget.md) (LP-0) |
  | `rtrimble13/fafnir` (this one) | this document, until LP-5 has its own plan | [ADR 0046](../adr/0046-tips-reference-data-and-prices.md), the TIPS dataset (LP-5) |
  | `rtrimble13/fit` | `docs/ROADMAP.md` (M3, inflation-linked bonds) | one for inflation-linked bonds, at LP-6 |
  | `rtrimble13/beans` | none; LP-3 is [beans#56](https://github.com/rtrimble13/beans/issues/56) | none expected |
  | `rtrimble13/alpha-tango` | `docs/roadmap.md` (the portfolio-management domain) | one for the skill, at LP-9 |

- The source: Sharkansky, S. (2025), "The Only Other Spending Rule Article You
  Will Ever Need", *Financial Analysts Journal* 81:4, 59–83,
  [doi:10.1080/0015198X.2025.2541567](https://doi.org/10.1080/0015198X.2025.2541567).
  It extends the annually recalculated virtual annuity (ARVA) of Waring and Siegel
  (2015).

## Contents

- [Mission](#mission)
- [The method](#the-method)
- [What was decided](#what-was-decided)
- [Requirements](#requirements)
- [Milestones](#milestones)
- [Dependencies](#dependencies)
- [Gates](#gates)
- [Operator actions](#operator-actions)
- [Known limitations](#known-limitations)
- [Names](#names)
- [Definition of done](#definition-of-done)

## Mission

Give the owner a retirement-income plan built from their own book: a ladder of TIPS
held to maturity that pays for essential spending, a risky sleeve for the rest, and
a spending budget recalculated each year, on the ARVA framework.

At the end:

- **portable** has `spend` (working name), a thin CLI that reads a plan file and
  gives the ladder target, the split between ladder and sleeve, and the year's
  budget, every figure in `Decimal`. TIPS held in a `.port` are valued, accrued and
  taxed correctly. `po` keeps the risky sleeve and leaves the ladder alone.
- **beans** exports the economic balance sheet's schedule by year, in today's
  dollars, with essential spending split from discretionary.
- **fit** values inflation-linked bonds and builds a ladder to a schedule.
- **fafnir** stores TIPS reference data, daily prices and real yields, and CPI-U
  NSA as first published, and serves them through `duk`.
- **alpha-tango**'s portfolio-management domain runs the analysis end to end and
  presents the plan.

**Out of scope:**

- retirement-account rules: contribution limits, RMDs, penalties (closed as not
  planned in [portable#33](https://github.com/rtrimble13/portable/issues/33));
- tax-aware security selection, which stays with `po`;
- the order in which accounts are drawn down, beyond what `po rebalance --raise`
  already does;
- annuity products, Social Security claiming strategy, and trade execution.

## The method

ARVA splits the portfolio into a TIPS ladder held to maturity, which pays a known
real income for up to 30 years, and a risky sleeve spent down like an annuity.
Each year the sleeve pays out the fraction

    f_t = w_t / Σ_{k=t..T} w_k / (1 + d)^(k − t)

of its current value, where `w_k` are the target weights for each year to the final
year `T` and `d` is the sleeve's expected real return. With constant weights this
is the annuity-due payment, Excel's `PMT(d, n, 1, 0, 1)` with `n = T − t + 1`. The
sleeve is spent exactly at `T` and never before, so income varies but cannot run
out. The year's budget is the ladder's cash flow plus `f_t` times the sleeve's
value.

The paper also gives a linear rule for the split between ladder and stocks at a
stated confidence, four cases for the TIPS yield (with a "drop-dead" yield below
which TIPS add nothing), time-varying weights, and four ways to handle longevity.

## What was decided

By the owner, on 2026-12-19, from an assessment of the paper against portable,
beans, fit and fafnir.

1. **What ARVA is for here.** Its value is the design of the ladder and the sleeve,
   and the annual spend. Both are in scope.
2. **`po` keeps the risky sleeve.** `po` chooses what the sleeve holds and keeps
   tax-aware security selection. `po rebalance --raise` raises the cash for each
   year's budget.
3. **The plan is computed in portable**, by a new thin CLI, `spend` (working name),
   reading a plan file kept beside the `.port`. Its arithmetic lives in
   `portable_core`, in `Decimal`.
4. **No coupling between the tools.** portable does not call beans or fit. `duk` is
   the only route to fafnir's data; beans and fit are local clients. alpha-tango's
   portfolio-management skill chains them: beans writes the schedule, fit builds
   the ladder, `po` sets the sleeve, `spend` reads those outputs as files given by
   path and prints their hashes, and `po rebalance --raise` funds the budget.
5. **The floor is matched to need.** Essential spending less guaranteed income
   (Social Security, pensions), by year, in today's dollars, from beans. The paper's
   confidence rule is the check, not the sizing.
6. **History and the discount rate come from fafnir**, not from the paper's 1871
   series. `d` is read from `duk forecast cma`: the geometric form, less the CMA's
   stated inflation. The confidence check resamples the sleeve's own history since
   1999 in blocks and recentres it on `d`. The Shiller series is an optional
   cross-check only.
7. **TIPS mathematics is split by purpose.** The book of record (index ratio,
   adjusted principal, coupons, accrued interest, the par floor, taxable accretion)
   is in portable, in `Decimal`. Analytics (real yield and price, a real curve,
   building a ladder) are in fit. The data is in fafnir.
8. **Order.** LP-0 now. portable's code after `risky` phase 2 (portable#22).

## Requirements

| ID | Requirement |
|---|---|
| LP-R1 | The budget is exact and reproducible: `Decimal` throughout, an explicit `--as-of`, and the hash of the plan file and of every input file printed with it |
| LP-R2 | `d` is a stated input with a named source and no default: a real, geometric, annual rate. Any conversion from an arithmetic or nominal figure is printed |
| LP-R3 | The ladder is held to maturity: outside `po`'s allocation policy, and never sold by `po rebalance` or `po propose` |
| LP-R4 | TIPS in a `.port`: the index ratio under Treasury's rules (31 CFR 356, Appendix B), inflation-adjusted principal and coupons, accrued interest, the par floor at maturity, and the yearly accretion taxed in taxable accounts; in replay and the rebuild test; matched to Treasury's published index ratios |
| LP-R5 | Nothing is counted twice: financial capital comes from the `.port` only, and beans supplies only what is off the book |
| LP-R6 | Every percentile is labelled with the count of independent periods behind it, and a bootstrap is refused below a stated minimum history |
| LP-R7 | Every report says the budget is pre-tax and in real terms, that RMDs and account rules are outside it, and that it is not advice |
| LP-R8 | fafnir's TIPS and CPI data are point in time, read as of a date through `duk`; CPI as first published, with its release dates |
| LP-R9 | Independent checks: portable's TIPS cash flows against fit's; `spend` against the paper's Table D1 and Appendix E |

## Milestones

| ID | Milestone | Repository | Depends on | LP-R |
|---|---|---|---|---|
| LP-0 (done 2026-12-25) | The decisions recorded: portable ADR 0068 (the scope, `spend`, the plan file, what is refused, the line against portable#33); entries in portable's, fit's and alpha-tango's roadmaps; an issue in beans | all | G0 | all |
| LP-1 (done 2026-12-25, portable 0.36.0; [portable#124](https://github.com/rtrimble13/portable/issues/124)) | `spend budget`: the plan file and its hash; the `f_t` service in `Decimal`; the ladder as a stated schedule; the sleeve from a custom `.bmk` with a stated `d`; output schema and disclaimer; goldens on `PMT` and Table D1 | portable | LP-0; after portable#22 | R1, R2, R7, R9 |
| LP-2 ([portable#125](https://github.com/rtrimble13/portable/issues/125)) | The ladder outside the policy: `po`'s allocation policy over the sleeve, the ladder held to maturity and never traded by `po rebalance` or `po propose` | portable | LP-1 | R3 |
| LP-3 ([beans#56](https://github.com/rtrimble13/beans/issues/56)) | beans' schedule, built once with the financial plan's need, want and wish: `beans economic` writes a per-year schedule in JSON, in today's dollars, essential and discretionary spending apart, rates as decimal text | beans | LP-0 | R5 |
| LP-4 ([portable#126](https://github.com/rtrimble13/portable/issues/126)) | The floor: `spend` reads beans' schedule (and fit's ladder once LP-6 exists, a stated schedule before), computes the floor gap and the ladder target, and the sleeve as the `.port`'s value less the ladder and any legacy reserve | portable | LP-1, LP-3 | R1, R5 |
| LP-5 (built 2026-12-31, not yet loaded; [fafnir#505](https://github.com/rtrimble13/fafnir/issues/505)) | TIPS data in fafnir: `CPIAUCNS` through the add-series workflow, as first published with release dates; TIPS reference data, daily prices (estimated from the Fed's real yield curve, Treasury's own where a file was saved) and real yields; `duk tips`; [ADR 0046](../adr/0046-tips-reference-data-and-prices.md) | fafnir | LP-0 | R8 |
| LP-6 ([fit#12](https://github.com/rtrimble13/fit/issues/12)) | fit's inflation-linked bonds and ladder builder: the index ratio with lag and interpolation, real yield, adjusted accrued interest and settlement, a real curve, and a ladder built to a schedule | fit | LP-0; LP-5 for data (CSV from `duk` until then) | R9 |
| LP-7 ([portable#127](https://github.com/rtrimble13/portable/issues/127)) | TIPS in the book: inflation-indexed bonds in portable in `Decimal` (a migration), accretion in the tax engine, replay and the rebuild test, Treasury's index ratios as goldens, the cross-check against fit; `spend` reads the ladder from holdings | portable | LP-5, LP-6 | R4, R9 |
| LP-8 ([portable#128](https://github.com/rtrimble13/portable/issues/128)) | Confidence and `d` from fafnir: `d` read from `duk forecast cma`; a block bootstrap of the sleeve's history; the average and worst withdrawal at a confidence; the split for a target minimum and average, and the four TIPS-yield cases; horizons from a mortality table | portable | LP-1; Operation Fafnir forecasts VM-A11 (G5) for the CMAs | R2, R6 |
| LP-9 ([alpha-tango#47](https://github.com/rtrimble13/alpha-tango/issues/47)) | The alpha-tango skill: the portfolio-management domain runs beans, fit, `po`, `spend` and `po rebalance --raise` in turn and presents the plan; it computes no figure itself | alpha-tango | LP-4 for a first version; LP-7 and LP-8 for the whole | R7 |
| LP-10 | Handover: documentation in every repository, each roadmap's status line, the definition of done | all | all | all |

LP-1 alone gives a working annual budget. With LP-3 and LP-4 it sizes the floor
from the owner's own spending. LP-3, LP-5 and LP-6 can run beside portable's work.

## Dependencies

- **portable#22** (`risky` phase 2) comes before LP-1 in portable's queue.
- **Operation Fafnir: return and volatility forecasts.** LP-8 reads `duk forecast
  cma`, which waits for VM-A11's full history (G5). Until then LP-8's bootstrap can
  run on the sleeve's price history through `duk`, recentred on a stated `d`.
- **Operation Fafnir: economic indicators.** LP-5 adds `CPIAUCNS` through that
  operation's add-series workflow. fit's roadmap already names this need (M3).
- **The CMAs' inflation** is a fixed assumption until the forecasts' Phase C
  (VM-C1). `d` inherits that assumption, and `spend` prints it.

## Gates

| Gate | Passed when | State |
|---|---|---|
| G0 | The owner approves the decisions above | passed 2026-12-19 |
| G1 | LP-0 merged: ADR 0068 accepted and the repository roadmaps carry their milestones | passed 2026-12-25 (portable#129, fit#13, alpha-tango#48, fafnir#506) |
| G2 | The owner runs `spend budget` on the real book (LP-1, LP-2) and accepts it | open |
| G3 | LP-7's index ratios and accretion match Treasury's for every issue held, and the owner signs off before any TIPS is recorded as such in the owner's `.port` | open |
| G4 | The owner reviews the whole plan through the skill (LP-9) | open |

## Operator actions

- Extend the beans economic document with the essential and discretionary split,
  once LP-3 is released.
- On the fafnir host: add `CPIAUCNS` and load the TIPS dataset (LP-5), by
  [operations.md](../operations.md#tips), before spring 2027.
- Install a fit release with inflation-linked bonds wherever the skill runs (LP-6).
- After G3: record TIPS in the `.port` as inflation-indexed bonds, correcting any
  entered earlier as plain bonds.

## Known limitations

- **The paper's evidence is thin.** 1871 to 2023 holds about five independent
  30-year periods, all US, and its 6.9% discount rate is fitted on the same data.
  The tool takes `d` as an input and does not adopt the paper's 100% stock
  conclusion.
- **fafnir's history starts in 1999**, less than one independent 30-year period. The
  bootstrap shows the shape of outcomes, not their frequency, and says so.
- **TIPS run at most 30 years**, and at the paper's writing no issue matured in
  2036–2039. Income past the ladder's last year rests on the sleeve alone. fit's
  ladder builder reports any gap year it cannot fill.
- **The budget is pre-tax.** A withdrawal from a tax-deferred account is ordinary
  income, and RMDs set a floor on what leaves those accounts. Neither is modelled.

## Names

| Name | Meaning |
|---|---|
| Operation Longevity Planning | this project |
| `longevity` | its key in [projects.toml](projects.toml); its label is `project:longevity` |
| `LP-` | the prefix of its milestones, and of its issues' milestones and titles |
| `spend` | the working name of portable's new CLI; ADR 0068 settles it |
| floor gap | essential spending less guaranteed income, by year, in today's dollars |
| sleeve | the risky part of the portfolio, spent down by `f_t` |

## Definition of done

- [ ] Every milestone LP-0 to LP-10 merged and released in its repository.
- [ ] G1 to G4 passed.
- [ ] `spend` reproduces the paper's Table D1 and Appendix E in its tests.
- [ ] portable's TIPS cash flows match fit's and Treasury's for every issue held.
- [ ] The skill produces the plan from the owner's real book, beans document and
      fafnir data, and the owner accepts it.
- [ ] Each repository's roadmap and this document carry a current status line.
