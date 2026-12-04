# ADR 0030: The estimation universe's attributes: SEC filer status on the date, and a nightly snapshot of the rest

- Status: Accepted
- Date: 2026-12-03
- Implemented by: migration 0054, `duk.datasource.panels.panel_filings` and
  `panel_attribute_snapshots`, `duk panel filings|attribute-snapshots`,
  `fafnir ingest attribute-snapshot`, the `attribute_snapshot_stale` check, the
  status forms in `fafnir.sources.edgar.REPORT_FORMS` (v3.20.0); fafnir's half of
  milestone M4b. fu's half is its ADR 0003, amendment of 2026-12-03 (M4b), fu 0.4.0.
- Related: [ADR 0025](0025-bulk-point-in-time-panel-reads.md) (the bulk reads and
  their lineage block), [ADR 0028](0028-point-in-time-classification-from-edgar.md)
  (the EDGAR headers this reads), fu's ADR 0003 (the estimation universe)
- R-IDs: R1, R2, R6, R7, R11

## Context

fu's estimation universe (ESTU) is the set of stocks each daily regression is fitted
on. Most of its rules are point in time: price, history, liquidity, market cap and
industry use only what was known on the date. Four rules were not, because fafnir
held their inputs only as of today: the exchange, the Sharadar category (which carried
the "US-domiciled common stock" test), the fund and ETF flags, and the trading
currency (`mart.v_security_universe`'s `*_current` columns, ADR 0025). A company
whose domicile or listing changed was judged by its state now across its whole
history: a look-ahead in membership, not in any value.

The owner chose, of three options put on 2026-12-03, to accept the remaining
look-ahead for v1 with three mitigations ("option 2"):

1. Judge domicile by the SEC filer status on the date, from EDGAR filing forms.
2. Record the four remaining attributes nightly from now on, so their history
   accrues.
3. Measure the effect on the M9 one-year pilot, and stop before the full backfill if
   it is material.

## Decision

1. **`panel_filings`**, a bulk read in fu's contract (its ADR 0003 amendment):
   every EDGAR filing header fafnir has landed (ADR 0028) for the securities whose
   CIK it is, with `filing_date <= end_date`, the ones before the range's start
   included, so the reader knows the status in force when the range begins. Columns
   `security_id`, `cik`, `filing_date`, `form_type`; the M3 lineage block. fu reads
   the status from the form types: the 10-K and 10-Q family is a domestic filer,
   20-F, 40-F and 6-K a foreign private issuer. fafnir returns every landed form
   and interprets none.
2. **One rule for a security's CIK**, `mart.v_security_cik`: the Sharadar row's
   (open link, else latest) and, where Sharadar holds none, the master's; the rule
   the classification loader applies (`classification_securities`), now also
   readable through the seam. `mart.v_security_filing` joins the headers to it.
3. **The classification loader prefers status forms.** A quarter's chosen header
   used to be its first 10-K or 10-Q, else its first filing of any form. A foreign
   filer files no 10-K or 10-Q, so its quarter landed whatever it filed first: a
   schedule, a registration. The preference now includes 20-F, 40-F and 6-K
   (`REPORT_FORMS`), in the backfill and the nightly alike, so a foreign filer's
   status is dated by a filing that states it. Nothing is loaded yet, so no landed
   history changes.
4. **`core.security_attribute_snapshot`**: per security, the exchange, vendor
   category, trading currency and fund and ETF flags, exactly as
   `v_security_universe`'s `*_current` columns compute them, recorded by
   `fafnir ingest attribute-snapshot`, a nightly upkeep step after the
   classification. The first snapshot writes every security; later ones write a
   row only where the five attributes differ (`IS DISTINCT FROM`) from the
   security's latest row, so the table is a history of changes. A row holds from its
   `snapshot_date` (the run's US Eastern date) until the security's next row. A
   second run the same day replaces that day's rows with what it finds and drops a
   change undone within the day. A snapshot is never written behind one already
   recorded. Nothing before the first snapshot is known, and nothing is inferred.
5. **`panel_attribute_snapshots`** serves it in the layout fu's
   `scripts/measure_estu_attributes.py --snapshot` reads: per security, the state in
   force on the range's start (dated the start) and each change recorded after it
   (dated the day it was recorded). `duk panel attribute-snapshots` writes it.
6. **`attribute_snapshot_stale`** (`warn`): the snapshot has begun and has not
   succeeded for more than four days. A change made while it is stopped is recorded
   when it next runs, dated that day: a hole in the history that nothing fills
   later.

## Consequences

- fu's "domestic" test is dated, and redefines "US-domiciled" as the SEC's
  domestic-filer test. Its dating is the landed filing's, which is one header per
  CIK and quarter (two at most, when the nightly adds a status form to a quarter
  that had none): a status change is dated to the quarter's landed filing, not
  necessarily the day it happened.
- The exchange, the instrument category, the fund and ETF flags and the trading
  currency stay current-state in v1. The snapshot makes their history exist from its
  first run; the years before it remain today's state. The M9 pilot measures the
  ESTU-dates on which today's attributes and the snapshot or filer status disagree.
- One more nightly step; the table grows by a row per change, a few dozen a night.
- The read serves only landed headers: a security whose CIK is unmatched, or whose
  filings were never landed, has no rows and is "unknown" to fu, which keeps it out
  of the ESTU (fu ADR 0003).

## Alternatives considered

- **Option 1, accept the look-ahead unchanged.** Declined by the owner.
- **Option 3, reconstruct every attribute's history before the backfill:** the
  exchange from vendor events and venue transfers (ADR 0014), the category from a
  source that does not exist. Declined: a new milestone with an uncertain result.
- **Snapshot every security every night.** About 34,000 rows a night for a history
  that changes a few dozen times; the change-only table answers the same questions.
- **Derive the filer status in fafnir** (a mart function answering "domestic on
  D"). fu owns the rule (its ADR 0003) and may change the form lists in a new model
  version; fafnir serving the raw forms keeps the rule in one place.
