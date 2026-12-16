# Plan: a cross-sectional screen, `duk sc`

- Status: **phase 1 implemented** (3.11.0): `cross_section`, `duk sc`, `factor_screen`,
  and the `ls -S fmp` / `--dividend` deprecations. Phases 2 to 4 are **proposed**.
  Drafted 2026-11-30 against `main` at `590e83d` (fafnir 3.10.0, last migration 0048),
  and checked against that commit the same day: still `main`, still 3.10.0, still 0048.
  [Checked against main](#checked-against-main) lists what changed on the way.
- Scope:
  - a new command, `duk sc`;
  - one new served read, `duk.datasource.db.cross_section`;
  - a new MCP read tool, `factor_screen`;
  - in later phases, a price-factor panel and group views in `mart`;
  - retiring FMP from `duk ls`.
- Touches: `src/duk/datasource/db.py`, `src/duk/cli.py`, `src/fafnir_mcp/tools.py`,
  `src/fafnir_mcp/server.py`, `src/duk/ls_utils.py` and `src/duk/datasource/live.py` (phase 4),
  `sql/migrations/0049_*` (phase 2), `doc/duk.md`, `doc/data_dictionary.md`,
  `doc/fundamentals.md`, tests
- Related: ADR 0008 (MCP row caps), ADR 0009 (`mart` is the read seam), ADR 0010 (profiles),
  ADR 0011 and ADR 0022 (versions), ADR 0019 (derived metrics), ADR 0020 (`feed_frozen_on`),
  ADR 0021 (HTTP API). Downstream: the `equity-screening` skill and the tooling strategy in
  rtrimble13/alpha-tango, `docs/roadmap.md`.

## Contents

- [What is being asked for](#what-is-being-asked-for)
- [Checked against main](#checked-against-main)
- [Decisions](#decisions)
- [Command surface](#command-surface)
- [The as-of: which rows a screen reads](#the-as-of-which-rows-a-screen-reads)
- [Columns](#columns)
- [Filters, ranks, sort and limit](#filters-ranks-sort-and-limit)
- [The funnel](#the-funnel)
- [The read: `cross_section`](#the-read-cross_section)
- [MCP: `factor_screen`](#mcp-factor_screen)
- [Phase 2: the price-factor panel](#phase-2-the-price-factor-panel)
- [Phase 3: group views](#phase-3-group-views)
- [Phase 4: retire FMP from `duk ls`](#phase-4-retire-fmp-from-duk-ls)
- [Tests](#tests)
- [Documentation](#documentation)
- [Versions and phasing](#versions-and-phasing)
- [Risks and open questions](#risks-and-open-questions)
- [What this plan does not do](#what-this-plan-does-not-do)

## What is being asked for

A screen across the whole universe:

- on the factor panel's fundamentals, and later on price factors;
- at any knowledge date;
- from the CLI, the HTTP API and MCP.

It must answer "which securities, with which values, as known on D" without look-ahead, and
say exactly how it got there. The first consumer is the `equity-screening` skill planned in
alpha-tango, bottom-up first and top-down later. Anyone screening by hand is the second.

What exists today, and why none of it is enough:

| Surface | What it does | Why it falls short |
|---|---|---|
| `duk ls --sector … --market-cap …` and MCP `screen_securities` | Filter `mart.security_latest` on classification, venue, market cap, last price, last volume and beta | Current state only, with no as-of. No factor columns. The parameters (`marketCapMoreThan`, …) and columns copy FMP's screener, because `-S fmp` still serves the same command. |
| `duk fa` and MCP `factor_row` | One security's panel row, at a month-end or now | One security per call; a universe would take thousands of calls |
| MCP `sql_read` | Free-form SELECT | Ops profile only, capped at 500 rows, and nothing stops a look-ahead join |
| `mart.fundamental_panel`, `mart.fn_fundamental_snapshot`, `mart.security_fundamentals_latest` | Every factor, point in time, survivorship-free | No read surface beyond one row at a time |

**The tooling strategy this plan belongs to**, agreed 2026-11-25:

- duk is the warehouse read client.
- `ti` moves to a standalone technical-analysis tool, and `yc` moves to `fit`.
- duk keeps vendor reads for reconciliation only, through `ph` and `mc` with an explicit
  `-S fmp` or `-S sharadar`.
- `rc` stays in duk.
- This plan adds `sc` and retires FMP from `ls`.

## Checked against main

Every fact this plan relies on was checked against `590e83d` before phase 1 was built.
These held: the panel's sources and grants (0037, 0038, 0043, 0048); `factor_row`'s
month-end resolution; `_served` and the wire format; the API's `504 timeout`; the
`fafnir-mcp` and `fafnir-api` checks' `statement_timeout` warning and its `30s`
suggestion; the 45 s full refresh and the 3 s snapshot in the data dictionary; and
`screen_securities`, `READ_TOOLS` and `INSTRUCTIONS` as described. Phase 1 needs no
migration: `fafnir_read`, `fafnir_app` and `fafnir_ops` already select every relation it
joins.

These did not hold, or were not specific enough, and phase 1 follows the code:

| The draft said | The code says | Phase 1 does |
|---|---|---|
| `primary_symbol`, `company_name` from `mart.security_latest` | That matview has `symbol`, not `primary_symbol`, and lags the last refresh | Reads both, with `feed_frozen_on`, `delisted_date` and `is_actively_trading`, from `mart.v_security_profile`: one join, never stale |
| The factor columns, by group | `mart.fn_fundamental_snapshot` has seven more: `reported_currency`, `fiscal_year`, `fiscal_period`, `ttm_quarters_used`, `close_adjusted`, `shares_outstanding_as_of`, `share_factor` | Classifies all seven as identity: selectable with `--columns`, never compared. A back-adjusted close moves with every later split and means nothing as a level across securities |
| Context-only columns: listing status, delisting, feed freezing, DQ | `delisted_date` and `feed_frozen_on` are dates; `is_actively_trading` is a flag | Date columns compare with an ISO date; the flag is shown and never compared. A **sort** on a context column is refused historically too: with a limit, a sort selects |
| `--within industry` | `mart.v_industry_fundamentals` groups by sector and industry | Ranks within `(sector_name, industry_name)`; a NULL group key gets a NULL rank |
| `--pct`, `--where` and `--sort` columns | | A column filtered, sorted or ranked on is added to the output, after `--columns` |
| An unknown sector or industry | `ls` checks names in the CLI only | `cross_section` checks them against `ref.sector` / `ref.industry` too, with the nearest, so MCP and the API refuse alike |
| The funnel in one pass | A screen's rows and its counts are two results | One statement: the rows ride on the funnel's single row through a `LEFT JOIN LATERAL`, so the source is computed once and an empty screen still has its funnel |
| CSV output and the funnel | CSV has no place beside the rows | CSV writes the rows to stdout and the funnel to stderr; `-o FILE.csv` writes `FILE.funnel.csv` beside it |
| `refreshed_as_of`: the snapshot's refresh | No refresh time is readable by a mart role | The materialized source's newest date: the refresh day for the latest snapshot, the panel's last month-end for a month-end; null for a function computed on read |
| `--exact-date` with no `--as-of` | | Refused, like `--lag` |
| `--exact-date` and `--lag` on every surface | Both compute on read: 2.0-2.6 s on the synthetic load | A DSN's only, by decision on open question 1: refused over the API, absent from MCP |
| The text parsers in `db.py` | `test_remote.py` requires every public function there to be a served read | `--where` and `--sort` text is parsed in `cli.py`; `cross_section` takes the structured form only |

## Decisions

1. **A new command, not a fourth mode of `ls`.** `ls` already lists (sectors, industries),
   screens (`--sector`, `--market-cap`, …) and profiles one company (`ls QUERY`). A
   cross-section has a different output contract: provenance columns, factor columns and a
   funnel. Its as-of also has meaning that `ls` screens lack. `ls` screens stay exactly as
   they are until phase 4.
2. **One served read, three surfaces.**
   - `cross_section` is decorated `@_served`, so it is in `SERVED_READS`.
   - Over a DSN it runs locally. Over an `ApiAddress`, the HTTP API runs the same function
     next to PostgreSQL (ADR 0021).
   - The MCP tool wraps it, as `screen_securities` wraps `screen`.
   - There is one implementation, so no two surfaces can disagree.
3. **The warehouse only.** `-S fmp` and `-S sharadar` are refused, with the same wording
   `ls QUERY` uses. There is no vendor fallback.
4. **Structured filters on an allowlist, never SQL text.** Column names are checked against a
   fixed allowlist, and values are bound parameters. The read profile stays free of
   arbitrary SQL (ADR 0010), and the HTTP API stays all-or-nothing over reads that
   `fafnir_app` may already run (ADR 0021).
5. **Point in time by default, and refuse look-ahead.**
   - Every factor is as known on the as-of date: the panel's standing invariant holds.
   - Columns that describe the security as it stands today (listing status, delisting,
     feed freezing, open DQ flags) are shown for context. They are refused as filters on
     any as-of other than the latest snapshot.
6. **Selection, not scoring.**
   - duk filters, sorts, limits and counts. It computes percentile ranks within a group,
     because that is a set operation PostgreSQL does without shipping the cross-section to
     the caller.
   - Composite scores, z-scores, winsorization and neutralization stay with the caller.
     fundamentals.md already says outliers are a research decision, made on the raw panel.
7. **Every result carries its provenance:** the resolved as-of, the source relation, the
   snapshot's refresh, and a funnel of how many securities each step removed and why.

## Command surface

```bash
duk sc --where "earnings_yield > 0.06" --where "roic > 0.12" --limit 25
duk sc --as-of 2015-06-30 --sector Technology,Industrials --min-mcap 2e9 \
       --where "fcf_yield > 0.05" --sort fcf_yield:desc -o screen.csv
duk sc --as-of 2026-11-14 --exact-date --lag 45 --where "piotroski_f >= 7"
duk sc --pct roic,fcf_yield --within sector --where "roic_pct >= 0.8" --json
duk sc --columns earnings_yield,book_to_price,net_debt_to_ebitda --sort market_cap:desc
```

### Options

| Option | Meaning |
|---|---|
| `--as-of DATE` | The knowledge date. Omitted: the latest snapshot. |
| `--exact-date` | Read `mart.fn_fundamental_snapshot(DATE)` instead of the panel's month-end on or before `DATE` |
| `--lag DAYS` | Statements as known `DAYS` before the as-of (`extra_lag_days`). Prices stay at the as-of. |
| `--sector`, `--industry` | Comma-separated, case- and space-insensitive, as in `ls` |
| `--exchange` | `exchange_code`, case-insensitive |
| `--currency CODE` | `trading_currency` |
| `--min-mcap`, `--max-mcap` | On the panel's `market_cap`, in the trading currency |
| `--exclude-currency-mismatch` | Drop rows whose statements are not in the trading currency. Their price ratios are NULL anyway, and the funnel counts them either way. |
| `--exclude-estimated` | Drop rows with `knowledge_source = 'estimated'`, the strict historical rule in fundamentals.md |
| `--exclude-dq` | Drop securities with any open DQ flag. It reads today's queue, so it is refused with a historical `--as-of`, like the other context-only filters. |
| `--where "COL OP VALUE"` | A factor filter. Repeatable, and the filters are ANDed. |
| `--pct COL[,COL]` with `--within sector\|industry\|universe` | Add a `<col>_pct` column for each named factor; `--where` may then filter on it |
| `--columns COL[,COL]` or `--columns all` | Factor columns to add to the identity and provenance columns, which are always returned |
| `--sort COL[:asc\|desc]` | Repeatable. NULLs always sort last, and `security_id` breaks ties. The default is `market_cap:desc`. |
| `-n/--limit N` | Rows after sorting. The CLI defaults to no limit. |
| `--csv`, `--json`, `-o FILE`, `-q`, `-v` | As in every other command. CSV is the default when stdout is not a terminal. |
| `--funnel` | Print only the funnel (exit 0) |

### Rules

| Situation | Behavior |
|---|---|
| `-S fmp` or `-S sharadar` | Error, exit 1: *"sc reads the warehouse; re-run with -S db"* |
| A `--where` or `--sort` column not on the allowlist | Error, exit 1, naming the nearest allowed columns. The same "did you mean" as `ls --sector` gives. |
| A context-only column in `--where`, or `--exclude-dq`, with a historical `--as-of` | Error, exit 1: *"`delisted_date` is today's state; filtering a screen as of 2015-06-30 on it is look-ahead"* |
| `--as-of` before the panel's first month-end (1998-01) | Error, exit 1, naming the first date |
| `--lag` without `--as-of` | Error, exit 1. The latest snapshot is lag 0 by construction. |
| A source matview not yet populated | `factor_row`'s message: *"… has not been refreshed yet: run `fafnir db refresh-marts`"* |
| No rows survive | An empty table with the funnel, exit 0. An empty screen is an answer, not an error. |

## The as-of: which rows a screen reads

| Invocation | Source | `as_of_date` reported |
|---|---|---|
| no `--as-of` | `mart.security_fundamentals_latest` | `max(as_of_date)` of that matview, the last refresh |
| `--as-of D` | `mart.fundamental_panel` at the last month-end on or before `D`, by `factor_row`'s `_PANEL_MONTH_END_SQL` | that month-end |
| `--as-of D --lag N` | `mart.fn_fundamental_panel(ARRAY[month_end], N)` | that month-end, with `extra_lag_days = N` |
| `--as-of D --exact-date [--lag N]` | `mart.fn_fundamental_snapshot(D, N)` | `D` |

**The universe is the source's rows.** A row is a security that traded in the week to the date
(a raw close > 0) and had a basis then, ending within 730 days. That one rule does a lot:

- **Funds, ETFs and secondary share classes** have no statements, so they have no row.
- **Dead issuers** keep their rows for as long as they traded, so a historical screen is
  survivorship-free with no extra work.
- **A security whose feed froze** (ADR 0020) stops having rows after its last session. A
  current screen never shows a stale price as if it were live.

The panel's month-ends are materialized and indexed on `(as_of_date)`, so that read is cheap.
`--exact-date` computes the snapshot on demand: about 3 s on the synthetic thousand securities
according to the data dictionary, and more on production. See
[Risks](#risks-and-open-questions).

## Columns

### Always returned: identity and provenance

| Column | Source | Note |
|---|---|---|
| `security_id` | the source row | The key. Name a security to other tools as `sid:<id>`. |
| `symbol` | `mart.v_symbol_lookup`: the primary ticker valid on `as_of_date` | Tickers are reused. A 2015 screen shows the 2015 ticker. |
| `primary_symbol`, `company_name` | `mart.v_security_profile` | Today's, for recognition |
| `as_of_date`, `price_date`, `close_raw`, `market_cap`, `trading_currency` | the source row | `market_cap` is ADR 0019's derived figure |
| `sector_name`, `industry_name`, `exchange_code` | the source row | **Today's classification**, per fundamentals.md's look-ahead rule 9 |
| `basis`, `fiscal_date`, `known_from`, `knowledge_source`, `days_since_filing`, `currency_mismatch` | the source row | Which statements the factors came from, and when they were known |
| `dq_open_flags` | count over `mart.v_security_dq_open` | Today's queue |
| `feed_frozen_on` | `mart.v_security_profile` | Today's state (ADR 0020) |
| `delisted_date`, `is_actively_trading` | `mart.v_security_profile` | Today's state; returned with `--columns` |

### Filterable and selectable

These are the panel's factor columns, by the groups in the data dictionary:

- **Value:** `earnings_yield`, `book_to_price`, `sales_to_price`, `cash_flow_to_price`,
  `fcf_yield`, `ev_to_ebitda`, `ev_to_sales`, `ev_to_ebit`, `ev_to_fcf`
- **Quality:** `roe`, `roa`, `roic`, `gross_profitability`, `gross_margin`, `operating_margin`,
  `net_margin`, `asset_turnover`, `accruals`, `net_operating_assets`
- **Safety:** `debt_to_equity`, `net_debt_to_ebitda`, `interest_coverage`, `current_ratio`,
  `quick_ratio`, `altman_z`, `piotroski_f`
- **Growth:** `revenue_growth_yoy`, `eps_growth_yoy`, `revenue_cagr_3y`,
  `net_income_growth_yoy`
- **Investment and issuance:** `asset_growth_1y`, `capex_to_sales`, `net_share_issuance_1y`
- **Payout:** `dividend_yield_ttm`, `buyback_yield_ttm`, `shareholder_yield`
- **Market state:** `market_cap`, `enterprise_value`, `close_raw`, `days_since_filing`
- From phase 2, the price factors. From phase 1, the `<col>_pct` columns that `--pct` adds.

Definitions are the panel's and are cited, never re-derived: fundamentals.md, "Definitions".
NULLs follow the denominator rule (`mart.fn_ratio`), and nothing is winsorized.

### The allowlist is code, and a test holds it to the panel

The allowlist is a tuple in `db.py` that classifies every panel column as one of:

- **identity**;
- **filterable**;
- **context-only**: today's state, refused as a filter on a historical as-of.

A test reads the column list of `mart.fn_fundamental_snapshot` from the catalog and fails
while any column is unclassified. A new panel column therefore cannot reach a screen, or be
missing from one, by accident.

## Filters, ranks, sort and limit

**The filter grammar.**

- `COL OP VALUE`, with `OP` one of `>`, `>=`, `<` and `<=`.
- `VALUE` is parsed as a `Decimal`, so `1e9`, `0.06` and `-0.2` are all accepted.
- A range is two filters on one column. There is no OR: run two screens instead.
- **A NULL never passes a filter.** The funnel counts NULL removals separately from
  removals by value, so "fell to the filter" is distinct from "n.m.".

**The order of application.** This fixes the meaning of a percentile:

1. Universe filters: sector, industry, exchange, currency, market cap and the exclusions.
2. Ranks (`--pct`), computed over the universe from step 1.
3. Factor filters (`--where`), which may name a `<col>_pct`.
4. Sort, then limit.

So `roic_pct >= 0.8 --within sector` means "the top fifth of its sector's universe", not
"the top fifth of whatever survived the other filters".

**Ranks.**

- `percent_rank()` over the non-NULL values of the column, within the group.
- A NULL value gets a NULL rank. It is partitioned away rather than sorted last.
- A group with fewer than three non-NULL values gets NULL ranks: the same suppression
  `mart.v_industry_fundamentals` applies, so a two-company sector is never a norm.
- Ranks are ascending: a higher value gives a higher percentile. A caller that wants
  "cheaper is better" on a multiple inverts it, or ranks the yield.

**Sort and limit.** NULLs sort last whatever the direction, and `security_id` breaks ties, so
the order is deterministic. The limit applies after sorting. The funnel reports the matched
count before the limit, so "50 rows" and "the first 50 of 812" can be told apart.

## The funnel

Every result carries the counts at each step. The numbers below are illustrative:

```text
step                          remaining   removed   of which NULL
universe (panel 2015-06-30)        4,212
sector in (Technology, …)          1,108     3,104
market_cap >= 2e9                    611       497              0
fcf_yield > 0.05                     143       468             61
matched                              143
returned (limit 25)                   25
```

It is computed in one pass over the universe with `count(*) FILTER (WHERE …)` per cumulative
step, so it costs one scan and no second query. The CLI prints it as the table's footer,
`--json` and `-o` carry it beside the rows, and MCP returns it in the envelope.

## The read: `cross_section`

```python
@_served
def cross_section(
    *,
    dsn: str,
    as_of: Optional[str | date] = None,
    exact_date: bool = False,
    lag_days: int = 0,
    universe: Optional[dict] = None,    # sector, industry, exchange, currency, min/max mcap, exclusions
    where: Optional[list[dict]] = None, # [{"column": "roic", "op": ">", "value": "0.12"}]
    pct: Optional[list[str]] = None,
    within: str = "sector",             # sector | industry | universe
    columns: Optional[list[str]] = None,
    sort: Optional[list[dict]] = None,  # [{"column": "fcf_yield", "descending": True}]
    limit: Optional[int] = None,
) -> dict:
    """{"as_of_date", "source", "lag_days", "exact_date", "refreshed_as_of",
        "funnel": [{"step", "kind", "remaining", "removed", "removed_null"}],
        "matched": int, "columns": [...], "frame": DataFrame}"""
```

- **Arguments and results are wire-encodable as they stand.** The arguments are lists and
  dicts of strings, numbers and booleans; the result is a dict holding a `DataFrame` and
  plain values (`duk.datasource.wire`). Values stay as PostgreSQL returns them: money as
  `Decimal`, ratios as doubles.
- **Validation runs before connecting:** columns against the allowlist, operators, `within`,
  the as-of against the panel's range, and context-only columns against a historical as-of.
  A bad request is refused without touching the database, as `factor_row` does.
- **The SQL** is one statement of CTEs over `mart` relations only (ADR 0009). As built:

  ```sql
  WITH src AS MATERIALIZED (...),   -- the panel's month-end, the latest matview, or the function
       base AS MATERIALIZED (...),  -- + v_security_profile (today's identity and state),
                                    --   + open DQ flags counted from v_security_dq_open
       flagged AS (...),            -- one boolean per universe filter, NULL as false
       scoped AS (...),             -- _in: every universe filter passed
       ranked AS MATERIALIZED (...),-- percent_rank() per --pct, partitioned by _in, the
                                    --   group and IS NULL; NULL under three values
       funnel AS (SELECT count(*) FILTER (WHERE ...), ... FROM ranked),
       picked AS (SELECT ..., row_number() OVER (ORDER BY ...) FROM ranked
                   WHERE _in AND <where> ORDER BY <sort>, security_id LIMIT <n>)
  SELECT funnel.*, x.* FROM funnel
    LEFT JOIN LATERAL (SELECT picked.*, <the ticker on as_of_date, v_symbol_lookup>
                         FROM picked) x ON true
   ORDER BY x._ord
  ```

  The month-end is resolved first, by `factor_row`'s `_PANEL_MONTH_END_SQL`, and an
  as-of before the panel's first month-end is refused naming it.

  Column names are interpolated only from the allowlist. Every value is a bound parameter.
- **No migration.** Phase 1 reads relations `fafnir_read`, `fafnir_app` and `fafnir_ops` can
  already select (0037, 0038 and the `mart` default privileges in 0001). The snapshot and
  panel functions already grant EXECUTE to the same roles.
- **Errors** are `DataSourceError` with one-line messages. `_NOT_POPULATED` is translated as in
  `factor_row`. A statement timeout surfaces over the API as its existing `504 timeout`.

## MCP: `factor_screen`

A read-profile tool in `src/fafnir_mcp/tools.py`, registered in `server.py`. Its arguments
mirror `cross_section`, structured:

- `where`: a list of `{column, op, value}` objects;
- `sort`: a list of `{column, descending}` objects.

| Behavior | Value |
|---|---|
| Default `limit` | 50. A screen's purpose is a shortlist, and context is finite. |
| `exact_date`, `lag_days` | Not offered: computed on read, a DSN's only (open question 1, decided) |
| Ceiling | `DEFAULT_MAX_ROWS` (5,000), clamped with `clamp_limit`. Fetch `cap + 1` to set `truncated`, as `screen_securities` does. |
| Envelope extras | `as_of_date`, `source`, `lag_days`, `funnel`, `matched`, and a `note` naming today's classification and today's DQ queue |
| `screen_securities` | **Unchanged.** alpha-tango's `equity-valuation` (peer selection, B.1) calls it by name and parameters. |

Add it to `READ_TOOLS` in `test/fafnir_mcp/test_profiles.py`. Add a paragraph to `INSTRUCTIONS`:

```text
`factor_screen` screens the whole universe on the factor panel, as known on a date
(the panel's month-end on or before `as_of`; omit it for the latest snapshot). Filters
are structured, never SQL. It returns a shortlist (limit 50 by default) and a funnel of
how many securities each step removed; `matched` is the count before the limit.
Classification and open DQ flags are today's.
```

## Phase 2: the price-factor panel

> **Superseded 2026-12-02** by [ADR 0023](../adr/0023-factor-data-platform.md) §4.
> Momentum, volatility, beta and liquidity become descriptors of the factor model
> that `fu` computes daily, read through `duk factor`
> ([factor platform roadmap](factor-platform-roadmap.md), M7). This phase is not
> built, and migration 0049 is no longer reserved for it. The text below is kept as
> the record of what was proposed.

The fundamental panel holds no price-based factors. Screens need momentum, volatility, beta
and liquidity, and computing them per security through `price_history` takes thousands of
calls. Phase 2 adds them in `mart`, keyed and dated like the fundamental panel.

**Objects (migration 0049, the next free number at `590e83d`):**

- `mart.fn_price_factors(as_of_dates DATE[])`, which defines every price factor once;
- `mart.price_factor_panel`, a MATERIALIZED VIEW selecting it at the fundamental panel's
  month-ends. It goes in `maintenance.MATVIEWS` after `mart.fundamental_panel`, unique on
  `(security_id, as_of_date)` and indexed on `(as_of_date)`;
- grants as 0037's: SELECT and EXECUTE to `fafnir_read`, `fafnir_app` and `fafnir_ops`,
  EXECUTE revoked from PUBLIC.

**Definitions:**

| Column | Definition | NULL when |
|---|---|---|
| `price_date` | The last session on or before `as_of_date`, at most 6 days before (the panel's rule) | No bar in the week |
| `ret_1m` | Adjusted close at `price_date` ÷ adjusted close at the previous panel month-end's `price_date` − 1 | Either close missing |
| `mom_12_1` | Adjusted close at month-end t−1 ÷ adjusted close at month-end t−12 − 1: the skip-month convention (Jegadeesh and Titman 1993) | Either close missing |
| `mom_6_1` | The same, t−1 over t−6 | Either close missing |
| `vol_252d` | Sample standard deviation of daily log adjusted returns over the last 252 sessions, × √252 | Fewer than 200 returns |
| `beta_365d` | `mart.fn_security_betas(as_of_date)`'s definition: the slope on SPY over 365 days | That function's own minimum (120 returns) |
| `adv_63d` | Mean of `close_raw × volume` over the last 63 sessions, in the trading currency. Raw × raw is split-invariant. | Fewer than 50 sessions |

The rules behind these:

- **Adjusted returns** read `mart.v_daily_price_adjusted`, which carries split and spin
  factors (0048), so momentum across a spin-off is a total return.
- **Dollar volume** reads the raw series: `core.daily_price.volume` through
  `mart.v_daily_price_raw`. NAV-priced funds carry volume 0, and their ADV is reported as
  0 rather than NULL.
- **Beta has one definition.** Reusing `fn_security_betas` means the screener's beta and the
  screen's agree.
- **Rows exist for every security that traded**, ETFs included. `cross_section` LEFT JOINs
  them to the fundamental universe, so phase 2 adds columns, not securities.
- **No look-ahead:** every input is a bar on or before `price_date`.

**Cost has to be measured before this ships.** The fundamental panel's full refresh took 45 s
on the synthetic thousand securities; production's is recorded on #92. Windowed statistics
over every month-end since 1998 are heavier. If a full refresh does not fit the nightly
window, refresh the latest month-end only and keep history, in a way ADR 0009 allows. That
needs a separate decision. See [Risks](#risks-and-open-questions).

## Phase 3: group views

This is for the skill's top-down mode, `--group-by sector|industry`:

- **At a date:** one row per group, with:
  - `n`, the coverage of each factor, and the share of market cap with a value;
  - quartiles of any filterable factor, with `v_industry_fundamentals`' suppression (fewer
    than three values: NULL);
  - cap-weighted aggregate yields. The identity Σ(yᵢ·capᵢ) ÷ Σcapᵢ = Σnumeratorᵢ ÷ Σcapᵢ makes
    the cap-weighted mean of a price yield equal to the group's aggregate yield, such as the
    sector's earnings over the sector's cap.
  - That is exact only for **price-denominated** yields (`earnings_yield`,
    `book_to_price`, `sales_to_price`, `cash_flow_to_price`, `fcf_yield`). EV multiples
    cannot be aggregated exactly from the ratios, because the denominator rule has already
    turned negative denominators into NULLs. They get quartiles only.
- **Over time:** `--returns START:END` gives monthly cap-weighted group total returns from
  `ret_1m` (phase 2), weighted by the previous month-end's `market_cap`.
  - A member that stopped trading mid-month contributes its return to its last close. There
    are no delisting returns in the warehouse; the result says so.
  - Classification is today's, as everywhere.

Both views are SQL over the two panels. Add a `mart` function only if the served read is too
slow; measure first. MCP gains `group_by` on `factor_screen` and a `group_returns` tool.

## Phase 4: retire FMP from `duk ls`

This is part of the tooling strategy. Deprecate first, remove in the next major release,
together with the other removals.

- **3.11, with phase 1:**
  - `ls -S fmp` warns on stderr that it is deprecated and will be removed in 4.0.0.
  - `ls --dividend`, which is refused in the warehouse and works only with `-S fmp`, warns
    and names its replacement: `duk sc --where "dividend_yield_ttm > …"`.
- **4.0.0, a major release**, because an existing invocation stops working (doc/releasing.md,
  "Choosing the number"):
  - Delete FMP's list and screen path: the FMP screener and list code in `ls_utils`, its
    adapter in `live.py`, `--dividend` and `UNSUPPORTED_SCREEN_FILTERS`.
  - Rename `db.screen`'s FMP-style keyword arguments (`marketCapMoreThan`, …) to snake_case.
    The MCP tool's names are already snake_case, so `screen_securities` callers see no
    change.
  - Batch this with the separate removals of `ti` (to the technical-analysis tool), `yc` and
    its FMP fallback (to `fit`), and FMP identifier search. Downstream tools and skills then
    update once.
  - **Kept:** `ph -S fmp`, `ph -S sharadar` and `mc -S sharadar`, which serve reconciliation
    (`scripts/reconcile.sh`, and alpha-tango's `duk -S sharadar ph` checks). They stay
    explicit, CLI-only and never a fallback.

## Tests

| File | Kind | Holds |
|---|---|---|
| `test/duk/test_screen_request.py` (new) | unit | The request's checks, with `_connect` replaced by one that fails the test: the allowlist and its did-you-mean, operators and values, the as-of, lag and exact-date rules, the look-ahead guard on filters, sorts and `--exclude-dq`, ranks only when computed, the output columns, and names never in the SQL text |
| `test/duk/test_cli_sc.py` (new) | unit | Option parsing and the filter grammar. `-S fmp` / `-S sharadar` refused. Unknown columns refused with suggestions. Context-only columns refused on a historical as-of. `--lag` without `--as-of` refused. Output formats, `-o`, and the funnel footer. |
| `test/duk/test_db_cross_section.py` (new) | integration | The point-in-time and funnel invariants listed below the table |
| `test/duk/test_db_cross_section.py` | integration | The allowlist covers every column of `mart.fn_fundamental_snapshot`'s catalog definition |
| `test/duk/test_wire.py` | unit | A `cross_section` result round-trips: frame, `Decimal` money, funnel |
| `test/duk/test_remote.py` | unit | `cross_section` is in `SERVED_READS`, and an `ApiAddress` call posts its name and arguments |
| `test/fafnir_mcp/test_factor_screen.py` (new) | unit, integration | Arguments are validated before connecting; the default limit is 50; `clamp_limit` and `truncated` work; the envelope extras are present; errors arrive as `ToolError` |
| `test/fafnir_mcp/test_profiles.py` | unit | `READ_TOOLS` includes `factor_screen` |
| `test/fafnir/test_price_factor_panel.py` (phase 2) | integration | Every definition computed by hand on synthetic series. The minimum-observation NULLs. Momentum continuous across a split, and a total return across a spin factor. ADV split-invariant. Beta equal to `fn_security_betas`. The look-ahead invariant. Dead issuers. |

`test_db_cross_section.py` holds these invariants on the synthetic universe:

- no row has `known_from > as_of_date`;
- dead issuers are present at a historical month-end and absent after their last session;
- month-end resolution matches `factor_row`;
- `--exact-date` on a month-end equals the panel, and `--lag` matches
  `fn_fundamental_panel(…, N)`;
- the funnel's counts are cumulative and sum, with NULL removals counted separately;
- ranks are NULL for NULL values and for groups under three, and are computed before `--where`;
- the sort is deterministic, with NULLs last;
- the ticker on the date is the one valid then, using a reused ticker in the fixture;
- currency-mismatch rows have NULL price ratios and are counted.

Integration tests use the `db` fixture (`FAFNIR_TEST_DSN`) and the `integration` marker, as
the panel's tests do.

## Documentation

- **`doc/duk.md`:**
  - a new section `## sc — screen the universe, point in time`, with examples, rules, the
    funnel and the look-ahead guard;
  - rows in "What each source can serve" (`db` only) and "Commands";
  - after phase 4, the `ls` notes about `-S fmp` and `--dividend` removed.
- **`doc/fundamentals.md`:** a worked example that runs the value-decile query as a
  `duk sc` invocation, and a pointer from "Reading point in time".
- **`doc/data_dictionary.md`:** the phase 2 objects, with grain, cadence, columns, cost and
  grants, in the panel's format.
- **MCP `INSTRUCTIONS`**, and wherever the read tools are listed.

## Versions and phasing

| Phase | Release | Contents | Migration | Downstream (alpha-tango) |
|---|---|---|---|---|
| 1 | 3.11.0 (minor: a new command and tool) | `cross_section`, `duk sc`, `factor_screen`; deprecation warnings on `ls -S fmp` and `ls --dividend` | none | `equity-screening` 0.1: bottom-up on fundamentals. `equity-valuation` T2: peer screens may use `factor_screen`. |
| 2 | 3.12.0 (minor: adds a matview) | `mart.fn_price_factors`, `mart.price_factor_panel`, price factors in `sc` | 0049 | `equity-screening` 0.2: momentum, volatility and liquidity |
| 3 | 3.13.0 (minor) | `--group-by`, `--returns`, MCP `group_by` and `group_returns` | only if measured slow | `equity-screening` 0.3: top-down mode |
| 4 | 4.0.0 (major) | FMP removed from `ls`; snake_case `screen` arguments. Batched with the `ti`, `yc` and FMP identifier-search removals. | none | `equity-valuation` T1: the tool map drops `duk ti` and `duk yc` |

The release numbers assume nothing else is released first; each is really "the next minor"
or "the next major" at the time. Each phase is one pull request that raises `__version__`
above its base's (ADR 0022), with `make bump BUMP=minor` or `make bump BUMP=major`. The
migration in phase 2 makes it a minor release at least; `scripts/release.sh` refuses a patch
that carries one.

### Phase 1, in order

1. **Allowlist and validation.** Classify every panel column as identity, filterable or
   context-only, with the catalog test. Then write the request validation: columns,
   operators, `within`, the as-of range, context-only filters on a historical as-of. Its
   unit tests come first. No database is needed.
2. **`cross_section`.** The CTE statement, the funnel and the three source paths, against
   the `db` fixture. Add the wire round-trip and the `SERVED_READS` registration.
3. **`duk sc`.** Options, rules, the table with its funnel footer, CSV/JSON, and `-o`.
4. **`factor_screen`.** The tool, its envelope, `READ_TOOLS`, and `INSTRUCTIONS`.
5. **Deprecations in `ls`.** The warnings for `-S fmp` and `--dividend`.
6. **Documentation**, then `make bump BUMP=minor`. Record the snapshot's measured time on
   production in the pull request (open question 1).

## Risks and open questions

1. **`--exact-date` over the API and MCP.** `fn_fundamental_snapshot` computes on demand. On
   production's universe it may approach the serving role's `statement_timeout`. The
   `fafnir-mcp` check warns when a role has none, and suggests `30s`; past it, the API
   answers `504`. If it is too slow, restrict `--exact-date` to DSN connections and let
   served callers use month-ends, which is the case that matters for screens anyway.
   **Measured for phase 1** on a synthetic load (below); **not yet on production**: no
   read served before 3.11.0 calls the function, so production's time can only be taken
   once this release is deployed, by timing `fn_fundamental_snapshot` on the host.

   **Decided 2026-11-30: restrict.** `--exact-date` and `--lag` are a DSN's only.
   `cross_section` is registered behind a guard (`_served(guard=...)`): the HTTP API
   refuses an exact-date or lagged screen whoever sends it, duk's client refuses it before
   posting, and MCP's `factor_screen` has no `exact_date` or `lag_days`. A served caller
   screens a month-end or the latest snapshot, which read materialized views. Revisit with
   production's number; lifting it is a one-line change and a minor release.

   The synthetic load: 1,000 securities, 1998-2026, 5.9M daily bars, 144,398 rows in
   each statement table with a third of quarters restated, a third of issuers dying. Its
   full mart refresh took 37 s (the data dictionary's comparable load: 45 s), giving
   260,203 panel rows over 334 month-ends. PostgreSQL 16 on 4 cores; each path run three
   times, through `cross_section`:

   | Path | Rows | Median |
   |---|---|---|
   | latest snapshot (`mart.security_fundamentals_latest`) | 667 | 0.03 s |
   | `--as-of 2015-06-30` (the panel's month-end) | 825 | 0.04 s |
   | the same, with a sector, a cap floor, two filters, a rank and `-n 25` | 3 | 0.03 s |
   | `--as-of 2015-06-30 --lag 45` (`fn_fundamental_panel`) | 825 | 2.57 s |
   | `--as-of 2015-06-17 --exact-date` | 825 | 2.58 s |
   | `--as-of 2026-11-13 --exact-date --lag 45` | 667 | 1.96 s |
   | `fn_fundamental_snapshot` alone, in SQL | 667-825 | 2.0-2.7 s |

   The screen adds nothing measurable to the function: the cost is the function's.
   **`--lag` computes on read too**, so a restriction to DSN connections would have to
   cover it as well as `--exact-date`, or serve `--lag` at month-ends only. Production's
   panel held about 1.83M rows on 2026-10-31, about 5,500 per month-end against 825 here.
   If the cost scales with the cross-section, that is 15-20 s a call, under a 30 s
   `statement_timeout` but not by much. That is an extrapolation, not a measurement.
2. **Phase 2 refresh cost.** Measure the full refresh on the synthetic load and on production
   before committing to a matview over all history. The alternative, keeping history and
   computing the newest month-end, needs its own decision under ADR 0009.
3. **Today's state in historical screens.**
   - Classification (rule 9), the DQ queue and `feed_frozen_on` are today's. The guard
     refuses filtering on the last two historically.
   - Classification cannot be refused, so it is documented and stated in every result's
     note.
   - Classification history is out of scope.
4. **The command name.** `sc` follows duk's two-letter names, and `screen` is the
   alternative. A Click alias costs nothing if both are wanted.
5. **Whether ranks belong in duk.** The recommendation is yes, for `percent_rank` within a
   group only: it is set-based and keeps a 5,000-row cross-section out of an agent's
   context. Composites stay with the caller.
6. **Price-only screens of ETFs and funds.** Phase 2 computes their factors, but the
   universe is the fundamental panel's. A `--universe prices` mode is possible later and is
   not planned.
7. **The breaking batch.** Phase 4 is scheduled to coincide with removing `ti` and `yc`. If
   those slip, decide whether FMP's removal from `ls` waits or ships alone in 4.0.0.

## What this plan does not do

- Score, combine or neutralize factors. That is the caller's research decision.
- Backtest. Forward returns and portfolio simulation belong to a research tool; the
  warehouse lacks delisting returns in any case.
- Cover non-U.S. listings, which are deferred. New objects keep currency explicit so that
  coverage can be added later through the warehouse (ADR 0015), never through a vendor
  screener in duk.
- Change `screen_securities`, `factor_row` or `ls`'s existing screens before phase 4.
