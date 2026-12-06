# ADR 0035: `panel_bars`: a bulk point-in-time read of adjusted open, high, low and close

- Status: Accepted (G1, 2026-12-06)
- Date: 2026-12-06
- Decided at: G0 ([doc/plans/forecast-open-questions.md](../plans/forecast-open-questions.md),
  Q2, and the Phase 0 discovery note's third blocker)
- To be implemented by: milestone VM-A3 of the
  [forecast platform roadmap](../plans/forecast-platform-roadmap.md)
- Related: [ADR 0001](0001-raw-prices-plus-adjustment-factors.md) (raw prices,
  adjusted on read), [ADR 0009](0009-mart-is-the-read-seam.md) (`mart` functions
  and their grants), [ADR 0021](0021-http-api-and-api-keys.md) (the HTTP API's
  limits), [ADR 0025](0025-bulk-point-in-time-panel-reads.md) and its amendment (the
  bulk reads this joins), [ADR 0031](0031-forecast-platform.md)
- RV-IDs: RV2, RV5, RV17

## Context

Range-based volatility estimators (Parkinson, Yang–Zhang) and HAR on range-based
realized variance need each session's open, high and low as well as its close.
fafnir stores them: `core.daily_price` holds raw open, high, low and close, all
`NOT NULL` and positive, and `mart.v_daily_price_adjusted` adjusts all four by the
same cumulative price factor. But they are served one security at a time (`duk ph
--adj`). The bulk read, `panel_prices` (`mart.fn_total_return_panel`, migration
0053), returns only the raw and adjusted close. norn reads a universe at a time
through `duk` and nothing else, so it cannot read a range without a new read.

Spike S4 found a second fact: mutual-fund NAV bars have open = high = low = close.
A range estimator on them returns zero volatility, a silently wrong number.

## Decision

1. **A new bulk read, beside the others, changing none of them.** `panel_bars` in
   `duk.datasource.panels`, with `duk panel bars` over it (`bars` joins the
   command's names). `panel_prices` and `mart.fn_total_return_panel` are unchanged.

2. **What it returns**, per security and session in a date range, float64:

   | Column | What |
   |---|---|
   | `security_id`, `trade_date` | the bar |
   | `open_adj`, `high_adj`, `low_adj`, `close_adj` | raw open, high, low and close × the bar's cumulative price factor, the same factor `mart.v_daily_price_adjusted` applies |
   | `close_raw`, `price_factor` | the close as traded, and the factor |
   | `volume` | raw shares, as `panel_prices` returns it |
   | `prev_trade_date`, `prev_close_adj` | the security's previous bar, however far back, within 400 days; its adjusted close under today's factors |
   | `sessions_spanned` | NYSE sessions from the previous bar to this one: 1 for consecutive sessions |
   | `ohlc_degenerate` | true where the raw open, high, low and close are all equal |

   The previous-bar rule, the 400-day limit and `sessions_spanned` are
   `panel_prices`' (ADR 0025 amendment, item 6), so the two reads agree on what the
   previous bar is. `prev_close_adj` is what Yang–Zhang's overnight term needs.

3. **The flag, not a refusal.** `ohlc_degenerate` marks a bar with no range. A
   thinly traded stock can print one trade on a day, so the read does not decide
   what the flag means. norn refuses range-based estimators for a fund whose bars
   have no range (ADR 0031 §4), from the flag and the fund attributes the other
   reads return. Nothing is returned as zero range in place of a refusal.

4. **How it is built.**
   - An SQL function, `mart.fn_bars_panel(start_date date, end_date date,
     security_ids bigint[] DEFAULT NULL)`, in a new migration whose number is
     taken when the pull request opens (0056 is reserved for the `forecast` schema).
   - It follows `mart.fn_total_return_panel`'s shape: the range's bars from
     `mart.v_daily_price_lineage` joined to `mart.v_daily_price_adjusted` for the
     factor, each security's last bar before the range by an index probe, a window
     `lag` for the previous bar, and `ref.trading_calendar`'s NYSE sessions for
     `sessions_spanned`.
   - It reads the factor through the adjusted view, per row, and adds **no new
     dependent of `core.adjustment_factor`**: migration 0020's rule, and ADR 0025's
     amendment item 4, which measured the per-row lookup at about 2 seconds a year
     of every security.
   - `LANGUAGE sql STABLE PARALLEL SAFE`, never `SECURITY DEFINER`; it reads only
     `mart` views and `ref`. `EXECUTE` is revoked from `PUBLIC` and granted to
     `fafnir_read`, `fafnir_app` and `fafnir_ops`, as 0053 does. Adding it is a
     grant to every `mart` reader, reviewed as one.
   - The Python read calls it a calendar year at a time through a server-side
     cursor, as `panel_prices` does, and returns a `Panel`.

5. **A lineage block, built by `duk.datasource.db._lineage`.** The relations read;
   the `core.daily_price` source from the highest `ingestion_run_id` and latest
   `loaded_at` among the bars returned, with their count; and the state of
   `core.adjustment_factor` and `core.corporate_action` as a whole, from
   `mart.v_panel_input_state`. norn copies the block into its run manifest.

6. **Served, with the same guard.** `@_served(guard=...)`, so the HTTP API answers a
   small request. The guard estimates securities (6,000 when none are named) times
   sessions, as `panel_prices`' does, and refuses over `API_PANEL_ROWS` (250,000)
   with a message to use a database connection, never a truncated table. Like the
   other panel reads it is not an MCP tool (`fafnir_mcp.tools` exposes none).

## The adjustment caveat

The adjusted prices are under **today's** factors. When a later split or dividend
is loaded, every earlier adjusted level changes. That is acceptable for the
estimators this read serves, and the reason is stated here so no one extends it to
a use where it is not:

- **Within a day**, open, high, low and close are multiplied by the same factor, so
  every ratio among them (high/low, close/open) is the raw ratio, unaffected by any
  factor.
- **Across adjacent days**, a later action multiplies both days by the same further
  factor, so open(t)/close(t−1) does not move when a later action is loaded; an
  action between the two days is in the ratio of their factors, so the overnight
  return is total, as `panel_prices`' return is.
- **Levels are not stable.** A model that uses an adjusted price level (a price
  threshold, a dollar range) must not use this read for it.

Parkinson, Garman–Klass, Rogers–Satchell and Yang–Zhang use only those ratios, in
logs.

## Consequences

- norn reads open, high, low and close for a universe in one call per year, with
  lineage, and `panel_prices` stays as it is.
- One more `mart` function to grant and maintain. It depends on
  `mart.v_daily_price_adjusted`, as `fn_total_return_panel` does; re-typing
  `core.adjustment_factor` would have to recreate both.
- Its speed is measured at VM-A3 against the factor platform's synthetic year. It
  should be close to `panel_prices` less the market cap (about 20 of that read's 34
  to 36 seconds a year); to be confirmed at VM-A3.

## Alternatives considered

- **Add open, high and low to `panel_prices`.** Changes a read fu's M9 depends on,
  and its function's return type, which a running fu would meet. Additive is the
  rule (RV17).
- **Read `duk ph --adj` per security.** Several thousand requests a year of
  history, and no lineage block.
- **Return only within-day ratios, not levels.** Safer against the caveat, but
  Yang–Zhang's overnight term needs the previous close, and a read of ratios is a
  computation `mart` should not own.
- **A set-based factor join by range.** A second dependent of
  `core.adjustment_factor`'s numeric columns, which migration 0020 rules out.
- **Refuse degenerate bars in the read.** The read cannot tell a fund's NAV from
  one trade, so the decision belongs with norn.
