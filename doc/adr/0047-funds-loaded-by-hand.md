# ADR 0047: Funds loaded by hand: the record, prices from a file, and published splits

- Status: Accepted
- Date: 2026-12-31
- Related: [ADR 0006](0006-curated-fund-universe.md) (funds a vendor feeds),
  [ADR 0015](0015-multi-vendor-provenance-and-precedence.md) (which source wins),
  [ADR 0020](0020-an-unfed-security-is-frozen-not-stale.md) (the frozen-feed marker),
  [ADR 0045](0045-fund-holdings-from-nport.md) (holdings from the SEC), and the
  [fund look-through roadmap](../plans/fund-look-through-roadmap.md)

## Context

No vendor fafnir uses prices mutual funds. ADR 0006 declared the few that were wanted
and took them from FMP, which was switched off on 2026-11-07, so a new fund has no way
in and the ones FMP fed stopped there. The owner can get a fund's NAVs and its published
splits by asset class, geography and sector, and will supply them as files now and then,
weekly or monthly. The prices are for `duk` to serve. The splits are for attribution and
risk analysis when look-through reads them.

## Decision

1. **Three commands, one per step**, under `fafnir fund`: `add` puts the fund in the
   security master, `prices` loads NAVs and distributions, `mix` loads the splits. Each
   runs when there is something to load; none is in the nightly.
2. **A fund loaded by hand is an ordinary security.** Its NAVs are `core.daily_price`
   rows and its distributions `core.corporate_action` rows, with `source = 'operator'`,
   and `fafnir adjust`'s arithmetic runs at the end of each load. Every price read works
   with no change. A NAV is one price a day, so open, high, low and close are equal and
   volume is 0, as for the funds FMP fed.
3. **A fund FMP used to feed is taken over with its history.** One a vendor still feeds
   is refused. `ref.manual_fund` lists the funds loaded this way.
4. **A file loads whole or not at all.** Every problem is listed with its line or date.
   Nothing is quarantined and no flag is raised: the person who can fix the file is
   there. A date the market was closed, one still to come, or two NAVs for one day is a
   problem.
5. **What is stored is not rewritten unasked.** Downloads overlap, so a value already
   stored is passed over, and a different one stops the load. `--revise` takes the file's
   value over an earlier file's, never over a vendor's.
6. **Raw NAVs only, and distributions with them.** fafnir's factors are the only
   adjustment in the system (ADR 0001). A NAV is published in cents, so a file mostly off
   the cent is taken for an adjusted download and refused unless `--any-precision` says
   otherwise. Without distributions total returns are price returns, so every load of a
   fund with none on file says so.
7. **The frozen-feed marker follows the last NAV**, so a fund loaded monthly is never
   called stale. The marker already means that no feed serves the security.
8. **Splits are stored as published** in `core.fund_mix`: one per fund, dimension
   (`asset_class`, `region`, `country`, `sector`) and date. The file's header states
   whether a share is a percentage or a fraction. Shares may add up to less than 100%,
   and nothing is scaled. A sector takes the security master's name for it and a country
   its two-letter code, with the file's own label kept beside; other labels stay as
   written. A corrected file is stored beside the one it corrects and is current from
   then on.
9. **Any fund or ETF may have splits.** A fund that files no Form N-PORT has no other
   source.
10. **`duk fund mix` serves them**, over a DSN or the HTTP API, from `mart.v_fund_mix`. As
    of a date it returns the newest split published by then.

## Consequences

- **Filed holdings are better than splits where a fund has them.** Most US mutual funds
  file Form N-PORT. A fund added with its trust's CIK can be followed with `fafnir
  holdings funds add`, and its positions add up by issuer; a split by sector never can.
  Look-through should read the holdings first, a split only where there are none, and
  the owner's own file before either (LT-R8).
- **portable does not read the splits yet.** LT-2 of the look-through roadmap is where it
  starts to.
- **The sector names are matched, not the schemes.** A fact sheet's sectors are usually
  GICS. Its eleven map one to one onto the security master's, and a few companies sit in
  different ones.
- **A NAV that is only monthly gives monthly returns.** A daily risk model has little to
  work with, and the gap check raises one `sparse_coverage` flag for the fund, to be
  accepted.
- **A distribution between two monthly NAVs** is valued against the last NAV before its
  ex-date, which may be weeks old. The factor is then close, not exact.

## Alternatives considered

- **`track add` and the FMP loader** (ADR 0006): its vendor is switched off.
- **A new price source.** Rejected for now: the owner chose files, and a file loader is
  needed for any fund a source lacks.
- **A row in `core.fund_holding` per split line.** Rejected: that table is positions as
  filed, and a sector is not a position.
- **`actions add` for each distribution.** It still works for one; a history of monthly
  dividends needs a file.
