# ADR 0045: Fund holdings from SEC Form N-PORT, filing by filing, for a named list of funds

- Status: Accepted by the owner's direction of 2026-12-31, to build and to run the
  one-quarter trial. Loading any further quarter waits for the owner's review of the
  trial (§8), whose result is recorded here.
- Date: 2026-12-31
- Implements: milestone VM-B4 of the
  [forecast platform roadmap](../plans/forecast-platform-roadmap.md), its first part
- Related: [ADR 0009](0009-mart-is-the-read-seam.md),
  [ADR 0017](0017-vendor-access-is-one-library-not-a-distribution-per-vendor.md) (sources import no
  warehouse), [ADR 0025](0025-bulk-point-in-time-panel-reads.md) (the bulk reads),
  [ADR 0028](0028-point-in-time-classification-from-edgar.md) (the EDGAR client and
  its fair-access rules)
- RV-IDs: RV2, RV17

## Context

fafnir prices about 5,900 ETFs and holds what is inside none of them. Two uses need
it. VM-B5 looks through US-equity ETFs to the factor model. And the owner wants to
add up, per issuer, the stocks held directly and those held through funds, to see
true concentration (2026-12-31).

Neither vendor fafnir pays has it on its plan: Sharadar has no fund portfolios, and
FMP's are on its highest tier. The SEC's Form N-PORT is free and complete. A fund
reports every position monthly; the report of the last month of each fiscal quarter
is public, about 60 days later. Public reports start in the last quarter of 2019.

The roadmap asked for the whole history of every ETF, after a trial on one quarterly
data set. On 2026-12-31 the owner put the funds that stand for the asset classes
first, and the popular index trackers beside them.

What was checked on sec.gov on 2026-12-31, on three filings (SPY's, and two of
iShares'): a filing's header gives the time the SEC accepted it, the fund's series
ID, and each share class with its ticker. SPY, a unit investment trust, has no
series. Both Alphabet share classes carry one LEI in SPY's report, and Chevron, Baker
Hughes and Cintas carry none; of the first 25 positions of an iShares international
fund, nine carry none.

## Decision

1. **Read filings one at a time, for a named list of funds**, not the SEC's quarterly
   bulk sets. `ref.holdings_fund` is the list. The bulk sets are 230 to 690 MB a
   quarter for every fund in the country; the list is 16 funds. A single filing also
   states the time it was accepted, which the point-in-time rule rests on. If the
   list grows to all ETFs, the bulk sets become the cheaper source, and they load
   into the same tables.

2. **The first list.** Asset-class proxies: VTI, EFA, EEM, IEI, AGG, BIL, TIP, MUB.
   Index trackers: SPY, QQQ, DIA, IJH, IWM, VEA, VWO, BND. Two exceptions are listed
   with their reason, so that they read as "files none" and not as missing: DBC (the
   commodities proxy, a commodity pool) and GLD (a grantor trust). Neither files
   Form N-PORT.

3. **A fund is linked to its SEC series by what a filing states.**
   `core.fund_identity` is dated. A link needs the fund's own CIK as the filer and
   exactly one share class with the ticker the fund traded under on the filing date.
   A filer with no series is linked by its CIK, when only one followed fund has it.
   Names are never matched. A fund with no link is reported as unlinked. The history
   of a fund that has stopped trading links the same way, from its old filings.

4. **Reports are point in time by the time the SEC accepted them.** An amendment is
   another report. As of a time, a fund's report for a date is the one accepted last
   before it. Nothing is overwritten.

5. **Positions are kept as filed, and each names its security and its issuer.**
   - `security_id` comes from the CUSIP, then the ISIN, then the CUSIPs Sharadar
     lists. Where several securities match, the one trading on the report date is
     taken if there is exactly one; otherwise none is. A position that matches
     nothing is kept with its identifiers.
   - `issuer_cik` is the issuer. It is the security's CIK
     (`mart.v_security_cik`, which gives GOOG and GOOGL one CIK); else the CIK of the
     position's LEI; else that of its CUSIP's first six characters, the issuer's
     part. The LEI links are derived from positions that did resolve, and need 90%
     of them to agree. `issuer_method` says which rule applied.
   - An LEI that no resolved position shows is linked by its positions' CUSIPs, with
     the same 90% (added after the trial). Without it a foreign company was two
     issuers: its shares by LEI, its dollar bonds by CIK. Only a company that still
     trades counts, because the old bonds of one that was bought can carry the
     buyer's LEI.
   - `issuer_key` groups every position, with a CIK or without: the CIK, else the
     LEI, else the CUSIP's issuer part, else the ISIN.
   - A derivative gets neither. Its identifiers are the contract's.

6. **The document is landed, compressed**, before it is parsed. `ingest holdings
   --rebuild` writes every report again from it, so a change to the parser, the
   security master or the issuer rule needs no second fetch. The SEC's request limit
   is the shared client's (ADR 0028).

7. **The trial measures one quarter**: which funds linked and loaded, the days from
   the report date to publication, the weight reported, the weight resolved to a
   security, how many US-equity funds reach the 95% VM-B5 needs, the corporate weight
   whose issuer has a CIK, and the rows and bytes stored.
   A US-equity fund is one with at least 80% of net assets in US common stock.

8. **What waits for the trial's review:** the other quarters; a nightly or quarterly
   refresh; the `panel_holdings` read, with its `mart` view (a grant, ADR 0009); and
   the data-quality checks, whose limits should come from measured numbers.

### The trial's result

Run on the warehouse host on 2027-01-01, on the filings of 2026 Q4, and accepted by
the owner the same day.

- All 16 funds linked and loaded: 55,861 positions from 536 filing headers, 3.7 MB
  landed and 24.7 MB in core. DBC and GLD read as filing none.
- Reports became public 52 to 61 days after their date. The dates run from
  2026-08-31 to 2026-10-31.
- All six US stock funds are over the 95% VM-B5 needs (99.1% to 99.97% resolved).

| Fund | Weight % | Resolved to a security % | Companies with a CIK, of all companies % |
|---|---|---|---|
| SPY, VTI, QQQ, DIA | 99.95 to 100.48 | 99.85 to 99.97 | 99.99 to 100 of each fund's |
| IJH, IWM | 103.63, 111.93 | 99.79, 99.14 | 99.79 of 99.79, 99.10 of 99.24 |
| AGG, BND | 101.92, 99.75 | 0, 0 | 17.24 of 24.95, 17.96 of 28.36 |
| EFA, VEA | 99.94, 100.52 | 5.48, 11.48 | 8.40 of 98.55, 13.72 of 99.37 |
| EEM, VWO | 102.07, 103.59 | 2.22, 1.68 | 19.54 of 98.76, 20.27 of 99.53 |
| IEI, BIL, TIP, MUB | 99.54 to 100.91 | 0 to 1.10 | no companies |

- **A fault found.** 51 LEIs were two issuers, HSBC, Alibaba and Toyota among them:
  the shares by LEI, the bonds by CIK. The rule added in §5 joins them. Learning from
  every CUSIP would have joined three to the wrong company (Equity Residential's
  operating company to AvalonBay, Santander Holdings USA to Webster Financial, First
  Citizens to CIT), which is why only companies that still trade count.
- **Left as it is:** a bought company's own old bonds keep its CIK, and a subsidiary
  with its own LEI stays apart from its parent. Both are the look-through project's
  LT-4.

## Consequences

- Holdings are about 60 days old when they become known, and quarterly. A fund that
  trades often may hold something else by then.
- A mutual-fund-with-ETF-class structure (Vanguard's) reports the whole series, every
  class together. Weights are unaffected; share counts and values are the series'.
- The issuer links are today's, not dated: they answer "who issued this", not "who
  was thought to have".
- Not covered by the issuer rule: a subsidiary with its own LEI or CIK is not joined
  to its parent; a foreign share is joined to its US-listed ADR only when a followed
  fund holds the ADR; and exposure through a single-name derivative is not counted.
- Each filing of a followed trust has its header read once. iShares Trust files
  several hundred reports a quarter, so the first run of a quarter takes minutes.

## Alternatives considered

- **The SEC's quarterly bulk data sets** (the roadmap's wording). About 11 GB for the
  28 published quarters, nearly all of it for funds not on the list.
- **FMP's holdings endpoint.** Simpler to read and fresher, on a plan costing about
  $1,200 a year against $264 today, with no history of what was known when.
- **The issuers' daily files.** Fresh, but each has its own format and terms, and
  yesterday's file is gone tomorrow. `core.fund_report.source` leaves room for one.
- **The LEI alone as the issuer key.** Missing on large US companies in the first
  filing read.
- **Match funds by name.** iShares and Vanguard have many near-identical names; a
  wrong link would be silent.
