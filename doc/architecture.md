# Fafnir Architecture

## Purpose

Fafnir is a durable, research-grade financial market data warehouse. It is the
single source of truth that multiple independent apps and agentic/MCP clients
read from. The schema is the long-lived asset; queries and apps come and go.

Three pillars govern every design choice: **correctness**, **integrity**, and
**performance at scale**. In market data a wrong number is worse than a missing
one, so correctness is non-negotiable.

## Layered (medallion) architecture

Provenance flows one direction; every downstream layer is rebuildable from the
one upstream.

```
 sources (Sharadar primary, FMP secondary; FRED through dismal for rates
     │   and economic indicators)
     │   throttled, retrying, bandwidth-metered loaders
     ▼
 landing   raw immutable payloads (landing.fmp_raw, landing.economic_payload) and
     │      the ledger of Sharadar's files on disk (landing.sharadar_file)
     │      ── ground truth
     │   validate + type at the boundary; quarantine failures
     ▼
 core      modeled, constrained source of truth
     │      security, symbol_xref, symbol_change, company_profile,
     │      vendor_security, security_vendor_xref,
     │      daily_price (raw OHLCV), corporate_action, adjustment_factor,
     │      income_statement, balance_sheet, cash_flow_statement (versioned, ADR 0018)
     │      economic_series, economic_observation (Treasury rates, ADR 0027)
     │      tips_security, tips_auction, tips_reference_cpi, tips_price,
     │      tips_real_curve, tips_price_estimate (TIPS, ADR 0046)
     │      fund_mix, fund_mix_weight (funds' published splits, ADR 0047)
     │      indicator_series and its records, indicator_vintage (economic
     │      indicators, ADRs 0031–0032; registry only until EI-3 loads vintages)
     ▼
 mart      derived read views/matviews and functions
            v_daily_price_adjusted (adjusted-on-read), security_latest,
            fn_statements_as_of, fn_fundamentals_ttm (point in time),
            fundamental_panel, security_fundamentals_latest (the factors, ADR 0019)
```

Cross-cutting schemas:

- **ref** — exchanges, sectors, industries, trading calendar (gap detection),
  and `tracked_symbol`, the declared universe.
- **ops** — `ingestion_run` (lineage), `data_quality_flag` (quarantine/anomalies),
  `load_watermark` (incremental high-water marks).
- **meta** — `schema_migration` bookkeeping.

## The three timelines

Market data lives on three separate clocks; fafnir keeps them distinct:

- **observation date** — what period the data describes (`trade_date`, `ex_date`,
  `fiscal_date` for statements).
- **knowledge date** — when it became known. A statement is known from its SEC
  filing date (`filing_date`, real for SF1's first-reported rows), and each version
  of it holds over a knowledge interval, `known_from` to `known_to`: a restatement
  starts a new version on the day fafnir first loads it, and closes the one before
  ([ADR 0018](adr/0018-bitemporal-fundamentals.md)).
- **load date** — when fafnir ingested it (`loaded_at`, `ops.ingestion_run`). A
  statement row also has `superseded_at`, set when a vendor correction replaced it,
  so a past state of the warehouse can be read back.

## Raw prices + derive-on-read adjustment (the key decision)

Adjusted price series are **not stable**: every new split or dividend re-scales the
entire history, so a stored adjusted close silently drifts and stops being
point-in-time reproducible.

Fafnir therefore stores **raw OHLCV only** (`core.daily_price`, immutable once the
day closes) plus a **corporate-actions** table and a derived **adjustment-factor**
table.

Getting genuinely raw prices takes care, because most of FMP's price payloads are
adjusted already. On `historical-price-eod/full`, `close` is adjusted **for splits**
and `adjClose` for splits *and* dividends — neither is raw. FMP's bars, for what FMP
still feeds, are therefore pulled from **`historical-price-eod/non-split-adjusted`**,
the one endpoint that returns prices as they actually traded. Feeding a pre-adjusted
series into fafnir's own factors would adjust it twice: AAPL's 1990-01-02 close would enter as ~$0.35
rather than its true ~$39.20, and the view would report ~$0.003. See
[adr/0004-unadjusted-price-feed.md](adr/0004-unadjusted-price-feed.md). Sharadar's
bars, nightly since the cutover and the backfilled history alike, are recovered
raw instead: the close is its `closeunadj`, and open, high, low and volume are
un-adjusted with its ACTIONS splits, guarded by a DQ check (ADR 0004's amendment).
Adjusted series are computed **on read** in `mart.v_daily_price_adjusted`.
Because factors are derived deterministically from corporate actions, the adjusted
series is **point-in-time stable and reproducible**. See
[adr/0001-raw-prices-plus-adjustment-factors.md](adr/0001-raw-prices-plus-adjustment-factors.md).

## Identity & survivorship

- A surrogate `security_id` is the identity of every security. **Tickers are never
  keys** — they are reused and renamed (FB→META). `core.symbol_xref` maps tickers
  to `security_id` over time.
- Delisted/inactive securities are **retained** (`delisted_date` set, never
  deleted), so backtests are free of survivorship bias **from 1998-01-01**. Before
  that date no vendor records delistings, so a cross-section is survivor-only. From
  1998 the issuers that died before fafnir first ran are minted from Sharadar
  (`source = 'sharadar'`).
- **Sharadar's permaticker is the identity authority.** A security's open link in
  `core.security_vendor_xref` names its permaticker, and from cutover Sharadar's
  TICKERS and ACTIONS drive listings, renames and delistings; `security_id` stays
  the key every table uses. A security with no link (mutual funds, and the few
  `vendor link` could not place) keeps its FMP identity. See
  [adr/0016-sharadar-identity-and-survivorship-floor.md](adr/0016-sharadar-identity-and-survivorship-floor.md).
- The universe has two halves. The **discovered** one maintains itself. Since the
  cutover the nightly job reads Sharadar's TICKERS and ACTIONS
  (`ingest sharadar-universe`): renames, delistings and new listings, resolved by
  permaticker. In FMP mode it re-reads the screener, so a security that lists today
  enters scope today (and, having no watermark, gets its full history on the same
  run). The **declared** one
  (`ref.tracked_symbol`) covers what no screener returns — an open-end mutual fund
  has no listing venue, so it is not screenable and must be declared. Both write
  through the same upsert on the same key, so a symbol in both converges on one
  `security_id`. See
  [adr/0006-curated-fund-universe.md](adr/0006-curated-fund-universe.md). A fund no
  vendor feeds is added and priced from files
  ([ADR 0047](adr/0047-funds-loaded-by-hand.md)). In FMP
  mode, before the screener, it applies ticker renames to the
  security that already holds the history, because to the screener a rename is
  indistinguishable from a new listing — and minting it as one would fork a
  company's identity into two `security_id`s. See
  [adr/0005-automatic-universe-maintenance.md](adr/0005-automatic-universe-maintenance.md).
- **More than one vendor writes to the same security.** Every fact row carries the
  party that supplied it in `source` (`fmp`, `sharadar` or `operator`; `tiingo` is
  allowed and unused, since Tiingo was not adopted); on `core.security` that is the
  vendor that *minted* it, while which vendor *feeds* its new rows is an explicit
  assignment. When two parties hold the same key the higher one wins, `operator > sharadar > tiingo > fmp`: a vendor never
  writes over a higher-ranked row, and replaces a lower-ranked one only through an
  explicit correction recorded in `ops.vendor_correction`, so it can be reviewed and
  reverted. See
  [adr/0015-multi-vendor-provenance-and-precedence.md](adr/0015-multi-vendor-provenance-and-precedence.md).

## Partitioning & TimescaleDB-readiness

`core.daily_price` is a single table **range-partitioned by `trade_date`** (yearly),
with `trade_date` in the primary key. This serves contiguous-series reads, makes
old partitions cheap to archive, and — crucially — keeps the grain identical to a
TimescaleDB hypertable, so the extension can be adopted later without a grain
change. See [adr/0003-postgres-now-timescale-later.md](adr/0003-postgres-now-timescale-later.md).

## Role model (least privilege)

| Role | Grants | Used by |
|---|---|---|
| `fafnir_ingest` | write landing/core/ref/ops | the loaders |
| `fafnir_read` | read core/mart/ref | research, notebooks |
| `fafnir_app` | read **mart** (+ ref) only | external apps, MCP, `duk -S db` |
| `fafnir_ops` | read everything, write nothing | the MCP `ops` profile, operators' reads |

A reader that cannot open a database connection reads through the host's HTTP API
with an API key ([ADR 0021](adr/0021-http-api-and-api-keys.md)). The API holds no
privilege of its own: it connects as a member of `fafnir_app` and serves the reads
`duk -S db` makes, so a key reaches what that role reaches and nothing else.

Reporting/research connects read-only. No application role owns `DROP`/`ALTER` in
production. Every query is parameterized.

## Economic indicators

The indicator registry (migration 0057) sits beside the Treasury rates
([ADR 0027](adr/0027-treasury-rates-from-fred.md)) and touches none of
their objects: `mart.fn_risk_free`, the `v_treasury_rate*` views, `duk yc -S db` and
the rate checks read exactly what they read before, which a regression test holds
byte for byte.

- **The file is the desired state.** `doc/indicators/inventory.toml` lists every
  series; `fafnir indicators sync` makes `core.indicator_series` match it and writes
  one `core.indicator_event` per change, naming the actor, the reason, the pull
  request and the file's git commit
  ([ADR 0031](adr/0031-indicator-registry-lifecycle-and-classification.md)).
  `doc/indicators/catalogue.md` is rendered from the same file, and the docs gate
  fails when the two drift.
- **Nothing is overwritten.** A series' lifecycle and its classifications are
  effective-dated records, appended in date order; the events, the vintages and
  the landed payloads refuse `UPDATE` and `DELETE` in the database. A retired series
  keeps its history and is still read as of a date it was active.
- **Vintages are the knowledge timeline.** Every value is stored with the date it
  became available (`available_on`) and where that date came from
  ([ADR 0032](adr/0032-indicator-vintages-and-availability.md)), so a read as of a
  date sees only what was known then.
- **Purge is the operator's alone.** `fafnir indicators purge` deletes a retired
  series and everything below it, through `core.fn_indicator_purge`, only after a
  logical dump taken since its last write; `fafnir_ingest` alone may call it, and no
  MCP tool reaches it.

## The factor platform

`fu`, a separate Python package, computes a daily equity factor model from fafnir's data;
fafnir stores and serves the result
([ADR 0023](adr/0023-factor-data-platform.md); [reading it](factors.md)).

```
 core, mart ──► duk's bulk point-in-time reads ──► fu ──► a run artifact on disk
 (prices, statements, rates,   each with a lineage block      Parquet files + manifest
  industry history, filings)                                        │
                                                                    ▼
                                                          fafnir factor load
                                              validate, stage, check, then promote
                                                      │                    │
                                                      ▼                    ▼
                                    factor schema (PostgreSQL)     factor store (Parquet)
                                    registry, runs, factor returns, exposures, descriptors,
                                    covariance, indices, diagnostics   specific returns and risk
                                                      └─────────┬──────────┘
                                                                ▼
                                             duk factor, the HTTP API, MCP
```

- **`fu` never touches the database.** It reads through `duk` and writes files
  ([ADR 0025](adr/0025-bulk-point-in-time-panel-reads.md),
  [ADR 0026](adr/0026-factor-outputs-load-from-run-artifacts.md)). fafnir's loader is the
  only writer of factor data.
- **Two stores, one register.** Small results are tables. Stock-level panels are Parquet
  files, because they are large and always read by column and date range. The database
  registers every file with its checksum, and a reader opens nothing the register does
  not name ([ADR 0024](adr/0024-factor-storage-postgres-and-parquet.md)).
- **A published model version never changes.** Any change that alters a number is a new
  version with its own history. A version is identified by the hash of its configuration.
- **One run is current per version and session.** Recomputing a range loads new runs that
  supersede the old ones for those dates. The old runs' records stay.
- **Every value traces back.** A row names its run; the run records fu's version and
  commit, the configuration hash and the state of every input it read.
- **Adding a factor adds rows, not columns or tables**, so no migration is needed.

## Entity overview

```
 ref.exchange ─┐         ┌─ ref.sector
               │         │
 ref.tracked_symbol ─────┤   (declared universe: funds and other unscreenable names)
               │         │
        core.security ───┼─ ref.industry
          │   │   │      │
          │   │   └── core.company_profile
          │   │
          │   └── core.symbol_xref            (ticker history)
          │
          ├── core.security_vendor_xref ──► core.vendor_security
          │       (a vendor's key over time;      (the vendor's own master)
          │        is_feed = who loads new rows)  core.vendor_security_event
          │                                       (its lifecycle events)
          │
          ├── core.daily_price                (raw OHLCV, partitioned)
          │       └► mart.v_daily_price_adjusted (× adjustment_factor)
          │
          ├── core.income_statement           (SF1 statements: a row per version
          ├── core.balance_sheet               of a period, known_from–known_to;
          ├── core.cash_flow_statement         line items in ref.statement_line_item)
          │
          └── core.corporate_action ──► core.adjustment_factor

 ops.ingestion_run ◄── every loader      landing.fmp_raw ◄── raw payloads
 ops.data_quality_flag ◄── quarantine/DQ ops.load_watermark ◄── incremental marks
 ops.vendor_correction ◄── replaced rows landing.sharadar_file ◄── Sharadar files on disk

 core.economic_series ──► core.economic_observation   (Treasury rates, ADR 0027)

 core.tips_security ◄── core.tips_auction, core.tips_price, core.tips_price_estimate
 (TIPS, ADR 0046)       core.tips_reference_cpi, core.tips_real_curve stand alone

 core.indicator_release ◄── core.indicator_series ──► core.indicator_lifecycle
        │                        │       │      └───► core.indicator_classification
        └► core.indicator_release_date   │
                                         └► core.indicator_vintage ──► landing.economic_payload
 core.indicator_event ◄── every registry change     core.nber_turn_announcement

 factor.factor_def ──► factor.model_factor ◄── factor.model_def ──► factor.index_def
                                                    │                    └► factor.index_level
                                                    ├──► factor.run ──► factor.partition
                                                    │        │          (Parquet files)
                                                    │        └────────► factor.diagnostic
                                                    ├──► factor.current_run
                                                    └──► factor.factor_return, regression_stat,
                                                         factor_covariance

 landing.edgar_filing_header ──► core.security_classification_history ──► ref.industry_map

 ref.manual_fund ──► core.security ◄── core.fund_mix ──► core.fund_mix_weight  (ADR 0047)

 ref.holdings_fund ──► core.fund_identity ──► core.fund_report ──► core.fund_holding
 landing.nport_filing ──────┴──────────────────────┘                     │
                                              core.issuer_identifier ◄────┘
```

A vendor's view of a security never overwrites `core.security` (ADR 0015): it lives
in `core.vendor_security`, keyed by the vendor's own id, and
`core.security_vendor_xref` says which fafnir security that id is, from when to when.

See the [data dictionary](data_dictionary.md) for every table and column.
