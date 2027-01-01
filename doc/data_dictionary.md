# Fafnir Data Dictionary

Every schema, table, view, materialized view and function fafnir stores or serves,
with its **grain**, **source**, **units**, **adjustment status** and **update
cadence**. This is the contract between the warehouse and everything that reads it.

It describes the schema at migration **0048** (`split_kind`), and the objects of
migrations 0049, 0050, 0052, 0054, 0056, 0057, 0058, 0059 and 0060 where its sections name them. It was
checked against the live catalog at 0040 (`pg_class`, `pg_attribute`,
`pg_constraint`, `pg_index`, `pg_proc`, the view definitions and the column comments)
on 2026-10-31; 0041 adds calendar rows and changes no object. 0042's to 0048's objects
are described from the migrations and their tests, and 0057's
([economic indicators](#economic-indicators-migration-0057-adrs-00310032)) from the
migration and a test database's column comments, as are 0058's
([the indicator reads](#economic-indicators-views-and-functions)). A migration that adds, drops or re-types a column updates this file in
the same pull request: the PR template's first box.

Conventions:
- Money/prices are exact `NUMERIC` — never floating point. The factor panel's ratios
  are the one deliberate exception (`double precision`, see
  [the factor panel](#the-factor-panel-materialized-view-and-functions)).
- Temporal columns are suffixed by meaning:
  - `*_date` is the observation;
  - `loaded_at`, `computed_at`, `fetched_at`, `created_at` and `updated_at` are
    process time;
  - `valid_from`/`valid_to` and `known_from`/`known_to` are the knowledge interval.
- "Adjustment status" states whether price values are **raw** (unadjusted) or
  **adjusted** (split/dividend back-adjusted).
- A `source` column says **who supplied the row**: `fmp`, `sharadar`, or `operator`
  for a row a person wrote through the CLI. ADR 0015 also reserves `tiingo`, and the
  vendor tables' CHECKs allow it, but Tiingo was not adopted (2026-10-30) and no row
  carries it. Only the statement tables constrain `source` with a CHECK. Everywhere
  else the value is the loader's.
- **Vendor text is data.** `company_name`, `core.company_profile.description` and the
  vendor master's names are third-party strings, stored as sent.

---

## Inventory

Nine schemas: the eight below plus `public`, which holds only the `pg_stat_statements`
extension's two views and three functions (query statistics, no fafnir data). Row
counts are as of 2026-10-31, to give the scale: exact where a section below quotes a
count, the planner's estimate otherwise. They are not maintained.

| Relation | Kind | Grain | Written by | ≈ rows |
|---|---|---|---|---|
| [`core.security`](#coresecurity--security-master) | table | `security_id` | security-master loads, `vendor mint-delisted`, `security split-history` | 33.9k |
| [`core.symbol_xref`](#coresymbol_xref--ticker-history--cross-reference) | table | `(symbol, valid_from)` | security-master loads, renames | 40.2k |
| [`core.symbol_change`](#coresymbol_change--applied-ticker-renames) | table | `symbol_change_id` | `ingest symbol-changes`, `ingest sharadar-universe` | 243 |
| [`core.company_profile`](#corecompany_profile--long-form-description) | table | `security_id` | `ingest securities --enrich` | 20.6k |
| [`core.daily_price`](#coredaily_price--raw-daily-ohlcv---primary-fact) | partitioned table | `(security_id, trade_date)` | price loaders, `prices shift\|rescale\|unadjust-fund` | ≈ 99M |
| [`core.security_price_span`](#coresecurity_price_span--each-securitys-first-and-last-trade-date) | table | `security_id` | triggers on `core.daily_price` (0072) | ≈ 34.7k |
| [`core.corporate_action`](#corecorporate_action--splits--cash-dividends) | table | `(security_id, action_type, ex_date, split_kind)` | action loaders, `actions add\|redate` | 931k |
| [`core.adjustment_factor`](#coreadjustment_factor--derived-back-adjustment-factors) | table | `(security_id, effective_date)` | `fafnir adjust` | 894k |
| [`core.vendor_security`](#corevendor_security--a-vendors-own-security-master-grain-vendor-vendor_table-vendor_key) | table | `(vendor, vendor_table, vendor_key)` | `ingest sharadar-master` | 61.2k |
| [`core.security_vendor_xref`](#coresecurity_vendor_xref--fafnirs-security--a-vendors-key-over-time-grain-vendor-vendor_key-valid_from) | table | `(vendor, vendor_key, valid_from)` | `vendor link`, `vendor mint-delisted`, minting | 27.5k |
| [`core.security_vendor_rejection`](#coresecurity_vendor_rejection--this-security-is-not-that-key-0032-63-grain-security_id-vendor-vendor_key) | table | `(security_id, vendor, vendor_key)` | `vendor link reject` | 0 |
| [`core.vendor_security_event`](#corevendor_security_event--a-vendors-lifecycle-events-grain-vendor-vendor_key-event_date-action-contra_ticker) | table | `(vendor, vendor_key, event_date, action, contra_ticker)` | `ingest sharadar-master` | 154k |
| [`core.income_statement`, `core.balance_sheet`, `core.cash_flow_statement`](#coreincome_statement-corebalance_sheet-corecash_flow_statement) | tables | `(security_id, period_type, fiscal_date, version_no, loaded_at)` | `ingest fundamentals` | 1.29M, 1.04M, 1.22M |
| [`core.economic_series`, `core.economic_observation`](#economic-series-migration-0050-adr-0027) | tables | `series_id`; `(series_id, obs_date, vintage_date)` | migration 0050; `ingest rates` | 12 series; observations not counted here |
| [`core.tips_security`, `core.tips_auction`, `core.tips_reference_cpi`, `core.tips_price`, `core.tips_real_curve`, `core.tips_price_estimate`](#tips-migration-0078-adr-0046) | tables | `cusip`; `(cusip, issue_date)`; `index_date`; `(cusip, price_date)`; `(curve_date, known_on)`; `(cusip, price_date, known_on)` | `ingest tips`; `ingest tips-prices`; `ingest tips-estimates` | not loaded yet; 110 issues, 272 auctions and about 224,000 estimates on 2026-12-31 |
| [`core.indicator_series` and its records, `core.indicator_vintage`, `landing.economic_payload`](#economic-indicators-migration-0057-adrs-00310032) | tables | `indicator_id`; a vintage per `(indicator_id, obs_date, realtime_start, derivation_version)` | `indicators sync`; `ingest indicators`, `indicators backfill` and `indicators calendar` (EI-3) | none: created by 0057 |
| [`core.nber_turn_announcement`, `core.nber_turn_event`](#corenber_turn_announcement) | tables | `(turn_month, turn_type)`; `event_id` | `indicators nber-sync` | none loaded; the reviewed file lists 69 turns (12 announced, 57 stated) |
| [`core.security_classification_history`](#classification-history-migration-0052-adr-0028) | table | `(security_id, scheme, valid_from)` | `ingest classification` | not loaded yet |
| [`landing.edgar_filing_header`](#classification-history-migration-0052-adr-0028) | table | `(cik, accession_no)` | `ingest classification` | not loaded yet |
| [`core.fund_identity`, `core.fund_report`, `core.fund_holding`, `core.issuer_identifier`](#fund-holdings-migration-0076-adr-0045) | tables | `(security_id, valid_from)`; `accession_no`; `(accession_no, line_no)`; `(scheme, identifier)` | `ingest holdings` | not loaded yet |
| [`landing.nport_filing`](#fund-holdings-migration-0076-adr-0045) | table | `accession_no` | `ingest holdings` | not loaded yet |
| [`ref.holdings_fund`](#fund-holdings-migration-0076-adr-0045) | table | `security_id` | `holdings funds add\|remove` | empty until the operator lists the funds |
| [`ref.manual_fund`](#funds-loaded-by-hand-migration-0079-adr-0047) | table | `security_id` | `fund add\|remove` | empty until the operator adds one |
| [`core.fund_mix`, `core.fund_mix_weight`](#funds-loaded-by-hand-migration-0079-adr-0047) | tables | `fund_mix_id`; `(fund_mix_id, label)` | `fund mix`; `fund delete-mix` | empty until the operator loads one |
| [`ref.industry_map_version`, `ref.industry_map`](#classification-history-migration-0052-adr-0028) | tables | `map_version`; `(map_version, scheme, code)` | `classification map load` | none loaded |
| [`core.security_attribute_snapshot`](#attribute-snapshot-migration-0054-adr-0030) | table | `(security_id, snapshot_date)` | `ingest attribute-snapshot` | not run yet |
| [`landing.short_interest_file`, `landing.short_interest`](#short-interest-migration-0077) | tables | `file_id`; `(file_id, line_no)` | `ingest short-interest` | not loaded yet; 216 files and 4.1M rows on 2026-12-31 |
| [`core.v_security_classification`](#corev_security_classification--the-classification-readers-see-view) | view | `security_id` | — | — |
| [`mart.v_daily_price_raw`](#martv_daily_price_raw--unadjusted-ohlcv-view) | view | `(security_id, trade_date)` | — | — |
| [`mart.v_daily_price_adjusted`](#martv_daily_price_adjusted--adjusted-ohlcv-view) | view | `(security_id, trade_date)` | — | — |
| [`mart.v_symbol_lookup`](#martv_symbol_lookup--ticker--security_id-view) | view | `(symbol, valid_from)` | — | — |
| [`mart.v_security_profile`](#martv_security_profile--descriptive-profile-view) | view | `security_id` | — | — |
| [`mart.v_security_price_coverage`](#martv_security_price_coverage--what-is-held-per-security-view) | view | `security_id` with bars | — | — |
| [`mart.v_security_action_summary`](#martv_security_action_summary--corporate-actions-per-security-view) | view | `security_id` with actions | — | — |
| [`mart.v_corporate_action`](#martv_corporate_action--corporate-actions-one-row-per-event-view) | view | `(security_id, action_type, ex_date)` | — | — |
| [`mart.v_security_lifecycle`](#martv_security_lifecycle--when-a-security-traded-and-why-it-stopped-view) | view | `security_id` | — | — |
| [`mart.v_income_statement_versions`, `_balance_sheet_`, `_cash_flow_statement_`](#the-statements-point-in-time-views-and-functions) | views | the core table's | — | — |
| [`mart.v_statements_current`, `mart.v_fundamentals_ttm`](#the-statements-point-in-time-views-and-functions) | views | `(security_id, period_type)`; `(security_id, fiscal_date)` | — | — |
| [`mart.fundamental_panel`](#the-factor-panel-materialized-view-and-functions) | materialized view | `(security_id, as_of_date)` | `db refresh-marts` | 1.83M |
| [`mart.v_share_factor_versions`](#daily-market-cap-function-and-view) | view | `core.income_statement`'s | — | — |
| [`mart.v_industry_fundamentals`](#martv_industry_fundamentals--the-panel-by-sector-and-industry-view) | view | `(group_level, as_of_date, sector_name, industry_name)` | — | — |
| [`mart.security_fundamentals_latest`](#martsecurity_fundamentals_latest--each-securitys-factors-now-materialized-view) | materialized view | `security_id` | `db refresh-marts` | 5.4k |
| [`mart.v_security_dq_open`](#martv_security_dq_open--open-dq-flags-per-security-view) | view | open `dq_flag_id` with a security | — | — |
| [`mart.v_dq_flag_bar`](#data-quality-flags-on-bars-view-function) | view | `dq_flag_id` on a bar, open or resolved | — | — |
| [`mart.security_latest`](#martsecurity_latest--screening-snapshot-materialized-view) | materialized view | `security_id` | `db refresh-marts` | 33.9k |
| [`mart.v_treasury_rate`, `mart.v_treasury_rate_vintage`, `mart.v_treasury_rate_state`](#treasury-rates-views-and-functions) | views | `(series_code, obs_date)`; `(series_code, obs_date, vintage_date)`; `series_code` | — | — |
| [`mart.v_tips_security`, `mart.v_tips_auction`, `mart.v_tips_reference_cpi`, `mart.v_tips_price`, `mart.v_tips_price_estimate`, `mart.v_tips_state`, `mart.fn_tips_index_ratio`](#tips-views-and-function) | views and a function | their tables' | — | — |
| [`mart.v_fund_mix`, `mart.v_fund_mix_state`](#martv_fund_mix-martv_fund_mix_state--funds-splits-views) | views | `(fund_mix_id, label)`; relation | — | — |
| [`mart.v_indicator_*`, `mart.v_nber_turn_announcement`, `mart.fn_indicator_*`](#economic-indicators-views-and-functions) | views and functions | see the section | — | — |
| [`mart.v_security_attributes`](#martv_security_attributes--the-screeners-attributes-by-precedence-view) | view | `security_id` | — | — |
| [`mart.v_daily_price_lineage`, `mart.v_statement_item_versions`, `mart.v_security_universe`, `mart.v_panel_input_state`](#the-bulk-panel-reads-views-and-function) | views | see the section | — | — |
| [`mart.v_short_interest`, `mart.v_short_interest_versions`, `mart.v_short_interest_file`](#short-interest-views-and-functions) | views | a row of a file; `file_id` | — | — |
| [`ref.exchange`](#refexchange--grain-exchange_code) | table | `exchange_code` | seed `0001_exchanges.sql` | 8 |
| [`ref.tracked_symbol`](#reftracked_symbol--declared-universe-grain-source-symbol) | table | `(source, symbol)` | `track add\|rm` | 7 |
| [`ref.sector`, `ref.industry`](#refsector--refindustry--the-sector-and-industry-names) | tables | `sector_id`; `industry_id` | security-master loads | 11; 111 |
| [`ref.statement_line_item`](#refstatement_line_item--the-fundamentals-taxonomy-grain-statement-column_name) | table | `(statement, column_name)` | migration 0035 | 58 |
| [`ref.trading_calendar`](#reftrading_calendar--grain-exchange_code-trade_date) | table | `(exchange_code, trade_date)` | `db seed`, the nightly horizon | 49.1k |
| [`ops.ingestion_run`](#opsingestion_run--lineage-grain-ingestion_run_id) | table | `ingestion_run_id` | every load and every operator edit | 635 |
| [`ops.data_quality_flag`](#opsdata_quality_flag--quarantineanomaly-queue-grain-dq_flag_id) | table | `dq_flag_id` | the loaders, `dq run`, dorq | 1.56M |
| [`ops.load_watermark`](#opsload_watermark--incremental-marks-grain-source-endpoint-security_id) | table | `(source, endpoint, security_id)` | the loaders, dorq | 128k |
| [`ops.operator_override`](#opsoperator_override--operator-corrections-grain-override_id) | table | `override_id` | `actions`, `prices`, `security split-history` | 343k |
| [`ops.split_kind_change`](#opssplit_kind_change--split-kinds-changed-grain-change_id) | table | `change_id` | `actions kind\|mark-spins` | — |
| [`ops.security_cik_change`](#opssecurity_cik_change--master-ciks-a-person-set-grain-change_id) | table | `change_id` | `security set-cik` | — |
| [`ops.vendor_correction`](#opsvendor_correction--rows-one-vendor-replaced-grain-correction_id) | table | `correction_id` | `vendor correct` | 704k |
| [`ops.dq_label`](#opsdq_label--labels-a-person-stated-grain-label_id) | table | `label_id` | `dq label`, `dq accept\|resolve --label` | 129 |
| [`ops.api_key`](#opsapi_key--keys-of-the-http-api-grain-key_id) | table | `key_id` | `fafnir api key create\|revoke` | — |
| [`ops.dq_audit_cycle`, `ops.dq_audit_item`](#opsdq_audit_cycle-opsdq_audit_item--audit-cycles-grain-cycle_id-cycle_id-item_no) | tables | `cycle_id`; `(cycle_id, item_no)` | `dq sample --domain`, `dq audit verdicts` | — |
| [`landing.fmp_raw`](#landingfmp_raw--raw-immutable-payloads-grain-raw_id) | table | `raw_id` | the FMP loaders | 915k (6.2 GB) |
| [`landing.sharadar_file`](#landingsharadar_file--the-sharadar-file-ledger-grain-file_id) | table | `file_id` | `source sharadar-bulk\|delta\|prune` | 34 |
| [`meta.schema_migration`](#metaschema_migration--migration-bookkeeping-grain-version) | table | `version` | `db migrate` | 40 |
| [`factor.factor_def`, `factor.model_def`, `factor.model_factor`, `factor.index_def`](#the-registry-factorfactor_def-factormodel_def-factormodel_factor-factorindex_def) | tables | `factor_id`; `model_id`; `(model_id, factor_id)`; `index_id` | `factor registry sync` | 0 (0049; nothing loaded yet) |
| [`factor.run`, `factor.current_run`, `factor.partition`](#the-run-record-factorrun-factorcurrent_run-factorpartition) | tables | `run_id`; `(model_id, trade_date)`; `partition_id` | `factor load` (M6) | 0 |
| [`factor.factor_return`, `factor.regression_stat`, `factor.factor_covariance`, `factor.index_level`, `factor.diagnostic`](#the-results-factorfactor_return-factorregression_stat-factorfactor_covariance-factorindex_level-factordiagnostic) | tables | see the section | `factor load` (M6) | 0 |
| [`mart.v_factor_*`](#the-factor-platforms-views-views) | views (11) | the factor table's | — | — |
| [`forecast.model_def`, `forecast.series_def`, `forecast.model_series`, `forecast.aggregate_def`, `forecast.asset_class_def`](#the-registry-forecastmodel_def-forecastseries_def-forecastmodel_series-forecastaggregate_def-forecastasset_class_def) | tables | `model_id`; `series_id`; `(model_id, series_id)`; `aggregate_id`; `asset_class_id` | `forecast registry sync` | 0 (0059; nothing loaded yet) |
| [`forecast.run`, `forecast.designated_run`, `forecast.partition`](#the-run-record-forecastrun-forecastdesignated_run-forecastpartition) | tables | `run_id`; `(model_id, origin_date)`; `partition_id` | `forecast load` (VM-A7) | 0 |
| [`forecast.param`, `forecast.aggregate_state`, `forecast.aggregate_forecast`, `forecast.cma`, `forecast.asset_class_covariance`](#the-small-results-forecastparam-forecastaggregate_state-forecastaggregate_forecast-forecastcma-forecastasset_class_covariance) | tables | see the section | `forecast load` (VM-A7) | 0 |
| [`forecast.aggregate_target`, `forecast.pending_target`, `forecast.accuracy`, `forecast.diagnostic`](#targets-and-accuracy-forecastaggregate_target-forecastpending_target-forecastaccuracy-forecastdiagnostic) | tables | see the section | `forecast load` (VM-A8) | 0 |
| [`mart.v_forecast_*`](#the-forecast-platforms-views-views) | views (16) | the forecast table's | — | — |

The mart functions are `mart.fn_statements_as_of` (two forms),
`mart.fn_fundamentals_ttm`, `mart.fn_fundamental_panel`,
`mart.fn_fundamental_snapshot`, `mart.fn_ratio`, `mart.fn_growth`,
`mart.fn_security_betas`, `mart.fn_daily_market_cap`,
`mart.fn_total_return_panel`, `mart.fn_bars_panel`, `mart.fn_dq_flags_panel`,
`mart.fn_short_interest_schedule` and `mart.fn_short_interest_as_of`, described with the views they serve.

## Roles and privileges

| Role | Schemas it can use | Reads | Writes |
|---|---|---|---|
| `fafnir_ingest` | all eight | everything | `landing`, `core`, `ref`, `ops` (0001's default privileges), `factor` (0049's) and `forecast` (0059's). `meta` and the mart objects belong to the role that runs the migrations. |
| `fafnir_read` | `core`, `mart`, `ref` | the same | — |
| `fafnir_app` | `mart`, `ref` | the same | — |
| `fafnir_ops` | all eight | everything (SELECT only; the agent tier, migration 0021, ADR 0010) | — |

- **`mart` is the read seam** ([ADR 0009](adr/0009-mart-is-the-read-seam.md)). Its
  views run with their owner's rights, so `fafnir_app` reads core-derived data without
  any grant on `core`. A `mart` view must never set `security_invoker = true`. Adding
  one is a grant to every reader.
- **The mart functions** run with their caller's rights. They read only mart views,
  so the same holds. EXECUTE is granted to `fafnir_read`, `fafnir_app` and
  `fafnir_ops`, and revoked from PUBLIC.
- **`factor` is written by `fafnir_ingest` and read by `fafnir_ops`; nobody else
  reads it directly** (migration 0049, [ADR 0024](adr/0024-factor-storage-postgres-and-parquet.md)).
  `fafnir_read` and `fafnir_app` have no USAGE on the schema and read it through
  `mart.v_factor_*`. `fafnir_ingest` cannot create objects in it.
- **`forecast` is written by `fafnir_ingest` and read by `fafnir_ops`; nobody else
  reads it directly** (migration 0059, [ADR 0038](adr/0038-forecast-storage.md)), as
  `factor` is. `fafnir_read` and `fafnir_app` (norn's `norn_app` is a member) have no
  USAGE on the schema and read it through `mart.v_forecast_*`. `fafnir_ingest`
  cannot create objects in it.
- **Login roles.** Per-person and per-agent login roles are members of these groups.
  They are deployment facts, not migrations.
- **`ops.api_key` is the exception in `ops`.** `fafnir_ops` does not read it
  (migration 0046 revokes it), and the one role that does besides `fafnir_ingest` is
  the login role the HTTP API serves as: a member of `fafnir_app` that the install
  grants `SELECT` on this table alone ([ADR 0021](adr/0021-http-api-and-api-keys.md)).

---

## Schema: `core`

### `core.security` — security master
**Grain:** one row per minted `security_id`. **Source:** Sharadar's TICKERS and
ACTIONS: since the cutover its renames, delistings and new listings (#93), and the
dead issuers it minted (#71). Then FMP's `company-screener` (`stock-list` /
`etf-list` for the unfiltered universes; + `profile` enrichment) for what FMP minted
before it. **Cadence:** nightly, by `ingest
sharadar-universe` in Sharadar mode and `ingest securities` in FMP mode; profile
fields on enrichment.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT IDENTITY PK | Surrogate identity. Join all facts on this. |
| `primary_symbol` | TEXT NOT NULL | Current/best-known ticker. **Not** an identifier. |
| `company_name` | TEXT | |
| `asset_type` | TEXT CHECK | `equity` / `etf` / `fund` / `other`. |
| `exchange_code` | TEXT → ref.exchange | Current listing venue. Mutable; **not** part of identity — a venue transfer keeps the `security_id`. |
| `sector_id` | INT → ref.sector | Set during profile enrichment. |
| `industry_id` | INT → ref.industry | Set during profile enrichment. |
| `currency` | TEXT | Default `USD`. |
| `country` | TEXT | |
| `cik` / `isin` / `cusip` | TEXT | External identifiers (nullable). Populated from the vendor profile, so a security never profiled carries none. A lookup key for `duk ph cik:51143` / `duk ls cusip:459200101`, matched on a normalised form (zero-padding, case and grouping ignored) and indexed as such by migration 0023. Not unique: one CIK covers every share class of an issuer. **`cik` and `company_name` keep the values the security was minted with**: for an FMP-minted security Sharadar now feeds, FMP's, which can name another registrant (355 on 2026-12-06; XTER's master CIK is Karman Line Acquisition Corp.'s). The CIK fafnir reads is the Sharadar row's, else this one (`repository.security_identities`, #319): classification, the audit worksheet and the statement sample use it, and `security_cik_conflict` flags where the two differ. A person corrects it with `fafnir security set-cik` (0073), recorded in `ops.security_cik_change`; the security-master load and a cross-vendor merge then keep it. |
| `is_actively_trading` | BOOLEAN NOT NULL | Default TRUE. False for delisted/inactive. The vendor's view, copied by the nightly load: it is not evidence that a listed security stopped trading (FMP called ET inactive the week it moved to TXSE), so the nightly universes also poll a listed row with a bar in the last 30 days (ADR 0014). |
| `is_etf` / `is_fund` | BOOLEAN NOT NULL | The vendor's flags (default FALSE), independent of `asset_type`. **Every fund is stored `asset_type = 'equity'` with `is_fund = true`** (5,657 rows on 2026-10-31; none carries `asset_type = 'fund'`). The price loader treats a security as NAV-priced when `asset_type = 'fund'`, or `is_fund` and `asset_type <> 'etf'` (`daily_price._is_nav_priced`). It then reads a bar with no volume as a NAV strike: a closed-end fund with real volume is still a session. |
| `ipo_date` | DATE | |
| `market_cap_usd` | NUMERIC(24,2) | The vendor's market-cap snapshot: FMP's `company-screener`, refreshed by each FMP security-master load (moved here from `core.company_profile` by migration 0010), and frozen since the cutover for the securities Sharadar feeds. **Not history**: never use it in a backtest. `mart.v_security_attributes` derives its own where SF1 holds the shares (#109). |
| `beta` | NUMERIC(12,6) | The vendor's beta, from the same snapshot and with the same caveats. `mart.v_security_attributes` derives its own from a year of returns. |
| `venue_override` / `venue_override_left` | TEXT | An operator-recorded venue (`fafnir security venue-transfer`, migration 0027), and the venue the security left. While set, the nightly upsert keeps `exchange_code` and `is_actively_trading` as they are, until the vendor reports a venue other than `venue_override_left`; then both clear. ADR 0014. |
| `feed_frozen_on` / `feed_frozen_note` | DATE / TEXT | Set when no vendor feeds the security any more ([ADR 0020](adr/0020-an-unfed-security-is-frozen-not-stale.md), migration 0045): the last session it holds a bar for, and why. Both set or both NULL (CHECK). It still trades and stays `is_actively_trading`; the warehouse's copy stops at the date. `check_freshness` skips it, its `stale` recheck closes on it, `dq compare` reads its `stale` flags as `inactive`, dorq's DQ304 is dropped on it. `fafnir security freeze --unfed` stamps the securities FMP alone fed while `[general] fmp_secondary` is false (the night does this); `security thaw`, `vendor feed` and a feeding link clear it. |
| `delisted_date` | DATE | NULL while listed; set (never deleted) on delist. |
| `source` | TEXT | The party that **minted** the security, not the one that feeds it now ([ADR 0015](adr/0015-multi-vendor-provenance-and-precedence.md)). Values: `fmp` (default), `operator` and `sharadar` (`tiingo` is reserved and unused). The FMP loaders feed `source = 'fmp'` rows and nothing else: their universes filter on it, and a per-symbol pull that resolves to any other row is refused, because FMP serves that ticker for a different issuer. `operator` is a security minted by `fafnir security split-history` to hold one issuer's history split off a reused ticker: delisted, carrying a closed `symbol_xref` period, fed by nobody. `sharadar` is a dead issuer minted by `fafnir vendor mint-delisted` (#71, ADR 0016 §3): delisted, `is_actively_trading` false, the vendor's ticker as `primary_symbol`, a closed `symbol_xref` period (`source = 'sharadar'`) per ticker it traded under, and a `minted`, feeding link to its permaticker. Its bars come from the Sharadar backfill (#75). Since the cutover `ingest sharadar-universe` also mints new listings as `sharadar` rows: active, with an open ticker period (#93). |
| `first_seen_at` / `updated_at` | TIMESTAMPTZ | Load process time. In FMP mode `ingest securities` stamps `updated_at` on every row the screener still lists, so it is the record of what the screener returned (the screener payload is not kept in landing). Since the cutover no night reads the screener: `updated_at` marks the last write by any loader (`ingest sharadar-universe`'s renames, delistings and mints, `ingest tracked`). |

Soft natural key: `UNIQUE (source, primary_symbol) WHERE delisted_date IS NULL`
(`ux_security_active_source_symbol`) makes the security upsert idempotent without
keying on the ticker globally. Scoped to *listed* rows (0009) so a reused ticker mints
a new `security_id` instead of overwriting a dead issuer. The **exchange is
deliberately not part of it** (0012): it is an attribute of the listing, not the
company, so a venue transfer (NYSE → NASDAQ) updates the security that already holds
the history rather than forking it into a second row.

**Constraints and indexes.**
- `asset_type` is CHECKed to `equity`, `etf`, `fund` and `other`.
- Foreign keys: `exchange_code` and `venue_override` → `ref.exchange`, `sector_id` →
  `ref.sector`, `industry_id` → `ref.industry`.
- `source` has no CHECK.
- Indexes: `primary_symbol`; `(primary_symbol, delisted_date)` for delisted rows;
  `is_actively_trading`; `first_seen_at DESC`; and the normalised `cik`, `isin` and
  `cusip` (0023).

**On 2026-10-31:** 33,889 rows. By minter: 21,850 `fmp`, 11,981 `sharadar` and 58
`operator`. 16,344 are delisted and 15,821 actively trading. 25,294 are `equity`,
8,592 `etf` and 3 `other`. 11 hold a venue override.

### `core.symbol_xref` — ticker history / cross-reference
**Grain:** `(symbol, valid_from)`, the primary key. **Source:** derived by the
security-master loads, renames, minting and `security split-history`. **Cadence:** on
security loads.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT NOT NULL → core.security | Indexed. |
| `symbol` | TEXT NOT NULL | External ticker. |
| `valid_from` | DATE NOT NULL | Start of validity (default `1900-01-01`). |
| `valid_to` | DATE | NULL = currently valid. `CHECK (valid_to IS NULL OR valid_to >= valid_from)`. |
| `is_primary` | BOOLEAN NOT NULL | Default TRUE. The security's primary ticker in the interval. |
| `source` | TEXT NOT NULL | Who wrote the period: `fmp` (default), `sharadar` (a minted dead issuer's tickers, a Sharadar rename or listing) or `operator` (`security split-history`). |
| `created_at` | TIMESTAMPTZ NOT NULL | When the row was written. |

Resolves a ticker to a `security_id` at any point in time (handles renames/relists).
A rename closes the old ticker's period the day *before* the change and opens a new
one for the new ticker against the **same** `security_id`, so the two periods are
contiguous and never both open. Resolution order (`resolve_security_id`, mirrored in
`duk.datasource.db`): the open period, then `core.security.primary_symbol`, then the
most recently closed period — so a reused ticker resolves to its live owner while a
company's former ticker still reaches its history.

**A ticker has at most one open period**, enforced since migration 0015
(`ux_symbol_xref_open`, unique on `symbol` where `valid_to IS NULL`). Resolution
reads only open periods, so a second one is not a second answer — it is a row the
resolver ignores while point-in-time queries still read it. 0015 also repaired the
warehouses that had accumulated them: a duplicate of the same security was deleted,
and a second security's claim was closed the day before the surviving period opens.

### `core.symbol_change` — applied ticker renames
**Grain:** one row per `(source, old_symbol, new_symbol, change_date)`. **Source:**
FMP `symbol-change` (`source = 'fmp'`) and, since the cutover, Sharadar's rename events
(`source = 'sharadar'`, `fafnir ingest sharadar-universe`). **Cadence:** nightly.

| Column | Type | Notes |
|---|---|---|
| `symbol_change_id` | BIGINT IDENTITY PK | |
| `old_symbol` / `new_symbol` | TEXT NOT NULL | `CHECK (old_symbol <> new_symbol)`. |
| `change_date` | DATE NOT NULL | Effective date; the xref period boundary. |
| `security_id` | BIGINT → core.security | The security the rename was applied to; NULL while unapplied. Also NULL once `fafnir security descope` has removed that security (ADR 0012): the row is kept, detached, so the sweep still knows the rename was recorded. |
| `company_name` | TEXT | As reported with the rename. |
| `status` | TEXT CHECK | `applied` / `conflict` / `ignored` / `dismissed` — see below. |
| `detail` | JSONB | Context: the `folded_security_id` of an absorbed duplicate, the `merged_security_id` of one merged by hand, or `dismissed_by` / `dismissed_note` / `dismissed_at`. A `conflict` refused because it would change the instrument carries that as `reason`. An applied rename records `old_company_name`, the security's name before the rename overwrote it: the security-master load declines a screener entry for the old ticker under that name (or the security's current name, or `company_name` above) as an echo instead of minting a copy of the company. `echo_names` lists further names it declines on that ticker: each one recorded by `security merge` from a re-minted echo it folded back in. |
| `source` | TEXT NOT NULL | `fmp` (default) or `sharadar`. Part of the natural key (`ux_symbol_change_natural`), so the two vendors' records of one rename are two rows. |
| `first_seen_at` / `updated_at` | TIMESTAMPTZ | |

Indexed on `old_symbol`, on `new_symbol`, and on `change_date DESC` where the status is
not `applied` (the sweep's retry list).

- `applied` — carried onto an existing `security_id` (terminal; never downgraded).
- `conflict` — the new ticker already belongs to another **listed** security that
  carries history. Nothing was changed; retried on every sweep and raised as a
  `symbol_change_conflict` DQ flag. Also the status, with `detail.reason`, of a
  rename that would change what the instrument is: a share onto its own warrant,
  right or unit ticker, or back (`ABCD -> ABCDU`, the vendor's pre-launch shuffle;
  ADR 0012, `fafnir.instruments.rename_changes_instrument`). Such a rename is never
  carried, so it waits for `fafnir security dismiss-rename`.
- `ignored` — the old ticker belongs to a delisted issuer, so this is ticker
  *reuse*, not a rename.
- `dismissed` (0018) — an operator judged the reported rename not to be a rename
  at all: a bad feed row. Terminal, so the sweep stops retrying it. Set only by
  `fafnir security dismiss-rename`, never by a loader, and the reasoning is kept in
  `detail`. It is **not** the way to close a rename that is real but blocked —
  that one is merged with `fafnir security merge-rename` and reaches `applied`.
  `fafnir security descope` also sets it, on a `conflict` naming a security it
  removes: the removal would otherwise leave the rename unresolvable, or let the
  sweep carry it onto the security that remains.

Renames of tickers fafnir does not track are counted but not stored — the feed is
global across every venue.

### `core.company_profile` — long-form description
**Grain:** one row per `security_id`. **Source:** FMP `profile`. **Cadence:** only when
`fafnir ingest securities --enrich` runs (one request per symbol, so it is optional).
Every profile payload is kept in `landing.fmp_raw`.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT PK → core.security | |
| `description` | TEXT | The vendor's company description, as sent: third-party text. |
| `loaded_at` | TIMESTAMPTZ NOT NULL | When the description was loaded; `mart.v_security_profile` exposes it as `description_loaded_at`. |
| `source` | TEXT NOT NULL | `fmp` (default; every row on 2026-10-31). |

Migration 0010 trimmed this table to the description. It moved `market_cap_usd` and
`beta` to `core.security`, where the screener supplies them on every load, and dropped
`ceo`, `full_time_employees`, `website`, `last_dividend`, `price_range` and
`image_url`. Those fields survive only in the `profile` payloads in landing. 20,565
rows on 2026-10-31.

### `core.daily_price` — raw daily OHLCV  ⟵ primary fact
**Grain:** `(security_id, trade_date)`. **Source:** since the cutover (2026-10-22),
Sharadar's SEP and SFP for the securities it feeds (`source = 'sharadar'`, as traded);
FMP `historical-price-eod/non-split-adjusted`, the *unadjusted* endpoint, for what FMP
still feeds and for the history it loaded. `.../full` is already split-adjusted and
must not be used here; see [adr/0004](adr/0004-unadjusted-price-feed.md).
**Units:** price NUMERIC(20,6) in the security's currency; volume shares (BIGINT).
**Adjustment status:** **RAW (unadjusted).** **Cadence:** daily; immutable once the
day closes.

**Partitions.** Range-partitioned by `trade_date`, one partition a year:
`core.daily_price_y1990` … `core.daily_price_y2028`. `fafnir db` maintenance
(`ensure_horizon`) creates the next years' partitions and calendar ahead of time.
`core.daily_price_default` catches any date outside them: on 2026-10-31 it held two
FMP bars dated 1989-12-28 and 1989-12-29 (security 4864). The only index is the
primary key `(security_id, trade_date)`, created on every partition. A query that does
not bound `trade_date` or name a `security_id` touches all 40 partitions. The table
held about 99 million bars on 2026-10-31.

**Triggers** (0072, #473). Four statement-level triggers on the partitioned table keep
[`core.security_price_span`](#coresecurity_price_span--each-securitys-first-and-last-trade-date)
in the same transaction as every write: `tr_daily_price_span_insert`, `_update`,
`_delete` and `_truncate`. They fire for writes through `core.daily_price` (every
writer in fafnir writes through it), not for a write, TRUNCATE or DETACH made on one
partition directly.

Because these are the prices as traded, the series contains split-sized jumps. That
is correct: a 4:1 split shows a ~75% drop with no gap in the data.

**NAV-priced securities** share this table and this grain: `asset_type = 'fund'`, or
`is_fund` on anything but an ETF (see `core.security.is_fund`). A fund is struck once
a day and does not trade, so its bar carries `open = high = low = close = NAV` and
`volume = 0`. That is the whole truth about the day, not three missing fields: the
price loader expands a NAV-only payload for a NAV-priced security and still
quarantines one for an equity. Distributions back-adjust through
`core.adjustment_factor` exactly as cash dividends do, so `mart.v_daily_price_adjusted`
returns a total-return NAV series with no special case.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT NOT NULL → core.security | |
| `trade_date` | DATE NOT NULL | Exchange trading day. |
| `open` `high` `low` `close` | NUMERIC(20,6) NOT NULL | **Raw** prices. Six decimal places: a price that rounds to zero at that scale is quarantined (`price_subresolution_price`), as is one too large for it (`price_price_out_of_range`). |
| `volume` | BIGINT NOT NULL | Default 0. **Raw** volume (shares), in the share count of the day it traded. Taken from `unadjustedVolume` where the payload offers it, else `volume`. |
| `vwap` | NUMERIC(20,6) | Volume-weighted average price (nullable). |
| `source` | TEXT | Who supplied the bar (a `sharadar` bar is **vendor-derived raw**: recovered from SEP/SFP's `closeunadj` and the ACTIONS split product by `fafnir ingest sharadar-prices`, #75 and ADR 0004's amendment): `fmp`, `sharadar`, `tiingo` (reserved, unused), or `operator` for a vendor bar an operator re-dated or re-scaled with `fafnir prices shift` / `rescale`, or a fund's NAV rebuilt with `prices unadjust-fund` (#381) (see `ops.operator_override`, migration 0026). Writes follow ADR 0015 precedence (`operator > sharadar > tiingo > fmp`): a vendor revises its own bars and leaves every other party's alone; a higher-ranked vendor replaces a lower one's bar only in an explicit correction, which keeps the replaced bar in `ops.vendor_correction` (0029). No vendor overwrites an `operator` bar: a vendor bar on its date is set aside. |
| `ingestion_run_id` | BIGINT → ops.ingestion_run | Lineage. NULL on an `operator` bar; the vendor bar it replaced, with its run, is kept in the override's `detail.row`. |
| `loaded_at` | TIMESTAMPTZ NOT NULL | |

Constraints reject impossible bars (`ck_daily_price_*`): `high>=low,open,close`;
`low<=open,close`; `volume>=0`; all prices `>0`. A bar that fails them never reaches
the table: the loader quarantines it as a `price_*` flag instead.

**Who wrote the bars.** The planner's statistics on 2026-10-31 show `fmp`,
`sharadar` and `operator` bars in every yearly partition from 1997 on, and `fmp` and
`operator` only in 1990–1996. The universe is survivorship-complete only from
1998-01-01 (ADR 0016; `mart.v_security_lifecycle.survivorship_complete_from`).

### `core.security_price_span` — each security's first and last trade date
**Grain:** one row per `security_id` with at least one bar. **Source:** derived from
`core.daily_price` by its triggers (migration 0072, #473); built by the migration
from the bars. **Cadence:** with every write to `core.daily_price`.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT PK → core.security | |
| `first_trade_date` | DATE NOT NULL | `min(trade_date)` of the security's bars. |
| `last_trade_date` | DATE NOT NULL | `max(trade_date)`. `ck_security_price_span_order`: not before `first_trade_date`. |

Why it exists: `mart.v_security_lifecycle` used to compute both dates with a `min()`
and a `max()` over `core.daily_price` for each security. With a partition a year,
each was a Merge Append over every partition's index, and on a cold cache that was
56% of duk's universe read (EXPLAIN on the host, 2026-12-19).

How the triggers keep it: an insert widens the span (one grouped aggregate a
statement); an update widens it from the new rows, and recomputes a security whose
first or last (security, date) the statement moved away from (a shift, a merge); a
delete recomputes a security whose end bar it removed, or drops its row when no bar
is left; a TRUNCATE of `core.daily_price` empties it. A recompute
(`core.price_span_recompute(bigint[])`) locks the span rows in security order and
then reads the bars. `fafnir db price-span` compares the table with the bars, and
`--repair` rewrites what differs; the weekly reconcile runs it
([operations.md](operations.md#the-stored-price-span)).

### `core.corporate_action` — splits & cash dividends
**Grain:** `(security_id, action_type, ex_date, split_kind)` (0070). **Source:** Sharadar's ACTIONS for
the securities it feeds (`ingest sharadar-actions`); for what FMP still feeds, FMP
`splits` / `dividends` (per security) or `splits-calendar` / `dividends-calendar`
(market-wide), per `actions_mode`. **Cadence:** daily. Never holds an `ex_date` in the future — a
declared-but-not-yet-ex event would back-adjust prices for something that has not
happened (ADR 0007).

| Column | Type | Notes |
|---|---|---|
| `corporate_action_id` | BIGINT IDENTITY PK | |
| `security_id` | BIGINT NOT NULL → core.security | |
| `action_type` | TEXT NOT NULL CHECK | `split` or `dividend`. |
| `ex_date` | DATE NOT NULL | Ex-date (the adjustment boundary). |
| `record_date` `payment_date` `declaration_date` | DATE | Dividend dates (nullable). |
| `split_numerator` / `split_denominator` | NUMERIC(20,6) | 2-for-1 ⇒ 2 / 1. Both `> 0` on a split (`ck_corp_action_split`). A spin-off is also a split row: its ratio is the inverse of the total-return factor, not a share count (spin-as-split, [operations.md](operations.md#a-spin-off-is-a-split-row)); `split_kind` says which. |
| `split_kind` | TEXT NOT NULL CHECK (0048) | `shares` (default): the split changes the share count by its ratio. `spin_factor`: a spin-off's total-return factor stored as a split (#283). The price factors read both; the share counts (`mart.fn_daily_market_cap`, `mart.v_security_attributes`, the factor panel) and the volume factor skip a spin factor. `shares` on every dividend (`ck_corp_action_spin_factor_split`). Set by `fafnir actions add --spin-factor`, `actions kind` and `actions mark-spins`, each change recorded in `ops.split_kind_change`; no loader writes it, so a vendor's revision of a marked row's ratio keeps the kind. A re-date and a history split carry it. |
| `dividend_amount` | NUMERIC(20,6) | Cash per share. NOT NULL and `>= 0` on a dividend (`ck_corp_action_dividend`). |
| `currency` | TEXT NOT NULL | Default `USD`. |
| `source` | TEXT | Who supplied the row: `fmp`, `sharadar`, `tiingo` (reserved, unused), or `operator` for a row written by `fafnir actions add` / `redate` (see `ops.operator_override`). Writes follow ADR 0015 precedence, as for `core.daily_price.source`: a replaced vendor row is kept in `ops.vendor_correction`. The loaders never overwrite an `operator` row, and the FMP reconciliation compares only `fmp` rows against its feed: an `operator` or `sharadar` row is never reported as drift. `sharadar` rows come from `fafnir ingest sharadar-actions` (#73): every split and dividend of a security Sharadar minted, and, fill-only, what an FMP security linked to Sharadar lacks. A Sharadar dividend is stored as declared (its ACTIONS value times the later splits' product). Sharadar's spin-offs are not stored here: they are events (`core.vendor_security_event`). FMP's are split rows (spin factors), as the operator's spin-as-split repairs are. |
| `ingestion_run_id` | BIGINT → ops.ingestion_run | The run that last **changed** this row, not the last that read it — an unchanged re-load leaves both lineage columns alone, which is what makes `fafnir adjust --changed` a small set. NULL on an `operator` row. |
| `loaded_at` | TIMESTAMPTZ | Last change, as above. |

Unique on `(security_id, action_type, ex_date, split_kind)` (`ux_corporate_action_key`,
0070, #392), so a security holds at most one dividend per ex-date and one share split
and one spin factor: a reverse split and a spin-off on one date are two rows
([operations.md](operations.md#a-reverse-split-and-a-spin-off-on-one-ex-date)). A
loader writes its own row on the date, or the share split. Also indexed on
`(security_id, ex_date)`. On 2026-10-31:
912,080 dividends (815,947 `fmp`, 95,840 `sharadar`, 293 `operator`) and 18,580 splits
(13,609 `fmp`, 4,927 `sharadar`, 44 `operator`).

### `core.adjustment_factor` — derived back-adjustment factors
**Grain:** `(security_id, effective_date)`. **Source:** derived from
`core.corporate_action`. **Cadence:** recomputed by `fafnir adjust` after each
actions load. Deterministic and point-in-time stable.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT NOT NULL → core.security | Primary key `(security_id, effective_date)`. |
| `effective_date` | DATE NOT NULL | An ex-date boundary. |
| `cumulative_price_factor` | NUMERIC NOT NULL | Default 1.0. Multiply RAW price by this for `trade_date < effective_date`. Unconstrained scale (0013); `> 0` (`ck_adj_factor_positive`). |
| `cumulative_volume_factor` | NUMERIC NOT NULL | Default 1.0. Multiply RAW volume by this for `trade_date < effective_date`. Moves inversely to the price factor, by the share splits only: a spin factor (`split_kind = 'spin_factor'`) moves the price factor and leaves volume alone, since no share count changed (#283). `> 0`. |
| `computed_at` | TIMESTAMPTZ NOT NULL | |

A bar reads the factor of the **first boundary after its date**. A bar on or after
the latest ex-date has no factor row and reads 1.0 (`mart.v_daily_price_adjusted`).

---

### Vendor identity (migration 0031, ADR 0015)

A vendor's view of a security lives beside `core.security`, never in it. Migrations
0031 and 0032 create these tables empty. The Sharadar master and events load from TICKERS and ACTIONS
(#58). Links come from the linking engine (#62), manual review (#63) and minting
(#71). `fafnir_read` and `fafnir_ops` read them. No mart view exposes them directly:
`mart.v_security_lifecycle` reads the events, and `core.v_security_classification`
the master's sectors. The `vendor` column is CHECKed to `fmp`, `sharadar` and `tiingo`
on all four tables. On 2026-10-31 every row is `sharadar`.

#### `core.vendor_security` — a vendor's own security master. **Grain:** `(vendor, vendor_table, vendor_key)`.

| Column | Type | Notes |
|---|---|---|
| `vendor` | TEXT CHECK | `sharadar`, `tiingo`, `fmp`. |
| `vendor_table` | TEXT | Sharadar's modern table name the row describes (`stocks`, `funds`, `fundamentals`, `insiders`). TICKERS has one row per table a security is in, all with one permaticker. |
| `vendor_key` | TEXT | Sharadar's `permaticker`, as text. |
| `ticker` | TEXT | The vendor's ticker **today**. A dead issuer's reused ticker carries a numeric suffix (`CLA1`), and history is filed under it. |
| `name`, `exchange`, `category`, `is_delisted` | | As the vendor states them. |
| `cusips`, `related_tickers` | TEXT[] | Space-separated lists in TICKERS. |
| `figi`, `cik`, `sic_code` | TEXT | `cik` from the `secfilings` URL. |
| `sector`, `industry`, `fama_industry`, `currency`, `location` | TEXT | |
| `first_price_date` / `last_price_date` | DATE CHECK | The price history's span; last ≥ first. |
| `first_quarter` / `last_quarter` | DATE | The fundamentals' span. |
| `attributes` | JSONB | Vendor fields without a column (`scalemarketcap`, `scalerevenue`, `sicsector`, `sicindustry`, `firstadded`, `secfilings`, `companysite`). |
| `vendor_last_updated` / `ingestion_run_id` / `loaded_at` | | The vendor's `lastupdated`, the run and the load time. `ingestion_run_id` and `loaded_at` move only when a value changes. |

**Population (`fafnir ingest sharadar-master`, #58).** One row per TICKERS row:
- **`vendor_table`:** the file's `table` column is in legacy codes (`SEP`, `SFP`,
  `SF1`, `SF2`), which map to the modern names. `SF3B` rows (`holdings_investor`)
  list institutional investors, not securities, and are skipped.
- **Mapped fields:**
  - `isdelisted` `Y`/`N` becomes `is_delisted`;
  - `cik` is the digits of the `secfilings` URL's `CIK=` parameter, as the SEC
    writes them (ten, zero-padded);
  - `firstquarter` / `lastquarter`, which are text in the file, become dates.
- **Not mapped:** values are stored as the vendor states them. `exchange` stays
  `NYSEARCA`, for instance; `fafnir.ingest.sharadar_map` maps it where a loader
  needs fafnir's code ([ingestion.md](ingestion.md#sharadar-field-mapping)).
- **Upserted:** a row equal to the stored one is not written. Nothing is deleted, so a
  row the vendor stops sending stays.

Measured on the 2026-10-19 full file: 74,420 rows, 61,146 loaded, 13,274 investors
skipped. On 2026-10-31 the table held 21,025 `stocks`, 17,877 `fundamentals`, 12,270
`insiders` and 10,037 `funds` rows. Indexed on `(vendor, ticker)`, and since
migration 0064 on `(vendor, vendor_key)` (`ix_vendor_security_key`, not unique: one
permaticker has a row per table). The readers join here from
`core.security_vendor_xref` on `(vendor, vendor_key)` without naming the table:
`mart.v_security_universe`, `mart.v_security_cik`, the dq checks and the loaders.
Through the primary key alone, each such lookup read every Sharadar row, about 1.2 ms a
security on the host ([fafnir#428](https://github.com/rtrimble13/fafnir/issues/428)).

**Cadence:** nightly in Sharadar mode. `fafnir ingest sharadar` downloads TICKERS and
ACTIONS whole each night (step 1) and loads them here (step 3,
[ingestion.md](ingestion.md#sharadar-as-primary-prices-and-actions-98)). TICKERS has
no delta: the whole file is under 0.1 GB with ACTIONS.

#### `core.security_vendor_xref` — fafnir's security ↔ a vendor's key, over time. **Grain:** `(vendor, vendor_key, valid_from)`.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT NOT NULL FK → core.security | Indexed. |
| `vendor` / `vendor_key` | TEXT NOT NULL | |
| `valid_from` / `valid_to` | DATE | Open = `valid_to IS NULL`; `valid_to ≥ valid_from`. |
| `is_feed` | BOOLEAN NOT NULL | Default FALSE. This vendor loads the security's new rows (ADR 0015 §2). Only on an open link (`ck_svx_feed_open`). |
| `match_method` | TEXT CHECK | `minted` (#71); `ticker_span_price`, written by `fafnir vendor link` (#62): a shared ticker over overlapping spans, confirmed by ≥ 4 of 5 sampled raw closes (`evidence.basis = price_history`) or by the latest of them (`latest_price`, FMP's history being wrong); `identifier` (a shared CUSIP/FIGI/CIK alone; `fafnir vendor link` writes it when no sample decides and one candidate shares a CIK or CUSIP); `manual`, written by `fafnir vendor link accept` (#63) with `created_by` the person and `confidence` NULL. |
| `confidence` | NUMERIC(4,3) | 0–1. |
| `evidence` | JSONB | What the match rests on, so a link can be reviewed without re-running the matcher. For `fafnir vendor link`'s links: `basis` (`price_history`, `latest_price`, `identifier`), `samples` (date, `fmp`, `sharadar`), `agreed` of `of`, `ticker`, `matched_on`, `identifier`, `name_similarity`, the `others` considered and the `run_id`. Vendor data: never posted. |
| `created_by` / `created_at` / `note` | | `created_by` may not be blank. |

Its unique indexes:
- **One open link per vendor key.** A permaticker is one fafnir security at a time.
- **One open link per security and vendor.** A security is one identity per vendor.
- **One feeding link per security.** One vendor loads its new rows.

When a security goes away:
- **`security merge` and the stub fold** move the victim's links to the survivor. Both
  refuse when the two securities hold open links to the same vendor, or both have a
  feeding link: one has to be closed first (#63). `force` does not lift that refusal,
  and the automatic fold declines it instead of failing the load.
- **`security split-history --undo`** keeps a destination that holds links instead of
  deleting it.

**Cadence:** written by #62, #63 and #71, and by `ingest sharadar-universe` when it
mints a new listing.

On 2026-10-31 there were 27,549 Sharadar links: 15,368 `ticker_span_price`, 11,981
`minted`, 198 `identifier` and 1 `manual`. All but one are open and feeding; the
exception is a closed `ticker_span_price` link.

#### `core.security_vendor_rejection` — "this security is not that key" (0032, #63). **Grain:** `(security_id, vendor, vendor_key)`.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT FK → core.security, ON DELETE CASCADE | A rejection is about one security, and goes with it. |
| `vendor` / `vendor_key` | TEXT | |
| `rejected_by` / `rejected_at` / `note` | | Who, when and why; `rejected_by` and `note` may not be blank. |
| `evidence` | JSONB | The link the rejection closed, if any. |

Indexed on `(vendor, vendor_key)`. Empty on 2026-10-31.

**Population:**
- **Written by** `fafnir vendor link reject`. Rejecting again restates the note
  and owner.
- **Removed by** `accept` of the same pair.
- **The linking engine** never proposes a rejected pair.

**Why not a row of `core.security_vendor_xref`:** a link means "this key was this
security over this span". A rejection is not a span of identity, and kept there it
would answer "who was this key on date D" wrongly.

#### `core.vendor_security_event` — a vendor's lifecycle events. **Grain:** `(vendor, vendor_key, event_date, action, contra_ticker)`.

| Column | Type | Notes |
|---|---|---|
| `vendor` | TEXT NOT NULL CHECK | `sharadar`, `tiingo`, `fmp`. |
| `vendor_key` | TEXT NOT NULL | The permaticker the row's ticker resolved to. |
| `event_date` | DATE NOT NULL | ACTIONS' `date`. Indexed. |
| `action` | TEXT NOT NULL | ACTIONS other than splits and dividends: `listed`, `delisted`, `tickerchangefrom`/`to`, `acquisitionby`, `mergerfrom`/`to`, `relation`, `initiated`, `spinoff`, … (54 distinct on 2026-10-31). |
| `ticker` | TEXT | The ticker as the row gave it. |
| `value` | NUMERIC | As given: a price, a deal value in millions, or NULL. |
| `contra_ticker`, `contra_name` | TEXT | The other party, as the vendor spells it. |
| `contra_vendor_key` | TEXT | The other party's permaticker, when it resolves. |
| `ingestion_run_id` | BIGINT → ops.ingestion_run | |
| `loaded_at` | TIMESTAMPTZ NOT NULL | |

The table has **no primary key and no foreign key to `core.security`**: it is keyed by
the vendor's identity, and reaches a fafnir security only through
`core.security_vendor_xref`. The grain is the unique index `ux_vendor_security_event`,
with `COALESCE(contra_ticker, '')`, since most events have no contra party. ACTIONS
rows carry only a ticker, so #58 resolves each to its permaticker through TICKERS
before writing here. Splits and dividends go to `core.corporate_action` (#73).

**Population (`fafnir ingest sharadar-master`, #58).**
- **Which actions:** every ACTIONS action except `split` and `dividend`. The file
  uses about seventy action names (2026-10-19), among them a family of
  `acquisition*` variants, `exchangefrom`/`to`, `namechangefrom`/`to` and
  `spacmerger`. They are kept as given rather than filtered to a list.
- **Resolving a row:** the row's ticker resolves through the loaded master, in
  the order stocks, funds, fundamentals, insiders. A row whose ticker resolves
  nowhere is skipped and counted by action in the run's `params.skipped`; they are
  mostly acquirers outside the dataset. The contra ticker resolves the same way,
  into `contra_vendor_key`, which is NULL when it does not.
- **Duplicates on the grain:** the file repeats the grain for some acquisitions,
  differing only in `contra_name`. The loader keeps the name that sorts first and
  counts the rest as `duplicate`.

Measured on the 2026-10-19 full file: 718,464 rows → 142,852 events, after
skipping 571,824 splits and dividends, 3,134 unresolved rows and 654 duplicates.
Loading both files took 12.5 s; a re-run took 7.6 s and wrote nothing.

### Fundamentals (migration 0035, ADR 0018)

Statements from Sharadar SF1, one table per statement, written by `fafnir ingest
fundamentals` (#90; [ingestion.md](ingestion.md#statements-from-sf1-90)). The
backfill on the host (#92) ran on 2026-10-26 and 2026-10-27. The nightly delta has
run since 2026-10-28 (`ops.ingestion_run` endpoint `fundamentals:nightly`). **Adjustment status: as reported, in the share terms of
`known_from`.** No column is split-adjusted to today, and no per-share value is
stored (ADR 0019). The design is
[plans/fundamentals-sf1.md](plans/fundamentals-sf1.md) §4.

#### `core.income_statement`, `core.balance_sheet`, `core.cash_flow_statement`

**Grain:** `(security_id, period_type, fiscal_date, version_no, loaded_at)`, one row
per version of a period, per load. **Source:** `sharadar` only (a CHECK). **Cadence:**
the SF1 backfill, then the nightly delta (#106).

**A version in force at date D:** `superseded_at IS NULL AND known_from <= D AND
(known_to IS NULL OR D < known_to)`. A period's versions chain: each `known_to` is
the next version's `known_from`. Successive periods are not chained.

Every table shares these columns, then its line items, then `content_hash`,
`extra`, `source` and `ingestion_run_id`:

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT FK | The security linked to the SF1 row's permaticker (primary share class only): the link covering `fiscal_date`, else the open one. The foreign key refuses deleting a security that holds statements; `security merge` moves them, keeping the survivor's versions of a period both hold. |
| `vendor_key` | TEXT | The permaticker. |
| `period_type` / `fiscal_period` | TEXT CHECK | `annual` with `FY`; `quarter` with `Q1`–`Q4`. From SF1's dimension and `fiscalperiod`. |
| `fiscal_date` | DATE | SF1 `reportperiod`: the period's end (observation). |
| `calendar_date` | DATE | SF1 `calendardate`: the vendor's normalized period, for comparing companies. |
| `fiscal_year` | INTEGER | From `fiscalperiod` (`2025-Q4` → 2025), never derived from a date. |
| `period_start_date` | DATE | NULL: SF1 carries no period start. Before `fiscal_date` when set. |
| `version_no` | INTEGER | 1 = as first reported; each restatement adds one, and only an `observed` version can be later than 1. |
| `known_from` / `known_to` | DATE | The knowledge interval, half-open. `known_from >= fiscal_date`: the look-ahead tripwire. |
| `knowledge_source` | TEXT CHECK | `filed` (the SEC filing, `known_from = filing_date`), `observed` (the day fafnir first loaded a restatement, or the next day where the version it replaces became known that day) or `estimated` (a period with no first-reported row: the issuer's first filing for a period ending on or after it). |
| `filing_date` | DATE | SF1 `date` of the first-reported row; NULL on any other version. |
| `loaded_at` / `superseded_at` | TIMESTAMPTZ | The load timeline. `superseded_at` is set when a vendor correction replaced the row, which keeps its knowledge interval. |
| `reported_currency` | TEXT | TICKERS' `currency`, per security. |
| `content_hash` | TEXT CHECK | SHA-256 (64 hex) over the typed values and `filing_date`; share counts at 1,000-share precision, so a split's re-expression is no change. The loader also leaves a row whose share counts moved by no more than a recovery's rounding (1,000 shares, or a millionth). |
| `extra` | JSONB NOT NULL | SF1 fields without a column (`vendor_metric`: the 36 metrics, the date-measured columns, per-share values, `*usd` conversions; `unmapped`: any column SF1 adds later), once per SF1 row, on `core.income_statement`, its numbers exactly as SF1 wrote them. `{}` on the other two tables. **Never read by mart**, but for one key: `vendor_metric.sharefactor`, through `mart.v_share_factor_versions` (0042). Measured at about 965 bytes a row, about 1.35 GB at full scale; `core.income_statement` was 1.96 GB with its indexes on 2026-10-31. |
| `source` | TEXT NOT NULL CHECK | Always `sharadar` (`ck_*_source`). |
| `ingestion_run_id` | BIGINT FK | The load. |

**CHECK constraints** (named `ck_inc_*`, `ck_bal_*`, `ck_cfs_*`), the same on all three
tables:

| Constraint | Rule |
|---|---|
| `_period_type`, `_fiscal_period`, `_period_label` | `period_type` is `annual` or `quarter`; `fiscal_period` is `FY` or `Q1`–`Q4`; `annual` ⇔ `FY`. |
| `_knowledge_source` | `filed`, `observed` or `estimated`. |
| `_filed` | `filed` ⇔ `filing_date IS NOT NULL`, and a `filed` row has `known_from = filing_date`. |
| `_known_after_period` | `known_from >= fiscal_date`: the look-ahead tripwire. |
| `_known_range` | `known_to IS NULL OR known_to > known_from`. |
| `_restatement_observed` | `version_no = 1 OR knowledge_source = 'observed'`. |
| `_version` | `version_no >= 1`. |
| `_period_start` | `period_start_date IS NULL OR period_start_date < fiscal_date`. |
| `_superseded` | `superseded_at IS NULL OR superseded_at >= loaded_at`. |
| `_content_hash` | 64 lowercase hex digits. |
| `_source` | `source = 'sharadar'`. |

Rows on 2026-10-31: about 1.29M income statements, 1.04M balance sheets and 1.22M cash
flows (planner estimates).

**Line items:** 19 on the income statement, 26 on the balance sheet, 13 on the cash
flow. Money is `NUMERIC(24,2)`; share counts (`weighted_average_shares`,
`weighted_average_shares_diluted`, `shares_outstanding`) are `NUMERIC(24,4)`, in the
version's share terms, recovered to the nearest share. `shares_outstanding` is the
first-reported row's cover count: a restated version carries its predecessor's, in
its own terms (to 4 decimals since 3.80.0), and an estimated version has none. Under a
deep reverse split SF1's whole shares in today's terms are coarse, and the loader
stores NULL rather than a 0 it cannot recover (#491): a NULL count is unknown, a 0 is
what SF1 gave where no reverse split lies between. Each column's SF1 indicator, class
and sign are in `ref.statement_line_item`. Two conventions are SF1's own:
- **Absent and inapplicable.** An item the filing does not carry is **0** for 41
  indicators. An item that does not apply is NULL: for example, the current and
  non-current splits of a balance sheet that is not classified.
- **No minority interest in the balance sheet.** `total_equity_parent` excludes
  noncontrolling interest, and there is no balance item for it.

The line items, in column order, as `ref.statement_line_item` states them. **Sign** is
`sign_convention`: *inflow* = `positive_is_inflow`, *outflow* = `positive_is_outflow`.
**Σ** marks a subtotal (`is_subtotal`). **FMP** is the FMP field of the same meaning,
kept for cross-vendor checks; fafnir loads no FMP statements.

**`core.income_statement`** (19):

| Column | SF1 | FMP | Class | Sign | Σ | Meaning |
|---|---|---|---|---|---|---|
| `revenue` | `revenue` | `revenue` | flow | inflow | | Revenue for the period |
| `cost_of_revenue` | `cor` | `costOfRevenue` | flow | outflow | | Cost of the goods and services sold |
| `gross_profit` | `gp` | `grossProfit` | flow | signed | Σ | Revenue less cost of revenue |
| `research_and_development` | `rnd` | `researchAndDevelopmentExpenses` | flow | outflow | | R&D expense; 0 when the filing does not carry it |
| `selling_general_and_administrative` | `sgna` | `sellingGeneralAndAdministrativeExpenses` | flow | outflow | | SG&A expense |
| `operating_expenses` | `opex` | `operatingExpenses` | flow | outflow | Σ | SG&A, R&D and other operating costs |
| `operating_income` | `opinc` | `operatingIncome` | flow | signed | Σ | Operating income |
| `interest_expense` | `intexp` | `interestExpense` | flow | outflow | | Interest expense; 0 when the filing does not carry it |
| `ebit` | `ebit` | `ebit` | flow | signed | Σ | Net income + tax + interest |
| `income_before_tax` | `ebt` | `incomeBeforeTax` | flow | signed | Σ | Net income + tax |
| `income_tax_expense` | `taxexp` | `incomeTaxExpense` | flow | outflow | | Income tax; a benefit is negative |
| `consolidated_income` | `consolinc` | — | flow | signed | Σ | After tax, before noncontrolling interest |
| `net_income_noncontrolling` | `netincnci` | — | flow | signed | | Attributable to noncontrolling interests |
| `net_income_discontinued` | `netincdis` | `netIncomeFromDiscontinuedOperations` | flow | signed | | From discontinued operations |
| `net_income` | `netinc` | `netIncome` | flow | signed | Σ | Attributable to the parent |
| `preferred_dividends` | `prefdivis` | — | flow | outflow | | Preferred dividends charged against net income |
| `net_income_common` | `netinccmn` | — | flow | signed | Σ | Available to common shareholders: EPS's numerator |
| `weighted_average_shares` | `shareswa` | `weightedAverageShsOut` | share_count | signed | | Basic, in the version's share terms |
| `weighted_average_shares_diluted` | `shareswadil` | `weightedAverageShsOutDil` | share_count | signed | | Diluted, in the version's share terms |

**`core.balance_sheet`** (26). Every item is `signed`. The current and non-current
splits are NULL on a balance sheet that is not classified.

| Column | SF1 | FMP | Class | Σ | Meaning |
|---|---|---|---|---|---|
| `cash_and_equivalents` | `cashneq` | `cashAndCashEquivalents` | stock | | Cash and cash equivalents, as the vendor gives it: it can include restricted cash or deposits that the balance sheet shows on other lines ([fundamentals.md](fundamentals.md#the-rules-every-ratio-follows)) |
| `investments_current` | `investmentsc` | `shortTermInvestments` | stock | | Current investments |
| `investments_noncurrent` | `investmentsnc` | `longTermInvestments` | stock | | Non-current investments |
| `investments_total` | `investments` | `totalInvestments` | stock | Σ | Current and non-current |
| `receivables` | `receivables` | `netReceivables` | stock | | Trade and non-trade receivables |
| `inventory` | `inventory` | `inventory` | stock | | Inventory |
| `tax_assets` | `taxassets` | `taxAssets` | stock | | Tax assets |
| `total_current_assets` | `assetsc` | `totalCurrentAssets` | stock | Σ | Current assets |
| `property_plant_equipment_net` | `ppnenet` | `propertyPlantEquipmentNet` | stock | | PP&E, net |
| `goodwill_and_intangibles` | `intangibles` | `goodwillAndIntangibleAssets` | stock | | Goodwill and intangible assets |
| `total_noncurrent_assets` | `assetsnc` | `totalNonCurrentAssets` | stock | Σ | Non-current assets |
| `total_assets` | `assets` | `totalAssets` | stock | Σ | Total assets |
| `payables` | `payables` | `totalPayables` | stock | | Trade and non-trade payables |
| `deferred_revenue` | `deferredrev` | `deferredRevenue` | stock | | Deferred revenue |
| `deposit_liabilities` | `deposits` | — | stock | | Deposit liabilities (banks) |
| `debt_current` | `debtc` | `shortTermDebt` | stock | | Current debt |
| `debt_noncurrent` | `debtnc` | `longTermDebt` | stock | | Non-current debt |
| `total_debt` | `debt` | `totalDebt` | stock | Σ | Current and non-current debt |
| `tax_liabilities` | `taxliabilities` | — | stock | | Tax liabilities |
| `total_current_liabilities` | `liabilitiesc` | `totalCurrentLiabilities` | stock | Σ | Current liabilities |
| `total_noncurrent_liabilities` | `liabilitiesnc` | `totalNonCurrentLiabilities` | stock | Σ | Non-current liabilities |
| `total_liabilities` | `liabilities` | `totalLiabilities` | stock | Σ | Total liabilities |
| `accumulated_other_comprehensive_income` | `accoci` | `accumulatedOtherComprehensiveIncomeLoss` | stock | | AOCI (loss) |
| `retained_earnings` | `retearn` | `retainedEarnings` | stock | | Retained earnings (deficit) |
| `total_equity_parent` | `equity` | `totalStockholdersEquity` | stock | Σ | Equity attributable to the parent; no noncontrolling interest |
| `shares_outstanding` | `sharesbas` | — | share_count | | The filing's cover count, in the version's share terms; first-reported rows only |

**`core.cash_flow_statement`** (13). Every item is a `flow`, signed as cash moves
(`positive_is_inflow`): an outflow is negative.

| Column | SF1 | FMP | Σ | Meaning |
|---|---|---|---|---|
| `net_cash_operating` | `ncfo` | `netCashProvidedByOperatingActivities` | Σ | From operating activities |
| `depreciation_amortization` | `depamor` | `depreciationAndAmortization` | | D&A and accretion, added back |
| `share_based_compensation` | `sbcomp` | `stockBasedCompensation` | | Added back |
| `capital_expenditure` | `capex` | `capitalExpenditure` | | Capex; negative as spent |
| `net_cash_business_acquisitions` | `ncfbus` | `acquisitionsNet` | | Business acquisitions and disposals |
| `net_cash_investment_acquisitions` | `ncfinv` | — | | Purchases and sales of investments |
| `net_cash_investing` | `ncfi` | `netCashProvidedByInvestingActivities` | Σ | From investing activities |
| `net_debt_issuance` | `ncfdebt` | `netDebtIssuance` | | Issuing and repaying debt |
| `net_equity_issuance` | `ncfcommon` | `netCommonStockIssuance` | | Issuing and repurchasing equity; a buyback is negative |
| `dividends_paid` | `ncfdiv` | `netDividendsPaid` | | Dividends and other distributions; negative as paid |
| `net_cash_financing` | `ncff` | `netCashProvidedByFinancingActivities` | Σ | From financing activities |
| `fx_effect_on_cash` | `ncfx` | `effectOfForexChangesOnCash` | | Effect of exchange rates on cash |
| `net_change_in_cash` | `ncf` | `netChangeInCash` | Σ | Net change in cash and equivalents |

**Indexes:**
- `ux_<table>_current`: one current row per version;
- `ux_<table>_in_force`: one version in force per period;
- `ix_<table>_pit`, `ix_<table>_known`: point-in-time reads and panel sweeps;
- `ix_<table>_restated`: versions after the first.

Gaps and overlaps between a period's versions are checked by a standing test and a
DQ check, since the warehouse has no exclusion constraints.

**Privileges:** `fafnir_read` and `fafnir_ops` read them, `fafnir_ingest` writes
them, and `fafnir_app` reaches them only through mart views (#95).

### Economic series (migration 0050, ADR 0027)

The warehouse's first non-equity data: US Treasury rates from FRED, read through the
`dismal` command and written by `fafnir ingest rates`
([ingestion.md](ingestion.md#treasury-rates-from-fred),
[ADR 0027](adr/0027-treasury-rates-from-fred.md)). **Units:** percent per annum,
exactly as published (`NUMERIC`), never adjusted. Readers use the
[mart views and functions](#treasury-rates-views-and-functions), not these tables.

#### `core.economic_series`

**Grain:** `series_id` (one row per source and series code). Reference data: the
twelve Treasury series are inserted by migration 0050, and a further series is a row
added by a later migration.

| Column | Type | Notes |
|---|---|---|
| `series_id` | BIGINT identity, PK | |
| `source` | TEXT NOT NULL | `fred`. Unique with `series_code`. |
| `series_code` | TEXT NOT NULL | The id at the source: `DTB3`, `DGS10`. |
| `title` | TEXT NOT NULL | As the source gives it; `ingest rates --backfill` refreshes it. |
| `units` | TEXT NOT NULL | `percent_per_annum` for every series held. |
| `frequency` | TEXT NOT NULL | `daily`. |
| `quote_convention` | TEXT NOT NULL, CHECK | `bank_discount_act360`: a bill rate on a discount basis (`DTB3`). `cmt_bond_equivalent`: a constant-maturity yield on an investment basis (`DGS*`). |
| `tenor_months` | INTEGER | 1 to 360; NULL for a series with no tenor. |
| `yc_tenor` | TEXT, unique where set | The column `duk yc` prints it under: `month1`, `month3`, `month6`, `year1`, `year2`, `year3`, `year5`, `year7`, `year10`, `year20`, `year30`. NULL for `DTB3`, which is not on the curve. |
| `is_risk_free` | BOOLEAN NOT NULL | The series `mart.fn_risk_free` reads. At most one row (partial unique index), and it must be a bill (`ck_economic_series_risk_free`). `DTB3`. |
| `created_at`, `updated_at` | TIMESTAMPTZ | Process time. |

The series: `DTB3` (3-month bill, secondary market, discount basis) and the
constant-maturity yields `DGS1MO`, `DGS3MO`, `DGS6MO`, `DGS1`, `DGS2`, `DGS3`,
`DGS5`, `DGS7`, `DGS10`, `DGS20`, `DGS30`. FMP's curve also has a 2-month tenor;
the warehouse does not. What each series measures and where it starts is FRED's to
say: the first load records FRED's title and refuses a series whose units there are
not percent. Until that load has run on the host, the titles of `DTB3`, `DGS3`,
`DGS7` and `DGS20` are fafnir's wording, to be confirmed by it.

#### `core.economic_observation`

**Grain:** `(series_id, obs_date, vintage_date)`. A revision is a new row with a
later `vintage_date`, never an update: the table answers "what was this rate known
to be on date D".

| Column | Type | Notes |
|---|---|---|
| `series_id` | BIGINT FK | |
| `obs_date` | DATE | The day the value describes. |
| `vintage_date` | DATE | The day the value became known; `>= obs_date`. |
| `vintage_source` | TEXT, CHECK | `observed`: the day fafnir first saw the value, in US Eastern time (a nightly load, within seven days of `obs_date`; and every revision). `estimated`: the next weekday after `obs_date`, for a value loaded later than that (a backfill, a catch-up). FRED's API gives today's value of a past date, not the day it was first published, and the Federal Reserve's release publishes a day's rates on the next business day; a holiday on that weekday is not modelled. |
| `value` | NUMERIC NOT NULL | Exactly as published, in the series' units. A day the source lists with no value (the bond market was closed) is not a row. |
| `source` | TEXT NOT NULL | `fred`. |
| `ingestion_run_id` | BIGINT FK → `ops.ingestion_run` | The load that wrote the row. |
| `loaded_at` | TIMESTAMPTZ | Process time. |

**Privileges:** `fafnir_ingest` writes both tables; `fafnir_read` and `fafnir_ops`
read them; `fafnir_app` reaches them only through mart.

### TIPS (migration 0078, ADR 0046)

Treasury inflation-protected securities
([ADR 0046](adr/0046-tips-reference-data-and-prices.md),
[ingestion.md](ingestion.md#tips-terms-reference-cpi-and-prices)). **Units:** rates in
percent a year; prices per 100 of par, **clean and before inflation adjustment** unless a
column says otherwise; par in US dollars. Every table also has `ingestion_run_id` and
`loaded_at`. The first four are written once: a source that later sends another value is
flagged (`tips_rejected`), not obeyed.

**`core.tips_security`.** Grain: `cusip`; every issue since 1997, matured ones included.

| Column | Type | Meaning |
|---|---|---|
| `cusip` | TEXT PK | Nine characters. |
| `security_type`, `original_term` | TEXT | `Note` or `Bond`; `5-Year` to `30-Year`, when first issued. |
| `coupon_pct` | NUMERIC | The real coupon, paid semi-annually on indexed principal. |
| `dated_date` | DATE | The **original** dated date: interest and indexation run from it. |
| `original_issue_date`, `maturity_date` | DATE | When the first auction settled; when it matures. |
| `ref_cpi_dated_date` | NUMERIC | The reference CPI on `dated_date`: the divisor of the issue's index ratios. |
| `first_known_on` | DATE | The first auction's day; a read as of an earlier date leaves the issue out. |
| `source` | TEXT | `fiscaldata`. |

**`core.tips_auction`.** Grain: `(cusip, issue_date)`; one original auction per issue,
the rest reopenings.

| Column | Type | Meaning |
|---|---|---|
| `issue_date` | DATE | When this auction settled. |
| `announced_on`, `auction_date` | DATE | A reopening is known from `auction_date`. |
| `is_reopening` | BOOLEAN | |
| `high_yield_pct` | NUMERIC | The real yield the auction stopped at. |
| `adjusted_price` | NUMERIC | Paid per 100 of par, clean, **after** inflation adjustment. |
| `index_ratio` | NUMERIC | Treasury's, on `issue_date`. |
| `par_awarded` | NUMERIC | US dollars. |

**`core.tips_reference_cpi`.** Grain: `index_date`, every calendar day from 2008-05-01 to
the end of the month after the last CPI release.

| Column | Type | Meaning |
|---|---|---|
| `ref_cpi` | NUMERIC | Five decimals, 1982-84 = 100, not seasonally adjusted. |
| `published_on` | DATE | The day Treasury published it. |
| `source_file` | TEXT | Treasury's file, `CPI_YYYYMMDD.xml`. |

**`core.tips_price`.** Grain: `(cusip, price_date)`; Treasury's **actual** prices, only the
days whose file a person loaded.

| Column | Type | Meaning |
|---|---|---|
| `buy`, `sell` | NUMERIC | What a government account pays, and is paid. NULL where Treasury posts 0. |
| `end_of_day` | NUMERIC | The closing price; NULL until a file has it. |
| `source`, `source_sha256` | TEXT | `fedinvest`; the file's SHA-256. |

**`core.tips_real_curve`.** Grain: `(curve_date, known_on)`; the Federal Reserve Board's
fitted zero-coupon real yield curve, as its parameters `beta0` to `beta3`, `tau1` and
`tau2` (`beta3` and `tau2` are NULL before 2004). An input to the estimates; no view
exposes it.

**`core.tips_price_estimate`.** Grain: `(cusip, price_date, known_on)`; a price **inferred**
from that curve for every issue outstanding on every business day since 1999-01-04. Not a
quote. The latest `known_on` is the current estimate.

| Column | Type | Meaning |
|---|---|---|
| `price` | NUMERIC | Four decimals. |
| `method` | TEXT, CHECK | `curve`: the Fed's curve for the day. `curve_shifted`: its last one, moved by Treasury's real yields since. |
| `curve_date` | DATE | The day of the curve used. |
| `known_on`, `known_on_source` | DATE, TEXT | When this version could first be read: `observed`, the night it was made; `estimated`, for the first load, the Tuesday the Fed's schedule would have posted it. On `core.tips_real_curve` too. |

**Privileges:** `fafnir_ingest` writes them; `fafnir_read` and `fafnir_ops` read them;
`fafnir_app` reaches them only through mart.

### Economic indicators (migration 0057, ADRs 0031–0032)

The U.S. leading, coincident and lagging indicators with their revision history
([ADR 0031](adr/0031-indicator-registry-lifecycle-and-classification.md),
[ADR 0032](adr/0032-indicator-vintages-and-availability.md)). Migration 0057 creates
the registry and its storage and writes no row: a series is added by editing
[`doc/indicators/inventory.toml`](indicators/inventory.toml) and running
`fafnir indicators sync` ([operations.md](operations.md#the-indicator-registry)),
never by a migration. The vintages, the landed documents and the release dates are
filled by the loader (EI-3: `fafnir ingest indicators`, `fafnir indicators backfill`
and `fafnir indicators calendar`, [ingestion.md](ingestion.md#economic-indicators-from-dismal));
the reads are [mart objects](#economic-indicators-views-and-functions) (EI-4, migration
0058).

These tables sit **beside** the [Treasury tables](#economic-series-migration-0050-adr-0027),
not in them: 0050's tables, views and functions are unchanged, and nothing on the
Treasury path reads an indicator table. A test holds `mart.fn_risk_free`, the
`v_treasury_rate*` views, `duk yc -S db` and the rate checks to byte-identical
output before and after 0057, with and without indicator rows
(`test/fafnir/test_indicators_treasury_regression.py`).

**Append-only.** `UPDATE` and `DELETE` are refused by trigger on
`core.indicator_event` (always), `core.indicator_lifecycle`,
`core.indicator_classification`, `landing.economic_payload` and
`core.indicator_vintage`. The one exception is
[`core.fn_indicator_purge`](#corefn_indicator_purge--the-operators-purge): it sets the
transaction-local setting `fafnir.indicator_purge` to the series it deletes, and the
triggers let that series' rows go and no other's. The event log is never deleted.
`core.indicator_series` refuses a `DELETE` outside the purge and an `UPDATE` of its
identity (`code`, `source`, `source_code`, `frequency`, `geography`); its other
fields change by a sync, with an event. `core.indicator_release` and
`core.indicator_release_date` are reference data the loader keeps current.

**Effective dates.** A lifecycle or classification record holds from its
`effective_from` until the next record of its series (and basis). A series' first
records are effective from `-infinity`; a later one must be effective after every
record before it (trigger), so a change at D never alters what a read before D
showed.

#### `core.indicator_release`

**Grain:** `release_id`; unique `(source, source_release_id)`. A source's release
(FRED's release id). Added by `fafnir indicators sync` from the inventory's
`release_id`; its `name`, `link` and `press_release` are written by the loader from
`dismal.fred.series_release` documents (EI-3), on a backfill and whenever `name` is
NULL. The loader refuses a FRED series whose current release is not the registry's.

| Column | Type | Notes |
|---|---|---|
| `release_id` | BIGINT identity, PK | fafnir's id, not the source's. |
| `source` | TEXT NOT NULL, CHECK | `fred`, `bls` or `bea`. |
| `source_release_id` | TEXT NOT NULL | The id at the source, as text (FRED's release 50 is the Employment Situation). |
| `name`, `link` | TEXT | As the source gives them; NULL until read. |
| `press_release` | BOOLEAN | FRED's flag; NULL until read. |
| `created_at`, `updated_at` | TIMESTAMPTZ | Process time. |

#### `core.indicator_series` — the registry

**Grain:** `indicator_id`; unique `code` and `(source, source_code)`. One row per
series ever registered, active or retired. Written by `fafnir indicators sync` from
the inventory, and removed only by a purge.

| Column | Type | Notes |
|---|---|---|
| `indicator_id` | BIGINT identity, PK | Stable for the series' life; never reused. |
| `code` | TEXT NOT NULL, unique, CHECK | fafnir's code (`PAYEMS`, `T10Y3M`, `EI_LEADING`): upper case, digits, underscores. Never changes. |
| `source` | TEXT NOT NULL, CHECK | `fred`, `bls`, `bea` (through `dismal`) or `derived` (computed by fafnir). Never changes. |
| `source_code` | TEXT | The id at the source; NULL exactly when derived. Never changes. |
| `title` | TEXT NOT NULL | From the inventory. |
| `units`, `seasonal_adjustment` | TEXT | As the source states them: `fafnir indicators measure-lags` prints FRED's, the inventory records them, and a sync sets them (only where the inventory states them). The loader never writes them: it compares FRED's with them on every load and refuses a FRED series whose units or seasonal adjustment differ, or are NULL (`indicator_metadata_drift`). NULL until the inventory states them. |
| `frequency` | TEXT NOT NULL, CHECK | `D`, `W`, `M`, `Q`; `M` for a composite. Sets each value's `period_end`. Never changes. |
| `geography` | TEXT NOT NULL, CHECK | ISO 3166 alpha-2; `US` for every series in v1. Never changes. |
| `tier` | TEXT NOT NULL, CHECK | `core` (the v1 panels) or `extended`. |
| `licence` | TEXT NOT NULL, CHECK | `public`, `third_party` (served to the owner's keys only, never exported) or `derived` (exactly the derived series). |
| `licence_note` | TEXT | The terms as the owner read them. |
| `release_id` | BIGINT FK → `core.indicator_release` | NULL until known, and for a derived series. |
| `release_time_et` | TIME | The release's usual time, US Eastern; needs `release_id`. Sets a vintage's `available_at`. |
| `published_within_period` | BOOLEAN NOT NULL, default false | The source publishes an observation before its period ends (a survey whose month closes early: UMCSENT, NOCDFSA066MSFRBPHI), as the reviewed inventory declares it; `indicator_vintage_chain` then accepts a vintage known from the observation's own date (ADR 0035, amendment of 2026-12-15 on surveys; migration 0069), and so for a derived series with a declared member or input (amendment of 2026-12-19). Never true on a derived series. |
| `lag_rule_days` | INTEGER, CHECK | Days after `period_end` from which a back-history value is treated as available (ADR 0032 §2): positive, a multiple of 7. Proposed by `fafnir indicators measure-lags` (the longest first-release lag since ALFRED's first vintage, plus 7 days, rounded up to a week), set in the inventory. NULL until set. |
| `bound_low`, `bound_high` | NUMERIC | Hard bounds in the series' units, set together, low below high (`indicator_out_of_range`, EI-5). |
| `derivation` | TEXT | A derived series' expression (`DGS10 - DFF`) or a composite's method (`cb_style_v1`). Present exactly when derived. |
| `derivation_version` | INTEGER | A derived spread's or ratio's version; a new method is a new version, never a rewrite (ADR 0033). NULL for a composite, whose method name carries its version. |
| `inputs` | TEXT[] | A derived series' inputs as `kind:code`: `treasury:DGS10` (read through `mart.v_treasury_rate`) or `indicator:DFF`. NULL for a fetched series and a composite. |
| `composite_of` | TEXT, CHECK | For `EI_LEADING`, `EI_COINCIDENT`, `EI_LAGGING`: the panel. |
| `base_year`, `min_member_share` | INTEGER, NUMERIC | A composite's base year (index 100 on its average) and the minimum share of members a month needs (ADR 0033 §5). |
| `composite`, `composite_basis`, `composite_change` | TEXT, CHECK | A member's composite (`leading`, `coincident`, `lagging`), how it enters (`level`, `yoy`) and its monthly change (`sym_pct`, `diff`). Set together. |
| `sign` | SMALLINT, CHECK | `+1` procyclical, `-1` countercyclical (inverted in its composite). |
| `note` | TEXT | Free text from the inventory. |
| `created_at`, `updated_at` | TIMESTAMPTZ | The add event's time; the last update's. |

The `ck_indicator_series_*` constraints hold the shapes together: a fetched series
has a source code and no derivation; a derived one the reverse; only a composite has
`composite_of`, `base_year` and `min_member_share`; a member has all three member
fields or none. A series is **activated** by a sync only with `lag_rule_days` (unless
derived, whose availability follows its inputs) and both bounds: the CLI refuses it
otherwise.

#### `core.indicator_event` — the registry's audit log

**Grain:** `event_id`. One row per change to the registry, by sync or by a single
command; indexed on `(code, event_id)`. Never updated or deleted, not even by a purge.

| Column | Type | Notes |
|---|---|---|
| `event_id` | BIGINT identity, PK | In the order written. |
| `occurred_at` | TIMESTAMPTZ NOT NULL | |
| `actor` | TEXT NOT NULL | The operator's login, or the agent's (ADR 0010). |
| `authorisation` | TEXT | For an agent's change, the owner's authorisation (`--authorised-by`). |
| `command` | TEXT NOT NULL, CHECK | `sync`, `add`, `retire`, `reclassify`, `purge`. |
| `action` | TEXT NOT NULL, CHECK | `add`, `update`, `retire`, `reactivate`, `reclassify`, `purge`. |
| `code` | TEXT NOT NULL | The series' code, kept as text so the event outlives a purge. |
| `indicator_id` | BIGINT | No foreign key, for the same reason. |
| `change` | JSONB NOT NULL | The fields written; each updated field's before and after; the record written; or, for a purge, the rows deleted per table. |
| `reason` | TEXT NOT NULL | `--reason`; never empty. |
| `pull_request` | INTEGER | `--pr`: the pull request that reviewed the inventory change. |
| `inventory_commit` | TEXT, CHECK | The git commit of `inventory.toml` a sync applied (40 or 64 hex digits). Required for a sync. |

#### `core.indicator_lifecycle`

**Grain:** `lifecycle_id`; unique `(indicator_id, effective_from)`. Append-only, in
date order.

| Column | Type | Notes |
|---|---|---|
| `lifecycle_id` | BIGINT identity, PK | |
| `indicator_id` | BIGINT FK | |
| `state` | TEXT NOT NULL, CHECK | `active` or `retired`. A retired series keeps its values and is still read as of a date it was active. |
| `effective_from` | DATE NOT NULL | `-infinity` for the first record; never `infinity`. |
| `event_id` | BIGINT FK → `core.indicator_event` | The event that wrote it. |
| `recorded_at` | TIMESTAMPTZ | |

#### `core.indicator_classification`

**Grain:** `classification_id`; unique `(indicator_id, basis, effective_from)`.
Append-only, in date order per basis.

| Column | Type | Notes |
|---|---|---|
| `classification_id` | BIGINT identity, PK | |
| `indicator_id` | BIGINT FK | |
| `basis` | TEXT NOT NULL, CHECK | `canonical` (a published list or paper) or `empirical` (fafnir's measurement). |
| `panel` | TEXT, CHECK | `leading`, `coincident`, `lagging`, `none` (a supporting input) or `label` (evaluation only, `USREC`). Required on a canonical record; NULL on an empirical one, which records evidence and no panel in v1. |
| `source` | TEXT NOT NULL | The inventory's `canonical` text (`CB LEI`); `fafnir` for an empirical record. |
| `method` | TEXT | An empirical record's method and version as one name (`tp-phase0`). |
| `evidence` | JSONB | An empirical record's measurement: median turn in months at NBER peaks and troughs and the counts. |
| `is_record_of_use` | BOOLEAN NOT NULL | Whether panel reads use it: the canonical record in v1 (ADR 0031 §4). Needs a panel. |
| `effective_from` | DATE NOT NULL | `-infinity` for the first record of each basis. |
| `event_id` | BIGINT FK → `core.indicator_event` | |
| `recorded_at` | TIMESTAMPTZ | |

A composite has no classification record: `composite_of` is its panel.

#### `landing.economic_payload` — dismal's documents, as landed

**Grain:** `landing_id`. One row per document `dismal` wrote (dismal ADR 0022:
`dismal.fred.vintages`, `dismal.fred.series_release`, `dismal.fred.release_calendar`).
Ground truth for every vintage. Append-only. Indexed on
`(indicator_id, landed_at DESC)`, `(release_id, landed_at DESC)` and
`payload_sha256`.

| Column | Type | Notes |
|---|---|---|
| `landing_id` | BIGINT identity, PK | |
| `source` | TEXT NOT NULL, CHECK | `fred`, `bls`, `bea`. |
| `contract`, `contract_version` | TEXT, INTEGER NOT NULL | As the document names them; the loader refuses a version it does not know (ADR 0035 §1). |
| `dismal_version` | TEXT NOT NULL | The `dismal` release that wrote it. |
| `indicator_id` / `release_id` | BIGINT FK | The series, or (for a calendar) the release; at least one is set. |
| `subject` | TEXT NOT NULL | The id at the source: `PAYEMS`, or release `50`. |
| `payload` | JSONB NOT NULL | The document. Values are the source's text: FRED's `.` stays `.`. |
| `payload_sha256` | TEXT NOT NULL, CHECK | SHA-256 of the bytes as `dismal` wrote them (JSONB keeps the values, not the bytes). |
| `bytes` | BIGINT NOT NULL | |
| `ingestion_run_id` | BIGINT NOT NULL FK → `ops.ingestion_run` | |
| `landed_at` | TIMESTAMPTZ | |

#### `core.indicator_release_date`

**Grain:** `release_date_id`; unique `(release_id, release_date)`. A release's
calendar, from `dismal.fred.release_calendar` documents (EI-3): `fafnir indicators
calendar --start D --end D` lands each release's document and adds the dates it
lacks; a date held is never changed or deleted. Only FRED releases have a calendar:
dismal has no BLS or BEA calendar contract, so a BLS or BEA series' values are dated
`observed` (when seen) until its release has dates.

| Column | Type | Notes |
|---|---|---|
| `release_date_id` | BIGINT identity, PK | |
| `release_id` | BIGINT FK | |
| `release_date` | DATE NOT NULL | As the source lists it. |
| `kind` | TEXT, CHECK | `regular`, `annual`, `benchmark`, from a reviewed file; NULL where nobody has said (FRED does not). |
| `kind_source` | TEXT | Who said so: the reviewed file and its commit. Set with `kind`. |
| `landing_id`, `ingestion_run_id` | BIGINT FK | The document and the load. |
| `loaded_at`, `updated_at` | TIMESTAMPTZ | |

#### `core.indicator_vintage` — values as they were known

**Grain:** `vintage_id`; unique `(indicator_id, obs_date, realtime_start,
derivation_version)` with NULLs not distinct, so a new derivation version's rows sit
beside the old one's. One row per value per realtime period (ADR 0032 §1).
Append-only. Indexed on `(indicator_id, available_on)` and `landing_id`.

| Column | Type | Notes |
|---|---|---|
| `vintage_id` | BIGINT identity, PK | How a composite's lineage names its members' rows (EI-13). |
| `indicator_id` | BIGINT FK | |
| `obs_date` | DATE NOT NULL | The period as the source dates it (FRED: its first day). |
| `period_end` | DATE NOT NULL | The period's last day; `>= obs_date`. |
| `realtime_start` | DATE NOT NULL | When the source says the value became current. |
| `value_text` | TEXT NOT NULL | The value exactly as sent; `.` (no value) kept. |
| `value` | NUMERIC | `value_text` parsed; NULL for the missing marker, never a zero. |
| `vintage_source` | TEXT NOT NULL, CHECK | `alfred`, `observed`, `calendar`, `lag_rule` or `derived`: how the dates are known (ADR 0032 §2). `derived` exactly when `landing_id` is NULL. |
| `available_on` | DATE NOT NULL | When fafnir treats the value as known; used on sessions **after** it (ADR 0032 §3). `<= realtime_start`. |
| `available_at` | TIMESTAMPTZ | `available_on` at the release time, US Eastern, where known; its Eastern date is `available_on`. |
| `release_date_id` | BIGINT FK | The matching release date, if any. |
| `derivation_version` | INTEGER | Only on a derived row. |
| `landing_id` | BIGINT FK → `landing.economic_payload` | The source document; NULL only for a derived row. |
| `ingestion_run_id` | BIGINT FK | |
| `loaded_at` | TIMESTAMPTZ | |

#### `core.nber_turn_announcement`

**Grain:** `(turn_month, turn_type)`. When each NBER peak and trough became known,
so an as-of read of `USREC` and `USRECM` shows only the turns known by then
([the label rule](#economic-indicators-views-and-functions)). Loaded by `fafnir
indicators nber-sync` from the reviewed file
[`doc/indicators/nber_turns.toml`](indicators/nber_turns.toml) (#383), whose every
date was read from NBER's own pages; empty on a warehouse until the sync runs.
**Append-only** from migration 0058 (a trigger refuses `UPDATE` and `DELETE`): the
sync refuses a file that changes a loaded turn, and no correction path is built
yet. Two kinds of turn, told apart by `basis` (migration 0060): the twelve the
Business Cycle Dating Committee announced, from the January 1980 peak, and the 57
of NBER's chronology before 1980, which it never announced and which are known from
the stated date 1980-06-03, its first announcement (the owner's decision of
2026-12-07, [ADR 0033](adr/0033-indicator-panels-transforms-and-composites.md#amendment-2026-12-07-the-turns-before-1980-are-known-from-1980-06-03-migration-0060)).

| Column | Type | Notes |
|---|---|---|
| `turn_month` | DATE, PK | The month, as its first day. |
| `turn_type` | TEXT, PK, CHECK | `peak` or `trough`. |
| `announced_on` | DATE NOT NULL | The date the turn is known from, after `turn_month`: the announcement's date (`announced`), or 1980-06-03 (`stated`). |
| `source_ref` | TEXT NOT NULL | The page cited in the file: the announcement (`announced`), or NBER's chronology table (`stated`). |
| `source_commit` | TEXT | The file's git commit. |
| `loaded_at` | TIMESTAMPTZ | |
| `basis` | TEXT NOT NULL, CHECK | Migration 0060. `announced`: a dated committee announcement. `stated`: a turn before 1980, known from the stated date. No default: every insert states it; every row loaded before 0060 is `announced`. |

#### `core.nber_turn_event`

**Grain:** `event_id`. Migration 0058. One row per turn `nber-sync` added, in the
same transaction as the turn; append-only by trigger. The down migration refuses
while it holds a row.

| Column | Type | Notes |
|---|---|---|
| `event_id` | BIGINT identity, PK | In the order written. |
| `occurred_at` | TIMESTAMPTZ NOT NULL | When the change was written. |
| `actor` | TEXT NOT NULL | Who ran the sync (`--by`, or the login). |
| `authorisation` | TEXT | An agent's statement of the owner's authorisation; NULL for the operator's own. |
| `action` | TEXT NOT NULL, CHECK | `add`; the only action. |
| `turn_month`, `turn_type` | DATE, TEXT NOT NULL | The turn. |
| `change` | JSONB NOT NULL | The row written (its `basis` included, from 0060), with the file's `evidence` and `note`. |
| `reason` | TEXT NOT NULL | `--reason`. |
| `pull_request` | INTEGER | The pull request that reviewed the file (`--pr`). |
| `source_commit` | TEXT NOT NULL, CHECK | The file's git commit (40 or 64 hex characters). |

#### `core.fn_indicator_purge` — the operator's purge

`core.fn_indicator_purge(p_code, p_actor, p_reason, p_authorisation DEFAULT NULL)
RETURNS jsonb`. Deletes a series and everything below it in one transaction:
its vintages, landed documents, classification and lifecycle records, and its
registry row, then writes a `purge` event with the counts and returns them. It
refuses an unknown code, a series that is not retired, and a series another series
names as an input. The release and its dates are not deleted (other series may
share them). Called by `fafnir indicators purge`, which first requires a logical
dump taken after the series' last write ([operations.md](operations.md#the-indicator-registry)).
EXECUTE is granted to `fafnir_ingest` only; no MCP tool calls it. Since migration
0062 it also deletes a composite's computations, reads and value rows with it, and
refuses a series that a stored composite computation read (purge the composite
first).

#### Composites (migration 0062, EI-13)

`fafnir indicators composite update` stores each composite (ADR 0033 §5,
cb_style_v1) as `derived` rows of `core.indicator_vintage` (`derivation_version`
the method's: 1), and beside them what each computation read. Append-only, like
every indicator table; the purge alone deletes. The full method and the reasons
for the lineage's form are in ADR 0033's amendment of 2026-12-12.

`core.indicator_composite_computation`: **Grain:** `computation_id`; unique
`(indicator_id, derivation_version, as_of)`. One row per composite, method version
and as-of date computed, rows stored or not (it is also the update's watermark).

| Column | Type | Notes |
|---|---|---|
| `computation_id` | BIGINT identity, PK | |
| `indicator_id` | BIGINT FK | The composite. |
| `derivation_version` | INTEGER | The method's version (`cb_style_v1`: 1). |
| `as_of` | DATE | The date computed: its rows' `realtime_start`; their `available_on` is the day before. |
| `vintage_high_water` | BIGINT | The highest `vintage_id` it could see. The set read is every vintage of its inputs with `available_on < as_of` and `vintage_id <=` this. |
| `treasury_loaded_through` | TIMESTAMPTZ | The same for a Treasury input (`loaded_at <=` this, `vintage_date < as_of`); NULL when it has none. |
| `members` | TEXT[] | The members, sorted: a change of membership is a new derivation version. |
| `base`, `base_month` | TEXT, DATE | `base_year` (2016's average is 100) or `first_month` (that month is 100, until 2016 is complete). |
| `rows_stored` | INTEGER | Months stored by it (change-only). |
| `ingestion_run_id`, `computed_at` | | The run (`fafnir/indicator-composites`) and the database's clock. |

`core.indicator_composite_read`: **Grain:** `(computation_id, input)`. Per input
(`indicator:CODE` or `treasury:SERIES`): `vintages_read`, `observations` (one
winner each), `max_vintage_id`, `last_available_on`, `dated_by_rule` (winners a lag
rule still dated on `as_of`) and `dated_until` (the latest `realtime_start` among
them). The check that the set named by the rule is the set rebuilt.

`core.indicator_composite_value`: **Grain:** `vintage_id` (FK to the composite's
row in `core.indicator_vintage`). `computation_id`, `indicator_id`,
`members_present`, `members_total` and `null_reason` (`members_below_share`, or
`after_gap`: after a NULL month the chain is not linked; NULL for a value). A
trigger holds the row to its composite, version and computation date.

**Privileges:** `fafnir_ingest` writes every table above (the triggers narrow
`UPDATE` and `DELETE`; no fafnir role has `TRUNCATE`); `fafnir_read` reads the
`core` tables; `fafnir_ops` reads all of them; `fafnir_app` reads none: its reads
are [the mart objects](#economic-indicators-views-and-functions) (migration 0058). The
trigger functions are callable by no role.

#### Regime runs (migration 0065, EI-14)

The business-cycle regime model's runs, loaded from fu's run artifacts by
`fafnir regime load` ([ADR 0036](adr/0036-regime-probabilities-from-fu-artifacts.md);
the contract is [`regime-manifest.schema.json`](../doc/schemas/regime-manifest.schema.json),
its rules in [schemas/README.md](schemas/README.md)). fu estimates a two-state
Markov-switching model on a composite as known at each as-of date T, on the
expanding window ending at T; fafnir stores the **filtered probability of the run's
reference month**, the last month the composite had as of T, and nothing else: no
in-sample path, no smoothed and no projected probability (EI-R15). Every table is
append-only: a trigger refuses `UPDATE` and `DELETE` (a different result is a
different run).

`core.regime_model`: **Grain:** `model_id`; unique `(name, version)` and unique
`config_hash`. A regime model version, registered from the first manifest that names
it. `config_hash` is the sha256 of the canonical JSON of `document` (the model
document: input, specification, window, estimation, starts, refusal rules; the
version label is not in it), recomputed by the loader. `input_code` is the series
read (`document.input.code`). A label is one document and a document one label: a
manifest that disagrees with either is refused.

`core.regime_run`: **Grain:** `run_id` (fu's). One daily and one backfill run per
`(model, as_of)` (a partial unique index); research runs may repeat a date.

| Column | Type | Notes |
|---|---|---|
| `run_id` | UUID PK | fu's run id. |
| `model_id` | BIGINT FK | `core.regime_model`. |
| `run_type` | TEXT CHECK | `daily`, `backfill` or `research`. |
| `as_of` | DATE | T: every value the run read had `available_on < T`. |
| `reference_month` | DATE, CHECK first of a month, `< as_of` | The month the probabilities describe. |
| `reference_age_months` | INTEGER ≥ 0 | Months from it to T's month. |
| `real_time`, `dated_by_rule` | TEXT, INTEGER | `strict` and 0 for a daily or backfill run (CHECK); only research reads values a lag rule dated. |
| `input` | JSONB | The input record: the read (code, derivation version, transform, grid, real-time mode) and what it returned (first and last month, months, latest `realtime_start`, rows dated by rule, `values_sha256`). The loader repeated the read as of T and found the same. |
| `estimation_window` | JSONB | The expanding window: rule, first and last month, months. |
| `convergence` | JSONB | The optimizer's record: status (`converged`; a refused run is never loaded), the chosen start, agreeing starts, log-likelihood, gradient norm, every start. |
| `parameters` | JSONB | Each of the six parameters (`mu_*`, `sigma_*`, `p_*_stay`) with its estimate and standard error. No read projects the staying probabilities forward. |
| `fu_version`, `fu_git_sha` | TEXT | The code. |
| `inputs` | JSONB | The lineage block of every read, as duk returned it. |
| `manifest`, `artifact_sha256` | JSONB, TEXT | The manifest as loaded and the sha256 of its bytes (the idempotency check). |
| `host`, `ingestion_run_id`, `loaded_at` | | Where it ran, the load's `ops.ingestion_run` (`fu/regime_load`), when. |

`core.regime_probability`: **Grain:** `(run_id, state)`, `state` `contraction` or
`expansion`, `probability` in [0, 1] (CHECK). The loader also requires the two to
sum to 1 within 1e-9 (`regime_probability_invalid`).

**Privileges:** as the composites': `fafnir_ingest` writes, `fafnir_read` and
`fafnir_ops` read the `core` tables, `fafnir_app` reads only
[the mart views](#regime-runs-views).

### Classification history (migration 0052, ADR 0028)

Each security's industry over time, from the SIC code the SEC assigned it, read from
the headers of its filings on EDGAR by `fafnir ingest classification`
([ingestion.md](ingestion.md#industry-classification-from-sec-edgar),
[ADR 0028](adr/0028-point-in-time-classification-from-edgar.md)). Readers use
[the mart objects](#classification-history-views-and-function), not these tables.
Today's classification for screens (`ref.sector`, `ref.industry`,
`core.v_security_classification`) is unchanged.

#### `landing.edgar_filing_header`

**Grain:** `(cik, accession_no)`: one row per filing header read. A header is a fact
about a filing and is never rewritten; the history is rebuilt from these rows
(`ingest classification --rebuild`) without fetching again.

| Column | Type | Notes |
|---|---|---|
| `cik` | TEXT NOT NULL, CHECK | Ten digits, zero-padded. |
| `accession_no` | TEXT NOT NULL, CHECK | `0000040545-94-000003`. |
| `form_type` | TEXT NOT NULL | As the EDGAR index lists the filing: `10-K`, `10-Q`, `8-K`. |
| `filing_date` | DATE NOT NULL | From the index: the day the filing became public. |
| `sic_code` | TEXT, CHECK four digits | The code the header gives this CIK. NULL when it gives none (an individual's block, no field), or gives `0000`. |
| `sic_description` | TEXT | The field as written, less the bracketed code. NULL in the 1994 layout. Where no code was read, the whole field: 16,118 headers of 2000 landed before 3.35.0 hold `[nnnn` here (the `]` on the next line), and the build reads their code from it. |
| `header_layout` | TEXT NOT NULL, CHECK | `bracketed`: `ELECTRONIC COMPUTERS [3571]`. `legacy`: the code alone (`3571`), as in 1994 headers. `none`: no field for this CIK, or no code in it (as landed: the 2000 headers above say `none`). |
| `fetched_at` | TIMESTAMPTZ | Process time. |
| `ingestion_run_id` | BIGINT FK | The load that read it. |

#### `core.security_classification_history`

**Grain:** `(security_id, scheme, valid_from)`. Intervals, inclusive at both ends;
`valid_to` NULL is open. No two intervals of one security and scheme overlap: a
deferred constraint trigger (`tg_classification_no_overlap`) refuses it at commit,
because an exclusion constraint over ranges would need the `btree_gist` extension.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT FK → `core.security` | |
| `scheme` | TEXT NOT NULL, CHECK | `sic`. A later scheme is more rows. |
| `code` | TEXT NOT NULL | Four digits for `sic`. |
| `valid_from` | DATE NOT NULL | The filing date at which the code first appears; for a `carried_back` interval, the security's first trade date. |
| `valid_to` | DATE | The day before the next code's `valid_from`; NULL while open. |
| `knowledge_source` | TEXT NOT NULL, CHECK | `filed`: the interval starts at a filing showing the code. `carried_back`: the stretch before the security's first matched filing, given the earliest code known. That is look-ahead by construction, and is marked so a reader can refuse it. |
| `source` | TEXT NOT NULL | `edgar`. |
| `source_ref` | TEXT | The accession number of the filing that established the interval (for `carried_back`, the filing whose code was carried). |
| `ingestion_run_id` | BIGINT FK | The load that wrote the row. |
| `loaded_at` | TIMESTAMPTZ | Process time. |

**How the intervals are built** (`fafnir.ingest.classification.build_intervals`):
per CIK, the landed headers in filing-date order; a header with no code is passed
over; a run of one code is one interval; a new code opens an interval on its filing
date and closes the one before on the day before. Headers of one day that disagree
change the code only if none of them shows the code in force; otherwise the day's
most frequent code (the lowest on a tie) takes over. A CIK's intervals go to every
security with that CIK (share classes share a history). A security's CIK is its
Sharadar row's, through its open link or else its latest; `core.security.cik` stands
in where Sharadar has none.

**Point in time.** A later filing only ever closes the interval before it on the day
before its own date, so a filing dated after D never changes the code in force on D,
except where nothing had been filed by D: that stretch is `carried_back`.

#### `ref.industry_map_version`, `ref.industry_map`

**Grain:** `map_version`; `(map_version, scheme, code)`. SIC codes to the 49
Fama-French industries and to the model's industries, versioned. A version is loaded
from a file by `fafnir classification map load` and never changes: the same file
again does nothing, another file under the same name is refused.

| Column | Notes |
|---|---|
| `industry_map_version.map_version` | `ff49-v1`. |
| `scheme` | `sic`. |
| `provenance` | `published`: the Fama-French 49 definitions from Kenneth French's file, `model_industry` equal to the FF49 short name. `grouped`: the model's industries as `fu` proposes them (M4). `draft`: anything else; never for a model run. |
| `source_file`, `source_sha256` | The file it was loaded from, and the sha256 of its bytes. |
| `codes` | How many codes it maps. |
| `description` | A line saying what the version is; empty if none was given. |
| `loaded_at`, `ingestion_run_id` | When it was loaded, and by which run (`ops.ingestion_run`). |
| `industry_map.map_version`, `scheme` | The version the row belongs to; `sic`. |
| `code` | A four-digit SIC code: each range of French's file is expanded to its codes. |
| `ff49_code`, `ff49_name` | The Fama-French industry number (1 to 49) and short name. |
| `model_industry` | The model's industry. |

**No version is loaded by the migration.** The published ranges are read from French's
file by the operator, never typed in: the build that added this table could not reach
the data library to check them.

**Privileges:** `fafnir_ingest` writes all four tables; `fafnir_read` reads the core
and ref ones, `fafnir_ops` all; `fafnir_app` reads the map (in ref) and reaches the
history only through mart.

### Fund holdings (migration 0076, ADR 0045)

What a fund held, as it reported it to the SEC on Form N-PORT, for the funds listed
in `ref.holdings_fund`. Written by `fafnir ingest holdings`
([ingestion.md](ingestion.md#fund-holdings-from-form-n-port),
[ADR 0045](adr/0045-fund-holdings-from-nport.md)). No `mart` view exposes these
tables yet: the read follows the one-quarter trial. A report is public about 60 days
after its date.

#### `ref.holdings_fund`

**Grain:** `security_id`. The funds followed, and the exceptions.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT PK, FK → `core.security` | |
| `purpose` | TEXT NOT NULL, CHECK | `asset_class_proxy`, `index_tracker` or `other`. |
| `files_nport` | BOOLEAN NOT NULL | False for a fund that files no Form N-PORT (DBC, a commodity pool; GLD, a grantor trust). It is listed and never looked for. |
| `note` | TEXT | Required, as the reason, where `files_nport` is false. |
| `added_by`, `added_at` | TEXT, TIMESTAMPTZ | Who and when. |

#### `landing.nport_filing`

**Grain:** `accession_no`. Every N-PORT filing of a followed fund's trust, by its
header; for a followed fund, the report too. Never rewritten.

| Column | Type | Notes |
|---|---|---|
| `accession_no` | TEXT PK, CHECK | |
| `cik` | TEXT NOT NULL, CHECK | The filer: the trust, which may hold hundreds of funds. |
| `form_type` | TEXT NOT NULL, CHECK | `NPORT-P`, or `NPORT-P/A` for an amendment. |
| `filing_date`, `path` | DATE, TEXT NOT NULL | As the EDGAR index lists it. |
| `accepted_at` | TIMESTAMPTZ NOT NULL | When the SEC accepted it: when the holdings became known. |
| `period_end` | DATE | The header's period of report. |
| `series_id`, `series_name` | TEXT | The fund. NULL for a filer with no series (SPY). |
| `classes` | JSONB NOT NULL | The share classes: `[{"class_id", "name", "ticker"}]`. |
| `document_gz` | BYTEA | The report (`primary_doc.xml`), gzip-compressed. NULL for a fund not followed. |
| `document_bytes`, `document_sha256` | INTEGER, TEXT | Its size and digest before compression. |
| `fetched_at`, `ingestion_run_id` | TIMESTAMPTZ, BIGINT FK | Lineage. |

#### `core.fund_identity`

**Grain:** `(security_id, valid_from)`; one open row per security. Which SEC fund a
security is, over time, from what filings state.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT FK → `core.security` | |
| `valid_from`, `valid_to` | DATE | Inclusive; the filing date that first states the link, to the day before one that states another. NULL while open. |
| `fund_key` | TEXT NOT NULL, CHECK | What `core.fund_report` is keyed by: the series ID, or `cik:<CIK>` for a filer with no series. |
| `cik`, `series_id`, `class_id` | TEXT | The trust, the fund and the share class. |
| `match_method` | TEXT NOT NULL, CHECK | `class_ticker`: one class has the ticker the security traded under that day. `cik`: the filer has no series, and one followed fund has its CIK. |
| `source_ref` | TEXT NOT NULL | The filing that first states it. |
| `ingestion_run_id`, `loaded_at` | BIGINT FK, TIMESTAMPTZ | Lineage. |

#### `core.fund_report`

**Grain:** `accession_no`. One portfolio report. An amendment is another row; as of a
time, the report of a fund and date is the one accepted last before it.

| Column | Type | Notes |
|---|---|---|
| `accession_no` | TEXT PK | |
| `fund_key`, `cik`, `series_id`, `series_name` | TEXT | The fund. |
| `report_date` | DATE NOT NULL | What the holdings are as of. |
| `fiscal_year_end` | DATE | |
| `is_amendment` | BOOLEAN NOT NULL | |
| `filing_date`, `accepted_at` | DATE, TIMESTAMPTZ NOT NULL | When it became known. |
| `total_assets`, `total_liabilities`, `net_assets` | NUMERIC | US dollars, the whole series: every share class. |
| `positions` | INTEGER NOT NULL | Its rows in `core.fund_holding`. |
| `source` | TEXT NOT NULL, CHECK | `nport`. |
| `ingestion_run_id`, `loaded_at` | BIGINT FK, TIMESTAMPTZ | Lineage. |

#### `core.fund_holding`

**Grain:** `(accession_no, line_no)`. One position, as filed. A report may hold
several lines of one security.

| Column | Type | Notes |
|---|---|---|
| `accession_no`, `line_no` | TEXT FK, INTEGER | The report and the position's place in it, from 1. |
| `security_id` | BIGINT FK → `core.security` | The security it is; NULL when none, or more than one, matches. |
| `resolution` | TEXT NOT NULL, CHECK | `cusip`, `isin`, `vendor_cusip` (a CUSIP Sharadar lists, former ones included), `ambiguous` or `none`. |
| `name`, `title` | TEXT | The issuer's name and the issue's. |
| `lei` | TEXT | The issuer's Legal Entity Identifier. NULL when the filing gives none, which happens for large companies too. |
| `cusip`, `isin`, `ticker`, `other_id` | TEXT | As filed; NULL for a placeholder. |
| `balance`, `units` | NUMERIC, TEXT | The amount, in `NS` shares, `PA` principal or `NC` contracts, or the filing's own unit. |
| `currency`, `exchange_rate` | TEXT, NUMERIC | The rate is given for a position not in US dollars. |
| `value_usd` | NUMERIC | |
| `weight_pct` | NUMERIC | Percent of the fund's net assets: 7.05 is 7.05%. Negative for a short. |
| `payoff_profile` | TEXT | `Long` or `Short`. |
| `asset_category`, `issuer_category` | TEXT | N-PORT's codes: `EC` common stock, `DBT` debt, `STIV` cash vehicle, `D*` derivatives; `CORP`, `UST`, `MUN` and others. |
| `country` | TEXT | Two letters. |
| `is_restricted`, `fair_value_level` | BOOLEAN, TEXT | |
| `maturity_date`, `coupon_kind`, `coupon_rate` | DATE, TEXT, NUMERIC | Debt only; the rate is percent a year. |
| `issuer_cik` | TEXT | The issuer. It adds up with a directly held stock's CIK (`mart.v_security_cik`). As known at the last load, not dated. |
| `issuer_method` | TEXT, CHECK | `security`: the CIK of `security_id`. `lei`, `cusip6`: through `core.issuer_identifier`. |
| `issuer_key` | TEXT, generated | What to group by: `cik:…`, else `lei:…`, else `cusip6:…`, else `isin:…`. NULL for a derivative. |

#### `core.issuer_identifier`

**Grain:** `(scheme, identifier)`. The issuer an LEI, or a CUSIP's first six
characters, belongs to. Derived whole at each load.

| Column | Type | Notes |
|---|---|---|
| `scheme` | TEXT, CHECK | `lei`: from positions that resolved to a security, else from those a `cusip6` link names, where that company still trades; kept when 90% of them agree. `cusip6`: from `core.security.cusip`; kept when all agree. |
| `identifier`, `cik` | TEXT | |
| `agreeing`, `observed` | INTEGER | The observations that give this CIK, of all. |
| `ingestion_run_id`, `loaded_at` | BIGINT FK, TIMESTAMPTZ | Lineage. |

**Privileges:** the schemas' defaults. `fafnir_ingest` writes all six; `fafnir_read`
reads the core and ref ones, `fafnir_ops` all; `fafnir_app` reads only
`ref.holdings_fund`.

### Funds loaded by hand (migration 0079, ADR 0047)

Mutual funds no vendor feeds, and funds' published splits. Written by `fafnir fund`
([operations.md](operations.md#mutual-funds-loaded-by-hand),
[ADR 0047](adr/0047-funds-loaded-by-hand.md)). The prices and distributions are ordinary
[`core.daily_price`](#coredaily_price--raw-daily-ohlcv---primary-fact)
and `core.corporate_action` rows with `source = 'operator'`.

#### `ref.manual_fund`

**Grain:** `security_id`. The funds `fafnir fund prices` loads, and no others.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT PK FK | |
| `note` | TEXT | Free text. |
| `added_by`, `added_at` | TEXT, TIMESTAMPTZ | |

#### `core.fund_mix`

**Grain:** `fund_mix_id`. One split of a fund's net assets along one dimension, as of a
date, as loaded. Of several for one `(security_id, dimension, as_of_date)` the highest
`fund_mix_id` is current; the others are what it corrected.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT FK | Any fund or ETF, not only one in `ref.manual_fund`. |
| `dimension` | TEXT, CHECK | `asset_class`, `region`, `country` or `sector`. |
| `as_of_date` | DATE | The day the shares are of. |
| `published_on` | DATE | When they were published, if given. A read as of an earlier day leaves the split out; where it is NULL, `as_of_date` stands in. |
| `source` | TEXT | Where the figures came from, in the operator's words. |
| `source_sha256` | TEXT | The file loaded. |
| `loaded_by`, `loaded_at`, `ingestion_run_id` | TEXT, TIMESTAMPTZ, BIGINT FK | Lineage. |

#### `core.fund_mix_weight`

**Grain:** `(fund_mix_id, label)`. **Units:** `weight` is a fraction of net assets, 0.35
for 35%.

| Column | Type | Notes |
|---|---|---|
| `label` | TEXT | A sector under the security master's name, a country by its ISO 3166 two-letter code; as given where fafnir has no such label, and always for an asset class or a region. |
| `label_given` | TEXT | The label in the file. |
| `weight` | NUMERIC, CHECK | Negative for borrowing or a short position. The weights of a split may add up to less than 1: the rest is not known. They never add up to more than 1.01. |

**Privileges:** the schemas' defaults, as for the tables above.

### Attribute snapshot (migration 0054, ADR 0030)

`core.security_attribute_snapshot`: the attributes fafnir holds only as of today,
recorded as they change, so their history accrues from the first snapshot on
([ADR 0030](adr/0030-estimation-universe-attributes-point-in-time.md)). Written by
`fafnir ingest attribute-snapshot`, a nightly upkeep step. **Grain:**
`(security_id, snapshot_date)`.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT, FK `core.security` | |
| `snapshot_date` | DATE | The day the state was recorded: the run's date in US Eastern time. A row holds from it until the security's next row. |
| `exchange_code` | TEXT | `core.security.exchange_code` that day. |
| `vendor_category` | TEXT | The category of the security's Sharadar row (open link, else latest; `stocks` before `funds`) that day. |
| `trading_currency` | TEXT | `core.security.currency` that day. |
| `is_etf`, `is_fund` | BOOLEAN | `core.security`'s flags that day. |
| `ingestion_run_id` | BIGINT, FK `ops.ingestion_run` | The snapshot run that recorded the row. |
| `recorded_at` | TIMESTAMPTZ | When it was written. |

**What a row means.** The first snapshot writes a row for every security; a later one
writes a row only for a security whose five attributes differ (`IS DISTINCT FROM`)
from its latest row. A second run on the same day replaces that day's rows with the
state it finds and drops a change undone within the day. A snapshot is never written
behind a later one. The five values are exactly `mart.v_security_universe`'s
`exchange_code_current`, `vendor_category_current`, `trading_currency_current`,
`is_etf_current` and `is_fund_current` that day (a test holds the two equal).
**Nothing before the first snapshot is known**, and nothing is inferred.

**Privileges:** 0001's default privileges for `core`: `fafnir_ingest` writes,
`fafnir_read` and `fafnir_ops` read; `fafnir_app` reaches it through
`mart.v_security_attribute_snapshot`.

## Schema: `mart`

### `mart.v_daily_price_adjusted` — adjusted OHLCV (VIEW)
**Grain:** `(security_id, trade_date)`. **Source:** `core.daily_price` ×
`core.adjustment_factor`. **Adjustment status:** **ADJUSTED (split + dividend),
derived on read.** Point-in-time stable.

| Column | Type | Notes |
|---|---|---|
| `security_id`, `trade_date` | | |
| `open` `high` `low` `close` | NUMERIC | Back-adjusted prices: the exact product of the raw price and the factor, unrounded, so a deep split history can neither round one to zero nor overflow on read (migrations 0008, 0013). |
| `volume` | NUMERIC | Back-adjusted volume (post-split share terms). Rounded to whole shares, not truncated. |
| `close_raw` | NUMERIC(20,6) | The unadjusted close, for reference. |
| `price_factor` / `volume_factor` | NUMERIC | The factor applied to this row. |

Both the factor and the adjusted price are unconstrained `NUMERIC` (migration 0013).
A cumulative factor is a *product* over a whole action history, so it spans orders of
magnitude a declared scale cannot hold in either direction: `NUMERIC(20,10)` overflowed
on a deep reverse-split history (which is what killed the 2026-08-27 backfill at step 5)
and rounded a deep forward-split history to `0.0000000000`. The arithmetic is exact
`Decimal` at 28 significant digits (`fafnir.ingest.adjustments.PRECISION`), pinned so
the factors are reproducible everywhere; ratios that terminate stay exact, and AAPL's
112:1 carries a relative error of ~1×10⁻²⁸. Display rounding is duk's job
(`duk.format_utils`), which never renders a non-zero price as zero.

**A cash dividend's factor** is (P0 − D) / P0 on every price before its ex-date, P0
the raw close before the ex-date (`fafnir.ingest.adjustments`). The adjusted
ex-date return is therefore P1 / (P0 − D) − 1, not CRSP's (P1 + D) / P0 − 1; the two
agree when the price falls by the dividend. fafnir keeps this convention (#490):
[`mart.fn_total_return_panel`](#the-bulk-panel-reads-views-and-function) says when the two differ.

### `mart.v_daily_price_raw` — unadjusted OHLCV (VIEW)
**Grain:** `(security_id, trade_date)`. **Source:** `core.daily_price`.
**Adjustment status:** **RAW — as traded**; a split shows as a real jump.

Columns: `security_id, trade_date, open, high, low, close, volume, vwap`. Lineage
columns (`source`, `ingestion_run_id`, `loaded_at`) are deliberately not exposed —
they are operational, not market data.

Added by migration 0020 so the unadjusted series has a `mart` name too. The explicit
name is the point: a client cannot read unadjusted prices while believing they are
adjusted. Partition pruning survives the view — a `security_id` + date-range query
plans identically to the same query against `core.daily_price`.

### `mart.v_symbol_lookup` — ticker → `security_id` (VIEW)
**Grain:** `(symbol, valid_from)`. **Source:** `core.symbol_xref` (passthrough).

Columns: `symbol, security_id, is_primary, valid_from, valid_to`. `NULL valid_to` =
currently valid. Deliberately **not** a resolver: the ladder (live ticker → primary
symbol → a ticker the security used to trade under) lives in the client, stated once
in `fafnir.db.repository` and copied once in `duk.datasource.db`. Its second rung
reads `mart.v_security_profile`, which is why resolution reads two views.

### `mart.v_security_profile` — descriptive profile (VIEW)
**Grain:** one row per `security_id`. **Source:** `core.security` + `ref.exchange` +
`core.v_security_classification` (with `ref.sector`, `ref.industry`) +
`core.company_profile`. Read live, unlike `security_latest`. Since 0039 (#109),
`sector_name` and `industry_name` are the feeding vendor's, as in `security_latest`;
the columns are unchanged.

Columns: `security_id, symbol` (`primary_symbol`), `company_name, asset_type,
exchange_code, exchange_name, sector_name, industry_name, currency, country, cik, isin,
cusip, is_actively_trading, is_etf, is_fund, ipo_date, delisted_date, market_cap_usd,
beta, source, first_seen_at, updated_at, description, description_loaded_at,
feed_frozen_on, feed_frozen_note` (the last two since 0045, ADR 0020).

Adds over `security_latest`: `exchange_name`, `cik`/`isin`/`cusip`, `ipo_date`,
`delisted_date`, `source`, `first_seen_at`, `updated_at`, `description` and
`description_loaded_at` (`core.company_profile.loaded_at`). It has no last bar. It is also
the relation `duk` resolves `cik:`/`isin:`/`cusip:` arguments against, which is why
the identifier columns belong on this view and not only on `core.security`. Its
`market_cap_usd` and `beta` are `core.security`'s: the vendor's company-screener
snapshot as last loaded (FMP's, frozen at the cutover for the securities Sharadar
feeds). **Not** history; do not use them in a backtest. `security_latest` derives its
own (#109).

### `mart.v_security_price_coverage` — what is held per security (VIEW)
**Grain:** one row per `security_id` with prices. **Source:** `core.daily_price`.

Columns: `first_trade_date, last_trade_date, bar_count, distinct_years,
calendar_span_days, min_close, max_close, zero_volume_bars`. Raw-series facts only.
Trailing returns, volatility and drawdown belong to the *adjusted* series and are
computed by the client (`duk.return_utils`), not here.

### `mart.v_security_action_summary` — corporate actions per security (VIEW)
**Grain:** one row per `security_id` with corporate actions. **Source:**
`core.corporate_action` + `core.adjustment_factor`.

Columns: `split_count`, `first_split_date`, `last_split_date`,
`last_split_numerator`/`_denominator`, `dividend_count`, `first_dividend_date`,
`last_dividend_date`, `last_dividend_amount`, `last_dividend_currency`,
`ttm_dividend_amount`, `adjustment_factor_rows`, `latest_factor_effective_date`,
`spin_factor_count`, `last_spin_factor_date`.

The split columns count share splits only (`split_kind = 'shares'`, 0048): a spin-off
stored as a split is in `spin_factor_count` and `last_spin_factor_date`, so a
company summary's "last split" is never a spin factor's ratio.

`ttm_dividend_amount` is the 365 days ending at **the security's own latest
ex-date**, not at `now()` — so the row does not change with the clock, and a
delisted security reports what it last paid rather than zero.

References no *numeric* column of `core.adjustment_factor` (only `COUNT(*)` and
`MAX(effective_date)`) on purpose: migration 0013 had to drop
`mart.v_daily_price_adjusted` to re-type those columns, and a second dependent view
would double that cost next time. A client wanting back-adjustment depth reads
`price_factor` from `mart.v_daily_price_adjusted`.

### `mart.v_corporate_action` — corporate actions, one row per event (VIEW)
**Grain:** `(security_id, action_type, ex_date)`. **Source:** `core.corporate_action`
(passthrough). Added by migration 0033 (#174).

Columns: `corporate_action_id, security_id, action_type, ex_date, record_date,
payment_date, declaration_date, split_numerator, split_denominator, dividend_amount,
currency, source, split_kind`. `action_type` is `split` or `dividend`; the ratios and the amount
are `NUMERIC(20,6)`, as stored. `source` says which vendor supplied the row, or
`operator` for one written by `fafnir actions add|redate` (ADR 0015 precedence).
`split_kind` (0048, the last column) is `spin_factor` for a spin-off stored as a
split, whose ratio is a price factor and no share change, and `shares` otherwise: a
reader putting share counts or per-share amounts in another day's terms takes the
`shares` splits only, as the warehouse's own readers do.
Lineage (`ingestion_run_id`, `loaded_at`) is left out, as in `mart.v_daily_price_raw`.

The event-level counterpart of `mart.v_security_action_summary`, which aggregates and
cannot say which dividends went ex between two dates. It is how a mart-only reader
lists corporate actions: portable's `pt ca sync` reads it to compare its ledger with
the warehouse. Like every `mart` view it is a grant to every reader (ADR 0009), and
it depends on the three numeric columns, so re-typing them means recreating it too.

### `mart.v_security_lifecycle` — when a security traded, and why it stopped (VIEW)
**Grain:** one row per `security_id`. **Source:** `core.security`,
`core.security_price_span`, `core.security_vendor_xref`, `core.vendor_security_event`.
Added by migration 0034 (#79); the trade dates read the stored span since 0072 (#473).

Columns: `security_id, symbol, company_name, minted_by, is_actively_trading,
first_trade_date, last_trade_date, delisted_date, delist_reason, delist_event_date,
acquirer_ticker, acquirer_name, acquirer_security_id, survivorship_complete_from`.

- `minted_by` is `core.security.source`: `fmp`, or `sharadar` for a dead issuer
  minted from Sharadar (#71).
- `delist_reason` is the vendor's terminal event, for a security that stopped
  trading (a `delisted_date`, or not actively trading). The values are
  `acquisitionby`, `mergerto`, `bankruptcyliquidation`, `regulatorydelisting`,
  `voluntarydelisting`, or a bare `delisted` when the vendor gives no reason. It
  is NULL for a live security, or one with no Sharadar link.
  - It is read from the security's Sharadar link: the open one, else the most
    recent.
  - A specific reason wins over `delisted` within 30 days of the last terminal
    event. An acquisition is recorded as both, on one date.
  - `mergerto` is the merged-away side; the survivor carries `mergerfrom`, which is
    not a reason.
- `acquirer_*` comes from an `acquisitionby` or `mergerto` event: the other party's
  ticker and name as the vendor spells them. `acquirer_security_id` is filled when
  fafnir holds the acquirer under an open Sharadar link. The vendor's `N/A` is NULL.
- `first_trade_date`, `last_trade_date` are the security's stored span
  (`core.security_price_span`): the same dates a `min()` and `max()` over its bars
  give, read with one index probe. NULL for a security with no bar.
- `survivorship_complete_from` is `1998-01-01`
  ([ADR 0016](adr/0016-sharadar-identity-and-survivorship-floor.md)): from then on
  the universe holds the issuers that died as well as those that live.

The vendor keys, the link evidence and the other lifecycle events stay in `core`.
Like every `mart` view it is a grant to every reader (ADR 0009).

### The statements, point in time (VIEWS and FUNCTIONS)
Added by migration 0036 (#95; [ADR 0018](adr/0018-bitemporal-fundamentals.md), plan
[§5.1–5.2](plans/fundamentals-sf1.md#5-the-mart-migrations-0036-0038)). The design and
the rules for reading the statements are ADR 0018's; these are its read seam.

**`mart.v_income_statement_versions`, `mart.v_balance_sheet_versions`,
`mart.v_cash_flow_statement_versions`** (VIEWS). **Grain:** the core table's: one row
per version of a period, per load.
- **Columns:** `security_id, period_type, fiscal_date, calendar_date, fiscal_year,
  fiscal_period, version_no, known_from, known_to, knowledge_source, filing_date,
  loaded_at, superseded_at, reported_currency`, then the table's line items.
- **Left out:** `extra` (SF1's vendor metrics are never read through mart: ADR 0019;
  its share factor is, through `mart.v_share_factor_versions`), `vendor_key`,
  `content_hash`, `source` and `ingestion_run_id`.

**`mart.fn_statements_as_of(as_of DATE)`** (FUNCTION) returns, per
`(security_id, period_type)`, the latest `fiscal_date` with a version in force at
`as_of`.
- **Joining.** The three statements join on `fiscal_date`, never on knowledge dates. Each
  is read at its own version in force. A statement the period lacks is NULL.
- **Columns:**
  - `security_id, period_type, fiscal_date, calendar_date, fiscal_year, fiscal_period,
    reported_currency`;
  - `known_from`: the latest of the three, since the row was not knowable before it;
  - `knowledge_source`: the weakest of the three, `estimated` then `observed` then
    `filed`;
  - `has_income, has_balance_sheet, has_cash_flow`;
  - per statement, `<statement>_version_no, <statement>_known_from,
    <statement>_knowledge_source`, with prefixes `income`, `balance_sheet`, `cash_flow`;
  - then every line item.
- **Share counts** are in the terms of their statement's `_known_from` (ADR 0019).
- **For backtests:** nothing in it was knowable after `as_of`.

**`mart.fn_statements_as_of(as_of DATE, load_as_of TIMESTAMPTZ)`** is the same read, as
fafnir held the statements at `load_as_of`:
- the rows loaded by then and not yet superseded;
- a version loaded later is ignored, and its predecessor read as open.

It reproduces a past run.

**`mart.fn_fundamentals_ttm(as_of DATE)`** (FUNCTION) gives the trailing twelve months
for every quarter-end of the income statement in force at `as_of`.
- **Flows** sum four contiguous quarters, each at its version in force at `as_of`, or
  are NULL. A flow NULL in any of the four is NULL. There is never a partial sum.
- **Contiguous** means consecutive fiscal labels, each period end 8 to 18 weeks after the
  one before. A retailer's 16-week first quarter is included.
- **Stocks and share counts** take the latest quarter: a balance-sheet item is never
  summed.
- **No derived Q4 and no year-to-date de-cumulation:** SF1 files Q4 and its quarters are
  discrete (#83).
- **Columns:**
  - `security_id, fiscal_date, calendar_date, fiscal_year, fiscal_period,
    reported_currency`;
  - `ttm_quarters_used` (1–4, from the income statement) and `cash_flow_quarters_used`;
  - `has_balance_sheet`;
  - `known_from`: the latest of every constituent, since a TTM figure is not knowable
    before its last quarter;
  - `knowledge_source`: the weakest;
  - `income_known_from` and `balance_sheet_known_from`: the latest quarter's, the share
    terms of its counts;
  - then every line item.
- **Average balances** for ROE-like ratios are the panel's (#100).

**`mart.v_statements_current`** and **`mart.v_fundamentals_ttm`** (VIEWS) are the two
functions as of `current_date`: for screening and dashboards, **not for backtests**.

**How they run.**
- **Rights.** The functions are plain SQL, `STABLE`, and run with their caller's
  rights. They read only the definer-rights views above, so a mart-only role needs no
  `core`.
- **Inlining.** The planner inlines them, so a filter on `security_id` reaches the
  statement tables' indexes.
- **EXECUTE** is granted to `fafnir_read`, `fafnir_app` and `fafnir_ops`, and revoked from
  PUBLIC.

### The factor panel (MATERIALIZED VIEW and FUNCTIONS)
Added by migration 0037 (#100; plan
[§5.3](plans/fundamentals-sf1.md#53-the-factor-panel-100), ADR 0018, ADR 0019). The
factor definitions and their literature are in
[fundamentals.md](fundamentals.md#the-factor-panel-100).

**`mart.fundamental_panel`** (MATERIALIZED VIEW). **Grain:** `(security_id,
as_of_date)`, unique (`ux_fundamental_panel`); also indexed on `(as_of_date)` and
`(sector_name, as_of_date)`. **Cadence:** `fafnir db refresh-marts`
(`maintenance.MATVIEWS`, after `mart.security_latest`).
- **`as_of_date`** is the last trading day of each month from 1998-01 (decision 4):
  NYSE's in `ref.trading_calendar`, or the month's last weekday where the calendar
  does not reach.
- **A row** is a security that traded in the week to `as_of_date` (a raw close > 0) and
  had a basis period then. Dead issuers keep their rows while they traded. A secondary
  share class has no statements and no row.
- **Created empty.** A read is refused until the first refresh, which runs plainly;
  later ones run concurrently.
- **The standing invariant:** `count(*) WHERE known_from > as_of_date` is 0.
- **Readers.** `duk fa --as-of` (one row) and `duk sc --as-of` / MCP `factor_screen`
  (one month-end's cross-section, through `duk.datasource.db.cross_section`;
  [duk.md](duk.md#sc--screen-the-universe-point-in-time)). Both resolve a date to
  the last month-end on or before it.

**`mart.fn_fundamental_panel(as_of_dates DATE[], extra_lag_days INTEGER DEFAULT 0)`**
(FUNCTION) is the panel at any dates. Every factor is defined in it once; the
matview and the snapshot select it.
- **Statements** are read as known at `as_of_date - extra_lag_days`; prices at
  `as_of_date`. A negative lag returns no rows.
- **The basis** is the security's latest period known then: the TTM of four contiguous
  quarters (`mart.fn_fundamentals_ttm`'s rule), or a fiscal year with its income
  statement where that is newer. The TTM wins a tie. A basis that ended more than 730
  days before gives no row.
- **Year-ago and three-years-ago** periods are the same basis labelled 4 and 12 quarters
  back, as known at the same date, within 730 and 1,826 days of the basis. Growth
  compares versions in force at one date.

**`mart.fn_fundamental_snapshot(as_of DATE, extra_lag_days INTEGER DEFAULT 0)`**
(FUNCTION) is the panel function at one date, for daily as-of reads.

**`mart.fn_ratio(num, den)`** and **`mart.fn_growth(cur, prior)`** (FUNCTIONS) are the
denominator rule, written once: `num / den` when `den > 0`, else NULL; `cur / prior - 1`
when `prior > 0`, else NULL. A numerator keeps its sign. Nothing is winsorized,
clipped or filled.

**Columns** (the panel's and both functions'):

| Group | Columns |
|---|---|
| Keys, context | `security_id, as_of_date, exchange_code, sector_name, industry_name, trading_currency, reported_currency, currency_mismatch` |
| The basis | `basis` (`ttm` or `annual`), `fiscal_date, fiscal_year, fiscal_period, known_from, knowledge_source, days_since_filing` (`as_of_date - known_from`), `ttm_quarters_used` (4, or NULL for a year) |
| Market state | `price_date` (the close's day, at most 6 days before), `close_raw, close_adjusted, shares_outstanding_as_of, market_cap, enterprise_value` |
| Value | `earnings_yield, book_to_price, sales_to_price, cash_flow_to_price, fcf_yield, ev_to_ebitda, ev_to_sales, ev_to_ebit, ev_to_fcf` |
| Quality | `roe, roa, roic, gross_profitability, gross_margin, operating_margin, net_margin, asset_turnover, accruals, net_operating_assets` |
| Safety | `debt_to_equity, net_debt_to_ebitda, interest_coverage, current_ratio, quick_ratio, altman_z, piotroski_f` (0–9) |
| Growth | `revenue_growth_yoy, eps_growth_yoy, revenue_cagr_3y, net_income_growth_yoy` |
| Investment, issuance | `asset_growth_1y, capex_to_sales, net_share_issuance_1y` |
| Payout | `dividend_yield_ttm, buyback_yield_ttm, shareholder_yield` |
| Share factor | `share_factor` (0043, the last column): SF1's, applied; NULL with no count |

- **Share terms** (ADR 0019 §3). `shares_outstanding_as_of` is the basis's count put in
  `as_of_date`'s terms with the warehouse's share splits (`mart.v_corporate_action`,
  `split_kind = 'shares'`; a spin factor changes no count, 0048), the list the raw
  prices follow. `market_cap` is the raw close times it: never a vendor snapshot. EPS
  and dividends per share are in the same terms.
- **The share factor** (0043; [ADR 0019's amendment](adr/0019-derived-metrics-not-vendor-metrics.md#amendment-2026-11-daily-market-cap-and-the-share-factor)).
  SF1's `sharefactor` turns the count into the traded line's: an ADR's ratio, or a
  multi-class issuer's primary class.
  - **Which:** the basis period's income version in force at the knowledge date, read
    through the panel's own states; 1 where SF1 gave none. Where SF1 printed 0.0 (an
    ADR's ratio below its precision) the factor is unknown and the panel gives no
    `market_cap`, EV, yield or per-share value (0074).
  - **Where:** `market_cap` is `close_raw × shares_outstanding_as_of × share_factor`, so
    `enterprise_value` and every ratio to them carry it, Altman Z's market-value term
    included. `mart.fn_daily_market_cap` gives the same cap on the same day (a test
    holds them equal).
  - **Per-share and issuance measures are in traded units, as the price is.** EPS (so
    `eps_growth_yoy`) is net income to common over weighted shares × the factor.
    `net_share_issuance_1y` and Piotroski's issuance point compare count × factor, each
    period with its own, so a class conversion (BRK's A into B) is not issuance. An
    ADR's factor is constant, so neither moves for one.
  - **`shares_outstanding_as_of` stays SF1's count**, as in the daily function.
  - **Cost:** reading the factor costs a second scan of the income versions. On a
    synthetic load of 500 securities and 93 month-ends, the panel function took about
    7 s with it and 6 s without.
- **`enterprise_value`** is market cap plus total debt less cash. It omits minority
  interest and preferred stock: SF1 carries no balance for either.
- **`currency_mismatch`**: the statements are not in the trading currency. Every ratio
  of a statement figure to the price is then NULL, as are `enterprise_value` and
  `altman_z`. Ratios within the statements stand.
- **The ratios are doubles**; the money columns are `numeric`.

**How they run.**
- **Rights.** Plain SQL with the caller's rights, reading only definer-rights mart
  views. EXECUTE goes to `fafnir_read`, `fafnir_app` and `fafnir_ops`, and is revoked
  from PUBLIC.
- **Once per state.** A TTM, or a joined year, changes only when a version under it
  starts or ends. The panel function computes each once per such state and reads every
  date from it, so many dates cost about what one does. A test holds its TTM equal to
  `mart.fn_fundamentals_ttm`'s at every month-end of a history with a restatement, a
  late filing and a missing quarter.
- **Planner settings.** The panel function runs with `enable_nestloop = off` and
  `jit = off` (function-level `SET`). Its materialized steps hide their row counts, and
  nested loops over them were quadratic. Steering off them lifts the plan's cost over
  the JIT thresholds, and compiling would take longer than running. Being `SET`, it is
  not inlined: a filter on `security_id` applies to its result.
- **Cost, on a synthetic load** of 1,000 securities, 1998–2026, 6.6 million daily bars
  and a third of quarters restated: the full refresh took **45 s** (291,430 rows), and
  one date about 3 s. Production's is recorded on #92, after the backfill (step 9). On
  2026-10-31 the production panel held about 1.83M rows (1.16 GB).

### Daily market cap (FUNCTION and VIEW)
Added by migration 0042 ([ADR 0019 §5 and its 2026-11 amendment](adr/0019-derived-metrics-not-vendor-metrics.md#amendment-2026-11-daily-market-cap-and-the-share-factor)).
The input to cap-weighted index construction; `duk mc`, `duk ph --mcap` and the MCP tool
`market_cap_history` read it.

**`mart.fn_daily_market_cap(security_ids BIGINT[], start_date DATE DEFAULT NULL,
end_date DATE DEFAULT NULL)`** (FUNCTION). **Grain:** one row per raw bar of each
security in `[start_date, end_date]` (NULL leaves that end open), ordered by
`security_id, trade_date`.

| Column | Type | Meaning |
|---|---|---|
| `security_id`, `trade_date` | BIGINT, DATE | the bar |
| `currency` | TEXT | the trading currency, which `market_cap` is in (`USD` where none is held) |
| `close_raw` | NUMERIC | the close as traded (**raw**) |
| `shares_outstanding` | NUMERIC | the count in force, in `trade_date`'s share terms, to the whole share |
| `share_factor` | NUMERIC | SF1's share factor applied (1 where SF1 gives none); NULL with no count, or where SF1 printed 0.0 (unknown, 0074) |
| `market_cap` | NUMERIC | `close_raw × shares_outstanding × share_factor`; NULL with no count or no known factor |
| `fiscal_date`, `known_from` | DATE | the balance sheet the count came from |

- **The count** is `shares_outstanding` (SF1's `sharesbas`) of the latest balance sheet
  in force on the day, if it ended within 730 days. Versions and timelines are ADR
  0018's.
  - **Steps:** it changes on a filing's `known_from`. Between filings only splits move
    it: × the warehouse's share splits with an ex-date in `(known_from, trade_date]`,
    the expression of the factor panel and `mart.v_security_attributes`. A spin factor
    (`split_kind = 'spin_factor'`, 0048) is no share change and does not move it: before
    0048 the count across a spin-off was × its ratio until the next balance sheet
    (VHI 2007-03-27 to 05-07: 255.9M shares for 114.1M, #283).
  - **No look-ahead:** a later restatement or filing never reaches an earlier day.
  - **Excluded:** superseded rows.
- **The share factor** is the same period's income version's in force on the day
  (`mart.v_share_factor_versions`). It is an ADR's ratio (TSM 0.2), or a multi-class
  issuer's conversion to its primary class (BRK.B about 1.52). 1 where SF1 gives
  none. Where SF1 printed 0.0, a ratio below its precision (AKTX, NCNA, TRO and 12
  more), the factor is unknown and there is no cap (0074): before 0074 it read as 1,
  and the ADR's price times the ordinary count gave caps in the trillions.
- **No cap** for a fund, an ETF, a security Sharadar does not feed, a secondary share
  class (its issuer's primary class counts every class), before the first filing, or
  from the 731st day after the latest balance sheet ended. There is no float
  adjustment.
- **Never adjusted.** A dollar amount needs none: across a split the raw close and the
  count move inversely and the cap is continuous.
- **How it runs.**
  - **The segments:** what is in force changes only on a version's `known_from` or
    `known_to`, a balance sheet's 731st day, or a split's ex-date. Those days cut each
    security's span into segments. The count, factor and split product are found once
    per segment, and each bar takes its segment's from a running count.
  - **Measured** on a synthetic load: 500 securities over 2018–2026 (1.15M bars, 25,500
    balance-sheet versions) in 4.7 s, one year of them in 0.4 s, and one security's
    whole history in 20 ms.
  - **Rights:** plain SQL, `STABLE`, reading only definer-rights mart views. EXECUTE goes
    to `fafnir_read`, `fafnir_app` and `fafnir_ops`, and is revoked from PUBLIC.

**`mart.v_share_factor_versions`** (VIEW). **Grain:** `core.income_statement`'s, one row
per version of a period, per load.
- **Columns:** `security_id, period_type, fiscal_date, version_no, known_from, known_to,
  knowledge_source, loaded_at, superseded_at, share_factor`.
- **`share_factor`** is `extra.vendor_metric.sharefactor` where that is a positive
  number, else NULL. It is the one key of `extra` mart reads (ADR 0019's amendment).

### `mart.v_industry_fundamentals` — the panel by sector and industry (VIEW)
Added by migration 0038 (#101; build prompt §5.4). **Grain:** `(group_level, as_of_date,
sector_name, industry_name)`. **Source:** `mart.fundamental_panel`, so it is as fresh as the
panel's last refresh.
- **`group_level`** is `sector` (`industry_name` NULL) or `industry` (both names). A security
  without a sector, or an industry, is in no group at that level.
- **`n_securities`**: the group's panel rows that month. **A group of fewer than three has no
  row.**
- **Per metric** (`market_cap, earnings_yield, book_to_price, sales_to_price, fcf_yield,
  ev_to_ebitda, roe, gross_profitability, operating_margin, accruals, debt_to_equity,
  interest_coverage, revenue_growth_yoy, asset_growth_1y, dividend_yield_ttm,
  shareholder_yield`):
  - `<metric>_n`: its non-NULL values;
  - `<metric>_p25`, `_median`, `_p75`: `percentile_cont` over those values. They are NULL
    when fewer than three are present, so a median of two companies never passes for a
    sector norm. `_n` still shows how many there were.
- **Classification is today's**, as in the panel: the security master's current sector and
  industry, not as they were at `as_of_date`. `market_cap` is in the trading currency.
- **Filters** on `as_of_date`, `sector_name` or `group_level` reach the panel's indexes. One
  month-end reads in milliseconds; the synthetic thousand securities' whole history (7,765
  groups) in about 0.1 s.

### `mart.security_fundamentals_latest` — each security's factors now (MATERIALIZED VIEW)
Added by migration 0038 (#101; build prompt §5.5). **Grain:** one row per `security_id`
(unique, `ux_security_fundamentals_latest`). **Source:**
`mart.fn_fundamental_snapshot(current_date)` joined to `core.security`. **Cadence:** `fafnir
db refresh-marts`, after the panel (`maintenance.MATVIEWS`).
- **Columns:** `security_id, symbol, company_name`, then the snapshot's columns after
  `security_id` (the panel's, above).
- **A row** is a security that traded in the week to the refresh and has a basis then.
- **For screens, not backtests:** it is as of the last refresh. `mart.security_latest`
  keeps its own columns (re-defined by 0039, #109): `duk ls`'s screener reads it.
  `duk sc` without `--as-of`, and MCP `factor_screen` without `as_of`, read this.
- **Created empty.** A read is refused until the first refresh, which runs plainly; later
  ones run concurrently. About 3 s on the synthetic thousand securities.

### `mart.v_security_dq_open` — open DQ flags per security (VIEW)
**Grain:** one row per open `dq_flag_id` that names a security. **Source:**
`ops.data_quality_flag WHERE resolved_at IS NULL AND security_id IS NOT NULL`.

Columns: `dq_flag_id, security_id, check_name, severity, table_name, record_key,
detected_at`.

Flags with no security never appear: dorq's cross-sectional `dorq_cohort_*` and
`fundamentals_unmapped_fields`. Accepted flags never appear either, since an
accepted flag is resolved. The open queue's total is therefore
`ops.data_quality_flag`'s, not this view's.

The only relation exposing `ops` outside `fafnir_ingest`, and a deliberately narrow
one ([ADR 0009](adr/0009-mart-is-the-read-seam.md)). Open flags only; `record_key`
(dates and tickers) is included so a reader can name the offending bar; `detail` is
excluded because `adjustment_failed` writes a raw Python exception string into it.
`resolved_by`/`resolution_note` are kept off by the `resolved_at IS NULL` filter —
**that safety is in the `WHERE` clause**, so widening this view to resolved flags
means excluding those columns explicitly. Full triage stays with `fafnir dq list`.

### `mart.security_latest` — screening snapshot (MATERIALIZED VIEW)
**Grain:** one row per `security_id`. **Source:** `mart.v_security_attributes` (since
0039, #109; before it, `core.security` and the latest `daily_price`). **Cadence:**
refreshed on schedule (`fafnir db refresh-marts`), first of the matviews. duk's screener
and the MCP `screen_securities` read it.

The columns, names, types and order are as they were before #109 (duk's screener
contract). Where each comes from:

| Column | Source |
|---|---|
| `security_id`, `symbol`, `company_name`, `asset_type`, `exchange_code`, `currency`, `country`, `is_actively_trading`, `is_etf`, `is_fund` | `core.security` |
| `sector_name`, `industry_name` | the feeding vendor's: `core.v_security_classification` |
| `market_cap_usd` | **derived** where SF1 holds the shares (`mart.v_security_attributes`), else `core.security`'s vendor snapshot |
| `beta` | **derived** from a year of daily returns on SPY's where there are 120 of them, else `core.security`'s |
| `last_trade_date`, `last_close`, `last_volume` | the latest raw bar in `core.daily_price` |

`market_cap_usd` is cast to `NUMERIC(24,2)` and `beta` to `NUMERIC(12,6)`, the types
the contract always had. A derived value is therefore rounded here, unlike in
`mart.v_security_attributes`. Unique on `security_id` (`ux_security_latest_id`, which
lets the refresh run concurrently) and indexed on `symbol`. It holds every security,
delisted ones included (33,889 rows on 2026-10-31); `duk ls` and `screen_securities`
filter to `is_actively_trading` unless asked not to.

Which values are derived, and as of when, is in `mart.v_security_attributes`.

### `mart.v_security_attributes` — the screener's attributes by precedence (VIEW)
Added by 0039 (#109; [ADR 0015 §4](adr/0015-multi-vendor-provenance-and-precedence.md),
[ADR 0019 §5](adr/0019-derived-metrics-not-vendor-metrics.md)). **Grain:** one row per
`security_id`. **Source:** `core.security`, `core.v_security_classification`,
`core.daily_price`, `core.balance_sheet`, `mart.v_corporate_action` and
`mart.fn_security_betas(current_date)`. Read live, so it computes every security's beta when read:
for screens, read `mart.security_latest`, which holds it as of the last refresh. No column
of `core.security` is written.

- **Classification:** `sector_name`, `industry_name` and `attributes_source` (`sharadar`,
  or the `core.security.source` that wrote the pair), from the classification view below.
- **`market_cap_usd`:**
  - **How it is derived** (ADR 0019 §5, `mart.fn_daily_market_cap`'s expression on the
    last bar): the last raw close × `shares_outstanding` of the latest balance sheet in
    force on that day, ended within 730 days, put in that day's share terms with the
    warehouse's share splits (no spin factor, 0048), × the period's share factor (0042;
    1 where SF1 gives none). It is derived for USD-traded securities only. A test holds
    it equal to the function.
  - **The record:** `market_cap_source` is `derived`, `market_cap_as_of` the close's date,
    `market_cap_fiscal_date` the balance sheet's period.
  - **Otherwise** (no SF1 shares: funds, ETFs, secondary share classes, names Sharadar
    does not cover) it is `core.security.market_cap_usd`, and `market_cap_source` names
    its vendor. That is the vendor's last snapshot, frozen since the cutover for the
    securities Sharadar feeds.
- **`beta`:**
  - **How it is derived:** the slope of the security's daily adjusted returns over the
    last 365 days on SPY's over the same intervals. A security that skipped days is
    matched to the market's move over the same span.
  - **The record:** `beta_source` is `derived`, `beta_as_of` the last return's date,
    `beta_returns` how many there were.
  - **Otherwise:** with fewer than 120 returns, or no SPY in the warehouse, it is
    `core.security.beta`, and `beta_source` names its vendor.
- **`last_trade_date`, `last_close`, `last_volume`:** the latest raw bar.
- **Columns, in order:** `security_id, symbol, company_name, asset_type,
  exchange_code, sector_name, industry_name, attributes_source, currency, country,
  is_actively_trading, is_etf, is_fund, market_cap_usd` (numeric), `market_cap_source,
  market_cap_as_of, market_cap_fiscal_date, beta` (double precision), `beta_source,
  beta_as_of, beta_returns, last_trade_date, last_close, last_volume`.
- **A guard on beta:** a derived beta whose absolute value is 10⁶ or more is discarded
  for the vendor's (migration 0039): a slope too steep for `security_latest`'s
  `NUMERIC(12,6)` comes from a degenerate series, not a beta.

**`mart.fn_security_betas(as_of DATE)`** (FUNCTION, 0039) returns `security_id, beta,
returns, as_of_date`: the regression of each security's daily adjusted returns over the
365 days to `as_of` on SPY's over the same intervals, where there are at least 120 of
them.
- **It reads mart only:** `mart.v_daily_price_adjusted`, and `mart.v_symbol_lookup` for
  SPY. A mart reader may therefore call it, and EXECUTE is for the read roles only.
- **It is a function, not part of the view,** so no view depends on
  `mart.v_daily_price_adjusted`, which 0013 drops and re-creates.

### `core.v_security_classification` — the classification readers see (VIEW)
Added by 0039 (#109); 0040 completes its industry aliases. **Grain:** one row per
`security_id`. Columns: `security_id, sector_id, industry_id, attributes_source`.

- **The feeding vendor's.** A security Sharadar feeds (an open `is_feed` link in
  `core.security_vendor_xref`) takes Sharadar's TICKERS sector and industry
  (`core.vendor_security`, the `stocks` row, else `funds`). They are mapped onto fafnir's
  names as `sharadar_map.map_classification` maps them when it mints: case, commas and
  spacing ignored, and its industry aliases: every industry Sharadar spells otherwise
  than FMP's vocabulary (69 in the 2026-10-28 TICKERS). A test holds the two equal.
- **A pair.** Sector and industry come together from Sharadar when its sector maps, else
  from `core.security`, so a sector and an industry from different vendors are never
  mixed. Sharadar's industry may then be NULL, which the classification check flags.
- **Every other security** reads `core.security`'s pair.
- **Readers.** `mart.v_security_profile`, `mart.v_security_attributes` and the
  `security_missing_classification` check (`dq run`) read it. It is plain joins, so a
  filter on `security_id` reaches the indexes.

---

### The factor platform's views (VIEWS)

Migration 0049, [ADR 0024](adr/0024-factor-storage-postgres-and-parquet.md). The
read seam over the [`factor` schema](#schema-factor): definer rights, never
`security_invoker`. `duk factor ...` and the MCP tools `factor_models`,
`factor_exposures`, `factor_returns` and `factor_covariance` read them (milestone M7,
[duk.md](duk.md#factor--the-factor-api)); `mart.v_factor_model_config` is migration
0055's.

| View | One row per | Columns |
|---|---|---|
| `mart.v_factor_def` | factor | `factor_id`, `code`, `name`, `description`, `factor_family`, `definition_ref`, `definition_version`, `inputs`, `lookback_sessions`, `first_observed_date`, `status`, `created_at`, `retired_at` |
| `mart.v_factor_model` | model version and factor, in `position` order (a version with no factors is one row of NULLs) | `model_id`, `model_name`, `model_version`, `model_family`, `model_status`, `config_hash`, `start_date`, `published_at`, `position`, `factor_id`, `factor_code`, `factor_name`, `factor_family`, `role`, `definition_version`, `orthogonalize_against`, `descriptor_weights`. The configuration itself is not here; `config_hash` identifies it. |
| `mart.v_factor_run` | promoted run | `run_id`, `model_id`, `model_name`, `model_version`, `run_type`, `date_from`, `date_to`, `fu_version`, `fu_git_sha`, `config_hash`, `row_counts`, `status`, `started_at`, `finished_at`, `loaded_at`, `superseded_at`. **Not** `manifest`, `inputs`, `host` or `artifact_sha256`: they name relations, load ids and a machine, and are the operations tier's (`factor.run`). |
| `mart.v_factor_return` | model version, factor and session | `model_id`, `model_name`, `model_version`, `factor_id`, `factor_code`, `trade_date`, `factor_return`, `std_error`, `t_stat`, `run_id` |
| `mart.v_factor_regression_stat` | model version and session | `model_id`, `model_name`, `model_version`, `trade_date`, `n_obs`, `n_estu`, `r2`, `adj_r2`, `condition_number`, `run_id` |
| `mart.v_factor_covariance` | model version and session | `model_id`, `model_name`, `model_version`, `trade_date`, `n_factors`, `packed_upper`, `half_life_sessions`, `run_id` |
| `mart.v_factor_index_level` | index and session | `index_id`, `model_id`, `model_name`, `model_version`, `factor_id`, `factor_code`, `method`, `base_date`, `base_level`, `trade_date`, `level`, `index_return`, `run_id` |
| `mart.v_factor_diagnostic` | diagnostic | `run_id`, `model_id`, `model_name`, `model_version`, `trade_date`, `scope`, `name`, `factor_id`, `factor_code`, `value`, `threshold`, `breached` |
| `mart.v_factor_partition` | current Parquet file | `partition_id`, `run_id`, `dataset`, `model_id`, `year`, `path`, `sha256`, `row_count`, `date_from`, `date_to`, `columns`. Files with `is_current` false are left out. |
| `mart.v_factor_current_run` | model version and session | `model_id` (NULL: raw descriptors), `trade_date`, `run_id` |
| `mart.v_factor_model_config` | model version | `model_id`, `model_name`, `model_version`, `model_family`, `model_status`, `config_hash`, `start_date`, `config` (the full configuration as published; 0055). A reader needs `config.artifact` to serve a style's transformed exposure by the rule the model declares ([ADR 0026, amendment of 2026-12-04](adr/0026-factor-outputs-load-from-run-artifacts.md)). |

Units are the tables': returns are decimal (0.01 is 1%), covariance is daily
variance.

### The forecast platform's views (VIEWS)

Migration 0059, [ADR 0037](adr/0037-forecast-platform.md) and
[ADR 0038](adr/0038-forecast-storage.md). The read seam over the
[`forecast` schema](#schema-forecast): definer rights, never `security_invoker`.
`fafnir_read`, `fafnir_app` (and so norn's `norn_app`) and `fafnir_ops` read them;
`duk forecast ...` will (VM-A9, [ADR 0044](adr/0044-duk-forecast-reads.md)). Each
joins the model's name and version and the series' and entity's codes, so a reader
needs no table of `forecast`. `entity_code` is the aggregate's or asset class's
code; it is NULL for the factor level, reserved for Phase B.

| View | What it holds (its COMMENT) | Columns |
|---|---|---|
| `mart.v_forecast_model` | Forecast model versions with their series: one row per model version and series, in position order (a version with no series yet is one row of NULLs). config is in it: duk derives horizons from its cap-and-blend constants (ADR 0044). | `model_id`, `model_name`, `model_version`, `model_family`, `model_status`, `config_hash`, `start_date`, `config`, `published_at`, `promoted_at`, `position`, `series_id`, `series_code`, `series_name`, `target`, `level`, `method`, `unit`, `horizons`, `stored_horizons`, `cadence`, `role`, `definition_version`, `series_status` |
| `mart.v_forecast_series` | The series library, one row per series, with its benchmark's code. | `series_id`, `code`, `name`, `description`, `target`, `level`, `method`, `unit`, `horizons`, `stored_horizons`, `cadence`, `definition_ref`, `definition_version`, `inputs`, `min_history_sessions`, `benchmark_series_id`, `benchmark_code`, `fu_model_ref`, `first_origin`, `status`, `created_at`, `updated_at`, `retired_at` |
| `mart.v_forecast_aggregate_def` | The aggregates norn forecasts, one row per aggregate. | `aggregate_id`, `code`, `name`, `kind`, `universe`, `weighting`, `definition`, `definition_version`, `first_date`, `status`, `gate`, `created_at`, `updated_at` |
| `mart.v_forecast_asset_class_def` | The CMA asset classes, one row per class, with the proxy aggregate's code and the proxy ETF's current symbol (`core.security.primary_symbol`: a label, not an identifier; proxy_security_id is the identity). | `asset_class_id`, `code`, `name`, `construction`, `proxy_aggregate_id`, `proxy_aggregate_code`, `proxy_security_id`, `proxy_symbol`, `curve_series`, `duration_bucket`, `inception_date`, `first_origin`, `gap_note`, `status`, `created_at`, `updated_at` |
| `mart.v_forecast_run` | Promoted forecast runs, without the manifest, the input lineage, the host, the manifest's checksum or the load id (those are the operations tier's, in `forecast.run`). | `run_id`, `model_id`, `model_name`, `model_version`, `run_type`, `claimed_provenance`, `provenance`, `date_from`, `date_to`, `norn_version`, `norn_git_sha`, `arch_version`, `config_hash`, `row_counts`, `status`, `started_at`, `finished_at`, `loaded_at`, `superseded_at` |
| `mart.v_forecast_designated_run` | The designated run per model version and origin (model_id NULL: the realized set), with the provenance a reader reports. A reader of the store keeps only rows whose run_id is the one named here for their origin (ADR 0040 §4). | `model_id`, `model_name`, `model_version`, `origin_date`, `run_id`, `provenance`, `designated_at`, `replaced_run_id`, `reason` |
| `mart.v_forecast_partition` | The forecast store's current Parquet files: what duk opens. Paths are relative to the store. Which run is designated for an origin is `mart.v_forecast_designated_run`. | `partition_id`, `run_id`, `dataset`, `model_id`, `year`, `path`, `sha256`, `row_count`, `date_from`, `date_to`, `columns` |
| `mart.v_forecast_run_partition` | Every registered forecast Parquet file, current or not, with is_current and removed_at: what a read pinned to one run (duk --run) opens. A removed file is no longer in the store. Paths are relative to the store; mart.v_forecast_partition is the current files only. | `partition_id`, `run_id`, `dataset`, `model_id`, `year`, `path`, `sha256`, `row_count`, `date_from`, `date_to`, `columns`, `is_current`, `removed_at` |
| `mart.v_forecast_param` | Fitted parameters of aggregates and asset classes per model version, series, entity and refit, with the codes joined (entity_code NULL for the reserved factor level). | `param_id`, `model_id`, `model_name`, `model_version`, `series_id`, `series_code`, `level`, `entity_id`, `entity_code`, `refit_date`, `training_start`, `training_end`, `n_obs`, `params`, `loglik`, `converged`, `fallback_reason`, `run_id` |
| `mart.v_forecast_aggregate_state` | Daily next-session variance of aggregates and asset classes, with model, series and entity codes. Every derivable horizon comes from it (ADR 0038 §3). | `model_id`, `model_name`, `model_version`, `series_id`, `series_code`, `level`, `entity_id`, `entity_code`, `origin_date`, `var_h1`, `param_id`, `input_dq`, `flags`, `run_id`, `provenance` |
| `mart.v_forecast_aggregate_forecast` | Stored month-end horizons of aggregates and asset classes, with model, series and entity codes. variance is cumulative over the horizon. | `model_id`, `model_name`, `model_version`, `series_id`, `series_code`, `level`, `entity_id`, `entity_code`, `origin_date`, `horizon_sessions`, `variance`, `long_run_variance`, `blend_weight`, `input_dq`, `flags`, `run_id`, `provenance` |
| `mart.v_forecast_cma` | Capital market assumptions per model version, class, origin, horizon and statistic, with the class's code and gap_note (what is absent and why, printed with every CMA table). | `model_id`, `model_name`, `model_version`, `series_id`, `series_code`, `asset_class_id`, `asset_class_code`, `origin_date`, `horizon_sessions`, `statistic`, `value`, `assumptions`, `gap_note`, `run_id`, `provenance` |
| `mart.v_forecast_cma_implied` | The reverse-optimization cross-check per model version, class and month-end, with the class's code: implied returns beside the CMAs, never in their place. | `model_id`, `model_name`, `model_version`, `series_id`, `series_code`, `asset_class_id`, `asset_class_code`, `origin_date`, `reference_weight`, `in_matrix`, `weight`, `implied_excess`, `delta`, `run_id`, `provenance` |
| `mart.v_forecast_asset_class_covariance` | The asset-class covariance per model version, method and month-end: the upper triangle, row-major, in classes order, with the classes also as codes (class_codes). Monthly; a reader annualizes by x12. | `model_id`, `model_name`, `model_version`, `series_id`, `series_code`, `method`, `origin_date`, `n_classes`, `classes`, `class_codes`, `packed_upper`, `n_months`, `shrinkage`, `psd_min_eig`, `run_id`, `provenance` |
| `mart.v_forecast_aggregate_target` | Realized targets of aggregates and asset classes, with the entity's code. A pending target reads as pending, with NULL values: never a zero. | `level`, `entity_id`, `entity_code`, `origin_date`, `horizon_sessions`, `matured_on`, `realized_log_return`, `realized_variance`, `pending`, `pending_reason`, `n_members`, `n_members_pending`, `run_id` |
| `mart.v_forecast_pending_target` | Security targets waiting on a delisting return (and, once resolved, the run that scored them). | `security_id`, `origin_date`, `horizon_sessions`, `delisting_date`, `reason`, `run_id`, `resolved_run_id`, `resolved_at` |
| `mart.v_forecast_accuracy` | Accuracy aggregates with model, series and entity codes. Live and backfilled are separate rows; n_pending and n_refused are stated with every value. | `accuracy_id`, `model_id`, `model_name`, `model_version`, `series_id`, `series_code`, `horizon_sessions`, `level`, `entity_id`, `entity_code`, `slice`, `origin_month`, `measure`, `provenance`, `value`, `n`, `n_pending`, `n_refused`, `n_flagged_input`, `complete_through`, `run_id`, `computed_at` |
| `mart.v_forecast_diagnostic` | Diagnostics per run, with the model, series and entity named. | `diagnostic_id`, `run_id`, `model_id`, `model_name`, `model_version`, `series_id`, `series_code`, `origin_date`, `scope`, `name`, `level`, `entity_id`, `entity_code`, `value`, `threshold`, `breached` |

**Not in `mart.v_forecast_run`:** `manifest`, `inputs`, `host`, `artifact_sha256`
and `ingestion_run_id`. They name relations, load ids and a machine, and are the
operations tier's (`forecast.run`), as `mart.v_factor_run` leaves them out.
`mart.v_forecast_partition` leaves out files that are not current or have been
removed; `mart.v_forecast_run_partition` (migration 0071) lists every file, for a
read pinned to one run, which refuses a removed one with its date. Units are the tables': see [Schema: `forecast`](#schema-forecast).

### TIPS (VIEWS and FUNCTION)

Migration 0078, [ADR 0046](adr/0046-tips-reference-data-and-prices.md). The read seam over
the [TIPS tables](#tips-migration-0078-adr-0046), with their columns, grains and units;
`duk tips` reads them.

| Object | Grain | What |
|---|---|---|
| `mart.v_tips_security`, `mart.v_tips_auction`, `mart.v_tips_reference_cpi` | their tables' | Terms, auctions, the daily reference CPI. |
| `mart.v_tips_price` | `(cusip, price_date)` | Treasury's actual prices. |
| `mart.v_tips_price_estimate` | `(cusip, price_date, known_on)` | Every version of every estimate: take the latest `known_on`, or the latest up to a date. |
| `mart.v_tips_state` | relation | Rows, highest run and latest load, for a lineage block. |
| `mart.fn_tips_index_ratio(ref_cpi, ref_cpi_dated_date)` | a value | Treasury's index ratio: cut to six decimals, rounded to five. It may be below 1. |

### `mart.v_fund_mix`, `mart.v_fund_mix_state` — funds' splits (VIEWS)

Migration 0079, [ADR 0047](adr/0047-funds-loaded-by-hand.md). `duk fund mix` reads them.

| View | Grain | What it is |
|---|---|---|
| `mart.v_fund_mix` | `(fund_mix_id, label)` | [`core.fund_mix`](#corefund_mix) with its weights and the fund's symbol, every version. Filter on `is_current` for the newest load of each fund, dimension and date. |
| `mart.v_fund_mix_state` | relation | Rows, highest run and latest load, for a lineage block. |

### Treasury rates (VIEWS and FUNCTIONS)

Migration 0050, [ADR 0027](adr/0027-treasury-rates-from-fred.md). The read seam over
[the economic series](#economic-series-migration-0050-adr-0027): the views have
definer rights and are never `security_invoker`; the functions are plain SQL over
those views and `ref.trading_calendar`, `STABLE`, not `SECURITY DEFINER`, with
EXECUTE for the read roles only. `duk yc -S db`, the `rates` read and the MCP tool
`treasury_rates` read them. **Units:** percent per annum, as published; `rf_return`
is a decimal fraction (0.0001 is one basis point).

| Object | One row per | Columns |
|---|---|---|
| `mart.v_treasury_rate_vintage` (VIEW) | series, observation date and vintage | `series_code`, `yc_tenor`, `tenor_months`, `quote_convention`, `is_risk_free`, `obs_date`, `value`, `vintage_date`, `vintage_source` |
| `mart.v_treasury_rate` (VIEW) | series and observation date, at its latest vintage | `series_code`, `yc_tenor`, `tenor_months`, `obs_date`, `value`, `vintage_date`, `vintage_source`. **Today's knowledge**: not for a backtest. |
| `mart.fn_treasury_rate_as_of(as_of DATE)` (FUNCTION) | series and observation date, as known on `as_of` | `series_code`, `yc_tenor`, `tenor_months`, `obs_date`, `value`, `vintage_date`, `vintage_source`: each observation at its latest vintage published on or before `as_of`, and no observation first published after it. |
| `mart.fn_risk_free(start DATE, end DATE)` (FUNCTION) | NYSE session in the range | `trade_date`, `series_code`, `rate_pct`, `rate_obs_date`, `vintage_date`, `vintage_source`, `rate_carried`, `days`, `rf_return` |
| `mart.v_treasury_rate_state` (VIEW) | series, including one that holds nothing | `series_code`, `yc_tenor`, `tenor_months`, `relation` (the fact table: `core.economic_observation`), `observations`, `first_obs_date`, `last_obs_date`, `max_ingestion_run_id`, `latest_loaded_at`. What a bulk read's lineage block reports (ADR 0025). |

**`mart.fn_risk_free`, the rule.** It is the one place the risk-free return is
computed.

- **Which rate.** For session *t*, the latest observation of the risk-free series
  (`DTB3`) whose `vintage_date` is **before** *t*: a rate already published when the
  session opened. In steady state that is the rate observed two sessions back
  (observed on *t−2*, published on *t−1*). Nothing dated or published on or after *t*
  is read; `rate_obs_date` and `vintage_date` show what was.
- **The return.** `rate_pct` is a bank discount rate *d* (percent, ACT/360). Taken
  as a 91-day bill, its price per 1 of face is `P = 1 − d/100 × 91/360`; held to
  maturity it returns `1/P − 1` over 91 days. The return for `days` calendar days is
  `rf_return = (1/P)^(days/91) − 1`, and `days` runs from the previous session to
  this one (3 over a weekend, 4 over a long one). Worked: *d* = 5.22 gives
  *P* = 0.986805 and a one-day return of 0.000145975790.
- **Approximations.** Every bill is treated as having 91 days to run, and the yield
  as flat over the days the return covers. [ADR 0027](adr/0027-treasury-rates-from-fred.md#amendment-2026-12-02-what-m0a-built)
  first stated the simple form `d/100/360 × days`; the two differ in the seventh
  decimal place per day.
- **`rate_carried`.** True when `rate_obs_date` is older than two sessions back: the
  bond market was closed on a stock-market session (Columbus Day, Veterans Day, and
  MLK Day before 1998), or
  a load was late. The last rate is carried, and said to be.
- **No rate.** A session with no rate published before it (before the series is
  loaded) has NULL `rate_pct` and `rf_return`: never zero. `days` is NULL on the
  calendar's first session.
- **Sessions** are `ref.trading_calendar`'s NYSE open days, so the function answers
  only inside the calendar's span.


### Economic indicators (VIEWS and FUNCTIONS)

Migrations 0058, 0060, 0061 and 0062, [ADR 0032](adr/0032-indicator-vintages-and-availability.md) §3–§5 and
[ADR 0033](adr/0033-indicator-panels-transforms-and-composites.md) §1–§4, §6–§7
(#339, #383). The read seam over [the indicator tables](#economic-indicators-migration-0057-adrs-00310032):
the views have definer rights and are never `security_invoker`; the functions are
`STABLE`, not `SECURITY DEFINER`, run as the caller, and read only these views,
`mart.v_treasury_rate_vintage` and `ref.trading_calendar`. `fafnir_read`,
`fafnir_app` and `fafnir_ops` read the views and call the functions; `PUBLIC`
calls nothing. `duk.datasource.macro` reads them ([indicators.md](indicators.md)).
**Values** are `NUMERIC`, in the series' `units`; a withdrawn value is NULL, never
zero.

**The time rule.** A read is as of a date T or *latest*, and says which. As of T,
a vintage is known when `available_on < T` (the next-session rule, ADR 0032 §3), a
Treasury leg when `vintage_date < T`, an NBER turn when `announced_on < T`.
Nothing dated on or after T is read: the leakage test changes or deletes all of it
and requires every read to be byte-identical. *Latest* reads the newest vintage
and is labelled `latest (revised)`.

| Object | One row per | Columns |
|---|---|---|
| `mart.v_indicator_series` (VIEW) | series | The registry's fields: `code`, `source`, `source_code`, `title`, `units`, `frequency`, `seasonal_adjustment`, `geography`, `tier`, `licence` (ADR 0034), `release_time_et`, `lag_rule_days`, `derivation`, `derivation_version` (a composite's is its method's since 0062; the registry keeps it NULL), `inputs`, `composite_of`. |
| `mart.v_indicator_vintage` (VIEW) | vintage | `core.indicator_vintage` with `code`. |
| `mart.v_indicator_classification`, `mart.v_indicator_lifecycle` (VIEWS) | record | The records with `code` and `effective_to` (the next record's `effective_from`). |
| `mart.v_indicator_landing` (VIEW) | landed document | Its lineage only (contract, dismal version, sha256, run): never the payload. |
| `mart.v_nber_turn_announcement` (VIEW) | turn | `core.nber_turn_announcement`, with `basis` (`announced` or `stated`; migration 0060) as its last column. |
| `mart.v_indicator_state` (VIEW) | series, including one that holds nothing | `panel` now (`composite:<panel>` for a composite), `state`, `relation` (`core.indicator_vintage`, or `derived on read`), counts, ranges, `last_available_on`, `max_ingestion_run_id`, `latest_loaded_at`, and `last_available_age_days`, the one column read from the clock (US Eastern). What a lineage block reports. |
| `mart.v_indicator_latest` (VIEW) | `(code, obs_date)` | Every observation at its latest vintage, `read_basis = 'latest (revised)'`. A composite is its latest stored row of its method's version (0062). |
| `mart.v_indicator_composite_computation` (VIEW; 0062) | computation | `core.indicator_composite_computation` with `code`, and `dated_until` (the latest of its reads'). |
| `mart.v_indicator_composite_read` (VIEW; 0062) | `(computation_id, input)` | What each computation read: the lineage of a composite value (EI-R4). |
| `mart.v_indicator_composite_value` (VIEW; 0062, 0075) | composite row | The row's value, dates and version, `members_present`, `members_total`, `null_reason`, `computation_id`. |
| `mart.fn_indicator_composite_version(code)` (0062) | | A composite's method version; NULL for anything else. |
| `mart.fn_indicator_composite_value(code, obs, before, strict)` (0062) | | A building block of the reads: one month of a composite as known before `before`, strict or dated by the computation serving it. |
| `mart.v_indicator_licence` (VIEW; migration 0061) | series | `code`, `licence`, `licence_note`, `served_as` (`third_party` when the series is, or reaches one through its derivation's `indicator:` inputs or, for a composite, a member or any series ever classified into its panel; else `public`) and `third_party_inputs` (the restricted series reached, sorted). ADR 0034 §4; computed once for duk, the HTTP API and MCP, which withhold a `third_party` one from every reader not served them (EI-6). |
| `mart.v_indicator_release_calendar` (VIEW; migration 0061) | `(source, source_release_id, release_date)` | `release_date`, `source`, `source_release_id`, `release_name`, `press_release`, `kind` and `kind_source` (NULL where no reviewed file says), `codes` (the registry's series the release publishes now, sorted), `landing_id`, `ingestion_run_id`, `loaded_at`. A date is a schedule, not a guarantee that data is available on it. `duk macro calendar` reads it in an explicit range. |
| `mart.fn_indicator_as_of(as_of, codes, real_time)` | `(code, obs_date)` known as of `as_of` | The value, `value_text`, `vintage_source`, `realtime_start`, `realtime_end` (as known then), `available_on`, `available_at`, `dated_by_rule`, `strict_gap`, `hindsight`, `label_basis`, `derivation_version`, and the lineage arrays `vintage_ids`, `landing_ids`, `ingestion_run_ids`, `treasury_inputs`, `nber_turns`. |
| `mart.fn_indicator_vintages(codes, as_of, latest, start, end)` | vintage known as of `as_of` (or every one) | The revision history, with `realtime_end` as known then and `dated_by_rule`. A derived series stores none and is refused; a composite's is its stored rows (0062). |
| `mart.fn_indicator_transform(codes, as_of, latest, real_time, grid, transform, start, end)` | `(code, grid_date)` | `session_date`, `obs_date`, `period_end`, `value`, `level`, `base_obs_date`, `base_value`, `age_days` and `as_of`'s columns. |
| `mart.fn_indicator_panel_members(panel, as_of, latest)` | series | The active members of `leading`, `coincident`, `lagging` or `none` as of the date, by the record of use; `composites`: the composites active then (0062). `label` is refused (a label is never a feature). |

**Real-time modes** (an as-of read takes one; a latest read none). `strict`: a
`lag_rule` row whose `realtime_start` is on or after T is not read, and an
observation with nothing else known is a row with `strict_gap = true` and a NULL
value: never an older observation in its place. `dated`: the row is read, with
`dated_by_rule = true`. As of a date after `realtime_start` the row is ordinary.

**Grids.** `native`: every observation, all as known on T (one vintage set).
`session`: each NYSE session in `[start, end]`, the last observation known before
that session, read as known on it (the real-time diagonal); `age_days` is the
session less `available_on`. `month_end`: each calendar month-end, read as known
on the month's last session. An as-of read's range ends on or before T; the
session and month-end grids require both ends.

**Transforms**, each computed within the one vintage set of the row: `level`;
`diff` and `pct` (×100) against the previous observation; `log_diff` (NULL unless
both values are positive); `yoy` against the observation a year earlier (monthly
and quarterly: the same month; weekly: 364 days earlier; daily: the last
observation on or before the date a year earlier, within 7 days). For a series in
percent (`units` beginning `Percent`, or `pct_points`) `yoy` is the difference in
points, otherwise a percent change; a series with no units is refused. A row's
`available_on` is the later of its value's and its base's.

**Derived series** (`source = 'derived'`): `A - B` or `A / B` of the inputs the
registry names (`treasury:<code>` or `indicator:<code>`), computed on read from
each leg as known at the same date, on the dates both legs observe.
`available_on` and `realtime_start` are the later leg's, `realtime_end` the
earlier; a zero divisor is refused.

**Composites** (`composite_of` set; 0062): read from their stored rows of the
method's version, the latest with `available_on < T`. Stored in the dated mode:
a read as of T is served by the latest computation dated on or before T, and when
that computation read a winner a lag rule still dated on T (`T <= dated_until`)
the row is `dated_by_rule`, and a `strict_gap` under `strict`.

**Labels** (`panel = 'label'`; `USREC`, `USRECM`). A latest read is
`hindsight`. As of T, a vintage current at T (not dated by rule) is the value
(`label_basis = 'vintage'`). Otherwise the value is computed from the latest NBER
turn known before T (`announced_on < T`) at or before the month (`nber_turns` set,
`available_on` the later of the row's and the turn's `announced_on`): `label_basis
= 'announcement'` when that turn's `basis` is `announced`, and `'stated'` when it is
a turn before 1980 known from the stated date 1980-06-03 (migration 0060; a strict
read keeps both). The months:
`USRECM` is 1 from a peak's month through the next trough's, and `USREC` from the
month after the peak, both through the trough's month, as FRED defines the two
series. A peak announced
before its trough reads as a recession that continues. Where no known turn
answers, the stored value is returned with `hindsight = true` (strict: a gap).

### Regime runs (VIEWS)

Migration 0065, [ADR 0036](adr/0036-regime-probabilities-from-fu-artifacts.md) §2
and §6. Over [the regime tables](#regime-runs-migration-0065-ei-14); `fafnir_read`,
`fafnir_app` and `fafnir_ops` read them. Every probability here is a **filtered
probability; not a forecast**: the state of a month already observed at the as-of
date, estimated with parameters fitted then.

| View | Grain | What it is |
|---|---|---|
| `mart.v_regime_model` | `model_id` | The model versions: name, version, hash, document, input code. |
| `mart.v_regime_run` | `run_id` | Every loaded run with its model's name and version, as `core.regime_run` without the manifest, lineage and host. |
| `mart.v_regime_probability` | `(run_id, state)` | Every run's probabilities, research runs included, with the run's model, type, as-of date and reference month. |
| `mart.v_regime_realtime` | `(model, as_of, state)` | **The real-time path.** Per model version and as-of date, the daily run's probabilities, or the backfill run's where there is no daily one; research runs are not on it. Every row is what was known at its own as-of date, so the path is free of look-ahead by construction. |

### Classification history (VIEWS and FUNCTION)

Migration 0052, [ADR 0028](adr/0028-point-in-time-classification-from-edgar.md). The
read seam over [the classification history](#classification-history-migration-0052-adr-0028):
definer-rights views, never `security_invoker`, and a plain `STABLE` SQL function
over them and `ref.industry_map`, with EXECUTE for the read roles only. duk's
`classification` read uses them.

| Object | One row per | Columns |
|---|---|---|
| `mart.v_classification_history` (VIEW) | security, scheme and interval | `security_id`, `scheme`, `code`, `valid_from`, `valid_to`, `knowledge_source`, `source_ref` |
| `mart.fn_classification_as_of(as_of DATE, map_version TEXT DEFAULT NULL)` (FUNCTION) | security with a `sic` interval covering `as_of` | `security_id`, `sic_code`, `ff49_code`, `ff49_name`, `model_industry` (NULL without a map version, or where it does not map the code), `valid_from`, `knowledge_source`, `source_ref`. **Not `valid_to`**: when the interval ends is known only after `as_of`, and an as-of answer must not carry it. |
| `mart.v_classification_state` (VIEW) | — (one row) | `relation` (`core.security_classification_history`), `intervals`, `securities`, `max_ingestion_run_id`, `latest_loaded_at`. What a bulk read's lineage block reports (ADR 0025). |
| `mart.v_industry_map_version` (VIEW) | map version | `map_version`, `scheme`, `provenance`, `source_file`, `source_sha256`, `description`, `codes`, `loaded_at` |

### The bulk panel reads (VIEWS and FUNCTION)

Migration 0053, [ADR 0025](adr/0025-bulk-point-in-time-panel-reads.md). What duk's
bulk reads (`panel_prices`, `panel_statements`, `panel_universe`;
[duk.md](duk.md#panel--bulk-point-in-time-reads-with-a-lineage-block)) stand on.
Definer-rights views, never `security_invoker`, and a plain `STABLE` SQL function
over mart views and `ref`, with EXECUTE for the read roles only. Floating point
appears only where the reads cast for the model; the views and the function return
the stored `NUMERIC`.

| Object | One row per | Columns |
|---|---|---|
| `mart.v_daily_price_lineage` (VIEW) | `(security_id, trade_date)` | `security_id`, `trade_date`, `close` and `volume` (**RAW**), `ingestion_run_id`, `loaded_at`: the load that wrote the bar. `mart.v_daily_price_raw` leaves the lineage columns out (0020); a bulk read reports the highest run among the bars it returns, so they are exposed here. No `source`: the vendor stays out of the marts (ADR 0009). |
| `mart.fn_total_return_panel(start_date DATE, end_date DATE, security_ids BIGINT[] DEFAULT NULL)` (FUNCTION) | security and bar in the range | `security_id`, `trade_date`, `close_raw`, `close_adj` (= `close_raw × price_factor`), `price_factor`, `volume` (raw), `volume_factor`, `total_return` (`close_adj / close_adj of the previous bar − 1`, `double precision`), `prev_trade_date`, `sessions_spanned`, `currency`, `shares_outstanding`, `share_factor`, `market_cap`, `mcap_fiscal_date`, `mcap_known_from`, `ingestion_run_id`, `loaded_at`. See below. |
| `mart.v_statement_item_versions` (VIEW) | version and line item: `(security_id, statement, period_type, fiscal_date, version_no, loaded_at, item)` | `security_id`, `statement` (`income`, `balance_sheet`, `cash_flow`), `period_type`, `fiscal_date`, `fiscal_year`, `fiscal_period`, `item` (a column of `ref.statement_line_item`, or `share_factor`: SF1's, from `extra`, as `mart.v_share_factor_versions`), `value` (`NUMERIC`; **NULL kept**), `version_no`, `known_from`, `known_to`, `knowledge_source`, `reported_currency`, `loaded_at`, `superseded_at`, `ingestion_run_id`. In force at D: `superseded_at IS NULL AND known_from <= D AND (known_to IS NULL OR D < known_to)`. Share counts in the share terms of `known_from` (ADR 0019). |
| `mart.v_security_universe` (VIEW) | `security_id` | Events with their dates: `first_trade_date`, `last_trade_date`, `delisted_date`, `delist_reason`, `delist_event_date`, `acquirer_security_id`, `survivorship_complete_from` (from `mart.v_security_lifecycle`). `share_class_role`: `own` (holds income statements), `secondary` (exactly one other class with the same CIK holds them: `statements_security_id`), `none`; `minted_by`. **Today's state only**, each named `*_current`: `symbol_current`, `company_name_current`, `exchange_code_current`, `asset_type_current`, `is_etf_current`, `is_fund_current`, `is_actively_trading_current`, `country_current`, `trading_currency_current`, `reported_currency_current` (the latest income version's), `vendor_category_current` and `vendor_exchange_current` (Sharadar's `stocks` row, else `funds`), `cik_current`. Since 0067 the share class is found per security, not from a table of every holder built on each read: an `EXISTS` into `core.income_statement`, and the other classes of the CIK (normalised `ltrim(btrim(cik), '0')`; an empty one names no issuer) through `core.ix_security_cik_normalised` (0023). Same rows; 100 securities in about 0.2 s instead of 4 s on the host ([fafnir#428](https://github.com/rtrimble13/fafnir/issues/428)), warm. Cold, a batch still took about 2 s (EXPLAIN, 2026-12-19): the trade-date probes and the reported currency's sort, which 0072 replaces with `core.security_price_span` and `core.ix_income_statement_latest_currency` (`(security_id, known_from DESC, fiscal_date DESC) INCLUDE (reported_currency) WHERE superseded_at IS NULL`), one index probe each ([fafnir#473](https://github.com/rtrimble13/fafnir/issues/473)). |
| `mart.v_panel_input_state` (VIEW) | relation | `relation`, `max_ingestion_run_id` (NULL for a table that records none: `core.adjustment_factor`, `core.security`, `core.security_vendor_xref`), `latest_loaded_at` (`computed_at`, `updated_at` or `created_at` where that is the table's stamp), `row_count`. For `core.corporate_action`, `core.adjustment_factor`, the three statements, `core.security`, `core.security_vendor_xref`, `core.vendor_security` and `core.vendor_security_event`. What a bulk read's lineage block reports for a table it depends on as a whole. Since 0063 each aggregate is its own subquery: the maxima of the three statements and `core.corporate_action` (`ingestion_run_id`, `loaded_at`) and of `core.adjustment_factor` (`computed_at`) are an index probe each (indexes `ix_<table>_ingestion_run`, `ix_<table>_loaded_at`, `ix_corp_action_*`, `ix_adjustment_factor_computed_at`), and the counts an index-only scan, so a read no longer scans those tables' heaps. A read's `relation = ANY(...)` leaves the tables it does not name unread. |

**`mart.fn_total_return_panel`.**
- **The return** is the ratio of two adjusted closes read under today's factors. A
  split, a cash dividend or a spin factor between the two bars is in the ratio of
  their factors, so the return is total; a later action multiplies both by the same
  factor and does not move it.
- **The dividend convention** is fafnir's, not CRSP's (owner, 2026-12-22, #490). The
  closes before an ex-date carry the factor (P0 − D) / P0, P0 the raw close before
  it, so the ex-date's return is P1 / (P0 − D) − 1; CRSP's, a holder's, is
  (P1 + D) / P0 − 1. They differ by D · (P1 − (P0 − D)) / (P0 · (P0 − D)): zero when
  the price falls by exactly D, about the yield when it does not fall at all, which
  is almost always a misdated or spurious dividend (`dividend_no_drop` flags those;
  [operations.md](operations.md#a-dividend-the-close-does-not-fall-by)).
- **The previous bar** is the security's last bar before the row, even across a gap,
  found by an index probe per security for the range's first bar.
  `sessions_spanned` is the NYSE sessions between the two dates (1 for consecutive
  sessions; NULL when a date is outside the seeded calendar). A security's first
  bar, and a bar whose previous bar is more than 400 days earlier, have a NULL
  return: nothing is fabricated across a gap that long.
- **No delisting return.** A dead security's last row is its last bar; the factor
  model imputes the exit (fu ADR 0003).
- **Market cap** is `mart.fn_daily_market_cap`'s for the same securities and range,
  joined on the day: NULL on a day with no count in force.
- **The factors** come through `mart.v_daily_price_adjusted`, whose lookup is per
  row: it stays the one view that depends on `core.adjustment_factor`'s numeric
  columns, which 0013 had to drop it to re-type (0020's rule). The lookup costs about
  2 seconds for a year of every security. Measured on a synthetic year (5,300
  securities, 1.34M bars, 2.66M in the table, 148k factor rows) on 4 cores: about
  26 seconds in the database, of which about 20 are `mart.fn_daily_market_cap`
  ([sizing](plans/factor-platform-sizing.md)).

### Adjusted open, high, low and close (FUNCTION)

Migration 0056, [ADR 0041](adr/0041-panel-bars-bulk-ohlc-read.md). What duk's
`panel_bars` reads ([duk.md](duk.md#bars--adjusted-open-high-low-and-close)), for
range-based volatility estimators. A plain `STABLE PARALLEL SAFE` SQL function over
mart views and `ref`, never `SECURITY DEFINER`, with EXECUTE revoked from `PUBLIC` and
granted to `fafnir_read`, `fafnir_app` and `fafnir_ops`. It returns the stored
`NUMERIC`; the read casts to float. Nothing existing changed: `mart.fn_total_return_panel`
and the views it reads are as 0053 left them.

| Object | One row per | Columns |
|---|---|---|
| `mart.fn_bars_panel(start_date DATE, end_date DATE, security_ids BIGINT[] DEFAULT NULL)` (FUNCTION) | security and bar in the range (`security_ids` NULL: every security with a bar in it) | `security_id`, `trade_date`, `open_adj`, `high_adj`, `low_adj`, `close_adj` (each = the raw price × `price_factor`), `close_raw`, `price_factor` (the bar's cumulative price factor, today's, from `mart.v_daily_price_adjusted`), `volume` (raw), `prev_trade_date`, `prev_close_adj` (the previous bar's `close_raw × price_factor`), `sessions_spanned`, `ohlc_degenerate` (`boolean`), `ingestion_run_id`, `loaded_at`. |

**`mart.fn_bars_panel`.**
- **The previous bar** is `mart.fn_total_return_panel`'s, by the same query: the
  security's last bar before the row, even across a gap, and for the range's first bar
  its last bar within 400 days before `start_date`, found by an index probe per
  security. So `close_adj`, `prev_trade_date` and `sessions_spanned` equal that
  function's on every bar, and `close_adj / prev_close_adj − 1` is its
  `total_return`. `sessions_spanned` is the NYSE sessions between the two dates (1 for
  consecutive sessions; NULL for a first bar).
- **`ohlc_degenerate`** is true where the raw open, high, low and close are all equal:
  a mutual fund's NAV bar, or a stock's single trade. It is computed on the adjusted
  values, which are equal exactly when the raw ones are: each is the unrounded product
  of the raw price and the same factor, and the factor is positive
  (`ck_adj_factor_positive`). A flag, not a refusal: the reader decides.
- **Levels are under today's factors** and restate when a later action is loaded;
  ratios within a bar, and to the previous bar's adjusted close, do not (ADR 0041,
  the adjustment caveat).
- **The factor** is read per row through `mart.v_daily_price_adjusted`, which stays
  the one view that depends on `core.adjustment_factor`'s numeric columns (0020's
  rule).

### Data-quality flags on bars (VIEW, FUNCTION)

Migration 0066, [ADR 0042](adr/0042-forecast-data-quality.md) §1, fafnir#395. What
duk's `panel_dq_flags` reads ([duk.md](duk.md#dq-flags--data-quality-flags-on-bars)),
for norn's input rule: every flag on a bar in a range, **open or since resolved**, so a
reader at `t` applies "open as of t" from `detected_at` and `resolved_at` without
look-ahead. The view is definer-rights (never `security_invoker`) and the only mart
relation with resolved flags; the function is a plain `STABLE PARALLEL SAFE` SQL
function over it, never `SECURITY DEFINER`, with EXECUTE revoked from `PUBLIC` and
granted to `fafnir_read`, `fafnir_app` and `fafnir_ops`.

| Object | One row per | Columns |
|---|---|---|
| `mart.v_dq_flag_bar` (VIEW) | flag in `ops.data_quality_flag` on a bar | `flag_id` (`dq_flag_id`), `security_id`, `trade_date`, `check_name`, `severity`, `detected_at`, `resolved_at` |
| `mart.fn_dq_flags_panel(start_date DATE, end_date DATE, security_ids BIGINT[] DEFAULT NULL, min_severity TEXT DEFAULT 'error')` (FUNCTION) | flag on a bar in the range, of `security_ids` (NULL: all), at `min_severity` or above (`info` < `warn` < `error`) | the view's, ordered by `security_id`, `trade_date`, `flag_id` |
| `ops.dq_flag_bar_date(record_key JSONB)` (FUNCTION) | — | the date `record_key`'s `trade_date` (else `date`) names; NULL for another key or text that is not a calendar date. `IMMUTABLE`, never raises |
| `ops.ix_dq_flag_bar` (INDEX) | — | `(ops.dq_flag_bar_date(record_key), security_id)` where `table_name = 'core.daily_price'` and `security_id` is set |

- **On a bar**: `table_name = 'core.daily_price'`, `security_id` set, and a key naming
  a real date (`gap`, `outlier`, `price_*`, `dorq_*`). `stale` (`last_date`),
  `sparse_coverage`, `vendor_*` and cohort rows are not.
- **Not on the seam**: `detail`, `record_key`, `resolved_by`, `resolution_note`,
  `accepted_*` and `judgement_basis`. With resolved rows in the view, the column list
  is what keeps the human judgements off it (`test_the_bar_flag_seam_shows_resolved_flags_without_their_judgements`).
- **The index** makes a range read an index range scan rather than a pass over the
  queue (36 ms for two years of a synthetic 1.5 M-flag queue). Its expression never
  raises, so no key can abort the insert of a flag.
  `ops.dq_flag_bar_date` keeps `PUBLIC`'s EXECUTE: the view's readers call it.

### SEC filings and the attribute snapshot (VIEWS)

Migration 0054, [ADR 0030](adr/0030-estimation-universe-attributes-point-in-time.md).
What `panel_filings` and `panel_attribute_snapshots` read
([duk.md](duk.md#panel--bulk-point-in-time-reads-with-a-lineage-block)).
Definer-rights views, never `security_invoker`, granted to the three read roles.

| Object | One row per | Columns |
|---|---|---|
| `mart.v_security_cik` | `security_id` with a CIK | `security_id`, `cik` (ten digits, zero-padded), `cik_source` (`sharadar`: the security's Sharadar row, open link else latest; `master`: `core.security.cik`, Sharadar holding none), `cik_conflict` (both sources hold a CIK and they differ). The rule of the classification loader (ADR 0028). Not dated: a CIK is an issuer's for life. |
| `mart.v_security_filing` | `(security_id, cik, accession_no)` | `security_id`, `cik`, `filing_date` (EDGAR's index date), `form_type` (as the index writes it), `accession_no`, `ingestion_run_id`, `fetched_at`: every landed header (`landing.edgar_filing_header`), once per security its CIK belongs to. **Not every filing a company made**: at most one header per CIK and quarter from the quarterly indexes, preferring a status form (the 10-K and 10-Q family, 20-F, 40-F, 6-K), and one more where the nightly finds a status form for a quarter that had none. |
| `mart.v_security_attribute_snapshot` | `(security_id, snapshot_date)` | `security_id`, `snapshot_date`, `exchange_code`, `vendor_category`, `trading_currency`, `is_etf`, `is_fund`, `ingestion_run_id`, `recorded_at`: `core.security_attribute_snapshot` as is. |

---

### Short interest (VIEWS and FUNCTIONS)

Migration 0077. The reads over [the archive](#short-interest-migration-0077).
Definer-rights views, never `security_invoker`, granted to the three read roles.

| Object | One row per | What it gives |
|---|---|---|
| `mart.v_short_interest` | row of the latest version of each settlement date | `settlement_date`, `published_date`, `published_source`, `security_id`, `symbol`, `issue_name`, `exchange_code`, `market_class`, `short_position`, `previous_short_position`, `average_daily_volume`, `days_to_cover`, `is_split`, `is_revised`, `file_id`, `line_no`, `ingestion_run_id`. Today's knowledge, **not for backtests** |
| `mart.v_short_interest_versions` | row of every version | the same columns |
| `mart.fn_short_interest_as_of(as_of)` | row, of the version of each settlement date known on `as_of` | the same columns: nothing published after the date. **The backtest read** |
| `mart.v_short_interest_file` | `file_id` | the files held, without `content` |
| `mart.fn_short_interest_schedule(from, to)` | settlement date | `settlement_date` (the last session on or before the 15th, and the month's last) and `expected_date`, the seventh session after. It gives exactly the dates of the 216 files FINRA served on 2026-12-31 |

`security_id` is worked out when the view is read: the security that held the symbol on
the settlement date (`core.symbol_xref`, the rule of `repository.AS_OF_RESOLVE_SQL`). Where
none held it as FINRA writes it, a share class is tried, since FINRA drops the
punctuation: `BRKB` is `BRK.B` or `BRK-B`. NULL where fafnir holds no such security: most
over-the-counter issues, preferreds, warrants and units. Filter on `settlement_date` or
`symbol`; a read of `security_id` over the whole history resolves four million symbols.

## Schema: `ref`

### `ref.exchange` — **Grain:** `exchange_code`.
`exchange_code` (PK), `exchange_name`, `country`, `timezone` (IANA, to recover local
market time from UTC), `is_active` (default TRUE), `created_at`, `updated_at`.
**Source:** the seed `sql/seeds/0001_exchanges.sql`, plus
`repository.ensure_exchange` for a venue first met in a payload. That call creates the
row bare and fills a missing attribute later, never overwriting one.

| Code | Name | Timezone | Calendar rows | Note |
|---|---|---|---|---|
| `NASDAQ` | Nasdaq Stock Market | America/New_York | yes | The calendar fallback (below). |
| `NYSE` | New York Stock Exchange | America/New_York | yes | The panel's month-ends are NYSE's sessions. |
| `AMEX` | NYSE American | America/New_York | yes | |
| `BATS` | Cboe BZX Exchange | America/New_York | yes | Seeded over 1990–2028, though BZX opened in 2008. |
| `OTC` | Over-the-Counter | America/New_York | yes | A pseudo-venue. |
| `TXSE` | Texas Stock Exchange | America/Chicago | **no** | Seeded after the calendar was. |
| `CBOE` | (none) | (none) | **no** | Created bare by a security-master load (`ensure_venue`); one of `SCREENER_EXCHANGES`. |
| `MUTF` | US open-end mutual funds (NAV, no venue) | America/New_York | **no** | Created by `ingest tracked` for a declared fund. See below. |

`MUTF` is a pseudo-venue for open-end mutual funds, which are struck at NAV and have
no trading venue; it is deliberately not one of `SCREENER_EXCHANGES`, which is what
keeps the delisting sweep away from funds. A venue with no calendar rows is read with
NASDAQ's sessions (`daily_price.CALENDAR_FALLBACK_EXCHANGE`).

### `ref.tracked_symbol` — declared universe. **Grain:** `(source, symbol)`.
**Source:** the operator (`fafnir track add`). **Cadence:** on demand; read nightly
by `fafnir ingest tracked`.

The symbols the security master must hold *regardless of the screener*. The nightly
universe is discovered from Sharadar's TICKERS since the cutover, and in FMP mode
from `company-screener`, which only returns exchange-listed securities. A mutual
fund has no venue and appears in neither. This table is how one is declared. The
grain is deliberately the same soft key `upsert_security`
conflicts on, so a declared symbol and a screened one converge on one `security_id`
rather than forking. See [ADR 0006](adr/0006-curated-fund-universe.md).

| Column | Type | Notes |
|---|---|---|
| `source` | TEXT NOT NULL | Feed the symbol is declared against (default `fmp`). |
| `symbol` | TEXT NOT NULL | The ticker. Kept in step with `core.security.primary_symbol` — `ingest tracked` follows a rename rather than minting a second security. |
| `asset_type` | TEXT NOT NULL CHECK | `equity`/`etf`/`fund`/`other` (default `fund`). **Authoritative over the vendor profile**: the price loader reads it to decide whether a NAV-shaped bar is valid. |
| `exchange_code` | TEXT → ref.exchange | Venue to record. `MUTF` for open-end funds. |
| `note` | TEXT | Why this symbol is tracked — the one thing a hand-inserted `core.security` row could never carry. |
| `is_tracked` | BOOLEAN NOT NULL | FALSE stops the nightly pulls. It does **not** delist; retiring a security is `mark_delisted`'s job and history is retained either way. |
| `added_at` / `untracked_at` | TIMESTAMPTZ | Preserved across a re-declaration, so the row still answers "since when". `untracked_at` is set exactly when `is_tracked` is false (`ck_tracked_symbol_untracked`). |

Indexed on `symbol` where tracked. On 2026-10-31: seven rows, five tracked (three
ETFs, two equities); the one fund declared is untracked.

### `ref.sector` / `ref.industry` — the sector and industry names
`sector_id`/`industry_id` (IDENTITY PK), `*_name` (UNIQUE), `created_at`. FMP's
vocabulary: a security-master load adds a name the first time it meets one
(`get_or_create_sector` / `_industry`). Sharadar's names are mapped onto these, never
added (`core.v_security_classification`; `sharadar_map.map_classification` when
minting). On 2026-10-31: 11 sectors (Basic Materials, Communication Services,
Consumer Cyclical, Consumer Defensive, Energy, Financial Services, Healthcare,
Industrials, Real Estate, Technology, Utilities) and 111 industries. The ids are
sparse: an identity sequence also advances on a conflicting insert.

### `ref.statement_line_item` — the fundamentals taxonomy. **Grain:** `(statement, column_name)`.
**Source:** migration 0035, equal to `fafnir.ingest.fundamentals_map` (a test holds
them equal). One row per typed line item of the statement tables:

| Column | Notes |
|---|---|
| `statement` | `income`, `balance_sheet`, `cash_flow`. |
| `column_name` | The typed column. |
| `vendor_field` | The SF1 indicator (UNIQUE per statement). |
| `fmp_field` | The FMP spelling of its FMP build-prompt counterpart, where one exists, for a cross-vendor check. |
| `item_class` | `flow`, `stock`, `share_count` (`per_share` and `memo` are allowed and unused). **Load-bearing:** TTM sums a flow and takes the latest stock or share count. |
| `sign_convention` | `positive_is_inflow` (revenue; every cash-flow line, signed as cash moves, so capex is negative), `positive_is_outflow` (expenses), `signed` (subtotals, balances, share counts). |
| `is_subtotal`, `description` | |

`fafnir_app` reads it, as it reads the rest of `ref`.

### `ref.trading_calendar` — **Grain:** `(exchange_code, trade_date)`.
**Source:** generated by `fafnir.db.seed.seed_calendar` (`fafnir db seed`) for every
`ref.exchange` row with `country = 'US'` at the time. The nightly `ensure_horizon`
extends the tail year by year. **Used by** the gap, stale and sparse checks, dorq,
`dq recheck`, the price loader's session test and the panel's month-ends.

| Column | Type | Notes |
|---|---|---|
| `exchange_code` | TEXT NOT NULL → ref.exchange | |
| `trade_date` | DATE NOT NULL | A weekday. |
| `is_open` | BOOLEAN NOT NULL | Default TRUE. FALSE only on a known ad hoc closure (below). |
| `session_note` | TEXT | Unused: NULL on every row. A half-day is an open session. |

**How a closed day is represented.**
- **Recurring holidays:** by *absence*. The seed inserts open weekdays only, so no
  weekend and no recurring NYSE holiday has a row. Martin Luther King Jr. Day is a
  holiday from 1998 (`seed.MLK_DAY_FIRST_CLOSED`), the first year NYSE closed for
  it. A date with no row is closed
  inside the calendar's span and *unknown* outside it
  (`repository.open_sessions`).
- **Ad hoc closures:** the eleven 1990–2028 days with no annual rule are rows with
  `is_open = FALSE`, written by migration 0022: 1994-04-27, 2001-09-11 to 09-14,
  2004-06-11, 2007-01-02, 2012-10-29 and 10-30, 2018-12-05, 2025-01-09. A fresh install
  seeds after migrating, and the seed skips them (`seed.AD_HOC_CLOSURES`), so there
  they are absent rather than closed.
- **Every reader** filters on `is_open`, so the two forms read alike.

On 2026-10-31 the calendar covers AMEX, BATS, NASDAQ, NYSE and OTC, 1990-01-02 to
2028-12-29: 9,812 open sessions and 11 closed rows each, before 0041 adds eight. TXSE,
CBOE and MUTF have none and fall back to NASDAQ's.

**MLK Day 1990–1997 (migration 0041).** Before 0041 the seed closed MLK Day in every
year, so those eight Mondays, sessions NYSE traded, were missing. The price loaders'
non-session set-aside dropped real bars on them, `prices delete --non-session` counted
the 14,183 stored ones as deletable, and dorq reported them as `dorq_non_session_bar`
(DQ105). 0041 inserts the eight dates as open sessions into each calendar whose span
covers them. The gap check then flags them for a security that holds no bar on one.

---

## Schema: `ops`

### `ops.ingestion_run` — lineage. **Grain:** `ingestion_run_id`.
One row per load, and per operator command that changes identity. Written through
`RunLog`; `fafnir_ops` reads it (MCP `ingestion_runs`).

| Column | Type | Notes |
|---|---|---|
| `ingestion_run_id` | BIGINT IDENTITY PK | Referenced by every lineage column (`core.daily_price`, `core.corporate_action`, the statements, the vendor tables, `ops.data_quality_flag`, `landing.*`). |
| `source` | TEXT NOT NULL | `fmp` (default), `sharadar`, `operator`, `dorq`, `fred`, `edgar` or `dismal` (the indicator loader). |
| `endpoint` | TEXT NOT NULL | What ran (below). |
| `params` | JSONB NOT NULL | The arguments, and what the run reports about itself: `params.progress` (checkpoints), `params.counts` and `params.through` (the Sharadar nightly), `params.mode` (`corporate-actions`: per-symbol or calendar), `params.by` and `params.changed` (`feed`), `params.skipped` (the master load). |
| `window_from` / `window_to` | DATE | The date window asked for, where there is one. |
| `symbols_requested` | INTEGER NOT NULL | |
| `rows_inserted` / `rows_updated` / `rows_quarantined` | INTEGER NOT NULL | |
| `bytes_downloaded` | BIGINT NOT NULL | Against FMP's 50 GB/month budget. |
| `response_hash` | TEXT | |
| `status` | TEXT NOT NULL CHECK | `started` (default) / `success` / `partial` / `failed`. Indexed where `failed` or `partial`. |
| `error_message` | TEXT | |
| `started_at` / `finished_at` | TIMESTAMPTZ | Indexed with `(source, endpoint)`. |

A long load can write its counts so far to its open run (`RunLog.checkpoint`); the
Sharadar scans do every minute, with `params.progress`. A `started` row with no
`finished_at` and no live process was killed outright: its counts are as of the last
checkpoint.

**The vocabulary**, as recorded by 2026-10-31. A command not yet run on a warehouse
has no rows.

| `source` | `endpoint` | Written by |
|---|---|---|
| `fmp` | `stock-list` | `ingest securities` (the screener universe) |
| `fmp` | `profile` | `ingest securities --enrich`, and `ingest tracked` |
| `fmp` | `historical-price-eod/non-split-adjusted` | `ingest prices` |
| `fmp` | `historical-price-eod/full` | the legacy split-adjusted feed, before 2026-08-26 ([ADR 0004](adr/0004-unadjusted-price-feed.md)) |
| `fmp` | `corporate-actions` | `ingest actions`, in `symbol`, `calendar` or `auto` mode (`params.mode`) |
| `fmp` | `symbol-change` | `ingest symbol-changes` |
| `fmp` | `delisted-companies` | `ingest delisted` |
| `fmp`, `sharadar` | `feed` | `vendor feed`: a security's feed moved to (`source`) that vendor |
| `sharadar` | `bulk:<table>`, `delta:<table>` | `source sharadar-bulk`, `source sharadar-delta` (`tickers`, `actions`, `stocks`, `funds`, `fundamentals`) |
| `sharadar` | `master:tickers`, `master:actions` | `ingest sharadar-master` |
| `sharadar` | `universe` | `ingest sharadar-universe` |
| `sharadar` | `prices`, `prices:nightly` | `ingest sharadar-prices`, bulk and `--nightly` |
| `sharadar` | `actions`, `actions:prune` | `ingest sharadar-actions`, and its prune of withdrawn rows |
| `sharadar` | `fundamentals`, `fundamentals:nightly` | `ingest fundamentals`, `--backfill` and nightly |
| `sharadar` | `link`, `link:new` | `vendor link`, over everything and over new keys only |
| `sharadar` | `mint-delisted` | `vendor mint-delisted` |
| `sharadar` | `correct` | `vendor correct` |
| `sharadar` | `overlap` | `vendor overlap` |
| `sharadar` | `prune` | `source sharadar-prune` |
| `operator` | `security-delist`, `security-relist`, `security-venue-transfer`, `security-descope`, `security-merge-across-vendors` | the `fafnir security` commands of those names |
| `dorq` | `dq-shadow`, `dq-run` | `dq run --engine dorq`, in shadow or queue mode |
| `dismal` | `indicators`, `indicators-backfill`, `indicator-calendar` | `ingest indicators`, `indicators backfill`, `indicators calendar` (EI-3; not run on a warehouse yet). `params` holds the series, the load date (`seen_on`, US Eastern), dismal's version, each series' result and `failed_series`. A dry run writes no row |

### `ops.data_quality_flag` — quarantine/anomaly queue. **Grain:** `dq_flag_id`.

| Column | Type | Notes |
|---|---|---|
| `dq_flag_id` | BIGINT IDENTITY PK | |
| `ingestion_run_id` | BIGINT → ops.ingestion_run | The load that raised it. NULL on every flag from `dq run`'s SQL checks and from `fafnir adjust`, which open no run. |
| `security_id` | BIGINT | The security it is about, or NULL for a cross-sectional or vendor-key-only condition. **No foreign key**, so a merge or descope is not blocked; `security merge` retargets a victim's flags. |
| `table_name` | TEXT | The relation the condition is in (below). NULL for the fundamentals loader's run-level flags. |
| `record_key` | JSONB | What tells one occurrence from another on the same security and check (below). Part of the open-condition key. |
| `check_name` | TEXT NOT NULL | Which check (the catalogue below). |
| `severity` | TEXT NOT NULL CHECK | `info`, `warn` (default) or `error`. |
| `detail` | JSONB | The check's evidence. Free-form per check, and it can hold a raw exception string (`adjustment_failed`), which is why no mart view exposes it. |
| `detected_at` | TIMESTAMPTZ NOT NULL | When first seen: re-detection does not write a second row. |
| `resolved_at` / `resolved_by` / `resolution_note` | | The closure (0017). Provenance only on a closed flag (`ck_dq_flag_resolution_provenance`). |
| `accepted_at` / `accepted_by` / `accepted_note` | | Set with `dq accept` (0024): the condition is real and permanent. Only on a resolved flag (`ck_dq_flag_accepted_is_resolved`); the checks skip an accepted condition, so it is not re-detected. |
| `judgement_basis` | TEXT CHECK | `per_flag`, `by_rule` or NULL (0028); only on a resolved flag (`ck_dq_flag_judgement_basis`). |

**Indexes.**
- `ux_dq_flag_open_condition`: unique on `(check_name, COALESCE(security_id, -1),
  COALESCE(record_key, '{}'))` where open and not `price_*`.
- `ix_dq_flag_open_condition`, `ix_dq_flag_accepted_condition`: the write path's
  look-ups.
- `ix_dq_flag_open`: `(check_name, detected_at DESC)` where open.
- `ix_dq_flag_resolved`: `resolved_at DESC` where closed.
- `ix_dq_flag_security`: `security_id` where set.
- `ix_dq_flag_bar` (0066): `(ops.dq_flag_bar_date(record_key), security_id)` where
  `table_name = 'core.daily_price'` and a security is set: the range read of
  [`mart.fn_dq_flags_panel`](#data-quality-flags-on-bars-view-function).

**Size.** On 2026-10-31: 1,562,483 rows (1.95 GB), of which 10,988 open and 462,829
accepted.

`judgement_basis` says how a closure was judged: `per_flag` (`dq accept|resolve
--per-flag`: this flag's own evidence was looked at), `by_rule` (`--by-rule`: closed as
one of a class), or NULL (not said). Only a closed flag carries one, and `dq reopen`
clears it with the rest of the resolution. 0028 marked `by_rule` the closures whose
note says so ("without per-flag verification", "Classified by rule", "not individually
verified": the 23,903 outlier acceptances of 2026-09-10/11). `dq export-labels` writes
it as a label's `verified`.

Read and worked with `fafnir dq list` / `fafnir dq resolve` (see
[operations.md](operations.md#working-the-dq-queue)). Since migration 0017 a
resolution records **who** closed the flag and **why**: `resolved_at` alone cannot
tell a gap that was genuinely explained from one closed to quiet the count, and the
judgement is the part worth keeping. `ck_dq_flag_resolution_provenance` holds the
other half of that — provenance exists only where a resolution does — so reopening a
flag (`fafnir dq reopen`) clears the note rather than leaving a decision that no
longer stands on an open row.

**One unresolved problem is one unresolved row.** The checks that write here run on
a schedule over the same data, so a standing condition is flagged once, not once per
run: a writer skips the insert when an unresolved flag with the same
`(security_id, check_name, record_key)` already exists. A different `record_key` — a
new gap date, another ex-date — is a different occurrence and is still recorded.
That is what makes `count(*) WHERE resolved_at IS NULL` (the `Open DQ` line in
`fafnir status`) a count of problems rather than a count of check runs.

`price_*` is the deliberate exception and **does** repeat, once per re-detection:
`daily_price` counts those rows for a `(security_id, date)` to decide when a
persistently-bad bar has held the ingestion watermark long enough
(`MAX_QUARANTINE_HOLDS`). Deduplicating them would freeze that counter at 1 and hold
the watermark behind the bar forever. New writers pick a side explicitly:
`repository.add_dq_flag_once` for a standing condition, `add_dq_flag` where each
detection is itself the signal.

`price_*` is the family an operator globs for, not a promise that every member is a
quarantine. `price_scale_collapse` shares the prefix but describes a bar that **was**
stored, so it is written with `add_dq_flag_once` (one row per corrupted bar, not one
per nightly overlap) and `repository.count_price_quarantines` excludes it by name via
`NON_QUARANTINE_PRICE_CHECKS`. Counting it would let a stored-but-corrupted bar spend
the watermark budget of a *rejected* bar on the same date and release ingestion past
one nobody had looked at. `price_restatement_conflict` (v1.5.0) is the second such
check: the nightly load kept the stored bar and the vendor's re-read disagrees with it
beyond `[prices] restatement_max_ratio` / `restatement_max_volume_ratio` (a volume
difference with both sides at or below `restatement_min_volume`, a round lot, is not
one); it is written once per open `(symbol, date)` and listed in
`NON_QUARANTINE_PRICE_CHECKS`.
`price_split_scale_mismatch` is a real quarantine (a new bar at a split-adjusted scale
was not stored) and repeats like the others. Anything added to that family later has
to make the same choice explicitly.

Since migration 0016 the schema holds the rule too — `ux_dq_flag_open_condition`,
unique on `(check_name, security_id, record_key)` where `resolved_at IS NULL` and the
check is not `price_*`. It is a backstop, not the mechanism: the guard stays in the
write path, because a constraint alone would turn a redundant flag (harmless noise)
into an exception that aborts whatever load raised it. 0016 also collapsed the
duplicates a running warehouse had already accumulated, keeping the earliest row of
each condition so `detected_at` still says when the problem was first seen.

`dorq_*` flags are dorq's (doc/dorq.md): `detail` is dorq's whole report, with
`p_error`, the hypotheses and evidence, the suggested repair and `dorq.version` /
`dorq.config_hash`. The cross-sectional ones (`dorq_cohort_gap`, `dorq_cohort_move`,
`dorq_load_cohort`, keyed on the day its bars were loaded)
have a NULL `security_id`. A `dorq_cohort_gap` that fafnir judged again without the
securities that end the session before its date (not trading, or frozen) carries
the restated figures in `detail.detail` and `detail.message`, fafnir's estimate of
its members in `detail.detail.members` (`detail.fafnir.members_estimated`), and
dorq's own figures in `detail.fafnir` (doc/dorq.md, *Filter*). They are written with the same open/accepted guards as
the SQL checks, by a run recorded in `ops.ingestion_run` with `source = 'dorq'`. A
cross-sectional row's `record_key` carries the cohort's split `ratio` beside its
`trade_date` (v1.5.0; dorq 0.10 writes it itself): two cohorts on one date are two
conditions.

Other checks added in v1.5.0: `split_duplicate_suspect` (`fafnir adjust`: two splits
of one ratio within ten sessions; keyed `{"ex_dates": [d1, d2]}`) and
`tracked_symbol_delisted` (`ingest tracked`: a declared ticker whose identity is a
delisted security; keyed `{"symbol": ...}`).

#### The check catalogue

Every `check_name` the code writes, with the relation it names and the shape of its
`record_key`. **What each one means, how to tell a defect from a market fact, and how
to close it** are in the DQ playbooks
([`.claude/skills/fafnir-dba/references/dq-playbooks.md`](../.claude/skills/fafnir-dba/references/dq-playbooks.md)).
A check marked † had written no row by 2026-10-31.

| `check_name` | Written by | `table_name` | `record_key` |
|---|---|---|---|
| `gap`, `outlier` | `dq run` | `core.daily_price` | `trade_date` |
| `stale` | `dq run` | `core.daily_price` | `last_date` |
| `sparse_coverage` | `dq run` | `core.daily_price` | `{}`: one per security |
| `security_duplicate_identity`, `security_missing_classification` | `dq run` | `core.security` | `symbol` |
| `price_<reason>`: `missing_or_nonnumeric_ohlc`†, `non_positive_price`, `price_out_of_range`†, `subresolution_price`, `cross_field_violation`, `volume_out_of_range`† | `ingest prices`, `ingest sharadar-prices` (a rejected bar) | `core.daily_price` | `symbol`, `date` |
| `price_scale_collapse`, `price_restatement_conflict`, `price_split_scale_mismatch`† | `ingest prices` | `core.daily_price` | `symbol`, `date` |
| `split_invalid`†, `dividend_invalid`† | `ingest actions` | `core.corporate_action` | `symbol`, `date` |
| `corporate_action_drift` | `ingest actions` (the calendar reconciliation) | `core.corporate_action` | `symbol` |
| `split_duplicate_suspect` | `fafnir adjust` | `core.corporate_action` | `ex_dates` (two) |
| `dividend_no_prior_close`, `dividend_exceeds_price`, `dividend_split_basis_suspect` | `fafnir adjust` (`ingest sharadar-actions` closes those of a dividend it removes) | `core.adjustment_factor` | `ex_date` |
| `dividend_no_drop` | `dq run` (#490; `ingest sharadar-actions` closes the flag of a dividend it removes) | `core.corporate_action` | `ex_date` |
| `market_cap_jump` | `dq run` (#515; the sessions of the last 10 days) | `core.daily_price` | `trade_date`: the day's market cap (`mart.fn_daily_market_cap`) moved x2 or more beyond its total return, either way, and was $1bn or more on one side (warn) |
| `adjustment_factor_extreme` | `fafnir adjust` | `core.adjustment_factor` | `effective_date` |
| `adjustment_failed`† | `fafnir adjust` | `core.adjustment_factor` | none; `detail.error` is the exception |
| `security_company_name_drift`, `security_inactive_but_trading` | `ingest securities`; the second also `ingest sharadar-universe` | `core.security` | `symbol` |
| `security_market_cap_usd_out_of_range`†, `security_beta_out_of_range`† | `ingest securities` (value stored as NULL) | `core.security` | `symbol` |
| `security_delisting_contradicted` | `ingest delisted`, `ingest sharadar-universe`; `security venue-transfer` writes and accepts one to record its decision | `core.security` | `symbol`, `delisted_date` |
| `symbol_change_conflict` | `ingest symbol-changes`, `ingest sharadar-universe` | `core.security` | `old_symbol`, `new_symbol` |
| `tracked_symbol_delisted`†, `tracked_symbol_unknown_to_source`† | `ingest tracked` | `ref.tracked_symbol` | `symbol` |
| `vendor_xref_unmatched`, `vendor_xref_ambiguous` | `vendor link` | `core.security_vendor_xref` | `vendor` |
| `vendor_history_disagrees` | `vendor link` | `core.daily_price` | `vendor`, `vendor_key` |
| `vendor_history_overlap` | `vendor overlap` | `core.daily_price` | `kind`, `vendor`, `vendor_key` |
| `sharadar_split_ratio_mismatch` | `ingest sharadar-prices` | `core.daily_price` | `vendor`, `vendor_key` |
| `fundamentals_duplicate_period`, `fundamentals_filing_before_period`, `fundamentals_missing_period_label`†, `fundamentals_value_out_of_range`† | `ingest fundamentals` (a quarantined SF1 row) | `landing.sharadar_file` | `ticker`, `dimension`, `reportperiod` |
| `fundamentals_restatement`, `fundamentals_vendor_correction` | `ingest fundamentals`, once per security and run | NULL | `ingestion_run_id` |
| `fundamentals_share_correction_held` | `ingest fundamentals` (3.86.0, #515), once per open condition: a vendor correction that moved a held share count 5× or more, not written | the statement table | `period_type`, `fiscal_date`, `version_no`, `column` |
| `fundamentals_estimated_knowledge_date` | `ingest fundamentals` | NULL | `vendor`, `vendor_key` |
| `fundamentals_unlinked` | `ingest fundamentals` (no security for the permaticker; `security_id` NULL) | `core.security_vendor_xref` | `vendor`, `vendor_key` |
| `balance_sheet_identity`, `cash_flow_tie` | `dq run` | `core.balance_sheet`, `core.cash_flow_statement` | `period_type`, `fiscal_date`; the rows of 2026-10-28 also carry `version_no` |
| `cash_balance_tie` | `dq run` | `core.cash_flow_statement`; or `core.balance_sheet`, keyed with `item` too | `period_type`, `fiscal_date` (+ `item`) |
| `fundamentals_negative_impossible` | `dq run` | `core.income_statement` | `statement`, `period_type`, `fiscal_date`, `version_no` |
| `fundamentals_suspicious_zero` | `dq run` | the statement's table | `statement`, `period_type`, `fiscal_date` |
| `fundamentals_implausible_filing_lag` | `dq run` | `core.income_statement` | `period_type`, `fiscal_date`, `version_no` |
| `fundamentals_gap` | `dq run` | `core.income_statement` | `from`, `to` |
| `fundamentals_stale` | `dq run` | `core.income_statement` | `latest_fiscal_date` |
| `fundamentals_ttm_incomplete` | `dq run` | `core.income_statement` | `fiscal_year` |
| `fundamentals_ytd_suspect` | `dq run` | the statement's table | `fiscal_year`, `item` |
| `fundamentals_currency_mismatch` | `dq run` | `core.income_statement` | `reported_currency` |
| `fundamentals_coverage`† | `dq run` | `core.income_statement` | `{}` |
| `fundamentals_unmapped_fields`† | `dq run` (no security) | `core.income_statement` | `field` |
| `fundamentals_version_chain`† | `dq run` | the statement's table | the period |
| `rate_gap`, `rate_out_of_range`, `rate_stale` (0050) | `dq run` (no security) | `core.economic_observation` | `series_code` with `from`, `to` (a stretch of sessions with no rate); with `obs_date`; alone |
| `tips_stale` (0078) | `dq run` (no security) | `core.tips_reference_cpi`, `core.tips_price_estimate` | `last_index_date`; `last_price_date` |
| `tips_rejected` (0078) | `ingest tips`, `ingest tips-prices` (no security) | the `core.tips_*` table | that table's key |
| `rate_rejected` (0050) | `ingest rates` (no security) | `core.economic_observation` | `series_code`, `obs_date`: a value that was not a rate in percent, quarantined and not stored |
| `indicator_rejected` (EI-3) | `ingest indicators`, `indicators backfill` (no security; error) | `core.indicator_vintage` | `series_code`, `obs_date`, `realtime_start`: the source sent another value under a key already stored (for a window read from the watermark, the period FRED clipped to start there, compared with the value held current then). Not written; the stored row is unchanged. `detail`: both texts, the stored `vintage_id`, the `landing_id` of the document, `reason` |
| `indicator_metadata_drift` (EI-3) | `ingest indicators`, `indicators backfill` (no security; error) | `core.indicator_series` | `series_code`, `field` (`units`, `seasonal_adjustment`, `frequency`, `release` or `title`): the source describes the series otherwise than the registry. `detail`: `registry`, `source`, `refused` (true: the series was not loaded; false for `title`, which is flagged and loads) |
| `indicator_release_missed` (EI-5) | `dq run` (no security; warn) | `core.indicator_vintage` | `series_code`, `release_date`: a date of the series' release the calendar expected it on (the first on or after the next period's end plus its fastest lag of its latest 24 first releases) brought it no vintage, judged once the spread of those lags has passed. `detail`: `release`, `held_period_end`, `expected_from`, `next_release_date`, `lag_min`, `lag_spread`, `latest_realtime_start` |
| `indicator_stale` (EI-5) | `dq run` (no security; warn) | `core.indicator_vintage` | `series_code`, `last_obs_date`: no value for the period after the last held by its end plus `lag_rule_days` (an active fetched series with a lag rule) |
| `indicator_out_of_range` (EI-5) | `dq run` (no security; error) | `core.indicator_vintage` | `series_code`, `obs_date`, `realtime_start` (+ `derivation_version` for a derived series): a vintage's value outside the registry's bounds, which are inclusive. `detail`: `value`, `bound_low`, `bound_high`, `vintage_id` |
| `indicator_rebased` (EI-5) | `dq run` (no security; warn) | `core.indicator_vintage` | `series_code`, `realtime_start`: a vintage restating at least 12 observations, and 90% of those held before it, by nearly one ratio that is not 1. `detail`: `ratio` (the median), `ratio_p10`, `ratio_p90`, `restated`, `held` |
| `indicator_vintage_chain` (EI-5) | `dq run` (no security; error) | `core.indicator_vintage` | `series_code`, `obs_date`, `realtime_start`, `reason` (`available_before_period_end` or `out_of_order`) (+ `derivation_version`); a series with `published_within_period`, or a derived one with a declared member or input (ADR 0035, 2026-12-19), is early only before its `obs_date` |
| `indicator_revision_outlier` (EI-5) | `dq run` (no security; warn) | `core.indicator_vintage` | `series_code`, `obs_date`, `realtime_start`: a revision more than 10 robust deviations from the series' median revision (more than 20 revisions; annual and benchmark release dates and restatements, vintages revising 12 or more observations, excluded; never finer than 10 units of the values' last stated decimal). `detail`: `value`, `previous_value`, `revision`, `scale` (`log` or `diff`), `median`, `mad`, `quantum`, `revisions`, `vintage_breadth`, `robust_scales` |
| `classification_missing` (0052) | `dq run` | `core.security_classification_history` | `scheme`: a security trading today with statements and no interval covering today (info) |
| `classification_coverage_low` (0052) | `dq run` (no security) | `core.security_classification_history` | `scheme`, `universe`: under 90% of those securities classified today |
| `classification_unmapped` (0052) | `dq run` (no security) | `core.security_classification_history` | `map_version`, `code`: a code the latest published or grouped map does not map |
| `classification_flip` (0052) | `dq run` | `core.security_classification_history` | `scheme`, `valid_from`: a code that changes and changes back within four quarters |
| `classification_stale` (0052) | `dq run` | `landing.edgar_filing_header` | `cik`: a live security whose latest landed header is over six quarters old |
| `classification_disagrees` (0052) | `dq run` | `core.security_classification_history` | `scheme`, `edgar`, `sharadar`: today's filed code differs from Sharadar's row (info) |
| `security_cik_conflict` (#319) | `dq run` | `core.security` | `master_cik`, `sharadar_cik`: the master's CIK is not the one on the security's Sharadar row (info). `detail.sharadar_name`. With the classification checks; `dq recheck` closes it once they agree |
| `short_interest_rejected` (0077) | `ingest short-interest` (no security; warn) | `landing.short_interest` | `file_name`: rows of a file that could not be read. `detail`: `rows`, and the `first` five with their line, reason and text |
| `short_interest_missing` (0077) | `dq run` (no security; warn) | `landing.short_interest_file` | `settlement_date`: no file more than ten days after its scheduled publication (`detail.expected_date`). Judged from the first date held on; an empty archive is not judged |
| `attribute_snapshot_stale` (0054) | `dq run` (no security) | `core.security_attribute_snapshot` | `step`: the snapshot has begun and has not succeeded for more than four days (warn). A warehouse where it has never recorded a row is not judged |
| `factor_coverage` (M6) | `factor load` (a loaded run's warnings; an error refuses the load and is recorded on its `ops.ingestion_run`), `dq run` | `factor.run` (no security) | `run_id` with `date` (a session with no exposure rows, error), `summary` (the files' counts are not the manifest's, error) or `security_id` with `last_missing` (a hole in one security's coverage, warn; the last session it misses); on the nightly `model` in place of `run_id`. A nightly key written before 3.90.1 also holds the span judged (`from`, `to`) and no `last_missing`. Judged on `factor.run` and its exposure files |
| `factor_estu_size` (M6) | `factor load`, `dq run` (as above) | `factor.run` (no security) | `run_id` (or `model`) with `date`: `n_estu` more than 25% from its trailing 63-session median (warn). Judged on `factor.regression_stat` |
| `factor_standardization` (M6) | `factor load`, `dq run` (as above) | `factor.run` (no security) | with `date`, `factor`: a style's equal-weighted standard deviation over the estimation universe is not 1 within 1e-4 (error); with `moment` `cap_weighted_mean`, its cap-weighted mean is not 0 within 1e-4 (error; contract version 2 files, which carry `market_cap`); with `factor` `market_cap`, some estimation-universe rows of a date have a cap and others none (error). A version 1 file carries no cap, so its mean is not checked. Judged on the exposure files |
| `factor_industry_constraint` (M6) | `factor load`, `dq run` (as above) | `factor.run` (no security) | with `date`: the cap-weighted industry returns of the regression do not sum to 0 within 1e-9 (error), or a regression row has no industry. Judged on `factor.factor_return` and the exposure files; a row's industry is its row's the session before, or for an imputed delisting return carried after its security left the universe (fu ADR 0003 C1), its last industry |
| `factor_index_consistency` (M6) | `factor load`, `dq run` (as above) | `factor.run` (no security) | with `date`, `factor`, `method`: a level is not level(t-1) x (1 + factor return) within 1e-9, or not the base level on the base date (error). Judged on `factor.index_level` |
| `factor_return_outlier` (M6) | `factor load`, `dq run` (as above) | `factor.run` (no security) | with `date`, `factor`: a return beyond 8 standard deviations of the factor's previous 252 (warn). Judged on `factor.factor_return` |
| `factor_imputation_rate` (M6) | `factor load`, `dq run` (as above) | `factor.run` (no security) | with `date`, `factor`: more than half the estimation universe's exposure to the style imputed (warn). Judged on the exposure files |
| `factor_store_register` (M6) | `dq run` | `factor.run` (no security) | `problem` (`missing`, `row_count`, `unfinished_rename`, `unregistered`, `staging_leftover`) with `path` or `run_id` (error). Judged on `factor.partition` and the store |
| `factor_run_gap` (M6) | `dq run` | `factor.run` (no security) | `model`, `date`: a session of a production model, between its first and last, with no current run (error). Judged on `factor.current_run` |
| `forecast_bounds` (VM-A10) | `dq run` (no security; warn) | `security_state`, `security_monthend` | `model` (`name.version`), `series`, `origin`: a designated row whose annualized volatility, √(252 σ²) of the one-session variance or √(252 v/h) of a stored month-end horizon, is outside 0.01–3.0, or whose annualized expected log return 252 μ/h is outside ±1. One flag per series and origin. `detail`: `securities`, `examples` (the first five), `measure`, `bounds`, `horizon_sessions` (`dataset` for a month-end row) |
| `forecast_coverage` (VM-A10) | `dq run` (no security; warn) | `security_state` | `model`, `origin`: the securities with a value at a designated origin more than 25% from the median of the previous 63 designated origins (20 at least). `detail`: `securities`, `trailing_median`, `rows`, `refused` and `fallbacks` per series |
| `forecast_ewma_floor_boundary` (VM-A10) | `dq run` (no security; warn) | `security_state` | `model`, `series`, `origin`: where consecutive designated origins come from different runs, an EWMA variance below λ × the previous origin's (relative tolerance 1e-9). `detail.examples`: `run_id`, `prev_run`, `ratio` |
| `forecast_store_register` (VM-A10) | `dq run` (no security; error) | `forecast.partition` | `problem` with `path` or `run_id`: the store and its register disagree, as `fafnir forecast verify` reports without checksums |
| `forecast_run_gap` (VM-A10) | `dq run` (no security; warn) | `forecast.designated_run` | `model`, `origin`: a session (a month-end session for a model of month-end series only) of a production version, from its `start_date` to its last designated origin, with no designated run. `dq recheck` closes it |
| `forecast_pending_resolvable` (VM-A10) | `dq run` (warn) | `forecast.pending_target` | the target's security, `origin`, `horizon`: a pending target whose delisting return `duk factor specific` now serves and no rescoring run has used. `dq recheck` closes it once the target is resolved |
| `forecast_pending_age` (VM-A10) | `dq run` (info) | `forecast.pending_target` | the target's security, `origin`, `horizon`: a pending target whose delisting is more than 252 sessions old on the US Eastern date. `detail`: `delisting_date`, `sessions`, `run_id`. `dq recheck` closes it |
| `forecast_stale_run` (VM-A10, interim) | `dq run` (no security; warn) | `security_state` | `model`, `series`, `origin`: three or more equal consecutive designated values of a daily series for a security, flagged where the run reaches three; a GARCH-family value equal to its fit's ω (α = β = 0 with no shock) does not count. `detail.retire_on`: dorq issue D1, [dorq#71](https://github.com/rtrimble13/dorq/issues/71) |
| `forecast_missing_session` (VM-A10, interim) | `dq run` (no security; warn) | `security_state` | `model`, `origin`: a designated origin with no row for a security that has rows before and after it and a price bar that session. `detail.retire_on`: dorq issue D2, [dorq#72](https://github.com/rtrimble13/dorq/issues/72) |
| `forecast_dorq_*` (VM-A10: `forecast_dorq_bad_print`, `forecast_dorq_out_of_bounds`, `forecast_dorq_non_positive`, `forecast_dorq_scale_shift`, …) | `forecast dq` (dorq; its own namespace, ADR 0042 §5) | `security_state` | `model`, `series`, `origin` (and dorq's own key fields), with the security: dorq's finding on a production model's daily series as annualized volatility. `detail`: dorq's record and `series_key`. Never drawn by the dorq efficacy study or the labels |
| `dorq_*` (`dorq_bad_print`, `dorq_scale_shift`, `dorq_stale_feed`, `dorq_cohort_gap`, `dorq_cohort_move`, …)† | `dq run --engine dorq --no-shadow` | `core.daily_price` | `trade_date`; a cohort row also `ratio`, with `security_id` NULL |

dorq has run in shadow mode throughout (`[dq] dorq_shadow = true`), so its findings
are in `<dorq_shadow_dir>/<as-of>.jsonl` and the queue holds no `dorq_*` row. Its
indicator run (EI-5) is in shadow whatever the setting, in
`<dorq_shadow_dir>/indicators/` ([dorq.md](dorq.md#indicators)).

### `ops.load_watermark` — incremental marks. **Grain:** `(source, endpoint, security_id)`.
`source` (TEXT, default `fmp`), `endpoint`, `security_id` (BIGINT, default 0),
`last_loaded_date`, `last_run_at`, `updated_at`. `security_id = 0` denotes a
whole-endpoint (non per-symbol) mark. No foreign key: `security merge` deletes a
victim's marks.

| `source` | Endpoint | `security_id` | `last_loaded_date` means |
|---|---|---|---|
| `fmp` | `historical-price-eod/non-split-adjusted` | the security | bars are loaded through this date |
| `fmp` | `corporate-actions` | the security | its full action history has been pulled, as of this date |
| `fmp` | `corporate-actions-calendar` | `0` | the market-wide calendars have been read through this date |
| `sharadar` | `SEP`, `SFP` | the security | Sharadar's equity (`stocks`) or fund (`funds`) bars are applied through this date (`ingest sharadar-prices`) |
| `sharadar` | `SF1:ARQ`, `SF1:ARY`, `SF1:MRQ`, `SF1:MRY` | the security | the latest `reportperiod` applied from that SF1 dimension (`ingest fundamentals`): as-reported (`AR*`) or most-recent (`MR*`), quarterly or annual |
| `dorq` | `dq-run`, `dq-shadow` | `0` | dorq has judged bars through this as-of date, into the queue or the shadow file; the next nightly run reports from five sessions before it, and a re-run for the same date over the same span as that night's run |

On 2026-10-31: 21,705 FMP price marks and 15,914 FMP action marks, which stopped
advancing at the cutover for what Sharadar feeds. Sharadar had 15,751 `SEP`, 7,966
`SFP` and about 16,400–17,100 marks per SF1 dimension. dorq had only `dq-shadow`.

The `corporate-actions` row is a presence flag as much as a date: its *absence* is what
puts a newly minted security on the full-history path, so it is stamped with the run
date rather than the security's last ex-date (a security that has never paid anything
must still stop being re-pulled).

### `ops.operator_override` — operator corrections. **Grain:** `override_id`.
Written by `fafnir actions add|delete|redate`, `fafnir prices delete|shift|rescale`
and `fafnir security split-history`; undone by `fafnir override revoke`
(migrations 0025, 0026). Active means `revoked_at IS NULL`.

| Column | Type | Notes |
|---|---|---|
| `override_id` | BIGINT IDENTITY PK | |
| `security_id` | BIGINT | No FK, so merges and folds are not blocked; `security merge` retargets a victim's overrides. |
| `target` | TEXT CHECK | `corporate_action` or `daily_price`. |
| `action_type` | TEXT | `split` / `dividend` for a corporate action; NULL for a bar. |
| `key_date` | DATE | `ex_date` for an action, `trade_date` for a bar. |
| `operation` | TEXT CHECK | `delete`: the row was removed, and while active the loaders set aside a vendor row at this key. `add`: the operator wrote the row (`source = operator`). A bar is only ever added as a recorded transform of a vendor bar -- the table refuses a bar `add` without `detail.transform` -- and the price loader sets aside a vendor bar on the date of either operation. |
| `detail` | JSONB | `delete`: the row as it stood. `add`: the values written. A re-date pair names the other half (`redated_to_override` / `redated_from_override`). A bar shift or rescale carries `transform`: `kind` (`shift` / `rescale` / `set` / `unadjust`), its parameters (`days`, or `price_factor` and `volume_factor`; for `unadjust`, a fund's raw NAV rebuilt before its seam (#381), `seam`, `method`, `distributions` and `first_multiplier`), the other half (`to_override` / `from_override`, `to_date` / `from_date`), and `edit` -- the id of the edit's first override, shared by every override of one command. A key moved by `security split-history` carries `split` = `{source_security_id, destination_security_id, kind}`, where `kind` is `moved`, `duplicate` (the destination already held it identically), or `restored` (an earlier `prices delete`, now also materialised on the destination); `--undo` reads exactly these. |
| `note` / `created_by` / `created_at` | TEXT / TEXT / TIMESTAMPTZ | The evidence and the owner. `note` may not be blank. |
| `reason` | TEXT CHECK (0028) | Why: `data_error` (the row was wrong; the default, and every row before 0028), `out_of_scope` (the security does not belong -- its data was removed, not repaired), `cleanup` (bookkeeping). Set with `--reason` on every command above; changed after the fact with `fafnir override set-reason`, which appends `{from, to, note, by, at}` to `detail.reason_history`. Only `data_error` overrides are exported as labels. |
| `revoked_at` / `revoked_by` / `revoked_note` | | Set by `override revoke`. Revoking a `delete` lifts the suppression only; revoking an `add` removes the operator's row it wrote. A bar shift or rescale is revoked whole: any of its overrides revokes every one of the `edit`, removes the operator bars and writes the vendor bars back from `detail.row`. A bar shift or rescale undone this way also puts back any corporate action a `--with-actions` shift re-dated. A key carrying a `split` marker is refused: revoking it alone would lift the suppression while the destination kept its copy, so a split is reversed whole by `security split-history --undo`. |

At most one active override per `(security_id, target, action_type, key_date,
operation)`, and for an `add` per kind of row written (`detail.row.split_kind`,
`shares` when absent; `ux_operator_override_active`, 0025 and 0070): a `delete` and
an `add` may share a key, which is how a wrong vendor row is replaced by a corrected
one, and so may two adds, a share split and a spin factor on one date (#392).
Revoking one of those removes its own row (`detail.row.corporate_action_id`).
Indexed on `security_id`.

On 2026-10-31: 342,685 overrides.
- **Bars:** 233,167 `delete`/`data_error`, 100,936 `add`/`data_error` (the shift and
  rescale transforms), 4,403 `delete`/`out_of_scope` and 388 `delete`/`cleanup`.
- **Actions:** 702 `delete`/`data_error`, 2,748 `delete`/`cleanup` and 341
  `add`/`data_error`.

### `ops.split_kind_change` — split kinds changed. **Grain:** `change_id`.
Every change of a split row's `core.corporate_action.split_kind` (migration 0048,
#283), with the row as it stood. Written by `fafnir actions kind` and `fafnir actions
mark-spins`, in the transaction that changes the row; a row added as a spin factor
(`actions add --spin-factor`) is recorded by its add override instead
(`detail.row.split_kind`).

| Column | Type | Notes |
|---|---|---|
| `change_id` | BIGINT IDENTITY PK | |
| `corporate_action_id`, `security_id`, `ex_date` | BIGINT, BIGINT, DATE | The row. No FK, as `operator_override`: a merge or an operator delete is not blocked, and the record stays. |
| `split_numerator`, `split_denominator`, `source` | NUMERIC, NUMERIC, TEXT | The row's ratio and source when its kind changed. |
| `old_kind`, `new_kind` | TEXT CHECK | `shares` / `spin_factor`; never equal. |
| `basis` | TEXT CHECK | `operator`: by hand (`actions kind`); final, so `mark-spins` never changes the row again (#384). `operator_note`: `mark-spins`, the operator's add names a spin-off. `sharadar_spinoff`: `mark-spins`, an FMP split with a ratio above 1 on the ex-date of a Sharadar ACTIONS `spinoff`/`spinoffdividend` of the security's key (before v3.50.0, any ratio). |
| `evidence` | JSONB | `mark-spins`: `event` (the Sharadar event: date, action, contra ticker and name, value, key) and `noted` (the add override's id and note). |
| `note`, `created_by`, `created_at` | TEXT, TEXT, TIMESTAMPTZ | Not blank. |

Indexed on `(security_id, ex_date)`.

### `ops.security_cik_change` — master CIKs a person set. **Grain:** `change_id`.
Every `core.security.cik` set by `fafnir security set-cik` (migration 0073), with the
CIK it replaced, written in the transaction that changes the security. A row here
is also a hold: the FMP security-master upsert and a cross-vendor merge's identity
adoption (`repository.adopt_identity`) leave that security's CIK as set, where they
otherwise write the vendor's over it. Made for a ticker another registrant took
later, which leaves the old row with the new holder's CIK (old Healthcare Realty,
13189: EDGAR CIK 899749, stored as today's HR's 1360604).

| Column | Type | Notes |
|---|---|---|
| `change_id` | BIGINT IDENTITY PK | |
| `security_id` | BIGINT | No FK, as `split_kind_change`: a merge is not blocked, and the record stays. |
| `old_cik`, `new_cik` | TEXT, TEXT CHECK | As stored before; ten digits, zero-padded. Never equal. |
| `ingestion_run_id` | BIGINT | The `security-set-cik` run (source `operator`). |
| `note`, `created_by`, `created_at` | TEXT, TEXT, TIMESTAMPTZ | Not blank. The note is the evidence (the filing that names the registrant). |

Indexed on `(security_id, change_id)`.

### `ops.vendor_correction` — rows one vendor replaced. **Grain:** `correction_id`.
Every `core.daily_price` / `core.corporate_action` row a higher-ranked vendor
replaced in an explicit correction ([ADR 0015](adr/0015-multi-vendor-provenance-and-precedence.md)
§3), as it stood, written in the same transaction as the replacement (migration
0029). Listed and undone with `fafnir vendor corrections list|revert`. Active means
`reverted_at IS NULL`. `old_row` is the replaced vendor's data, so it is kept or
deleted under that vendor's licence, like `landing.fmp_raw`.

| Column | Type | Notes |
|---|---|---|
| `correction_id` | BIGINT IDENTITY PK | |
| `security_id` | BIGINT | No FK, as `operator_override`; `security merge` retargets a victim's corrections (a victim correction on a key the survivor already has an active one for stays with the victim's id). |
| `target` | TEXT CHECK | `daily_price` or `corporate_action`. |
| `action_type` | TEXT CHECK | `split` / `dividend` for an action; NULL for a bar. |
| `key_date` | DATE | `trade_date` for a bar, `ex_date` for an action. |
| `old_source` / `new_source` | TEXT CHECK | The party replaced and the one that replaced it. They differ, and `old_source` is never `operator`. |
| `old_row` | JSONB | The replaced row's value columns, `ingestion_run_id` and `loaded_at`: what a revert writes back. |
| `new_row` | JSONB | The values the correction wrote. A revert refuses when the row no longer holds them. |
| `reason` | TEXT CHECK | `reconcile_divergence`, written by `fafnir vendor correct` (#75) for an FMP bar Sharadar's disagreed with; `gap_fill` and `restatement` are reserved for the loaders that will use them. |
| `ingestion_run_id` | BIGINT | The correcting run, when it has one. |
| `corrected_at` | TIMESTAMPTZ | |
| `reverted_at` / `reverted_by` / `revert_note` | | Set by `vendor corrections revert`; `reverted_at` and `reverted_by` are set together. |

At most one active correction per `(security_id, target, action_type, key_date)`
(`ux_vendor_correction_active`); indexed on `security_id`. On 2026-10-31: 704,351
corrections, every one a `daily_price` bar FMP → Sharadar for `reconcile_divergence`;
57 of them reverted.

### `ops.dq_label` — labels a person stated. **Grain:** `label_id`.
What someone checked and found true about a stretch of one series, or a cohort, for
measuring dorq (doc/dorq.md, "Labels"). Written by `fafnir dq label add|import` and
`dq accept|resolve --label`; revoked by `dq label revoke` (and by `dq reopen`, for a
label stated with that flag's closure). Merged into `dq export-labels`, where a row
here wins over a derived label on the same security, overlapping dates and class,
and of the same kind: a label about statements never replaces one about bars.
Changes no data and no flag (migrations 0028, 0044). Active means `revoked_at IS
NULL`.

| Column | Type | Notes |
|---|---|---|
| `label_id` | BIGINT IDENTITY PK | |
| `security_id` | BIGINT | NULL for a cross-sectional label (dorq's series `*`). No FK, as `operator_override`. |
| `members` | BIGINT[] | A cohort label's securities: it covers only the cross-sectional rows naming one of them. |
| `first_date` / `last_date` | DATE | The span. For a label about statements, fiscal dates. |
| `class` | TEXT CHECK | `data_error`, `context_gap` or `market_fact`. |
| `kind` | TEXT | `feed_gap`, `odd_lots_only`, `distribution`, `dividend_units`, `wrong_instrument`, `bad_print`, `cohort_fact`; for statements `unit_error`, `sign_error`, `misdated_filing`, `structural_gap`, `fiscal_year_change`, `real_zero`; or free text. |
| `expect` / `codes` | TEXT | A fault's expected codes (`DQ202\|DQ205`); a market fact's code prefix (default `DQ2`). |
| `note`, `verified` | TEXT, BOOLEAN | What was checked; whether on the bars or an outside source. |
| `source` | TEXT | Free text: `dq_flag:893223`, `hand-2026-10-15`, `cli`. |
| `decided_by` / `decided_at` | TEXT / TIMESTAMPTZ | |
| `applies_until` | TIMESTAMPTZ | When a repair changed what dorq reads; a shadow night that ran after it is not judged by the label. NULL: always applies. |
| `revoked_at` / `revoked_by` / `revoked_note` | | |
| `statement` | TEXT CHECK | A label about statements: `income`, `balance_sheet` or `cash_flow`. NULL: every statement, or a label about bars (0044). |
| `period_type` | TEXT CHECK | `quarter` or `annual`. NULL: either. |
| `version_no` | INTEGER CHECK | The version, 1 or more. NULL: any. |
| `item` | TEXT CHECK | The line item, a statement table's column; never blank. NULL: any. |
| `sample_id` | TEXT | The audit cycle the label was judged in (`ops.dq_audit_cycle`); exported as dorq's `sample`. NULL: not from an audit (0047). |
| `sample_item` | INTEGER | The audit unit it judges; FK with `sample_id` to `ops.dq_audit_item`. |
| `weight` | DOUBLE PRECISION CHECK | The survey weight, 1 / the unit's inclusion probability, at least 1; exported as dorq's `weight`. NULL: 1. |

---

### `ops.dq_audit_cycle`, `ops.dq_audit_item` — audit cycles. **Grain:** `cycle_id`; `(cycle_id, item_no)`.

Migration 0047, DE-03 (#268). The sample that decides the dorq cutover (doc/dorq.md,
"The audit"). A cycle is one night of one domain drawn with a seed by `fafnir dq
sample --domain`; its units are what it drew. A unit's verdict is its labels
(`ops.dq_label` with the cycle's `sample_id` and the unit's `sample_item`), written by
`dq audit verdicts`; `dq compare --audit` reads all three. Changes no data and no flag.

| Column | Type | Notes |
|---|---|---|
| `dq_audit_cycle.cycle_id` | TEXT PK | The operator's name for it (`2026-11-24-bars`). |
| `domain` | TEXT CHECK | `bars` or `statements`. |
| `seed` | BIGINT | The same night and seed draw the same units on any host. |
| `night`, `shadow_file` | DATE, TEXT | The shadow night sampled. |
| `dorq_run_id`, `dorq_version`, `state_at` | BIGINT, TEXT, TIMESTAMPTZ | The dorq run that wrote the night; the engines' outputs are read as of its start. |
| `design` | JSONB | Per stratum its frame size `N`, target, rate and units drawn; the volume as written per engine (standing, new per night). |
| `created_by`, `created_at`, `note` | | |
| `withdrawn_at`, `withdrawn_by`, `withdrawn_reason` | TIMESTAMPTZ, TEXT, TEXT | Withdrawn from the cutover gate by `dq audit withdraw` (0052): set together, the reason required; NULL, the cycle counts. Its units and labels stay; `dq compare --audit --pool` steps over it and names it, and refuses it by name. |
| `dq_audit_item.item_no` | INTEGER | In the order of the units' hash: it says nothing of the strata. |
| `security_id`, `unit_date`, `period_type` | BIGINT, DATE, TEXT CHECK | The unit: a bar or missing session (`period_type` NULL), or a statement period (`annual`, `quarter`; `-` for a finding about no one period). Unique per cycle. |
| `strata` | TEXT[] | Every stratum the unit is in: `dorq:<code>`, `dorq:error`, `dorq:withheld`, `sql:<check>:new\|standing`, `none:random`, `none:near`. |
| `inclusion_p` | DOUBLE PRECISION CHECK | The probability it was drawn with: the largest rate of its strata. In (0, 1]. |
| `data` | JSONB | What the verifier is shown: the data as it stood when drawn (the bar and its neighbours, the corporate actions; or each statement's versions with the items to verify). |
| `engines` | JSONB | What dorq and the SQL checks said about the unit. Never shown to the verifier. |
| `second_check`, `second` | BOOLEAN, JSONB | Drawn for the blind second verification; that verdict, kept apart from the labels. |
| `status`, `status_note` | TEXT CHECK, TEXT | `pending`, `judged` or `unverifiable`. |

---

### `ops.api_key` — keys of the HTTP API. **Grain:** `key_id`.

Migration 0046, [ADR 0021](adr/0021-http-api-and-api-keys.md). One row per key ever
issued by `fafnir api key create`; a revoked key keeps its row. Written by
`fafnir_ingest` (the `fafnir api key` commands) and read by the login role
`fafnir-api` serves as, which the install grants `SELECT` on this table alone. No
other role reads it: the migration revokes it from `fafnir_ops`.

| Column | Type | Notes |
|---|---|---|
| `key_id` | TEXT PK | 12 hex characters: the public half of `ffn_<key_id>_<secret>`. Names the row; safe to log. |
| `name` | TEXT | Who or what holds the key (`rob-laptop`). Unique among live keys; appears in the API's access log and in `application_name` (`fafnir-api:<name>`). |
| `key_sha256` | TEXT | SHA-256 (hex) of the whole key. The key itself is stored nowhere. |
| `created_at` | TIMESTAMPTZ | |
| `created_by` | TEXT | OS user who issued it, or `--by`. |
| `expires_at` | TIMESTAMPTZ | NULL: never. A key is refused from this instant. |
| `revoked_at` | TIMESTAMPTZ | NULL: live. Set by `fafnir api key revoke`, with `revoked_by`. |
| `revoked_by` | TEXT | |
| `note` | TEXT | Free text from `--note`. |
| `serves_third_party` | BOOLEAN | Migration 0061 (EI-6). True only for a key issued with `fafnir api key create --third-party`: the owner's own, served indicator series under a `third_party` licence (ADR 0034 §4). Every key issued before 0061 is false, and there is no default: each insert states it. Never updated: a change is a new key. |

## Schema: `landing`

### `landing.fmp_raw` — raw immutable payloads. **Grain:** `raw_id`.
Ground truth for any field whose meaning is later questioned. Kept or deleted under
FMP's licence.

| Column | Type | Notes |
|---|---|---|
| `raw_id` | BIGINT IDENTITY PK | |
| `ingestion_run_id` | BIGINT → ops.ingestion_run | |
| `endpoint` | TEXT NOT NULL | FMP's path: `historical-price-eod/non-split-adjusted`, `splits`, `dividends`, `splits-calendar`, `dividends-calendar`, `profile`, `symbol-change`, and from v1.5.0 `delisted-companies`. |
| `params` | JSONB NOT NULL | The request's query, as sent. |
| `symbol` | TEXT | NULL for a market-wide endpoint (the calendars, the delisted sweep). |
| `http_status` | INTEGER | 200 on every row on 2026-10-31. |
| `payload` | JSONB | The response body, as received. |
| `payload_hash` | TEXT | Indexed, to find repeated payloads. |
| `bytes` | BIGINT NOT NULL | |
| `fetched_at` | TIMESTAMPTZ NOT NULL | Indexed with `(endpoint, symbol)`, newest first. |

**What it does not hold:** `stock-list`/`company-screener`, the security-master
universe. The screener cannot be audited after the fact; `core.security.updated_at`
is its trace. 914,989 rows, 6.2 GB, on 2026-10-31 (the largest relation outside
`core.daily_price`). Nothing new lands for the securities Sharadar feeds.

### `landing.economic_payload` — dismal's documents

Described with the [economic indicators](#landingeconomic_payload--dismals-documents-as-landed)
(migration 0057). The Treasury loader lands nothing; the indicator loader (EI-3)
lands every document it reads, before parsing it, and parses only the landed copy.
A dry run lands nothing.

### Short interest (migration 0077)

FINRA's equity short interest, archived as published (factor library
[FL-0](plans/factor-library-roadmap.md#fl-0-start-now-items)); written by
[`fafnir ingest short-interest`](ingestion.md#short-interest-from-finra). FINRA may drop
old files, so the archive is their only sure copy: its rows are never deleted, and 0077's
down migration refuses while it holds one.

**`landing.short_interest_file`.** **Grain:** `file_id`; one row per
`(source, settlement_date, sha256)`. Unlike `landing.sharadar_file`, it holds the file, so
the database's dumps carry it: 139 MB for the 216 files of 2026-12-31, and about
18 MB a year. `landing.short_interest` was 769 MB with its indexes.

| Column | Type | Notes |
|---|---|---|
| `settlement_date` | DATE | The day the positions describe |
| `published_date` | DATE CHECK | The day they became public. **What a point-in-time read cuts on** |
| `published_source` | TEXT CHECK | `scheduled` (FINRA's schedule) or `observed` (the day a load saw a late or replacing file) |
| `file_name` / `sha256` / `bytes` | | The file as downloaded |
| `content` | BYTEA | The file, gzipped |
| `rows` / `rows_rejected` | INTEGER | Rows stored; rows that could not be read (they stay in `content`) |
| `columns` | TEXT[] | The header as found |
| `last_modified` | TIMESTAMPTZ | When FINRA last uploaded it. Later than the publication, by years for the files uploaded again on 2023-07-27 |
| `fetched_at` / `ingestion_run_id` | | When, and the run |

**`landing.short_interest`.** **Grain:** `(file_id, line_no)`. FINRA's columns, typed. No
`security_id`: the [views](#short-interest-views-and-functions) match it when read.

| Column | FINRA's column | Notes |
|---|---|---|
| `symbol` | `symbolCode` | No punctuation: `BRKB`, `BACPRL` |
| `issue_name`, `exchange_code`, `market_class` | `issueName`, `issuerServicesGroupExchangeCode`, `marketClassCode` | `market_class` is `NYSE`, `NNM` and `SC` (Nasdaq), `AMEX`, `ARCA`, `BZX`, `IEX`, `TXSE`, `OTC`, `OTCBB` |
| `short_position` | `currentShortPositionQuantity` | Shares |
| `previous_short_position` | `previousShortPositionQuantity` | As this file states it, so after a split or a revision it is not what the previous file said |
| `average_daily_volume`, `days_to_cover` | `averageDailyVolumeQuantity`, `daysToCoverQuantity` | FINRA writes `days_to_cover` as 1 for less than a day and 999.99 at most, or for no volume. Compute it from the two quantities instead |
| `is_split`, `is_revised` | `stockSplitFlag`, `revisionFlag` | |

### `landing.sharadar_file` — the Sharadar file ledger. **Grain:** `file_id`.
One row per file downloaded from Sharadar (migration 0030, plan v2). The file is
on disk under `[sharadar] bulk_dir`, named by its content. There are no typed
landing tables: loaders read the file through `fafnir.sources.sharadar_files`
and write `core` directly. Unlike `landing.fmp_raw`, the ledger does not hold the
data. A restore of the database brings the ledger back without the files (see
[operations.md](operations.md#backups)).

| Column | Type | Notes |
|---|---|---|
| `file_id` | BIGINT IDENTITY PK | |
| `vendor_table` | TEXT CHECK | Sharadar's modern name: `stocks` (not `SEP`), `funds` (SFP), `fundamentals` (SF1), `tickers`, `actions`, `daily`, `metrics`, `descriptions`, `events`, `sp500`, `insiders`, `holdings`, `holdings_investor`, `holdings_ticker`. Only the first five have been fetched. |
| `kind` | TEXT CHECK | `full` (a bulk file, `years=5\|10\|full`) or `delta` (a slice: a date, a `lastupdated` window). |
| `filters` | JSONB | What was asked for, as sent. A full `stocks`, `funds` or `fundamentals` file fetched since #238 also carries `tickers_file_id`: the TICKERS file fetched with it, by which its readers map each permaticker to the ticker the file names its rows by. |
| `path` | TEXT CHECK | Relative to `bulk_dir`: `<sha256><suffix>`. Never absolute, never `..`. |
| `member` | TEXT | The CSV inside a zip; NULL for a plain or gzipped CSV. |
| `sha256` | TEXT UNIQUE | The file's content hash: a file already held is not recorded twice. |
| `bytes` / `rows` | BIGINT | Size on disk; data rows, NULL until first read. |
| `columns` | TEXT[] | The CSV header as found, for drift checks against the next file. |
| `fetched_at` / `ingestion_run_id` | | When, and the run that fetched it. |
| `status` / `status_at` | TEXT CHECK | The file's lifecycle: `downloaded` (default), `superseded` (a newer full of the table), `deleted` (gone from disk; `source sharadar-prune`). Not a loader's progress: several loaders read one file, and each keeps its own record. |

Indexed on `(vendor_table, kind, fetched_at DESC)`. On 2026-10-31: 34 rows. The
current full file of each of `stocks`, `funds`, `fundamentals`, `tickers` and
`actions`, older fulls `superseded` or `deleted`, and 22 nightly deltas (`stocks`,
`funds`, `fundamentals`). MCP `sharadar_files` reads it.

---

## Schema: `factor`

Migration 0049 ([ADR 0023](adr/0023-factor-data-platform.md),
[ADR 0024](adr/0024-factor-storage-postgres-and-parquet.md),
[ADR 0026](adr/0026-factor-outputs-load-from-run-artifacts.md); milestone M2 of the
[factor platform roadmap](plans/factor-platform-roadmap.md)). The factor model's
registry, run record and small results. `fu` computes the model and writes a run
artifact; `fafnir factor load` (milestone M6) promotes it into these tables and the
store ([below](#the-factor-store-parquet-files-under-factor-store_dir)); the registry
is written by `fafnir factor registry sync`.

- **Security-level data is not here.** Descriptors, exposures, specific returns and
  specific risk are Parquet files under `[factor] store_dir`; `factor.partition` is
  their register.
- **Model outputs are `DOUBLE PRECISION`.** They are estimates, not money.
- **Returns are decimal** (0.01 is 1%), for the session named by `trade_date`, on
  exposures known at the prior close.
- **Every result row carries `run_id`**, and `factor.run` ties it to the code, the
  configuration and the state of each input.
- **Readers use `mart.v_factor_*`**
  ([above](#the-factor-platforms-views-views)). Only `fafnir_ingest` (writes) and
  `fafnir_ops` (reads) reach the schema itself.

### The registry: `factor.factor_def`, `factor.model_def`, `factor.model_factor`, `factor.index_def`

**Grain:** `factor_id`; `model_id`; `(model_id, factor_id)`; `index_id`. Written by
`fafnir factor registry sync` from the file `fu` exports
([operations.md](operations.md#the-factor-registry)). Adding a factor is a row,
never DDL.

| Column | Type | Notes |
|---|---|---|
| `factor_def.factor_id` | BIGINT identity PK | |
| `code` | TEXT UNIQUE CHECK | The factor's stable name: `size`, `momentum_12_1`, `ind_banks`, `market`. Lower case, digits, underscores. Never reused. |
| `name`, `description` | TEXT | |
| `factor_family` | TEXT CHECK | `market`, `industry`, `style`, `technical`, `fundamental`, `statistical`. A kind of factor, not a model family. |
| `definition_ref` | TEXT | The `fu` module path of the implementation. |
| `definition_version` | TEXT | The library's current version of the definition. What a model was published with is `model_factor.definition_version`. |
| `inputs` | JSONB | The bulk reads and line items the definition depends on. |
| `lookback_sessions` | INTEGER CHECK | Sessions of history needed before the first value. NULL: none stated. |
| `first_observed_date` | DATE | First date the factor is fully observed, not imputed. NULL until measured. |
| `status` | TEXT CHECK | `research`, `candidate`, `active`, `deprecated`, `retired`. Retirement is soft: the row stays. |
| `created_at`, `updated_at`, `retired_at` | TIMESTAMPTZ | `retired_at` is set when `status` becomes `retired`. |
| `model_def.model_id` | BIGINT identity PK | |
| `name`, `version` | TEXT CHECK | Unique together: `us_equity_v1`, `1`. |
| `model_family` | TEXT CHECK | `barra_xs`; `statistical_pca` is reserved and not built. |
| `config` | JSONB | The full configuration: estimation-universe rule, weighting, constraints, transformation parameters, delisting rule, risk half-lives, industry map version. |
| `config_hash` | TEXT UNIQUE CHECK | sha256 of the model document: family, start date, configuration and the factor list with each factor's definition version. The identity of the version. |
| `start_date` | DATE | First date the model produces outputs for. |
| `status` | TEXT CHECK | `draft` (may change), `published` (frozen), `production` (one per `name`: `ux_model_def_one_production`), `superseded`. |
| `created_at`, `published_at` | TIMESTAMPTZ | `published_at` is NULL exactly while `draft`. |
| `model_factor.model_id`, `factor_id` | BIGINT FK | PK together. |
| `role` | TEXT CHECK | `market`, `industry`, `style`. |
| `position` | INTEGER | The factor's column number in this model, from 0, unique per model: the order of `factor_covariance.packed_upper` and of the exposure columns in Parquet. |
| `definition_version` | TEXT | The version of the factor's definition this model version was published with. |
| `orthogonalize_against` | BIGINT[] | `factor_id`s this factor's exposure is orthogonalized against, in order. Empty: none, and neutralized equals transformed. |
| `descriptor_weights` | JSONB | Descriptor code to weight. |
| `index_def.index_id` | BIGINT identity PK | |
| `model_id`, `factor_id`, `method` | BIGINT FK, BIGINT FK, TEXT | Unique together. `method` is `pure_factor` in v1; another construction on the same factor is another row. |
| `base_date`, `base_level` | DATE, DOUBLE PRECISION | The index stands at `base_level` (100 in v1) on `base_date`. |
| `created_at` | TIMESTAMPTZ | |

**A model version that has left `draft` does not change**
([ADR 0026 §5](adr/0026-factor-outputs-load-from-run-artifacts.md)). Triggers
(`factor.tg_model_def_frozen`, `factor.tg_model_factor_frozen`) refuse a change to
its name, version, family, configuration, hash or start date, any change to its
`model_factor` rows, its deletion, and a return to `draft`. Its status may still
move forward. `fafnir factor registry sync` refuses first, with a message.

### The run record: `factor.run`, `factor.current_run`, `factor.partition`

**Grain:** `run_id`; `(model_id, trade_date)`; `partition_id`. Written by
`fafnir factor load` (M6).

| Column | Type | Notes |
|---|---|---|
| `run.run_id` | UUID PK | Generated by `fu`; the key a load is idempotent on. |
| `model_id` | BIGINT FK | The model version run. NULL: a descriptor-only run. |
| `run_type` | TEXT CHECK | `daily`, `backfill`, `research`. |
| `date_from`, `date_to` | DATE | Sessions computed, inclusive. |
| `fu_version`, `fu_git_sha` | TEXT | The code that computed it. |
| `config_hash` | TEXT CHECK | The model configuration it ran under; NULL exactly when `model_id` is. |
| `inputs` | JSONB | The lineage block of every bulk read the run made ([ADR 0025](adr/0025-bulk-point-in-time-panel-reads.md)). |
| `manifest` | JSONB | The run's `manifest.json` as loaded ([schema](schemas/factor-manifest.schema.json)). |
| `artifact_sha256` | TEXT CHECK | sha256 of the manifest file. |
| `row_counts` | JSONB | Rows loaded per output. |
| `status` | TEXT CHECK | `promoted`, or `superseded` once every session it computed has been recomputed by a later run. |
| `host` | TEXT | The machine `fu` ran on. |
| `started_at`, `finished_at`, `loaded_at`, `superseded_at` | TIMESTAMPTZ | `fu`'s run; fafnir's load; `superseded_at` is set exactly when `status` is `superseded`. |
| `ingestion_run_id` | BIGINT FK | The load that promoted it (`ops.ingestion_run`). |
| `current_run.model_id` | BIGINT FK | NULL: the model-independent descriptor set. |
| `trade_date` | DATE | The session. Unique with `model_id`, NULLs counting as equal. |
| `run_id` | UUID FK | The run whose values are current for it. |
| `partition.partition_id` | BIGINT identity PK | |
| `run_id` | UUID FK | The run that wrote the file. |
| `dataset` | TEXT CHECK | `descriptor` (model-independent) or `exposure` (per model). |
| `model_id` | BIGINT FK | Set exactly for an `exposure` file. |
| `year` | INTEGER | Calendar year of the file's dates. |
| `path` | TEXT UNIQUE CHECK | The file, relative to `[factor] store_dir`; never absolute, never containing `..`. |
| `sha256`, `row_count` | TEXT CHECK, BIGINT | Of the file. |
| `date_from`, `date_to` | DATE | Dates in the file, inclusive. |
| `columns` | JSONB | The file's columns: name and type, in order. |
| `is_current` | BOOLEAN | True while `current_run` names the file's run for a date in it. False: nothing reads it, and retention may remove it. |

`factor.run` rows are never deleted. **One run is current per model version and
session**: `factor.current_run` holds one row per pair, and the unique key is the
whole constraint. It is a row per session, not a date range, because forbidding
overlapping ranges needs the `btree_gist` extension and this warehouse runs none
(migration 0049's header).

### The results: `factor.factor_return`, `factor.regression_stat`, `factor.factor_covariance`, `factor.index_level`, `factor.diagnostic`

**Grain:** `(model_id, factor_id, trade_date)`; `(model_id, trade_date)`;
`(model_id, trade_date)`; `(index_id, trade_date)`; `(run_id, model_id, trade_date,
scope, name, factor_id)`. Written by `fafnir factor load` (M6). The first four hold
current values: a recomputed run replaces the row. Diagnostics are kept per run.

| Column | Type | Notes |
|---|---|---|
| `factor_return.factor_return` | DOUBLE PRECISION | The factor's return for the session, decimal. |
| `std_error`, `t_stat` | DOUBLE PRECISION | Of the estimate. |
| `regression_stat.n_obs`, `n_estu` | INTEGER CHECK | Securities in the regression; in the estimation universe. |
| `r2`, `adj_r2`, `condition_number` | DOUBLE PRECISION | Weighted R-squared, adjusted, and the condition number of the weighted design matrix. |
| `factor_covariance.n_factors` | INTEGER CHECK | The matrix's dimension. |
| `packed_upper` | DOUBLE PRECISION[] CHECK | The upper triangle, row-major, in `model_factor.position` order: (0,0), (0,1) ... (0,n-1), (1,1) ... Exactly `n_factors x (n_factors + 1) / 2` values. Daily variance. |
| `half_life_sessions` | INTEGER CHECK | The EWMA half-life used. |
| `index_level.level` | DOUBLE PRECISION CHECK | The level at the session's close; positive. `level(t) = level(t-1) x (1 + index_return(t))`. |
| `index_return` | DOUBLE PRECISION | The session's return, decimal. NULL on the base date. |
| `diagnostic.diagnostic_id` | BIGINT identity PK | A surrogate: the natural key has optional parts. |
| `run_id`, `model_id`, `trade_date`, `factor_id` | | `model_id`, `trade_date` and `factor_id` are NULL where the statistic has none. Unique together with `scope` and `name`, NULLs counting as equal. |
| `scope`, `name` | TEXT CHECK | `exposure`, `return`, `risk` or `research`; the statistic (`coverage`, `vif`, `r2`, `bias_stat`). |
| `value`, `threshold`, `breached` | DOUBLE PRECISION, DOUBLE PRECISION, BOOLEAN | `value` NULL where the statistic is undefined (`fu` writes null, never NaN; a NaN is stored NULL). `threshold`: the alert level, and for a bias statistic the band's half-width around 1. `breached` is what the daily alert reads; `fu`'s diagnostics (its M8) always write it, and the loader stores a missing one as false. A whole-run statistic has no `trade_date`, a model-wide one no `factor_id` (ADR 0026, amendment of 2026-12-03). |
| `run_id` (every table) | UUID FK | The run that produced the row. |

### The factor store (Parquet files under `[factor] store_dir`)

Not tables: the security-level outputs, one file per run and calendar year,
registered in `factor.partition` and read only through that register
([ADR 0024](adr/0024-factor-storage-postgres-and-parquet.md)). Written by
`fafnir factor load`; removed only by the retention rules (`fafnir factor verify
--prune-superseded`, `fafnir factor purge`). The columns are `fu`'s (its ADR 0006
and its amendment); every file is zstd-compressed and sorted by `security_id` then
`date`.

```
<store_dir>/descriptor/year=YYYY/<run_id>.parquet
<store_dir>/exposure/model=<model_id>/year=YYYY/<run_id>.parquet
<store_dir>/.staging/<run_id>/...      a load in progress; never read
```

| File | Column | Type | Notes |
|---|---|---|---|
| exposure | `security_id`, `date` | int64, date32 | One row per covered security and session. A row dated `d` holds what is known at the close of `d`. |
| | `<style>` (one per style factor of the model) | float32 | The final exposure the next session's regression uses (after orthogonalization and re-standardization). Null: the style is absent that date. |
| | `<style>__transformed` | float32 | Only for the styles whose rule is `stored` (`config.artifact.transformed_rule`; in `us_equity_v1`: `residual_volatility`, `nonlinear_size`): the exposure before orthogonalization. The loader refuses a file with any other set. A style whose rule is `equal` has no column and its transformed value is the final one; one whose rule is `recovered` has it from the run's `factor.diagnostic` rows `restandardize_shift` and `restandardize_scale` (scope `exposure`): transformed = final x scale + shift, on rows whose `imputed` bit is clear (`fu`'s ADR 0006, amendment). Version 2 refuses a run where a recovered style lacks those rows on a date it has exposures. |
| | `industry_code` | string | The model's industry factor code at the close of `d`. |
| | `industry_carried_back` | bool | The industry came from a code carried back before the security's first filing (ADR 0028). |
| | `in_estu` | bool | In the estimation universe at the close of `d`. |
| | `imputed` | int32 | A bitmask: bit *i* (value 2^*i*) is the model's *i*-th style in factor `position` order (styles only), set where that exposure was imputed. Stated in the manifest schema from contract version 2. |
| | `total_return`, `return_imputed` | double, bool | The return over `d`, decimal; imputed for a delisting. |
| | `regression_weight` | double | The row's weight in the regression for `d`, normalized to sum 1; proportional to the square root of its market cap. Null: not in it. |
| | `market_cap` | double | The market cap the row's exposures were standardized with (contract version 2). Every estimation-universe row has one; a row outside it may not. |
| | `specific_return` | double | The return over `d` the factors do not explain. |
| | `specific_risk`, `specific_risk_structural` | double, bool | The daily specific volatility forecast at the close of `d`; whether it came from the structural fallback. |
| | `covered` | bool | False on a security's exit row: it left the coverage universe on `d` with a return. |
| | `run_id` | string | The run that wrote the row. |
| descriptor | `security_id`, `date` | int64, date32 | |
| | one column per descriptor (`log_cap`, `beta`, `book_to_price`, ...) | float32 | Model-independent raw descriptors. The loader refuses a column that no registered model version names in a factor's `descriptor_weights` (a modelled run: its own model's), or one stored as another type. A model may name a descriptor the run does not store (`size_cubed`, which fu derives). |
| | `knowledge_date`, `estimated_fundamentals` | date32, bool | When the fundamental inputs were known; whether that date is estimated (ADR 0018). |
| | `run_id` | string | |

A file is never rewritten. Every file carries `market_cap`, so the cap-weighted mean
of `factor_standardization` is always checked; contract version 1, which had no
market cap, is retired and refused ([ADR 0026, amendments of 2026-12-03 and
2026-12-04](adr/0026-factor-outputs-load-from-run-artifacts.md)).

**What a reader gets** (`duk factor exposures`, `factor_exposures`; M7). A reader
never opens a file the register does not name, and keeps only the rows whose
`(date, run_id)` is the session's current run in `mart.v_factor_current_run`, so a
superseded run never reaches it. A missing value is served as null, never NaN. The
exposure read's columns:

| Column | Type | Notes |
|---|---|---|
| `security_id`, `date`, `run_id` | int64, date32, string | As in the file. |
| `in_estu`, `covered`, `industry_code`, `industry_carried_back` | bool, bool, string, bool | As in the file. |
| `market_cap` | double | Present only when the files are contract version 2. |
| `imputed` | int32 | The file's bitmask. |
| `<style>` | double | The final exposure (the file's float32, widened). |
| `<style>__transformed` | double | By the model's declared rule (`config.artifact.transformed_rule`): `stored` the file's column, `equal` the final exposure, `recovered` final x `restandardize_scale` + `restandardize_shift` of the current run for that date. Null for an imputed value, and for every style of a model that declares no rule (contract version 1 models: only `transformed_stored_for` is served). |
| `<style>__imputed` | bool | Bit *i* of `imputed`, *i* the style's place among the styles in position order. |

`--raw` returns the descriptor file's columns as stored. `duk factor specific`
returns `security_id`, `date`, `run_id`, `covered`, `in_estu`, `total_return`,
`return_imputed`, `specific_return`, `specific_risk`, `specific_risk_structural` and
`regression_weight`.

## Schema: `forecast`

Migration 0059 ([ADR 0037](adr/0037-forecast-platform.md),
[ADR 0038](adr/0038-forecast-storage.md),
[ADR 0039](adr/0039-forecast-outputs-load-from-run-artifacts.md),
[ADR 0040](adr/0040-forecast-point-in-time-rules.md); milestone VM-A2 of the
[forecast platform roadmap](plans/forecast-platform-roadmap.md)). The forecast
platform's registry, run record, small results, targets and accuracy. `norn`
computes the forecasts and writes a run artifact; `fafnir forecast load` (VM-A7)
promotes it into these tables and the forecast store; the registry is written by
`fafnir forecast registry sync`. Nothing is loaded by the migration: every table
starts empty.

- **Security-level data is not here.** Each security's state, month-end horizons,
  parameters, realized measures and targets are Parquet files under
  `[forecast] store_dir`; `forecast.partition` is their register
  ([ADR 0038](adr/0038-forecast-storage.md)).
- **Model outputs are `DOUBLE PRECISION`.** They are estimates, not money. Every
  stored output is finite: a CHECK refuses NaN and ±Infinity, and an undefined value
  is NULL, never NaN.
- **Units.** Horizons are XNYS sessions after the origin (the close of
  `origin_date`). Variances are of log total returns: `var_h1` per session, a horizon's
  `variance` cumulative over it. CMAs are annual decimals (0.06 is 6%); the
  asset-class covariance is monthly.
- **`level` and `entity_id`.** In `param`, `aggregate_state`, `aggregate_forecast`,
  `aggregate_target`, `accuracy` and `diagnostic`, `entity_id` is an `aggregate_id`,
  an `asset_class_id` or (reserved for Phase B) a `factor_id`, as `level` says. It has
  no foreign key, being one of several tables'; the views join the code.
- **A model version that has left `draft` does not change**
  ([ADR 0039 §7](adr/0039-forecast-outputs-load-from-run-artifacts.md)). Triggers
  (`forecast.tg_model_def_frozen`, `forecast.tg_model_series_frozen`) refuse a change
  to its name, version, family, configuration, hash or start date, any change to its
  `model_series` rows (a row moved into or out of it included), its deletion, and a
  return to `draft`, with `restrict_violation`. Its status may still move forward.
  One version per name is `production` (`ux_forecast_model_def_one_production`).
- **Every result row carries `run_id` and `provenance`**, and `forecast.run` ties the
  run to the code, the configuration and the state of each input (RV4). Which run a
  reader gets for an origin is `forecast.designated_run`
  ([ADR 0040](adr/0040-forecast-point-in-time-rules.md)).
- **Foreign keys outside the schema.** `asset_class_def.proxy_security_id` and
  `pending_target.security_id` reference `core.security`, and `run.ingestion_run_id`
  references `ops.ingestion_run`. Merging or deleting a security a forecast row
  names fails loudly rather than leaving the row orphaned.
- **Readers use `mart.v_forecast_*`**
  ([above](#the-forecast-platforms-views-views)). Only `fafnir_ingest` (writes) and
  `fafnir_ops` (reads) reach the schema itself; `fafnir_ingest` cannot create objects
  in it, and the trigger functions are not executable by PUBLIC.

### The registry: `forecast.model_def`, `forecast.series_def`, `forecast.model_series`, `forecast.aggregate_def`, `forecast.asset_class_def`

Written by `fafnir forecast registry sync` from the file norn exports
([operations.md](operations.md#fafnir-forecast-registry-sync)); `production` and `superseded` are set only by `fafnir forecast promote` (VM-A7). Adding a series, an aggregate or an asset class is a row, never DDL (RV7).

#### `forecast.model_def`

Forecast model versions. Grain: model_id (one row per name and version). Immutable once it leaves draft: a change that alters outputs is a new version (ADR 0039 §7). One production version per name. Written by `fafnir forecast registry sync` from the file norn exports; production and superseded are set only by `fafnir forecast promote`.

| Column | Type | Notes |
|---|---|---|
| `model_id` | BIGINT identity PK | fafnir's id for the model version. Never in a manifest: a run names its model by name, version and config_hash. |
| `name` | TEXT CHECK | The model: us_vol_v1, us_ret_v1, us_cma_v1. |
| `version` | TEXT CHECK | The version of that model: 1, 2. Unique with name; written NAME@VERSION (us_vol_v1@1). |
| `model_family` | TEXT CHECK | volatility, return, cma. factor_risk and factor_return are reserved for Phase B and not built (ADR 0037), as 0049 reserves statistical_pca. |
| `config` | JSONB CHECK | The full configuration: windows, refit cadence, minimum history, the cap-and-blend rule, the fallback rule, the coverage rule, aggregates, asset-class proxies, the CMA's fixed inflation and real-growth assumptions, horizons. A JSON object. |
| `config_hash` | TEXT UNIQUE CHECK | sha256 of the canonical model document: name, family, start date, config and the series list in position order (doc/operations.md, "The forecast model hash"). The identity of the version; a run names it in its manifest. norn computes it in norn.artifacts.registry.config_hash, fafnir in fafnir.`forecast.registry.config_hash`. |
| `start_date` | DATE | The first origin the model produces (2001-01-02 for the v1 models). |
| `status` | TEXT CHECK | draft (may still change), published (frozen), production (the one readers get by default; one per name), superseded (a later version took production). |
| `created_at` | TIMESTAMPTZ | When the row was first written. |
| `published_at` | TIMESTAMPTZ CHECK NULL | When the version left draft. NULL exactly while draft. |
| `promoted_at` | TIMESTAMPTZ CHECK NULL | When the version last became production. NULL: never promoted. |

#### `forecast.series_def`

The series library. Grain: series_id (one row per series; code is its name). A series is target x method x horizon set x level, never an instrument (ADR 0039 §7). Adding a series is a row here, never DDL (RV7). Written by `fafnir forecast registry sync`.

| Column | Type | Notes |
|---|---|---|
| `series_id` | BIGINT identity PK CHECK | fafnir's id for the series. |
| `code` | TEXT UNIQUE CHECK | The series' stable name: sec_vol_garch_t, agg_vol_ewma, sec_rv_yz_21, sec_ret_capm, ac_cma_building_block, ac_cov_lw. Never reused for another definition. |
| `name` | TEXT | Display name. |
| `description` | TEXT | What the series is, in a sentence or two. |
| `target` | TEXT CHECK | variance, return, quantile (reserved: VaR and ES are derived from variance series in v1), cma, covariance, realized. |
| `level` | TEXT CHECK | security, aggregate, asset_class, factor (reserved for Phase B): what one value of the series is about. |
| `method` | TEXT CHECK | The estimator: ewma, garch_t, gjr_skewt, har_rv, cc, yang_zhang, parkinson, semidev, trailing_return, shrunk_mean, capm, building_block, yield_rolldown, cash, lw ... (norn's methodology defines each). |
| `unit` | TEXT CHECK | log_return (over the window or horizon), variance_per_session, annual_rate (CMAs), monthly_covariance. |
| `horizons` | INTEGER[] CHECK | Every horizon served, in XNYS sessions, ascending. Empty for a realized series (its window is in the definition). |
| `stored_horizons` | INTEGER[] CHECK | The horizons stored; the rest are derived on read from the stored state (ADR 0038 §3). Always a subset of horizons. |
| `cadence` | TEXT CHECK | daily, month_end: how often a value is produced. |
| `definition_ref` | TEXT | Where the implementation lives: the norn module path. |
| `definition_version` | TEXT | The library's current version of the definition. The version a model was published with is `forecast.model_series.definition_version`. |
| `inputs` | JSONB | The bulk reads the definition depends on (panel_prices, panel_bars, panel_rates ...), as norn declares them. |
| `min_history_sessions` | INTEGER CHECK NULL | Sessions of history a security needs before its first value: 63, 252, 504 (norn ADR 0004). NULL: none stated. |
| `benchmark_series_id` | BIGINT FK CHECK NULL | The series this one must beat out of sample (ADR 0037 §3). NULL: it is a benchmark or an estimate. References `forecast.series_def`. |
| `fu_model_ref` | TEXT CHECK NULL | Phase B only: the fu model version the series reads, NAME@VERSION (us_equity_v1@1), checked by the registry sync against mart.v_factor_model. NULL in Phase A. |
| `first_origin` | DATE NULL | The first origin with a value. NULL until measured. |
| `status` | TEXT CHECK | research (research runs only), candidate (in a model version, computed and scored, never served as the default), active (in a published version and eligible to be served), deprecated, retired. Retirement is soft: the row, its history and its lineage stay (ADR 0039 §7). |
| `created_at` | TIMESTAMPTZ | When the row was first written. |
| `updated_at` | TIMESTAMPTZ | When a sync last changed the row. |
| `retired_at` | TIMESTAMPTZ CHECK NULL | When status became retired. NULL exactly while it is not retired. |

#### `forecast.model_series`

A model version's series. Grain: (model_id, series_id). Frozen with its model once the model leaves draft (forecast.tg_model_series_frozen).

| Column | Type | Notes |
|---|---|---|
| `model_id` | BIGINT FK | The model version. References `forecast.model_def`. |
| `series_id` | BIGINT FK | The series it computes. References `forecast.series_def`. |
| `position` | INTEGER CHECK | The series' order in this model, from 0: the order of its column groups in the wide Parquet files (security_state). |
| `role` | TEXT CHECK | benchmark, challenger (norn ADR 0008): a challenger is served only after beating its benchmark out of sample. |
| `definition_version` | TEXT | The version of the series' definition this model version was published with. |

#### `forecast.aggregate_def`

The aggregates norn forecasts. Grain: aggregate_id (one row per aggregate; code is its name). The registry's current definitions, as factor.factor_def holds; what a model version used is in its config and hashed with it. Written by `fafnir forecast registry sync`.

| Column | Type | Notes |
|---|---|---|
| `aggregate_id` | BIGINT identity PK | fafnir's id; entity_id of a level = aggregate row. |
| `code` | TEXT UNIQUE CHECK | The aggregate's stable name: `us_market`, `us_size_1` ... `us_size_5`; sectors `us_sic_<code>` when ungated. |
| `name` | TEXT | Display name. |
| `kind` | TEXT CHECK | market, size_bucket, sector. |
| `universe` | TEXT | The member universe: common_stock (norn ADR 0004 §5). |
| `weighting` | TEXT CHECK | cap_prior_close: a member's weight on session s is its market cap at the close of s-1. |
| `definition` | JSONB | The membership rule: breakpoints, review cadence; for sectors the SIC map_version. |
| `definition_version` | TEXT | The version of that rule. |
| `first_date` | DATE NULL | The first session with a value. NULL until measured. |
| `status` | TEXT CHECK | active, gated, retired. Sectors are gated until ADR 0028's classification history is loaded and reviewed (ADR 0037 §4). |
| `gate` | TEXT CHECK | What a gated aggregate waits on, in words. Empty unless gated. |
| `created_at` | TIMESTAMPTZ | When the row was first written. |
| `updated_at` | TIMESTAMPTZ | When a sync last changed the row. |

#### `forecast.asset_class_def`

The CMA asset classes. Grain: asset_class_id (one row per class; code is its name). The registry's current definitions; the proxy a model version used is in its config and hashed with it. Nothing is spliced: a class before its proxy's inception is absent, and gap_note says so (ADR 0037 §4). Written by `fafnir forecast registry sync`.

| Column | Type | Notes |
|---|---|---|
| `asset_class_id` | BIGINT identity PK | fafnir's id; entity_id of a level = asset_class row. |
| `code` | TEXT UNIQUE CHECK | The class's stable name: us_equity, ust_short, ust_intermediate, ust_long, cash, intl_developed, emerging, ig_credit, high_yield, tips, reits, commodities, us_core_bonds, municipal (the last two since norn 0.39.0). |
| `name` | TEXT | Display name. |
| `construction` | TEXT CHECK | aggregate (an aggregate of securities), treasury_curve (FRED yields), risk_free (the bill rate), proxy_security (one ETF). |
| `proxy_aggregate_id` | BIGINT FK CHECK NULL | The aggregate it is built from. Set exactly when construction is aggregate. References `forecast.aggregate_def`. |
| `proxy_security_id` | BIGINT FK CHECK NULL | The proxy ETF. Set exactly when construction is proxy_security. References `core.security`. |
| `curve_series` | TEXT[] CHECK | FRED codes, for treasury_curve (DGS2, DGS5 ...) and risk_free (DTB3); empty otherwise. |
| `duration_bucket` | TEXT CHECK NULL | short, intermediate, long for a Treasury class; NULL otherwise. |
| `inception_date` | DATE NULL | The proxy's first usable session. |
| `first_origin` | DATE NULL | Inception plus the model's warm-up: no CMA before it. |
| `gap_note` | TEXT | What is absent and why ("no proxy before 2003-07-xx; absent, never spliced"), printed with every CMA table. |
| `status` | TEXT CHECK | active, retired. |
| `created_at` | TIMESTAMPTZ | When the row was first written. |
| `updated_at` | TIMESTAMPTZ | When a sync last changed the row. |

### The run record: `forecast.run`, `forecast.designated_run`, `forecast.partition`

Written by `fafnir forecast load` (VM-A7) in its promote transaction.

#### `forecast.run`

Promoted runs of norn. Grain: run_id. Every stored forecast value carries a run_id, and this row ties it to the code, the configuration and the state of each input (RV4). Rows are never deleted: a recomputed run is a new run, the old one is superseded, and its record and manifest stay (ADR 0038 §5, ADR 0040 §2).

| Column | Type | Notes |
|---|---|---|
| `run_id` | UUID PK | Generated by norn from everything that determines the output; the key a load is idempotent on. |
| `model_id` | BIGINT FK CHECK NULL | The model version run. NULL: a realized-set run (model-independent). References `forecast.model_def`. |
| `run_type` | TEXT CHECK | daily, backfill, research. A research run is never designated. |
| `claimed_provenance` | TEXT CHECK | live, backfilled, as the manifest claims it: live for a daily run, backfilled otherwise (norn ADR 0006). |
| `provenance` | TEXT CHECK | As the loader assigned it from its own promotion time (ADR 0040 §3): live, backfilled, or mixed for a daily run that caught up an origin whose next open had passed. Per origin a row is live exactly when run_type is daily and loaded_at precedes 09:30 ET of the session after the origin; `forecast.designated_run.provenance` is the per-origin value. A failed live claim is stored backfilled; a backfilled claim is never upgraded. |
| `date_from` | DATE CHECK | First origin computed, inclusive. |
| `date_to` | DATE CHECK | Last origin computed, inclusive. |
| `norn_version` | TEXT | The norn release that computed the run. |
| `norn_git_sha` | TEXT | The norn commit that computed the run. |
| `arch_version` | TEXT | The pinned arch version the fits used. |
| `config_hash` | TEXT CHECK NULL | The model configuration hash the run was computed under; equals `forecast.model_def.config_hash` of model_id. NULL exactly when model_id is. |
| `inputs` | JSONB | The lineage block of every bulk read the run made (ADR 0025), and the duk factor specific reads that supplied delisting returns, with the fu run each came from. |
| `manifest` | JSONB | The run's manifest.json as loaded (doc/schemas/forecast-manifest.schema.json). A score run's `purpose` (`manifest->>'purpose'`, `score` or `rescore_pending`) is here: such a run is designated for no origin (operations.md, "Score runs"). |
| `artifact_sha256` | TEXT CHECK | sha256 of the manifest file. |
| `row_counts` | JSONB | Rows loaded per output, and the refusals, fallbacks and pending targets by reason, as the loader counted them. |
| `status` | TEXT CHECK | promoted: loaded. superseded: designated for no origin any more (a later run took each), or its model version's files were purged. |
| `host` | TEXT NULL | The machine norn ran on. |
| `started_at` | TIMESTAMPTZ CHECK | When norn started the run. |
| `finished_at` | TIMESTAMPTZ CHECK | When norn finished the run. |
| `loaded_at` | TIMESTAMPTZ | When fafnir promoted the run: the time the live rule reads. |
| `superseded_at` | TIMESTAMPTZ CHECK NULL | When the run was superseded; its security-level files are removed `[forecast] artifact_retention_days` later. |
| `ingestion_run_id` | BIGINT FK NULL | The load that promoted it. References `ops.ingestion_run`. |

#### `forecast.designated_run`

Which run a reader gets. Grain: (model_id, origin_date), one row per model version and origin; model_id NULL is the realized set, and NULLs count as equal in the key. A run computes every series of its version, so this is ADR 0040 §4's rule per series: the latest-promoted live run, else the latest-promoted backfill run; research runs never. A live designation is final once the next open has passed. Written by the loader in its promote transaction.

| Column | Type | Notes |
|---|---|---|
| `model_id` | BIGINT FK NULL | The model version. NULL: the realized set. References `forecast.model_def`. |
| `origin_date` | DATE | The origin: the close of that session. |
| `run_id` | UUID FK CHECK | The run whose rows a reader gets for it. References `forecast.run`. |
| `provenance` | TEXT CHECK | live, backfilled: the designated run's provenance for this origin. Authoritative for readers; it is not in the immutable files. |
| `designated_at` | TIMESTAMPTZ | When this run was designated for the origin. |
| `replaced_run_id` | UUID FK CHECK NULL | The run this one displaced. NULL exactly for a first designation. References `forecast.run`. |
| `reason` | TEXT CHECK | first, later_live (a re-run on the same night, both in time), later_backfill (a later backfill over a backfilled origin), live_over_backfill. |

#### `forecast.partition`

The register of Parquet files in the forecast store. Grain: partition_id (one row per file; path is unique). A published file is immutable (ADR 0038 §2); duk opens only files named here, and the backup mirror follows this register (ADR 0038 §6). The row stays after the file is removed.

| Column | Type | Notes |
|---|---|---|
| `partition_id` | BIGINT identity PK | fafnir's id for the file. |
| `run_id` | UUID FK | The run that wrote the file. References `forecast.run`. |
| `dataset` | TEXT CHECK | security_state, security_monthend, security_param (per model), security_target, security_realized (the realized set). |
| `model_id` | BIGINT FK CHECK NULL | The model version. NULL exactly for security_realized and security_target. References `forecast.model_def`. |
| `year` | INTEGER CHECK | The calendar year of the file's origins. |
| `path` | TEXT UNIQUE CHECK | The file, relative to `[forecast] store_dir`, under its dataset's directory: `<dataset>/[model=<model_id>/]year=YYYY/<run_id>.parquet`. |
| `sha256` | TEXT CHECK | sha256 of the file. |
| `row_count` | BIGINT CHECK | Rows in the file. |
| `date_from` | DATE CHECK | First origin in the file, inclusive. |
| `date_to` | DATE CHECK | Last origin in the file, inclusive. |
| `columns` | JSONB | The file's columns: name, type and encoding, in order. |
| `is_current` | BOOLEAN CHECK | A model dataset: true while `forecast.designated_run` names the file's run for an origin in it. security_target: true until a later full realized-set run covers the file's whole origin range (a pending-only rescoring run never retires a file). False: nothing reads it by default, and retention may remove it. |
| `removed_at` | TIMESTAMPTZ CHECK NULL | When retention or `fafnir forecast purge` removed the file from the store. NULL: still in the store. Never set while is_current. |

### The small results: `forecast.param`, `forecast.aggregate_state`, `forecast.aggregate_forecast`, `forecast.cma`, `forecast.asset_class_covariance`

Written by `fafnir forecast load` (VM-A7). Each holds the designated run's rows: a later designated run replaces them. Security-level values are not here; they are Parquet files under `[forecast] store_dir`, registered in `forecast.partition`.

#### `forecast.param`

Fitted parameters for the non-security levels (a security's are in the security_param dataset). Grain: param_id; natural key (model_id, series_id, level, entity_id, refit_date). Holds the designated run's rows.

| Column | Type | Notes |
|---|---|---|
| `param_id` | BIGINT identity PK | fafnir's id for the parameter set; aggregate_state.param_id points here. |
| `model_id` | BIGINT FK | The model version. References `forecast.model_def`. |
| `series_id` | BIGINT FK | The series (method) fitted. References `forecast.series_def`. |
| `level` | TEXT CHECK | aggregate, asset_class, factor (reserved for Phase B). |
| `entity_id` | BIGINT | The aggregate_id, asset_class_id or factor_id, by level. |
| `refit_date` | DATE CHECK | The origin of the refit (a month-end). |
| `training_start` | DATE CHECK | First session of the fit window. |
| `training_end` | DATE CHECK | Last session of the fit window: never after refit_date. A row at origin t is served only with parameters whose training_end <= t (ADR 0040 §1). |
| `n_obs` | INTEGER CHECK | Observations in the fit (at most 2,520 sessions, at least 504; norn ADR 0005). |
| `params` | JSONB CHECK | Named float64 parameters: mu, omega, alpha, gamma, beta, nu, skew_lambda, kappa (the exact E[z^2 1{z<0}] of the fitted law; 0.5 if symmetric), har_b0, har_bd, har_bw, har_bm, ewma_lambda, unconditional_var, long_run_var_shrunk (the blend's state), and the standardized distribution's constants z_q95, z_q99, z_es95, z_es99 that VaR and ES are derived from (ADR 0038 §3). |
| `loglik` | DOUBLE PRECISION CHECK NULL | Log-likelihood under arch's definition (norn ADR 0002). Finite or NULL. |
| `converged` | BOOLEAN | Whether the optimizer converged. |
| `fallback_reason` | TEXT NULL | NULL: the fit is used. Else why the fallback rule applied (not_converged, nonstationary, short_history ...). |
| `run_id` | UUID FK | The run that produced the row. References `forecast.run`. |

#### `forecast.aggregate_state`

Daily state for aggregates and asset classes: what every derivable horizon comes from (ADR 0038 §3). Grain: (model_id, series_id, level, entity_id, origin_date). Holds the designated run's rows only: a later designated run replaces them.

| Column | Type | Notes |
|---|---|---|
| `model_id` | BIGINT FK | The model version. References `forecast.model_def`. |
| `series_id` | BIGINT FK | The series (method). References `forecast.series_def`. |
| `level` | TEXT CHECK | aggregate, asset_class. |
| `entity_id` | BIGINT | The aggregate_id or asset_class_id, by level. |
| `origin_date` | DATE | The origin: the close of that session. |
| `var_h1` | DOUBLE PRECISION CHECK | Next-session variance of the log total return, sigma^2_{t+1}, per session. Positive and finite. |
| `param_id` | BIGINT FK NULL | The refit in force (training_end <= origin_date). NULL for a parameter-free method: EWMA's lambda is in the config. References `forecast.param`. |
| `input_dq` | BOOLEAN | An error-level input flag was open at the origin on a bar in the fit window (ADR 0042 §1). The row is kept, never dropped; the flag ids are in the run's lineage. |
| `flags` | INTEGER CHECK | Bitmask, bits defined in the manifest's flag_bits: 0 fallback in force, 1 short history, 2 a member pending (aggregates) ... |
| `run_id` | UUID FK | The run that produced the row. References `forecast.run`. |
| `provenance` | TEXT CHECK | live, backfilled: the run's for this origin, held equal by the loader. |

#### `forecast.aggregate_forecast`

Stored horizons for aggregates and asset classes, month-end: the ones with no closed form, the blended long-run variances and the long horizons (ADR 0038 §3). Grain: (model_id, series_id, level, entity_id, origin_date, horizon_sessions). Holds the designated run's rows only.

| Column | Type | Notes |
|---|---|---|
| `model_id` | BIGINT FK | The model version. References `forecast.model_def`. |
| `series_id` | BIGINT FK | The series (method). References `forecast.series_def`. |
| `level` | TEXT CHECK | aggregate, asset_class. |
| `entity_id` | BIGINT | The aggregate_id or asset_class_id, by level. |
| `origin_date` | DATE | The origin, a month-end session. |
| `horizon_sessions` | INTEGER CHECK | The horizon, in XNYS sessions: 63 ... 2,520. |
| `variance` | DOUBLE PRECISION CHECK | The variance of the log total return over sessions t+1 ... t+h: cumulative, the sum of the sessions' variances. Positive and finite. |
| `long_run_variance` | DOUBLE PRECISION CHECK NULL | The blend's target, per session. NULL: no blend at this horizon. |
| `blend_weight` | DOUBLE PRECISION CHECK NULL | Weight on the long-run variance at this horizon, 0 to 1. |
| `input_dq` | BOOLEAN | As `forecast.aggregate_state.input_dq`. |
| `flags` | INTEGER CHECK | As `forecast.aggregate_state.flags`. |
| `run_id` | UUID FK | The run that produced the row. References `forecast.run`. |
| `provenance` | TEXT CHECK | live, backfilled: the run's for this origin. |

#### `forecast.cma`

Capital market assumptions. Grain: (model_id, series_id, asset_class_id, origin_date, horizon_sessions, statistic): US equity has two series, its full total and its total without the valuation term (norn methodology §8.2). Holds the designated run's rows only. Every row states its assumptions: until Phase C inflation and real growth are fixed in the model configuration, and are assumptions, not data (ADR 0037 §6). Two kinds of band, never merged (§8.6): outcome quantiles, which describe randomness, and equity's assumption band. Reshaped by migration 0068.

| Column | Type | Notes |
|---|---|---|
| `model_id` | BIGINT FK | The model version (us_cma_v1). References `forecast.model_def`. |
| `series_id` | BIGINT FK | The method: ac_cma_building_block (equity's full total), ac_cma_building_block_exval (without the valuation term), ac_cma_yield_rolldown, ac_cma_cash; ac_cma_trailing, the benchmark, every class's trailing history (norn methodology §8.9). References `forecast.series_def`. |
| `asset_class_id` | BIGINT FK | The asset class. References `forecast.asset_class_def`. |
| `origin_date` | DATE | The origin, a month-end session. |
| `horizon_sessions` | INTEGER CHECK | 756, 1,260 or 2,520 sessions: 3, 5 or 10 years. |
| `statistic` | TEXT CHECK | exp_return_geo, exp_return_arith, volatility, outcome_p05, outcome_p25, outcome_p75, outcome_p95, assumption_low, assumption_high. The outcome quantiles are of the realized annualized geometric return over the horizon if the CMA were exactly right, under iid lognormal returns; the assumption band, equity's alone, is the range of exp_return_geo as inflation and real growth move by the configured step and the valuation term runs from none to full. |
| `value` | DOUBLE PRECISION CHECK | Annual, decimal (0.06 is 6%). outcome_p25 <= exp_return_geo <= outcome_p75, and assumption_low <= exp_return_geo <= assumption_high. Finite. |
| `assumptions` | JSONB CHECK | The building blocks and every stated assumption: inflation and real_growth (fixed, from the config, until Phase C), yield, roll-down, valuation term, the outcome bands' probabilities, the setting behind each end of the assumption band; source "assumption" on each non-data input. |
| `run_id` | UUID FK | The run that produced the row. References `forecast.run`. |
| `provenance` | TEXT CHECK | live, backfilled: the run's for this origin. |

#### `forecast.cma_implied`

The reverse-optimization cross-check (norn methodology §8.8): the annual arithmetic excess returns that make the stated reference weights mean-variance optimal under the origin's Ledoit-Wolf covariance, Pi = delta Sigma w. Grain: (model_id, series_id, asset_class_id, origin_date), month-end, one row per class the weights name, held by the matrix or not. Reported beside the CMAs, never in their place. Holds the designated run's rows only. Added by migration 0068.

| Column | Type | Notes |
|---|---|---|
| `model_id` | BIGINT FK | The model version (us_cma_v1). References `forecast.model_def`. |
| `series_id` | BIGINT FK | The cross-check's series: ac_ro_implied. References `forecast.series_def`. |
| `asset_class_id` | BIGINT FK | The asset class. References `forecast.asset_class_def`. |
| `origin_date` | DATE | The origin, a month-end session. |
| `reference_weight` | DOUBLE PRECISION CHECK | The weight the model configuration states for the class (ro_reference_weights), 0 to 1. |
| `in_matrix` | BOOLEAN | Whether the origin's covariance holds the class. A class it does not hold (absent, or excluded for a short history) is listed with no weight and no implied return. |
| `weight` | DOUBLE PRECISION CHECK | The weight used: the stated weights of the classes held, renormalized to one. NULL when the matrix does not hold the class. |
| `implied_excess` | DOUBLE PRECISION CHECK | Pi for the class: an annual arithmetic excess return over cash, implied, never a CMA. NULL when the matrix does not hold the class. Finite. |
| `delta` | DOUBLE PRECISION CHECK | The risk aversion used (ro_delta), positive. |
| `run_id` | UUID FK | The run that produced the row. References `forecast.run`. |
| `provenance` | TEXT CHECK | live, backfilled: the run's for this origin. |

#### `forecast.asset_class_covariance`

The asset-class covariance for the CMAs. Grain: (model_id, series_id, origin_date): one row per method and month-end, the matrix packed, as factor.factor_covariance is. Holds the designated run's rows only. A matrix that is not positive semi-definite is refused by norn, never repaired (ADR 0037 §5).

| Column | Type | Notes |
|---|---|---|
| `model_id` | BIGINT FK | The model version (us_cma_v1). References `forecast.model_def`. |
| `series_id` | BIGINT FK | The method's series: ac_cov_ewma, or ac_cov_lw (its benchmark). References `forecast.series_def`. |
| `method` | TEXT CHECK | lw, ewma; held equal to the series' method. |
| `origin_date` | DATE | The origin, a month-end session. |
| `n_classes` | INTEGER CHECK | The matrix's dimension: the classes present at the origin. |
| `classes` | BIGINT[] CHECK | asset_class_ids in matrix order: only the classes present at the origin. |
| `packed_upper` | DOUBLE PRECISION[] CHECK | The upper triangle, row-major, in classes order: (0,0), (0,1) ... (0,n-1), (1,1) ... Covariance of monthly log total returns; a reader annualizes by x12. |
| `n_months` | INTEGER CHECK | The common window, in months. |
| `shrinkage` | DOUBLE PRECISION CHECK NULL | Ledoit-Wolf's shrinkage intensity, 0 to 1. NULL exactly for EWMA. |
| `psd_min_eig` | DOUBLE PRECISION CHECK | The smallest eigenvalue, as norn computed it; the loader re-checks it (forecast_covariance_psd). |
| `run_id` | UUID FK | The run that produced the row. References `forecast.run`. |
| `provenance` | TEXT CHECK | live, backfilled: the run's for this origin. |

### Targets and accuracy: `forecast.aggregate_target`, `forecast.pending_target`, `forecast.accuracy`, `forecast.diagnostic`

Written by `fafnir forecast load` from scoring and rescoring runs (VM-A8).

#### `forecast.aggregate_target`

Realized targets of aggregates and asset classes, written at maturity and never read before it (ADR 0040 §7). Model-independent. Grain: (level, entity_id, origin_date, horizon_sessions). A later run's row replaces an earlier one: a pending target is replaced by its scored row.

| Column | Type | Notes |
|---|---|---|
| `level` | TEXT CHECK | aggregate, asset_class. |
| `entity_id` | BIGINT | The aggregate_id or asset_class_id, by level. |
| `origin_date` | DATE CHECK | The origin of the forecasts this target scores. |
| `horizon_sessions` | INTEGER CHECK | The horizon, in sessions. |
| `matured_on` | DATE CHECK | Session t+h: the target is computed only once its price load is complete. |
| `realized_log_return` | DOUBLE PRECISION CHECK NULL | The log total return over sessions t+1 ... t+h. NULL exactly while pending. |
| `realized_variance` | DOUBLE PRECISION CHECK NULL | The sum of squared daily log returns over t+1 ... t+h. NULL exactly while pending. |
| `pending` | BOOLEAN CHECK | True while a value waits on a delisting return (ADR 0040 §8): neither scored nor dropped. |
| `pending_reason` | TEXT CHECK NULL | member_pending (an aggregate with a pending member), delisting_return_not_loaded. NULL exactly when not pending. |
| `n_members` | INTEGER CHECK NULL | Members over the window. Aggregates only. |
| `n_members_pending` | INTEGER CHECK NULL | Members whose target is pending. Aggregates only. |
| `run_id` | UUID FK | The run that produced the row. References `forecast.run`. |

#### `forecast.pending_target`

The register of pending security targets, so SQL, `fafnir forecast status` and the nightly plan see them without opening Parquet. Grain: (security_id, origin_date, horizon_sessions). A target waits here until fu's imputed delisting return is loaded; it is then scored by a rescoring run and marked resolved (ADR 0040 §8).

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT FK | The security whose target is pending. References `core.security`. |
| `origin_date` | DATE | The origin of the forecasts the target scores. |
| `horizon_sessions` | INTEGER CHECK | The horizon, in sessions. |
| `delisting_date` | DATE | The security's last bar inside the window. |
| `reason` | TEXT CHECK | delisting_return_not_loaded: fu's run for the delisting session is not loaded. |
| `run_id` | UUID FK | The run that wrote the target pending. References `forecast.run`. |
| `resolved_run_id` | UUID FK CHECK NULL | The rescoring run that scored it. NULL: still pending. References `forecast.run`. |
| `resolved_at` | TIMESTAMPTZ CHECK NULL | When it was resolved. Set exactly with resolved_run_id. |

#### `forecast.accuracy`

Accuracy aggregates (RV3). Grain: accuracy_id; natural key (model_id, series_id, horizon_sessions, level, entity_id, slice, origin_month, measure, provenance), entity_id NULL meaning pooled. Current values: a recomputation replaces the row. Live and backfilled are kept apart, always (ADR 0040 §6). Never a loss per forecast (norn ADR 0007).

| Column | Type | Notes |
|---|---|---|
| `accuracy_id` | BIGINT identity PK | A surrogate: the natural key has an optional part. |
| `model_id` | BIGINT FK | The model version. References `forecast.model_def`. |
| `series_id` | BIGINT FK | The series scored. References `forecast.series_def`. |
| `horizon_sessions` | INTEGER CHECK | The horizon scored, in sessions. |
| `level` | TEXT CHECK | security, aggregate, asset_class, factor. |
| `entity_id` | BIGINT NULL | The aggregate, class or factor. NULL: pooled over the level (always so for securities). |
| `slice` | TEXT CHECK | all, input_clean, input_flagged, common, etf, fund, size_1 ... size_5: the subset scored. |
| `origin_month` | DATE CHECK | The month of the origins scored: its first day. |
| `measure` | TEXT CHECK | qlike, mse_var, mz_alpha, mz_beta, mz_r2, var_hit_rate, kupiec_p, christoffersen_p, oos_r2, rank_ic, dm_stat_vs_benchmark, dm_p_vs_benchmark ... (norn ADR 0007). |
| `provenance` | TEXT CHECK | live, backfilled, any: the forecasts scored. |
| `value` | DOUBLE PRECISION CHECK NULL | The measure. NULL where it is undefined for the slice; never NaN. |
| `n` | INTEGER CHECK | Forecast-target pairs scored. |
| `n_pending` | INTEGER CHECK | Targets pending in the month: stated in every accuracy report. |
| `n_refused` | INTEGER CHECK | Uncovered securities whose targets were refused (ADR 0040 §8): counted, never imputed. |
| `n_flagged_input` | INTEGER CHECK | Pairs whose forecast carried input_dq. |
| `complete_through` | DATE | The last maturity date the value includes; the as-of read keeps the row only when it is on or before the as-of date. |
| `run_id` | UUID FK | The run that produced the row. References `forecast.run`. |
| `computed_at` | TIMESTAMPTZ | When norn computed the value. |

#### `forecast.diagnostic`

Fit, evaluation and output diagnostics, as factor.diagnostic. Grain: diagnostic_id; natural key (run_id, model_id, series_id, origin_date, scope, name, level, entity_id), the optional parts NULL where the statistic has none. Kept per run, so a superseded run's diagnostics stay readable.

| Column | Type | Notes |
|---|---|---|
| `diagnostic_id` | BIGINT identity PK | A surrogate: the natural key has optional parts. |
| `run_id` | UUID FK | The run that produced the statistic. References `forecast.run`. |
| `model_id` | BIGINT FK NULL | The model version. NULL where the statistic has none. References `forecast.model_def`. |
| `series_id` | BIGINT FK NULL | The series. NULL where the statistic has none. References `forecast.series_def`. |
| `origin_date` | DATE NULL | The origin. NULL: a whole-run statistic. |
| `scope` | TEXT CHECK | fit (model fit), evaluation (forecast evaluation), output (properties of the outputs: refusal counts, the reverse-optimization cross-check). |
| `name` | TEXT CHECK | The statistic: ljung_box_sq_p, sign_bias_p, nonconverged_share, fallback_share, reverse_opt_gap ... |
| `level` | TEXT CHECK NULL | security, aggregate, asset_class, factor. NULL: model-wide. |
| `entity_id` | BIGINT CHECK NULL | The entity of the level. NULL: pooled over it, or model-wide. |
| `value` | DOUBLE PRECISION CHECK NULL | Its value. NULL: not computable for this key; never NaN. |
| `threshold` | DOUBLE PRECISION CHECK NULL | The alert threshold it was judged against, from norn's diagnostics configuration (outside the model hash). NULL: none. |
| `breached` | BOOLEAN | True when value crossed threshold; what the morning report reads. |

### The forecast store (Parquet files under `[forecast] store_dir`)

Not tables: the security-level outputs, one file per run, dataset and calendar
year, registered in `forecast.partition` and read only through that register
([ADR 0038 §2](adr/0038-forecast-storage.md)). A file's path is relative to the
store and starts with its dataset's directory (`ck_partition_path_dataset`):

```
<store_dir>/security_realized/year=YYYY/<run_id>.parquet
<store_dir>/security_target/year=YYYY/<run_id>.parquet
<store_dir>/security_state/model=<model_id>/year=YYYY/<run_id>.parquet
<store_dir>/security_monthend/model=<model_id>/year=YYYY/<run_id>.parquet
<store_dir>/security_param/model=<model_id>/year=YYYY/<run_id>.parquet
```

The realized set and the targets are model-independent (`model_id` NULL); the other
three are per model version. The files' columns are the contract's (norn's manifest,
`doc/schemas/forecast-manifest.schema.json`, A2.2) and are documented here with the
loader (VM-A7). A file is never rewritten.

---

## Schema: `meta`

### `meta.schema_migration` — migration bookkeeping. **Grain:** `version`.
`version` (TEXT PK, `0001`…), `name`, `checksum` (SHA-256 of the up-migration),
`applied_at`. Written by `fafnir db migrate`, removed by `fafnir db rollback`. On
2026-10-31 the host held 0001–0040 (MCP `schema_state`); the repository's set ends at
0044.

---

## Source → table map

Since the cutover (2026-10-22) Sharadar is the primary vendor
(`[general] primary_price_vendor = "sharadar"`). FMP still feeds what Sharadar does
not: the `source = 'fmp'` securities with no feeding Sharadar link (`repo.fmp_fed`).
[ingestion.md](ingestion.md) has every command's request, target and natural key.

**Sharadar** (files under `[sharadar] bulk_dir`, ledger `landing.sharadar_file`):

| Sharadar table | Command | Target | Grain |
|---|---|---|---|
| TICKERS (`tickers`) | `ingest sharadar-master` | `core.vendor_security` | (vendor, vendor_table, vendor_key) |
| ACTIONS (`actions`), lifecycle events | `ingest sharadar-master` | `core.vendor_security_event` | the event grain |
| the master's events | `ingest sharadar-universe` | `core.security`, `core.symbol_xref`, `core.symbol_change` | security_id |
| TICKERS (dead issuers) | `vendor mint-delisted` | `core.security`, `core.symbol_xref`, `core.security_vendor_xref` | security_id |
| SEP (`stocks`), SFP (`funds`) | `ingest sharadar-prices` | `core.daily_price` (`source = 'sharadar'`, raw recovered) | (security_id, trade_date) |
| ACTIONS (splits, dividends) | `ingest sharadar-actions` | `core.corporate_action` (`source = 'sharadar'`) | (security_id, action_type, ex_date) |
| SF1 (`fundamentals`) | `ingest fundamentals` | `core.income_statement`, `core.balance_sheet`, `core.cash_flow_statement` | (security_id, period_type, fiscal_date, version_no, loaded_at) |
| SEP/SFP against FMP's bars | `vendor link`, `vendor correct` | `core.security_vendor_xref`; `core.daily_price` with `ops.vendor_correction` | — |

**TIPS** (no key; no payload is landed):

| Source | Command | Target | Grain |
|---|---|---|---|
| Treasury Fiscal Data: `treasury_securities_auctions_v2`, `tips_cpi_data_detail_v2`, `tips_cpi_data_detail` | `ingest tips` | `core.tips_security`, `core.tips_auction`, `core.tips_reference_cpi` (`source = 'fiscaldata'`) | cusip; (cusip, issue_date); index_date |
| Federal Reserve Board: `feds200805.csv` | `ingest tips-estimates` | `core.tips_real_curve` (`source = 'fedcurve'`), `core.tips_price_estimate` | (curve_date, known_on); (cusip, price_date, known_on) |
| Treasury FedInvest, a file saved by hand | `ingest tips-prices` | `core.tips_price` (`source = 'fedinvest'`) | (cusip, price_date) |

**FRED** (through the `dismal` command; no payload is landed, and `dismal`'s version is on the run's `params`):

| FRED series | Command | Target | Grain |
|---|---|---|---|
| `DTB3`, `DGS1MO` … `DGS30` (the rows of `core.economic_series`) | `ingest rates` | `core.economic_observation` (`source = 'fred'`) | (series_id, obs_date, vintage_date) |
| the indicators in [`inventory.toml`](indicators/inventory.toml), with ALFRED's vintages | `ingest indicators`, `indicators backfill` | `landing.economic_payload` (every document landed), `core.indicator_vintage`, `core.indicator_release`, `core.indicator_release_date` | the vintage grain |

The indicator registry itself (`core.indicator_series`, its lifecycle and
classification records and `core.indicator_event`) is written from the inventory
file by `fafnir indicators sync|add|retire|reclassify|purge`, not from FRED. NBER's
turn announcement dates (`core.nber_turn_announcement`, `core.nber_turn_event`)
are written from [`nber_turns.toml`](indicators/nber_turns.toml) by `fafnir
indicators nber-sync`.

**SEC EDGAR** (public files; a header read is landed in `landing.edgar_filing_header`, an N-PORT filing in `landing.nport_filing`):

| EDGAR file | Command | Target | Grain |
|---|---|---|---|
| `full-index/YYYY/QTRn/form.gz`, `daily-index/YYYY/QTRn/form.YYYYMMDD.idx` (else `company.gz`, `company.YYYYMMDD.idx`) | `ingest classification` | which filings to read (not stored) | — |
| `data/<cik>/<accession>.txt` (its header) | `ingest classification` | `landing.edgar_filing_header`, then `core.security_classification_history` (`source = 'edgar'`) | (cik, accession_no); (security_id, scheme, valid_from) |
| `full-index/YYYY/QTRn/form.gz`; `data/<cik>/<accession>.txt` (its header) and `data/<cik>/<accession>/primary_doc.xml`, forms `NPORT-P` and `NPORT-P/A` | `ingest holdings` | `landing.nport_filing`, then `core.fund_identity`, `core.fund_report`, `core.fund_holding` | accession_no; (security_id, valid_from); accession_no; (accession_no, line_no) |

**FINRA** (public files; each is kept whole):

| FINRA file | Command | Target | Grain |
|---|---|---|---|
| `equity/otcmarket/biweekly/shrtYYYYMMDD.csv` | `ingest short-interest` | `landing.short_interest_file`, `landing.short_interest` | (settlement_date, sha256); (file_id, line_no) |

**FMP** (`stable/` endpoints; payloads in `landing.fmp_raw`):

| FMP endpoint | Command | Target | Grain |
|---|---|---|---|
| `company-screener` (`stock-list` run) | `ingest securities` | `core.security` (incl. `market_cap_usd`, `beta`), `core.symbol_xref`, `ref.sector`, `ref.industry` | security_id |
| `profile` | `ingest securities --enrich`, `ingest tracked` | `core.security` (identifiers), `core.company_profile` | security_id |
| `historical-price-eod/non-split-adjusted` | `ingest prices` | `core.daily_price` | (security_id, trade_date) |
| `splits`, `dividends` (per symbol); `splits-calendar`, `dividends-calendar` | `ingest actions` | `core.corporate_action` | (security_id, action_type, ex_date) |
| `symbol-change` | `ingest symbol-changes` | `core.symbol_change`, `core.symbol_xref` | (source, old, new, change_date) |
| `delisted-companies` | `ingest delisted` | `core.security.delisted_date` | security_id |

In Sharadar mode only `ingest tracked`, `prices` and `actions` run, with
`--allow-secondary`, while `[general] fmp_secondary` is true; the screener,
symbol-change and delisted rows are FMP mode's.

**Derived and operator-written:**

| Writer | Target |
|---|---|
| `fafnir adjust` | `core.adjustment_factor` |
| `fafnir db refresh-marts` | `mart.security_latest`, `mart.fundamental_panel`, `mart.security_fundamentals_latest` (`maintenance.MATVIEWS`, in that order) |
| `dq run` (SQL checks, dorq) | `ops.data_quality_flag`; dorq's shadow file and `ops.load_watermark` |
| `dq resolve\|accept\|reopen\|recheck`, `dq label` | `ops.data_quality_flag`, `ops.dq_label` |
| `actions add\|delete\|redate`, `prices delete\|shift\|rescale`, `override revoke\|set-reason` | `core.corporate_action` / `core.daily_price` with `ops.operator_override` |
| `security merge\|split-history\|venue-transfer\|delist\|relist\|descope` | `core.security` and everything keyed on it; an `operator` run in `ops.ingestion_run` |
| `track add\|rm` | `ref.tracked_symbol` |
| `fund add\|remove` | `core.security`, `core.symbol_xref`, `ref.manual_fund` |
| `fund prices` (a file) | `core.daily_price`, `core.corporate_action` (`source = 'operator'`), then `core.adjustment_factor` |
| `fund mix` (a file), `fund delete-mix` | `core.fund_mix`, `core.fund_mix_weight` |
| `vendor link accept\|reject`, `vendor feed` | `core.security_vendor_xref`, `core.security_vendor_rejection` |

Domains not built are on [extending.md](extending.md)'s roadmap. Treasury rates come
from FRED since migration 0050 ([ADR 0027](adr/0027-treasury-rates-from-fred.md)):
`duk yc -S db` reads them, and falls back to FMP's curve while the warehouse holds
none. Economic indicators are stored from migration 0057
([ADR 0031](adr/0031-indicator-registry-lifecycle-and-classification.md)); their
loader and reads are later milestones of
[the indicators roadmap](plans/indicators-roadmap.md).
