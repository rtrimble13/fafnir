# Schema map: which relation answers what

## Layers

```
landing  →  core  →  mart          ref / ops / meta cross-cut
  raw       truth    read seam     reference / lineage / migrations
```

Provenance flows one direction and everything downstream is rebuildable.
`landing.fmp_raw` holds FMP's immutable payloads; `landing.sharadar_file` ledgers
Sharadar's files on disk; `core` is the constrained
source of truth; `mart` is the read seam (ADR 0009) — **no client outside the
write path reads `core` or `ops` directly**, which is why `duk` names `mart`
throughout.

Two rules about `mart` that matter when you are tempted to add a view:

- **Adding a `mart` view is a grant** to every mart reader — every person, every
  agent, every app. It is a deliberate, reviewed act.
- **Never set `security_invoker = true`** on a `mart` view. Definer rights are the
  mechanism that lets a mart-only role read a core-derived relation; setting it
  silently breaks that, and silently because whoever writes it connects as a role
  that can read `core` anyway.

## Grains

| Relation | Grain |
|---|---|
| `core.security` | one row per listed security (`security_id`; keyed on `(source, symbol)`). `source` is the party that minted it; the FMP loaders feed `source = 'fmp'` rows that no other vendor feeds (`repo.fmp_fed`, ADR 0015); `fafnir vendor feed` moves a feed (#98) |
| `core.symbol_xref` | `(security_id, symbol, valid_from)` — ticker over time |
| `core.daily_price` | `(security_id, trade_date)`, partitioned by year, **raw** |
| `core.corporate_action` | `(security_id, action_type, ex_date, split_kind)`: a share split and a spin factor may share a date (0070) |
| `core.adjustment_factor` | `(security_id, effective_date)` |
| `core.symbol_change` | the durable rename queue; `status` is terminal at `applied`/`ignored`/`dismissed` |
| `ops.ingestion_run` | one row per load |
| `ops.data_quality_flag` | `dq_flag_id`; one per open condition, except `price_*` |
| `ops.load_watermark` | `(source, endpoint, security_id)`; `security_id = 0` means whole-endpoint |
| `ops.operator_override` | `override_id`; one per operator edit, `reason` = `data_error`/`out_of_scope`/`cleanup` |
| `core.vendor_security` | `(vendor, vendor_table, vendor_key)`; a vendor's own master (Sharadar TICKERS), never written into `core.security` |
| `core.security_vendor_xref` | `(vendor, vendor_key, valid_from)`; open = `valid_to IS NULL`; one open link per key and per (security, vendor); `is_feed` = who loads new rows, one per security |
| `core.security_vendor_rejection` | `(security_id, vendor, vendor_key)`; a person's "not this key" (`vendor link reject`), which the linking engine never proposes again |
| `core.vendor_security_event` | `(vendor, vendor_key, event_date, action, contra_ticker)`; listings, delistings, renames, deals from ACTIONS |
| `core.v_security_classification` | (VIEW, #109) per security the sector and industry readers see: Sharadar's names mapped onto fafnir's for a security Sharadar feeds, else `core.security`'s; `attributes_source` says which |
| `core.income_statement`, `core.balance_sheet`, `core.cash_flow_statement` | `(security_id, period_type, fiscal_date, version_no, loaded_at)`; one row per version of a period, per load (ADR 0018). In force at D: `superseded_at IS NULL AND known_from <= D AND (known_to IS NULL OR D < known_to)`. `knowledge_source`: `filed` (the SEC filing), `observed` (a restatement, dated the day fafnir loaded it: SF1 dates none), `estimated`. Share counts are in the share terms of `known_from`; no per-share column (ADR 0019). `extra` is never read by mart. Written by `fafnir ingest fundamentals` (#90): restatements and corrections are flagged `fundamentals_restatement` / `fundamentals_vendor_correction`, once per security and run |
| `ref.statement_line_item` | `(statement, column_name)`; which SF1 indicator fills which column, and its `item_class` (TTM sums a `flow`, takes the latest `stock`) |
| `ops.vendor_correction` | `correction_id`; one per row a higher-ranked vendor replaced (ADR 0015), `old_row` = the replaced row; active = `reverted_at IS NULL` |
| `ops.dq_label` | `label_id`; a label a person stated (`dq label`, `--label`); `security_id` NULL for a cohort (`members`) |
| `landing.fmp_raw` | `raw_id` — endpoint + symbol + `fetched_at` |
| `landing.sharadar_file` | `file_id`; one row per downloaded file (sha256 unique), the file itself on disk under `[sharadar] bulk_dir` |
| `core.economic_series` | `series_id`; one row per FRED series, with its quote convention and `duk yc` tenor (0050) |
| `core.economic_observation` | `(series_id, obs_date, vintage_date)`; a revision is a new vintage, never an update. `vintage_source`: `observed` (fafnir saw it published) or `estimated` (the next weekday, for a backfill) |
| `core.tips_security`, `core.tips_auction` | `cusip`; `(cusip, issue_date)`: each TIPS' terms and its auctions, reopenings included (0078, ADR 0046) |
| `core.tips_reference_cpi` | `index_date`; Treasury's daily reference CPI, from 2008-05-01 |
| `core.tips_price` | `(cusip, price_date)`; Treasury's **actual** prices, only the days whose file was loaded |
| `core.tips_price_estimate`, `core.tips_real_curve` | `(cusip, price_date, known_on)`; `(curve_date, known_on)`: prices **inferred** from the Fed's real yield curve, and the curve. A later version is a new row |
| `landing.edgar_filing_header` | `(cik, accession_no)`; one SEC filing header read, with the SIC code it gives that CIK (0052) |
| `landing.short_interest_file` | `file_id`; one FINRA short interest file, with the file itself in `content` (0077). The only sure copy: never delete a row |
| `landing.short_interest` | `(file_id, line_no)`; its rows, no `security_id` (the mart views match it) |
| `core.security_attribute_snapshot` | `(security_id, snapshot_date)`; a row per change of the five attributes fafnir holds only as of today (0054, ADR 0030) |
| `core.security_classification_history` | `(security_id, scheme, valid_from)`; SIC intervals, inclusive, never overlapping. `knowledge_source`: `filed` or `carried_back` (before the first matched filing; look-ahead, marked) |
| `ref.holdings_fund` | `security_id`; the funds whose holdings are loaded, and the ones that file none (`files_nport` false, the reason in `note`) (0076, ADR 0045) |
| `landing.nport_filing` | `accession_no`; one SEC Form N-PORT filing read: its fund, when it was accepted, and the compressed report for a followed fund |
| `core.fund_identity` | `(security_id, valid_from)`; which SEC fund (`fund_key`) a security is, dated |
| `core.fund_report`, `core.fund_holding` | `accession_no`; `(accession_no, line_no)`. A fund's report and its positions as filed, point in time by `accepted_at`; an amendment is another report. Group by `issuer_key` for issuer exposure |
| `core.issuer_identifier` | `(scheme, identifier)`; the CIK an LEI or a CUSIP's first six characters belongs to |
| `ref.manual_fund` | `security_id`; mutual funds whose prices the operator loads from files (`fafnir fund prices`), as `source = 'operator'` bars. `feed_frozen_on` follows the last NAV, so they are never stale (0079, ADR 0047) |
| `core.fund_mix`, `core.fund_mix_weight` | `fund_mix_id`; `(fund_mix_id, label)`. A fund's published split by `asset_class`, `region`, `country` or `sector`, a fraction of net assets; the highest `fund_mix_id` of a fund, dimension and date is current |
| `ref.industry_map_version`, `ref.industry_map` | `map_version`; `(map_version, scheme, code)`. SIC to Fama-French 49 and model industries; a version never changes |
| `factor.run` | `run_id`; one row per run of `fu` loaded (M6), never deleted. `status` `promoted`, or `superseded` once a later run recomputed every session it held; `manifest` and `inputs` are the run's lineage |
| `factor.current_run` | `(model_id, trade_date)`, NULLs equal: the run current for a model's session; `model_id` NULL is the descriptor set |
| `factor.partition` | `partition_id`; one row per Parquet file in the store, `path` relative to `[factor] store_dir`, with its `sha256`; `is_current` false once its run is superseded |
| `factor.factor_return`, `factor.regression_stat`, `factor.factor_covariance`, `factor.index_level` | `(model_id[, factor_id], trade_date)`, `(index_id, trade_date)`: current values; a recomputing run replaces the row |
| `factor.diagnostic` | per run: `(run_id, model_id, trade_date, scope, name, factor_id)` |
| the factor store (files) | `<store_dir>/exposure/model=<model_id>/year=YYYY/<run_id>.parquet` and `descriptor/year=YYYY/...`; `.staging/` is a load in progress. Read through `factor.partition` only; never edit a file (data_dictionary.md, "The factor store"). `duk factor exposures` reads them, current runs only, under `FAFNIR_FACTOR_STORE` or `[factor] store_dir` |
| `forecast.model_def`, `forecast.series_def`, `forecast.model_series`, `forecast.aggregate_def`, `forecast.asset_class_def` | the forecast registry (0059, ADR 0037): model versions frozen once out of `draft`, one `production` per name; written by `fafnir forecast registry sync` |
| `forecast.run`, `forecast.designated_run`, `forecast.partition` | `run_id`; `(model_id, origin_date)`, NULLs equal (NULL: the realized set): the run a reader gets, with its `provenance`; `partition_id`, one row per Parquet file under `[forecast] store_dir` |
| `forecast.param`, `forecast.aggregate_state`, `forecast.aggregate_forecast`, `forecast.cma`, `forecast.asset_class_covariance`, `forecast.aggregate_target`, `forecast.pending_target`, `forecast.accuracy`, `forecast.diagnostic` | the forecast platform's small results, targets and accuracy (data_dictionary.md, "Schema: forecast"); empty until the loader (VM-A7) |
| `meta.schema_migration` | `version` |

**What landing actually keeps.** `landing.fmp_raw` holds the payloads for prices,
dividends, splits, both corporate-action calendars and symbol changes, and from
v1.5.0 the delisted sweep's (`delisted-companies`, one row per run, `symbol` NULL).
It does **not** hold `stock-list` (the screener), and no delisted payload before
v1.5.0. So the screener cannot be audited after the fact, and **a join against
landing for a screener question, or a delisting before v1.5.0, returns nothing and
looks like a finding**. On 2026-09-10 that
produced a confident "173/173 off-screener" that was an artefact of the missing
rows. To ask whether the screener still lists a name, read
`core.security.updated_at`, which the nightly load stamps.

`landing.sharadar_file` is different again: it is a **ledger, not the data**. Each row
names a file under `[sharadar] bulk_dir` (`path` is relative to it), and the rows are
in that file, not in the database. So a question about what Sharadar said is
answered by reading the file (`fafnir.sources.sharadar_files.iter_rows`), and a
ledger row whose `status` is `deleted` has nothing behind it, and nor has one whose
file is missing after a restore. `deleted` is the nightly prune's mark: the file is
gone, and the row stays as the lineage of the loads that read it. A `kind = 'delta'` row is a nightly slice (#98): a plain
`<sha256>.csv` of the price rows stamped on or after `filters->>'lastupdated.gte'`.
The last one the nightly applied is in the `prices:nightly` run's `params.through`.

## The mart seam

| Relation | What it is | Live or lagged |
|---|---|---|
| `mart.v_daily_price_raw` | unadjusted OHLCV, as traded | live |
| `mart.v_daily_price_adjusted` | split/dividend adjusted, point-in-time stable | live |
| `mart.v_symbol_lookup` | ticker → `security_id` over time (passthrough of `symbol_xref`) | live |
| `mart.v_security_profile` | descriptive facts, one row per security; sector and industry the feeding vendor's, market cap and beta the vendor snapshot (#109) | **live** |
| `mart.security_latest` | the screening contract; `duk ls` and `screen_securities` filter it to actively trading unless asked (#79). Since #109: the feeding vendor's classification, market cap and beta derived where they can be | **materialized, lagged** |
| `mart.v_security_attributes` | what the screener shows, with `attributes_source`, `market_cap_source`/`_as_of`, `beta_source`/`_as_of`/`_returns` (#109) | live, but **computes every beta when read**: query `security_latest` for screens |
| `mart.fn_security_betas(as_of)` | per security, a year of daily adjusted returns regressed on SPY's, from 120 or more (#109) | live |
| `mart.v_security_price_coverage` | span, bar count, close range, zero-volume bars | live — **use this, not a per-security probe** |
| `mart.v_security_action_summary` | split/dividend counts and boundaries, factor state | live |
| `mart.v_corporate_action` | splits and dividends, one row per event (passthrough of `corporate_action`, no lineage) | live |
| `mart.v_security_lifecycle` | first/last trade date, who minted it, and for a dead security the vendor's terminal event and acquirer (#79) | live |
| `mart.v_*_versions` (income, balance sheet, cash flow) | every version of every period, both timelines; no `extra`, no vendor key (#95) | live |
| `mart.fn_statements_as_of(as_of [, load_as_of])` | per security and period type, the latest period in force at `as_of`, three statements joined on `fiscal_date`; the two-axis form reproduces a past load | live — **the backtest read** |
| `mart.fn_fundamentals_ttm(as_of)` | TTM per quarter-end: flows over four contiguous quarters or NULL, stocks at the latest quarter, `known_from` the latest constituent | live |
| `mart.v_statements_current`, `mart.v_fundamentals_ttm` | the two functions as of today: screening, **not backtests** | live |
| `mart.fn_fundamental_panel(dates[], lag)`, `mart.fn_fundamental_snapshot(as_of, lag)` | the factors at any dates, or one: basis TTM or fiscal year as known then, prices that day, one row per security that traded that week (#100) | live |
| `mart.fundamental_panel` | the same at each month-end from 1998; sector and industry are **today's** | **materialized, lagged** |
| `mart.fn_daily_market_cap(ids[], start, end)` | every raw bar's market cap: the count in force in the day's terms × SF1's share factor, with the balance sheet behind it (0042) | live — **market cap over time** |
| `mart.v_share_factor_versions` | SF1's `sharefactor` per income version, the one key of `extra` mart reads (0042) | live |
| `mart.v_industry_fundamentals` | the panel by sector and by industry per month-end: counts and quartiles; groups under three suppressed (#101) | live over the panel, so **as lagged as it** |
| `mart.security_fundamentals_latest` | each security's factors as of the last refresh, with symbol and name; screens opt into it by joining on `security_id` (#101) | **materialized, lagged** |
| `mart.v_security_dq_open` | open flags: counts, keys, dates — **never `detail`** | live |
| `mart.v_treasury_rate`, `mart.v_treasury_rate_vintage` | Treasury rates from FRED, percent per annum: the latest vintage of each observation, and every vintage (0050, ADR 0027) | live |
| `mart.v_tips_security`, `mart.v_tips_auction`, `mart.v_tips_reference_cpi`, `mart.v_tips_price`, `mart.v_tips_price_estimate` | the TIPS tables, for `duk tips` (0078). Take the latest `known_on` of an estimate, and never call one a quote | live |
| `mart.v_fund_mix` | funds' splits with their shares, for `duk fund mix` (0079). Filter on `is_current` | live |
| `mart.fn_treasury_rate_as_of(as_of)` | the curve as known on a date: nothing published after it | live — **the backtest read** |
| `mart.fn_risk_free(start, end)` | per NYSE session, the 3-month bill rate published before it and the session's return; `rate_carried` marks an old rate, NULL means none was published | live |
| `mart.v_treasury_rate_state` | per series, what it holds and the load behind it | live |
| `mart.v_classification_history` | each security's SIC intervals (0052, ADR 0028) | live |
| `mart.fn_classification_as_of(as_of, map_version)` | per security, the code in force on a date, and its industries in a map version; no `valid_to` (known only later) | live — **the backtest read** |
| `mart.v_classification_state`, `mart.v_industry_map_version` | the history's size and last load; the map versions and their provenance | live |
| `mart.v_security_cik` | each security's CIK, the classification loader's rule (0054, ADR 0030) | live |
| `mart.v_security_filing` | every landed EDGAR header, per security its CIK belongs to: what `panel_filings` reads (0054) | live |
| `mart.v_security_attribute_snapshot` | exchange, vendor category, trading currency, fund flags, recorded as they change (0054) | live; history only from the first snapshot |
| `mart.v_short_interest`, `mart.v_short_interest_versions` | FINRA short interest matched to securities: the latest version of each settlement date, and every version (0077) | live; filter on `settlement_date` or `symbol` |
| `mart.fn_short_interest_as_of(as_of)` | the same as known on a date: nothing published after it | live — **the backtest read** |
| `mart.fn_total_return_panel(start, end, ids)` | per security and bar: raw and adjusted close, total return from the previous bar, `sessions_spanned`, market cap (0053, ADR 0025) | live — **the bulk price read**; a year of everything is tens of seconds |
| `mart.fn_bars_panel(start, end, ids)` | per security and bar: adjusted open, high, low and close, the previous bar's adjusted close and `sessions_spanned` (`fn_total_return_panel`'s previous bar), `ohlc_degenerate` for a bar with no range (0056, ADR 0041) | once migration 0056 is applied (fafnir 3.23.0); what `duk panel bars` reads |
| `mart.v_daily_price_lineage` | each bar's raw close and volume with the run that wrote it (0053) | live |
| `mart.v_statement_item_versions` | every statement version, one row per line item, NULLs kept (0053) | live — filter on `statement` and `item` |
| `mart.v_security_universe` | lifecycle events, share-class role and today's attributes as `*_current` (0053) | live |
| `mart.v_factor_*` (0049) | the factor registry, runs, factor returns, regression statistics, covariance (packed), index levels, diagnostics, the current files and the current run per session: what `duk factor` reads | live |
| `mart.v_factor_model_config` | each model version's full configuration as published; `config.artifact` declares how each style's transformed exposure is served (0055, M7) | live |
| `mart.v_forecast_*` (0059) | the forecast registry, runs, designated run per origin, current files, aggregate and asset-class forecasts, CMAs, covariance, targets, accuracy, diagnostics: what `duk forecast` will read (VM-A9) | once migration 0059 is applied (fafnir 3.27.0); empty until the loader |
| `mart.v_panel_input_state` | per fact table, its highest run, latest load and size: what a bulk read's lineage reports (0053, 0063) | live — reads only the tables it names; since 0063 the maxima are index probes and the counts index-only scans |

**`core.daily_price` is partitioned by year.** A per-security probe of it —
`min`/`max(trade_date)`, a bar count, a median — touches every partition and hits
the role's `statement_timeout`. Two ways round it, in order of preference: read
`mart.v_security_price_coverage`, which already holds first and last trade date,
bar count and zero-volume bars; or bound the query with `trade_date >= …` so the
planner can prune. An unbounded median volume times out; the same query with a
date bound returns.

The resolution ladder is **in the client**, not in `v_symbol_lookup` (which is a
passthrough, deliberately not a resolver): live ticker → primary symbol →
historical ticker. It is stated in `fafnir.db.repository.resolve_security_id` and
copied once, with a comment, in `duk.datasource.db`. **Do not add a third copy.**

## Privilege tiers

| Role | Reads | Writes |
|---|---|---|
| `fafnir_ingest` | everything | `landing`, `core`, `ref`, `ops` |
| `fafnir_read` | `core`, `mart`, `ref` | — |
| `fafnir_app` | `mart`, `ref` | — |
| `fafnir_ops` | `core`, `mart`, `ref`, `ops`, `landing`, `meta` | — |

`fafnir_ops` (migration 0021, ADR 0010) is the agent read tier. The agent holds
**no** writable role: mutations run the `fafnir` CLI as `fafnir_ingest` via
`sudo -u fafnir`. Per-person and per-agent login roles are members of these
groups and are deployment facts, not migrations.

The vendor identity tables (0031, and the rejections of 0032) are `core`, so they follow the tiers above:
`fafnir_read` and `fafnir_ops` read them, and `fafnir_app` does not, because no mart
view exposes them yet (#79). To see which Sharadar key a security is, or who feeds it:
`SELECT vendor, vendor_key, valid_from, valid_to, is_feed FROM
core.security_vendor_xref WHERE security_id = …`.

## Which vendor, for what

Questions about the vendors are answered on the ops tier (ADR 0009 keeps `source`
out of the marts):

| Question | Relation |
|---|---|
| Who wrote this bar or action | `core.daily_price.source`, `core.corporate_action.source` |
| Who minted this security | `core.security.source` |
| Who loads its next bar | the open link with `is_feed` in `core.security_vendor_xref`; none means FMP, for what FMP minted (`repo.fmp_fed`) |
| When the feed moved, and who moved it | `ops.ingestion_run` with `endpoint = 'feed'`: `started_at`, `params.by`, `params.changed` |
| Which night runs (FMP's or Sharadar's) | `fafnir config get primary_price_vendor`, or the `Primary` line of `fafnir status` |
| What the Sharadar night did | `ops.ingestion_run` with `source = 'sharadar'`: `delta:*`, `prices:nightly` (`params.counts`, `params.through`), `universe`, `actions` |
| Which Sharadar files landed | `landing.sharadar_file` (MCP `sharadar_files`) |
| Which FMP bar a Sharadar correction replaced | `ops.vendor_correction.old_row` |

A security's series can change vendor at the cutover date: data-semantics.md §25.

## Useful joins

```sql
-- flag → security → the bar it is about
SELECT s.primary_symbol, f.check_name, f.record_key, f.detail
  FROM ops.data_quality_flag f JOIN core.security s USING (security_id)
 WHERE f.resolved_at IS NULL;

-- flag → the load that wrote it
SELECT f.check_name, r.endpoint, r.status, r.started_at, r.error_message
  FROM ops.data_quality_flag f
  JOIN ops.ingestion_run r USING (ingestion_run_id)
 WHERE f.resolved_at IS NULL;

-- a security's coverage, actions and open flags in one row
SELECT p.symbol, c.first_trade_date, c.last_trade_date, c.bar_count,
       a.split_count, a.dividend_count,
       (SELECT count(*) FROM mart.v_security_dq_open d
         WHERE d.security_id = p.security_id) AS open_flags
  FROM mart.v_security_profile p
  LEFT JOIN mart.v_security_price_coverage c USING (security_id)
  LEFT JOIN mart.v_security_action_summary a USING (security_id)
 WHERE p.symbol = 'AAPL';
```
