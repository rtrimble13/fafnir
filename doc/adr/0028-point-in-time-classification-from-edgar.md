# ADR 0028: Point-in-time industry classification from SEC EDGAR filing headers

- Status: Accepted
- Date: 2026-12-02
- Implemented by: migration 0052, `fafnir.sources.edgar`,
  `fafnir.ingest.classification`, `fafnir ingest classification`,
  `fafnir classification show|map load`, `duk.datasource.db.classification`
  (v3.17.0); milestone M0b of the
  [factor platform roadmap](../plans/factor-platform-roadmap.md#m0b--point-in-time-classification-history).
  Not yet loaded or reviewed.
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

## Amendment (2026-12-03): what M0b built

The decision stands. These are the places the build departs from, or adds to, the
plan above and the roadmap, each found while building it.

1. **No Fama-French map is seeded.** The build could not reach Kenneth French's data
   library, and the 49 industries' SIC ranges are not written from memory into a
   table every factor run would trust. `ref.industry_map_version` records each
   version's source file, its sha256 and its provenance (`published`, `grouped`,
   `draft`), and a version never changes. `fafnir classification map load` reads
   French's `Siccodes49` file strictly: every industry once, ranges upward, no code
   in two industries. Its format is the one this plan describes; the parser has
   **not** been run against the published file, and loading it is an operator step
   before M9.
2. **What a 1994 header looks like.** Recorded on 2026-12-03: the 1994 headers of
   GE, IBM, Apple, Corning and Danaher give the code alone
   (`STANDARD INDUSTRIAL CLASSIFICATION: 3600`), with no description; from at least
   1997 the field is `DESCRIPTION [nnnn]`. Both are parsed; `header_layout` records
   which (`legacy`, `bracketed`, or `none` when the block has no code). `0000` is
   read as no code.
3. **Whose code.** A header can name several parties, each with its own CIK and
   code. The code is read from the block of the CIK the index listed the filing
   under: a Form 144 lists the issuer, and its header also names an individual with
   no code.
4. **The as-of read does not return `valid_to`.** An interval's end is the day before
   the next filing that changes the code, which is known only after the date asked
   about. `mart.fn_classification_as_of` returns the code in force, `valid_from`,
   `knowledge_source` and `source_ref`; the whole history, with `valid_to`, is
   `mart.v_classification_history`, for a reader that joins as of each date itself.
5. **No overlap, without an extension.** The "exclusion constraint" of the roadmap
   would need `btree_gist`; a deferred constraint trigger enforces the same rule at
   commit, as migration 0049 did for its own range.
6. **Same-day disagreement.** Headers filed the same day that give different codes
   change the code only if none of them shows the code in force; otherwise the
   day's most frequent code (the lowest on a tie) takes over. A change is never
   dated on a day that still shows the old code.
7. **Two more checks.** `classification_coverage_low` (under 90% of securities
   trading today with statements are classified) and `classification_disagrees`
   (today's filed code against Sharadar's row, `info`) join the four planned.
8. **Reading headers.** Measured: EDGAR honours a byte range only on a request
   that accepts gzip; otherwise it sends the whole file. The client sends the range
   and stops reading at the header's end tag in either case (at most 64 kB).
   Quarterly indexes are read as `form.gz`, a tenth of `form.idx`.
9. **Enron's code.** The plan reads Enron's 6211 as "the code the SEC gave it in
   bankruptcy". Its 10-K filed on 2001-04-02, eight months before the bankruptcy,
   already gives 6211; its 1997 10-K gives 5172. The reassignment came earlier than
   the plan says. It does not change the decision: the header records the code at
   filing either way.
10. **Counting.** From 1993 Q1 to 2026 Q4 is 136 quarters, not 110.

What is still unverified: the Fama-French parser against the published file; the
request count and duration of a full backfill (estimated, not measured); the share
of securities with a CIK, and with headers, which the M0b review measures; and the
SEC's response to sustained reading at 8 requests a second.

## Amendment (2026-12-03): the quarter's choice prefers the foreign filer forms too

[ADR 0030](0030-estimation-universe-attributes-point-in-time.md) reads a security's
SEC filer status from the forms landed here. Decision 1's "first 10-K or 10-Q,
else the first filing of any form" left a foreign private issuer, which files no
10-K or 10-Q, with whatever it filed first in a quarter. The quarter's choice is now
the first **report** (`fafnir.sources.edgar.REPORT_FORMS`: the 10-K and 10-Q family,
20-F, 40-F and 6-K, amendments included), else the first filing of any form, in the
backfill and the nightly alike. The headers still give the SIC code as before;
only which filing a foreign filer's quarter lands changes. Nothing had been loaded,
so no landed history moves.

## Amendment (2026-12-04): a header EDGAR will not serve is passed over and recorded

On its first day the backfill hit a filing EDGAR would not serve, an HTTP 502 or
504 after the client's four tries, every 5 to 75 minutes. Each one ended the run
(#322). The loader now passes
such a header over and reads it once more at the end of its quarter or day. If it is
still unanswered, the header is recorded in the run (`params.result.unanswered_filings`)
and the quarter or day still counts as read.

This is decision 4's rule in the loader's terms: what was not read is not invented.
No interval is made from the missing header. The interval before it simply runs
until the CIK's next header, so a change of code is seen one filing late, at worst a
quarter. Re-reading the quarter (`--backfill --from Q --to Q`) lands the header
later, and the next build dates the change correctly.

Many headers unanswered still end the run as before (`TransientSourceError`, the
CLI's exit 75): ten in a row, or more than 2% of a quarter's reads after the second
read. That is EDGAR out of reach, not one file.

## Amendment (2026-12-11): a code is dated only by a filing public on that date; the 2000 layout

The M0b review (2026-12-11) checked twenty code changes against EDGAR. It found two
faults in the history, both fixed in 3.35.0.

**Filings dated before they were public.** EDGAR lists some filings under a date
on which nobody outside the SEC could read them:
- SEC correspondence (`UPLOAD`, `CORRESP`) is released months later, and its header
  gives the company's details as of the release. Petra Acquisition's UPLOAD dated
  2021-10-25 already names it Revelation Biosciences, a name it took on 2022-01-11.
- A draft registration statement (`DRS`, `DRS/A`) and the letters about one
  (`DRSLTR`) are confidential when filed and made public later.

Before 3.35.0 these could be a quarter's choice and date a change: 1,153 intervals
came from `UPLOAD` headers and 3,878 from `DRS`, including 148 code changes. That is
look-ahead, which decision 2 rules out. They are now never chosen
(`NOT_PUBLIC_FORMS`), and the build passes over any landed before. A quarter whose
only header was one of them now has no header. Its change is seen at the CIK's next
public filing: later, never earlier.

**The 2000 layout.** From June to November 2000, EDGAR's headers write the
bracketed code with its `]` on the next line (`STANDARD INDUSTRIAL
CLASSIFICATION:\t [6022`). The parser read no code from 16,118 such headers. A
change made then was dated at the next readable header, up to about six months
late. The field ending in an open bracket now reads as `bracketed`. The headers
already landed keep the field's text in `sic_description`, so the build reads
their code from it (`code_of_landed`) without fetching them again.

**What stays late, by design.** The loader reads one header per CIK and quarter,
preferring a report (decision 1). A change shown first by an 8-K, a merger's 425,
an 8-A or an insider's Form 4 is dated at the next header read. In the review's
sample, 15 of 20 changes were 6 to 91 days late on that account. A blank-check
company recodes when its merger is announced, often months before it closes.
Being late never looks ahead. Reading every filing's header instead would multiply
the requests many times over, so this is recorded as a known limitation, not
changed.

