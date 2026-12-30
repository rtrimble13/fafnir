# ADR 0025: Bulk point-in-time panel reads in `duk`, each with a lineage block

- Status: Accepted
- Date: 2026-12-02
- Implemented by: migration 0053 and `duk.datasource.panels` (`duk panel`), fafnir
  3.18.0; milestone M3 of the
  [factor platform roadmap](../plans/factor-platform-roadmap.md). See the
  [amendment](#amendment-2026-12-03-what-m3-built), and the
  [amendment of 2026-12-30](#amendment-2026-12-30-panel_prices-without-the-market-cap).
- Related: [ADR 0009](0009-mart-is-the-read-seam.md) (`mart` is the read seam),
  [ADR 0018](0018-bitemporal-fundamentals.md) (knowledge dates),
  [ADR 0021](0021-http-api-and-api-keys.md) (the HTTP API and its limits),
  [ADR 0023](0023-factor-data-platform.md)
- R-IDs: R5, R6, R7, R11

## Context

`fu` computes the factor model from fafnir's data (ADR 0023). It needs, for every
security in the universe over a range of dates: total returns, raw close, volume,
market cap, statement items as they were known on each date, listing and delisting
facts, industry, and the risk-free rate.

`duk` today reads one security at a time. Prices are one request per ticker
(`duk ph`); the factor cross-section is one request per date, at month-ends.
Market cap takes a list, in one function call. Nothing returns securities × a date
range × fields. Measured through the HTTP API: one security's adjusted history is
1.6 seconds, and 1,000 securities' market cap for a year is 15.5 seconds. A
universe-wide pull through today's commands is several thousand requests per field.

`duk`'s output also says little about what it read. A row may carry `known_from` or
`fiscal_date`, but no read reports which relations it touched, which load last
changed them, or the moment it ran. A model run cannot record its inputs without
that.

Two access paths were possible for `fu`: read through `duk`, or query Postgres
itself. ADR 0009 already answers the second: `mart` is the read seam, and the
point-in-time rules live behind it, once.

## Decision

### 1. `fu` reads through `duk`, and only through `duk`

`fu` holds no SQL and no database role of its own. It calls `duk`'s library
functions. A capability `fu` needs and `duk` lacks is added to `duk`, here.

### 2. Five bulk reads

Each is a library function in `duk.datasource.db`, reading `mart` and `ref` only,
with a `duk panel <name>` command over it that writes a file.

| Read | Returns | Point-in-time rule |
|---|---|---|
| `panel_prices` | per security and session in a date range: total return, raw close, adjusted close, volume, market cap with the `fiscal_date` and `known_from` of the share count behind it | A total return is from adjusted closes, which restate when a later corporate action is loaded; the lineage block records the latest action load. Market cap is `mart.fn_daily_market_cap`'s, in force on the day. |
| `panel_statements` | every version of every period for a set of line items, with `fiscal_date`, `known_from`, `known_to`, `knowledge_source`, `version_no` | All versions are returned, and the caller joins as of each date in memory. This is one read for a whole backfill where a per-date as-of read would be thousands. |
| `panel_universe` | per security: listing and delisting dates, delisting reason, acquirer, exchange, issuer type, country, currency, share-class role | Lifecycle facts are events with dates. Attributes that fafnir holds only as of today (exchange, issuer type) are returned marked as such. |
| `panel_classification` | each security's industry code intervals (`valid_from`, `valid_to`, scheme, `knowledge_source`) | From the history table of [ADR 0028](0028-point-in-time-classification-from-edgar.md). |
| `rates` and `calendar_days` | the risk-free series and the sessions in a range | Each rate with the date it was published ([ADR 0027](0027-treasury-rates-from-fred.md)). |

The reads return columnar data: an Arrow table from the library, a Parquet file
from the command. Floating point is right here, because the consumer is a
statistical model; the exact `NUMERIC` reads that portfolio accounting uses
(`--exact`) are unchanged.

A request names a date range and may name securities; without names it covers
every security the read applies to. Large ranges are served a year at a time
through a server-side cursor, so neither side holds the whole result.

### 3. Every bulk read returns a lineage block

Beside the data, each read returns:

- the `mart` and `ref` relations it read;
- for each underlying fact table, the highest `ingestion_run_id` and the latest
  load timestamp present, which together identify the state of the inputs;
- the time the read ran, and the `fafnir` version that served it;
- the arguments it was called with.

`fu` copies these blocks into the run manifest (ADR 0026). A value in the factor
store then traces to its run, and the run to the state of each input.

The block identifies the input state; it does not preserve it. Reproducing a past
run exactly requires that the inputs have not changed since, or a restore of the
warehouse as of that time. The manifest makes the difference detectable.

### 4. Over a database connection on the host

The bulk reads are used over a DSN. `fu` runs on the warehouse host
([ADR 0029](0029-factor-pipeline-operations.md)), where that is a local connection
under a `mart`-only role.

They are also registered as served reads, so the HTTP API can answer a small
request (a research pull of a few securities or a short range). The API is not a
path for a backfill: its role has a 30-second statement timeout, it builds one
JSON body in memory, and a key is limited to 600 requests a minute (ADR 0021). A
request over the API that exceeds a stated size is refused with a message that
says to use a DSN.

## Consequences

- Point-in-time correctness is enforced in one place. The look-ahead rules of
  [fundamentals.md](../fundamentals.md) apply to the model's inputs because the
  same `mart` functions serve them.
- `mart` gains objects for the bulk reads (a total-return function over a date
  range among them). Each is a grant to every mart reader, reviewed as such.
- The adjusted-price view computes its factor per row; a universe-wide year of
  total returns needs a set-based function. Its speed is measured in M3 against
  the performance budgets in the
  [sizing report](../plans/factor-platform-sizing.md).
- `duk` output gains a provenance the single-security reads never had. Extending
  the lineage block to them is possible later and is not part of this decision.
- `portable` and alpha-tango are unaffected: their reads are per security and
  exact.

## Alternatives considered

- **Direct SQL from `fu`.** Fastest to write. It puts a second copy of the as-of
  joins, the share-terms rule and the resolution ladder outside this repository,
  and makes `core` a public interface.
- **`duk` exports files that `fu` reads, with no library call.** This is the
  command form of the decision, and it stays available. The library call avoids a
  file round trip when both run on one host.
- **Have `fu` call today's per-security reads in a loop.** Several thousand
  requests per field per run; hours for a backfill, and no lineage.
- **A per-date as-of statements read.** Simple to state, but a 28-year backfill
  would call it about 7,000 times. Returning all versions once moves the as-of
  join into memory, where it is a sort and a merge.

## Amendment (2026-12-03): what M3 built

The decision stands. These are the choices the build made where this ADR or the
roadmap left one open, and the places it departs from them.

1. **A read returns a `Panel`.** It unpacks as `(table, lineage)`, as the roadmap
   says, and carries `extras` for a read's supporting tables: `panel_statements`
   returns the share splits there. The HTTP API carries it as one typed value (an
   Arrow IPC stream for each table), so a read answers the same over both
   transports, and a test compares them.
2. **Five reads, by these names.** `panel_prices`, `panel_statements`,
   `panel_universe`, `panel_classification` and `panel_rates`. The last two are the
   M0b and M0a reads (`classification`, `rates`) as tables, with the same rows and
   lineage; those reads are unchanged. `calendar_days` stays the read it was: the
   calendar is reference data, and `duk tc` serves it.
3. **One lineage helper.** Every bulk read, `rates` and `classification` included,
   builds its block in `duk.datasource.db._lineage`. For the rows a read returns
   (`core.daily_price`, each statement table) a source's run and load are the
   highest among those rows; for a table a read depends on as a whole (the
   corporate actions behind every adjusted close, the statements behind the market
   cap) they are the table's, from the new `mart.v_panel_input_state`. Each source
   also counts its rows.
4. **The factor is read per row, through `mart.v_daily_price_adjusted`.** The
   roadmap asked for a set-based join by range. That needs a second view over
   `core.adjustment_factor`'s numeric columns, which migration 0020 rules out: 0013
   had to drop the adjusted view to re-type those columns, and every further
   dependent would have to be dropped and recreated with it. Measured, the per-row
   lookup costs about 2 seconds for a year of every security (on the synthetic year
   below), against about 20 seconds for the market cap; so the function reads the
   factors through the adjusted view and adds no dependent.
5. **Lineage columns in `mart`.** `mart.v_daily_price_lineage` exposes each bar's
   `ingestion_run_id` and `loaded_at`, which `mart.v_daily_price_raw` leaves out
   (0020). It is a separate view so a reader of prices never meets them by accident;
   the vendor (`source`) stays out of the marts.
6. **The return across a gap.** The previous bar is the security's last bar before
   the row, however far back; `sessions_spanned` counts the NYSE sessions between,
   and the caller decides what such a return is worth. A bar whose previous bar is
   more than 400 days earlier has no return, as a security's first bar has none.
7. **Statements.** A NULL value is returned, not dropped: a version that blanks an
   item must replace the earlier value in an as-of join. A vendor correction's
   replaced rows (`superseded_at`) are not returned. SF1's share factor is the
   income item `share_factor`, and each row carries `item_class`.
8. **Universe.** It covers the securities with a bar in the range. Lifecycle facts
   come from `mart.v_security_lifecycle`; the share-class role is derived from which
   class of a CIK holds income statements.
9. **Files.** `duk panel NAME -o DIR` writes `NAME.parquet` and `NAME.lineage.json`
   (and `NAME.<extra>.parquet`), so several reads share a directory.
10. **The API's limit** is an estimate made from the arguments before anything is
   read: securities (6,000 when none are named) times sessions for prices, and
   times items and about eight versions a year for statements. Over 250,000 rows is
   refused, by duk's client and by the host's registry, with a message to use a
   database connection.
11. **Measured on a synthetic year** (5,300 securities, 1.34M bars a year, 148k
    factor rows; 4 cores, local): one year of `panel_prices` for every security in
    34 to 36 seconds, 450 MB peak; about 20 seconds of it is `mart.fn_daily_market_cap`,
    which the read calls for the market cap. One session takes 0.9 seconds. The host
    measurement is `scripts/time_panel_reads.py`, before M4 depends on it.

## Amendment (2026-12-30): `panel_prices` without the market cap

`panel_prices(..., market_cap=False)` (fafnir 3.92.0,
[norn#110](https://github.com/rtrimble13/norn/issues/110)) leaves out `currency`,
`shares_outstanding`, `share_factor`, `market_cap`, `mcap_fiscal_date`,
`mcap_known_from` and `volume_factor`. The default is unchanged.

- **Why.** norn's realized estimates read every security's returns over up to 27
  years and use no market cap. On the host, the statement that is almost certainly this
  read (its text was hidden; its call counts match) took 351 ms for a batch of 50
  securities and one year, and one month of origins took 26 minutes.
- **How.** It reads `mart.fn_bars_panel` (ADR 0041), whose previous bar is
  `mart.fn_total_return_panel`'s by the same query, and computes the return from that
  function's two exact NUMERIC adjusted closes, by the same expression. Every value it
  keeps is therefore the same float64, bit for bit; a test compares them exactly.
  No migration.
- **The lineage block** is still `panel_prices`', with `market_cap: false` among its
  arguments, `mart.fn_bars_panel` among its relations, and no statement table.
- **Measured** on a synthetic warehouse (1,500 securities, 3.8M bars from 2015 to 2024,
  43k factor rows, 174k balance sheet versions; 4 cores, local, warm cache), 50
  securities: one year in 0.12 s against 0.34 s; ten years in 1.07 s against 3.12 s.
  By `EXPLAIN (ANALYZE, BUFFERS)`, `mart.fn_daily_market_cap` is 191 ms of the 275 ms
  a year's call takes inside the database.
