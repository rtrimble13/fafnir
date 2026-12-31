# ADR 0046: TIPS: Treasury's terms and index ratios as published, prices estimated daily

- Status: Accepted (2026-12-31; the owner chose the price source that day)
- Date: 2026-12-31
- Milestone: LP-5 of
  [Operation Longevity Planning](../plans/operation-longevity-master-roadmap.md)
  ([#505](https://github.com/rtrimble13/fafnir/issues/505))
- Related: [ADR 0009](0009-mart-is-the-read-seam.md) (the read seam),
  [ADR 0025](0025-bulk-point-in-time-panel-reads.md) (lineage blocks),
  [ADR 0027](0027-treasury-rates-from-fred.md) (Treasury rates),
  [ADR 0032](0032-indicator-vintages-and-availability.md) (`CPIAUCNS` and the real
  yields)

## Context

A ladder of Treasury inflation-protected securities (TIPS) held to maturity is the
floor of the longevity plan. fit builds one and portable accounts for it, and both
need three things fafnir did not hold: each issue's terms, the index its principal
follows, and a price.

A TIPS pays its coupon on principal multiplied by an **index ratio**: the reference
CPI on a day over the reference CPI on the issue's original dated date. The reference
CPI is interpolated by day between the CPI-U of three and two months before.

## Decision

### 1. Sources

| What | Source | Terms of use |
|---|---|---|
| Terms, auctions and reopenings | Fiscal Data API, `treasury_securities_auctions_v2` | "Offered free, without restriction"; no key |
| Reference CPI and index ratios | Fiscal Data API, `tips_cpi_data_detail_v2`, and `tips_cpi_data_detail` for the days before 2026-12-01 | the same |
| Fitted real yield curve | Federal Reserve Board, `feds200805.csv` (Gürkaynak, Sack and Wright, FEDS 2008-05) | public domain; asks to be cited |
| Daily real yields | FRED `DFII5`, `7`, `10`, `20`, `30`, through the indicator registry | public (H.15) |
| Actual prices | Treasury's FedInvest page, **from a file a person saves** | see below |

Treasury retires `tips_cpi_data_detail` in **spring 2027**, and its successor had only
December 2026 on when this was written. The first load should run before then.

**The FedInvest page is never fetched.** It is the only free source found of a price
for each CUSIP each day. Its `robots.txt` asks every automated reader but one to stay
out, so `fafnir ingest tips-prices` reads a file and makes no request.

### 2. Stored as published, or computed on read

- **The reference CPI is stored, not derived from `CPIAUCNS`.** October 2025's CPI was
  never published, and Treasury used a substitute. So 62 days, in December 2025 and
  January 2026, cannot be derived; the other 6,788 days derive exactly from the CPI-U
  as first published.
- **The index ratio is computed on read** (`mart.fn_tips_index_ratio`): cut to six
  decimals, then rounded to five. It reproduces all 142,370 ratios Treasury published
  from May 2008 to January 2027. The load repeats the comparison for every row.
- **The real yield is computed on read** (`duk.tips_math`) by Treasury's rule in 31 CFR
  356, Appendix B: semi-annual compounding, simple interest over the part period to
  the next coupon. Settlement is the price date. It reproduces the stop-out yield of
  all 272 TIPS auctions to within 0.00005 of a percentage point.

### 3. Reopenings

An issue is one CUSIP, however often it is auctioned. `core.tips_security` takes its
terms from the first auction. A reopening adds a row to `core.tips_auction` and
nothing else. Treasury gives a reopening a later dated date once a coupon has been
paid; indexation still runs from the first, so that date is not stored.

### 4. The deflation floor

At maturity Treasury repays the greater of the indexed principal and par. An index
ratio below 1 is served as it is. The floor belongs to the **principal at maturity**,
never to the ratio, a coupon or a sale, so the reader applies it. The estimates below
give it no value.

### 5. A price for every issue, every business day, estimated

Each issue's real coupons and principal are discounted on the Fed's fitted curve for
the day. The Fed posts it about weekly. For the days since, the last curve is moved by
the change in Treasury's daily real yields, interpolated by maturity; when the Fed
posts the day, its own curve replaces the moved one as a new version.

An estimate is what a TIPS on the curve would cost. **It is not a quote.** It cannot
say whether an issue is rich or cheap, and a real curve fitted to estimates returns
the Fed's. So:

- estimates and actual prices are in **separate tables**;
- a read gives the actual price where one is held and the estimate where not, says
  which in `price_from`, and shows the estimate beside an actual price;
- `--actual-only` leaves the estimates out.

Measured on 2026-12-31. Against Treasury's own closing prices of 2026-12-30, for all 53
issues outstanding (from the curve of 12-24 moved to 12-29, the last day with real
yields, so one day's market move is in it):

| Years to maturity | Issues | Price error, median | Largest |
|---|---|---|---|
| under 1 | 5 | 0.30% | 0.42% |
| 1 to 2 | 6 | 0.09% | 0.45% |
| 2 to 5 | 14 | 0.19% | 0.35% |
| 5 to 10 | 11 | 0.18% | 0.38% |
| 10 to 20 | 8 | 0.80% | 1.21% |
| 20 to 30 | 9 | 0.36% | 1.04% |

The median over all 53 is 0.22%, and nine in ten are within 0.9%. Against auction
results, on the 264 auction days since 1999 that the curve covers, the median error is
0.04 of a percentage point in yield and 0.3% in price; nine in ten are within 0.10 points
and 1.0%. The largest in price was 3.9%, on a new 30-year bond in February 2022. The
largest in yield was 0.57 points, in October 2008, when the TIPS market was disordered.

Moving the curve costs little. Over five business days since 2010, the moved curve's
median error at 10 years is 0.008 points, against 0.059 for leaving it where it was.

Two known weaknesses:

- **Seasonality.** On that day, issues of up to ten years maturing in January and April
  came out up to 0.3% high, and those of July and October 0.1% to 0.45% low. The fit
  ignores the seasons in CPI-U.
- **The last year.** A small price error is a large yield error there: 0.2% at two
  weeks to maturity is over four points. Use the price, not `real_yield_pct`.

### 6. Point in time

An issue is known from its first auction, a reopening from its own, a reference CPI
from the day of the file that carried it, and an actual price from its own day. A
curve and an estimate carry `known_on`. For a night's load that is the night. For the
first load, which writes everything since 1999 at once, it is the Tuesday on which the
Fed's schedule would have posted the day, marked `estimated`. The first load holds the
Fed's **current** fit of those days, which it may have revised since.

### 7. What is refused

- A reference CPI that differs between issues, disagrees with a published index ratio,
  or leaves a day out: the series stops there, and `tips_rejected` says so.
- A different value for something held. The held one stays, and `tips_rejected` records
  both. Only a curve and an estimate have versions.
- A price file that is not that day's: a weekend, a day to come, an issue not
  outstanding or on other terms, or bytes already loaded under another day.
- An estimate more than 30 days past the Fed's last curve, or on a day when one of the
  five real yields is missing.
- A reference CPI before 2008-05-01, where Treasury's feed starts: absent, not derived.

## Alternatives considered

- **Fetch the FedInvest page every night.** Against the site's stated wish.
- **Load saved files only.** Exact, but the days nobody saved would be missing, and the
  owner wants a price every day. The files remain the way to check the estimates.
- **Ask Treasury for permission.** Not needed for estimates; open if actual prices are
  ever wanted daily.
- **Compute the estimates on read, storing the curve only.** Rejected: a past estimate
  could then change with the code, and a read as of a date could not show it.

## Consequences

- Migration 0078: six tables in `core`, their `mart.v_tips_*` views, the index ratio
  function. The first estimate load writes about 224,000 rows (58 MB) in half a minute.
- `DFII10`, `DFII20` and `DFII30` join the indicator inventory. Until they are synced
  and loaded, the estimates end at the Fed's last curve.
- An estimate for a day arrives the next evening, when FRED has that day's real yields.
- The nightly makes one 15 MB download from the Federal Reserve Board.
- `tips_stale` flags a reference CPI with under a week left, and estimates over a week
  old.
