# ADR 0028: Point-in-time industry classification from SEC EDGAR filing headers

- Status: Accepted
- Date: 2026-12-02
- Implemented by: not yet; milestone M0b of the
  [factor platform roadmap](../plans/factor-platform-roadmap.md#m0b--point-in-time-classification-history)
- Related: [ADR 0016](0016-sharadar-identity-and-survivorship-floor.md) (identity and
  the dead), [ADR 0017](0017-vendor-access-is-one-library-not-a-distribution-per-vendor.md)
  (source clients), [ADR 0023](0023-factor-data-platform.md) (the model that needs
  industries), [ADR 0025](0025-bulk-point-in-time-panel-reads.md)
  (`panel_classification`)
- R-IDs: R1, R2, R6, R10

## Context

Industry factors are central to a Barra-style model: each stock belongs to an
industry, and each industry has a return every day.

fafnir's classification is as of today only. `ref.sector` and `ref.industry` hold
FMP's vocabulary, Sharadar's names are mapped onto it, and
`core.vendor_security` holds Sharadar's SIC code and Fama industry. None has
history. The fundamental panel says so: its sector is "today's"
([fundamentals.md](../fundamentals.md)).

For a model with history from 1999 that is a look-ahead: a company is given, in
2003, the industry it is in today. It is also weak where it matters most. On
2026-12-02, 2,127 delisted securities had no sector, and Enron was classified
under capital markets, the code the SEC gave it in bankruptcy, having been an
energy company for all of its trading life.

The owner decided that a point-in-time classification is a prerequisite: no
factor history is computed until it exists. Licensed GICS history is out of scope
(no vendor purchase in this project).

Every filing on SEC EDGAR carries, in the SGML header of its full-text
submission, the filer's Standard Industrial Classification code as assigned by the
SEC. A sampling check on 2026-12-02 read four annual reports across the history of
each of 42 companies and compared the header code in each:

| Company | Header SIC by filing year |
|---|---|
| Riot Platforms | 2835 (2009–2020), 6199 (2026) |
| MARA Holdings | 4950 (2011), 6794 (2015), 7374 (2022), 6199 (2026) |
| MicroStrategy / Strategy | 7372 (1999–2017), 6199 (2026) |
| Amazon | 2731 (1998), 5961 (2007 on) |
| Enron | 5172 (1997–2000), 6211 (2001) |
| Corning | 3220 (1994), 3661 (2003), 3357 (2014 on) |
| Danaher | 3585 (1994), 3823 (2002 on) |

The header records the code at the time of filing; it is not re-stamped with
today's. Companies that did not change business showed one code throughout.
Headers exist from 1993–1996 depending on the filer; those of the mid-1990s use a
different layout, in which the code sits in the description text.

## Decision

### 1. The history comes from EDGAR filing headers

For each security with a CIK, fafnir reads the header of filings across its
history and records the SIC code in each. Consecutive filings with the same code
form one interval; a change of code starts a new interval on the filing date at
which it first appears.

- **Which filings.** One per CIK per quarter is enough to date a change to within
  a quarter: the first 10-K or 10-Q of the quarter, else the first filing of any
  form. The quarterly form indexes
  (`/Archives/edgar/full-index/YYYY/QTRn/form.idx`) list every filing by CIK from
  1993, so the selection needs no per-company request.
- **How much.** About 20,000 to 25,000 CIKs over up to 110 quarters; after
  selection, on the order of one million header reads, each the first few
  kilobytes of a file (an HTTP range request). At the SEC's fair-access limit of
  10 requests a second this is about 30 hours of fetching, spread over a few
  nights, resumable from a watermark.
- **Going forward.** A nightly step reads the day's index and the headers of new
  filings by known CIKs, so a change of code is recorded when the SEC first shows
  it.

`fafnir.sources.edgar` is the client (ADR 0017): it declares a User-Agent as the
SEC requires, throttles below the limit, and imports nothing from the database
layer.

### 2. A history table, and a versioned map to model industries

- `core.security_classification_history(security_id, scheme, code, valid_from,
  valid_to, knowledge_source, source, source_ref, ingestion_run_id)`. `scheme` is
  `sic` for these rows. `valid_from` is inclusive and `valid_to` is inclusive or
  NULL, as `valid_*` columns are everywhere else. `knowledge_source` is `filed`
  for an interval that starts at a filing, and `carried_back` for the stretch
  before a security's first matched filing (see §4). `source_ref` is the accession
  number of the filing that established the interval.
- `ref.industry_map(map_version, scheme, code, ff49_code, model_industry)`: SIC to
  the 49 Fama-French industries by their published SIC ranges, and those to about
  30 model industries. `fu` proposes the grouping from estimation-universe counts
  (at least 20 names per industry, thinner ones merged); the map is stored here,
  versioned, and a model definition names the version it uses.
- `mart.fn_classification_as_of(date)` and `mart.v_classification_history` are the
  readers' view.

The table is general. A second scheme (a licensed one, or NAICS) is more rows with
another `scheme`.

### 3. It does not replace today's classification for screens

`ref.sector`, `ref.industry` and `core.v_security_classification` are unchanged.
`duk ls`, `duk sc` and the fundamental panel keep the current vocabulary. Making
the panel's sector point-in-time is possible once this history exists and is not
part of this decision.

### 4. What cannot be known is marked, not invented

- **Before the first matched filing.** A security that traded before its first
  filing on EDGAR gets its earliest known code carried back to its first trade
  date, marked `carried_back`. The factor model may use it, flagged.
- **No CIK, or no filing.** The security has no history rows. The model keeps it
  out of the estimation universe and imputes its industry exposure. A DQ check
  reports the count.
- **A code the map does not cover.** The row is stored with the code; the map
  reports it as unmapped until a person extends the map.

### 5. It is reviewed before any backfill

M0b ends with a review by the owner of coverage by year, the unmatched and
carried-back counts, the largest intervals by market cap, and a sample of changes
checked by hand. The factor backfill (M9) does not start before that review.

## Consequences

- The model's industries follow each company through time, including the dead.
  The look-ahead that a current-only classification would have built into every
  industry factor return is removed.
- A data-sourcing job moves to the front of the project. It needs outbound access
  from the host to `www.sec.gov` (milestone P1) and several nights of fetching.
- SEC-assigned SIC is coarse and sometimes surprising. Enron ends under 6211
  (security brokers) and TE Connectivity sits under 5065 (electronic parts
  wholesale). The code is the SEC's assignment for its own review purposes, not a
  commercial classification. The map to about 30 industries absorbs most of the
  coarseness; the oddities are a stated limitation.
- A change is dated at the first filing that shows it, which can lag the change in
  the business by up to a quarter and is never early. That is the right direction
  for a point-in-time series.
- Dead names without a CIK remain unclassified. How many is measured in M0b.

## Alternatives considered

- **Today's SIC mapped to Fama-French industries, applied to all history.** No
  sourcing work, and it could have started at once with a history table filled
  from nightly snapshots going forward. It leaves the look-ahead in the whole
  backfill. This was the engineering recommendation; the owner chose correctness
  over schedule.
- **Today's eleven sectors.** Coarser still, with the same look-ahead.
- **Licensed GICS history.** The standard for commercial risk models, and outside
  this project's scope.
- **EDGAR's company JSON (`data.sec.gov/submissions`).** One request per company,
  but it returns the current SIC only.
- **SIC from the text of each 10-K's cover page.** Parsing free text for a fact
  the header already states in a fixed field.
