# Forecast platform: fafnir's roadmap

- Status (2026-12-27): **in build.** The decisions were approved at G0 on
  2026-12-06; G1 passed on 2026-12-06 and G2 on 2026-12-07
  ([master roadmap](operation-fafnir-forecasts-master-roadmap.md)). VM-A2, VM-A3 and
  VM-A7 are built, and so is VM-A8's fafnir part (A8.1, 3.60.0); VM-A9, VM-A10 and
  VM-A12 are in progress; VP1's host steps were done on 2026-12-19 (#354, #355). The
  pilot (VM-A11, G3) is next, and waits on the host (#365, #368); see the milestone table. Each milestone ends with a reviewed pull
  request and updates the status column here.
- Project: Operation Fafnir — Forecasts. The whole project, across six
  repositories, is in the [master roadmap](operation-fafnir-forecasts-master-roadmap.md);
  its [Names](operation-fafnir-forecasts-master-roadmap.md#names) are binding here.
  This document is fafnir's part.
- Decisions: ADRs [0037](../adr/0037-forecast-platform.md) to
  [0044](../adr/0044-duk-forecast-reads.md), *Accepted* at G1 (2026-12-06). The evidence is
  the [open-questions memo](forecast-open-questions.md).
- Companions: the [test strategy](forecast-platform-test-strategy.md), the
  [sizing report](forecast-platform-sizing.md), norn's
  [roadmap](https://github.com/rtrimble13/norn/blob/main/ROADMAP.md) and [methodology](https://github.com/rtrimble13/norn/blob/main/docs/methodology.md).
- Modelled on the factor platform's [roadmap](factor-platform-roadmap.md). The
  forecast platform copies its pattern and changes none of its code (RV14).
- **The table and column names below are the contract** that norn's writer, the
  manifest schema, `duk forecast` and the data dictionary cite. A name changed
  later is changed here first, in the same pull request as the code.

## Contents

- [What fafnir builds](#what-fafnir-builds)
- [Requirement IDs](#requirement-ids)
- [Milestones](#milestones)
- [VP1 — Host readiness](#vp1--host-readiness)
- [VM-A2 — Forecast schema foundations](#vm-a2--forecast-schema-foundations)
- [VM-A3 — panel_bars](#vm-a3--panel_bars)
- [VM-A7 — Loader and store](#vm-a7--loader-and-store)
- [VM-A8 — Scoring and diagnostics (fafnir's part)](#vm-a8--scoring-and-diagnostics-fafnirs-part)
- [VM-A9 — duk forecast](#vm-a9--duk-forecast)
- [VM-A10 — Output data quality](#vm-a10--output-data-quality)
- [VM-A11 — Backfill (fafnir's part)](#vm-a11--backfill-fafnirs-part)
- [VM-A12 — Daily automation (fafnir's part)](#vm-a12--daily-automation-fafnirs-part)
- [VM-A14 — Phase A handover (fafnir's part)](#vm-a14--phase-a-handover-fafnirs-part)
- [Phase B](#phase-b)
- [Phase C](#phase-c)
- [Drafted issues](#drafted-issues)
- [Later](#later)

## What fafnir builds

`norn` (repository `rtrimble13/norn`, created at VM-A1) computes realized
estimates, volatility forecasts, security-return benchmarks and capital market
assumptions from the warehouse, reading only through `duk`, and writes run
artifacts. fafnir supplies its inputs (the existing panel reads, plus
`panel_bars`), stores its outputs with lineage, checks them, scores nothing
itself, and serves everything through `duk forecast`, the HTTP API and MCP.

Terms used below, fixed by the master's
[Conventions](operation-fafnir-forecasts-master-roadmap.md#conventions):

| Term | Meaning |
|---|---|
| **Estimate** | A realized statistic over a trailing window ending at the close of t: a trailing return, a close-to-close or range-based volatility. Model-independent. |
| **Forecast** | A statement at the close of t about the window t+1 … t+h: a variance, a quantile, an expected return. Made by one model version. |
| **Origin** | The close of session t. A forecast with origin t uses only data known at that close. Column `origin_date` everywhere. |
| **Horizon** | XNYS sessions, `horizon_sessions`: 1, 5, 21, 63, 126, 252; 756, 1,260, 2,520 for 3, 5 and 10 years. |
| **State** | What a horizon is derived from: the next-session variance (`var_h1`) at an origin, with the parameters of the refit in force. Stored daily. Every horizon a closed form can reach is derived on read in `duk`, never stored (ADR 0038, 0044). |
| **Stored horizon** | A horizon with no closed form (HAR at 5 and 21, the long horizons, return forecasts, CMAs). Stored at the series' cadence. |
| **Series** | A registry definition, not an instrument: target × method × horizon set × level (memo Q3(e)). Instruments enter and leave by the coverage rule (norn ADR 0004), never by registration. Adding or retiring a series is a registry change, never DDL (RV7). |
| **Model version** | A frozen configuration and series list under a name (`us_vol_v1`, `us_ret_v1`, `us_cma_v1`), identified by its `config_hash`. A change that alters outputs is a new version. One version per name is `production`. |
| **Realized set** | The model-independent outputs: realized estimates and realized targets. Its rows carry `model_id` NULL, as the factor platform's descriptors do. |
| **Run** | One execution of `norn` for one model version (or the realized set) over a range of origins. Its **artifact** is the directory of Parquet files and a `manifest.json` it writes. |
| **Provenance** | `live`: from a `daily` run promoted before the open of the session after its origin. `backfilled`: everything else. Assigned by the loader per run and origin, from its own promotion time, never norn's clock, and carried on every row a reader gets (ADR 0040 §3). |
| **Designated run** | For each model version and origin, the one run whose rows a reader gets: the latest-promoted live run if there is one, else the latest-promoted backfill run. `research` runs are never designated, and a live designation is final once the next open has passed (ADR 0040 §4). |
| **Target** | The realized outcome a forecast is scored against, stored once the window has matured. |
| **Pending target** | A target whose window contains a delisting for which fu's imputed return (`return_imputed`, through `duk factor specific`) is not loaded. Not scored and not dropped; scored when the return arrives (memo Q11b; ADR 0040). |

## Requirement IDs

The project's own IDs, prefixed so they cannot be confused with the factor
platform's R1–R16:

| ID | Requirement |
|---|---|
| RV1 | Estimates (realized) and forecasts (origin and horizon) of return and volatility at short, intermediate and long horizons |
| RV2 | Minimal look-ahead: walk-forward, point-in-time inputs, survivorship-free, a leakage test |
| RV3 | Accuracy built in: targets stored at maturity, every forecast scored against its benchmark, accuracy stored and served |
| RV4 | Lineage: every row carries its run, and every run records its model version, configuration hash, code versions and input lineage |
| RV5 | `duk` connectivity: CLI, Python, HTTP API and MCP, with a backtest-safe as-of rule |
| RV6 | Statistical diagnostics of forecast accuracy and model fit |
| RV7 | Series added and removed at any time through a registry and lifecycle commands, never a schema change |
| RV8 | Complete documentation |
| RV9 | Automation; agent-operable build and maintenance |
| RV10 | Thoughtful tests |
| RV11 | Roadmaps, ADRs and issues in every affected repository |
| RV12 | Operations skills in fafnir and norn; analyst skills in alpha-tango |
| RV13 | Usable by backtests, factor modelling, CMAs, `po` and `risky` |
| RV14 | Independence from the efforts in flight |
| RV15 | Data quality of inputs and outputs |
| RV16 | Capacity sized, measured and within the host's limits |
| RV17 | Purely additive |

## Milestones

| ID | Milestone (fafnir's part) | Depends on | RV-IDs | ADRs | Status |
|---|---|---|---|---|---|
| VP1 | Host readiness (operator) | — (before VM-A11's full load) | RV16 | 0038, 0043 | done 2026-12-19: both volumes at 160 GB (VP1.1, #354); norn 0.32.0 installed at `/opt/norn` with its role, directories and DSN, and the forecast dry run passed (VP1.2, #355) |
| VM-A2 | Forecast schema foundations: migration 0059, grants, views, store layout, contract v1, `registry sync` | G1 | RV4, RV7, RV17 | 0037, 0038, 0039 | built: the schema, grants and views (3.27.0, migration 0059, A2.1); the contract v1, its examples with the expected derived horizons, VaR and ES, and `registry sync` (3.28.0, A2.2); migration 0059 applied on the host 2026-12-09 (A2.3) |
| VM-A3 | `panel_bars`: bulk point-in-time adjusted OHLC with lineage | G1 | RV2, RV5 | 0041 | built (3.23.0, migration 0056); lineage blocks for the calendar, the curve and `factor_specific` (A3.4, #396, 3.41.0); `panel_dq_flags` (A3.3, #395, 3.46.0, migration 0066); migrations 0056 and 0066 applied on the host (2026-12-09, 12-14); a year read on the host in 56.64 s, inside the 60 s budget (A3.2, #360, 2026-12-22) |
| VM-A7 | Loader and store: `load\|runs\|verify\|promote\|purge`, structural checks, retention, the backup mirror | VM-A2; norn VM-A6's fixture artifact | RV3, RV4, RV15, RV17 | 0038, 0039, 0040 | A7.1 built (3.43.0): `load`, `runs`, `verify` for the security-level files, designation, provenance and the seven structural checks; A7.2 built (#362; merged as 3.44.0 after #430 had released 3.44.0, so first released in 3.45.0): `promote`, `purge`, retention, the backup mirror; the CMA run's small tables (3.70.0); `param` and `aggregate_state` wait on a run that writes them |
| VM-A8 | Scoring and diagnostics, fafnir side: targets, pending rescoring, accuracy, diagnostics stored | VM-A7; norn VM-A8 | RV3, RV6 | 0039, 0040 | A8.1 built (3.60.0) |
| VM-A9 | `duk forecast`: reads, HTTP API, MCP, derived horizons, as-of and provenance rules, `doc/duk.md` | VM-A7 | RV5, RV13 | 0040, 0044 | in progress: `duk.datasource.forecast_horizons`, held to the contract's examples (3.64.0, A9.1); `duk forecast models|series|runs|accuracy|diagnostics`, served and as MCP tools (3.65.0); `duk forecast realized|vol|var` from the store, with the size guard (3.66.0); `cma` and `covariance` (3.71.0); a pinned `--run` and the aggregates' and classes' long-horizon volatility (3.72.0); the seven worked examples in `doc/duk.md`, run against the fixtures in CI; `returns`, on norn 0.33.0's `us_ret_v1` (3.84.0): the eleven commands are built; the host's release (A9.2) open |
| VM-A10 | Output data quality: SQL checks, two interim checks, the dorq forecast profile, the five dorq issues | VM-A7 | RV15 | 0042 | in progress: the stored checks and the interim checks built (3.62.0, A10.1); the dorq forecast pass, its namespace and `fafnir forecast dq` built (3.63.0, A10.2); the profile installed on the host next (A10.3, the operator) |
| VM-A11 | Backfill, fafnir side: pilot (G3), audit (G4), full history (G5) | VM-A8, VM-A9, VM-A10, VP1, G2 | RV1, RV2, RV3, RV16 | 0040, 0043 | not started |
| VM-A12 | Daily automation, fafnir side: unit, script, summary, monitor, report, runbooks, skill | VM-A11's pilot | RV9, RV12 | 0043 | in progress: `fafnir forecast nightly\|status`, `scripts/forecast_update.sh`, the units and the summary built (3.67.0, A12.1's first part, #373); scoring, rescoring and `norn diagnose` in the night, with ADR 0038 §5's keep rule for the artifacts norn scores (3.68.0, #373's second part); the monitor's `forecasts` section, the morning report's item, the runbooks and "Deploying norn" (3.68.1, A12.2, #374); the `fafnir-forecasts` skill (3.68.2, A12.3, #375). The timer is enabled by the operator after G5's promotions (A12.4) |
| VM-A14 | Phase A handover, fafnir side: docs gate, data dictionary, traceability (G6) | all of the above | RV8, RV11 | — | not started |
| VM-B0 | Phase B readiness: fu M9 loaded, `duk factor` released at it, Phase B ADRs | fu M9 | RV14 | new at VM-B0 | not started |
| VM-B1/B2/B3 | Storage for F(h), composed security variance and factor-implied returns (fafnir side) | VM-B0 | RV1, RV3, RV13 | new at VM-B0 | not started |
| VM-B4 | SEC N-PORT holdings as a new fafnir source | VM-B0 | RV2, RV17 | 0045 | in progress, started ahead of VM-B0 by the owner on 2026-12-31 for the asset-class proxies and index trackers: the tables, the identity map, the loader and the trial's report built (3.95.0); the one-quarter trial on the host next, then its review, the read, the checks and the other quarters |
| VM-B5 | ETF look-through, fafnir side: storage and reads | VM-B2, VM-B4 | RV1, RV13 | norn's at VM-B5 | not started |

VM-A0, A1, A4, A5, A6 and A13 are other repositories' (master roadmap). fafnir
has no Phase C milestone ([below](#phase-c)).

Every milestone that adds a migration is at least a minor release
([releasing.md](../releasing.md), ADR 0022). VM-A3 took migration 0056, the next
free number when its pull request opened (fafnir 3.23.0). VM-A2's forecast schema
was planned as 0057, took 0058 when its pull request opened, and moved to 0059 when
the indicators effort merged its migrations first: 0057 (#379) and 0058 (the
indicator reads, #387). If that number
moves again, the migration's two files are renamed and the references here follow;
its tests find it by name (`forecast_schema`), not number. Phase B's take the next
free number when their pull requests open. Nothing merged is renumbered.

---

## VP1 — Host readiness

**Status:** done 2026-12-19. Both volumes are at 160 GB (VP1.1, #354); norn 0.32.0 is
installed at `/opt/norn` with its role, directories and DSN, and the forecast dry run
passed (VP1.2, #355). **Scope.** Operator actions on the warehouse host that
VM-A11 assumes. None is code here. **Decisions:** [ADR 0038](../adr/0038-forecast-storage.md) (store on the data
volume), [ADR 0043](../adr/0043-forecast-pipeline-operations.md) (capacity, units). **RV-IDs:** RV16. **Depends on:** nothing;
the volumes must be grown before G5.

| # | Action | Commands, where known | Needed by |
|---|---|---|---|
| 1 | Logical dump first | `sudo -u fafnir scripts/backup_dump.sh` and confirm the dump in `/var/backups/fafnir` | before 2 |
| 2 | Grow the backup volume to 160 GB | Hetzner console or `hcloud volume resize <backup-volume> --size 160`; then `sudo resize2fs /dev/disk/by-id/scsi-0HC_Volume_<id>`; `df -h /var/backups/fafnir` | G5; sooner if fu's M9 loads first |
| 3 | Grow the data volume to 160 GB | the same for the data volume; `df -h /mnt/fafnir-data` | G5 |
| 4 | Root-disk tripwire ([fafnir#331](https://github.com/rtrimble13/fafnir/issues/331)): above 3 GB free; move dorq's shadow directory to the data volume if not | `df -h /`; the move is the dorq effort's issue | ongoing |
| 5 | Directories on the data volume, owned by the service user, mode 0750. Nothing of the forecast platform's on the root disk (ADR 0043 §7) | `sudo install -d -o fafnir -g fafnir -m 0750 /mnt/fafnir-data/{norn,forecast,forecast-artifacts,norn-state,norn-work,forecast-dq}` | VM-A11 |
| 6 | Install norn with its pinned `arch`: a checkout of its release tag and its virtual environment, owned by `fafnir`, at `/opt/norn` (ADR 0043 §1 as amended 2026-12-18; the paths in this row are the original plan's) | `sudo -u fafnir git clone --branch v<version> <norn repository> /mnt/fafnir-data/norn`; `sudo -u fafnir python3 -m venv /mnt/fafnir-data/norn/.venv`; install norn and its lock file into it as norn's install script says; `/mnt/fafnir-data/norn/.venv/bin/norn --version` | VM-A11 |
| 7 | A read role for norn: `norn_app`, a login member of `fafnir_app`, peer-mapped for the service user, as `[factor] fu_dsn` assumes for `fu_app` (`etc/fafnirrc`). The repository does not record how `fu_app` was made on the host; the operator repeats that | `CREATE ROLE norn_app LOGIN IN ROLE fafnir_app;` and the matching `pg_ident.conf` line | VM-A11 |
| 8 | `[forecast]` settings in the service user's rc file | the keys of [VM-A2](#other-deliverables) and [VM-A12](#settings) | VM-A11 |
| 9 | Restart `fafnir-api` after each fafnir release this project ships | `sudo systemctl restart fafnir-api`; `GET /v1/reads` (with a key) reports the installed version | VM-A3, VM-A9 |

**Exit criteria.** `df -h` shows both volumes at 160 GB with the root disk above
3 GB free; `/mnt/fafnir-data/norn/.venv/bin/norn --version` and `python -c 'import arch;
print(arch.__version__)'` in that environment print the pinned versions;
`psql -U norn_app -c 'SELECT 1 FROM mart.v_forecast_series LIMIT 1'` succeeds and
`SELECT 1 FROM forecast.run` is refused; `GET /v1/reads` reports the installed
version.

---

## VM-A2 — Forecast schema foundations

**Status:** the schema, grants and views built in fafnir 3.27.0 (migration 0059,
A2.1); the contract (version 1) and `fafnir forecast registry sync` in 3.28.0
(A2.2), with the expected derived horizons, VaR and ES in
`doc/schemas/examples/forecast-horizons.example.json`. Migration 0059 was applied
on the host on 2026-12-09 17:28 (A2.3). **Scope.** The `forecast` schema's tables, roles and
grants; the `mart.v_forecast_*` views; the store's layout and configuration; the
manifest and registry JSON schemas (contract version 1); `fafnir forecast
registry sync`. On a development database first. No data. **Decisions:** [ADR 0037](../adr/0037-forecast-platform.md)
(the platform), [ADR 0038](../adr/0038-forecast-storage.md) (storage),
[ADR 0039](../adr/0039-forecast-outputs-load-from-run-artifacts.md) (the artifact contract). **RV-IDs:**
RV4, RV7, RV17. **Depends on:** G1; it runs beside VM-A1 and VM-A3.

### Tables (migration 0059, with a `.down.sql`)

House rules, as migration 0049:

- **Every table has a grain COMMENT** and every column a COMMENT.
- **Model outputs are `double precision`**: estimates, not money. Units are
  decimal (0.012, never 1.2); variances are per session of log returns; returns
  are log total returns unless the column says otherwise.
- **Every result row carries `run_id`** (UUID FK → `forecast.run`).
- **Codes** match `^[a-z][a-z0-9_]{0,62}$`; versions `^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$`.
- **No extension.** One-row-per-key constraints are UNIQUE keys, with `NULLS NOT
  DISTINCT` where a key part is optional (0047, 0049).
- **Purely additive** (RV17): no existing object is altered. `.down.sql` drops
  the views, then the schema with `CASCADE`.
- `level` and `entity_id` name what a row is about: `aggregate` →
  `forecast.aggregate_def.aggregate_id`; `asset_class` →
  `forecast.asset_class_def.asset_class_id`; `factor` (reserved for Phase B) →
  `factor.factor_def.factor_id`. It is not a foreign key, because the table
  depends on the level; the loader's `forecast_entity_known` check and
  `fafnir forecast verify` hold it.

#### The registry

`forecast.model_def` — one row per model version; immutable once it leaves
`draft`. **Grain:** `model_id`.

| Column | Type | Notes |
|---|---|---|
| `model_id` | BIGINT identity PK | |
| `name` | TEXT NOT NULL, CHECK code | `us_vol_v1`, `us_ret_v1`, `us_cma_v1` |
| `version` | TEXT NOT NULL, CHECK version | `1`, `2`; UNIQUE with `name` |
| `model_family` | TEXT NOT NULL, CHECK | `volatility`, `return`, `cma`; `factor_risk` and `factor_return` reserved for Phase B and not built (as 0049 reserves `statistical_pca`) |
| `config` | JSONB NOT NULL | The full configuration: windows, refit cadence, minimum history, cap-and-blend rule, fallback rule, coverage rule, aggregates, asset-class proxies, the CMA's fixed inflation and real-growth assumptions, horizons |
| `config_hash` | TEXT NOT NULL UNIQUE, CHECK `^[0-9a-f]{64}$` | sha256 of the canonical model document (name, family, start date, full configuration, series list in order), by the rule the contract states (ADR 0039 §7). norn computes it in one place, `norn.artifacts.registry.config_hash`; `registry sync` recomputes it (`fafnir.forecast.registry.config_hash`) and refuses a mismatch; both repositories test against the contract's example |
| `start_date` | DATE NOT NULL | The first origin the model produces (2001-01-02 for the v1 models) |
| `status` | TEXT NOT NULL DEFAULT `draft`, CHECK | `draft`, `published`, `production`, `superseded`. Partial unique index `ux_forecast_model_def_one_production (name) WHERE status = 'production'` |
| `created_at` | TIMESTAMPTZ NOT NULL DEFAULT now() | |
| `published_at` | TIMESTAMPTZ | NULL exactly while `draft` (CHECK) |
| `promoted_at` | TIMESTAMPTZ | When it last became `production` |

Trigger `forecast.tg_model_def_frozen`, as `factor.tg_model_def_frozen`: once
the version leaves `draft`, a change to `name`, `version`, `model_family`,
`config`, `config_hash` or `start_date`, a return to `draft`, or a delete is
refused (`restrict_violation`). Status may move forward.

`forecast.series_def` — the series library. **Grain:** `series_id` (`code` is its
name). Adding a series is a row here, never DDL (RV7).

| Column | Type | Notes |
|---|---|---|
| `series_id` | BIGINT identity PK | |
| `code` | TEXT NOT NULL UNIQUE, CHECK code | e.g. `sec_vol_garch_t`, `agg_vol_ewma`, `sec_rv_yz_21`, `sec_ret_capm`, `ac_cma_building_block`, `ac_cov_lw`. Never reused for another definition |
| `name`, `description` | TEXT NOT NULL | |
| `target` | TEXT NOT NULL, CHECK | `variance`, `return`, `quantile` (reserved: VaR and ES are derived from variance series in v1), `cma`, `covariance`, `realized` |
| `level` | TEXT NOT NULL, CHECK | `security`, `aggregate`, `asset_class`, `factor` (`factor` reserved for Phase B) |
| `method` | TEXT NOT NULL, CHECK code | `ewma`, `garch_t`, `gjr_skewt`, `har_rv`, `cc`, `yang_zhang`, `parkinson`, `semidev`, `trailing_return`, `shrunk_mean`, `capm`, `building_block`, `yield_rolldown`, `cash`, `lw`, … (norn's methodology defines each) |
| `unit` | TEXT NOT NULL, CHECK | `log_return` (over the window or horizon), `variance_per_session`, `annual_rate` (CMAs), `monthly_covariance` |
| `horizons` | INTEGER[] NOT NULL | Every horizon served, in sessions, ascending. Empty for `realized` (its window is in the definition). CHECK every element > 0 |
| `stored_horizons` | INTEGER[] NOT NULL DEFAULT '{}' | The subset stored; the rest are derived on read. CHECK `stored_horizons <@ horizons` |
| `cadence` | TEXT NOT NULL, CHECK | `daily`, `month_end` |
| `definition_ref` | TEXT NOT NULL | The norn module path of the implementation |
| `definition_version` | TEXT NOT NULL | The library's current version; what a model was published with is `model_series.definition_version` |
| `inputs` | JSONB NOT NULL | The bulk reads it depends on (`panel_prices`, `panel_bars`, `panel_rates`, …) |
| `min_history_sessions` | INTEGER, CHECK ≥ 0 | 63, 252, 504 … (norn ADR 0004) |
| `benchmark_series_id` | BIGINT FK → `series_def` | The series it must beat out of sample. NULL: it is a benchmark or an estimate. CHECK ≠ `series_id` |
| `fu_model_ref` | TEXT, CHECK `^[a-z][a-z0-9_]{0,62}@[A-Za-z0-9._-]{1,32}$` | Phase B only: the fu model version read (`us_equity_v1@1`), checked by `registry sync` against `mart.v_factor_model`. NULL in Phase A |
| `first_origin` | DATE | First origin with a value; NULL until measured |
| `status` | TEXT NOT NULL DEFAULT `research`, CHECK | `research` (research runs only), `candidate` (in a draft version, under evaluation), `active` (in a published version), `deprecated`, `retired`. Retirement is soft (ADR 0039 §7) |
| `created_at`, `updated_at` | TIMESTAMPTZ NOT NULL | |
| `retired_at` | TIMESTAMPTZ | Set when `status` becomes `retired` |

`forecast.model_series` — a model version's series. **Grain:** `(model_id,
series_id)`. Frozen with its model (trigger `forecast.tg_model_series_frozen`,
as `factor.tg_model_factor_frozen`).

| Column | Type | Notes |
|---|---|---|
| `model_id` | BIGINT FK → `model_def` ON DELETE CASCADE | PK with `series_id` |
| `series_id` | BIGINT FK → `series_def` | |
| `position` | INTEGER NOT NULL, CHECK ≥ 0 | The series' column-group order in the wide Parquet files; UNIQUE with `model_id` |
| `role` | TEXT NOT NULL, CHECK | `benchmark`, `challenger` (norn ADR 0008) |
| `definition_version` | TEXT NOT NULL | The series definition this version was published with |

`forecast.aggregate_def` — aggregates. **Grain:** `aggregate_id`.

| Column | Type | Notes |
|---|---|---|
| `aggregate_id` | BIGINT identity PK | |
| `code` | TEXT NOT NULL UNIQUE, CHECK code | `us_market`, `us_size_1` … `us_size_5`; sectors `us_sic_<code>` when ungated |
| `name` | TEXT NOT NULL | |
| `kind` | TEXT NOT NULL, CHECK | `market`, `size_bucket`, `sector` |
| `universe` | TEXT NOT NULL | `common_stock` (norn ADR 0004 §5) |
| `weighting` | TEXT NOT NULL, CHECK | `cap_prior_close` (a member's weight on s is its cap at the close of s−1) |
| `definition` | JSONB NOT NULL | Breakpoints rule, review cadence; for sectors the SIC `map_version` |
| `definition_version` | TEXT NOT NULL | |
| `first_date` | DATE | First session with a value |
| `status` | TEXT NOT NULL, CHECK | `active`, `gated`, `retired`. Sectors are `gated` until ADR 0028's history is loaded and reviewed |
| `gate` | TEXT NOT NULL DEFAULT '' | What a `gated` aggregate waits on, in words |
| `created_at`, `updated_at` | TIMESTAMPTZ NOT NULL | |

`forecast.asset_class_def` — CMA asset classes. **Grain:** `asset_class_id`.

| Column | Type | Notes |
|---|---|---|
| `asset_class_id` | BIGINT identity PK | |
| `code` | TEXT NOT NULL UNIQUE, CHECK code | `us_equity`, `ust_short`, `ust_intermediate`, `ust_long`, `cash`, `intl_developed`, `emerging`, `ig_credit`, `high_yield`, `tips`, `reits`, `commodities` |
| `name` | TEXT NOT NULL | |
| `construction` | TEXT NOT NULL, CHECK | `aggregate`, `treasury_curve`, `risk_free`, `proxy_security` |
| `proxy_aggregate_id` | BIGINT FK → `aggregate_def` | Set exactly when `construction = 'aggregate'` (CHECK) |
| `proxy_security_id` | BIGINT FK → `core.security` | Set exactly when `construction = 'proxy_security'` (CHECK) |
| `curve_series` | TEXT[] NOT NULL DEFAULT '{}' | FRED codes for `treasury_curve` (`DGS2`, `DGS5`, …) and `risk_free` (`DTB3`) |
| `duration_bucket` | TEXT | `short`, `intermediate`, `long` for Treasuries; NULL otherwise |
| `inception_date` | DATE | The proxy's first usable session |
| `first_origin` | DATE | Inception plus the model's warm-up; no CMA before it |
| `gap_note` | TEXT NOT NULL DEFAULT '' | What is absent and why ("no proxy before 2003-07-xx; absent, never spliced"), printed with every CMA table |
| `status` | TEXT NOT NULL, CHECK | `active`, `retired` |
| `created_at`, `updated_at` | TIMESTAMPTZ NOT NULL | |

The proxy a model version used is in its `config` and hashed with it; these two
tables hold the registry's current definitions, as `factor.factor_def` does.

#### The run record

`forecast.run` — one row per promoted run. **Grain:** `run_id`. Never deleted:
a recomputed run is superseded, and its record and manifest stay.

| Column | Type | Notes |
|---|---|---|
| `run_id` | UUID PK | Generated by norn; the key a load is idempotent on |
| `model_id` | BIGINT FK → `model_def` | NULL: a realized-set run |
| `run_type` | TEXT NOT NULL, CHECK | `daily`, `backfill`, `research` |
| `claimed_provenance` | TEXT NOT NULL, CHECK | `live` or `backfilled`, as the manifest claims it (norn ADR 0006) |
| `provenance` | TEXT NOT NULL, CHECK | As the loader assigned it: `live`, `backfilled`, or `mixed` for a nightly run that caught up an origin whose next open had passed. Per origin it is `live` exactly when `run_type = 'daily'` and `loaded_at` precedes 09:30 ET of the session after the origin (ADR 0040 §3); a failed `live` claim is stored as `backfilled` and never upgraded |
| `date_from`, `date_to` | DATE NOT NULL | First and last origin, inclusive; CHECK `date_from <= date_to` |
| `norn_version`, `norn_git_sha` | TEXT NOT NULL | |
| `arch_version` | TEXT NOT NULL | The pinned `arch` the fits used |
| `config_hash` | TEXT, CHECK hex64 | Equals the model's; NULL exactly when `model_id` is (CHECK) |
| `inputs` | JSONB NOT NULL | The lineage block of every bulk read (ADR 0025's shape), and the `duk factor specific` reads that supplied delisting returns |
| `manifest` | JSONB NOT NULL | `manifest.json` as loaded |
| `artifact_sha256` | TEXT NOT NULL, CHECK hex64 | Of the manifest file |
| `row_counts` | JSONB NOT NULL DEFAULT '{}' | Rows loaded per output; refusals, fallbacks and pending counts by reason |
| `status` | TEXT NOT NULL DEFAULT `promoted`, CHECK | `promoted`, `superseded` |
| `host` | TEXT | |
| `started_at`, `finished_at` | TIMESTAMPTZ NOT NULL | norn's run; CHECK `started_at <= finished_at` |
| `loaded_at` | TIMESTAMPTZ NOT NULL DEFAULT now() | |
| `superseded_at` | TIMESTAMPTZ | Set exactly when `status = 'superseded'` (CHECK) |
| `ingestion_run_id` | BIGINT FK → `ops.ingestion_run` | The load that promoted it |

Indexes: `(model_id, date_from, date_to)`; `(provenance, model_id)`.

`forecast.designated_run` — which run a reader gets. **Grain:** `(model_id,
origin_date)`, UNIQUE NULLS NOT DISTINCT (`model_id` NULL: the realized set). A
run computes every series of its version, so this is ADR 0040 §4's rule per
series.

| Column | Type | Notes |
|---|---|---|
| `model_id` | BIGINT FK → `model_def` | NULL: the realized set |
| `origin_date` | DATE NOT NULL | |
| `run_id` | UUID NOT NULL FK → `run` | |
| `provenance` | TEXT NOT NULL, CHECK | `live` or `backfilled`: the designated run's provenance for this origin. Authoritative for readers |
| `designated_at` | TIMESTAMPTZ NOT NULL DEFAULT now() | |
| `replaced_run_id` | UUID FK → `run` | The run this one displaced, if any |
| `reason` | TEXT NOT NULL, CHECK | `first`, `later_live` (a re-run on the same night, both in time), `later_backfill` (a later backfill over a backfilled origin), `live_over_backfill` |

The rule (ADR 0040 §4): a live row, once the next open has passed, is never
displaced, not even by a corrected backfill (a reader who wants the correction
reads `--provenance backfilled` or `--run`); between runs of the same provenance
the later promotion wins; `research` runs are never designated; a run left
designated for no origin becomes `superseded`. One row per session, not a range:
a range constraint needs `btree_gist` (0049's header).

`forecast.partition` — the register of Parquet files in the forecast store.
**Grain:** `partition_id` (`path` unique).

| Column | Type | Notes |
|---|---|---|
| `partition_id` | BIGINT identity PK | |
| `run_id` | UUID NOT NULL FK → `run` | |
| `dataset` | TEXT NOT NULL, CHECK | `security_state`, `security_monthend`, `security_param`, `security_target`, `security_realized` |
| `model_id` | BIGINT FK → `model_def` | NULL exactly for `security_realized` and `security_target` (CHECK) |
| `year` | INTEGER NOT NULL, CHECK 1900–2200 | Calendar year of the file's origins |
| `path` | TEXT NOT NULL UNIQUE, CHECK relative, no `..` | Relative to `[forecast] store_dir` |
| `sha256` | TEXT NOT NULL, CHECK hex64 | |
| `row_count` | BIGINT NOT NULL, CHECK ≥ 0 | |
| `date_from`, `date_to` | DATE NOT NULL | Origins in the file, inclusive |
| `columns` | JSONB NOT NULL | Name, type and encoding of each column, in order |
| `is_current` | BOOLEAN NOT NULL DEFAULT true | A designated dataset: true while `designated_run` names the run for an origin in the file. `security_target`: true until a later full realized-set run covers the file's whole origin range (a pending-only rescoring run never retires a file) |
| `removed_at` | TIMESTAMPTZ | When retention or `purge` removed the file from the store. The row stays; the backup mirror follows it ([VM-A7](#the-backup-mirror)). CHECK `removed_at IS NULL OR NOT is_current` |

Index: `(dataset, model_id, year) WHERE is_current`.

#### The small results

`forecast.param` — fitted parameters for the non-security levels (a security's
are in the `security_param` dataset). **Grain:** `param_id`; natural key
`(model_id, series_id, level, entity_id, refit_date)` UNIQUE.

| Column | Type | Notes |
|---|---|---|
| `param_id` | BIGINT identity PK | |
| `model_id` | BIGINT NOT NULL FK | |
| `series_id` | BIGINT NOT NULL FK | |
| `level` | TEXT NOT NULL, CHECK | `aggregate`, `asset_class`, `factor` |
| `entity_id` | BIGINT NOT NULL | |
| `refit_date` | DATE NOT NULL | The origin of the refit (a month-end) |
| `training_start`, `training_end` | DATE NOT NULL | The fit window; at most 2,520 sessions, at least 504 (norn ADR 0005) |
| `n_obs` | INTEGER NOT NULL, CHECK > 0 | |
| `params` | JSONB NOT NULL | Named parameters, float64: `mu`, `omega`, `alpha`, `gamma`, `beta`, `nu`, `skew_lambda`, `kappa` (the exact E[z²·1{z<0}] of the fitted skew-t; 0.5 for a symmetric law), `har_b0`, `har_bd`, `har_bw`, `har_bm`, `ewma_lambda`, `unconditional_var`, `long_run_var_shrunk` (the blend's state), and the standardized distribution's constants `z_q95`, `z_q99`, `z_es95`, `z_es99` that VaR and ES are derived from (ADR 0038 §3) |
| `loglik` | DOUBLE PRECISION | Under arch's definition (norn ADR 0002) |
| `converged` | BOOLEAN NOT NULL | |
| `fallback_reason` | TEXT | NULL: the fit is used. Else why the fallback rule applied (`not_converged`, `nonstationary`, `short_history`, …) |
| `run_id` | UUID NOT NULL FK | |

`forecast.aggregate_state` — daily state for aggregates and asset classes.
**Grain:** `(model_id, series_id, level, entity_id, origin_date)` PK.

| Column | Type | Notes |
|---|---|---|
| `model_id`, `series_id` | BIGINT NOT NULL FK | |
| `level` | TEXT NOT NULL, CHECK | `aggregate`, `asset_class` |
| `entity_id` | BIGINT NOT NULL | |
| `origin_date` | DATE NOT NULL | |
| `var_h1` | DOUBLE PRECISION NOT NULL, CHECK > 0 | Next-session variance of the log return |
| `param_id` | BIGINT FK → `param` | The refit in force; NULL for a parameter-free method (EWMA's λ is in the config) |
| `input_dq` | BOOLEAN NOT NULL DEFAULT false | An error-level input flag was open at the origin on a bar in the fit window (ADR 0042); the row is kept, never dropped |
| `flags` | INTEGER NOT NULL DEFAULT 0 | Bitmask, bits defined in the manifest schema: 0 fallback in force, 1 short history, 2 a member pending (aggregates), … |
| `run_id` | UUID NOT NULL FK | |
| `provenance` | TEXT NOT NULL, CHECK | The run's, held equal by the loader |

The table holds the **designated** run's rows only: the loader writes a run's
rows for the origins it is designated for, and a later designated run replaces
them. The same holds for `aggregate_forecast`, `cma` and
`asset_class_covariance`.

`forecast.aggregate_forecast` — stored horizons for aggregates and asset classes,
month-end. **Grain:** `(model_id, series_id, level, entity_id, origin_date,
horizon_sessions)` PK.

| Column | Type | Notes |
|---|---|---|
| key columns | as `aggregate_state`, plus `horizon_sessions` INTEGER NOT NULL CHECK > 0 | 63 … 2,520 |
| `variance` | DOUBLE PRECISION NOT NULL, CHECK > 0 | Cumulative over the horizon, per Conventions |
| `long_run_variance` | DOUBLE PRECISION | The blend's target, per session |
| `blend_weight` | DOUBLE PRECISION, CHECK 0–1 | Weight on the long-run variance at this horizon |
| `input_dq`, `flags`, `run_id`, `provenance` | | as `aggregate_state` |

`forecast.cma` — capital market assumptions. **Grain:** `(model_id, series_id,
asset_class_id, origin_date, horizon_sessions, statistic)` PK (migration 0068: US
equity's full and ex-valuation totals are two series; norn methodology §8.6).

| Column | Type | Notes |
|---|---|---|
| `model_id` | BIGINT NOT NULL FK | `us_cma_v1` |
| `series_id` | BIGINT NOT NULL FK | The method (`ac_cma_building_block`, `ac_cma_building_block_exval`, `ac_cma_yield_rolldown`, `ac_cma_cash`) |
| `asset_class_id` | BIGINT NOT NULL FK → `asset_class_def` | |
| `origin_date` | DATE NOT NULL | A month-end |
| `horizon_sessions` | INTEGER NOT NULL, CHECK IN (756, 1260, 2520) | 3, 5, 10 years |
| `statistic` | TEXT NOT NULL, CHECK | `exp_return_geo`, `exp_return_arith`, `volatility`; the outcome quantiles `outcome_p05`, `outcome_p25`, `outcome_p75`, `outcome_p95`; equity's assumption band `assumption_low`, `assumption_high` (two kinds of band, never merged) |
| `value` | DOUBLE PRECISION NOT NULL | Annual decimal; `exp_return_geo` lies between `outcome_p25` and `outcome_p75`, and within the assumption band |
| `assumptions` | JSONB NOT NULL | The building blocks and every stated assumption: `inflation` and `real_growth` (fixed, from the config, until Phase C), yield, roll-down, valuation term, band coverage; `source: "assumption"` on each non-data input |
| `run_id`, `provenance` | | |

`forecast.cma_implied` — the reverse-optimization cross-check (norn methodology §8.8;
migration 0068). **Grain:** `(model_id, series_id, asset_class_id, origin_date)` PK;
one row per class the reference weights name, month-end. Beside the CMAs, never in
their place.

| Column | Type | Notes |
|---|---|---|
| `model_id`, `series_id` | BIGINT NOT NULL FK | `us_cma_v1`; `ac_ro_implied` |
| `asset_class_id` | BIGINT NOT NULL FK → `asset_class_def` | |
| `origin_date` | DATE NOT NULL | A month-end |
| `reference_weight` | DOUBLE PRECISION NOT NULL, CHECK 0–1 | The stated weight (`ro_reference_weights`) |
| `in_matrix` | BOOLEAN NOT NULL | Whether the origin's covariance holds the class |
| `weight` | DOUBLE PRECISION, CHECK 0–1 | The stated weights of the classes held, renormalized; NULL when not held |
| `implied_excess` | DOUBLE PRECISION, finite | Π = δ Σ̂_LW w, annual arithmetic excess over cash; NULL when not held |
| `delta` | DOUBLE PRECISION NOT NULL, CHECK > 0 | `ro_delta` |
| `run_id`, `provenance` | | |

`forecast.asset_class_covariance` — **Grain:** `(model_id, series_id,
origin_date)` PK; one row per method and month-end.

| Column | Type | Notes |
|---|---|---|
| `model_id`, `series_id` | BIGINT NOT NULL FK | `series_id` names the method: `ac_cov_ewma`, or `ac_cov_lw` (its benchmark) |
| `method` | TEXT NOT NULL, CHECK | `lw`, `ewma`; held equal to the series' method |
| `origin_date` | DATE NOT NULL | |
| `n_classes` | INTEGER NOT NULL, CHECK ≥ 1 | |
| `classes` | BIGINT[] NOT NULL | `asset_class_id`s in matrix order: only the classes present at the origin; CHECK cardinality = `n_classes` |
| `packed_upper` | DOUBLE PRECISION[] NOT NULL | Upper triangle, row-major; CHECK cardinality = n(n+1)/2. Covariance of monthly log total returns; a reader annualizes by ×12 |
| `n_months` | INTEGER NOT NULL, CHECK > 0 | The common window |
| `shrinkage` | DOUBLE PRECISION | LW's intensity; NULL for EWMA |
| `psd_min_eig` | DOUBLE PRECISION NOT NULL | The smallest eigenvalue. A matrix that is not positive semi-definite is refused by norn and never arrives; the loader re-checks (`forecast_covariance_psd`) |
| `run_id`, `provenance` | | |

#### Scoring

`forecast.aggregate_target` — realized targets of aggregates and asset classes,
written at maturity. Model-independent. **Grain:** `(level, entity_id,
origin_date, horizon_sessions)` PK. A later run's row replaces an earlier one.

| Column | Type | Notes |
|---|---|---|
| `level`, `entity_id` | TEXT CHECK (`aggregate`, `asset_class`), BIGINT | |
| `origin_date`, `horizon_sessions` | DATE, INTEGER | |
| `matured_on` | DATE NOT NULL | Session t+h |
| `realized_log_return` | DOUBLE PRECISION | Over t+1 … t+h; NULL while pending |
| `realized_variance` | DOUBLE PRECISION | Sum of squared daily log returns; NULL while pending |
| `pending` | BOOLEAN NOT NULL | CHECK pending = (`realized_log_return` IS NULL) |
| `pending_reason` | TEXT | `member_pending` (an aggregate with a pending member), `delisting_return_not_loaded` |
| `n_members`, `n_members_pending` | INTEGER | Aggregates only |
| `run_id` | UUID NOT NULL FK | |

`forecast.pending_target` — the register of pending security targets, so that SQL,
`fafnir forecast status` and the nightly plan see them without opening Parquet.
**Grain:** `(security_id, origin_date, horizon_sessions)` PK.

| Column | Type | Notes |
|---|---|---|
| `security_id` | BIGINT NOT NULL FK → `core.security` | |
| `origin_date`, `horizon_sessions` | DATE, INTEGER | |
| `delisting_date` | DATE NOT NULL | The last bar inside the window |
| `reason` | TEXT NOT NULL, CHECK | `delisting_return_not_loaded` |
| `run_id` | UUID NOT NULL FK | The run that wrote it pending |
| `resolved_run_id` | UUID FK | The rescoring run that scored it |
| `resolved_at` | TIMESTAMPTZ | Set exactly with `resolved_run_id` (CHECK) |

`forecast.accuracy` — accuracy aggregates. **Grain:** `accuracy_id`; natural key
`(model_id, series_id, horizon_sessions, level, entity_id, slice, origin_month,
measure, provenance)` UNIQUE NULLS NOT DISTINCT. Current values: a recomputation
replaces the row.

| Column | Type | Notes |
|---|---|---|
| `accuracy_id` | BIGINT identity PK | |
| `model_id`, `series_id` | BIGINT NOT NULL FK | |
| `horizon_sessions` | INTEGER NOT NULL | |
| `level` | TEXT NOT NULL, CHECK | `security`, `aggregate`, `asset_class`, `factor` |
| `entity_id` | BIGINT | NULL: pooled over the level |
| `slice` | TEXT NOT NULL DEFAULT `all`, CHECK code | `all`, `input_clean`, `input_flagged`, `common`, `etf`, `fund`, `size_1` … `size_5` |
| `origin_month` | DATE NOT NULL, CHECK first of month | The month of the origins scored |
| `measure` | TEXT NOT NULL, CHECK code | `qlike`, `mse_var`, `mz_alpha`, `mz_beta`, `mz_r2`, `var_hit_rate`, `kupiec_p`, `christoffersen_p`, `oos_r2`, `rank_ic`, `dm_stat_vs_benchmark`, `dm_p_vs_benchmark`, … (norn ADR 0007's catalog) |
| `provenance` | TEXT NOT NULL, CHECK | `live`, `backfilled`, `any` |
| `value` | DOUBLE PRECISION | NULL where undefined for the slice (never NaN) |
| `n` | INTEGER NOT NULL | Forecast–target pairs scored |
| `n_pending` | INTEGER NOT NULL | Targets pending in the month: stated in every accuracy report |
| `n_refused` | INTEGER NOT NULL | Uncovered securities refused (memo Q11b) |
| `n_flagged_input` | INTEGER NOT NULL | Pairs whose forecast carried `input_dq` |
| `complete_through` | DATE NOT NULL | The last maturity date the value includes; the as-of rule reads it |
| `run_id` | UUID NOT NULL FK | |
| `computed_at` | TIMESTAMPTZ NOT NULL | |

`forecast.diagnostic` — as `factor.diagnostic`. **Grain:** `diagnostic_id`;
natural key `(run_id, model_id, series_id, origin_date, scope, name, level,
entity_id)` UNIQUE NULLS NOT DISTINCT. Kept per run.

| Column | Type | Notes |
|---|---|---|
| `diagnostic_id` | BIGINT identity PK | |
| `run_id` | UUID NOT NULL FK | |
| `model_id`, `series_id` | BIGINT FK | NULL where the statistic has none |
| `origin_date` | DATE | NULL: a whole-run statistic |
| `scope` | TEXT NOT NULL, CHECK | `fit` (model fit), `evaluation` (forecast evaluation), `output` (properties of the outputs: refusal counts, the reverse-optimization cross-check) |
| `name` | TEXT NOT NULL, CHECK code | `ljung_box_sq_p`, `sign_bias_p`, `nonconverged_share`, `fallback_share`, `reverse_opt_gap`, … |
| `level`, `entity_id` | TEXT CHECK, BIGINT | NULL: model-wide |
| `value`, `threshold` | DOUBLE PRECISION | `threshold` from norn's diagnostics configuration, outside the model hash |
| `breached` | BOOLEAN NOT NULL DEFAULT false | What the morning report reads |

dorq's findings on forecast series are **not** a table here. By ADR 0042 §5 they
are queue rows in `ops.data_quality_flag` named `forecast_dorq_<check>` (never
`dorq_<check>`, so no selector of the efficacy study or the labels draws them),
with dorq's output files under `/mnt/fafnir-data/forecast-dq/`. That namespace
needs no table in migration 0059.

#### Mart views

Definer rights, never `security_invoker` (ADR 0009; 0049's header says why).

| View | Over | Leaves out |
|---|---|---|
| `mart.v_forecast_model` | `model_def` × `model_series` × `series_def`, one row per version and series | nothing: **`config` is in it**, because `duk` needs the cap-and-blend constants to derive horizons (the lesson of 0055) |
| `mart.v_forecast_series` | `series_def`, with the benchmark's code | |
| `mart.v_forecast_aggregate_def`, `mart.v_forecast_asset_class_def` | the two tables, with the proxy's symbol | |
| `mart.v_forecast_run` | `run` with model name and version | `manifest`, `inputs`, `host` (the operations tier's) |
| `mart.v_forecast_designated_run` | `designated_run` | |
| `mart.v_forecast_partition` | `partition` where `is_current AND removed_at IS NULL` | |
| `mart.v_forecast_param` | `param`, codes joined | |
| `mart.v_forecast_aggregate_state`, `mart.v_forecast_aggregate_forecast` | with model, series and entity codes | |
| `mart.v_forecast_cma` | `cma` with class code and `gap_note` | |
| `mart.v_forecast_cma_implied` | `cma_implied` with class code (migration 0068) | |
| `mart.v_forecast_asset_class_covariance` | with `classes` also as codes (`class_codes TEXT[]`) | |
| `mart.v_forecast_aggregate_target`, `mart.v_forecast_pending_target` | | |
| `mart.v_forecast_accuracy`, `mart.v_forecast_diagnostic` | codes joined | |

#### Privileges

As 0049. 0001's default privileges are per schema, so `forecast` starts with
none:

| Role | Grant |
|---|---|
| `fafnir_ingest` | USAGE; SELECT, INSERT, UPDATE, DELETE on the tables; USAGE, SELECT on sequences. No CREATE: the loader stages in temporary tables |
| `fafnir_ops` | USAGE; SELECT on the tables |
| `fafnir_read`, `fafnir_app` | nothing in `forecast`; SELECT on every `mart.v_forecast_*` view. norn reads as `norn_app`, a `fafnir_app` member |
| `PUBLIC` | EXECUTE revoked on the trigger functions |

### The store

`[forecast] store_dir` (`/mnt/fafnir-data/forecast`) holds the security-level
datasets as Parquet, one file per run, dataset and calendar year, registered in
`forecast.partition` and read only through that register (ADR 0038):

```
<store_dir>/security_realized/year=YYYY/<run_id>.parquet
<store_dir>/security_target/year=YYYY/<run_id>.parquet
<store_dir>/security_state/model=<model_id>/year=YYYY/<run_id>.parquet
<store_dir>/security_monthend/model=<model_id>/year=YYYY/<run_id>.parquet
<store_dir>/security_param/model=<model_id>/year=YYYY/<run_id>.parquet
<store_dir>/.staging/<run_id>/...        a load in progress; never read
```

In norn's artifact a model-dependent dataset sits under `model=<name>.<version>/`
(norn ADR 0006 §4, as fu's token is); the loader resolves the model version from
the manifest and stores the file under `model=<model_id>/`, fafnir's own id.
A series is named by its code in every file, never by `series_id`: the state's
column groups (`<code>__…`), `series_code` in `security_monthend` and
`security_param`, and the small tables' `series_code`, `entity_code` and
`asset_class_code` (norn ADR 0006, amendment of 2026-12-10; the owner's decision of
the same day). norn does not know fafnir's ids. The loader resolves a code within the
manifest's model version (VM-A7), and `duk` reads a file through that mapping (VM-A9).

Every file: zstd level 3; **dictionary encoding off and `BYTE_STREAM_SPLIT` on
float columns** (S4: dictionary encoding cost about 40% on floats); sorted by
`security_id`, then `origin_date`. Panel values are float32; state and
parameters float64 (memo Q5). The loader refuses a file that departs from this.

| Dataset | Columns | Notes |
|---|---|---|
| `security_realized` (realized set; daily) | `security_id` int64, `origin_date` date32; one float32 column per realized series named by its `code`; `flags` int32; `run_id` string | Trailing returns as log total returns; volatility estimates as per-session variance. A refused value (`no_range` for a NAV bar, short history) is null and counted in the manifest |
| `security_target` (realized set; long) | `security_id`, `origin_date`, `horizon_sessions` int32, `matured_on` date32, `realized_log_return` float32, `realized_variance` float32, `pending` bool, `pending_reason` string (`delisting_return_not_loaded`, `member_pending`), `delisting_return_source` string (`fu_imputed`, `fund_liquidation_zero`, null), `run_id` | Daily origins for 1, 5, 21; month-end for 63, 126, 252. Refused rows are not written; they are counted. A rescoring run's row replaces the pending one (the reader keeps the latest-loaded run per key) |
| `security_state` (per model; daily) | `security_id`, `origin_date`; per series in `position` order: `<code>__var_h1` float64 (the next-session variance), `<code>__var_h5` and `<code>__var_h21` float32 (HAR's own horizons, HAR series only), `<code>__refit` date32, `<code>__fallback` bool, `<code>__fallback_reason` string, `<code>__flags` int32; `input_dq` bool; `run_id` | The state every derived horizon, VaR and ES comes from. Precision per ADR 0038 §3 |
| `security_monthend` (per model; long) | `security_id`, `origin_date`, `series_code` string, `horizon_sessions` int32, `variance` float32, `exp_log_return` float32, `pred_sd` float32, `beta` float32, `rf_component` float32, `erp` float32, `flags` int32, `input_dq` bool, `run_id` | Stored month-end horizons: HAR above 21, the security-return benchmarks with their predictive standard deviation and CAPM components |
| `security_param` (per model; long) | `security_id`, `series_code` string, `refit_date` date32, `horizon_sessions` int32 (HAR's regression horizon; null for the GARCH families), `training_start`, `training_end`, `n_obs` int32, the float64 parameters named as in `forecast.param.params`, `loglik` float64, `converged` bool (null for HAR, which has no optimizer), `fallback_reason` string, `run_id` | One row per security, series, refit and (HAR) horizon, accepted or not: a refused refit has null parameters and its code in `fallback_reason` |

### Other deliverables

- **Configuration**, `[forecast]` in `etc/fafnirrc`, documented there:
  `store_dir = "/mnt/fafnir-data/forecast"`,
  `artifact_dir = "/mnt/fafnir-data/forecast-artifacts"`,
  `norn_state_dir = "/mnt/fafnir-data/norn-state"`,
  `norn_work_dir = "/mnt/fafnir-data/norn-work"` (also norn's `TMPDIR`), `artifact_retention_days = 30`.
  The nightly keys are VM-A12's. Nothing of the forecast platform's is on the
  root disk (memo Q5).
- **The contract**, `doc/schemas/forecast-manifest.schema.json` (`contract_version`
  1) and `doc/schemas/forecast-registry.schema.json` (`registry_version` 1), with
  examples under `doc/schemas/examples/`; the examples carry the expected derived
  horizons, VaR and ES both repositories test against (ADR 0044 §4). norn vendors them byte for byte, as fu
  vendors the factor schemas. The manifest names: `run_id`, `contract_version`,
  `model` (name, version, `config_hash`; null for the realized set), `run_type`,
  `provenance`, `origins` (`date_from`, `date_to`, the list of origins), `norn`
  (version, git sha), `arch_version`, `host`, `started_at`, `finished_at`,
  `inputs` (lineage blocks), `outputs` (path, dataset, sha256, rows, year,
  origin range, columns with their Parquet encoding), `counts` (universe, refused,
  fallback and pending by reason), `flag_bits` (the meaning of each `flags` bit),
  `limitations` (the known limitations that apply).
- **`fafnir forecast registry sync <file> [--dry-run] [--json]`**, from `norn
  registry export`: writes `series_def`, `model_def`, `model_series`,
  `aggregate_def` and `asset_class_def`; refuses a change to a published version;
  refuses a status that moves backward; refuses a `fu_model_ref` that
  `mart.v_factor_model` does not hold; refuses to retire a series that a
  production version names. Publishing a version is an operator act.
- The module skeleton: `src/fafnir/forecast/` (`registry.py` now; `artifact.py`,
  `store.py`, `checks.py`, `nightly.py` at VM-A7 and VM-A12). It imports from the
  factor package only `fafnir.factor.artifact.sha256_file` and the JSON Schema
  validation helper, both stable (RV14). `canonical_json` is copied, not imported,
  so a change to the factor rule cannot move a forecast hash.

### Tests

Migration up and down on a fresh database and on one at the migration before it; least privilege
(`test_migrations_least_privilege.py`: `fafnir_read` and `fafnir_app` reach the
views and nothing in `forecast`; `fafnir_ops` reads and cannot write); the freeze
triggers (each frozen column, the delete, the return to draft, a `model_series`
change); one production version per name; `stored_horizons <@ horizons`; the
`designated_run` key with `model_id` NULL; the partition path and model CHECKs;
`registry sync` on the example registry, idempotent, and its four refusals; the
example manifest and registry valid against their schemas; `config_hash` on a
fixed document equals a committed value (the cross-repository test's anchor).

### Exit criteria

- Migration 0059 applies and rolls back on a development database; CI's migration
  tests pass; no existing object changed (RV17).
- The data dictionary documents every table, column and view; the docs gate
  passes.
- norn's VM-A1 scaffold validates the example manifest against its vendored copy.
- Applied in production by the operator after a logical dump (issue
  [A2.3](#vm-a2-issues)).

---

## VM-A3 — panel_bars

**Status:** built in fafnir 3.23.0 (migration 0056, A3.1). The host's migration
was applied on 2026-12-09 17:28. On the host a year reads in 56.64 s, inside the 60 s
budget (A3.2, #360, 2026-12-22). Measured locally on the factor platform's synthetic year (4
cores; 5,300 securities, 1.34M bars a year in a 2.66M-bar table, 148k factor rows):
one year of `panel_bars` for every security in 15–16 s, beside `panel_prices`'
39–42 s on the same data. **Scope.** A bulk point-in-time read of adjusted OHLC
with a lineage block, beside the existing panel reads, for the range-based
estimators and HAR. **Decision:** [ADR 0041](../adr/0041-panel-bars-bulk-ohlc-read.md).
**RV-IDs:** RV2, RV5. **Depends on:** G1. Nothing existing changes:
`panel_prices` and `mart.fn_total_return_panel` are untouched.

### Deliverables

| Piece | What |
|---|---|
| Migration 0056 (the next free number when the pull request opened) | `mart.fn_bars_panel(start_date date, end_date date, security_ids bigint[] DEFAULT NULL)`, on `mart.fn_total_return_panel`'s shape: the range's bars from `mart.v_daily_price_lineage`, the factor read per row through `mart.v_daily_price_adjusted` (no new dependent of `core.adjustment_factor`), a window `lag` for the previous bar, `ref.trading_calendar` for `sessions_spanned`. `LANGUAGE sql STABLE PARALLEL SAFE`, never `SECURITY DEFINER`; `EXECUTE` revoked from `PUBLIC` and granted to `fafnir_read`, `fafnir_app`, `fafnir_ops`, as 0053 does |
| `duk.datasource.panels.panel_bars(*, dsn, start_date, end_date, security_ids=None)` | A `Panel` (Arrow table and lineage), read a calendar year a call through a server-side cursor; float64 |
| `duk panel bars -s … -e … -o DIR [--json]` | Parquet and `lineage.json`, as the other panels (`bars` joins `PANELS`) |
| Served read | `@_served(guard=…)`: over the HTTP API refused above `API_PANEL_ROWS` (250,000), estimated as `panel_prices`' guard does, with a message to use a DSN. Not an MCP tool, like the other panel reads |

Columns (ADR 0041 §2): `security_id`, `trade_date`; `open_adj`, `high_adj`,
`low_adj`, `close_adj` (raw × the bar's cumulative price factor, the factor
`mart.v_daily_price_adjusted` applies, so `close_adj` equals `panel_prices`' on
every bar); `close_raw`, `price_factor`; `volume` (raw shares); `prev_trade_date`
and `prev_close_adj` (the previous bar within 400 days, `panel_prices`' rule; what
Yang–Zhang's overnight term needs); `sessions_spanned`; `ohlc_degenerate` (raw open,
high, low and close all equal). The flag is not a refusal: norn refuses
range-based estimators for a fund whose bars have no range (norn ADR 0004 §3).
The lineage block, built by `duk.datasource.db._lineage`, names the relations,
the bars' highest `ingestion_run_id` and latest load with their count, and the
state of `core.adjustment_factor` and `core.corporate_action` from
`mart.v_panel_input_state`.

### Tests

The adjusted OHLC across a split and a cash dividend equals the hand-computed
figure; `close_adj`, `prev_trade_date` and `sessions_spanned` equal `panel_prices`'
on every row of the seeded fixture; a NAV bar has `ohlc_degenerate` true; the
lineage names the relations and the highest ingestion run actually present;
the same read over a DSN and over the API returns the same table; a request over
the row limit is refused over the API. A timing run (not in CI):
`scripts/time_panel_reads.py`, extended to time `panel_bars` beside `panel_prices`.

### Exit criteria

- On the host, one year of `panel_bars` for every security returns in under 60
  seconds (the `panel_prices` budget); a miss is reported with its cause before
  VM-A4 depends on it.
- `duk.md` documents the read with a runnable example; the data dictionary
  documents `mart.fn_bars_panel`.
- Released, migrated in production after a dump, and the API restarted (issue
  [A3.2](#vm-a3-issues)).

### As built: lineage blocks for the calendar, the curve and fu's specific returns (A3.4)

[#396](https://github.com/rtrimble13/fafnir/issues/396), fafnir 3.41.0, no
migration. Three of norn's Phase A reads returned no block a forecast manifest's
`lineage_block` validates, so norn recorded the calendar's call itself and refused
the curve (its VM-A5 Treasury classes). Now:

- `panels.panel_calendar` (`duk panel calendar`) and `panels.panel_treasury_rates`
  (`duk panel treasury-rates`, with `as_of`) serve the rows of `calendar_days` and
  `treasury_rates` with a block; those two reads keep their shape. The calendar has
  no ingestion run, so its source states the venue's counts, span and a SHA-256 of
  its rows; the curve's sources are the observations' state, as `panel_rates`
  reports it.
- `factor_specific`'s provenance block gains `relations` and `sources` (one per fu
  run: its load, version, configuration hash and the store files with their
  SHA-256), and `fu_run_id` when the rows came from one run; `delisted_only` keeps
  the imputed delisting returns. How a fu read is recorded is in
  [duk.md](../duk.md#factor--the-factor-api).
- Each block is validated against `forecast-manifest.schema.json`'s
  `lineage_block` in `test/duk/test_db_lineage_blocks_integration.py`.

norn's side (its `DukSource.calendar`, `treasury_curve` and `delisting_returns`
moved onto these reads) is a norn change.

### As built: `panel_dq_flags`, the bulk read of DQ flags on bars (A3.3)

[#395](https://github.com/rtrimble13/fafnir/issues/395), fafnir 3.46.0, migration
0066. The read norn's input rule needs (ADR 0042 §1; norn ADR 0006 decision 2), in
the shape norn's `CONTRACT["dq_flags"]` proposed:
`panels.panel_dq_flags(start_date, end_date, security_ids=None,
min_severity="error")` and `duk panel dq-flags`, one row per flag on a bar in the
range, **open or since resolved** (`flag_id`, `security_id`, `trade_date`,
`check_name`, `severity`, `detected_at`, `resolved_at`), so a reader at `t` takes
`detected_at <= t` and (`resolved_at` NULL or `> t`) itself
([duk.md](../duk.md#dq-flags--data-quality-flags-on-bars)). Where it settles what the
issue left open:

- **On a bar** is `table_name = 'core.daily_price'`, a security, and a key naming a
  date (`trade_date`, else `date`): `gap`, `outlier`, `price_*`, `dorq_*`. `stale`,
  `sparse_coverage`, the vendor checks and cohort rows are not.
- **The seam** is a new definer-rights view, `mart.v_dq_flag_bar`, the first mart
  relation with resolved flags: its columns, not a WHERE clause, keep `detail`,
  `record_key` and the closure notes off it, and a privilege test holds the list.
  `mart.fn_dq_flags_panel` reads it and is granted like `fn_bars_panel`.
- **An index** on the key's date (`ix_dq_flag_bar`, through `ops.dq_flag_bar_date`,
  which never raises, so no key can abort a flag's insert): two years of a synthetic
  1.5 M-flag queue read in 36 ms.
- **The lineage source** is the answer's own: rows, the highest `flag_id`, and the
  latest detection or resolution among them.

Migration 0066 builds the index inside its transaction, holding writes to the queue
for the seconds it takes: apply it outside the nightly, with a dump first, as A3.2
does for 0056. norn's `DukSource.dq_flags` moving onto it is norn's A4-1 (rtrimble13/norn#5).

---

## VM-A7 — Loader and store

**Status:** A7.1 built in fafnir 3.43.0 (#361; [as built](#as-built-a71)); A7.2
built in 3.45.0 (#362, merged as 3.44.0, which #430 had released; [as built](#as-built-a72)); the CMA run's small tables load from 3.70.0 ([as built](#as-built-the-small-tables)), and `param` and `aggregate_state` wait on a volatility run that walks the aggregates. **Scope.** `fafnir forecast load|runs|verify|promote|
purge`; the store's management; the partition register; designation; the
structural checks; retention; the backup mirror. **Decisions:**
[ADR 0038](../adr/0038-forecast-storage.md) (storage, retention, backup),
[ADR 0039](../adr/0039-forecast-outputs-load-from-run-artifacts.md) (the load),
[ADR 0040](../adr/0040-forecast-point-in-time-rules.md) (designation and
provenance). **RV-IDs:** RV3, RV4, RV15, RV17. **Depends on:** VM-A2; a fixture
artifact from norn's VM-A6.

### Deliverables

- `src/fafnir/ingest/forecasts.py` and `src/fafnir/forecast/{artifact,store,
  checks}.py`, on `fafnir.factor`'s pattern and copying it (no refactor of the
  factor loader), in ADR 0039 §3's steps: **validate** (manifest schema,
  `contract_version` 1, every file present with its sha256, rows, columns,
  encoding and origins, and no unlisted file; the model version and every series
  registered with the same hash; `published` or `production`, or `draft` only for
  a `research` run; origins are sessions; every `(level, entity_id)` known) →
  **stage** (small outputs `COPY`ed to temporary tables; files copied to
  `.staging/<run_id>/` and verified) → **check** (the structural checks below) →
  **promote** (one transaction under an advisory lock: the `run` row with the
  provenance the loader assigns from its own promotion time, the designation, the
  small tables' rows for designated origins, `partition` rows, `pending_target`,
  accuracy replacements, diagnostics; recorded in `ops.ingestion_run`) → **rename**
  into place, recoverable by `verify --repair` (ADR 0024 §3's method).
- CLI:

  | Command | Who | What |
  |---|---|---|
  | `fafnir forecast load <artifact-dir> [--dry-run] [--json]` | agent (dry run first); a full-history load is the operator's | Loads a run; a promoted `run_id` again is a no-op that finishes any unfinished rename |
  | `fafnir forecast runs [--model M[@V]] [--since D] [--provenance P] [--json]` | anyone | Run records |
  | `fafnir forecast verify [--repair] [--prune-superseded] [--backup-dir DIR [--prune-backup]] [--json]` | agent | The store against the register; staging leftovers; an unfinished rename; entities; the backup copy |
  | `fafnir forecast promote --model M --version V [--dry-run] [--yes]` | operator | A published version becomes production; the previous production version becomes superseded. Refused without an evaluation report run id for every challenger series (norn ADR 0003 §6), or for `us_cma_v1` the owner's recorded review |
  | `fafnir forecast purge --model M --version V [--dry-run] [--yes]` | operator | Removes a version's security-level files under the retention rule (ADR 0038 §5); sets `removed_at`; never touches `run` rows or Postgres results. Its dry run lists the live origins it would remove: a backfill cannot recreate a live row |

- **Exit codes**, the one table of fu, the factor loader and norn: `0` loaded or
  already loaded; `1` unexpected, store or filesystem error; `2` usage; `3` the
  artifact failed validation; `4` a structural check failed on staged data. norn's
  own go on to `5` (diagnostic threshold breached) and `6` (reproduction
  mismatch).
- **Retention** (ADR 0038): a model name keeps its production version and one
  prior version in the store; the security-level files of a run superseded more
  than `artifact_retention_days` ago are removed by `verify --prune-superseded`
  (nightly); an artifact directory is removed `artifact_retention_days` after its
  load. Postgres rows and `run` records are never removed by retention.

### The structural checks

Run by the loader on staged data; an error refuses the load (exit 4), and
nothing else blocks a promotion (ADR 0042 §2). Each states one property and a
tolerance, so it can be ported.

| Check | Property |
|---|---|
| `forecast_manifest_rows` | The manifest's counts equal the rows, per output, origin and level |
| `forecast_finite` | Every value a row claims is finite; null only where the contract allows |
| `forecast_variance_positive` | Every variance > 0 |
| `forecast_params` | Parameters inside their constraints: φ = α + β + γκ < 1 where horizons are derived, 0 ≤ κ ≤ 1, ν > 2, `converged` false only with a `fallback_reason`; **`training_end ≤` origin** for every row a parameter set serves (ADR 0040 §1) |
| `forecast_term_structure` | Stored horizon variances non-decreasing in h; a stored horizon consistent with the derived ones it borders; for CMAs, the outcome quantiles increasing with `outcome_p25 ≤ exp_return_geo ≤ outcome_p75`, `assumption_low ≤ exp_return_geo ≤ assumption_high`, and `exp_return_arith ≥ exp_return_geo` (migration 0068) |
| `forecast_covariance_psd` | Every asset-class covariance positive semi-definite, recomputed by the loader (smallest eigenvalue ≥ −1e-12 × trace), not trusted from `psd_min_eig`; refused, never repaired |
| `forecast_ewma_floor` | Within the run, each EWMA variance ≥ λ × the previous session's (σ_{t+1}/σ_t ≥ √λ): S3's deterministic equivalent of dorq's spike judgement for EWMA |

The SQL checks that flag after promotion, and the interim checks, are VM-A10's.

### As built (A7.1)

`fafnir forecast load|runs|verify` ([operations.md](../operations.md#fafnir-forecast-load)),
`src/fafnir/forecast/{artifact,store,checks}.py`, `src/fafnir/ingest/forecasts.py`
and `repository.promote_forecast_run`, tested on norn's own golden artifacts (one
backfill run of `golden_vol@1` and one of the realized set, copied to
`test/fixtures/forecast/`) and on variants made from them. Where it differs from the
plan above, or says what the plan left open:

- **Security-level files only.** A manifest listing a small table (`param`,
  `aggregate_state`, `aggregate_forecast`, `cma`, `asset_class_covariance`) is
  refused whole (exit 3), as is a scoring output (`security_target`,
  `aggregate_target`, `pending_target`, `accuracy`, `diagnostic`; VM-A8). norn writes
  none of them for its current models, and there is no artifact of theirs to test
  against. Loading them is the rest of A7.1, with VM-A8's for the scoring outputs
  (loaded since 3.60.0, [as built](#as-built-a81)).
- **The CMA and covariance checks** are written and unit-tested; they run on a load
  once the small tables do (since 3.70.0, [below](#as-built-the-small-tables)).
- **Imports from `fafnir.factor`:** `sha256_file` alone. The factor JSON Schema
  helper is factor-specific (it states the `market_cap` rule first), so it was
  copied, not imported; a test holds the list.
- **Validation adds** a check that every row carries the run's id, that every file's
  origins are the run's, and that every `security_id` is in `core.security` (the
  security level's "every `(level, entity_id)` known"). A `superseded` model version,
  like a `draft`, takes only a `research` run.
- **`forecast_manifest_rows`** compares what the files can show: every origin has
  rows, and the manifest's `universe`, `input_dq_rows`, `fits`, `nonconverged` and
  `fallback` by reason. `refused` and `pending` are stored as norn states them.
- **`forecast_params`** holds φ < 1 where the fit is used (no `fallback_reason`); a
  rejected fit served by a fallback is norn's record of why. A state row's refit
  made before the run's first origin is not in the run and is counted
  (`row_counts.files.refits_outside_run`), not judged.
- **`forecast_term_structure`** checks monotonicity in h; consistency with the
  derived horizons waits for the derivation (VM-A9).
- **Promotion time.** `loaded_at` is the database's clock once the advisory lock is
  held, so a load that waited for another is judged at its own promotion.
- **Designation** follows ADR 0040 §4 by provenance: a daily run's origin that
  missed the next open is backfilled, and is designated like a backfill. A run
  designated for no origin (one that displaced nothing, or was displaced
  everywhere) is `superseded`; a research run is neither designated nor superseded.
  A parameter file stays current while its run is designated for any origin on or
  after its first refit, which its parameters may serve.

### As built (A7.2)

`fafnir forecast promote|purge` and `verify --prune-superseded|--backup-dir|
--prune-backup|--store-dir` ([operations.md](../operations.md#fafnir-forecast-promote-and-purge)),
in `src/fafnir/ingest/forecasts.py`, with `Store.remove` and the backup step of
`scripts/backup_dump.sh`; tested on norn's golden artifacts with a fixed clock.
Where it differs from the plan, or says what the plan left open:

- **Evaluation evidence.** `--evaluation SERIES=RUN_ID`, one per challenger series;
  the run must have stored `forecast.accuracy` rows for that series of this
  version, so another version's evaluation does not stand for it. A series that is
  not a challenger of the version is refused. Accuracy is stored by VM-A8, so until
  then only a version with no challengers, or a CMA, can be promoted.
- **The CMA rule** is by family (`model_family = 'cma'`), not by the name
  `us_cma_v1`: `--owner-review` with the owner's recorded review.
- **The evidence** is recorded in `ops.ingestion_run` (`source = 'fafnir'`,
  `endpoint = 'forecast_promote'`, the evaluations or the review and the version
  superseded in `params`). No migration.
- **Also refused:** a draft, and a version with no promoted daily or backfill run
  (a research run does not qualify it).
- **The prior version** is the superseded one promoted most recently. A published
  version never promoted is not protected; `purge` takes it if asked.
- **Removal order.** `purge` and the prune mark the rows (`removed_at`, not
  current) and commit before deleting any file; `verify --repair` finishes a
  removal a crash interrupted (a file whose row says it was removed). Both take the
  loader's advisory lock.
- **Artifact directories** are removed by `forecast.run.loaded_at`, not by the
  directory's mtime, and only those named for a run the database holds.
- **The mirror** copies every registered file not removed, current or not, and
  replaces a bad copy from the store when the store's file matches the register.
  A deletion's *why* is `retention` when the run had been superseded for the
  retention period when the store removed the file, `purge` otherwise. In
  `backup_dump.sh` a problem is a warning (the script exits 4 at the end), and
  the step is skipped while the store directory does not exist.
- **Scheduling.** `--prune-superseded` is for the forecast nightly (VM-A12); until
  then it is run by hand.

### As built (the small tables)

The load of a CMA model's run is built in 3.70.0. Its small tables are `cma`,
`cma_implied`, `asset_class_covariance` and `aggregate_forecast`. It is tested on norn's
own `golden_cma.1`, copied to `test/fixtures/forecast/`, and on variants made from it.
Where it differs from the plan above, or says what the plan left open:

- **Designated rows only.** Each table holds the designated run's rows. In the same
  transaction as the designation, the model's rows at every origin the run is now
  designated for are deleted and the run's are inserted, with that origin's
  provenance. A class the later run has no figure for therefore does not keep the
  earlier run's figure. A research run is designated nowhere, so it takes no row.
  An origin whose live row is kept takes none of a backfill's.
- **Entities.** Every class and aggregate a file names must be registered. norn
  0.32.0's `registry export` writes them (norn ADR 0008's amendment of 2026-12-18),
  and `fafnir forecast registry sync` stores them. An unknown code refuses the run
  (exit 3).
- **The covariance** arrives as norn's flat rows, one per cell. The loader gathers
  each matrix into `packed_upper`, with `classes` in the order of the diagonal. A
  matrix is refused (`forecast_covariance_psd`, exit 4) when any of these holds:
  - its cells are not exactly the triangle packed by rows;
  - a cell names other classes than its row's and column's;
  - its figures differ between cells;
  - its series' registered method is neither `lw` nor `ewma`;
  - it states a shrinkage other than for Ledoit–Wolf.
  It is never repaired. The PSD test then runs on the gathered matrix.
- **The cross-check's rules** (in the matrix exactly when it has a weight and an
  implied return, weights in [0, 1], δ > 0) are checked under
  `forecast_term_structure`, beside the CMA orderings. A run that broke one fails the
  checks (exit 4) rather than the table's constraint at promotion.
- **The universe.** A CMA run's `counts.universe` is the classes present per origin.
  A present class may be refused every figure, so the files cannot show it, and it is
  stored as norn states it (`not_checked`).
- **`param` and `aggregate_state`** are still refused whole (exit 3). Only a
  volatility run that walks the aggregates writes them, and norn writes none yet.

### The backup mirror

The factor store's copy uses `rsync --ignore-existing` and never follows a purge
(memo S4), which would grow the backup by every forecast model version ever
loaded. The forecast area's copy is a **mirror driven by the register** (ADR 0038
§6), a second copy step in `scripts/backup_dump.sh` to
`<backup_dir>/forecast-store/` (`FAFNIR_FORECAST_STORE_DIR`; `--no-store` skips
it as it skips the factor store's), run as `fafnir forecast verify --backup-dir
<backup_dir>/forecast-store --prune-backup`:

1. A file registered and current in `forecast.partition` is copied if absent, and
   checked by size and sha256 if present. `.staging` is never copied.
2. A file the register no longer names as present (`removed_at` set by retention
   or `purge`) is deleted from the copy once `removed_at` is older than the dumps'
   retention (`FAFNIR_BACKUP_RETAIN_DAYS`, 14), so every dump still kept can be
   restored with its files.
3. Each deletion is written to `<backup_dir>/forecast-store/removed/YYYY-MM-DD.json`:
   path, sha256, run, model version, why, and when the store removed it.
4. A file still registered but missing from the store is never deleted from the
   copy; it is reported, because the copy exists to bring it back. A copy the
   register does not know is reported, never deleted.

`scripts/backup_offsite.sh` ships the copy with the dumps. The factor store's
backup is unchanged.

### Tests

Idempotency (a second load is a no-op); atomicity (a failure injected at each
step leaves nothing visible; a crash between commit and rename is completed by
`verify --repair`); a tampered file and a re-used `run_id` with other content are
refused; designation (a backfill after a live origin is not designated; a
same-night live re-run is; a later backfill replaces a backfill; a `research`
run never is; a fully displaced run becomes superseded); a `live` claim promoted
after the next open is stored `backfilled` and the load says so; a nightly run
that caught up an origin is `mixed`; `training_end` after an origin is refused;
each structural check trips on a
fixture built to trip it; a wrong encoding is refused; retention and the backup
prune on a temporary store with a fixed clock; the contract against the shared
schema.

### Exit criteria

norn's fixture artifacts (one realized-set run, one run of each v1 model) load
into the test database and store; a second load is a no-op; every structural
check passes on them; `verify` reports a clean store and backup copy.

---

## VM-A8 — Scoring and diagnostics (fafnir's part)

**Status:** A8.1 built in fafnir 3.60.0 (#363; [as built](#as-built-a81)); the
reader of the scored row and `duk forecast diagnostics --breached` are VM-A9's.
**Scope.** Storing what `norn score` and `norn
diagnose` produce: security targets in the store, aggregate targets, the pending
register and its rescoring, accuracy, diagnostics. The scoring itself is
norn's. **Decisions:** ADR 0039, ADR 0040. **RV-IDs:** RV3, RV6. **Depends on:**
VM-A7; norn VM-A8.

### Deliverables

- The loader accepts `security_target`, `aggregate_target.parquet`,
  `accuracy.parquet` and `diagnostic.parquet` (already in contract v1; this
  milestone exercises them end to end).
- **Targets.** `security_target` rows go to the store; pending ones are also
  registered in `forecast.pending_target`. `aggregate_target` rows replace by key.
- **The pending rescoring** (ADR 0040). When a fu run whose specific panel holds
  `return_imputed` for a pending target's security and delisting date is loaded
  (fu's M9, or any later fu run), the target becomes resolvable:
  1. `fafnir forecast status` counts `pending_resolvable`: pending rows whose
     delisting return `duk factor specific` now serves.
  2. The nightly plan ([VM-A12](#what-a-night-does)) asks for a rescoring `norn
     score` (manifest `purpose: rescore_pending`, contract 1's amendment of
     2026-12-16), which writes two runs: a realized-set run holding the resolved
     target rows and the affected aggregate targets, and, per model, a run of
     recomputed accuracy rows for each affected `origin_month` (the contract keeps
     accuracy out of a realized-set run).
  3. The load sets `resolved_run_id` and `resolved_at`, replaces the accuracy
     rows, and leaves the earlier target files current: the reader keeps the
     latest-loaded row per key.
  4. A large resolution (fu's full backfill) is a range rescoring run by hand,
     from its runbook, not a nightly step.
- **Accuracy and diagnostics** loaded as current values (accuracy) and per run
  (diagnostics), thresholds carried on each diagnostic row so a breach is data.

### Tests

A pending target registered; a fu specific fixture with `return_imputed` makes
it resolvable; the rescoring run's load resolves it, replaces the month's
accuracy rows and the aggregate target that held the member; the reader then
returns the scored row; a fund's zero-after-last-bar target is never pending; an
aggregate with a pending member is pending; a diagnostic row built to breach
appears in `duk forecast diagnostics --breached`.

### Exit criteria

norn's fixture scoring run loads; its accuracy rows state `n_pending`; the
pending fixture round trip passes in CI.

### As built (A8.1)

`fafnir.ingest.forecasts` and `repository.promote_forecast_score_run`, tested on
norn's own score runs of the fixture run `golden_vol.1` (the first scoring, with 59
targets of security 1006 pending, and the rescoring after fu's return for it; copied
to `test/fixtures/forecast/`, whose README has the commands). Where it differs from
the plan above, or says what the plan left open:

- **Keyed off `purpose`.** A scoring output (`security_target`, `aggregate_target`,
  `pending_target`, `accuracy`) in a manifest with no `purpose` is refused (exit
  3). A score run is designated for no origin and supersedes no compute run.
  `diagnostic` loads from any run, kept per run.
- **The scored runs.** Each `norn_run` input must be loaded, from the manifest it
  names, a run of the same model, and stored with the provenance it was scored as
  (either, for a `mixed` run); else exit 3. A model's score run with accuracy and
  no `norn_run` is refused.
- **Target files.** Current at once; a `score` run's file retires an earlier score
  run's file of the same year whose origins it covers, and a targets run left with
  none current is superseded so retention can remove it. A `rescore_pending` run
  retires nothing, as `forecast.partition.is_current`'s comment says.
- **Resolution.** Any score run's non-pending security target resolves an open
  register key, not only a `rescore_pending` run's: a later full scoring that
  includes the return scores the target as well.
- **Accuracy replacement** keeps the row computed later (`computed_at`, the
  manifest's `finished_at`), so an older run loaded late never undoes a rescoring.
- **Checks.** `forecast_targets` (pending exactly when there is no value, maturity
  after the origin, the register equal to the pending targets, member counts, the
  manifest's `counts.pending`) and `forecast_accuracy` (month, provenance, counts),
  and uniqueness on every scoring table's key. A model's score run holds no
  security-level file, so its `counts.universe` is stored as norn states it.
- **`fafnir forecast status`** exists with the pending register's line only
  (`pending`, `resolved`, `resolvable`, read through `duk factor specific`); the rest
  of its lines come with the nightly step (VM-A12). `resolvable` is `unknown`, never
  zero, when the factor read cannot be made.
- **Not here.** The reader that returns the scored row, and `duk forecast
  diagnostics --breached`, are VM-A9's (#364): the tests read the store and
  `mart.v_forecast_diagnostic` as those reads will. norn wrote no
  `aggregate_target` when this was built, so its load is tested on a table the tests
  add to norn's run; norn's score runs write it since 0.37.0 (norn#88).

---

## VM-A9 — duk forecast

**Status:** in progress: the derived horizons, VaR and ES (`duk.datasource.forecast_horizons`, 3.64.0); the registry, runs, accuracy and diagnostics reads, their commands and MCP tools (3.65.0); the realized set, security volatility and VaR from the store, their commands, MCP tools and the API's size guard (3.66.0); `cma` and `covariance`, their commands and MCP tools (3.71.0; ADR 0044's status note of 2026-12-18: the method rule by class); a pinned `--run` on `realized`, `vol`, `var`, `cma` and `covariance` through `mart.v_forecast_run_partition` (migration 0071), and `vol --aggregate|--class`, the CMA run's stored long horizons by the method rule class by class (3.72.0); the seven worked examples in `doc/duk.md`, each command and the Python block run against the fixtures by `test/duk/test_forecast_worked_examples.py`; `returns`, on norn 0.33.0's `us_ret_v1`, its loader rule (ADR 0039's amendment of 2026-12-25) and example 6's μ (3.84.0). The aggregates' daily volatility waits on a run that writes `aggregate_state`. **Scope.** Reads of forecast data through `duk`: library
functions, the command group, served reads over the HTTP API and MCP tools; the
as-of and provenance rules; horizons derived on read; `doc/duk.md` with worked
examples. **Decisions:** [ADR 0044](../adr/0044-duk-forecast-reads.md),
[ADR 0040](../adr/0040-forecast-point-in-time-rules.md).
**RV-IDs:** RV5, RV13. **Depends on:** VM-A7.

### The rules every read follows

- **Designated rows by default** (ADR 0040 §4). For each model version, series and
  origin, `mart.v_forecast_designated_run` names the run whose rows stand: the
  latest-promoted live run where one exists, else the current backfill run;
  `research` runs never. `--run RUN_ID` reads that run's rows instead; a
  superseded run is readable while its files are retained, and a read past
  retention is refused with the date the files were removed.
- **Which method** (ADR 0044 §2). `--model NAME[@VERSION][:METHOD]`. Without a
  version, the production version. Without a method, the version's one `active`
  challenger for the target, level and horizon; where there is none, the
  benchmark, named in a note; where there are several, the read is refused and
  lists them. A `candidate` series of a draft version is read only by naming it.
- **As of** (ADR 0040 §5). `--as-of D` returns only designated rows with
  `origin_date ≤ D`, and nothing whose content depends on a later session: no
  derived horizon from parameters with `training_end` after the origin; no
  realized target, score or accuracy aggregate whose window ends after D (targets
  with `matured_on ≤ D`, pending ones as pending; accuracy rows with
  `complete_through ≤ D`). With `-s/-e`, the origins in range that are ≤ D; with
  neither, each key's latest origin ≤ D; with `--date D2`, `D2 ≤ D` is required.
  The help states ADR 0040 §6: as of is on the origin axis, not what fafnir held
  on D, and not stable for backfilled origins (pin `--run`).
- **Provenance.** `--provenance live|backfilled|any`, default `any`: the
  designated row whatever its provenance. Provenance is always a column, so an
  `any` read shows which rows are live.
- **Derived horizons** in one module, `duk.datasource.forecast_horizons`, pure
  functions over float64 with no I/O (ADR 0044 §4). With φ = α + β + γκ (γ = 0
  for GARCH; κ stored per fit) and V_L = ω / (1 − φ): E[σ²_{t+k}] = V_L +
  φ^{k−1}(σ²_{t+1} − V_L), and the h-session variance h·V_L + (σ²_{t+1} −
  V_L)(1 − φ^h)/(1 − φ); EWMA is φ = 1, h·σ²_{t+1}. Above 63 sessions, the cap and
  blend of norn's methodology from the blend state stored at the latest month-end
  with `training_end ≤` origin. VaR and ES from the horizon's mean and variance and
  the stored standardized constants (`z_q95`, `z_q99`, `z_es95`, `z_es99`); ten
  days by the cumulative variance, an approximation stated in the output. The
  parameters for an origin are the latest refit with `training_end ≤` origin,
  never a later one. A horizon outside the series' horizon set, or neither stored
  nor derivable for the origins read, is refused naming the ones that are.
- **One set of expected values.** The contract's example rows (VM-A2) carry the
  expected derived values; this module's tests and norn's (its
  `volatility/garch.py`) are held to them, so the number served and the number
  scored cannot drift apart. The module is also tested against closed-form cases
  and, for κ, against simulation.
- **No `--exact`**: these are floating-point estimates. Missing is null, never
  NaN.
- **Output.** `--table`, `--csv`, `--json`, `-o`, written as `duk factor` writes
  them. Every row ends with the **lineage columns**: `run_id`, `model_name`,
  `model_version`, `config_hash`, `method`, `provenance`, and `input_dq` where the
  family has it (the realized reads carry `run_id`, `provenance` and `input_dq`
  only: they belong to no model version). The provenance block names the model
  version, dates, run ids, the as-of and provenance rules applied, and notes on
  what the rows cannot say (ADR 0040 §6; a horizon above 63 sessions blended; the
  benchmark served where no challenger is active; absent classes; pending counts;
  approximations).
- **Refusals rather than empty frames** (ADR 0044 §6). A read with nothing to
  return says why and exits non-zero: an unknown model, version, method or series
  (with the nearest names); a horizon not available; a level the series does not
  cover (a sector aggregate before ADR 0028's history is loaded); an as-of date
  before the first origin; no production version yet; a run whose files are past
  retention; `--provenance live` before the first live night. A pending target is
  returned as pending, with its reason, never as a missing row.

### Commands

Each takes, where it applies, `--model NAME[@VERSION][:METHOD]`, `--level
security|aggregate|asset_class`, securities by symbol, `--date`, `-s/--start-date`
and `-e/--end-date` for origins, `--horizon H[,H...]` in sessions (1, 5, 21, 63,
126, 252, 756, 1260, 2520), `--as-of`, `--provenance` and `--run`. The columns
below come before the lineage columns.

| Command | Selection beyond the common flags | Columns |
|---|---|---|
| `duk forecast models` | `--status` | `model_name`, `model_version`, `model_family`, `status`, `config_hash`, `config`, `start_date`, `published_at`, `promoted_at`, `series_code`, `method`, `role`, `position` |
| `duk forecast series` | `--status`, `--target` | `series_code`, `name`, `target`, `level`, `method`, `unit`, `horizons`, `stored_horizons`, `cadence`, `role`, `benchmark_code`, `status`, `fu_model_ref`, `first_origin` |
| `duk forecast runs` | `--since` | `run_id`, `model_name`, `model_version`, `run_type`, `claimed_provenance`, `provenance`, `date_from`, `date_to`, `norn_version`, `norn_git_sha`, `arch_version`, `config_hash`, `row_counts`, `status`, `loaded_at` |
| `duk forecast realized SYMBOL… \| --date D` | `--series CODE…` (the realized set's definitions, outside any model version), `--targets` (matured targets, pending ones with their reason), `--simple`, `--annualize` | `security_id` (or `entity_code`), `symbol`, `origin_date`, one column per series; with `--targets`: `horizon_sessions`, `matured_on`, `realized_log_return`, `realized_variance`, `pending`, `pending_reason`, `delisting_return_source` (the fu run in the provenance block) |
| `duk forecast vol SYMBOL… \| --date D \| --aggregate CODE… \| --class CODE…` | `--annualize` (default horizons 1, 21, 63, 252) | `security_id`/`entity_code`, `symbol`, `origin_date`, `series_code`, `horizon_sessions`, `variance`, `volatility`, `volatility_ann`, `source` (`derived`\|`stored`), `blend_weight`, `refit_date`, `training_end`, `flags` |
| `duk forecast var SYMBOL… \| --date D` | `--horizon 1\|10`, `--confidence 0.95,0.99` | `security_id`, `symbol`, `origin_date`, `series_code`, `horizon_sessions`, `confidence`, `var`, `es` (losses as positive decimal log returns), `distribution`, `approximation` |
| `duk forecast returns SYMBOL… \| --date D` | `--horizon 21\|63\|126\|252` | `security_id`, `symbol`, `origin_date`, `series_code`, `horizon_sessions`, `exp_log_return`, `exp_return_ann`, `pred_sd`, `beta`, `rf_component`, `erp` |
| `duk forecast cma` | `--date D` (a month-end; default the latest), `--horizon 3y\|5y\|10y`, `--class CODE…` | `class_code`, `class_name`, `origin_date`, `horizon_years`, `exp_return_geo`, `exp_return_arith`, `volatility`, the outcome quantiles and, for equity, the assumption band (migration 0068), `inflation_assumption`, `real_growth_assumption`, `gap_note`; absent classes in the notes |
| `duk forecast covariance` | `--date D`, `--correlation`, `--annualize` (the method by `:METHOD`, `lw` or `ewma`) | The matrix labelled by class code; `n_months`, `psd_min_eig`, `shrinkage` in the provenance block |
| `duk forecast accuracy` | `--entity`, `--slice`, `-s/-e` (months) | `series_code`, `benchmark_code`, `horizon_sessions`, `level`, `entity_code`, `slice`, `origin_month`, `measure`, `value`, `n`, `n_pending`, `n_refused`, `n_flagged_input`, `complete_through`; live and backfilled always separate rows |
| `duk forecast diagnostics` | `--scope fit\|evaluation\|output`, `--breached` | `origin_date`, `series_code`, `scope`, `name`, `entity_code`, `value`, `threshold`, `breached` |

### Library, HTTP API and MCP

- `duk.datasource.forecasts`: `forecast_models`, `forecast_series`,
  `forecast_runs`, `forecast_realized`, `forecast_vol`, `forecast_var`,
  `forecast_returns`, `forecast_cma`, `forecast_covariance`, `forecast_accuracy`,
  `forecast_diagnostics`, each `@_served`, each returning a `Panel` with its
  provenance block; `READS` by command name. `duk.datasource.forecast_horizons`
  beside it.
- A read reaches only `mart.v_forecast_*` views and the store. The store is the
  serving host's, found by `FAFNIR_FORECAST_STORE`, else `[forecast] store_dir`;
  never a path a client sends.
- Size guard (ADR 0044 §5): each read estimates rows from its arguments before
  reading anything, as `duk.datasource.panels` does: securities (6,000 when none
  are named) × origins × horizons. Over `API_PANEL_ROWS` (250,000) the API refuses
  with a message to read over a database connection; MCP tools return at most
  their cap and say what was cut.
- The eleven reads mirrored as MCP tools in `fafnir_mcp.tools`, read profile, as
  the `factor_*` tools are: `forecast_models`, `forecast_series`, `forecast_runs`,
  `forecast_realized`, `forecast_vol`, `forecast_var`, `forecast_returns`,
  `forecast_cma`, `forecast_covariance`, `forecast_accuracy`,
  `forecast_diagnostics`.

### Worked examples in `doc/duk.md`

The five of ADR 0044 §7, then two for this project's readers:

1. **A backtest reading as of each date.** For each month-end D in a range, the
   21-session volatility known at D for a list of symbols, with nothing from after
   D:

   ```python
   from duk.datasource import forecasts, panels
   sessions = panels.panel_rates(dsn=DSN, start_date="2015-01-01",
                                 end_date="2024-12-31").table["date"]
   for d in month_ends(sessions):          # the last session of each month
       vol, prov = forecasts.forecast_vol(dsn=DSN, securities=["AAPL", "MSFT"],
                                          as_of=d, horizon=[21], model="us_vol_v1")
   ```

   The CLI form is `duk forecast vol AAPL MSFT --as-of D --horizon 21 --csv` per
   date. The example keeps the `provenance` column, so the backtest reports
   backfilled and live origins separately.
2. **The same, live only.** `--provenance live`: the strict reading, empty (and
   refused) before the first production night; the example says so.
3. **A pinned run.** `--run RUN_ID` to reproduce a read exactly, since a later
   backfill can change which backfilled row is designated.
4. **A 252-session volatility and its blend note.** `duk forecast vol AAPL --date D
   --horizon 252 --annualize`, showing `source = derived`, `blend_weight` and the
   note that the horizon is blended.
5. **An accuracy read.** `duk forecast accuracy --model us_vol_v1 --horizon 21
   --level security`, live and backfilled rows apart, with the pending and
   refused counts.
6. **Feeding `po` supplied μ and σ.** At a month-end: `duk forecast returns
   --date D --horizon 252 --model us_ret_v1:capm --json` and `duk forecast vol
   --date D --horizon 252 --annualize --json`, joined on `security_id` into the
   "supplied" format portable ADR 0063 defines. The example states the units (μ is
   `exp_return_ann`, simple and annual; σ is `volatility_ann`), and that no
   security covariance comes from here: that is fu's (`duk factor covariance`
   with exposures).
7. **Building a CMA table.** `duk forecast cma --date D --horizon 10y --table`,
   then `duk forecast covariance --date D --model us_cma_v1:lw --correlation`; the
   table printed with its stated assumptions, its absent classes and the bands.

### Tests (the duk contract tests)

Against the fixture database and store, over a DSN and over the API: each
command's columns, lineage columns and provenance block; the as-of rule (a row
with a later origin, parameters refitted after the origin, a target maturing after
D and an accuracy row completed after D are absent); `--provenance live` excludes
backfilled origins; the method rule (one active challenger, none, several);
`forecast_horizons` equal to the contract's expected values; a horizon that
cannot be derived is refused; each refusal of ADR 0044 §6 with a non-zero exit;
a pending target returned as pending; the size guard over the API and the MCP
cap.

### Exit criteria

Every command returns from the fixture in CI and from the host's development
store; `portable` and alpha-tango read volatility, returns and CMAs with no
access but `duk`; released, and the API restarted (issue
[A9.2](#vm-a9-issues)).

---

## VM-A10 — Output data quality

**Status:** in progress: A10.1's checks built (3.62.0, #366), and A10.2's dorq pass, its
namespace and the five dorq issues (3.63.0, #367); the profile installed on the host
(A10.3, #368) is next. **Scope.** The stored SQL checks, the two interim checks,
the dorq forecast profile in its own namespace, and the five dorq issues filed.
**Decision:** [ADR 0042](../adr/0042-forecast-data-quality.md). **RV-IDs:** RV15.
**Depends on:** VM-A7.

### The division of work (memo Q4, Q4b)

| Job | Where | Blocks a load? |
|---|---|---|
| Input DQ: an open error-level flag on a bar in the fit window or at the origin | norn sets `input_dq` and lists the flag ids in lineage; scoring slices `input_clean` and `input_flagged` | never |
| Set-based invariants | the loader's structural checks (VM-A7) and the stored checks below | the structural ones, at error |
| Per-series anomalies | **dorq, primary**, config-only, as `forecast_dorq_<check>` flags | never; it flags and alerts |
| dorq's two measured gaps (stale runs, single missing sessions) | two **interim** SQL checks, each tagged for retirement | never |

### SQL checks after promotion

`detect_*`/`check_*` pairs in `src/fafnir/dq/checks.py`, each written
declaratively so it can be ported, with a catalogue row and a playbook (ADR 0029
§5). They flag (`ops.data_quality_flag`, `check_name` `forecast_*`, `table_name`
the dataset or table, `record_key` the series, model version and origin) and
never block. They run scoped to the night's runs at the end of the forecast
nightly ([VM-A12](#what-a-night-does)), because `fafnir-dq` has already run, and
whole in `fafnir dq run`.

| Check | Severity | Property | Retire when |
|---|---|---|---|
| `forecast_bounds` | warn | Annualized volatility and returns within the profile's bounds (S3's 0.01–3.0 for volatility) | — |
| `forecast_coverage` | warn | Rows per origin and level against the coverage universe and the XNYS calendar; refusals and fallbacks counted | — |
| `forecast_ewma_floor_boundary` | warn | The √λ floor across the boundary with the previous designated row: a flag, not a refusal, because the previous row may be the wrong one | — |
| `forecast_store_register` | error | The files on disk match `forecast.partition` (also `fafnir forecast verify`) | — |
| `forecast_run_gap` | warn | An origin with no designated row for a production series since its `start_date` (sessions for daily series, month-ends for month-end ones) | — |
| `forecast_pending_resolvable` | warn | Pending targets whose delisting return is now served and not yet rescored (an addition here, for VM-A8) | — |
| `forecast_pending_age` | info | Pending targets older than 252 sessions: fu's return has not arrived (an addition here) | fu's M9 loaded |
| **`forecast_stale_run`** (interim) | warn | Three or more equal consecutive values in a daily series | dorq ships issue D1 |
| **`forecast_missing_session`** (interim) | warn | A session missing from a daily series against the XNYS calendar while the security traded | dorq ships issue D2 |

The two interim checks carry `retire_on` in their catalogue rows (the dorq issue
URL). Each is removed in the pull request that reads the dorq release closing its
issue, and its open flags are migrated by recheck, as at dorq's bars cutover
(ADR 0042 §4).

### The dorq forecast profile

- **File:** `/etc/fafnir/dorq-forecast.toml`, installed by the operator from
  `etc/dorq-forecast.toml.example`. Config only; dorq's code is unchanged. S3's
  profile: a log transform, `positive_point_series`, bounds 0.01–3.0 on the series
  as exported (the units are fixed with the profile here), daily XNYS. The run
  passes `--config` and never `--isolated` (issue D4). Key names are checked against
  the installed dorq's `dorq config show`.
- **What dorq reads:** the night's daily volatility series of production models,
  over a lookback window, one point series per security (or aggregate), method and
  model version, exported after promotion.
- **The forecast-only namespace** (ADR 0042 §5), needing no dorq change and no
  change to the efficacy study's code:
  - output files to `/mnt/fafnir-data/forecast-dq/<as-of>.jsonl`, outside
    `[dq] dorq_shadow_dir`, which `dq compare`, `dq sample` and `dq audit` read;
  - queue rows named `forecast_dorq_<check>`, never `dorq_<check>`, so no selector
    of the efficacy work or the labels (`dorq\_%`) draws them; a test holds each
    selector to that;
  - the run in `ops.ingestion_run` with `source = 'dorq'`, endpoint `forecast-dq`,
    and its own watermark.
- **When:** the checks step of `fafnir forecast nightly` (VM-A12), from the first
  production load. Findings flag rows and alert through the morning report; they
  never block a promotion. A dorq failure is a warning in the summary.
- **Settings** (`[forecast]`): `dorq_enabled = false` until the first production
  load; `dorq_config = "/etc/fafnir/dorq-forecast.toml"`; `dq_output_dir =
  "/mnt/fafnir-data/forecast-dq"`; the binary is `[dq] dorq_path`.
- **Open at VM-A10** (ADR 0042): whether `duk ls` lists `forecast_dorq_*` flags
  beside the bars' flags. `mart.v_security_dq_open` shows them under their name.
- **Gating** is revisited at dorq's cutover ([Later](#later)).

### The dorq issues

Five issues for `rtrimble13/dorq`, drafted in full in
[Drafted issues](#the-dorq-issues-to-file-in-rtrimble13dorq), filed at this
milestone, built in dorq's own time.

### Tests

Each stored check trips on a fixture built to trip it and passes on the clean
fixture; the interim checks find a planted run of three and a planted missing
session; the dorq step turns a recorded dorq output (no dorq binary in CI) into
`forecast_dorq_*` flags and a file under the forecast DQ directory, and writes
nothing to `[dq] dorq_shadow_dir`; `fafnir.dq.labels`, `recheck` and `audit`
select none of those flags; a dorq failure leaves the night's status unchanged.

### Exit criteria

Checks, catalogue rows and playbooks merged; the five dorq issues filed and
linked from ADR 0042; the profile file installed on the host (issue
[A10.3](#vm-a10-issues)), and a dry dorq pass on the pilot's series reviewed at
G3.

---

## VM-A11 — Backfill (fafnir's part)

**Status:** not started. **Scope.** The store and loads on the host, the
measurements, and the operator steps of the pilot (G3), the independent audit
(G4) and the full history (G5). **Decisions:**
[ADR 0040](../adr/0040-forecast-point-in-time-rules.md),
[ADR 0043](../adr/0043-forecast-pipeline-operations.md). **RV-IDs:**
RV1, RV2, RV3, RV16. **Depends on:** VM-A8, VM-A9, VM-A10, G2; VP1 before the
full load.

### Steps

| # | Step | Who | Gate |
|---|---|---|---|
| 1 | Logical dump; apply every pending forecast migration; upgrade fafnir; restart the API | operator | — |
| 2 | Pilot target: the production database and store. The owner decided on 2026-12-28 against a development database, as for the factor pilots ([#369](https://github.com/rtrimble13/fafnir/issues/369#issuecomment-8158653059)). The pilot's runs are the v1 drafts' `research` runs: fafnir loads them but designates them for no origin, so no reader is served one, and a CMA's small tables fill only from a published version's runs | — | — |
| 3 | `fafnir forecast registry sync` the v1 registry into production as drafts (`norn registry export --model NAME@1`), in the order `us_vol_v1`, `us_cma_v1`, `us_ret_v1`; done 2026-12-28. The v1 models are published after G3 (step 8) | agent, on the owner's authorization | — |
| 4 | Pilot, as `research` runs: realized set from 1999-01-04 (warm-up) and origins **2019-01-02 to 2021-12-31** for every Phase A family, scored through 2022-12-30, one yearly artifact per model, each a separate load, resumable | agent, dry run first | — |
| 5 | Pilot report: accuracy against the benchmarks (live and backfilled kept apart: all backfilled here), structural, stored and dorq results, fallback, refusal and pending counts, measured bytes, Postgres growth, time and peak memory against the [sizing report](forecast-platform-sizing.md) | agent | **G3** |
| 6 | Independent audit of the walk-forward, point-in-time and scoring logic against norn's methodology, by a reviewer who did not write it | reviewer | **G4** |
| 7 | VP1 complete: both volumes at 160 GB | operator | — |
| 8 | Full history into production: logical dump; the registry synced and the v1 models published; the realized set from 1999-01-04, then `us_vol_v1`, `us_ret_v1`, `us_cma_v1` from 2001-01-02, in yearly chunks; no chunk starts between 22:00 and 01:00 ET or between 03:45 and 05:30 ET; each under `flock -n <log_dir>/backfill.lock`, refused while a `fu backfill` process runs (ADR 0043 §6) | operator | **G5** |
| 9 | Promotion: `fafnir forecast promote --model us_vol_v1 --version 1 --dry-run`, then `--yes`, with the evaluation report's run id; the same for `us_ret_v1`; `us_cma_v1` on the owner's review | operator | — |
| 10 | Measurement report: bytes per security-date by dataset, store size, Postgres growth, backup growth, load time per year, peak memory of norn and the loader | agent | input to G6 |

The pilot window is a proposal: it holds the 2020 regime change and lets every
horizon up to 252 sessions mature. The owner may choose another at G3's
planning. Long horizons (756 sessions and over) cannot mature in a pilot; they
are reviewed as stored values only.

The lock is shared with the factor platform: the factor backfill runbook in
`doc/operations.md` gains the same `flock -n <log_dir>/backfill.lock` around
`fu backfill` (ADR 0043 §6), a runbook change and no change to the factor
platform's code (issue [A11.3](#vm-a11-issues)).

### Exit criteria

The three v1 models are production; every session from 2001-01-02 has a
designated run for `us_vol_v1` and every month-end for the other two; every
structural and stored check passes or is explained; the measurement report is
filed against the sizing report.

---

## VM-A12 — Daily automation (fafnir's part)

**Status:** in progress: A12.1 to A12.3 built (3.67.0 to 3.68.2, #373 to #375); the
timer (A12.4, #376) waits for G5's promotions. **Scope.** The nightly forecast step, its alerting,
runbooks, and the `fafnir-forecasts` skill. norn's `add-series`,
`retire-series` and `promote-model` skills are norn's. **Decision:**
[ADR 0043](../adr/0043-forecast-pipeline-operations.md). **RV-IDs:** RV9, RV12.
**Depends on:** VM-A11's pilot (the timer is enabled after G5's promotions).

### Units and script

- `etc/systemd/fafnir-forecasts.{service,timer}.in`: `Mon..Fri 23:10
  America/New_York`, no jitter, after `fafnir-dq`'s latest start (23:05), so the
  sweep's job is already queued and `After=` holds this one until it ends;
  `After=postgresql.service fafnir-dq.service`, `Wants=postgresql.service`, no
  `Requires=`; `MemoryMax=2G`; `TimeoutStartSec=30min` (the guard against a hung
  read, not the budget); the hardening of `fafnir-factors.service`. The budget is
  15 minutes: an ordinary night takes seconds, a month-end refit night 2–4 minutes
  on four cores (memo S4). Limits are measured again at the pilot (G3).
- `scripts/forecast_update.sh`: a lock, one summary line in the log, the exit
  status passed on; all deciding is `fafnir forecast nightly`. Exit `0`: loaded,
  loaded with breaches, nothing to do, no production model; `1`–`4`: the step
  stopped, an alert.
- `scripts/install_timers.sh` (`forecasts` short name, in the default set) and
  `etc/crontab.example` updated.

### Settings

In `[forecast]`, beside VM-A2's: `nightly_models = ["us_vol_v1", "us_ret_v1",
"us_cma_v1"]`; `norn_bin = "/opt/norn/.venv/bin/norn"` (the default since 3.69.1; ADR 0043 amendment);
`norn_workers = 4` (at most the host's cores); `norn_dsn = "host=/var/run/postgresql
dbname=fafnir user=norn_app"` (`FAFNIR_NORN_DSN` wins); `nightly_max_sessions =
10`; `nightly_min_bar_share = 0.95`; `norn_diagnostics` (a thresholds file, if
not norn's defaults); and VM-A10's `dorq_enabled`, `dorq_config`.

### What a night does

`fafnir forecast nightly [--dry-run] [--step STEP]`, in
`src/fafnir/forecast/nightly.py`:

0. **Preflight.** Every directory of ADR 0043 §7 (`store_dir`, `artifact_dir`,
   `norn_state_dir`, `norn_work_dir`, `dq_output_dir`) resolves to the data
   volume; one on the root filesystem stops the night before anything runs
   (`misconfigured`, exit 2).
1. **Plan and identity.** The latest session whose price load is complete (the
   factor step's rule: `nightly_min_bar_share` of the median of the five before
   it). Per model and for the realized set, the origins since its last promoted
   run. All of them go in one `daily` run; the loader decides provenance per
   origin (ADR 0040 §3), so tonight's origin is `live` and a missed one caught up
   tonight is `backfilled`. More origins than `nightly_max_sessions` is a backfill
   by hand (`gap_too_large`, exit 1). Whether tonight is a month-end (month-end
   series and refits) and whether pending targets are resolvable. `norn registry
   export` must give each production version's name, version and `config_hash`,
   or the night stops before computing (`norn_config_mismatch`, exit 3).
2. **Compute.** `norn compute` for the realized set, then each production model,
   into `artifact_dir`.
3. **Load and promote.** Each artifact, in this process: validate, stage, the
   structural checks, and promotion in the load's transaction (ADR 0039 §3). One
   model's failure leaves another's promoted run standing.
4. **Score and diagnose.** `norn score` for the targets that matured tonight, and
   for pending targets whose delisting return is now loaded; `norn diagnose` on
   the result; both loaded as runs. A diagnostic breach (norn's exit 5) is
   reported and keeps the loads; a scoring failure leaves the forecasts loaded.
5. **Checks.** VM-A10's SQL checks scoped to the night's runs, the interim checks,
   and the dorq forecast profile when `dorq_enabled`. They flag and alert; they
   never undo a promotion. A dorq failure is a warning in the summary.
6. **Retention.** `verify --prune-superseded`.
7. **Summary.** `forecast-nightly.json`, below.

If `fafnir-dq` failed tonight the step still runs, and the summary says the input
flags were read as they stood (ADR 0043, Consequences).

### `forecast-nightly.json`

The latest summary in `<log_dir>/forecast-nightly.json`, a line of
`forecast-nightly.jsonl`, the unit's log `<log_dir>/forecasts.log`. Fields:

| Field | Content |
|---|---|
| `started_at`, `finished_at`, `today`, `dry_run` | |
| `status`, `exit_code`, `alerts` | `loaded`, `loaded_with_breaches`, `nothing_to_do`, `no_production_model`, `not_backfilled`, `gap_too_large`, `no_complete_session`, `misconfigured`, `norn_config_mismatch`, `compute_failed`, `load_refused`, `check_failed` |
| `plan` | `price_session`, `month_end`, `refit`, `dq_sweep` (`succeeded`, `failed`, `not_run`), per model `last_promoted_origin`, `origins`, `catch_up_origins` (origins before tonight's, expected `backfilled`), `pending_resolvable`, `notes` |
| `norn` | `version`, `bin`, `arch_version` |
| `runs` | per realized set and model: `model` (name, version, `config_hash`), `run_id`, `provenance`, `compute` (`exit_code`, `seconds`, `peak_rss_mb`), `load` (`status`, `exit_code`, `rows`, `checks`) |
| `score` | `run_id`, `targets_matured`, `pending_new`, `pending_resolved`, `refused` by reason |
| `diagnose` | `exit_code`, `breaches` (name, series, value, threshold) |
| `checks` | per check (VM-A10): `status`, `flags_raised` by severity; `dorq` (`ran`, `disabled`, `failed`), its `forecast_dorq_*` flags by severity, `message` |
| `retention` | files and bytes pruned |
| `store` | `bytes`, `files`, `free_pct` |

### Alerting

- `fafnir forecast status [--disk-warn-pct N] [--json]`: each production model's
  latest designated origin against the latest complete price session, the last
  night's non-zero exit, breaches, open error-severity `forecast_*` flags
  (`forecast_dorq_*` included), pending and resolvable counts, the store's
  filesystem (a warning at 85%, ADR 0043 §5). Its `!!` lines are problems.
- `scripts/monitor.sh`: a `forecasts` section in `ALL_SECTIONS`, one line:
  `fafnir forecast status --disk-warn-pct "${DISK_WARN_PCT}"`, its `!!` lines as
  warnings.
- The morning report: a `FORECASTS` section in `scripts/collect_facts.sh` and a
  "Forecasts" item in `scripts/nightly_report.sh`, from that section and the
  unit's result.

### Runbooks (`doc/operations.md`, "The nightly forecast step")

A failed nightly forecast run (status by status, as the factor table); a
backfill of a range of origins; a new model version (publish, backfill,
compare, promote); pending targets after fu's backfill (the range rescoring);
restated source data (the affected origins recomputed and loaded as backfilled;
live rows stay designated, ADR 0040 §4); a `forecast_dorq_*` flag; disk
pressure in the store; restoring the store from the backup mirror; deploying a
norn release (`releasing.md`, "Deploying norn"). Adding and retiring a series
are norn's runbooks, linked.

### The skill

`.claude/skills/fafnir-forecasts/SKILL.md`, mirroring `fafnir-factors`: its
description names the unit, `scripts/forecast_update.sh`, `fafnir forecast
nightly|status|load|runs|verify`, `forecast-nightly.json`, `duk forecast`, and the
`forecast_*` flags, `forecast_dorq_*` included. Standing rules: a run is immutable and a
wrong one is replaced, never edited; dry run first; operator commands
(`promote`, `purge`, `registry sync` that publishes, `db migrate`, a
full-history load, any DROP, TRUNCATE or unscoped DELETE or UPDATE, deploying
norn) are each an `owner:operator` issue that starts with a logical dump, and are
proposed, never run (ADR 0043 §8);
never change the identity to make a hash agree; a breach and a flag are
evidence, not something to clear; the price load comes first; live rows are
never displaced to tidy a history; verify every effect. References:

- `references/commands.md`: every command, whether it changes anything, and whose
  it is.
- `references/daily-check.md`: the checklist and each line of `forecast status`.
- `references/triage.md`: status and exit code to cause, evidence and runbook,
  including the pending and dorq paths.

### Exit criteria

Ten consecutive sessions unattended and clean, one of them a month-end; a failure
injected on a development host is reported by the morning email and recovered by
an agent following the skill; the timer enabled by the operator (issue
[A12.4](#vm-a12-issues)).

---

## VM-A14 — Phase A handover (fafnir's part)

**Status:** not started. **Scope.** fafnir's share of Phase A's closing
documentation. **RV-IDs:** RV8, RV11. **Depends on:** all of Phase A's fafnir
milestones.

**Deliverables.**

- The data dictionary covers the `forecast` schema, its views, the five Parquet
  datasets and `mart.fn_bars_panel`, with the dictionary check matching it to the
  deployed schema.
- A "Forecast data" guide in `doc/`: what is stored, the Conventions, the as-of
  and provenance rules, the known limitations, how to read through `duk`;
  norn's methodology linked, not repeated.
- `architecture.md` and `index.md` updated; this roadmap's status column final;
  ADRs 0037–0044 *Accepted* with their amendments.
- fafnir's rows of the master's traceability matrix, each with evidence (a test,
  a pull request, a measured figure).

**Exit criteria.** The docs gate and the dictionary check pass; the master's
traceability table has no empty fafnir cell; the full-history accuracy report
and a run reproduced from its manifest are signed off at G6.

---

## Phase B

Starts when fu's M9 is loaded into production and `duk factor` is released at
that state (gate GB). Each milestone's design depends on the factor data as
loaded, so each writes its ADR when it starts; the sketches below are for
planning, not decisions. Nothing here changes `factor`, the factor loader or fu.

### VM-B0 — Phase B readiness

**Scope.** Confirm fu M9 is production and `duk factor` is released at it;
measure what Phase B reads (exposures, F, specific returns and risk,
`return_imputed`); write and accept Phase B's ADRs (fafnir's storage ADR for
VM-B1–B3, the N-PORT ADR for VM-B4). The pending rescoring of Phase A's targets
runs here as a range, if it has not already. **Depends on:** fu M9. **RV-IDs:**
RV14.

### VM-B1, VM-B2, VM-B3 — storage for the factor-based level (fafnir side)

**Scope.** Store and serve what norn computes from fu's data:

| Output | Likely storage (decided by the VM-B0 ADR) |
|---|---|
| F(h), the factor covariance's horizon term structure | a new table, e.g. `forecast.factor_covariance_term`, packed as `factor.factor_covariance` is, per model, origin and horizon, in `model_factor.position` order of the fu version named by `fu_model_ref` |
| Factor-level volatility state and parameters | `level = 'factor'` rows in `forecast.aggregate_state` and `forecast.param` (reserved in 0059: no migration) |
| Specific-volatility models | per-security state in `security_state` under a new model family (`factor_risk`, reserved) |
| The composed security variance x′F(h)x + s²(h) | derived on read in `duk forecast vol` from fu's exposures, F(h) and s²(h), never stored; the security's univariate series stay as benchmark and fallback |
| Factor-premia forecasts and factor-implied returns (`factor_return`, reserved) | premia in a small table per factor and origin; security returns in `security_monthend` |

Series name their fu version (`fu_model_ref`); a new fu version is a new forecast
model version. Promotion over the univariate models only by beating them (QLIKE,
Diebold–Mariano). **Depends on:** VM-B0. **RV-IDs:** RV1, RV3, RV13. **ADR:** one
fafnir storage ADR at VM-B0 (the next free number).

### VM-B4 — SEC N-PORT holdings

**Scope.** A new fafnir source on the vendor-loader pattern: landing (the filings
as read) → core (holdings per fund, filing and security, point in time by the
filing's acceptance date), CUSIP and ISIN resolved to `security_id`, a
`panel_holdings` read with lineage, DQ checks, an EDGAR fair-access throttle
shared with ADR 0028's client. From 2019. Additive migration. **Depends on:**
VM-B0. **RV-IDs:** RV2, RV17. **ADR:** its own, at VM-B4.

Two parts of it come before the full load (added 2026-12-22):

- **A fund identity map.** A dated link from each ETF's `security_id` to its SEC
  series and class IDs. N-PORT names a fund by its series ID, and a CIK names the
  trust, not the fund: of the 5,907 ETFs priced in the week to 2026-12-21, 2,937
  have a CIK in the warehouse, and they share 443 of them. The map keeps ETFs that
  have stopped trading, so the SEC's ticker file, which is current only, is not
  enough on its own; its yearly series and class lists are the candidate for the
  rest. An ETF with no link is counted, never guessed.
- **A one-quarter trial.** One quarter of filings, for the funds followed, is loaded
  and measured first (2026-12-31; it was one quarterly data set for every ETF, ADR 0045
  §1): the ETFs linked to a filing, the weight resolved to a `security_id` for
  each US-equity ETF, how many reach the 95% that VM-B5 needs, and the rows and
  bytes stored. The owner reviews the result, recorded in the ADR, before the
  other quarters load.

### VM-B5 — ETF look-through (fafnir side)

**Scope.** Store look-through exposures and covered weight per ETF and origin
(holdings carried as units between filings, portable ADR 0050's method), the
refusal below 95% covered weight, the returns-based cross-check; serve them
through `duk forecast`. **Depends on:** VM-B2, VM-B4. **RV-IDs:** RV1, RV13.
**ADR:** norn's at VM-B5; a fafnir amendment to the storage ADR if a table is
added.

---

## Phase C

VM-C1 to VM-C3 are norn's: breakeven and survey inflation in the CMAs, VIX as
benchmark and HAR regressor, real-growth inputs. fafnir has **no Phase C
milestone**: it serves those series by vintage through the macro effort's
migration and reads, and the forecast store changes only by new series (registry
rows) and new model versions. If a Phase C series needs a new served read, it is
an issue on the macro effort, not here.

---
## Drafted issues

Filed at G1 (2026-12-06) in `rtrimble13/fafnir`, each with its issue number beside
its key; Phase B's at GB, the dorq issues by A10.2. Keys (`A2.1`) are for
cross-reference here. Every issue
carries `op-forecasts` and its `milestone:` label; `owner:operator` marks a host
action, and **every operator issue starts with a logical dump**. "Implements"
names the ADRs the issue puts into code.

### VP1 issues

**VP1.1 — Grow the backup and data volumes to 160 GB** ([#354](https://github.com/rtrimble13/fafnir/issues/354))
Labels: `op-forecasts`, `milestone:VP1`, `owner:operator`. RV16. Implements: ADR
0043. Blocked by: —. Goal: room for both stores, their backup copies and the
dumps (memo Q5).
- [ ] Logical dump taken (`sudo -u fafnir scripts/backup_dump.sh`); its file named in a comment.
- [ ] Backup volume resized and the filesystem grown; `df -h /var/backups/fafnir` shows about 160 GB.
- [ ] Data volume the same; `df -h /mnt/fafnir-data` shows about 160 GB.
- [ ] Root disk above 3 GB free (`df -h /`), or fafnir#331's move done.
- [ ] The three `df -h` outputs pasted in a comment.

**VP1.2 — Install norn and prepare its account, role and directories** ([#355](https://github.com/rtrimble13/fafnir/issues/355))
Labels: `op-forecasts`, `milestone:VP1`, `owner:operator`. RV16. Implements: ADR
0038, 0043. Blocked by: norn's first release (VM-A6), A2.3. Goal: everything
VM-A11 assumes on the host.
- [ ] Logical dump taken.
- [ ] norn's release checkout and `.venv` under `/opt/norn` (owner, 2026-12-18; ADR 0043 amendment; first written as `/mnt/fafnir-data/norn`), owned by `fafnir`; `norn --version` and `arch.__version__` match the release's pins.
- [ ] `norn_app` created as a login member of `fafnir_app`, peer-mapped for the service user; it reads `mart.v_forecast_series` and is refused on `forecast.run`.
- [ ] `/mnt/fafnir-data/{norn,forecast,forecast-artifacts,norn-state,norn-work,forecast-dq}` exist, owned by the service user, mode 0750; `df` puts each on the data volume.
- [ ] `[forecast]` settings in the service user's rc file; `fafnir config get forecast_store_dir` and `forecast_artifact_dir` print them.

### VM-A2 issues

**A2.1 — Migration 0059: the forecast schema, its grants and the mart views** ([#356](https://github.com/rtrimble13/fafnir/issues/356))
Labels: `op-forecasts`, `milestone:VM-A2`. RV4, RV7, RV17. Implements: ADR 0037,
0038. Blocked by: G1. Goal: the seventeen tables of [VM-A2](#tables-migration-0059-with-a-downsql),
their constraints, triggers, grants and the sixteen views.
- [ ] `0059_forecast_schema.up.sql` and `.down.sql`; every table and column has a COMMENT with its grain.
- [ ] Up, down and up again on a fresh database and on one at the migration before it; no existing object altered (a test diffs the catalog outside `forecast` and the new views).
- [ ] Least privilege: `fafnir_read` and `fafnir_app` read every `mart.v_forecast_*` view and nothing in `forecast`; `fafnir_ops` reads `forecast` and cannot write it; `fafnir_ingest` writes it and cannot create.
- [ ] The freeze triggers refuse each frozen change; one production version per name; `stored_horizons <@ horizons`; `designated_run` unique with `model_id` NULL; the partition path and model CHECKs.
- [ ] The data dictionary's `forecast` section documents every table, column and view; the docs gate passes.
- [ ] Minor release (ADR 0022).

**A2.2 — Contract version 1 and `fafnir forecast registry sync`** ([#357](https://github.com/rtrimble13/fafnir/issues/357))
Labels: `op-forecasts`, `milestone:VM-A2`. RV4, RV7. Implements: ADR 0039.
Blocked by: A2.1. Goal: the contract norn vendors, and the registry's one writer.
- [ ] `doc/schemas/forecast-manifest.schema.json` (`contract_version` 1) and `forecast-registry.schema.json` (`registry_version` 1), with examples that validate.
- [ ] `fafnir.forecast.registry.config_hash` on the example model document equals a committed value.
- [ ] `fafnir forecast registry sync FILE [--dry-run] [--json]` loads the example registry; a second sync changes nothing.
- [ ] It refuses: a change to a published version; a status moving backward; an unknown `fu_model_ref`; retiring a series a production version names. Each refusal has a test.
- [ ] `[forecast]` keys in `etc/fafnirrc` with comments; `forecast_store_dir` and `forecast_artifact_dir` added to `fafnir config get`'s keys for the scripts; `operations.md` documents the sync.

**A2.3 — Apply migration 0059 in production** ([#358](https://github.com/rtrimble13/fafnir/issues/358))
Labels: `op-forecasts`, `milestone:VM-A2`, `owner:operator`. RV17. Implements:
ADR 0038. Blocked by: A2.1, A2.2 released.
- [ ] Logical dump taken.
- [ ] `fafnir db status` shows 0059 as the only pending migration (with the indicators effort's 0057 and 0058 if they are not yet applied); then `fafnir db migrate`.
- [ ] `\dn forecast` exists; `SELECT count(*) FROM mart.v_forecast_series` returns 0 as `fafnir_app`.
- [ ] The host upgraded to the release; `fafnir-api` restarted; the API reports the version.

### VM-A3 issues

**A3.1 — `panel_bars`: a bulk point-in-time read of adjusted OHLC** ([#359](https://github.com/rtrimble13/fafnir/issues/359))
Labels: `op-forecasts`, `milestone:VM-A3`. RV2, RV5. Implements: ADR 0041.
Blocked by: G1. Goal: the read of [VM-A3](#vm-a3--panel_bars).
- [ ] An additive migration with `mart.fn_bars_panel` and its grants; `panel_prices` and `mart.fn_total_return_panel` unchanged.
- [ ] `duk.datasource.panels.panel_bars` and `duk panel bars` with the columns listed; registered in `PANELS`; served with the row guard.
- [ ] Tests: adjusted OHLC across a split and a dividend by hand; `close_adj`, `prev_trade_date` and `sessions_spanned` equal to `panel_prices`' on every fixture row; `ohlc_degenerate` true for a NAV bar; lineage; DSN and API agree; the API row guard.
- [ ] `duk.md` and the data dictionary updated. Minor release.

**A3.2 — Apply the `panel_bars` migration and time it on the host** ([#360](https://github.com/rtrimble13/fafnir/issues/360))
Labels: `op-forecasts`, `milestone:VM-A3`, `owner:operator`. RV5, RV16.
Implements: ADR 0041. Blocked by: A3.1 released.
- [ ] Logical dump taken.
- [ ] Migration applied; host upgraded; `fafnir-api` restarted.
- [ ] `scripts/time_panel_reads.py --year 2024` (extended for `panel_bars`) for one full year: under 60 seconds, or the figure and its cause reported here before VM-A4 relies on it.

**A3.3 — `panel_dq_flags`: the bulk point-in-time read of data-quality flags** ([#395](https://github.com/rtrimble13/fafnir/issues/395))
Labels: `op-forecasts`, `milestone:VM-A3`. Implements: ADR 0042 §1.
Built in 3.46.0, migration 0066 ([as built](#as-built-panel_dq_flags-the-bulk-read-of-dq-flags-on-bars-a33)).
- [ ] The read, its mart function and grants, a migration.
- [ ] Integration tests: open, resolved, and resolved-after-t flags; severity filter; `security_ids` filter.
- [ ] The data dictionary and `doc/duk.md` updated.

### VM-A7 issues

**A7.1 — `fafnir forecast load`, `runs` and `verify`, with designation and the structural checks** ([#361](https://github.com/rtrimble13/fafnir/issues/361))
Labels: `op-forecasts`, `milestone:VM-A7`. RV3, RV4, RV15, RV17. Implements: ADR
0038, 0039, 0040. Blocked by: A2.2; norn's fixture artifacts (VM-A6).
- [ ] Validate → stage → check → promote → rename, promotions under an advisory lock; the factor loader untouched (only generic helpers such as `sha256_file` imported, the list confirmed against `fafnir.factor` as it then stands).
- [ ] Idempotent: a second load is a no-op. Atomic: a failure injected at each step leaves nothing visible; `verify --repair` completes an interrupted rename.
- [ ] Designation by ADR 0040 §4: a backfill after a live origin is not designated; a same-night live re-run is; a later backfill replaces a backfill; a `research` run never is; a fully displaced run is `superseded`.
- [ ] A `live` claim promoted after the next open is stored `backfilled` and reported; a tampered file, a reused `run_id` with other content, an unlisted file and a file with dictionary-encoded floats are refused (exit 3); `training_end` after an origin is refused (exit 4).
- [ ] Each of the seven structural checks trips on its fixture; all pass on norn's fixtures.
- [ ] Exit codes as the table; `operations.md` documents the commands.

**A7.2 — `promote`, `purge`, retention and the backup mirror** ([#362](https://github.com/rtrimble13/fafnir/issues/362))
Labels: `op-forecasts`, `milestone:VM-A7`. RV16, RV17. Implements: ADR 0038.
Blocked by: A7.1.
- [ ] `fafnir forecast promote` refuses without an evaluation report run id per challenger series (or, for `us_cma_v1`, the owner's recorded review); the previous production version becomes `superseded`.
- [ ] `fafnir forecast purge` removes only a non-production, non-prior version's files, sets `removed_at`, and keeps every Postgres row.
- [ ] `verify --prune-superseded` removes files of runs superseded more than `artifact_retention_days` ago (fixed-clock test).
- [ ] `scripts/backup_dump.sh` mirrors the store to `forecast-store/` by the register: copies verified by sha256; only copies whose `removed_at` is over `FAFNIR_BACKUP_RETAIN_DAYS` old deleted, each in the dated `removed/` manifest; a registered file missing from the store, and an unregistered copy, reported and never deleted.

### VM-A8 issues

**A8.1 — Targets, the pending register and its rescoring; accuracy and diagnostics** ([#363](https://github.com/rtrimble13/fafnir/issues/363))
Labels: `op-forecasts`, `milestone:VM-A8`. RV3, RV6. Implements: ADR 0039, 0040.
Blocked by: A7.1; norn's scoring fixture (VM-A8).
- [x] `security_target` files stored; pending rows registered in `forecast.pending_target`; `aggregate_target` replaced by key.
- [x] `fafnir forecast status` counts `pending_resolvable` from a fu specific fixture carrying `return_imputed`.
- [x] A `rescore_pending` run's load sets `resolved_run_id`, replaces the affected months' accuracy rows and the aggregate targets that held the member; the reader returns the scored row (the store read as the reader will; the reader is A9).
- [x] A fund's zero-after-last-bar target is never pending; a refused security is counted, not written (norn's rule, norn#31; the loader holds `counts.pending` to the targets).
- [ ] A breaching diagnostic fixture appears in `duk forecast diagnostics --breached` (stored and readable in `mart.v_forecast_diagnostic`; the command is A9's, #364).

### VM-A9 issues

**A9.1 — `duk forecast`: reads, derived horizons, HTTP API, MCP and `duk.md`** ([#364](https://github.com/rtrimble13/fafnir/issues/364))
Labels: `op-forecasts`, `milestone:VM-A9`. RV5, RV13. Implements: ADR 0040, 0044.
Blocked by: A7.1 (A8.1 for `accuracy`).
- [x] The eleven commands with the flags and columns of [VM-A9](#commands), the lineage columns and the provenance block; `--model NAME[@VERSION][:METHOD]` and its method rule; `--targets` on `realized`; `duk.datasource.forecasts.READS`.
- [x] Each refusal of ADR 0044 §6, with a non-zero exit and never an empty frame.
- [x] The as-of rule: a later origin, parameters refitted after the origin, a target maturing after D and an accuracy row completed after D are absent; `--provenance live` drops backfilled origins.
- [x] `duk.datasource.forecast_horizons`: EWMA, GARCH and GJR (with κ) closed forms, the cap and blend, VaR and ES, each equal to the contract examples' expected values to 1e-12 relative; κ checked by simulation; an underivable horizon refused with the derivable ones named.
- [x] Served over the API with the row guard; the eleven MCP tools in the read profile, each with its cap.
- [x] `doc/duk.md`: the seven worked examples, run against the fixture in CI.

**A9.2 — Release `duk forecast` to the host** ([#365](https://github.com/rtrimble13/fafnir/issues/365))
Labels: `op-forecasts`, `milestone:VM-A9`, `owner:operator`. RV5. Implements: ADR
0044. Blocked by: A9.1 released.
- [ ] Logical dump taken.
- [ ] Host upgraded; `FAFNIR_FORECAST_STORE` or `[forecast] store_dir` visible to `fafnir-api`; `fafnir-api` restarted.
- [ ] Over the API (`FAFNIR_API_URL` set), `duk forecast models` and `duk forecast series` answer, and `GET /v1/reads` lists the forecast reads and the installed version.

### VM-A10 issues

**A10.1 — The stored forecast checks and the two interim checks** ([#366](https://github.com/rtrimble13/fafnir/issues/366))
Labels: `op-forecasts`, `milestone:VM-A10`. RV15. Implements: ADR 0042. Blocked
by: A7.1.
- [x] `forecast_bounds`, `forecast_coverage`, `forecast_ewma_floor_boundary`, `forecast_store_register`, `forecast_run_gap`, `forecast_pending_resolvable`, `forecast_pending_age` as `detect_*`/`check_*` pairs, with catalogue rows and playbooks; runnable scoped to a night's runs and whole.
- [x] `forecast_stale_run` and `forecast_missing_session` with `retire_on` naming dorq issues D1 ([dorq#71](https://github.com/rtrimble13/dorq/issues/71)) and D2 ([dorq#72](https://github.com/rtrimble13/dorq/issues/72)).
- [x] Each trips on its fixture and passes on the clean fixture.

**A10.2 — The dorq forecast profile step and its namespace; file the five dorq issues** ([#367](https://github.com/rtrimble13/fafnir/issues/367))
Labels: `op-forecasts`, `milestone:VM-A10`. RV15, RV14. Implements: ADR 0042.
Blocked by: A7.1, A2.1.
- [x] `etc/dorq-forecast.toml.example` with the settings S3 measured, key names checked against the installed dorq's `dorq config show`.
- [x] The nightly's dorq pass exports daily volatility series as point series, runs `dorq check --format fafnir --exit-zero --config …`, writes `/mnt/fafnir-data/forecast-dq/<as-of>.jsonl` and `forecast_dorq_<check>` flags, and records `ops.ingestion_run` endpoint `forecast-dq`.
- [x] A test holds every efficacy and label selector (`fafnir.dq.labels`, `recheck_dorq`, `fafnir.dq.audit`, `compare`, `sample`) to drawing none of those flags or files.
- [x] A dorq failure is a warning in the summary and leaves the night's status unchanged.
- [x] Issues D1–D5 filed in `rtrimble13/dorq` ([#71](https://github.com/rtrimble13/dorq/issues/71)–[#75](https://github.com/rtrimble13/dorq/issues/75)); their URLs in ADR 0042 and in the interim checks' `retire_on`.

**A10.3 — Install the dorq forecast profile on the host** ([#368](https://github.com/rtrimble13/fafnir/issues/368))
Labels: `op-forecasts`, `milestone:VM-A10`, `owner:operator`. RV15. Implements:
ADR 0042. Blocked by: A10.2 released.
- [ ] Logical dump taken.
- [ ] `/etc/fafnir/dorq-forecast.toml` installed from the example; `dorq config show --config /etc/fafnir/dorq-forecast.toml` prints the profile.
- [ ] `/mnt/fafnir-data/forecast-dq` exists, owned by the service user.
- [ ] `dorq_enabled` left false until A11.3's first production load, then set true; the change noted here.

### VM-A11 issues

**A11.1 — The pilot (G3)** ([#369](https://github.com/rtrimble13/fafnir/issues/369))
Labels: `op-forecasts`, `milestone:VM-A11`, `owner:operator`. RV1, RV2, RV3,
RV16. Implements: ADR 0040, 0043. Blocked by: A8.1, A9.2, A10.1, G2.
- [ ] Logical dump taken.
- [x] v1 registry synced into the production database as drafts (2026-12-28; the owner decided against a development database, as for the factor pilots).
- [ ] Origins 2019-01-02 to 2021-12-31 for every Phase A family loaded in yearly artifacts (realized set from 1999-01-04), each load dry-run first.
- [ ] The pilot report: accuracy against benchmarks; structural, stored and dorq results; fallback, refusal and pending counts; bytes, Postgres growth, time and peak memory against the sizing report.
- [ ] The owner's G3 decision recorded here.

**A11.2 — Independent audit of walk-forward, point-in-time and scoring (G4)** ([#370](https://github.com/rtrimble13/fafnir/issues/370))
Labels: `op-forecasts`, `milestone:VM-A11`. RV2, RV3. Implements: ADR 0040.
Blocked by: A11.1.
- [ ] Reviewer named (a separate agent session or a person) who wrote none of the code.
- [ ] Checked against norn's methodology: origins use only data known at the close; refits on the rolling window; targets exclude nothing that died; pending and refusal rules; designation and the as-of read.
- [ ] Findings filed as issues; the owner's G4 decision recorded here.

**A11.3 — Full history into production, and the promotions (G5)** ([#371](https://github.com/rtrimble13/fafnir/issues/371))
Labels: `op-forecasts`, `milestone:VM-A11`, `owner:operator`. RV1, RV16.
Implements: ADR 0040, 0043. Blocked by: A11.2, VP1.1, VP1.2.
- [ ] Logical dump taken; the owner's explicit G5 confirmation linked.
- [ ] `doc/operations.md`'s factor backfill runbook wraps `fu backfill` in `flock -n <log_dir>/backfill.lock` (a runbook change only), before the first chunk.
- [ ] Realized set from 1999-01-04, then `us_vol_v1`, `us_ret_v1`, `us_cma_v1` from 2001-01-02, in yearly chunks, none starting 22:00–01:00 or 03:45–05:30 ET, each under the same lock and refused while a `fu backfill` process runs; each load dry-run first and resumable.
- [ ] `fafnir forecast promote` for each model (dry run, then `--yes`) with its evaluation report or the owner's review.
- [ ] `fafnir forecast verify` clean; `forecast_run_gap` silent from 2001-01-02.

**A11.4 — The measurement report** ([#372](https://github.com/rtrimble13/fafnir/issues/372))
Labels: `op-forecasts`, `milestone:VM-A11`. RV16. Implements: ADR 0043. Blocked
by: A11.3.
- [ ] Bytes per security-date by dataset; store and backup-copy size; Postgres growth; load time per year; peak memory of norn and the loader.
- [ ] Each figure beside the sizing report's estimate, with any miss explained.

### VM-A12 issues

**A12.1 — `fafnir forecast nightly|status`, the script and the units** ([#373](https://github.com/rtrimble13/fafnir/issues/373))
Labels: `op-forecasts`, `milestone:VM-A12`. RV9. Implements: ADR 0043. Blocked
by: A7.2, A8.1, A10.2.
- [ ] The preflight and the seven steps; a night's origins in one `daily` run, provenance decided per origin by the loader; exit codes and statuses as listed; `forecast-nightly.json` with every field, and `forecast-nightly.jsonl`.
- [ ] `scripts/forecast_update.sh`, `fafnir-forecasts.{service,timer}.in` (23:10 ET, no jitter, `After=postgresql.service fafnir-dq.service`, `MemoryMax=2G`, `TimeoutStartSec=30min`), `install_timers.sh` and `crontab.example`.
- [ ] Tests on a fake norn: each status; a month-end refit night; a missed night caught up, its earlier origin `backfilled` and tonight's `live` in one run; `norn_config_mismatch`; a directory on the root filesystem refused (exit 2).

**A12.2 — Monitoring, the morning report and the runbooks** ([#374](https://github.com/rtrimble13/fafnir/issues/374))
Labels: `op-forecasts`, `milestone:VM-A12`. RV9. Implements: ADR 0043. Blocked
by: A12.1.
- [ ] `monitor.sh` `forecasts` section; `collect_facts.sh` `FORECASTS`; `nightly_report.sh` item.
- [ ] `operations.md`, "The nightly forecast step", with every runbook of [VM-A12](#runbooks-docoperationsmd-the-nightly-forecast-step); `releasing.md`, "Deploying norn".

**A12.3 — The `fafnir-forecasts` skill** ([#375](https://github.com/rtrimble13/fafnir/issues/375))
Labels: `op-forecasts`, `milestone:VM-A12`. RV12. Implements: ADR 0043. Blocked
by: A12.2.
- [ ] `.claude/skills/fafnir-forecasts/SKILL.md` with the standing rules, and `references/commands.md`, `daily-check.md`, `triage.md`.
- [ ] An agent, given only the skill, triages each status of A12.1's tests to the right runbook.

**A12.4 — Enable the nightly forecast timer** ([#376](https://github.com/rtrimble13/fafnir/issues/376))
Labels: `op-forecasts`, `milestone:VM-A12`, `owner:operator`. RV9. Implements:
ADR 0043. Blocked by: A11.3, A12.1–A12.3 released.
- [ ] Logical dump taken.
- [ ] `sudo scripts/install_timers.sh forecasts`; `systemctl list-timers fafnir-forecasts.timer` shows 23:10 ET.
- [ ] Ten consecutive clean sessions, one a month-end; an injected failure on a development host recovered by an agent with the skill.

### VM-A14 issues

**A14.1 — Phase A handover: dictionary, guide and traceability (G6)** ([#377](https://github.com/rtrimble13/fafnir/issues/377))
Labels: `op-forecasts`, `milestone:VM-A14`. RV8, RV11. Implements: —. Blocked
by: A11.4, A12.4.
- [ ] Data dictionary check passes against the deployed schema, including the five datasets and `mart.fn_bars_panel`.
- [ ] "Forecast data" guide; `architecture.md`, `index.md`; this roadmap's status column final; ADRs 0037–0044 *Accepted*.
- [ ] fafnir's traceability rows filled with evidence; a run reproduced from its manifest; the owner's G6 sign-off recorded.

### Phase B issues (created at GB)

**B0.1 — Phase B readiness and its ADRs**
Labels: `op-forecasts`, `milestone:VM-B0`. RV14. Blocked by: fu M9 in
production.
- [ ] fu M9 production and `duk factor` released at it; the reads Phase B needs measured.
- [ ] fafnir's storage ADR for VM-B1–B3 and the N-PORT ADR written and accepted; Phase A's pending targets rescored as a range.

**B1.1 — Storage and reads for F(h), factor-level state and the composed variance**
Labels: `op-forecasts`, `milestone:VM-B1`. RV1, RV3, RV13. Blocked by: B0.1.
- [ ] The tables B0.1's ADR decides, additive; `level = 'factor'` rows load without a migration.
- [ ] `duk forecast vol` composes x′F(h)x + s²(h) on read where fu covers the security, labelled, with the univariate series beside it; tests against norn's fixture.

**B4.1 — SEC N-PORT holdings as a fafnir source**
Labels: `op-forecasts`, `milestone:VM-B4`. RV2, RV17. Blocked by: B0.1.
- [x] Landing and core tables, point in time by acceptance date, CUSIP and ISIN resolved, each position's issuer named; additive migration (3.95.0, ADR 0045).
- [ ] `panel_holdings` with lineage; DQ checks (after the trial).
- [x] Fund identity map: each followed fund's `security_id` linked to its SEC series and class IDs, with dates; the unlinked counted (3.95.0). ETFs that have stopped trading join when the list does.
- [ ] One-quarter trial before the full load: ETFs linked, weight resolved per US-equity ETF and how many reach 95%, rows and bytes stored; recorded in the ADR and reviewed by the owner.

**B5.1 — ETF look-through storage and reads**
Labels: `op-forecasts`, `milestone:VM-B5`. RV1, RV13. Blocked by: B1.1, B4.1.
- [ ] Look-through exposures and covered weight stored per ETF and origin; refusal below 95% covered weight served as a flag; the returns-based cross-check readable.

### The dorq issues (to file in `rtrimble13/dorq`)

Filed by A10.2 on 2026-12-16 as dorq [#71](https://github.com/rtrimble13/dorq/issues/71)–[#75](https://github.com/rtrimble13/dorq/issues/75) (D1–D5, in order), label `op-forecasts`. Each
cites the S3 spike (memo Q4: dorq 0.18.0-dev at `fc8e382`, unchanged, 20 large
caps' EWMA(0.94) volatility series, 2015–2024, about 49.5k values) and asks for
no change to bar behaviour.

**D1 — Stale runs are not detected on point series**
Context: DQ5xx stale-value checks apply only to OHLCV input. On point series, 0
of 6 injected stale runs (ten repeated sessions) were found. Wrapping values as
fake bars found them but raised 33 false positives.
Acceptance:
- [ ] A stale-run check for point series, configurable minimum run length, reported once per run of repeats.
- [ ] On the S3 fixture with six injected runs of ten: all six found at warn or above, no new false positive at warn or above on the clean series.
- [ ] OHLCV behaviour unchanged (existing tests).

**D2 — A "complete" coverage mode for computed series**
Context: a computed series should have a value on every calendar session between
its first and last; a single missing session was reported at info only (p ≈ 0.31)
and reached error only by bending the coverage priors.
Acceptance:
- [ ] A config option declaring a series complete against its calendar; any missing session inside its span reported at error.
- [ ] Default behaviour unchanged; a test with one missing session in a complete series.

**D3 — The plausibility term should choose which side of an unpaired DQ202 era to rescale**
Context: one ×100 era of five ended on a real volatility jump; dorq proposed
rescaling the clean side.
Acceptance:
- [ ] For an unpaired scale-shift era, the side proposed for rescaling is the one whose rescaled values are more plausible under the series' model.
- [ ] The S3 case (era ending on a real jump) proposes the injected side; existing DQ202 tests pass.

**D4 — `--isolated` silently ignores `--config`**
Context: run with both, dorq applies defaults and says nothing.
Acceptance:
- [ ] Either `--config` is honoured under `--isolated`, or the combination is a usage error with a non-zero exit; never silent.
- [ ] A test of the chosen behaviour.

**D5 — One DQ108 finding per run of out-of-bounds values**
Context: a contiguous run of out-of-bounds values produces one finding per value,
which floods review of an era-level fault.
Acceptance:
- [ ] Consecutive out-of-bounds values in one series are one DQ108 finding, with the run's first and last dates and count in its detail.
- [ ] A test with a run of ten and two separate runs.

### A finding for the factor platform (information only)

**F1 — Parquet dictionary encoding costs about 40% on float columns** ([#378](https://github.com/rtrimble13/fafnir/issues/378))
Repository: `rtrimble13/fafnir`, for the factor effort. Labels: `op-forecasts`
(origin), no milestone: the factor platform's to triage. Not to be acted on by
this project (RV14).
Context: the S4 size pilot (memo Q5) wrote the same forecast panels with fu's
writer defaults and with dictionary encoding off and `BYTE_STREAM_SPLIT` on
float columns, zstd 3: 142 against 84 bytes per security-date (LEAN), 398
against 225 (FULL); zstd level 9 gained nothing over 3. The factor store's
float32 exposure and descriptor columns are likely to behave alike.
Acceptance (for whoever takes it up):
- [ ] One year of factor exposure files rewritten both ways in a scratch directory, sizes and read times recorded.
- [ ] A decision recorded by the factor platform (a fu writer change is a fu release, not a fafnir one).

## Later

Not part of this project's plan; recorded so they are not lost.

| Item | Depends on |
|---|---|
| Generalize the forecast and factor loaders, stores and checks into one artifact loader | the factor platform's M12, and both loaders stable in production |
| Revisit dorq's role: retire the two interim checks as D1 and D2 ship; reconsider whether an error-level dorq finding may block a promotion | dorq meeting its own cutover bar ([dorq-efficacy.md](dorq-efficacy.md)) |
| Port the stored `forecast_*` checks to dorq | dorq taking derived data into scope |
| Phase C's inputs served by vintage | the macro effort |
| Bitemporal prices, so a backfill sees prices as they were known | a warehouse decision of its own; a known limitation until then |
| EGARCH, forecast combinations, FHS, Nyblom, DCC (norn ADR 0003, decision 4) | norn; a new model version each |
