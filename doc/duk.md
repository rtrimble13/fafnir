# duk — the data-access CLI

`duk` is fafnir's primary read client. It keeps its original command surface and
adds a global `--source/-S` to choose between the warehouse and a vendor's API.

## Installing duk alone

A Linux machine that only reads the warehouse (a workstation, through the
[HTTP API](#without-a-tunnel-the-http-api) or the SSH tunnel) needs no PostgreSQL,
no `fafnir` user and no nightly units. `scripts/install_duk.py` installs fafnir's
distribution into a private virtual environment and links `duk` alone onto PATH;
the server's commands (`fafnir`, `fafnir-api`, `fafnir-mcp`) stay inside it,
unused. duk and the warehouse are one distribution and one version
([ADR 0011](adr/0011-versioning.md)), so install the release the host runs.
It needs Python 3.11 or later and `python3-venv`; it is standard library only and
Linux only.

```bash
# Without a checkout: fetch the script, then install a release (no git needed)
curl -fsSLO https://raw.githubusercontent.com/rtrimble13/fafnir/v3.22.5/scripts/install_duk.py
python3 install_duk.py --ref v3.22.5

# Or from a checkout: installs that checkout's code (a copy, not an editable link)
python3 scripts/install_duk.py
```

| Default | Where |
|---|---|
| The environment | `~/.local/share/duk/venv` (`$XDG_DATA_HOME/duk`; `--prefix DIR`) |
| The `duk` command | a link in `~/.local/bin` (`--bin-dir DIR`) |

- It checks that the installed `duk --version` is the version asked for, and stops
  if it is not.
- It never overwrites a `duk` it did not link: another file or link of that name
  in the bin directory is refused.
- It writes no configuration. Point `duk` at the warehouse with `FAFNIR_API_URL`
  and `FAFNIR_API_KEY`, or `[api] fafnir_url` and `fafnir_key` in `~/.dukrc`
  ([Configuration](#configuration); a starting file is
  [`etc/api/dukrc.example`](../etc/api/dukrc.example)), then `duk ph AAPL -n 5`.
- `--with mcp` adds the MCP server, for an agent on the same machine
  ([From Claude Code on a laptop](#from-claude-code-on-a-laptop)).
- **Upgrade** by running it again with the new `--ref` (or after `git pull`); the
  environment is reused, and `--fresh` rebuilds it. **Remove** it with
  `rm -r ~/.local/share/duk ~/.local/bin/duk`.

## Sources

| Source | Reads from | When to use |
|---|---|---|
| `db` (**default**) | fafnir PostgreSQL `mart` | normal use; fast, offline, point-in-time stable, every security the warehouse holds |
| `fmp` | FMP's API, through the warehouse's client | a symbol not yet in the warehouse; checking a series against FMP; no-DB use. `live` is the older name and still works |
| `sharadar` | Sharadar's SEP/SFP price tables and DAILY's market cap, through the warehouse's client | checking a series against Sharadar; reading a security before it is loaded. `ph` and `mc` only |
| `fred`, `bls`, `bea` | FRED (with ALFRED), BLS or BEA **live**, by running the owner's `dismal` command through the warehouse's clients; nothing is stored | checking an indicator against its source; `macro` only ([below](#macro--economic-indicators)) |

Both vendor sources request through the clients in `fafnir.sources`
([ADR 0017](adr/0017-vendor-access-is-one-library-not-a-distribution-per-vendor.md)):
duk makes no HTTP request of its own, so it has the loaders' throttle, retries and
redaction, and an endpoint corrected for the warehouse is corrected for duk. What
duk owns is the shaping: which tables are tried, and how a vendor's rows become
the frame every source returns.

The source is a **group-level** option, so it comes before the subcommand:

```bash
duk ph AAPL --adj                 # the warehouse
duk -S fmp ph AAPL --adj          # FMP
duk -S sharadar ph AAPL --adj     # Sharadar
```

**The warehouse is the default** whether or not a DSN is configured. Without one,
`duk` stops with *no fafnir DSN configured* and names the vendor flags; it never
silently answers from a vendor when the warehouse was meant (before 1.6 it fell
back to FMP). Set `[general].default_source` to `fmp` or `sharadar` for a machine
that has no warehouse.

Each vendor source needs that vendor's key, and nothing else: `-S fmp` reads
`FMP_API_KEY` / `[api].fmp_key`, `-S sharadar` reads `SHARADAR_API_KEY` /
`[api].sharadar_key`. A missing key is refused before any request is made.

`-S fmp` runs on FMP's reduced tier since 2026-11-01 (#128). Checked on it:
- `ph`, which uses the unadjusted feed;
- `ph cik:`, through FMP's search;
- `ls`;
- `yc`.

An identifier FMP finds on more than one exchange (a CIK with a NYSE and a TSX
listing, say) prints the candidates on stderr and exits 1. Pass the ticker instead.

### What each source can serve

| Command | `db` | `fmp` | `sharadar` |
|---|---|---|---|
| `ph` | ✅ | ✅ | ✅ |
| `ph cik:` / `isin:` / `cusip:` | ✅ warehouse identifiers | ✅ FMP search | ✖ pass a ticker, or resolve with `-S db` / `-S fmp` |
| `mc`, `ph --mcap` (market cap) | ✅ derived on read | ✖ FMP's is not read | ✅ DAILY's own figure, to compare |
| `ls` (list, screen) | ✅ | ✅ deprecated, removed in 4.0.0 | ✖ |
| `ls SYMBOL` (company summary) | ✅ | ✖ | ✖ |
| `fs`, `fa` (statements, factors) | ✅ | ✖ db mode only | ✖ db mode only |
| `sc` (screen the universe on the factor panel) | ✅ | ✖ the warehouse only | ✖ the warehouse only |
| `th`, `ca`, `tc` (ticker history, corporate actions, calendar) | ✅ | ✖ db mode only | ✖ db mode only |
| `sid:` (a warehouse `security_id`) | ✅ | ✖ the warehouse's own key | ✖ |
| `yc` | ✅ the stored curve (FRED); ⤳ FMP's until the warehouse holds one | ✅ | ✖ no treasury data |
| `tips` (inflation-protected Treasuries) | ✅ | ✖ the warehouse only | ✖ the warehouse only |
| `fund` (funds' published splits) | ✅ | ✖ the warehouse only | ✖ the warehouse only |
| `rc`, `ti` | source-agnostic | source-agnostic | source-agnostic |

`-S fred`, `-S bls` and `-S bea` serve `macro` and nothing else: any other command
with one of them is refused. What each answers is in [the macro
section](#macro--economic-indicators).

### The Sharadar source

Sharadar's price tables carry split-adjusted `open`/`high`/`low`/`close`/`volume`,
a fully adjusted `closeadj`, and one as-traded field, `closeunadj`. `duk ph`
without `--adj` means **raw**, so the raw series is recovered with the vendor's own
identities (`OpenUnadj = Open × CloseUnadj / Close`, `VolumeUnadj = Volume × Close /
CloseUnadj`): exact on bars with no later split, the vendor's rounding on bars
with one. With `--adj`, every price is scaled by `closeadj / close`. SEP (stocks)
is read first and SFP (ETFs, closed-end funds) when SEP has no rows, so one
spelling of a ticker works for both. Sharadar has no mutual funds.

> **duk makes no Sharadar request of its own.** `-S sharadar` goes through the
> warehouse's client, `fafnir.sources.sharadar.SharadarClient` (ADR 0017): the same
> base URL, tables, throttle, retries and redaction the loaders and
> `fafnir source probe-sharadar` use, with the key in the `x-api-key` header rather
> than the URL. duk keeps only the frame shaping above. If a request fails, the error
> names `[api].sharadar_base_url` / `SHARADAR_BASE_URL`, which override the base URL;
> a correction the probe makes to the client serves duk as it stands
> ([plan](plans/sharadar-adoption.md)).

## Configuration

`duk` reads `~/.dukrc` (TOML). Relevant keys:

```toml
[api]
fmp_key = ""              # or FMP_API_KEY env (-S fmp)
sharadar_key = ""         # or SHARADAR_API_KEY env (-S sharadar)
# sharadar_base_url = "https://api.sharadar.com/v1.0/data"   # override if the probe says so

# fafnir_url = "https://fafnir.example.com"   # the warehouse's HTTP API (-S db), or FAFNIR_API_URL env
# fafnir_key = "ffn_..."                      # its key, or FAFNIR_API_KEY env

[database]
dsn = "host=localhost dbname=fafnir user=fafnir_app"   # or FAFNIR_DSN env (-S db)

[dismal]
# path = "/home/rob/.local/bin/dismal"   # or FAFNIR_DISMAL_PATH env; `dismal` on PATH otherwise (-S fred|bls|bea)

[general]
default_source = "db"     # "db" (default), "fmp" or "sharadar"
console_format = "auto"   # "auto" (table on a terminal, CSV in a pipe), "table", "csv", "json"
log_level = "info"
```

For db mode, point `duk` at the least-privilege `fafnir_app` role (mart read-only).
Every relation `duk` reads is a `mart` (or `ref`) one, so that role is sufficient --
see [ADR 0009](adr/0009-mart-is-the-read-seam.md). It was not before migration 0020,
when symbol resolution still read `core`.

The warehouse is reached one of two ways, and the commands do not differ between
them: by a libpq DSN (`[database].dsn`), on the host or through the SSH tunnel, or
with no database connection at all through the host's HTTP API
(`[api].fafnir_url` and a key): [Without a tunnel](#without-a-tunnel-the-http-api).

## Commands

| Command | Description | `db` | `fmp` |
|---|---|---|---|
| `ph SYMBOL` | price history (OHLCV, raw or `--adj`; `--mcap` adds the market cap) | ✅ warehouse | ✅ FMP (and ✅ `sharadar`) |
| `mc SYMBOL...` | daily market cap, with the count, factor and filing behind it; several securities in one read | ✅ `mart.fn_daily_market_cap` | ✖ (✅ `sharadar`: DAILY) |
| `ls` | list/screen securities, sectors, industries | ✅ `mart.security_latest` / `ref.*` | ✅ FMP (deprecated; removed in 4.0.0) |
| `ls SYMBOL\|NAME` | everything the warehouse holds on one company | ✅ `mart.v_security_*` | ✖ db only |
| `fs SYMBOL` | a financial statement, point in time with `--as-of` | ✅ `mart.v_*_versions` | ✖ db only |
| `fa SYMBOL` | one security's row of the factor panel | ✅ `mart.fundamental_panel` | ✖ db only |
| `sc` | screen the whole universe on the factor panel, point in time, with a funnel | ✅ `mart.fundamental_panel` / `mart.security_fundamentals_latest` | ✖ db only |
| `th SYMBOL` | which security a ticker named, and when | ✅ `mart.v_symbol_lookup` | ✖ db only |
| `ca SYMBOL` | splits and cash dividends, one row per event | ✅ `mart.v_corporate_action` | ✖ db only |
| `tc [EXCHANGE]` | a venue's sessions, or which venues have a calendar | ✅ `ref.trading_calendar` | ✖ db only |
| `yc` | treasury yield curve | ✅ `mart.v_treasury_rate` / `mart.fn_treasury_rate_as_of` (⤳ FMP until loaded) | ✅ FMP |
| `panel NAME` | a bulk point-in-time read (`prices`, `statements`, `universe`, `classification`, `rates`, `filings`, `attribute-snapshots`, `bars`) as Parquet with its lineage block; [below](#panel--bulk-point-in-time-reads-with-a-lineage-block) | ✅ `mart.fn_total_return_panel` / `mart.v_statement_item_versions` / `mart.v_security_universe` / … | ✖ db only |
| `factor NOUN` | factor data: `models`, `exposures`, `returns`, `specific`, `covariance`, `indices`, `runs`, `diagnostics`, each with a provenance block; [below](#factor--the-factor-api) | ✅ `mart.v_factor_*` and the factor store | ✖ db only |
| `macro NOUN` | economic indicators: `series`, `panel`, `obs`, `vintages`, `calendar`, each with a lineage block; [below](#macro--economic-indicators) | ✅ `mart.fn_indicator_*` / `mart.v_indicator_*` | ✖ (`-S fred\|bls\|bea`: live through dismal) |
| `tips NOUN` | inflation-protected Treasuries: `list` (terms), `index` (reference CPI and index ratios), `prices` (with real yields); [below](#tips--inflation-protected-treasuries) | ✅ `mart.v_tips_*` | ✖ db only |
| `fund mix SYMBOL…` | what a fund is made of by asset class, region, country and sector, from its own published figures; [below](#fund--what-a-fund-is-made-of) | ✅ `mart.v_fund_mix` | ✖ db only |
| `rc` | return calculations from an input file | source-agnostic | source-agnostic |
| `ti` | technical indicators (sma/ema/rsi/macd) from a file | source-agnostic | source-agnostic |

`ph` without `--adj` means **raw** — prices as they actually traded, so a split shows
up as a real jump. Every source honours that: `db` reads `mart.v_daily_price_raw`,
`fmp` reads FMP's `historical-price-eod/non-split-adjusted` (not `.../full`, which
is already split-adjusted), and `sharadar` recovers the as-traded series from
`closeunadj`. That is what makes the sources comparable: `diff` two of them to check
a series by hand. `scripts/reconcile.sh` makes the same comparison date by date, from
the warehouse's side (`fafnir source reconcile`, [operations.md](operations.md#reconciliation)). With `--adj`, `db` reads
`mart.v_daily_price_adjusted` (split + dividend, point-in-time stable) while the
vendors return their own adjusted series — close, but a moving vendor snapshot
rather than a reproducible one, so small differences on old dates are expected.

> `yc` in db mode reads the warehouse's own curve: the constant-maturity Treasury
> yields fafnir loads from FRED ([ADR 0027](adr/0027-treasury-rates-from-fred.md),
> fafnir 3.14.0), tenors `month1`, `month3`, `month6`, `year1`, `year2`, `year3`,
> `year5`, `year7`, `year10`, `year20` and `year30`. It prints what FMP's curve
> prints: a `date` column and one column per tenor, or for a single date one row per
> tenor (`tenor, years, date, par_rate`). Three differences from FMP's, all stated
> rather than papered over: there is no `month2` (FRED's set has none); a tenor is
> empty on a date before its series starts or on a day with no value, never zero and
> never filled; and `--zero-rates` or `--interval` leave such a tenor out of the
> curve they build and say so on stderr. `--as-of YYYY-MM-DD` prints the curve as it
> was known on that date (each rate at its latest vintage published by then).
>
> Until the warehouse holds rates (its host has not applied migration 0050, or has
> not run `fafnir ingest rates --backfill`), db mode reads FMP's curve instead
> (requires an FMP key) and says so on stderr -- `Note: the warehouse holds no
> treasury rates yet; yc reads FMP's curve` -- so a vendor's curve never passes for
> the warehouse's. stdout is unchanged. `-S fmp` asks for FMP explicitly and prints
> no note. `--as-of` never falls back: a vendor's curve has no vintages.

## Console output

Every command that prints data chooses one of three formats:

| Format | When | What |
|---|---|---|
| table | the default when stdout is a **terminal**, or `--table` | a bordered, aligned table: numbers right-aligned with thousands separators, prices at `-p` places (never floored to `0.00`), a dash for a missing value, and a footer saying what was shown (`61 bars · AAPL · raw · day · 2024-01-02 → 2024-03-28`) |
| CSV | the default **in a pipe or redirect**, or `--csv` | exactly what duk printed before tables existed |
| JSON | `--json` | records, as before |

So `duk ph AAPL` reads as a table in a terminal, while `duk ph AAPL > a.csv`,
`duk ph AAPL | head` and an agent's shell all get the CSV they always got, with
no flag. `DUK_FORMAT` (environment) or `[general].console_format` (`~/.dukrc`)
fixes the default: `table`, `csv`, `json` or `auto`. A flag beats both, and two
flags at once are refused.

- **Nothing found is still JSON.** With `--json` an empty answer is `[]` (`null`
  for `fa`, which prints one object) on stdout, and the sentence -- `No data found
  for X` -- goes to stderr, so a program parsing stdout never meets prose. As CSV
  or a table it is the sentence on stdout, as before. Exit 0 either way; `-q`
  prints neither, and `-o` writes no file.
- **`-o` files are data, never a table**: CSV, or JSON with `--json`, whatever
  the console shows.
- **Text is shortened to fit the terminal, numbers never are.** A wide screen
  ellipsises company and industry names; a number that does not fit overflows
  rather than lose a digit. Piped output is never fitted.
- **Borders** are box-drawing characters where stdout can encode them and ASCII
  (`+-|`) where it cannot (a Windows code page). Headers are bold and borders
  dim on a colour terminal; `NO_COLOR` turns that off.
- **`ls SYMBOL`** keeps its sectioned report in every mode: on a terminal (or
  with `--table`) it is drawn in a border with a rule per section; piped, it is
  the plain text it was. `--csv` still flattens it to one row.
- **`fs`** turns the statement round for a terminal: line items down, periods
  across, as a statement is read, with as many of the latest periods as fit
  (the footer says when some are left out). **`fa`** is a field / value table.
- `--summary` on a terminal is a table of the statistics, one row per column.

## Examples

`-n` counts **bars**, not calendar days: `-n 5` returns five trading periods at the
selected `--frequency`, whichever weekends and holidays fall inside them. The query
window is widened accordingly and the series trimmed back to `-n` rows, so `-n` pairs
with `--start-date` (the first N bars from that date) or `--end-date` (the last N up
to it); all three together is an error.

```bash
# Adjusted daily closes from the warehouse (the default source)
duk ph AAPL --adj --close

# Weekly OHLC, last 52 weeks
duk ph AAPL -f week -n 52 --ohlc

# The first five trading days of 1990
duk ph AAPL --start-date 1990-01-01 -n 5

# Prices print at 2dp by default; -p widens it
duk ph AAPL --adj -p 4

# Screen tech names by market cap (warehouse snapshot, actively trading; market cap
# derived from SF1's shares where it can be, #109)
duk ls --sector Technology --market-cap ">1000000000"

# The same sector with the companies that stopped trading
duk ls --sector Technology --include-delisted

# Export to CSV, then compute a 20-day SMA (pure compute, no source needed)
duk ph AAPL --close -o prices.csv
duk ti sma -i prices.csv -c close -w 20

# Reconcile a symbol: the same raw series from the warehouse and a vendor should match
diff <(duk ph AAPL --close --csv) <(duk -S fmp ph AAPL --close --csv)
diff <(duk ph AAPL --close --csv) <(duk -S sharadar ph AAPL --close --csv)

# An index's inputs: adjusted closes and the day's market cap, monthly
duk ph AAPL --adj --close --mcap -f month -s 2010-01-01
# Every constituent's market cap in one read
duk mc --symbols-file members.txt -s 2010-01-01 -o caps.csv
```

### Price formatting

`ph` prints prices at two decimals (`250.00`). Sub-penny prices are **not** floored
to `0.00`: anything too small for the requested precision keeps four significant
digits instead (`0.0003123`), so a back-adjusted series with a long split record
still reports a real traded price. `-p/--precision` changes the decimal places.

Formatting is applied at the output boundary only. The DataFrame keeps full
precision, `--json` stays numeric, and `-o` files are written unrounded unless you
pass `-p` explicitly -- they feed the `ti`/`rc` compute path, where quantizing a
sub-dollar series would introduce real error.

### Exact prices: `--exact`

The DataFrame behind `ph` is floating point, so `--json` prints a stored
`13247980.736555` as `13247980.7365550008`. That is fine for a chart and wrong
for a program that keeps money exact, which then has to round the noise back
off at a scale it has to know.

`--exact` prints every value as the text the warehouse stores. Prices keep their
scale (`189.120000`), volume is an integer, and dates are `YYYY-MM-DD`. In
`--json` the numbers are strings, so a reader that parses JSON numbers as floats
cannot round one by accident:

```bash
duk -S db ph isin:US0378331005 --close --json --exact -s 2024-01-02 -e 2024-01-03
[{"date": "2024-01-02", "close": "185.640000"}, {"date": "2024-01-03", "close": "184.250000"}]
```

It is refused (exit 2) wherever it cannot be kept, rather than printing something
rounded under its name:
- with a vendor source (FMP and Sharadar send floats);
- with any `--frequency` but `day` (resampling computes new bars);
- with `--summary`;
- with `-p` (every stored digit is printed).

portable reads prices this way (its ADR 0029), naming each security by `sid:`
(its ADR 0032).

## Naming a security by identifier

Anywhere `duk` takes a ticker, it also takes a **CIK, ISIN or CUSIP**, written
`scheme:value`:

```bash
duk -S db ph  cik:51143            # IBM, by SEC filer number
duk -S db ph  isin:US4592001014 --adj
duk -S db ls  cusip:459200101      # the full company summary
duk -S db ls  cik:0000051143       # zero-padding is optional
```

| Scheme | Value | Notes |
|---|---|---|
| `cik:` | digits | leading zeros optional — `51143` and `0000051143` are the same filer |
| `isin:` | 12 characters | case and grouping are ignored: `isin:"us4592 0010 14"` works |
| `cusip:` | 8 or 9 characters | the check digit may be dropped |
| `sid:` / `security_id:` | the warehouse's `security_id` | `-S db` only: exactly one security, whichever tickers it held. What a client that has already resolved a security names it by (`duk th` prints it) |
| `ticker:` / `symbol:` | a ticker | an escape hatch, for when the argument must not be read as anything else |

**The prefix is required.** An identifier is not guessable from its shape — `51143`
is a plausible CIK and a plausible nothing — so a bare argument still means exactly
what it always did: a ticker, or for `ls` a company name. An *unrecognised* prefix
is not an error either, so `ls "Baker: A History"` is still a name search.

A malformed value is refused rather than passed on (`'cik:five' is not a CIK:
expected digits, e.g. cik:51143`). A transposed identifier that came back "no data
found" would read as *the warehouse does not hold this security*, which is a
different and much more alarming claim.

### One identifier, several securities

A CIK identifies an **issuer**, and an issuer can have more than one listed class.
When an identifier matches several securities, `duk` prints them and exits 1 — it
never picks:

```
$ duk -S db ph cik:1652044
CIK 1652044 matches 2 securities. Re-run with one of these tickers:
SYMBOL  NAME          EXCHANGE  STATUS
------  ------------  --------  ------
GOOG    Alphabet Inc  NYSE      active
GOOGL   Alphabet Inc  NYSE      active
```

### How resolution works, per source

In **db mode** the warehouse's own `cik`/`isin`/`cusip` columns are matched, on
normalised forms of both the typed and the stored value (migration 0023 indexes
exactly those expressions). CUSIP and ISIN also cross-check each other: a North
American ISIN is literally `country || CUSIP || check digit`, so `cusip:459200101`
still finds a security whose `cusip` the vendor left null but whose `isin` it
filled in, and vice versa. The resolved `security_id` — not the ticker it maps to —
is what the price query then uses, so a **reused ticker** cannot redirect the
answer to its current owner.

With **`-S fmp`** there is no security master, so the identifier is handed to FMP's
own `search-cik` / `search-isin` / `search-cusip` and the ticker that comes back is
used from there. **`-S sharadar`** refuses an identifier: Sharadar's TICKERS table
carries CUSIPs and the CIK, but `duk` does not read it yet, and guessing a ticker
would be worse than stopping. `ls QUERY` is db-only in every case.

Identifiers work on the MCP surface too: every tool taking a `symbol` accepts
`cik:`/`isin:`/`cusip:` (see [agent.md](agent.md)).

### A ticker on a date: `TICKER@YYYY-MM-DD`

A ticker is reused across issuers. Circuit City and Chemours were both `CC`, and
since the dead issuers were minted from Sharadar (#71) the warehouse holds both. A
bare ticker means the security that holds it now, or held it last. To name the one
that traded under it on a day, add the date (#80):

```bash
duk -S db ph CC@2008-06-30 --close     # Circuit City
duk -S db ph CC@2020-06-30 --close     # Chemours
duk -S db ls CC@2008-06-30             # the company summary, the same way
```

- **What it reads.** The ticker's periods in `mart.v_symbol_lookup` that contain
  the date; a period's `valid_to` is its last day. A period that starts on
  1900-01-01 is the "first seen" fallback for a ticker whose start fafnir never
  learned, so it counts only from its security's first bar. Of several, the
  latest start wins, then the primary period, then the lowest id.
- **Nobody is an answer.** A date on which no security traded under the ticker
  finds nothing: `CC@2012-01-03`, after Circuit City died and before Chemours
  listed. It does not fall back to the bare ticker, because the date was the
  question.
- **`-S db` only.** The vendors have no ticker history to read it against, so
  `-S fmp` and `-S sharadar` refuse it. A date after `@` that does not parse is an
  error (`TICKER@YYYY-MM-DD`). A name that merely contains `@` is still a name.
- **The bare ticker says when it is ambiguous.** In db mode, `ph` and `ls` with a
  ticker that has named more than one security still answer as before, and print
  the others on stderr with the dated form that reaches each (dates illustrative):

```
Note: CC has named 2 securities. The bare ticker reads the one holding it now, or
last; for another, name a day it traded:
NAME IT AS     NAME                     EXCHANGE  STATUS
-------------  -----------------------  --------  --------
CC@2026-10-21  Chemours Co              NYSE      active
CC@2009-03-06  Circuit City Stores Inc  NYSE      delisted
```

On the MCP surface, `resolve_symbol` takes `as_of`, and every tool taking a
`symbol` accepts the `CC@2008-06-30` form.

## `ls` lists: sectors, industries and how many securities each holds

```bash
duk ls --sectors                          # every sector, with security_count
duk ls --industries                       # every industry, its sector, its count
duk ls --industries --sector energy       # the industries within Energy
duk ls --sectors --exchange nyse          # counts on NYSE only
duk ls --sector=energy                    # a screen: energy, Energy, ENERGY alike
duk ls --industry "furnishings, fixtures & appliances"
```

- **Names are case-insensitive** -- `--sector`, `--industry`, `--exchange` and
  `--country` alike, and spacing does not matter either. A sector or industry
  the source does not know is refused with the nearest names
  (`Unknown sector 'enrgy'. Did you mean: Energy?`, exit 1), instead of a screen
  that prints *No data found* as if it were a fact about the market. A name may
  contain a comma (FMP's "Furnishings, Fixtures & Appliances"): the longest run
  of comma-separated pieces that is a known name wins.
- **`security_count`** is how many securities a screen with the same filters
  returns in that sector or industry: actively trading unless
  `--include-delisted`, scoped by any other screening flag. It is counted on
  `mart.security_latest`, so as of the last `fafnir db refresh-marts`. Every
  sector in `ref.sector` is listed, with 0 where none falls; the table's footer
  totals the column and says how many screened securities have no sector at all.
- **An industry's `sector_name`** is the sector its securities are classified in:
  `ref.industry` carries none. An industry spanning two sectors is listed under
  each with its count in each; one holding no security has no sector to name
  (empty, and 0). `--industries --sector X` lists only the industries in X.
- **`--sector=` / `--industry=` screens** carry `sector` and `industry` columns,
  and the table's footer the number of securities found.
- **`-S fmp`** lists names only: FMP's list endpoints carry no counts, and
  computing them would page the vendor's whole screener on every call. The
  `security_count` (and, for industries, `sector_name`) columns are there as
  explicit nulls with a note on stderr, and a screening flag on a list is
  refused there.
- **`ls -S fmp` is deprecated** (3.11.0) and is removed in 4.0.0, with the
  removals of `ti` and `yc` ([plan](plans/duk-screen.md#phase-4-retire-fmp-from-duk-ls)).
  It warns on stderr and works as before; stdout is unchanged. duk reads the
  warehouse; vendor reads stay for reconciliation only (`ph`, `mc`).
- **`--dividend` is refused in the warehouse** (`-S db`):
  `mart.security_latest` holds no dividend, and the filter used to be dropped
  silently, printing the unfiltered screen. The refusal names its replacement,
  the factor panel's trailing yield: `duk sc --where "dividend_yield_ttm > 0.03"`.
  It still screens with `-S fmp`, with a deprecation warning, until 4.0.0.

## `th`, `ca`, `tc` — identity, actions and sessions, as stored

Three reads for a program keeping its own books, which needs more than prices:
which security a ticker named on each day, the splits and dividends at event
grain, and the venue's sessions. They return the warehouse's rows as they are
-- no resolution ladder, no fallback, no rounding -- and leave the policy to the
caller. portable's `FafnirProvider` reads fafnir through these and `ph` alone,
with no SQL of its own (its ADR 0032); the JSON they print is pinned by
`test/duk/test_db_portable_reads_integration.py`, so change both together.

**`duk th SYMBOL... [-s DATE] [-e DATE]`** -- ticker history.
- A ticker lists every security that has traded under it, one row per period
  from `valid_from` to `valid_to` inclusive (empty: still open), oldest first,
  each with the security it named: `security_id`, its current
  `primary_symbol`, name, `asset_type`, venue, currency, country, CIK, ISIN,
  CUSIP and listing status. `-s` / `-e` keep the periods overlapping the range.
- A security (`cik:`, `isin:`, `cusip:`, `sid:`, `TICKER@DATE`) lists every
  ticker it has held: `duk th sid:7` is FB, then META. A CIK with several
  classes lists them all: a listing, not a pick.
- Several tickers are one read -- `duk th AAPL MSFT XOM` -- each one's periods
  in the order the tickers were given, oldest first; every row's `symbol` says
  which ticker it belongs to. Several securities work the same way. Tickers and
  securities in one call are refused (exit 2): a ticker lists the securities it
  named, a security the tickers it held. portable reads a whole portfolio's
  histories this way, in one process.
- A period starting `1900-01-01` is fafnir's "first seen" fallback for a ticker
  whose start it never learned, not a listing date. Where two periods cover one
  day both are printed; deciding between them is the caller's.
- The table shows the narrow view; `--json` / `--csv` carry every column.

**`duk ca SYMBOL [-s DATE] [-e DATE] [--type split|dividend] [--exact]`** --
corporate actions, from `mart.v_corporate_action` (migration 0033; an older
warehouse is refused, naming it).
- One row per event, by ex-date: `action_type`, the split's
  `split_numerator` / `split_denominator`, the `dividend_amount` per share and
  its `currency`, the `record_date`, `payment_date` and `declaration_date`,
  `corporate_action_id`, `security_id` and the `source` that supplied it.
  `-s` / `-e` bound the ex-date.
- `--exact` prints every number as the stored decimal text, JSON strings
  included (`"0.242500"`, `"4.000000"`), as `ph --exact` does. CSV is always the
  stored text.
- Mergers and renames are not corporate actions here: a rename is a ticker period
  (`duk th`), a delisting's reason is `mart.v_security_lifecycle`. A spin-off
  appears as a split row on its ex-date whose ratio is a total-return factor, not a
  share count (spin-as-split; operations.md, "A spin-off is a split row"). Marked
  (`split_kind`, fafnir #283), the table shows it as `spin factor 224278:100000`, and
  the footer counts it apart from the splits. JSON and CSV are unchanged, since they
  are portable's contract: read `mart.v_corporate_action.split_kind` for the kind.

**`duk tc [EXCHANGE] [-s DATE] [-e DATE]`** -- the trading calendar.
- Without `EXCHANGE`, every venue with a calendar: `first_date`, `last_date`,
  `open_days`, `closed_days`.
- With one (any case), its rows in the range: `date`, `is_open`,
  `session_note`. fafnir seeds open days only, so inside the span a weekday with
  no row is closed, and a closure no rule predicts is a row with `is_open`
  false (migration 0022). Outside the span nothing is known.
- A venue with no calendar is reported as such, never answered with another
  venue's; falling back (fafnir's own ingestion judges such a venue by NASDAQ's)
  is the caller's decision.

The MCP read profile has the same three reads as `ticker_history`,
`corporate_actions` and `trading_calendar` ([agent.md](agent.md#the-tools)),
over the same `duk.datasource.db` functions, so they return the same rows.

## `mc` and `ph --mcap` — daily market cap

The input to a cap-weighted index: each security's market cap on each day, derived by
the warehouse when it is read (migration 0042;
[ADR 0019 §5 and its amendment](adr/0019-derived-metrics-not-vendor-metrics.md#amendment-2026-11-daily-market-cap-and-the-share-factor);
[data dictionary](data_dictionary.md#daily-market-cap-function-and-view)).

**What it is.** The market cap on a day is the product of:
- the raw close that day;
- the shares outstanding of the latest balance sheet in force that day, filed within
  two years and put in that day's share terms with the warehouse's splits;
- SF1's share factor: an ADR's ratio (TSM's 0.2), or a multi-class issuer's conversion
  into its primary class (BRK.B's about 1.52).

The count steps when a 10-Q or 10-K becomes known (`known_from`). Between filings only
a split moves it, so the cap is continuous across a split while the raw close drops by its ratio.
Nothing known later reaches an earlier day.

**`duk mc SYMBOL... [--symbols-file FILE] [-s] [-e] [-n] [-f] [--exact]`**
- One row per day with a cap: `date, close_raw, shares_outstanding, share_factor,
  market_cap, currency, fiscal_date, known_from`. The last two name the balance sheet
  the count came from.
- **Several securities in one read.** Name them (`duk mc AAPL MSFT XOM`), or list them
  in `--symbols-file` (`-` for stdin; spaces, commas or lines; `#` comments). The rows
  gain `symbol` and `security_id`, each security's oldest first, in the order named.
  Tickers resolve on one connection, and the caps come back in one query, so a list of
  hundreds costs about what one does. A ticker that resolves to nothing stops the
  command (exit 1, naming every one), rather than leaving a constituent out.
- SYMBOL is any of `ph`'s forms: a ticker, `cik:`/`isin:`/`cusip:`, `sid:` or
  `TICKER@YYYY-MM-DD` (the member that traded under a reused ticker on that day).
  A security named twice (FB and META) is read once.
- `-f` resamples as `ph` does: each period's last bar, labelled with the period's end,
  so `mc -f month` and `ph -f month` join on the date. `-n` is per security.
- `--exact` prints the warehouse's decimals as text (daily, `-S db`), as `ph --exact`
  does.
- **No cap**, and a note on stderr saying why, for:
  - a fund or an ETF;
  - a security Sharadar does not feed;
  - days before the first filing, or more than two years after the last balance sheet;
  - a secondary share class. SF1 files an issuer under its primary class, whose cap
    counts every class's shares, so the note names that class: `duk mc GOOG` points
    at GOOGL. An index holding both classes would hold Alphabet twice.
- There is no float adjustment: SF1 carries no float.
- On a warehouse that predates migration 0042, `mc` and `ph --mcap` are refused,
  naming it (`fafnir db migrate` on the host).

**`duk ph SYMBOL --mcap`** appends one column, `market_cap`, to whatever `ph` prints:
- **Never adjusted.** With `--adj`, the table's footer says `market_cap unadjusted`.
  Together they are a total-return index's two inputs: `ph --adj --close --mcap` gives
  the returns and the weights.
- The field filters keep it (`--close --mcap` is `date, close, market_cap`), and `-f`
  takes the period's last. With `--exact` it is the stored decimal text.
- Empty where `mc` would have no row, with the same note.

**Against Sharadar.** `-S sharadar` reads Sharadar's own figure from its DAILY table
(`marketcap`, in millions to one decimal, so a resolution of $100,000), converted to
dollars. It is computed as the warehouse's is (`closeunadj × sharesbas × sharefactor`),
so the two should agree to that resolution. A day where they do not is worth a look: a
filing the two date differently, or a split one of them lacks.

```bash
diff <(duk ph AAPL --close --mcap --csv -s 2025-01-01) \
     <(duk -S sharadar ph AAPL --close --mcap --csv -s 2025-01-01)
```

`-S sharadar mc` prints `date` and `market_cap` only (DAILY has no count). DAILY covers
SEP's equities: an ETF has no row. Tickers only, as for `-S sharadar ph`. FMP's market
cap is not read: `-S fmp` refuses both.

The MCP read profile's `market_cap_history` ([agent.md](agent.md#the-tools)) returns
`mc --exact`'s rows for up to 1,000 securities, through the same function.

## `ls QUERY` — one company, everything held

`ls` with a positional argument switches from listing many securities to
summarizing one:

```bash
duk -S db ls AAPL                 # by ticker
duk -S db ls "Apple Inc"          # by company name (case-insensitive)
duk -S db ls AAPL --json          # one nested object
duk -S db ls AAPL --csv -o a.csv  # one flat row
```

Four sections, always all four — "not loaded" and "nothing to report" are
different claims about a warehouse, so a section is never silently omitted:

1. **Meta** — ticker, name, sector, industry, market cap, beta, listing status,
   IPO/delisting dates, CIK/ISIN/CUSIP.
2. **Price history** — coverage span and bar count, last close and volume, the
   52-week range, trailing 1M/3M/6M/YTD/1Y returns, annualised volatility and max
   drawdown. Coverage is counted on the **raw** bars; the statistics are computed
   on the **adjusted** series, which is the basis a current price should be
   compared against.
3. **Corporate actions** — split and dividend counts and boundaries, the trailing
   twelve months of dividends and the yield that implies, and adjustment-factor
   state.
4. **Data quality** — open flags for that security, grouped by check, naming the
   bars they point at. Full triage stays with `fafnir dq list --detail --symbol X`
   on the warehouse host; see [ADR 0009](adr/0009-mart-is-the-read-seam.md) for why
   the summary sees counts and keys but not `detail`.

**Fundamentals** is a fifth section that reports "not loaded" until that milestone
lands. It is a capability probe, not a stub: when `mart.v_security_fundamentals_latest`
exists, the section starts rendering with no `duk` release. `duk` derives the
multiples it prints (P/E, P/S, P/B, net margin, ROE) from the statements shown
beside them rather than storing vendor ratios, so the arithmetic is checkable; a
quarterly statement is annualised ×4 and says so.

### Resolution

Ticker first, name second — a ticker is an exact intent and never loses to a
substring match, so `ls CAT` is Caterpillar even if another company has "cat" in
its name. The ladder is: live ticker → primary symbol → a ticker the company
traded under before a rename (reported as *"Matched a former ticker: …"*) → company
name, exact match first, then `ILIKE`.

A `cik:`/`isin:`/`cusip:` argument short-circuits that ladder entirely — the user
named a key, so no rung below can improve on the answer, and falling through would
end in a name search for the literal string `"cik:51143"`.

A name matching several companies prints a did-you-mean table and exits 1. It never
picks the first — answering confidently about the wrong company is the one failure
that cannot be spotted from the output.

### Rules and exit codes

| Situation | Behaviour |
|---|---|
| `QUERY` + a screening or list flag | error, exit 1 — one selects a company, the other selects many |
| `QUERY` + `--summary` | error, exit 1 — `--summary` means "row count" in list mode; the profile *is* the summary |
| no match | `No company found matching 'X'.` on stderr, exit 1 |
| several name matches | candidate table on stderr, exit 1 |
| malformed identifier | error naming the scheme, exit 1 |
| identifier matching several securities | candidate table on stderr, exit 1 |
| `-S fmp` / `-S sharadar` | error, exit 1 — three of the four sections describe the warehouse, so falling back would answer a different question |
| `-n/--limit` | ignored |

`--json` in profile mode is a **nested object**, where list mode emits an array of
records. That divergence is deliberate: flattening the report into a record array
would destroy the DQ breakdown. `--csv` gives a single flat row of scalars, in which
the DQ table collapses to an `open_dq_flags` count.

## `fs` and `fa` — statements and factors, point in time

```bash
duk fs AAPL                                   # annual income statements, as known today
duk fs AAPL --statement balance --period quarter -n 8
duk fs AAPL --as-of 2015-06-30                # what was known on that day
duk fs CC@2008-06-30 --as-of 2008-06-30       # a reused ticker, named on a date
duk fa AAPL                                   # the factor row as of the last refresh
duk fa AAPL --as-of 2015-06-30 --json         # the panel's month-end row on or before
```

Both read the warehouse only: `-S fmp` and `-S sharadar` exit 1 with a *db mode
only* message. The statements are Sharadar SF1's, versioned on two timelines
([ADR 0018](adr/0018-bitemporal-fundamentals.md));
[fundamentals.md](fundamentals.md) has the model.

**`duk fs SYMBOL [--statement income|balance|cash] [--period annual|quarter]
[--as-of DATE] [-n N]`** prints one row per period, oldest first, with `-n` keeping the
latest N.
- **Point in time.** Each period is the version in force on `--as-of` (default today),
  the rule `mart.fn_statements_as_of` applies: a period filed later is absent, and a
  restatement made after that date does not show. `known_from` and `knowledge_source`
  (`filed`, `observed`, `estimated`) say when each row became known, and `version_no`
  which version it is. A vendor correction's superseded row never shows.
- **Two dates, two meanings.** `TICKER@DATE` names the security that traded under a
  reused ticker that day ([above](#a-ticker-on-a-date-tickeryyyy-mm-dd)); `--as-of`
  bounds what was known. Pass both for a backtest of a reused ticker.
- **Values.** Amounts are in the reporting currency (`reported_currency`), at 2
  decimals by default (`-p`). A NULL item prints empty, never 0. Share counts are in
  the share terms of `known_from` (ADR 0019).

**`duk fa SYMBOL [--as-of DATE]`** prints the factor row, one field per line
(`field,value`; `--json` gives an object).
- **Which row.** Without `--as-of`, the latest snapshot
  (`mart.security_fundamentals_latest`, as of the last `fafnir db refresh-marts`).
  With it, the panel's month-end on or before the date (`mart.fundamental_panel`),
  every input as known then. `as_of_date` in the output says which.
- **No row** means the security did not trade in the week to that date, or the
  date is before the panel's first month-end (1998). Either is printed, exit 0.
- **Values.** Ratios are empty where a denominator is missing, zero or negative, and
  nothing is winsorized or filled ([ADR 0019](adr/0019-derived-metrics-not-vendor-metrics.md)).
  Precision is 4 decimals by default (`-p`), since the factors are ratios.

**A secondary share class** (GOOG, BRK.A) holds no statements: SF1 files an issuer's
under its primary class. Both commands then answer with the one class under the same
CIK that holds them, and say so on stderr: `Note: GOOG holds no statements of its own;
SF1 files its issuer's under GOOGL (CIK 1652044). Shown: GOOGL's.` With no CIK, or
several classes holding statements, there is no fallback.

| Situation | Behaviour |
|---|---|
| `-S fmp` / `-S sharadar` | `… (db mode only). Re-run with -S db.`, exit 1 |
| no security matches | `No security found for X.` on stderr, exit 1 |
| no period known on `--as-of` | `No annual income statements for X as known on D`, exit 0 |
| `fa` and no row | the reason, exit 0 |
| the panel never refreshed | `… has not been refreshed yet: run fafnir db refresh-marts`, exit 1 |

The MCP read profile has the same two reads as `statements_as_of` and `factor_row`
([agent.md](agent.md#the-tools)), and they return the same rows.

## `sc` — screen the universe, point in time

```bash
duk sc --where "earnings_yield > 0.06" --where "roic > 0.12" -n 25
duk sc --as-of 2015-06-30 --sector Technology,Industrials --min-mcap 2e9 \
       --where "fcf_yield > 0.05" --sort fcf_yield:desc -o screen.csv
duk sc --as-of 2026-11-14 --exact-date --lag 45 --where "piotroski_f >= 7"
duk sc --pct roic,fcf_yield --within sector --where "roic_pct >= 0.8" --json
duk sc --columns earnings_yield,book_to_price,net_debt_to_ebitda --sort market_cap:desc
duk sc --as-of 2015-06-30 --where "fcf_yield > 0.05" --funnel   # only the funnel
```

`sc` answers "which securities, with which values, as known on D", and says how it got
there. It reads the warehouse only. It is one served read, `cross_section`, so it
answers the same over a DSN and over the [HTTP API](#without-a-tunnel-the-http-api);
the MCP read profile has the same read as `factor_screen`
([agent.md](agent.md#screening-the-universe)). The
[plan](plans/duk-screen.md) has the design.

**Which rows.** The universe is the source's rows: every security with statements that
traded in the week to the date (a raw close > 0) and had a basis then, ending within two
years. Funds, ETFs and secondary share classes have no statements, so no row. Dead issuers
keep their rows for as long as they traded, so a historical screen is survivorship-free;
a security whose feed froze ([ADR 0020](adr/0020-an-unfed-security-is-frozen-not-stale.md))
stops having rows after its last session.

| Invocation | Source | `as_of_date` reported |
|---|---|---|
| no `--as-of` | `mart.security_fundamentals_latest` | the day of the last `fafnir db refresh-marts` |
| `--as-of D` | `mart.fundamental_panel` at the last month-end on or before `D`, as `fa --as-of` resolves it | that month-end |
| `--as-of D --lag N` | `mart.fn_fundamental_panel(ARRAY[month_end], N)`: statements as known `N` days before, prices at the month-end | that month-end |
| `--as-of D --exact-date [--lag N]` | `mart.fn_fundamental_snapshot(D, N)`, computed on read | `D` |

`--exact-date` and `--lag` are answered over a direct database connection (a DSN) only.
Over the HTTP API they are refused before anything is sent, and the API itself refuses
them whoever asks; MCP's `factor_screen` has neither. See *Cost* below.

**In order**, which fixes what a percentile means:

1. **Universe filters:** `--sector`, `--industry` (comma-separated, any case, the nearest
   names on a miss), `--exchange`, `--currency` (the trading currency), `--min-mcap`
   and `--max-mcap` (inclusive, on the panel's market cap in the trading currency),
   `--exclude-currency-mismatch`, `--exclude-estimated` (rows whose knowledge date
   is inferred) and `--exclude-dq` (today's queue: latest snapshot only).
2. **Ranks:** `--pct COL` adds `COL_pct`, the `percent_rank()` of the column over the
   non-NULL values in its group, `--within sector` (the default), `industry` (sector and
   industry, as `mart.v_industry_fundamentals` groups) or `universe`. Ascending: a
   higher value is a higher rank, so invert a multiple or rank the yield. A NULL value,
   a NULL group, or a group with fewer than three values gets a NULL rank.
3. **Factor filters:** `--where "COL OP VALUE"`, repeatable and ANDed, with `OP` one of
   `>`, `>=`, `<`, `<=`. `VALUE` is a number (`1e9`, `0.06`, `-0.2`), or a date for a
   date column. A range is two filters; there is no OR (run two screens). **A NULL
   never passes**, and the funnel counts NULL removals apart, so "fell to the filter"
   and "n.m." can be told apart. `COL_pct` is filterable once `--pct` computes it.
4. **Sort and limit:** `--sort COL[:asc|desc]`, repeatable; NULLs last in either
   direction, and `security_id` breaks ties, so the order is deterministic. The default
   is `market_cap:desc`. `-n` applies after the sort; there is no limit by default.

**Columns.** Every row carries who it is (`security_id`; `symbol`, the ticker it traded
under on `as_of_date`, so a 2015 screen shows the 2015 ticker; today's `primary_symbol`
and `company_name`), what it was priced at (`as_of_date`, `price_date`, `close_raw`,
`market_cap`, `trading_currency`), how it is classified (`sector_name`, `industry_name`,
`exchange_code`: **today's**, as the [look-ahead rules](fundamentals.md#the-look-ahead-rules)
say), which statements the factors came from and when they were known (`basis`,
`fiscal_date`, `known_from`, `knowledge_source`, `days_since_filing`, `currency_mismatch`),
and what is known about it today (`dq_open_flags`, `feed_frozen_on`). `--columns` adds
any other column (`--columns all`: every factor), and a column filtered, sorted or ranked
on is added too. The factors are the panel's, defined once in
[fundamentals.md](fundamentals.md#definitions): a ratio is NULL where its denominator is
missing, zero or negative, and nothing is winsorized.

**The allowlist.** A column a screen can name is one of three kinds, held in code
(`duk.datasource.db.SCREEN_COLUMNS`) and to the panel by a test that reads the
function's columns from the catalog:

- **identity:** shown, sorted and selected, never compared (`sector_name`, `basis`, …);
- **filterable:** a factor or market-state number (`roic`, `market_cap`,
  `days_since_filing`, …);
- **context:** today's state (`dq_open_flags`, `feed_frozen_on`, `delisted_date`,
  `is_actively_trading`), shown always and filtered or sorted on only in the latest
  snapshot.

Filters are structured: a column name never reaches SQL except from the allowlist, and
every value is a bound parameter.

**The funnel.** Every screen reports how it got its rows. It is counted in the same
statement as the rows, in one pass:

```text
STEP                                         REMAINING  REMOVED  REMOVED NULL
universe (mart.fundamental_panel 2015-06-30)     4,212
sector in (Technology, Industrials)              1,108    3,104         0
market_cap >= 2000000000                           611      497         0
fcf_yield > 0.05                                   143      468        61
matched                                            143
returned (limit 25)                                 25
```

`matched` is the count before `-n`, so "25 rows" and "the first 25 of 143" differ. A
table prints the funnel under the rows. CSV writes the rows to stdout and the funnel to
stderr; `-o FILE.csv` writes the funnel beside it as `FILE.funnel.csv`. `--json` (and
`-o` with it) is one object: `as_of_date`, `source`, `lag_days`, `exact_date`,
`refreshed_as_of` (the materialized source's newest date; null when computed on read),
`matched`, `funnel` and `rows`. CSV and JSON carry every column at full precision; `-p`
sets the table's decimals (4).

**Selection, not scoring.** duk filters, ranks within a group, sorts, limits and counts.
Composite scores, z-scores, winsorizing and neutralizing are the caller's research
decisions, made on these raw values.

| Situation | Behaviour |
|---|---|
| `-S fmp` / `-S sharadar` | `sc reads the warehouse; re-run with -S db.`, exit 1 |
| a column not on the allowlist | `filter 1: 'rioc' is not a column a screen can use. Did you mean: roic?`, exit 1 |
| today's state with `--as-of` (`--where`, `--sort` or `--exclude-dq`) | `` `delisted_date` is today's state; filtering a screen as of 2015-06-30 on it is look-ahead ``, exit 1 |
| `--as-of` before the panel | `--as-of 1997-12-31 is before the factor panel …`, exit 1 |
| `--lag` or `--exact-date` without `--as-of` | `--lag needs --as-of: the latest snapshot is lag 0 by construction.`, exit 1 |
| `--lag` or `--exact-date` over the HTTP API | `An exact-date screen computes the whole cross-section on read, so the warehouse answers it over a direct database connection (a DSN) only …`, exit 1 |
| an unknown sector or industry | `Unknown sector 'tech'. Did you mean: …?`, exit 1 |
| the source never refreshed | `… has not been refreshed yet: run fafnir db refresh-marts`, exit 1 |
| no row survives | the empty table, its funnel, exit 0: an empty screen is an answer |

**Cost.** A month-end, or the latest snapshot, reads a materialized view: 0.03-0.04 s on
a synthetic thousand securities, filters and ranks included. `--exact-date` and `--lag`
compute a whole cross-section on read through the panel's function: 2.0-2.6 s there, and
an estimated 15-20 s on production's universe, close to a serving role's 30 s
`statement_timeout`. So they are a DSN's only: the
[plan](plans/duk-screen.md#risks-and-open-questions)'s open question 1, decided
2026-11-30. A month-end is the case a screen usually wants.

## `panel` — bulk point-in-time reads, with a lineage block

The reads the factor model is computed from ([ADR 0025](adr/0025-bulk-point-in-time-panel-reads.md),
fafnir 3.18.0, migration 0053): every security over a range of dates, as an Arrow
table, with a block saying what was read. Each is a library function and a `duk
panel NAME` command:

| `NAME` | Library read | One row per | Point-in-time rule |
|---|---|---|---|
| `prices` | `panel_prices(start_date, end_date, security_ids=None, market_cap=True)` | security and bar | Total return from the previous bar's adjusted close; market cap as `fn_daily_market_cap` has it that day |
| `statements` | `panel_statements(items, start_date, end_date, security_ids=None)` | version and line item | Every version whose knowledge interval overlaps the range; one known only later is absent |
| `universe` | `panel_universe(start_date, end_date, security_ids=None)` | security with a bar in the range | Lifecycle facts are dated events; today's attributes are named `*_current` |
| `classification` | `panel_classification(map_version=None, security_ids=None)` | SIC interval | ADR 0028's intervals, `carried_back` marked |
| `rates` | `panel_rates(start_date, end_date)` | NYSE session | The bill rate published before the session (ADR 0027) |
| `filings` | `panel_filings(start_date, end_date, security_ids=None)` | landed EDGAR header and security | Every header filed on or before `end_date`, those before `start_date` included (fafnir 3.20.0, [ADR 0030](adr/0030-estimation-universe-attributes-point-in-time.md)) |
| `attribute-snapshots` | `panel_attribute_snapshots(start_date, end_date, security_ids=None)` | security and recorded change | The state in force on `start_date` (dated `start_date`) and each change recorded after it; nothing before the first snapshot (ADR 0030) |
| `bars` | `panel_bars(start_date, end_date, security_ids=None)` | security and bar | Adjusted open, high, low and close under today's factors; the previous bar as `prices` finds it ([below](#bars--adjusted-open-high-low-and-close); fafnir 3.23.0, [ADR 0041](adr/0041-panel-bars-bulk-ohlc-read.md)) |
| `calendar` | `panel_calendar(start_date, end_date, exchange="NYSE")` | day the venue's calendar marks | `duk tc`'s rows; the calendar has no history, so its state is a digest ([below](#calendar-and-treasury-rates--the-calendar-and-the-curve-with-a-lineage-block); fafnir#396) |
| `treasury-rates` | `panel_treasury_rates(start_date, end_date, as_of=None)` | observation date and tenor | `duk yc -S db`'s rows; with `as_of`, each value at its latest vintage published on or before it ([below](#calendar-and-treasury-rates--the-calendar-and-the-curve-with-a-lineage-block); fafnir#396) |
| `dq-flags` | `panel_dq_flags(start_date, end_date, security_ids=None, min_severity="error")` | data-quality flag on a bar | Open and resolved flags with `detected_at` and `resolved_at`: the reader applies "open as of t" itself ([below](#dq-flags--data-quality-flags-on-bars); fafnir#395, [ADR 0042](adr/0042-forecast-data-quality.md) §1) |

```bash
duk panel prices -s 2024-01-01 -e 2024-12-31 -o panels/
duk panel statements --items revenue,shares_outstanding,share_factor \
    -s 1999-01-01 -e 2024-12-31 -o panels/
duk panel universe -s 2024-01-01 -e 2024-12-31 -o panels/ --json   # prints the lineage
duk panel filings -s 2024-01-01 -e 2024-12-31 -o panels/
duk panel attribute-snapshots -s 2024-01-01 -e 2024-12-31 -o panels/
duk panel bars -s 2024-01-01 -e 2024-12-31 -o panels/
duk panel calendar -s 2024-01-01 -e 2024-12-31 -o panels/
duk panel treasury-rates -s 2024-01-01 -e 2024-12-31 --as-of 2024-12-31 -o panels/
```

`filings` is fu's contract (its ADR 0003, M4b amendment): columns `security_id`,
`cik` (ten digits), `filing_date`, `form_type` as EDGAR's index writes it, in that
order, ordered by security, date and form. A CIK shared by several securities (two
share classes) gives a row for each. It is what fafnir has landed, not every filing:
one header per CIK and quarter, preferring the 10-K and 10-Q family, 20-F, 40-F and
6-K (ADR 0028, amended by ADR 0030). fu reads a security's SEC filer status from the
forms; fafnir interprets none. `attribute-snapshots` has the columns
`security_id`, `snapshot_date`, `exchange_code`, `vendor_category`,
`trading_currency`, `is_etf`, `is_fund`: the layout fu's
`scripts/measure_estu_attributes.py --snapshot` reads. Both are refused over the API
past the row limit; name `--security-ids` there, or read over a database connection.

`universe`, `filings` and `attribute-snapshots` find their securities first (those
with a bar in the range, or the ones named), then read their view a batch of ids per
statement: 100 for `universe`, 500 for the other two (fafnir 3.42.1,
[fafnir#428](https://github.com/rtrimble13/fafnir/issues/428)). Asked as "securities
with a bar in the range" in one statement, the planner built
`mart.v_security_universe` for every security fafnir holds on every read: 18 minutes
for each month of fu's industry census, and over 30 seconds for five named
securities. The rows, their order and the lineage block are what they were. The
universe view's plan turns bad above about 200 ids, so its batch is the smaller one;
a statement stays inside the readers' statement timeouts.

Each writes `NAME.parquet` and, beside it, `NAME.lineage.json`; `statements` also
writes `statements.splits.parquet`, and `treasury-rates` writes
`treasury-rates.tenors.parquet`. `--security-ids 2,5` narrows a read; without it
a read covers every security it applies to. In Python:

```python
from duk.datasource import db

table, lineage = db.panel_prices(dsn=dsn, start_date="2024-01-01", end_date="2024-12-31")
frame = table.to_pandas()             # security_id, trade_date, close_adj, total_return, ...
lineage["sources"][0]                 # {"relation": "core.daily_price", "max_ingestion_run_id": ...}

answer = db.panel_statements(dsn=dsn, items=["shares_outstanding"],
                             start_date="2020-01-01", end_date="2024-12-31")
answer.extras["splits"]               # security_id, ex_date, split_ratio (new per old)
```

A read returns a `Panel`, which unpacks as `(table, lineage)`; `extras` holds a read's
supporting tables. Numbers are float64, because the consumer is a statistical model;
the exact decimals portfolio accounting reads (`--exact`) are untouched.

**`prices`.** `close_raw` is as traded; `close_adj` and `price_factor` are split and
dividend adjusted under today's factors; `volume` is raw shares, `volume_factor` its
adjustment. `total_return` is `close_adj / close_adj of the previous bar - 1`: a split,
a cash dividend or a spin factor between the two bars is in the ratio of their
factors, so the return is total, and a later action, which multiplies both closes by
the same factor, never moves it. The previous bar is the security's last one before
the row, even across a gap: `prev_trade_date` names it and `sessions_spanned` counts
the NYSE sessions the return covers (1 for consecutive sessions), so the caller
decides what a return over a gap is worth. A security's first bar has no return, nor
does one whose previous bar is more than 400 days earlier. No delisting return is
computed: a dead security's last row is its last bar. `currency`,
`shares_outstanding`, `share_factor`, `market_cap`, `mcap_fiscal_date` and
`mcap_known_from` are [`mc`'s](#mc-and-ph---mcap--daily-market-cap), None on a day
with no count in force. A long range is read a calendar year a call.
From Python, `market_cap=False` (fafnir 3.92.0) leaves those six columns and
`volume_factor` out and computes no market cap, in about a third of the time; every
column it keeps is the same value, bit for bit. A reader of returns over a long
history asks for it.

**`statements`.** One row per version and item: `statement`, `item`, `item_class`
(`flow`, `stock`, `share_count`; `share_factor` for SF1's share factor, item
`share_factor`), the period, `value`, `version_no`, `known_from`, `known_to`
(half-open), `knowledge_source` and `reported_currency`. A `None` value is kept: a
later version that blanks an item must replace the earlier value in an as-of join,
not leave it standing. A vendor correction's replaced rows are not returned. Share
counts are in the share terms of `known_from` (ADR 0019): multiply by the
`split_ratio` of each split in `extras["splits"]` with `known_from < ex_date <= D`
for day D's terms. An item that is not a column of `ref.statement_line_item` (or
`share_factor`) is refused.

**`universe`.** `first_trade_date`, `last_trade_date`, `delisted_date`,
`delist_reason`, `delist_event_date`, `acquirer_security_id` are events with dates,
the caller's to read as of a date. `share_class_role` is `own`, `secondary` (another
class of the issuer holds the statements: `statements_security_id`) or `none`. Every
other column (`symbol_current`, `exchange_code_current`, `asset_type_current`,
`vendor_category_current`, …) is today's, and never history.

**The lineage block** is the same shape for every read, the one
[`doc/schemas/factor-manifest.schema.json`](schemas/factor-manifest.schema.json)'s
`lineage_block` validates and `fu` copies into its run manifest:

```json
{
  "read": "panel_prices",
  "relations": ["mart.fn_total_return_panel", "mart.v_daily_price_lineage", "..."],
  "sources": [
    {"relation": "core.daily_price", "max_ingestion_run_id": 9812,
     "latest_loaded_at": "2026-12-02T03:41:07+00:00", "rows": 1335600},
    {"relation": "core.corporate_action", "max_ingestion_run_id": 9807,
     "latest_loaded_at": "2026-12-02T03:12:55+00:00", "rows": 931204}
  ],
  "read_at": "2026-12-03T14:00:02+00:00",
  "fafnir_version": "3.18.0",
  "args": {"start_date": "2024-01-01", "end_date": "2024-12-31", "security_ids": null}
}
```

For the rows a read returns (`core.daily_price` for prices, each statement table for
statements), `max_ingestion_run_id` and `latest_loaded_at` are the highest among
those rows. For a table the read depends on as a whole (the corporate actions behind
every adjusted close, the statements behind the market cap) they are the table's,
from `mart.v_panel_input_state`, which answers from indexes (migration 0063: about
9 s a call on the host before it, each call scanning the statement tables whole).
The block identifies the state of the inputs; it does not preserve it.

**Where to run it.** Over a database connection on the host. The reads are served
over the HTTP API too, for a small pull, but a request estimated at more than 250,000
rows is refused there (*would return about N rows … Read it over a database connection
on the host*), never answered with part of a table. `scripts/time_panel_reads.py`
times one year of prices, bars and the key statement items on the host, for the
sizing report.

### `bars` — adjusted open, high, low and close

What range-based volatility estimators (Parkinson, Garman–Klass, Rogers–Satchell,
Yang–Zhang) and HAR on range-based realized variance read
([ADR 0041](adr/0041-panel-bars-bulk-ohlc-read.md), fafnir 3.23.0, migration 0056,
`mart.fn_bars_panel`). One row per security and bar, float64:

| Column | What |
|---|---|
| `security_id`, `trade_date` | the bar |
| `open_adj`, `high_adj`, `low_adj`, `close_adj` | the raw price × the bar's cumulative price factor: the factor `mart.v_daily_price_adjusted` (`ph --adj`) applies, today's |
| `close_raw`, `price_factor` | the close as traded, and the factor |
| `volume` | raw shares, as `prices` returns it |
| `prev_trade_date`, `prev_close_adj` | the security's previous bar, however far back, and its adjusted close under today's factors: Yang–Zhang's overnight term is `open_adj / prev_close_adj`. None for a first bar |
| `sessions_spanned` | NYSE sessions from the previous bar to this one: 1 for consecutive sessions |
| `ohlc_degenerate` | true where the raw open, high, low and close are all equal |

**The same previous bar as `prices`.** The previous bar is found by `prices`' query,
so `close_adj`, `prev_trade_date` and `sessions_spanned` equal `panel_prices`' on
every bar, and `close_adj / prev_close_adj - 1` is its `total_return`. For a
security's first bar in a calendar year's read, the previous bar is looked for no
further back than 400 days before that read's first day; none there is None.

**`ohlc_degenerate` is a flag, not a refusal.** A mutual fund's NAV bar has open =
high = low = close, and a range estimator on it returns zero volatility; but a thinly
traded stock can print one trade a day, so the read does not decide what the flag
means. The reader refuses a range estimator for a fund whose bars have no range, from
the flag and the fund attributes `universe` returns. Nothing is returned as a zero
range in place of that refusal. The flag is computed exactly: each adjusted price is
the unrounded product of the raw price and the same positive factor.

**Levels move; ratios do not.** The adjusted prices are under today's factors, so a
split or dividend loaded later restates every earlier level. Within a bar, open, high,
low and close are multiplied by the same factor, so `high_adj / low_adj` and
`close_adj / open_adj` are the raw ratios; across two bars, a later action multiplies
both by the same further factor, so `open_adj / prev_close_adj` does not move, and an
action between the two is in the ratio of their factors (the overnight return is
total). A model that needs a price level (a price threshold, a dollar range) must not
take it from this read.

```bash
duk panel bars -s 2024-01-01 -e 2024-12-31 --security-ids 2,5 -o panels/
```

```python
import numpy as np
from duk.datasource import panels

table, lineage = panels.panel_bars(dsn=dsn, start_date="2024-01-01",
                                   end_date="2024-12-31")
bars = table.to_pandas()
ranged = bars[~bars.ohlc_degenerate]
parkinson = np.log(ranged.high_adj / ranged.low_adj) ** 2 / (4 * np.log(2))
overnight = np.log(bars.open_adj / bars.prev_close_adj)   # NaN for a first bar
```

The lineage block names `mart.fn_bars_panel`, the two price views,
`ref.trading_calendar` and `mart.v_panel_input_state`; its sources are the bars'
highest ingestion run and latest load with their count, and the state of
`core.adjustment_factor` and `core.corporate_action`. Over the HTTP API it is refused
past 250,000 rows, estimated as for `prices` (6,000 securities when none are named);
it is not an MCP tool, like the other panel reads.

### `calendar` and `treasury-rates` — the calendar and the curve, with a lineage block

The rows of `calendar_days` (`duk tc`) and `treasury_rates` (`duk yc -S db`) as
panels, each with the lineage block a run manifest records (fafnir#396, for norn's
manifests: [forecast-manifest.schema.json](schemas/forecast-manifest.schema.json)'s
`lineage_block`, the same shape as the factor manifest's). `calendar_days` and
`treasury_rates` keep their shape: these are reads beside them, not changes to them.

**`calendar`** has the columns `date`, `is_open` and `session_note`, for
`--exchange` (default NYSE) between the two dates. A day with no row inside the
calendar's span is a closed day; outside it, unknown. `ref.trading_calendar` is
seeded and corrected by migrations, never by an ingestion run, so its source has no
run and no load time: `max_ingestion_run_id` and `latest_loaded_at` are null. Its
state is stated instead, for the whole venue, not the range read: `rows`,
`open_days`, `closed_days`, `first_date`, `last_date` and `content_sha256`, a
SHA-256 over every row in date order as `date|is_open|session_note` lines. Two reads
with the same digest read the same calendar; a closure added anywhere moves it.

**`treasury-rates`** has the columns `date` (the observation date), `tenor`,
`tenor_months`, `series_code`, `value` (percent per annum, float64), `vintage_date`
and `vintage_source`. With `as_of` (`--as-of`) it reads the curve as it was known
then (`mart.fn_treasury_rate_as_of`): no vintage after `as_of` is returned. Without
it, the latest vintage of everything (`mart.v_treasury_rate`), which a point-in-time
reader must not use; the block's first relation says which was read, and its `args`
carry `as_of`. `extras["tenors"]` is what the warehouse holds per tenor
(`observations`, counting every vintage, `first_obs_date`, `last_obs_date`). The
sources are the stored observations' state, as the `rates` panel reports it.

```python
from duk.datasource import panels

table, lineage = panels.panel_treasury_rates(dsn=dsn, start_date="2024-11-25",
                                             end_date="2024-12-31", as_of="2024-12-31")
calendar, lineage = panels.panel_calendar(dsn=dsn, start_date="2024-01-01",
                                          end_date="2024-12-31")
lineage["sources"][0]["content_sha256"]
```

### `dq-flags` — data-quality flags on bars

What norn's input rule reads ([ADR 0042](adr/0042-forecast-data-quality.md) §1,
fafnir#395, migration 0066, `mart.fn_dq_flags_panel`): a forecast whose origin or fit
window holds a bar with an error-level flag **open at the origin** is marked
`input_dq`, and its lineage lists the flags. One row per flag:

| Column | What |
|---|---|
| `flag_id` | `ops.data_quality_flag`'s id |
| `security_id`, `trade_date` | the bar the flag names |
| `check_name`, `severity` | which check, and `info`, `warn` or `error` |
| `detected_at`, `resolved_at` | UTC; `resolved_at` is None while the flag is open |

**Resolved flags are returned.** A reader at origin `t` takes the flags open then,
with no look-ahead: `detected_at <= t` and (`resolved_at` is None or `> t`). A flag
resolved after `t` was open at `t`; one detected after `t` was not yet known. A
backfill sees today's queue: flags from before the DQ checks existed cannot be
reconstructed (ADR 0042 §1).

**On a bar** means about `core.daily_price`, naming a security, with a key that names
a date: `gap`, `outlier`, the `price_*` quarantines and `dorq_*`. `stale`,
`sparse_coverage`, the vendor checks and cohort rows (no security) are not on a bar
and are not read. A `price_*` flag repeats once per re-detection, so one bar can carry
several rows of one check, each its own `flag_id`. `min_severity` keeps that severity
and above (default `error`). No `detail`, key or closure note is returned: the read
goes through `mart.v_dq_flag_bar`, which carries none of them.

```bash
duk panel dq-flags -s 2024-01-01 -e 2024-12-31 -o panels/
duk panel dq-flags -s 2024-01-01 -e 2024-12-31 --min-severity warn --security-ids 2,5 --json
```

```python
import pandas as pd
from duk.datasource import panels

table, lineage = panels.panel_dq_flags(dsn=dsn, start_date="2024-01-01",
                                       end_date="2024-12-31")
flags = table.to_pandas()
t = pd.Timestamp("2024-06-28 21:00", tz="UTC")
open_at_t = flags[(flags.detected_at <= t)
                  & (flags.resolved_at.isna() | (flags.resolved_at > t))]
```

The lineage block names `mart.fn_dq_flags_panel` and `mart.v_dq_flag_bar`; its source
is the queue as the answer saw it: the rows returned, the highest `flag_id` among them
(`max_flag_id`) and the latest detection or resolution among them
(`latest_loaded_at`). Over the HTTP API an answer over 250,000 rows is refused; it is
not an MCP tool.

## `factor` — the factor API

What `fafnir factor load` stored from `fu`'s runs (roadmap milestone M7; ADRs
[0024](adr/0024-factor-storage-postgres-and-parquet.md) and
[0026](adr/0026-factor-outputs-load-from-run-artifacts.md)): the registry, the
security-level panels from the factor store, and the small results from the
`factor` schema's `mart` views. fafnir 3.21.0, migration 0055.

| Command | Library read | Returns |
|---|---|---|
| `duk factor models` | `factor_models(model=None)` | one row per model version and factor, in position order: status, configuration hash, role, first fully observed date |
| `duk factor exposures SYMBOL… -s -e` / `--date D` | `factor_exposures(security_ids, start_date, end_date \| date, raw=False)` | per security and session: each style's final exposure, its transformed exposure, whether it was imputed; `in_estu`, `covered`, industry; `--raw` the descriptors |
| `duk factor returns [--factor F] -s -e` | `factor_returns(start_date, end_date, factors=None, cumulative=False)` | factor returns with standard errors and t-statistics; `--cumulative` adds the compounded return |
| `duk factor specific SYMBOL… [--symbols-file F] -s -e [--delisted-only]` | `factor_specific(security_ids, start_date, end_date, delisted_only=False)` | specific returns, specific risk (daily) and whether it is structural; `--delisted-only` the imputed delisting returns alone |
| `duk factor covariance --date D` | `factor_covariance(date, correlation=False)` | the matrix in force on `D`, labelled; `--correlation` |
| `duk factor indices [--factor F] -s -e` | `factor_indices(start_date, end_date, factors=None)` | pure-factor index levels and returns |
| `duk factor runs [--since D]` | `factor_runs(model=None, since=None)` | each run's type, dates, status, fu version, commit and configuration hash |
| `duk factor diagnostics --date D` / `--run R` | `factor_diagnostics(date \| run_id, breached_only=False)` | stored diagnostics and their breaches |

```bash
duk factor models
duk factor exposures --date 2026-11-30 -o exposures.csv     # the cross-section
duk factor exposures AAPL MSFT -s 2026-11-02 -e 2026-11-30 --json
duk factor exposures sid:2 --date 2026-11-30 --raw           # raw descriptors
duk factor returns --factor momentum,value -s 2026-01-02 -e 2026-11-30 --cumulative
duk factor specific AAPL -s 2026-11-02 -e 2026-11-30
duk factor specific --symbols-file ids.txt -s 2026-11-02 -e 2026-11-30 --json  # a portfolio
duk factor covariance --date 2026-11-30 --correlation
duk factor indices --factor momentum -s 2026-01-02 -e 2026-11-30 --csv
duk factor runs --since 2026-11-01
duk factor diagnostics --date 2026-11-30 --breached
duk factor returns --model us_equity_v1@1 -s 2026-11-02 -e 2026-11-30
```

**Which model.** `--model NAME@VERSION` names one version. `--model NAME` is that
model's production version; with no `--model`, the production version of the one
model that has one. A name or version that is not registered is refused with the
nearest names (*unknown version us_equity_v1@2 (nearest: us_equity_v1@1)*), and a
read of a version that is not production says so in its first note.

**The provenance block.** Every read answers with one beside its rows: the model
version (name, version, status, `config_hash`), whether it is the production
version, the dates read (`start_date`/`end_date`, or `as_of` for the covariance),
the run ids the rows came from, `notes`, and a line saying the numbers are
estimates. `--json` prints one object, `{"provenance": …, "rows": […]}`. CSV prints
the rows on stdout and the provenance on stderr as `#` lines; `-o FILE.csv` writes
`FILE.provenance.json` beside the file. A table is headed by it.

**`specific`'s block is also a lineage block** (fafnir#396), so a run manifest can
record it as it does a panel read's: `relations` names the views read, and
`sources` has one entry per fu run the rows came from: relation `factor.run`, its
`run_id`, `latest_loaded_at` (its load), `fu_version`, `config_hash` and `files`,
the store files opened with their registered SHA-256. `max_ingestion_run_id` is
null, because a factor load records the fu run, not an ingestion run. `fu_run_id`
names the run when the rows came from exactly one; with more, `run_ids` lists them
and `fu_run_id` is absent. With `delisted_only` (`--delisted-only`) only the rows
whose `return_imputed` is true are kept, and the block names only their runs.

**What the notes say.** A factor whose first fully observed date is after the start
of the range is named (*growth: first fully observed on 2001-03-30; on earlier dates
its exposures are partly imputed*); factors whose date is not measured yet are listed
together. A covariance asked for on a day with none is the latest before it, and the
note says which day.

**Three rules the reads keep:**

- **Only current runs.** For each session the run `mart.v_factor_current_run` names
  is the only one read, so a run superseded by a backfill of its dates never reaches
  a reader, even where its file is still registered for other dates.
- **The transformed exposure by the declared rule.** The model's
  `config.artifact.transformed_rule` says, per style, whether the transformed
  exposure is stored in its own column, equal to the final exposure, or recovered as
  final x `restandardize_scale` + `restandardize_shift` from that run's diagnostics
  for the date. An imputed value has none (null). A model that declares no rule (none
  can load runs since contract version 1 was retired) has only its stored styles
  served; the rest are null, and a note says why. The rule is never guessed from the
  files.
- **Missing is null.** fu writes a missing float as NaN; the reads serve null.

**No `--exact`.** Every number is a floating-point estimate of a statistical model;
there is no exact decimal form to print. The help of every command says so.

**Where it runs.** The small results come from `mart`. The security-level reads
(`exposures`, `specific`) open the factor store on the host that serves the read: the
directory named by `FAFNIR_FACTOR_STORE`, else `[factor] store_dir` of that process's
`~/.fafnirrc`. Over the HTTP API that is the API service's environment, never a
client's argument, and a request estimated at more than 250,000 rows is refused as
the bulk reads' are. The MCP read profile has `factor_models`, `factor_exposures`,
`factor_returns` and `factor_covariance` ([agent.md](agent.md)).

## `forecast` — the forecast API

What `fafnir forecast load` stored from norn's runs (VM-A9; ADRs
[0040](adr/0040-forecast-point-in-time-rules.md) and
[0044](adr/0044-duk-forecast-reads.md)). fafnir 3.65.0 serves the registry, the
runs, accuracy and diagnostics; 3.66.0 the realized set, security volatility and VaR
from the forecast store, their horizons derived on read by
`duk.datasource.forecast_horizons` (3.64.0); 3.71.0 the CMAs and the asset-class
covariance; 3.72.0 a pinned `--run` and the long-horizon volatility of aggregates and
asset classes; 3.84.0 the expected security returns.

| Command | Library read | Returns |
|---|---|---|
| `duk forecast models [--status S]` | `forecast_models(model=None, status=None)` | one row per model version and series, in position order: status, `config_hash`, the configuration as published, method, role |
| `duk forecast series [--status S] [--target T]` | `forecast_series(model=None, status=None, target=None)` | series definitions: target, level, method, unit, horizons, cadence, benchmark, lifecycle status; with `--model`, that version's series and their roles |
| `duk forecast runs [--since D]` | `forecast_runs(model=None, since=None)` | each run's type, origins, claimed and decided provenance, norn version and commit, `arch` version, configuration hash, row counts, status |
| `duk forecast realized [SYMBOL…]` | `forecast_realized(security_ids, date \| start_date/end_date, series, targets, horizon, as_of, provenance, simple, annualize, run_id)` | the realized set, outside any model version: one column per realized series (trailing log returns, variances per session; units in the provenance block), `flags`, `run_id`, `provenance`; `--targets`: per horizon, `matured_on`, `realized_log_return`, `realized_variance`, `pending`, `pending_reason`, `delisting_return_source` |
| `duk forecast vol [SYMBOL…]` | `forecast_vol(model, security_ids, date \| start_date/end_date, horizon, as_of, provenance, level, entities, run_id)` | per security, origin and horizon (default 1, 21, 63, 252): `variance` (cumulative over the horizon), `volatility`, `volatility_ann`, `source` (`stored`\|`derived`), `blend_weight`, `refit_date`, `training_end`, `flags`, `fallback_reason`; with `--aggregate`, `--class` or `--level`, per aggregate or class: `level`, `entity_code` and the stored month-end horizons (756, 1260, 2520) with `long_run_variance` |
| `duk forecast var [SYMBOL…]` | `forecast_var(model, security_ids, date \| start_date/end_date, horizon, confidence, as_of, provenance, run_id)` | per security, origin, horizon (1, 10) and confidence (0.95, 0.99): `var`, `es`, `distribution`, `approximation` |
| `duk forecast returns [SYMBOL…]` | `forecast_returns(model, security_ids, date \| start_date/end_date, horizon, as_of, provenance, run_id)` | per security, month-end origin and horizon (21, 63, 126, 252): `exp_log_return`, `exp_return_ann`, `pred_sd`, `beta`, `rf_component`, `erp`, `flags` |
| `duk forecast accuracy` | `forecast_accuracy(model, series, horizon, level, entity, slice, start_date, end_date, as_of, provenance)` | accuracy aggregates per series, horizon, level, entity, slice, origin month, measure and provenance, with `n`, `n_pending`, `n_refused`, `n_flagged_input`, `complete_through` |
| `duk forecast diagnostics` | `forecast_diagnostics(model, date \| start_date/end_date, scope, breached_only, run_id)` | fit, evaluation and output diagnostics of the promoted runs (or one run), with thresholds and breaches |
| `duk forecast cma [--class C…]` | `forecast_cma(model, date \| start_date/end_date, horizon, classes, as_of, provenance, run_id)` | per asset class, month-end origin and horizon (3y, 5y, 10y): `exp_return_geo`, `exp_return_arith`, `volatility`, `outcome_p05` … `outcome_p95`, equity's `assumption_low` and `assumption_high`, `inflation_assumption`, `real_growth_assumption`, `gap_note`, `assumptions` (JSON) |
| `duk forecast covariance` | `forecast_covariance(model, date, as_of, provenance, correlation, annualize, run_id)` | the matrix at one month-end: a row per class, a column per class, in its order; `n_months`, `psd_min_eig`, `shrinkage` in the provenance block |

```bash
duk forecast models
duk forecast series --model us_vol_v1@1
duk forecast runs --model us_vol_v1 --since 2026-12-01
duk forecast realized AAPL --date 2026-11-30 --series sec_rv_cc_21,sec_ret_total_12m
duk forecast realized AAPL --date 2026-08-31 --targets --horizon 21
duk forecast vol AAPL MSFT --as-of 2026-11-30 --horizon 21 --csv
duk forecast vol AAPL --date 2026-11-30 --horizon 252 --annualize --table
duk forecast var AAPL --date 2026-11-30 --model us_vol_v1:gjr_skewt
duk forecast returns AAPL --date 2026-11-30 --model us_ret_v1:shrunk_mean --table
duk forecast accuracy --model us_vol_v1 --horizon 21 --level security
duk forecast accuracy --model us_vol_v1:ewma -s 2025-01 -e 2025-12 --provenance live --csv
duk forecast diagnostics --model us_vol_v1 --breached
duk forecast cma --model us_cma_v1:building_block --class us_equity --horizon 10y
duk forecast covariance --model us_cma_v1 --as-of 2026-06-30 --correlation --table
duk forecast vol --model us_cma_v1 --class us_equity --horizon 2520 --annualize
duk forecast vol AAPL --date 2026-11-30 --run RUN_ID
```

**CMAs and the covariance** are a `cma` model version's (`--model us_cma_v1`); a
volatility model is refused. The CMA figures are annual and decimal. Each row states
the inflation and real-growth assumptions it rests on (fixed in the model
configuration until Phase C), and the outcome quantiles describe randomness if the
CMA were exactly right. Equity's assumption band is the range of its geometric return
as those assumptions move and the valuation term runs from none to full. The two kinds
of band are never merged.

The method rule applies class by class:
- a named method serves its series;
- otherwise each class is served by its one `active` challenger. A class without one,
  or an origin where its forecast was refused, has no row and is named in the notes.
  The benchmark is the trailing history, a past average, so it is never put in a
  missing forecast's place: read it by name (`--model us_cma_v1:trailing`);
- a version with no `active` challenger at all, such as a draft, serves the benchmark,
  and a note says so. norn publishes a CMA version only on the owner's review, which
  makes one challenger of each class `active` (norn ADR 0008);
- two active challengers for one class are refused.

The reverse-optimization cross-check is not served as a CMA. A class with no figure at
an origin is named in the notes, never shown as a zero. The covariance is of monthly
log returns. `--annualize` multiplies it by 12, `--correlation` gives the correlations,
and the two are not taken together. `:lw`, the Ledoit–Wolf benchmark, or `:ewma` picks
the method.

**Aggregates and asset classes.** `vol --aggregate CODE…`, `--class CODE…`, or
`--level aggregate|asset_class` for all of them, read a cma version's stored long
horizons (`--model us_cma_v1`): 756, 1,260 and 2,520 sessions at month-end origins,
cumulative over the horizon like a security's, blended toward `long_run_variance`
with `blend_weight`. The method rule applies class by class, as for `cma` (the
GJR-skew-t long horizon for the classes with daily proxies, the monthly sample for
the Treasuries and cash). A volatility model is refused at these levels: the
aggregates' daily volatility waits on a run that writes `aggregate_state`.

**A pinned run** (ADR 0044 §2). `--run RUN_ID` reads that run's own rows, not the
designated ones, so a read can be reproduced exactly after a later backfill is
designated over it (`duk forecast runs` lists the run ids). Without `--date` or
`-s/-e`, the run's latest origin (on or before `--as-of`). The run must be the
model version's (`realized` takes a realized-set run, or a score run's with
`--targets`), and `--provenance` must not exclude it. Its files are opened through
`mart.v_forecast_run_partition`, current or not, while they are in the store; once
`fafnir forecast verify --prune-superseded` has removed one, the read refuses with
the date. The small tables (`cma`, `covariance`, class and aggregate `vol`) hold the
designated run's rows only, so there a pinned run is read at the origins it is still
designated for, and refused elsewhere (a research run never is).

**Which model and method.** `--model NAME[@VERSION][:METHOD]`. Without a version,
the production version; with no `--model`, the production version of the one model
that has one. A value read without a method serves the version's one `active`
challenger for the target and level; where there is none, the benchmark, and a note
says so; where there are several, the read is refused and names them. A draft's
`candidate` series is served only when its method is named. `accuracy` and
`diagnostics` read every series of the version, or the named method's.

**As of and provenance** (ADR 0040 §5–§6). `--as-of D` keeps nothing whose content
depends on a session after D: for accuracy, the rows with `complete_through ≤ D`.
As of is on the origin axis: it is what a forecaster could have known at the close
of D, not what fafnir held on D, and a backfilled origin can change when a later
backfill is designated. `--provenance live|backfilled|any` (default `any`);
provenance is always a column, and live and backfilled accuracy are always
separate rows, never pooled.

**Which origins** (ADR 0040 §4). A value read serves each origin's designated run
(`mart.v_forecast_designated_run`): the latest-promoted live run where there is one,
else the current backfill. `--date D` is one origin (the cross-section; SYMBOLs
narrow it), `-s/-e` the origins in range (name SYMBOLs), neither the latest origin.
With `--as-of D`: neither is the latest origin on or before D, a range is cut at D,
and a `--date` after D is refused. Realized targets are the latest-loaded row per
security, origin and horizon (a rescoring after fu's delisting return replaces a
pending one); `--as-of` keeps those matured on or before D, pending ones as pending.

**Horizons.** `vol`'s variance is of the daily log total return, cumulative over
sessions t+1 … t+h; `volatility_ann` is √(252/h · variance). `source` is `stored`
for what norn stored (the next session's variance; HAR's 1, 5 and 21 sessions, and
its 63, 126 and 252 at month-end origins only) and `derived` for the rest, computed
on read from the row's own fit, the refit its state row names, never one ending
after the origin. Above 63 sessions the GARCH family is capped and blended toward
the fit's V̄ (norn methodology §6.6), with `blend_weight`. EWMA is h·σ², and so is a
fallback row with no fit (`fallback_reason`, norn ADR 0005). A horizon the series
does not serve is refused with the ones it does; a default one it cannot serve at
the origins read is dropped, with a note.

**VaR and ES** are losses, positive, in decimal log returns about the risk-free log
return over the horizon: −(F + q√V(h)) and e√V(h) − F. q and e are the fit's
standardized constants (`distribution` `student_t` or `skew_t`); EWMA and every
fallback row use the Normal's. F is the DTB3 rate in force at the origin
(`mart.fn_risk_free`) held flat over the calendar days to session t + h (norn
methodology §7.1); an origin with no rate published has no VaR (a note counts
them). Ten sessions scale the one-session distribution by √V(10): an approximation,
`approximation = true` and said in the notes. HAR serves no VaR.

**Expected returns** are a `return` model version's (`--model us_ret_v1`), at month-end
origins. `exp_log_return` is the expected log total return, cumulative over sessions t+1
… t+h, and `pred_sd` the standard deviation of that log return, from the GARCH-t
variance of `us_vol_v1`. `exp_return_ann` is the expected **simple** return at an annual
rate, exp((`exp_log_return` + `pred_sd`²/2) · 252/h) − 1: the arithmetic mean a
mean-variance optimizer takes, not the median path. `rf_component` is the risk-free log
return over the horizon, and the CAPM-implied return has its `beta` and `erp`, the
market's expected simple return less cash's over the horizon; both are null for the
shrunk mean. `us_ret_v1` holds two benchmarks and no challenger, so a read names one:
`:shrunk_mean` or `:capm`. A security norn refused (under a year of history, a fund or a
secondary class for the shrunk mean, no variance, no premium at the month-end) has no
row, and a note names the first of those asked for. `pred_sd` leaves out the uncertainty
of the estimated mean and β (norn methodology §7.5), said in a note.

**The store.** `realized`, `vol`, `var` and `returns` open the forecast store's Parquet files on
the host that serves them: `FAFNIR_FORECAST_STORE`, else `[forecast] store_dir`.
Only files `mart.v_forecast_partition` registers are opened (with `--run`, that
run's in `mart.v_forecast_run_partition` too), and the provenance block lists each
with its sha256 (`files`).

**The lineage columns.** Every forecast row ends with `run_id`, `model_name`,
`model_version`, `config_hash`, `method` and `provenance`, and a value row with
`input_dq`; the realized set's rows carry `run_id` and `provenance` (they belong to
no model version). The provenance block is `duk factor`'s: the model version (with
the method named), the runs, the rules applied (`as_of`, `provenance_rule`), the
origins read, the units and notes (the benchmark served, blended horizons,
fallbacks, pending targets, approximations, a version that is not production).

**Refusals, never an empty table** (ADR 0044 §6). A read with nothing to return
exits 1 and says why: an unknown model, version, method or series with the nearest
names, no production version yet, an as-of date before the first origin or complete
row, `--provenance live` before the first live night, a horizon not served, a
refit dated after its origin. Over the HTTP API a value read is refused before
anything is read when securities (6,000 when none are named) × origins × horizons
exceeds 250,000 rows (ADR 0044 §5): read it over a database connection. The MCP
read profile has `forecast_models`, `forecast_series`, `forecast_runs`,
`forecast_realized`, `forecast_vol`, `forecast_var`, `forecast_returns` (at most 5,000 rows each),
`forecast_accuracy` (at most 5,000, with `truncated` set when it cut),
`forecast_diagnostics`, `forecast_cma` and `forecast_covariance`
([agent.md](agent.md)); the HTTP API serves the same reads.

### Worked examples

Seven reads a backtest, a report or `po` makes (ADR 0044 §7). CI runs every command
and every Python block below against the forecast fixtures
(`test/duk/test_forecast_worked_examples.py`), with the fixture's names for the
models and tickers; a command marked `# exits 1` is a refusal the example shows.

**1. A backtest reading as of each date.** For each month-end D, the 21-session
volatility known at the close of D, with nothing from after it. `as_of` serves each
key's latest origin on or before D, so calendar month-ends do. Keep the
`provenance` column: a backtest reports its backfilled and live origins apart.

```python
import os

import pandas as pd

from duk.datasource import db, forecasts

DSN = os.environ["FAFNIR_DSN"]  # or an ApiAddress, over the HTTP API
ids = db.resolve_symbols(dsn=DSN, symbols=["AAPL", "MSFT"])
frames = []
for d in pd.date_range("2024-02-29", "2024-12-31", freq=pd.offsets.MonthEnd()):
    panel = forecasts.forecast_vol(
        dsn=DSN,
        model="us_vol_v1",
        security_ids=list(ids.values()),
        as_of=d.date(),
        horizon=[21],
    )
    frames.append(panel.table.to_pandas())
vol = pd.concat(frames)
by_provenance = vol.groupby("provenance")["volatility_ann"].describe()
```

The command-line form, one date at a time:

```bash
duk forecast vol AAPL MSFT --model us_vol_v1 --as-of 2024-08-30 --horizon 21 --csv
```

**2. The same, live only.** `--provenance live` keeps the origins made on their own
night: the strict reading, with no backfilled row. Before the first production night
there is none, and the read is refused, never empty.

```bash
duk forecast vol AAPL MSFT --model us_vol_v1 --as-of 2024-08-30 --horizon 21 --provenance live  # exits 1
```

**3. A pinned run.** A later backfill can change which backfilled row is designated
for an origin, so an as-of read of a backfilled origin is not stable. To reproduce a
read exactly, name its run: `duk forecast runs` lists them, and the provenance block
of every read names the runs its rows came from (`run_ids`).

```bash
duk forecast runs --model us_vol_v1 --since 2024-01-01
duk forecast vol AAPL MSFT --model us_vol_v1 --as-of 2024-08-30 --horizon 21 --run RUN_ID --csv
```

**4. A 252-session volatility and its blend.** Above 63 sessions the GARCH family is
capped and blended toward the fit's V̄: `source` is `derived`, `blend_weight` is
the weight on V̄ at the horizon's last session, and a note says the horizon is
blended.

```bash
duk forecast vol AAPL --model us_vol_v1:gjr_skewt --date 2024-08-30 --horizon 252 --annualize --table
```

**5. An accuracy read.** Live and backfilled are separate rows, never pooled, and
every value comes with `n`, `n_pending` and `n_refused`.

```bash
duk forecast accuracy --model us_vol_v1 --horizon 21 --level security
```

**6. Feeding `po` supplied μ and σ.** At a month-end, μ is `exp_return_ann` and σ is
`volatility_ann` from the two 252-session reads below. Joined on `security_id`, they make
the "supplied" format of portable's ADR 0063. μ is the expected simple return at an
annual rate; σ is the annual standard deviation of the log return. A security in one
file only has no value in the other: drop it, never fill it. No security covariance comes from
here: that is fu's (`duk factor covariance`).

```bash
duk forecast returns --model us_ret_v1:capm --date 2024-08-30 --horizon 252 --json -o mu.json
duk forecast vol --model us_vol_v1 --date 2024-08-30 --horizon 252 --annualize --json -o sigma.json
```

**7. A CMA table.** The ten-year CMAs at a month-end, each class served by its
active method (the notes name them, and any class with no figure), then the
correlations of the Ledoit–Wolf covariance and the long-horizon volatility of US
equity. Every row states the inflation and real-growth assumptions it rests on.

```bash
duk forecast cma --model us_cma_v1 --date 2025-01-31 --horizon 10y --table
duk forecast covariance --model us_cma_v1:lw --date 2025-01-31 --correlation --table
duk forecast vol --model us_cma_v1 --class us_equity --date 2025-01-31 --horizon 2520 --annualize
```

## `macro` — economic indicators

The indicator reads of migration 0058 (EI-4) on the command line (EI-6, fafnir
3.31.0, migration 0061; ADRs
[0032](adr/0032-indicator-vintages-and-availability.md),
[0033](adr/0033-indicator-panels-transforms-and-composites.md) and
[0034](adr/0034-indicator-sources-precedence-and-licensing.md)). How to read them,
with worked examples, is [indicators.md](indicators.md).

| Command | Library read | Returns |
|---|---|---|
| `duk macro series [CODE…]` | `indicator_series(codes=None)` | the registry: title, units, frequency, source, panel and state now, coverage, licence and how it is served; with a CODE (or `--json`) every classification record, with its evidence, and every lifecycle record |
| `duk macro panel NAME` | `panel_indicators(panel=NAME, …)` | a panel's members (`leading`, `coincident`, `lagging`, `none`; `--codes` adds series) as of a date or latest |
| `duk macro obs CODE` | `panel_indicators(codes=[CODE], …)` | one series, the same way |
| `duk macro vintages CODE… -s -e` | `panel_indicator_vintages(codes, …)` | every vintage of the observations: the revision history |
| `duk macro calendar -s -e [--codes C]` | `indicator_calendar(start_date, end_date, codes=None)` | release dates in the range, each with its release, kind and the series it publishes |
| `duk macro regime [--path realtime\|run] [--model M@V]` | `regime_probabilities(as_of\|latest, path, model=None, start_date, end_date)` | the business-cycle regime model's **filtered probability; not a forecast** (EI-14, fafnir ADR 0036): per as-of date, the probability of contraction and expansion for the last month the coincident composite had then; `run` is the last run known |

```bash
duk macro series
duk macro panel leading --as-of 2024-03-15 --grid month_end --transform yoy \
    -s 2022-01-01 -e 2024-02-29 --wide
duk macro obs UNRATE --as-of 2024-03-15 --real-time dated --json
duk macro vintages PAYEMS -s 2024-01-01 -e 2024-02-01 --latest --csv
duk macro calendar -s 2024-01-01 -e 2024-03-31 --codes PAYEMS
duk macro regime --as-of 2024-03-15 --path run --json
duk macro panel coincident --as-of 2024-06-28 --for-series returns.csv --lag 1 --csv
```

**Say when.** `--as-of DATE` reads what was known before DATE's session (`strict`
unless `--real-time dated`); `--latest` reads the revised history. With neither,
the command reads latest and says so on stderr, and the lineage block's
`requested` is `none (latest by default)` (the library and MCP refuse instead).

**Value options.** `--grid native|session|month_end` (the last two need `-s` and
`-e`, ending on or before an as-of date), `--transform level|diff|pct|log_diff|yoy`,
`--wide` (one row per date, one column per series; the per-row flags stay in the
block), and `--for-series FILE --lag N`: for each date in the file, the values on
the NYSE session N sessions strictly before it, as known on that session, with
that `session_date` ([indicators.md](indicators.md#from-the-command-line-duk-macro)).
`duk macro panel composites` reads `EI_LEADING`, `EI_COINCIDENT` and `EI_LAGGING`,
stored by fafnir (EI-13, [indicators.md](indicators.md#composites)).

**Output.** `--json` prints `{"lineage": …, "rows": […]}` (and the series command
`classification` and `lifecycle`), every value decimal text exactly as stored,
never a float. CSV prints rows to stdout and the lineage block to stderr as `#`
lines; `-o FILE.csv` writes `FILE.lineage.json` beside it. A table rounds to four
places for display only. A series withheld under a `third_party` licence is named
on stderr in every format ([licences](indicators.md#licences-who-is-served-what)).

**Live from the vendor: `-S fred|bls|bea`.** These run the owner's `dismal` (the
`[dismal]` path above) through `fafnir.sources`' clients, with the contract
versions the loader checks, and store nothing: no warehouse connection is opened.
stderr says *live vendor data through dismal: nothing stored in fafnir, no fafnir
lineage* with dismal's version; the block has `stored: false`, `fafnir_lineage:
null` and the document's contract, version and sha256. dismal's keys are its own
(`FRED_API_KEY`, `BLS_API_KEY`, `BEA_API_KEY`).

| | `fred` | `bls` | `bea` |
|---|---|---|---|
| `series CODE` | FRED's description | ✖ | ✖ |
| `obs CODE` | every observation's current value (ALFRED's open periods) | current values, `-s`/`-e` required | current values, `-s`/`-e` and `--frequency M\|Q` required; CODE is `DATASET/TABLE/KEY` |
| `vintages CODE` | ALFRED's real-time periods, as ALFRED dates them | ✖ keeps no vintages | ✖ keeps no vintages |
| `calendar --release ID -s -e` | FRED's release calendar | ✖ | ✖ |

`--as-of`, `panel`, `--real-time`, `--grid`, `--transform`, `--wide` and
`--for-series` are the warehouse's and are refused live: fafnir's as-of rule needs
the availability dates and the calendar it stores. A vendor value is its text (`value_text`) and
the same digits as decimal text (`value`; BEA's thousands separators removed), null
for a missing marker.

**Over the HTTP API.** The five reads are served; a value read of more than 250,000
rows is refused, as the bulk reads' are. A key issued with `--third-party` is served
`third_party` series; any other is withheld them, by name. The MCP read profile has
`macro_catalogue`, `macro_panel`, `macro_series`, `macro_calendar` and
`macro_regime` ([agent.md](agent.md#economic-indicators)).

**The regime read** (`duk macro regime`) reads runs, not vintages: as of T it
serves the runs with `as_of <= T` (a run as of D read only what was available
before D, so it is known on D). There is no real-time mode. Its lineage block says
`probability: "filtered probability; not a forecast"`, the model version and hash,
and the path; nothing in it projects the fitted transition probabilities forward
([indicators.md](indicators.md#regime-probabilities)).

## `tips` — inflation-protected Treasuries

Terms, index ratios, prices and real yields of Treasury inflation-protected securities
([ADR 0046](adr/0046-tips-reference-data-and-prices.md)), for building and valuing a
ladder. The warehouse only.

```bash
duk tips list                                             # what is outstanding, by maturity
duk tips list --cusip 91282CRE3 --json
duk tips index -s 2026-12-01 -e 2026-12-31 --cusip 91282CRE3
duk tips prices                                           # the last day held, every issue
duk tips prices -s 2026-01-01 -e 2026-12-31 --cusip 91282CRE3 --csv
duk tips prices --actual-only                             # Treasury's own prices alone
```

| Noun | Rows | Options |
|---|---|---|
| `list` | an issue: coupon, dates, `ref_cpi_dated_date`, reopenings, par awarded | `--cusip`, `--include-matured`, `--as-of` |
| `index` | a day: `ref_cpi`, `published_on`, and `index_ratio` with `--cusip` | `-s`, `-e`, `--cusip`, `--as-of` |
| `prices` | an issue and a day: `price`, `price_from`, `real_yield_pct`, `index_ratio`, then `buy`, `sell`, `end_of_day`, `estimate`, `estimate_method` | `-s`, `-e`, `--cusip`, `--actual-only`, `--as-of` |

**Read `price_from` before you use a price.** `end_of_day`, `buy` and `sell` are
Treasury's own, held only for days whose file was loaded. `estimate` is **inferred** from
the Federal Reserve Board's fitted real yield curve: right for valuing a holding or
following it over time, typically within 0.2% to 0.4% and at worst a few percent. It is
not a quote to trade on. It cannot say whether an issue is rich or cheap, and a real
curve fitted to it gives back the Fed's: use `--actual-only` for either.

**Dollars.** `price` is per 100 of par, clean, before inflation adjustment. The clean price
in dollars is `price × index_ratio`. An index ratio may be below 1; at maturity Treasury
repays no less than par, a floor to apply to the principal, not to the ratio.

**Real yield** follows Treasury's auction rule (31 CFR 356, Appendix B), settling on the
price date. In an issue's last year a small error in price is a large one in yield.

**`--as-of`** reads what was known at the end of that day: an issue from its first
auction, a reference CPI from its publication, an estimate from the day it was made.

`--json` is one object, `lineage` and `rows`, with every rate and price as decimal text;
`--csv` carries the same digits. `-o FILE` writes CSV with `FILE.lineage.json` beside it,
or JSON with `--json`. The reads are `duk.datasource.db.tips_securities`, `tips_index` and
`tips_prices`, over a DSN or the [HTTP API](#without-a-tunnel-the-http-api).

## `fund` — what a fund is made of

A fund's published splits, which the operator loads by hand
([ADR 0047](adr/0047-funds-loaded-by-hand.md)). The warehouse only.

```bash
duk fund mix ZZGRX
duk fund mix ZZGRX ZZBDX --dimension sector --json
duk fund mix ZZGRX --as-of 2026-06-30                     # as published by that day
```

A row is a label of one `dimension` (`asset_class`, `region`, `country`, `sector`):
`security_id`, `symbol`, `as_of_date`, `published_on`, `source`, `label`, `label_given`
(as the source writes it) and `weight`, a **fraction** of net assets. A table shows
percent. Only the newest split of each dimension is read, so their dates may differ.

- **Shares may add up to less than 1.** The rest is not known. Nothing is scaled.
- **A sector** has the security master's name (`Financial Services`, not `Financials`), so
  it groups with stocks' sectors. A few companies are classed differently by the fund.
- **`--as-of`** leaves out a split published later, or dated later where no publication
  date was given.
- A fund with no splits is named in the lineage block's `without_mix`. A symbol fafnir
  does not know is an error.

The read is `duk.datasource.db.fund_mix`, over a DSN or the
[HTTP API](#without-a-tunnel-the-http-api). A fund's prices need nothing special: `duk ph`.

## Reading dead issuers

The warehouse keeps every security that stopped trading. Since #71 that includes
the issuers that died before fafnir first ran, minted from Sharadar
(`source = 'sharadar'`), so from 1998 it is free of survivorship bias
([ADR 0016](adr/0016-sharadar-identity-and-survivorship-floor.md)). With `-S db`:

- **A screen is actively trading only** (#79). There are thousands of dead issuers,
  and a screen that forgot the filter would return several times the market as it
  trades now. `--include-delisted` adds them back; it reads the warehouse only, and
  contradicts `--is-actively-trading`. The MCP `screen_securities` tool works the
  same way, with `include_delisted=true`. Plain `duk ls` lists actively trading
  names, as it always has.
- **One company resolves whether it lives or not.** `duk ls <ticker>` and
  `duk ph <ticker>` reach a dead issuer by the ticker it traded under, if no live
  security has since taken it; listed securities come first in a did-you-mean
  table.
- **Why it stopped** is in `mart.v_security_lifecycle`: the vendor's terminal event
  (acquired, merged away, liquidated, delisted), the acquirer, and the trading
  span ([data dictionary](data_dictionary.md)). A mart-only role reads it, through
  the MCP server's SQL tool or `psql`.

## Start-up cost

duk is a process per question, and portable asks several per ticker, so what a
process pays before it reads anything matters. pandas, numpy and the vendor HTTP
clients load when a command first uses them, not at start (`duk._deferred`,
`duk._lazy`): `duk th`, `ca`, `tc` and `ph --exact` never load them, and run in
about a third of the time they did (≈0.23s against ≈0.7s, measured on a local
warehouse). Commands that compute on a frame load pandas as before.
`test/duk/test_cli_startup.py` asserts what starting the CLI loads; a new module
on the start-up path takes pandas as `from duk._deferred import pandas as pd`,
because a plain `import pandas` loads it there and then.

`ph --exact` reads its bars as rows (`duk.datasource.db.exact_bars`), never
through a DataFrame; `price_history(exact=True)` builds its frame from the same
rows, so the two cannot drift.

## Library use

The DataFrame contracts are identical across sources, so downstream code is
source-agnostic. `duk.datasource.db`, `duk.datasource.live` (FMP) and
`duk.datasource.sharadar` expose `price_history(...)` returning the same shape (the
first two also `screen(...)`); the pure compute
modules (`duk.indicators`, `duk.return_utils`, `duk.rates_utils`, `duk.stats`)
operate on those frames unchanged.

The bulk reads (`panel_prices`, `panel_statements`, `panel_universe`,
`panel_classification`, `panel_rates`, `panel_filings`,
`panel_attribute_snapshots`, `panel_bars`) are in
[`panel`](#panel--bulk-point-in-time-reads-with-a-lineage-block).

Any of the read modules may be imported first: `from duk.datasource import panels`
(what fu's data layer does), `duk.datasource.factors` or `duk.datasource.db`. Before
3.22.2, importing `panels` first raised `ImportError` (a circular import through
`db` and `factors`), so fu could not read the warehouse with fafnir 3.21.0 to 3.22.1;
`test/duk/test_import_order.py` holds every read module to importing on its own.

`duk.datasource.db.statements()` and `.factor_row()` are the reads behind `fs` and
`fa`, returning plain dicts with the warehouse's exact decimals; the MCP tools call
them too.

`duk.datasource.db.treasury_rates()` is the read behind `yc` in db mode: the stored
curve as long rows (`date`, `tenor`, `value` as the exact decimal, `vintage_date`,
`vintage_source`), with `tenors` listing what the warehouse holds for each tenor and
`as_of=` for the curve as known on a date. `duk.datasource.db.rates(start_date=,
end_date=)` is the risk-free read for `fu` (fafnir ADR 0025): one row per NYSE session
with the 3-month bill rate published before it (`rate_pct`, `rate_obs_date`,
`vintage_date`), `rate_carried`, `days` and `rf_return`, and a `lineage` block naming
the relations read, the stored observations' highest ingestion run and latest load,
the time of the read and the fafnir that served it:

```python
from duk.datasource import db

answer = db.rates(dsn=dsn, start_date="2024-01-02", end_date="2024-12-31")
answer["rows"][5]["rf_return"]        # Decimal: the session's simple return
answer["lineage"]["sources"]          # [{"relation": ..., "max_ingestion_run_id": ...}]
```

A session with no rate published before it has `None` for the rate and the return,
never zero. Both reads are served over the HTTP API too.

`duk.datasource.db.classification()` is the industry read for `fu` (fafnir ADR 0025,
0028): each security's SIC intervals from SEC EDGAR filing headers (`security_id`,
`scheme`, `code`, `valid_from`, `valid_to`, `knowledge_source`, `source_ref`), the
whole history, or with `as_of=` the one interval in force on that date per security.
An as-of answer leaves `valid_to` out, because when an interval ends is known only
after the date. `security_ids=` narrows it; `map_version=` adds `ff49_code`,
`ff49_name` and `model_industry` from a loaded map version (None for a code the
version does not map) and is refused when the version is not loaded. A
`carried_back` interval is the stretch before a security's first matched filing,
known only from a later one: say whether you use it. The `lineage` block names the
relations read, the history's size, highest ingestion run and latest load, and the
map version's provenance and file hash:

```python
answer = db.classification(dsn=dsn, as_of="2005-06-30", map_version="ff49-v1")
answer["rows"][0]["model_industry"]   # None where the map does not cover the code
answer["lineage"]["map"]["source_sha256"]
```

It is served over the HTTP API too. Its table form, for the bulk reads, is
`panel_classification` ([below](#panel--bulk-point-in-time-reads-with-a-lineage-block)).

The company summary follows the same split. `duk.datasource.db.resolve_company()`
and `.company_summary()` do the I/O and return plain dicts; `duk.company_summary`
is pure functions over those dicts (`build_summary`, `render_text`, `render_flat`,
`render_candidates`) with no SQL and no click, so the whole report can be built and
asserted without a database. `build_summary`'s output is the `--json` contract.

## Without a tunnel: the HTTP API

Where SSH is not available (a hosted or sandboxed agent, a CI job, a machine with
no account on the host), `duk` reads the warehouse over HTTPS with an API key.
The host runs `fafnir-api`
([install_hetzner.md §14](install_hetzner.md#14-the-http-api-optional));
[ADR 0021](adr/0021-http-api-and-api-keys.md) is the design.

```toml
# ~/.dukrc   (chmod 600 -- the key is a secret)
[api]
fafnir_url = "https://fafnir.example.com"
fafnir_key = "ffn_3f9c0a1b22d4_..."
```

or, with nothing on disk:

```bash
export FAFNIR_API_URL=https://fafnir.example.com
export FAFNIR_API_KEY=ffn_3f9c0a1b22d4_...
duk ph AAPL --adj -n 5
```

A starting file is [`etc/api/dukrc.example`](../etc/api/dukrc.example). The key is
issued on the host (`fafnir api key create <name>`,
[operations.md](operations.md#api-keys)) and shown once.

**Nothing about the commands changes.** `-S db` is still the warehouse; every
command, flag and identifier form in this document works, and prints what it
prints over a DSN, `--exact` decimals included. The host runs the same read
`duk` would have run locally and sends back its result with types intact, so the
two cannot disagree; the test suite runs each read and a set of commands both
ways and compares them. `-S fmp` and `-S sharadar` are unaffected: they never
touched the warehouse.

**Which one is used** when both are configured: the environment beats the file,
and at each level a DSN beats an API address.

| Order | Setting | Reaches the warehouse by |
|---|---|---|
| 1 | `FAFNIR_DSN` | database connection |
| 2 | `FAFNIR_API_URL` | HTTP API |
| 3 | `[database].dsn` | database connection |
| 4 | `[api].fafnir_url` | HTTP API |

So `FAFNIR_API_URL=... duk ...` reads through the API on a machine whose file
names a DSN, and a file with both reads through the DSN.

**What to expect that differs:**

- A read is one HTTPS request, a few tens of milliseconds over a database
  connection on the same machine. A command makes one to four.
- No `psycopg` is needed on the reader, and no tunnel service.
- `duk` will not send the key over plain `http://` except to a loopback address,
  and never puts it in a URL.
- The key is all-or-nothing over what `duk -S db` reads, as a role that can write
  nothing. There is no per-key scope.
- If the host's fafnir is older than this `duk`, a command it does not have yet
  says so: *the host's fafnir is older than this duk*.
- The MCP server (`fafnir-mcp`) still needs a DSN; it does not read through the
  API.

The failures, each one line:

| `duk` says | Meaning |
|---|---|
| *no fafnir API key configured* | An address is set and no key: `FAFNIR_API_KEY` or `[api].fafnir_key` |
| *refused the key: unknown key* / *was revoked* / *has expired* | Ask for a new one |
| *cannot reach the fafnir API at …* | Name, network or firewall; `curl https://…/v1/health` |
| *is rate-limiting this key; retry in Ns* | Over the per-key rate (600 a minute by default) |
| *HTTP 504 … time limit* | The read ran past the API role's statement timeout |

**Without `duk`.** The API is `duk`'s own and its JSON is typed
(`{"$dec": "189.8400"}`; `duk.datasource.wire` documents the tags), but it is
plain HTTPS:

```bash
curl -s https://fafnir.example.com/v1/reads -H "Authorization: Bearer $FAFNIR_API_KEY"
curl -s https://fafnir.example.com/v1/reads/exact_bars \
     -H "Authorization: Bearer $FAFNIR_API_KEY" -H 'Content-Type: application/json' \
     -d '{"args": {"symbol": "AAPL", "limit": 2}}'
```

## From Claude Code on a laptop

A Claude Code session on your laptop reads the warehouse the way you do: its Bash
tool runs `duk` as your OS user, with your `~/.dukrc` and your SSH tunnel. Three
things need settling first: the shape of the tunnel, the role Claude's queries run
as, and Claude Code's Bash sandbox. What follows was measured on Ubuntu 24.04
(OpenSSH 9.6p1, PostgreSQL 16, every migration applied), running `duk` directly and
inside `@anthropic-ai/sandbox-runtime` 0.0.79, the package Claude Code builds its
sandbox on. Where a line rests on Claude Code's documentation instead, it says so.

### The server: two roles and one `pg_hba` line

Add yourself as a reader with **both** of a person's roles, `rob` for you and
`rob_mcp` for your agents, as
[operations.md](operations.md#adding-a-reader-a-person-or-an-agent) describes. That
includes the `+fafnir_app` rule in `pg_hba.conf`: it is what lets the OS user `rob`
become `rob_mcp`. Without it the generic `local all all peer` line admits only a role
named exactly like the OS user, and every Claude connection fails with
`Peer authentication failed for user "rob_mcp"`.

### The tunnel: a socket, kept up by a service

Forward the server's Postgres socket to a **local socket file**, not a local port,
and run it as a service outside Claude:

```
# ~/.ssh/config                      (once: mkdir -m 700 ~/.fafnir)
Host fafnir-tunnel
    HostName <SERVER_IP>
    User rob
    IdentityFile ~/.ssh/id_ed25519_fafnir
    IdentitiesOnly yes
    LocalForward %d/.fafnir/.s.PGSQL.15432 /var/run/postgresql/.s.PGSQL.5432
    StreamLocalBindUnlink yes
    ExitOnForwardFailure yes
    ServerAliveInterval 15
    ServerAliveCountMax 3
    ControlMaster no
    BatchMode yes
```

```ini
# ~/.config/systemd/user/fafnir-tunnel.service     (Linux)
[Unit]
Description=SSH tunnel to the fafnir warehouse
After=network-online.target

[Service]
ExecStart=/usr/bin/ssh -N fafnir-tunnel
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

`systemctl --user enable --now fafnir-tunnel`. On macOS, run the same
`/usr/bin/ssh -N fafnir-tunnel` as a launchd agent in `~/Library/LaunchAgents` with
`RunAtLoad` and `KeepAlive`.

- **A socket, not `127.0.0.1:15432`.** On Linux a sandboxed command's `localhost` is
  its own, so a port forward cannot be reached from inside the sandbox under any
  setting, while a socket can be let through. A port forward also authenticates
  *anyone* on the laptop who can reach it as you: a second local user connected
  through one as `rob`. The socket is created mode `0600`, OpenSSH's default
  `StreamLocalBindMask`, and the same user got `Permission denied`.
- **A supervised `ssh -N`, not `ssh -fN` with `ControlPersist`.** ADR 0008's
  `ControlPersist 30m` closes the tunnel 30 minutes after its last forwarded
  connection, and `duk` holds one only while a command runs, so the tunnel is gone
  half an hour after the last query. Here a dead link makes ssh exit and the service
  restarts it: the tunnel was back seconds after the server dropped the session,
  the restart delay plus one SSH handshake.
- **Outside Claude.** Plain `ssh` cannot connect from inside the sandbox, and
  Claude has no need to hold the tunnel. `BatchMode yes` makes ssh fail rather than
  prompt, so the key comes from your ssh-agent. Give it a passphrase: commands
  Claude runs can read `~/.ssh`.

Your own `~/.dukrc` then names the socket's **directory**, as an absolute path
(libpq does not expand `~`, and appends `.s.PGSQL.<port>` itself):

```toml
[database]
dsn = "host=/home/rob/.fafnir port=15432 dbname=fafnir user=rob application_name=duk"
```

### Claude Code settings

Merge
[`etc/agent/claude-code-laptop.settings.json.example`](../etc/agent/claude-code-laptop.settings.json.example)
into `~/.claude/settings.json`:

```json
{
  "env": {
    "FAFNIR_DSN": "host=/home/rob/.fafnir port=15432 dbname=fafnir user=rob_mcp application_name=duk-claude"
  },
  "permissions": { "allow": ["Bash(duk *)"] },
  "sandbox": { "excludedCommands": ["duk *"] }
}
```

- **`env.FAFNIR_DSN`** runs Claude's `duk` as `rob_mcp`. Its queries are then told
  apart from yours in `pg_stat_activity` and the server log, get the agent budget
  (20 s statement timeout, 4 connections), and `ALTER ROLE rob_mcp NOLOGIN` stops
  them while you keep working. The variable wins over `~/.dukrc`. This is
  attribution, not enforcement: your OS account maps to both roles, and both read
  `mart` and `ref` only, read-only, so nothing Claude can reach changes.
- **`permissions.allow`** spares a prompt on every `duk` call.
- **`sandbox.excludedCommands`** is for when the sandbox is on (below), and inert
  while it is off.

User-level, not a project's `.claude/settings.json`: the DSN names you, and where an
administrator makes the sandbox admin-required, Claude Code ignores
`excludedCommands` entries in a project's `.claude/` files.

### The Bash sandbox

Claude Code's Bash sandbox is **off by default**, and then nothing more is needed.
Turned on (`/sandbox`, or `sandbox.enabled`), it stops a sandboxed `duk` reaching
the tunnel's socket:

| Sandbox setting | Linux (measured) | macOS (Claude Code docs; not measured) |
|---|---|---|
| none | ✖ `connection is bad: no error details available`. Only with Claude Code's optional seccomp filter installed; without it Unix sockets are not blocked at all | ✖ |
| `network.allowUnixSockets: ["<socket path>"]` | ✖ ignored: seccomp cannot filter by path | ✅ |
| `network.allowAllUnixSockets: true` | ✅ but opens *every* socket to every sandboxed command, `docker.sock` included | ✅ same caveat |
| `excludedCommands: ["duk *"]` | ✅ `duk` runs unsandboxed, as `duk` run directly did | ✅ |
| a `127.0.0.1` port forward | ✖ under every setting | needs `allowLocalBinding`, which opens every localhost port |

The example uses `excludedCommands`, which works on both. An excluded command runs
with your full access, `-o` to any path included; that is the trade. On macOS,
`allowUnixSockets` with the socket's absolute path is narrower, since `duk` stays
sandboxed, if you would rather.

`excludedCommands` matches the text of the whole call, and every command in the call
has to match. `duk ph AAPL --adj -n 20` leaves the sandbox; `duk ph AAPL | head`,
`cd x && duk …` and `duk … > out.csv` stay in it and fail as above. Limit with `-n`,
save with `-o`. `rc` and `ti` read local files and need no exception at all.

### Tell Claude what the failures look like

`duk` reports psycopg's connection errors, which name neither the tunnel nor the
sandbox. A few lines in the `CLAUDE.md` of the project where Claude uses `duk`:

```markdown
## fafnir data
- Read with `duk …` (the warehouse is the default source), one plain `duk`
  command per call: no pipes, redirects, `cd` or `&&`. Limit rows with `-n`; save
  with `-o file.csv`.
- "Connection refused" or "No such file or directory" on ~/.fafnir/.s.PGSQL.15432:
  the SSH tunnel is down. Tell me; never start ssh yourself.
- "connection is bad: no error details available": the Bash sandbox blocked the
  socket (doc/duk.md, "The Bash sandbox").
```

### Or the MCP server

`fafnir-mcp --profile read` serves the same reads as MCP tools, with result sizes
capped. MCP servers run outside the Bash sandbox, so the section above does not
apply to it. Register it from
[`etc/agent/mcp-laptop.json.example`](../etc/agent/mcp-laptop.json.example) with
`FAFNIR_DSN` pointed at the socket (`host=/home/rob/.fafnir port=15432 dbname=fafnir
user=rob_mcp application_name=fafnir-mcp`); through the tunnel,
`fafnir-mcp --profile read --check` reports `rob_mcp`, read-only, with `mart` and
`ref` only. One caveat: on a socket DSN, its connection error says PostgreSQL is not
running, because a socket DSN means "on the host" to it. On a laptop it means the
tunnel is down. Reach for `duk` when Claude should write files (`-o`) or run `rc` and
`ti` on them.
