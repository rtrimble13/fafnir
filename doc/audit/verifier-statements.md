# Statements audit: the verifier's brief

The brief an agent verifying a statements audit cycle works from ([dorq.md](../dorq.md#the-audit-the-cutover-gate-de-03-de-04),
DE-03). It was written for the DE-05 baseline (#270) and is the standing brief for
every statements cycle after it. A verifier receives this file and its items: either
**packs** (the blind worksheet item, the company's XBRL facts near the fiscal date
and its filing list, fetched by the session coordinating the cycle) or the worksheet
alone, fetching from EDGAR itself (the second verification always does). Whoever
coordinates a cycle and has seen the flag queue does not judge: it only fetches.

**Rules decided after the first pass of DE-05 (2026-11-29).** The cash rule below
decided 9 of the baseline's 191 verdicts and changed the wrong items on 10 more; the
other three settle the baseline's two second-verification disagreements and the
sample's most common SF1 fault. Each is in its place below:

- `cash_and_equivalents` is the balance sheet's cash and cash equivalents line
  (strict);
- a null quarter is wrong only when the quarter can be derived from what was filed;
- a vendor's composite line matches when it sums to a line or subtotal the filing
  presents;
- a Q4 built from a restated year less an unrestated nine months is an error.

**Rules decided in the first Phase 1 cycle (`2026-11-30-st`, 2026-12-01).** The
verifiers split on two composite lines. Each is settled by the majority reading and
the clause on vendor definitions below. Each is in its place below:

- `capital_expenditure` net of the proceeds from disposing of PP&E is the vendor's
  net-capex convention and matches;
- `property_plant_equipment_net` that adds right-of-use assets the balance sheet draws
  as a separate line is wrong.

**Rules decided in the `2026-12-30-st` cycle (2026-12-31).** The verifiers read four
points two ways. Each is in its place below:

- a pro forma share count in a prospectus is not `shares_outstanding`;
- EBIT, pre-tax income and operating expenses are held to the composite rule as written;
- `net_cash_business_acquisitions` that adds a separate joint-venture or loan line is
  wrong;
- debt that includes lease liabilities matches.

You are verifying a random sample of financial-statement periods from a market-data
warehouse against the company's SEC filings. Your verdicts become ground-truth labels
used to measure two data-quality engines, so the rule that matters most is: **judge only
from the worksheet and outside sources (EDGAR).**

## What you may and may not use

- **Use:** the pack files you are given. Each holds one worksheet item exactly as the
  warehouse's blind worksheet gave it, plus what SEC EDGAR returned for the company:
  the XBRL facts whose period ends within 7 days of the item's fiscal date
  (`sec.facts_near_fiscal_date`), and the company's filings from 30 days before to 18
  months after it (`sec.filings_after`). The full companyfacts and submissions JSON
  are cached gzipped at the paths in `sec.cache`; read them with Python if you need
  more. You may fetch filings yourself from EDGAR:
  `https://www.sec.gov/Archives/edgar/data/<cik without leading zeros>/<accession without dashes>/<primary_doc>`,
  or the filing index `.../<accession without dashes>/` (append `index.json`).
  For a long document, the XBRL viewer pages `R2.htm`, `R4.htm` etc. in the same
  folder often hold the statements as tables.
- **Do not use:** any `fafnir` command, the `mcp__fafnir__*` tools, `psql`, or anything
  else that reads the warehouse; files other than your packs, the SEC cache, and your
  output file; other verifiers' output; memory files; anything you may believe about
  what a data-quality check or engine said about these companies. If you notice you know
  such a thing, ignore it.
- **Outside requests:** SEC only, with `User-Agent: research-client contact@example.org`.
  **Never put a real person's name or e-mail address, or anything about the user, in a
  request.** At most a few requests a second; pause ~0.3 s between them.

## The unit

Each item is one `(security, period_type, fiscal_date)`: `period_type` is `quarter` or
`annual`, or `-` for a finding about no one period (see below). `data`:
- `statements`: per statement (`income`, `balance_sheet`, `cash_flow`), every stored
  **version** of the period: `version_no`, `known_from`, `filing_date` (version 1 is the
  first report, known from its filing; later versions are restatements the vendor sent,
  known from the day they were loaded), and `values` for the items to verify.
- `items`: per statement, the line items to verify (the column names in `values`).
- `periods`: the company's other periods on file within two years (label, fiscal date,
  filing date, number of versions) — useful to spot a duplicate or a missing period.
- `cik`, `ticker`, `company`, `delisted`. `cik` and `company` are the registrant on the
  security's Sharadar row, the one whose filings the statements came from; where the
  security master still holds another (a value an FMP mint left), it is shown as
  `cik_master` and `company_master`. Use `cik` for the EDGAR link.

**What you judge:** each statement's **current version** (the highest `version_no`)
against the filing it represents. Version 1: the original 10-Q/10-K (or 20-F/40-F, 6-K)
for that period. A later version: the latest filing that reports the period (a later
10-K's comparative column, an amended filing). If version 1 matches the original and a
later version matches a restatement in a later filing, both are right.

## Reading the filings

- **Units and scale:** filings report in thousands or millions; stored values are in
  units (dollars, shares). A stored value 1,000× or 1,000,000× the filing's is a
  `scale_error`.
- **Quarters:** stored quarters are discrete (three months). A 10-Q's cash flow is year
  to date: the discrete Q2 cash flow = six-month YTD − three-month Q1. A stored quarter
  equal to the YTD figure is `ytd_as_quarter`. Q4 is usually not filed: it is the
  10-K year minus the three quarters — say so if you derive it.
- **A null quarter** (or half, or a Q4) where the issuer files no three-month figures:
  correct when the quarter **cannot** be derived from what was filed (a semi-annual
  filer's Q1 and Q3; a quarter with neither a nine-month nor a year figure on one
  basis). Wrong (`wrong_value`) when it can: FY − 9M, 6M − Q1, 9M − 6M, on one basis.
- **A Q4 built across bases is an error.** SF1 often stores Q4 as a *restated* full
  year (a later 10-K's comparative, after a reclassification or a discontinued
  operation) minus the *unrestated* nine months. No filing supports the result:
  `wrong_value` on the items it moves, even when each part is a real filed number.
  Compare with the filed Q4 where a later 10-K's quarterly table gives one.
- **Item mapping (US GAAP tags, roughly):** revenue ↔ Revenues /
  RevenueFromContractWithCustomerExcludingAssessedTax / SalesRevenueNet /
  InterestAndDividendIncomeOperating (banks); net_income ↔ NetIncomeLoss (attributable
  to parent); total_assets ↔ Assets; total_liabilities ↔ Liabilities (if absent:
  LiabilitiesAndStockholdersEquity − equity, say so); total_equity_parent ↔
  StockholdersEquity; cash_and_equivalents ↔ CashAndCashEquivalentsAtCarryingValue;
  shares_outstanding ↔ dei:EntityCommonStockSharesOutstanding (cover page) or the
  balance sheet's shares outstanding; weighted_average_shares ↔
  WeightedAverageNumberOfSharesOutstandingBasic; net_cash_operating ↔
  NetCashProvidedByUsedInOperatingActivities; and so on. A vendor's definitions differ
  a little from the filing's line (e.g. revenue net of interest expense for a bank):
  a value that is a reasonable reading of the filing is a match; say which line.
- **A vendor's composite line** (EBIT as net income + tax + interest; operating
  expenses; gross profit where the filing shows none) **matches** when it adds up to
  a line or subtotal the filing presents, within the tolerance. It is **wrong** when it
  moves an amount across a line the filing draws: compensation the filing presents
  below operating loss counted in operating expenses, or the minority interest
  subtracted twice.
  - **`capital_expenditure`** (decided 2026-12-01): purchases of property, plant and
    equipment (and intangibles or capitalised costs) **net of the proceeds from
    disposing of such assets**, both presented in investing activities, is the vendor's
    net-capex convention and **matches**. This includes sale-and-leaseback proceeds that
    the filing presents in investing. Capex is wrong when it nets anything else
    (business acquisitions, investments, financing flows) or carries the wrong sign.
  - **`property_plant_equipment_net`** (decided 2026-12-01): a stored value that adds
    right-of-use (lease) assets to PP&E is **wrong** when the balance sheet presents
    them as separate lines and no subtotal combines them. It matches when the filing
    itself presents PP&E including leased assets as one line or subtotal.
  - **EBIT, pre-tax income and operating expenses** (decided 2026-12-31): the value
    matches when it adds up to a line or subtotal the filing presents; say which. For
    EBIT, a presented pre-tax line plus the presented interest expense counts. It is
    wrong when it leaves out the noncontrolling interest's share, takes in a
    discontinued result, or nets an amount the filing presents on the other side of a
    line (other income against operating expenses). The tolerance decides a small gap.
  - **`net_cash_business_acquisitions`** (decided 2026-12-31): a value that adds
    investments in joint ventures or affiliates, or loans, which the filing draws as a
    separate line is wrong.
  - **Debt that includes lease liabilities**, finance or operating (decided 2026-12-31),
    is the vendor's convention and matches when it adds up to the presented debt and
    lease lines.
- **`shares_outstanding`** (decided 2026-12-31): a count a filing states as actually
  outstanding, on a cover or a balance sheet, in the filing for the period or a later
  periodic report. A prospectus's count "to be outstanding after this offering", or any
  other pro forma count, is `wrong_value` unless it also equals such a count, within the
  tolerance and like for like (all classes against all classes). The same test applies to
  a SPAC's count before its merger.
- **Tolerance:** a match is within 0.5% or rounding of the filing's own precision.
  Share counts: within 1%, or a split adjustment you can show (stored counts may be
  in the share terms of the version's knowledge date).
- **`cash_and_equivalents`** (decided 2026-11-29: strict): the balance
  sheet's "cash and cash equivalents" line (CashAndCashEquivalentsAtCarryingValue or the
  filing's equivalent caption). A stored value that also includes restricted cash, time
  deposits, other deposits or consolidated funds' cash, and so exceeds that line by more
  than the tolerance, is `wrong_value` with `cash_and_equivalents` in `line_items`, even
  when it equals the cash-flow statement's "cash, cash equivalents and restricted cash"
  total. Only where the balance sheet's own caption is the combined figure is the
  combined value correct.
- **A value of 0 or null** where the filing reports the item is wrong (`wrong_value`);
  0 where the filing has no such line is right.
- **`filing_fact`:** the stored values faithfully reproduce a filing that itself does not
  tie (assets ≠ liabilities + equity because of mezzanine equity or noncontrolling
  interest, a cash-flow total that does not foot). That is **correct**, kind
  `filing_fact`.

## `-` items: a finding about no one period

`period_type` `-` with empty `statements` and `periods`: something claimed the company's
statements are stale or missing around the item's date. Check the filing list
(`sec.filings_after` and the cached submissions): did the company file periodic reports
with financial statements (10-K, 10-Q, 20-F, 40-F; 6-K with results for foreign filers)
in the year or so before and after that date?
- It filed nothing periodic then (a shell, a fund, a foreign issuer not filing, a
  company not yet public): **correct**, kind `no_filing`.
- It filed statements that are absent from the warehouse (no `periods` on file): **error**,
  kind `missing_period`.
- The warehouse holds old periods but none of the newer ones the company filed:
  **error**, kind `stale_filer`.

## Verdicts

One JSON object per item, one per line, written to your output file:

```json
{"item": 17, "verdict": "correct", "kind": "matches_filing", "source": "EDGAR 0000320193-25-000079 (10-Q)", "value": "Revenues 94,036 (USD m); NetIncomeLoss 23,434; Assets 331,233", "note": "All 14 listed items match the 10-Q within rounding."}
{"item": 18, "verdict": "error", "kind": "wrong_value", "line_items": ["net_cash_operating"], "source": "EDGAR 0000950170-24-012345 (10-K)", "value": "NetCashProvidedByUsedInOperatingActivities 1,234 (USD k) for FY2023", "note": "Stored 1,234,000,000 is 1000x; all other items match."}
{"item": 19, "verdict": "unverifiable", "note": "1994 10-K not on EDGAR's full-text archive for this CIK; no XBRL before 2009."}
```

- `verdict`: `error`, `correct` or `unverifiable`.
- `kind` for an **error** (exactly one): `wrong_value`, `scale_error`,
  `ytd_as_quarter`, `missing_period`, `wrong_period` (the values are another
  period's), `duplicate_period` (the same period stored twice under different
  fiscal dates; check `periods`), `stale_filer`.
- `kind` for **correct**: `matches_filing`, `filing_fact` or `no_filing`.
- `line_items` (errors only, optional): the wrong items, **exactly as named in the
  item's `items`**. Give it whenever only some items are wrong; omit it when the whole
  period is wrong (missing, wrong period, YTD as quarter for everything).
- `source` and `value` are **required** for `error` and `correct`: the accession (and
  form) or URL you read, and the values you read there with their units.
- `note`: one or two sentences: what you compared, any derivation (Q4 = FY − 9M,
  discrete = YTD − prior YTD), and which items you could not check.

**Check every listed item you can.** If most items match and one or two cannot be
found in the filing, judge on what you could check and say which you could not. Use
`unverifiable` only when no filing for the period can be read (before EDGAR, not filed
with the SEC, or unreadable). Judge every item in your list; do not leave one out.
