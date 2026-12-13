# ADR 0033: Indicator panels, transforms and composites, read through `duk macro`

- Status: Accepted (2026-12-06, at the owner's Gate B approval of the planning set for
  Operation Fafnir: Economic Indicators; rtrimble13/fafnir#330)
- Date: 2026-12-06
- Implemented by: milestones EI-4 (mart), EI-6 (`duk macro`, the API and MCP) and
  EI-13 (composites) of the [indicators roadmap](../plans/indicators-roadmap.md).
  EI-4 built (3.26.0, migration 0058; amendment below), EI-6 built (3.31.0,
  migration 0061; amendment below), EI-13 built (3.38.0, migration 0062;
  amendment below).
- Related:
  - [ADR 0009](0009-mart-is-the-read-seam.md): mart is the read seam.
  - [ADR 0019](0019-derived-metrics-not-vendor-metrics.md): fafnir derives its metrics.
  - [ADR 0021](0021-http-api-and-api-keys.md): the HTTP API.
  - [ADR 0025](0025-bulk-point-in-time-panel-reads.md): bulk reads and the lineage block.
  - [ADR 0032](0032-indicator-vintages-and-availability.md): vintages and the session rule.
- R-IDs: EI-R1, EI-R3, EI-R4, EI-R5
- Gate A: Q9 and Q11 ([decision brief](../plans/indicators-decision-brief.md#gate-a-decisions))

## Context

The four uses are economic analysis, factor modelling, capital market assumptions and
optimization. Each reads the indicators differently:

- Analysis reads them at their native frequency.
- Factor modelling reads them on NYSE sessions.
- Capital market assumptions read them at month-ends.

Every use needs the values as known at a date. A transform such as year-on-year change
must not mix two vintages: the change as known at T has to use both months as known at
T.

The owner added three composites to v1: leading, coincident and lagging. They follow the
Conference Board's method, and each is computed per as-of date so that it has vintages
of its own.

## Decision

### 1. Storage is long; reads are long or wide

The vintage table is long: one row per series, observation and vintage. Reads return
long rows by default. Wide output, one column per series, is a pivot in `duk`, not a
table.

### 2. Three grids, never interpolated forward

| Grid | Rows | Value |
|---|---|---|
| `native` | one per observation | the observation as known at T |
| `session` | one per NYSE session | the latest observation usable on that session (ADR 0032 §3), with `age_days` (session date less `available_on`) and the `obs_date` it came from |
| `month_end` | one per calendar month-end | the same, as known at the month-end's session |

A value is carried forward on the session and month-end grids, and its age is reported.
A value is never interpolated, and never carried backward.

### 3. Transforms on read, within one vintage

One mart function, `mart.fn_indicator_transform`, supplies these transforms:

- `level`
- `diff`: the difference from the previous observation
- `pct`: the percent change
- `log_diff`
- `yoy`: the change from the same period a year earlier, as a percent, or as a
  difference for a series in percent units

Each transform is computed **within one vintage set**: the as-of-T row and the row it is
compared with are both taken as known at T. A year-on-year change as of T never uses a
revised base month. Ratios and spreads of two series follow the same rule. For example,
the consumer-credit-to-income ratio (`TOTALSL` over `PI`) is computed from both series
as known at T.

There are no z-scores and no diffusion indexes in v1. The composites (§5) are the only
windowed values.

### 4. Derived on read: spreads and ratios

`T10Y3M`, `T10Y2Y` and `T10YFF` are computed by fafnir (ADR 0019). They are not read
from FRED's published spreads.

- The Treasury tenors come from `mart.v_treasury_rate`. That is a read; nothing in the
  Treasury objects changes.
- The fed funds rate comes from the indicator `DFF` (panel `none`).

A spread's `available_on` is the later of its legs' availability dates, and its
`vintage_source` is `derived`. The derivation is a registry row with a version
(ADR 0031). Reads compute it, so nothing derived on read is stored.

The `TOTALSL`/`PI` ratio works the same way.

### 5. Composites: Conference Board style, as of every date, stored with vintages

Three composites are built: `EI_LEADING`, `EI_COINCIDENT` and `EI_LAGGING`. Their
members are named in the inventory (`composite = "leading"` and so on). The v1 members
are listed in the [catalogue](../indicators/catalogue.md).

For an as-of date T, using only vintages available before T:

1. Each member is put on a monthly basis as known at T. A weekly or daily member uses
   its monthly mean. A member is inverted where its sign in the inventory is −1, for
   example initial claims.
2. Each member's monthly change is taken: the symmetric percent change
   `200 × (x_t − x_{t−1}) / (x_t + x_{t−1})` for a level, and the simple difference
   for a series in percent or an index of balance.
3. Each change is standardised by that member's own volatility over an **expanding
   window ending at month m**, the month being computed, using the data as known at T.
   Changes are divided by the standard deviation, and the member weights, equal before
   scaling, are normalised to sum to one. No value at month m uses data after month m,
   and no value as of T uses data unknown at T.
4. The composite's change for month m is the weighted sum of the members' standardised
   changes. A month is computed only if at least half the members have a value as of
   T. The count of members present is a column, and fewer than half gives `NULL`, not a
   partial sum.
5. The changes are cumulated into an index by the inverse of the symmetric percent
   change, and rebased to 100 at the average of a fixed base year, 2016.

**Stored with vintages.** A composite is a series in the registry (source `derived`).
Its values are rows in the vintage table:

- `vintage_source` is `derived`.
- `realtime_start` is the as-of date it was computed for.
- `available_on` is the latest member availability it used.

Rows are change-only, like every vintage: a recomputation that changes nothing stores
nothing. A composite is computed for every date on which a member gained a vintage. The
derivation has a version, and a change of method is a new derivation version, never a
rewrite. Lineage records the member vintages read (EI-R4).

**Rebuildable.** The composite is a deterministic function of the vintage table and the
derivation version. `fafnir indicators composite rebuild --verify` recomputes and
compares, and a difference is a DQ error.

**Known differences from the Conference Board's indexes,** stated in the catalogue:

- The S&P 500 member is absent until an equity index proxy built from fafnir's prices
  is approved (later).
- ISM new orders is replaced by the Philadelphia Fed's series, and the Leading Credit
  Index by NFCI.
- The Conference Board's trend adjustment of the leading index is not applied.
- The quarterly unit labour cost member is left out of the lagging composite.

The result is a composite in the Conference Board's **style**, and it is never labelled
as the Conference Board's index.

### 6. `duk macro`

| Command | Reads |
|---|---|
| `duk macro series [CODE]` | the registry and the catalogue: classification, lifecycle, coverage, licence |
| `duk macro panel leading\|coincident\|lagging\|composites` | a panel as of a date or latest, on a grid, with transforms, long or wide |
| `duk macro obs CODE` | one series, as of a date or latest |
| `duk macro vintages CODE` | every vintage of an observation range: the revision history |
| `duk macro calendar` | release dates in an explicit range |

- **Modes.** `-S db`, the warehouse, is the default once loaded. `-S fred|bls|bea` runs
  dismal and stores nothing; its output says it is live vendor data with no fafnir
  lineage.
- **As of or latest.** The CLI's `--as-of DATE` or `--latest` is required for bulk
  output. A bare call reads latest and prints `latest (revised)` on stderr and in the
  lineage block. The library and bulk reads (`duk.datasource.panels`) require `as_of`
  or `latest=True` and have no default.
- **Strictness.** `--real-time strict|dated` (ADR 0032 §4).
- **CSV for one series' regressors.** `duk macro panel … --for-series DATES.csv --lag 1
  --format csv` writes the indicators lagged to t−1 on the given dates. This is the
  design obligation that lets a univariate engine (arima-garch) read conditioning
  variables later. No change is made to arima-garch.
- **Exact values.** `--format json` writes every value as decimal text, exactly as
  stored (`NUMERIC`), never as a binary float, so that a consumer with a no-float rule
  (portable's invariant 1) can parse it once. The table format rounds for display only.
- **Lineage block** on every bulk read (ADR 0025): the panel's state view, the ingestion
  runs, the landing payloads, the dismal versions, the derivation versions, the
  `as_of` date requested (or `latest`), and the real-time strictness. A consumer checks
  the block's `as_of` against its request and refuses a mismatch.
- **Labels as known at the date.** `USREC` and `USRECM` read as of T show only the
  recessions known at T where their vintages reach (from 2014). Before that, and in a
  latest read, a label is flagged `hindsight`, because NBER announces a turn months
  after it happens. NBER's announcement table (ADR 0031 §4) dates the earlier labels
  once EI-2 has read it.
- **Evidence.** `duk macro series` serves each series' classification records, the
  empirical evidence included, so a skill that shows leads and lags reads them from the
  registry and states that they were measured on revised data.
- **API and MCP.** The same reads are in `SERVED_READS` (ADR 0021). MCP `read` gets
  `macro_catalogue`, `macro_panel`, `macro_series` and `macro_calendar`. MCP `ops` gets
  registry status, ingestion runs and indicator DQ. `test_profiles.py` is updated.

### 7. State views

There is one `mart.v_indicator_state` per panel and one for the composites, modelled on
`v_treasury_rate_state`. Each gives the last load, the last vintage per series and its
age, and feeds the lineage block and the nightly report.

## Consequences

- The three grids and five transforms are one mart function and one view family, so
  `duk`, the API, MCP and fu read the same arithmetic.
- Composites add a derived table's worth of rows. The estimate is in the
  [sizing report](../plans/indicators-sizing.md), and the pilot measures it.
- A composite before ALFRED's coverage inherits `lag_rule` members. Under
  `real_time=strict` the members present are fewer, and a month falls to `NULL` when
  fewer than half are present.
- The CSV option is the whole of what this operation does for a future forecasting
  engine.

## Alternatives considered

- **Wide tables.** Fast for one consumer, but a schema change for every new series.
  Rejected (EI-R7).
- **Transforms precomputed and stored.** Faster reads, but five times the rows, and a
  stored year-on-year change would have to be recomputed on every revision of either
  month.
- **Composites computed on read.** No stored rows, but each read is a full
  recomputation over 60 years with expanding windows, and the composite would have no
  vintages of its own to audit.
- **Standardisation over the full sample** (the Conference Board publishes fixed
  factors). That is look-ahead. Rejected by the owner's expanding-window rule.
- **FRED's published spreads.** Their vintages start in 2014. Spreads derived from the
  Treasury tables fafnir already holds cover the whole history with known availability.

## Amendment 2026-12-07: what EI-4 built (migration 0058)

EI-4 built §1–§4 and §7 as mart objects, the library reads of §6, and the label
rule with NBER's dates (#339, #383). Composites (§5, EI-13), `duk macro`, the API
and MCP (§6, EI-6) are not built. The differences from the text above, and the
choices it left open:

- **The library is `duk.datasource.macro`**, not `duk.datasource.panels`:
  `panel_indicators` and `panel_indicator_vintages`. Every public read in
  `panels.py` is a served read (ADR 0021; `test/duk/test_remote.py` holds it to
  that), and serving waits on EI-6, which enforces a `third_party` licence
  (ADR 0034). EI-6 moves or registers them.
- **The Treasury legs come from `mart.v_treasury_rate_vintage`**, not
  `mart.v_treasury_rate` (§4): an as-of read needs each vintage. Nothing in the
  Treasury objects changes, and a test holds their reads byte-identical across
  0057 and 0058.
- **Grids are the real-time diagonal** (§2). On the session and month-end grids
  each row is read as known on its own session, so a range is what a model run on
  each date saw. An as-of read's range must end on or before T and is refused
  otherwise; the native grid is one vintage set as of T. A latest read places each
  observation at its first availability and reads its latest vintage.
- **Year on year** (§3) is taken against the same month or quarter a year earlier;
  364 days earlier for a weekly series; and, for a daily series, the last
  observation on or before the date a year earlier, if within 7 days. Units decide
  points or percent (`Percent…` or `pct_points` are points), and a series with no
  units is refused rather than guessed. `pct` and `yoy` are ×100.
- **Derived series** are parsed from the registry's `derivation` and `inputs`
  (`A - B` or `A / B`), computed on the dates both legs observe. A zero divisor is
  refused; a composite is refused, naming EI-13.
- **Labels** (§6). As of T, a label vintage current at T stands. Otherwise the
  month is decided by the latest turn announced before T at or before it:
  `USRECM` counts the peak month as a recession month and `USREC` does not, both
  count the trough month, as FRED defines them. A peak announced while its trough
  is not reads as a recession that continues. A month no announced turn decides is
  `hindsight` (a gap under `strict`), as is every latest read of a label. Turns
  before 1980 have no announcement date; the owner decided how they are read on
  2026-12-07 (the amendment below).
- **One state view** (§7), `mart.v_indicator_state`, with a `panel` column
  (`composite:<panel>` for a composite), not one view per panel. Its age column
  is the only value read from the clock.
- **Lineage** (§6). `inputs` lists only what the rows read, so it is part of the
  leakage test; `sources` and `state` describe the tables now.

## Amendment 2026-12-07: the turns before 1980 are known from 1980-06-03 (migration 0060)

This amends §6 ("Labels as known at the date") and the label rule of the
amendment above.

**The decision (the owner, 2026-12-07).** NBER's chronology lists 57 turns before
the January 1980 peak, the first turn the Business Cycle Dating Committee
announced (on 1980-06-03). They have no announcement date, and until 3.29.0 every
label month they would decide was `hindsight` in every as-of read. They now have
one stated known-from date, **1980-06-03**, the date of the committee's first
announcement:

- As of T after 1980-06-03, a turn before 1980 decides its months exactly as an
  announced turn does, under the same rule, `announced_on < T`.
- As of T on or before 1980-06-03, it is not yet known, and a month only it would
  decide is `hindsight` (a gap under `strict`), as before.
- A latest read of a label stays `hindsight`.

**Why.** By the committee's first announcement, every earlier turn had been
published in NBER's chronology. That is UNVERIFIED turn by turn: NBER's pages say
it first published business cycle dates in 1929 and that the Commerce Department
carried its chronology from 1961, not when each turn was first published. A
stated date that is too late only shortens what reads count as known; it never
leaks. And ALFRED's vintages for most series start well after 1980, so a read as
of a date before it is rare.

**They stay distinguishable from announcements.** `core.nber_turn_announcement`
gains `basis`: `announced` (a dated committee announcement) or `stated` (the
stated known-from date). Every row loaded before 0060 is `announced`; the column
has no default, so every insert states it. `mart.v_nber_turn_announcement` shows
it. A label month a stated turn decides has `label_basis = 'stated'`, not
`'announcement'`: a `strict` read keeps it (it is known by the stated rule), and
the lineage block counts it apart, in `flags` (`nber_stated` beside
`nber_announced` and `hindsight`) and in `inputs` (each NBER turn's `basis`, and
`nber_turn_counts`).

**The revision check.** A turn NBER revised after 1980-06-03 would not be known
from that date in its revised form, so it would stay out of the file and remain
`hindsight`. None was found: NBER's chronology page and its table carry no note of
a revised turn, and the committee's FAQ says that since 1978 "there have not been
any changes to previously-announced business cycle turning points" (DOCUMENTED,
read 2026-12-07; the file's header quotes what was read). That no turn before 1980
was revised after 1980-06-03 is UNVERIFIED: the FAQ speaks of previously-announced
turns. The file loads all 57.

**What enforces it.** The loader (`fafnir.indicators.nber`, file schema 2)
requires `basis` on every turn, the file's `stated_known_from` to be 1980-06-03,
each stated turn's `announced_on` to equal it and its month to be before January
1980, and each kind to cite its own page (the announcement for `announced`, the
chronology for `stated`). The leakage test holds stated turns whose date lands on
T and after T to the same byte-identical reads as everything else. Moving the
stated date is the owner's decision and a new amendment.

## Amendment 2026-12-08: what EI-6 built (migration 0061)

EI-6 built §6: `duk macro`, its vendor modes, the HTTP API's reads and the MCP
tools (#341, #342; 3.31.0). The differences from the text above, and the choices
it left open, each for the owner to confirm or reverse:

- **Formats are duk's flags.** `--json`, `--csv` and `--table` (and `-o FILE`), as
  every other duk command has them, not `--format json|csv`. JSON is
  `{"lineage": …, "rows": […]}` with every value decimal text; CSV writes the
  lineage block to stderr as `#` lines and, with `-o`, to `FILE.lineage.json`.
- **The library reads stay in `duk.datasource.macro`** and are registered in
  `SERVED_READS` from there, as the factor reads are from `factors.py`. Two reads
  join them: `indicator_series` (the registry, with every classification and
  lifecycle record) and `indicator_calendar` (an explicit range only). The
  calendar needs a mart view, `mart.v_indicator_release_calendar`, because the
  read tiers have no USAGE on `core` (migration 0061).
- **The commands.** `series [CODE…]`, `panel NAME`, `obs CODE`, `vintages CODE…`,
  `calendar -s -e`. `panel` also takes `none` (the registry's panel of
  unclassified series) beside the four; `composites` is refused naming EI-13.
  `--wide` pivots to one row per date and one column per series, and drops the
  per-row flags (their counts stay in the block).
- **A bare call reads latest and says so** on stderr, and in the block as
  `requested: "none (latest by default)"`, beside `as_of: "latest"` and
  `read_basis: "latest (revised)"`. The block now carries `requested` (what the
  call asked) beside `as_of` (what was read). MCP, like the library, has no
  default: it requires `as_of` or `latest`.
- **`--for-series FILE --lag N`** reads the session grid and writes, for each date
  in the file, the values on the NYSE session N sessions **strictly before** it, as
  known on that session, with that `session_date`. With `--lag 1` the row for t is
  the session t−1's row, which (by ADR 0032 §3) used what was available before
  t−1: one session more conservative than "known at the close of t−1". The
  narrower reading (the session grid at t itself) is `--lag 0`'s, which is not
  offered, so nothing looks ahead by construction. It reads the session grid only,
  and refuses a range or `--wide` (the file is the range, the output is wide).
- **Vendor modes** (`-S fred|bls|bea`) run dismal through `fafnir.sources`' clients,
  with the loader's contract checks, and serve `macro` only (any other command
  with them is refused). They store nothing and open no warehouse connection
  (`duk.datasource.macro_vendor` imports none of the warehouse's modules, and a
  test makes every connection fail). Every answer says so: on stderr, and in the
  block (`stored: false`, `fafnir_lineage: null`, `basis`, and the document's
  contract, version and sha256). What they cannot answer honestly is refused,
  not approximated: an as-of read (fafnir's session rule needs its availability
  dates and calendar), a panel, a grid and a transform. FRED's `obs` is the open
  ALFRED period of each observation (the current value); `vintages` is ALFRED's
  periods as ALFRED dates them. BLS and BEA answer `obs` in an explicit window.
- **The API caps a value read at 250,000 rows** after the read (the server's
  `check`), as the bulk reads are capped before it; a DSN read has no cap.
- **Licences are applied in one view** (`mart.v_indicator_licence`, ADR 0034 §4,
  amended 2026-12-08): a derived series and a composite are served as their most
  restrictive input, computed recursively through `indicator:` inputs and a
  composite's members (both its declared members and every series ever
  classified into its panel, the wider set). The registry read is not withheld:
  it shows a `third_party` series' metadata, licence and `served_as`, never its
  values.
- **MCP's tools** are `macro_catalogue` (`duk macro series`), `macro_panel`,
  `macro_series` (`obs`, or with `vintages=true` the revision history) and
  `macro_calendar` on the read profile; `macro_registry_status`,
  `macro_ingestion_runs` and `macro_dq` on the ops profile. None changes the
  registry (`test/fafnir_mcp/test_profiles.py`).


## Amendment 2026-12-09: the owner accepts EI-6's choices

The owner accepted, on 2026-12-09, every choice the EI-6 amendment above records: who
is served `third_party` series (keys made with `--third-party`, `fafnir-mcp
--third-party`, and every DSN reader, `sql_read` included, all of them the owner's
own; if anyone else is ever given MCP, `sql_read` is removed from what they are
served), `--lag 1` one session stricter, no point-in-time vendor reads, the CLI's
departures from this record's wording (`--json`, `lineage`, a bare read labelled as
the latest), and MCP's read-only operations tools writing no audit events. Since
2026-12-09 the leading composite is `third_party` through its Reserve Bank inputs
([ADR 0034](0034-indicator-sources-precedence-and-licensing.md), amendment of that date).
