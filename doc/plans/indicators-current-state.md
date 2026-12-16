# Economic indicators: current state (Phase 0 survey)

- Status: **Phase 0 survey, read-only. Not a plan.** Written 2026-12-05 for Operation
  Fafnir: Economic Indicators. Its companion is the
  [decision brief](indicators-decision-brief.md), which uses these facts to frame
  Q1 to Q13 for the owner. Nothing here is decided.
- Every claim carries one of three labels:
  - **DOCUMENTED**: read in a repository at the commit named below (code, migration,
    ADR or document), or in a vendor's own published material;
  - **MEASURED**: observed by running something on 2026-12-05, from this session
    against the live fafnir HTTP API or the vendors' public sites;
  - **UNVERIFIED**: recalled or inferred, and not yet confirmed.
- What could not be measured, and why, is listed in
  [What is still unmeasured](#what-is-still-unmeasured).

## Contents

- [Commits surveyed](#commits-surveyed)
- [fafnir](#fafnir)
- [dismal](#dismal)
- [dorq](#dorq)
- [fu](#fu)
- [alpha-tango](#alpha-tango)
- [portable](#portable)
- [fit, arima-garch, and the legacy repositories](#fit-arima-garch-and-the-legacy-repositories)
- [Measurements](#measurements)
- [Corrections to the survey of 2026-12-05](#corrections-to-the-survey-of-2026-12-05)
- [What is still unmeasured](#what-is-still-unmeasured)

## Commits surveyed

Every repository was at `origin/main`.

| Repository | Commit | Version | Agent instructions |
|---|---|---|---|
| fafnir | `a59a1e5` (2026-12-05) | 3.22.3 on `main`; **the host serves 3.22.1** (MEASURED, `/v1/reads`) | No `CLAUDE.md`. `doc/agent.md`, `doc/releasing.md`, two skills under `.claude/skills/` |
| dismal | `ae52e2a` (2026-10-27) | none: taken from git tags by hatch-vcs, and **the repository has no tags**, so an install reports `0.0.1.dev4` | No `CLAUDE.md`, no `CONTRIBUTING.md`; `docs/development.md` |
| dorq | `fc8e382` (2026-11-25) | 0.18.0 (`CMakeLists.txt:16`) | No `CLAUDE.md`; `CONTRIBUTING.md` |
| fu | `dc76bc6` (2026-12-04) | 0.8.0 | `CLAUDE.md` |
| alpha-tango | `716c265` (2026-12-05) | per skill | No `CLAUDE.md`; `CONTRIBUTING.md`, `docs/authoring-skills.md` |
| portable | `4af3c27` (2026-12-05) | per `src/portable_core/__init__.py` | `CLAUDE.md` |
| fit | `f1898b0` (2026-11-29) | 0.7.0 | `CONTRIBUTING.md`; cloned read-only at the owner's request |
| arima-garch | `493d6c9` (2026-06-18) | from a `vX.Y.Z` tag (`docs/versioning.md`) | `CONTRIBUTING.md`, `.claude/skills/` (`pr-review`, `project-review`); cloned read-only at the owner's request |

## fafnir

### The layers and the patterns to reuse (DOCUMENTED)

| Claim | Evidence | Label |
|---|---|---|
| `landing` → `core` → `mart`; `mart` is the read seam, by definer-rights views | ADR 0009 §Decision | DOCUMENTED |
| Vendor code lives in `fafnir.sources` and imports nothing from the warehouse; a test enforces it | ADR 0017 §1; `test/fafnir/test_sources_boundary.py` | DOCUMENTED |
| Every fact row carries `source`; `fred` is already a value | ADR 0015 §1 | DOCUMENTED |
| Bulk reads carry a lineage block | ADR 0025; `duk.datasource.db._lineage` (`src/duk/datasource/panels.py:24`) | DOCUMENTED, and MEASURED on the `rates` read (below) |
| The HTTP API serves `duk.datasource.db.SERVED_READS` by name, behind API keys | ADR 0021; `src/fafnir_api/app.py:1-30` | DOCUMENTED; 41 reads MEASURED on the host |
| MCP has two profiles, `read` (default) and `ops` | `src/fafnir_mcp/__init__.py:32-34`; `server.py:121,519`; `test/fafnir_mcp/test_profiles.py` | DOCUMENTED |
| Production mutations stay on the CLI and are the operator's | ADR 0010 | DOCUMENTED |
| Every version on `main` is a release | ADR 0022 (amends 0011) | DOCUMENTED |
| A docs gate fails a PR that changes `src/`, `sql/`, `scripts/` or `etc/` and touches no doc, unless labelled `no-docs-needed` | `scripts/check_docs_touched.py` | DOCUMENTED |
| On-host skills `fafnir-dba` and `fafnir-factors` | `.claude/skills/` | DOCUMENTED |
| DOCUMENTED and UNVERIFIED labels for vendor mechanics | `doc/extending.md:34` | DOCUMENTED |
| `RunLog`, watermarks and `land_payload` | `src/fafnir/ingest/runlog.py`; `repository.py:6365` | DOCUMENTED |
| Next free numbers on `main` | migrations to `0055`, so `0056`; ADRs to `0030`, so `0031` | DOCUMENTED (to be claimed at merge, not now) |
| Labels in use | `area:*` (incl. `area:dq`, `area:mart`, `area:ops`, `area:duk-mcp`), `type:*` (incl. `type:adr`, `type:gate`, `type:schema`), `owner:operator`, `owner:claude-code`, `size:S/M/L`, `vendor:fred`, `critical-path`, `optional`, `no-docs-needed`, `allow-migration-patch` | MEASURED (`gh api …/labels`) |

**`land_payload` writes only to `landing.fmp_raw`** (`repository.py:6365-6395`), a
JSONB table named for FMP. Five FMP loaders use it. EDGAR has its own
`landing.edgar_filing_header` (migration 0052). DOCUMENTED.

### The economic series as they stand (ADR 0027, migration 0050)

| Claim in the survey | What is there | Label |
|---|---|---|
| `core.economic_series`, one row per series | Columns `series_id, source, series_code, title, units, frequency, quote_convention, tenor_months, yc_tenor, is_risk_free, created_at, updated_at`; unique `(source, series_code)`; at most one risk-free row; a unique `yc_tenor` | DOCUMENTED (`0050…up.sql:281-307`) |
| `core.economic_observation` keyed `(series_id, obs_date, vintage_date)` with `vintage_source` `observed`/`estimated` | Yes. `vintage_date` is a **DATE**, and `CHECK (vintage_date >= obs_date)`. There is **no landing reference and no release reference** on the row: lineage stops at `ingestion_run_id` | DOCUMENTED (`:374-389`) |
| `mart.v_treasury_rate*`, `fn_treasury_rate_as_of`, `fn_risk_free` | Yes, plus `v_treasury_rate_state` for lineage | DOCUMENTED |
| `fafnir.sources.fred` runs `dismal fred data … --raw` | `dismal fred data <CODE> --format json --raw [--start] [--end] [--meta]`; maps dismal's exit codes (2, 3, 4, 5, 7) to fafnir errors | DOCUMENTED (`sources/fred.py:1-246`) |
| `fafnir ingest rates` | `fafnir.ingest.rates.load_rates`: a series' failure leaves the others; per-series transaction; watermark = the date every series reached; `--dry-run` writes nothing, not even a run | DOCUMENTED |
| DQ checks `rate_gap`, `rate_out_of_range`, `rate_stale`, `rate_rejected` | Yes (`dq/checks.py:1802-2006`; `rate_rejected` written by the loader) | DOCUMENTED |
| `duk yc -S db` | Yes, with `--as-of` (warehouse only) | DOCUMENTED (`duk/cli.py:1282-1420`) |
| 12 Treasury series, backfilled on the host as of 2026-12-05 | `core.economic_observation` holds **165,983 rows**, last loaded 2026-12-05 04:19 UTC, run 1904 | MEASURED (lineage block of the `rates` read) |
| The nightly step | `upkeep fafnir ingest rates` in `scripts/daily_update.sh:236-242`, after the vendor night and before classification | DOCUMENTED |
| MCP tool | `treasury_rates` in the `read` profile (`server.py:326`) | DOCUMENTED |

**The four collisions named in the survey are real. There are three more.**

1. `ck_economic_series_convention` allows only `bank_discount_act360` and
   `cmt_bond_equivalent`, and every column comment assumes daily percent. DOCUMENTED.
2. The ADR 0027 amendment §3 puts series rows in migrations. DOCUMENTED.
3. The `estimated` rule (next weekday after `obs_date`) fits H.15 only. It is already
   one day early on holidays: the host dates 2026-11-25's rates 2026-11-26,
   Thanksgiving (MEASURED, `treasury_rates` read). For monthly series it would put
   PAYEMS for November on 2 November, about five weeks before it was published
   (see [Measurements](#measurements)).
4. The three `mart.v_treasury_rate*` views filter on `quote_convention`. DOCUMENTED.
5. **New: the rate DQ checks are not scoped to rates.** `_RATE_LATEST` reads every row
   of `core.economic_observation` for every series (`checks.py:1827-1833`), and
   `rate_stale` joins every series. A monthly series added to the table would raise
   a `rate_gap` for every session between observations, a `rate_out_of_range` for
   any value outside −1 to 25 (PAYEMS is about 159,000), and a `rate_stale` five
   sessions after each release. DOCUMENTED.
6. **New: the rates loader would refuse it.** `load_rates` loads every `fred` row of
   `core.economic_series` (`repo.economic_series(db, SOURCE, …)`), and
   `_check_description` refuses a series whose units are not percent or whose
   frequency is not daily, with `HARD_RANGE` −10 to 100. A macro row would fail the
   nightly `ingest rates` step every night. DOCUMENTED (`ingest/rates.py`).
7. **New: no landing payload.** The rates loader writes no `landing` row: the
   ingestion run records the dismal version and parameters, not what FRED sent.
   EI-R4 asks for the landing payload. DOCUMENTED.

The regression guard (`fn_risk_free`, `duk yc` and the rate checks unchanged) is
therefore not only a guard on views: items 5 and 6 must be scoped before any
non-Treasury row can exist in these tables.

Issue **#318** was a fourth instance of the calendar problem: `rate_gap` flagged MLK
Day 1990–97, a bond-market holiday the NYSE traded. FIXED in 3.49.1: MLK Day is in
`checks.RATE_BOND_HOLIDAYS`, which `rate_gap` and `rate_stale` both set aside.

### `duk` (DOCUMENTED)

- Commands: `ph`, `mc`, `yc`, `ls`, `fs`, `fa`, `sc`, `th`, `ca`, `tc`, `panel`,
  `factor …`, `rc`, `ti …` (`duk/cli.py`). `ti` is the technical-indicator group
  (`:5022`). The global `-S` takes `db`, `fmp`, `sharadar`, `live` (`:388-395`).
  There is no `fred`, `bls` or `bea` source; `-S` names vendors that `duk` calls
  itself.
- Remote reads: `FAFNIR_API_URL` and `FAFNIR_API_KEY` (`duk/config.py:77-105`)
  route library reads to the HTTP API.
- `panel_rates` (`duk/datasource/panels.py:647`) converts `rate_pct` and
  `rf_return` to `float64` in the Parquet table. The JSON read keeps decimals
  (`{"$dec": "4.22"}`, MEASURED).
- The `duk` installed in this session's environment is fafnir v3.2.0 (MEASURED).
  It is older than every feature discussed here and was not used.

### The lineage block, measured

The `rates` read on 2026-12-05 returned (MEASURED):

```json
{"read": "rates",
 "relations": ["mart.fn_risk_free", "mart.v_treasury_rate_vintage",
               "mart.v_treasury_rate_state", "ref.trading_calendar"],
 "sources": [{"relation": "core.economic_observation",
              "max_ingestion_run_id": 1904,
              "latest_loaded_at": "2026-12-05T04:19:25.218876+00:00",
              "observations": 165983}],
 "read_at": "…", "fafnir_version": "3.22.1", "args": {…}}
```

It names a run, not a payload or a release. An indicator panel needs at least that,
per series.

### Documents that are stale (DOCUMENTED; not changed in Phase 0)

- `doc/extending.md:13`: "Other series not planned" (the row this project changes),
  and the first load "is an operator step" (it has run).
- `doc/extending.md:14` and the master roadmap's status line: the factor platform is
  "not started" / "planning set awaiting approval", while fu has shipped M1 to M10.
  This belongs to the factor platform, which this project does not edit (§4).
- `doc/data_dictionary.md:56`: the economic tables are "12; not loaded yet".

### The host (DOCUMENTED, from `factor-platform-sizing.md`, measured there 2026-12-02)

| Volume | Size | Used | After the factor platform's first model |
|---|---|---|---|
| Data `/mnt/fafnir-data` | 79 GB | 31 GB | about 42 to 47 GB |
| Backup `/var/backups/fafnir` | 79 GB | 47 GB (14 dumps of about 3.4 GB) | about 60 to 65 GB; grow to about 120 GB within a year |
| Root | 38 GB | 28 GB (79%) | plus about 1 GB; "clear space before M10" |

Database 29 GB; a narrow fact row costs about 171 bytes with its index; a compressed
dump is about 12% of the database. Host memory: the report asks for a rescale to
8 GB. Whether the rescale and the backup growth have happened is not recorded in the
repository: UNVERIFIED.

## dismal

| Claim in the survey | Finding | Label |
|---|---|---|
| One CLI and library for FRED, BLS and BEA, replacing `fred`, `bls`, `bea` | README:45-48; ADR 0010 ("archived and deleted after the port") | DOCUMENTED |
| `FREDClient.observations()` accepts `realtime_start`, `realtime_end`, `output_type` | Yes (`fred/client.py:252-266`), paging 100,000 rows. **But** `Observation.from_api` reads only `date` and `value` (`fred/models.py:55-66`); with `output_type` 2 to 4 FRED names value columns by vintage (`PAYEMS_20240202`), which would read as null. The test fake always answers `output_type: 1` (`tests/fred/conftest.py:436`) | DOCUMENTED; the null behaviour UNVERIFIED |
| `vintage_dates()` and `release_dates()` exist | Yes (`client.py:418`, `:476`). `release_dates` calls `/releases/dates` (all releases), not `/release/dates`. **Nothing maps a series to its release** (`/series/release` is not wrapped) | DOCUMENTED |
| The CLI exposes only `--as-of` | Yes: `--as-of` sets start = end (ADR 0018:27-29); no realtime range, no `output_type`. `releases dates --days N` is relative to the wall clock (`client.py:547`) with no `--start`/`--end` and no per-release filter | DOCUMENTED |
| `--raw` is "the API-shaped document" | It is dismal's own re-serialisation (`models.py:184-198`): `{params, messages, series:[{series_id, info?, count, observations:[{realtime_start, realtime_end, date, value}]}]}`, value as FRED's text. The response metadata is dropped. Non-raw records hold `value` as a Python float (`records.py:50`) | DOCUMENTED |
| BLS and BEA serve current values only | BLS v2 (`bls/config.py:25`), 50 series, 20 years, 500 requests a day keyed; 25/10/25 keyless (`bls/client.py:51-52`). BEA: 100 requests, 100 MB, 30 errors a minute, an hour's block beyond (`bea/client.py:16-17,62-64`); key required. Both "current vintage" (practitioners' guides) | DOCUMENTED; quotas against the live services UNVERIFIED |
| `dismal doctor` | Key present and well-formed, one live request per source; non-zero when unhealthy, 7 when FRED has no key (`cli/__init__.py:319-340`) | DOCUMENTED |
| Catalogue | A curated search catalogue: 154 FRED series (`fred/data/series_catalog.json`), 130 BLS, 77 BEA tables. It drives search, not loads (`docs/development.md:160-244`) | DOCUMENTED |
| ADR series, release process | ADRs 0001 to 0020 (next 0021; FRED decisions carry a `FRED:` prefix). **Releases are cut by hand** (`docs/releasing.md:16-52`), not on every merge, and none has been cut | DOCUMENTED |
| Contract tests | None. Shapes are asserted ad hoc in CLI tests (`test_cli.py:158,165-180`) | DOCUMENTED |
| Keys | From the environment only, `<SRC>_API_KEY` (ADR 0003) | DOCUMENTED |
| Labels | GitHub's defaults only | DOCUMENTED |

**Consequence:** fafnir "pins the `dismal` version it needs" (survey §6) cannot be
done today: there is no version to pin. Q13 has to settle how a dismal release is
made before fafnir can depend on a new mode.

## dorq

| Claim | Finding | Label |
|---|---|---|
| Bayesian DQ linter in C++ | README:5; C++20; closed-form core (ADR 0002) | DOCUMENTED |
| Point series on log or difference scale, with bounds (DQ108) | DQ108 `out-of-bounds`: deterministic, error severity, `[integrity] bounds`, no default; transforms `log`, `diff`, `auto` (`doc/checks/DQ108.md`, `DQ201.md:193-202`) | DOCUMENTED |
| Daily to annual frequencies | `frequency = auto|daily|weekly|monthly|quarterly|annual|irregular` (`doc/configuration.md:74`) | DOCUMENTED |
| Runs in shadow in fafnir | For prices (and statements in progress): `fafnir.dq.dorq` exports `core.daily_price` by `COPY`, runs `dorq check --format fafnir`, writes JSONL to a shadow directory | DOCUMENTED |
| dorq stays general-purpose | Written as the efficacy plan's rule (`dorq-efficacy-plan.md:29-36`, §5) and ADR 0001's aim. In practice dorq ships `--format fafnir` and `priors/fafnir.toml` | DOCUMENTED |
| Revisions | **No point-series vintage concept.** Vintages exist only for statements (`version_no`, `known_from`: DQ931, DQ932, DQ951). The efficacy plan's DE-22 (per-bar `known_from`) and DE-31 (compare like vintages) are open | DOCUMENTED |

Checks that apply to a monthly or quarterly point series: DQ102, 103, 104, 106,
108, 201, 202, 205 and 209 (positive series only), and DQ305 `frequency-gap`.
DQ301 to 304 are daily only. The price model is not gated by frequency, but no
document says it is calibrated below daily. DOCUMENTED; its calibration on macro
series UNVERIFIED.

Plan items are `DR-xxxx` (development plan) and `DE-xx` (efficacy plan), and the PR
template asks for one. Every version on `main` is a release (ADR 0008).

## fu

| Claim | Finding | Label |
|---|---|---|
| Two layers; `regression` imports nothing from fu | `regression.py:1-4,27-32`; enforced by `tests/test_stubs.py:33-42` | DOCUMENTED |
| What the generic layer has | `variance_inflation_factors`, `condition_number`, `breusch_pagan`, `ljung_box`, `autocorrelation`, `influence`, all WLS-weighted. **No** public OLS, HAC/Newey–West (deferred: ADR 0007 decision 7; ROADMAP "Later"), AR(1) fit, ADF or KPSS | DOCUMENTED |
| Reads only through `duk`, only in `fu.data` | It imports `duk.datasource.panels` as a library, not the CLI; `test_stubs.py:45-59`. `MIN_FAFNIR = 3.20.0`. The only economic read is `rates` (DTB3) | DOCUMENTED |
| Leakage test | `tests/test_golden.py:165-260`: everything after `CUT = 2020-04-30` is perturbed (prices, statements by `known_from`, a restated pre-cut period, classification, rates, filings, a delisting) and outputs at or before t must be bit-identical; `test_run.py:487` end to end | DOCUMENTED |
| Never writes a database; published version immutable | ADR 0006 decision 6; ADR 0009 decision 3 | DOCUMENTED |
| Time-series machinery | The model is cross-sectional; time-series models were rejected (ADR 0002). The only time-series regression is the `beta` descriptor. `fu.analysis` has attribution, risk decomposition, exposures and candidate evaluation (IC, rank IC, decay, quantile spreads). No macro betas, no predictive regressions | DOCUMENTED |
| Roadmap | Milestone ids are the factor platform's master ids; R1 to R16; M9 (backfill) and M12 (docs) not started | DOCUMENTED |

`docs/methodology.md:34` still calls the risk-free rate a "daily simple return",
which ADR 0027's amendment replaced with the bill's holding return. Factor-platform
documentation; noted, not changed. ADRs 0001 to 0010 (next 0011). No labels.

## alpha-tango

| Claim | Finding | Label |
|---|---|---|
| `macro-research` planned with `economic-dashboard` and `recession-indicators` | `docs/roadmap.md:20`, exactly those two; "current conditions from FRED/BLS/BEA with vintages" | DOCUMENTED |
| `equity-screening` has a top-down mode that wants macro tilts | **Planned (0.3), "once fafnir has group views"** (`SKILL.md:19`), not built. Roadmap :49: tilts are computed (e.g. sector sensitivity to rates) or registered as assumptions, "never asserted from memory"; a full regime analysis "belongs to a future `macro-research` skill" | DOCUMENTED (planned, not built) |
| `fixed-income` planned | `treasury-curve`, `corporate-bond-relative-value`, `credit-analysis` (`roadmap.md:19`); `fit` takes curve work from `duk yc` (:185, :198) | DOCUMENTED |
| Data path | fafnir MCP `read` profile, `duk` as fallback; never SQL or a vendor (ADR 0002 §2). **The macro path today is the `dismal` CLI directly** (`equity-valuation/references/02-data-sources.md:24,110`) | DOCUMENTED |
| Rules | "Evidence or nothing … never facts from memory" (`authoring-skills.md:92,105`) | DOCUMENTED |
| ADRs | One repository-wide log; 0001 and 0002 exist (next 0003); ADR 0002 is the model for a domain's first ADR | DOCUMENTED |
| Release | Per-skill SemVer and changelog, `check-versions` in CI, tags `<skill>-v<version>` on merge | DOCUMENTED |
| Labels | `skill-problem`, `skill-proposal` (issue forms) | DOCUMENTED |

## portable

| Claim | Finding | Label |
|---|---|---|
| v0.3 `po` needs expected returns and a covariance matrix | Covariance yes (`roadmap.md:297-302`). Expected returns are in ADR 0061 §3 (`:133-138`): historical, equilibrium (π = δΣw), Black–Litterman views, or supplied. **No CMA or macro source is named anywhere** | DOCUMENTED (partly as surveyed) |
| v0.4 `risky` needs macro scenarios | **Not as worded.** v0.4 (`roadmap.md:324-326`) lists stress testing and historical replays, VaR and CVaR, greeks, duration; "macro" appears nowhere in the roadmap or the ADRs | DOCUMENTED (survey claim refuted) |
| ADR 0058's precedent | §1 (`:69-73`) estimates nothing; §2 (`:75-89`) every read in `providers/fafnir.py`, a `duk -S db … --json --exact`; a missing capability is added to `duk` in fafnir | DOCUMENTED |
| Rates | `providers/fafnir.py:850-935` `risk_free_rate()` runs `duk -S live yc` (FMP), and nothing in `src/` calls it. `pert risk` uses a BIL index built by `bmk` (ADR 0051 §3), and ADR 0051:164-166 says "fafnir has none" (a T-bill yield): stale since ADR 0027 | DOCUMENTED |
| Next ADR, labels | 0062; `area:core|pt|pert|po|risky|cpp|data|docs` (`roadmap.md:4-5`) | DOCUMENTED |

## fit, arima-garch, and the legacy repositories

- **fit** (`rtrimble13/fit`, added to the session at the owner's request; not in the
  survey's list). A C++ fixed-income toolkit at 0.7.0, reading plain CSV curves; no
  reference to `duk`, fafnir or dismal in its README or docs. Its roadmap names
  inflation-linked bonds with "index ratio with lag and interpolation"
  (`docs/ROADMAP.md:153`), a file-based scenario library (`:171`) and bill
  conventions (`:148`). alpha-tango's roadmap expects it to take over curve work
  from `duk yc`. A possible later consumer of NSA CPI and of the Treasury curve; no
  coupling today. DOCUMENTED.
- **arima-garch** (`rtrimble13/arima-garch`, added at the owner's request "to include
  in the work effort as appropriate"). A C++20 library and CLI, with a Python
  visualisation package (`ag-viz`), that fits, forecasts and simulates univariate
  ARIMA-GARCH models from CSV input (`README.md`, `docs/file_formats.md`). It has no
  reference to `duk`, fafnir or dismal. **Exogenous variables are a listed future
  enhancement** (`docs/cli.md:457`), not a feature. It is the natural engine of the
  return and volatility forecasting effort that §1 says is not yet in flight, and so the
  future consumer §4 asks the panels to be designed for: an ARIMAX or GARCH-X model would
  read the session-aligned panel, with its age column, as regressors known at t−1.
  Nothing in this project changes it (EI-R15: no forecasting models). DOCUMENTED.
- `rtrimble13/duk`, `fred`, `bls`, `bea`: not in this session, and not reachable
  through its GitHub access. dismal's ADR 0010 records the three vendor repositories
  as "archived and deleted after the port". `src/duk` in fafnir is the live `duk`.
  Whether the GitHub repositories still exist: UNVERIFIED (Q12).

## Measurements

Taken 2026-12-05 from this session. FRED's API needs a key, which this session does
not have, so the vintage history was read from ALFRED's public download pages, which
need none (`alfred.stlouisfed.org/series/downloaddata?seid=…` lists the vintage dates;
`alfred.stlouisfed.org/graph/alfredgraph.csv?id=S,S,…&vintage_date=d1,d2,…` returns
the series as published on each date, **at most 12 vintages a request**, MEASURED).
That is a website, not an API with a contract: it is good for measuring and not a
loader's source. The scripts are reproducible and are not committed: they hold no
data.

### Reachability (MEASURED)

| Host | From this session | Note |
|---|---|---|
| `fafnir.turningbull.com` (the HTTP API) | 200; 41 reads; version 3.22.1 | key name `claude-cloud` |
| `api.stlouisfed.org` | 400 without a key | the FRED API needs `api_key` in the query string |
| `alfred.stlouisfed.org`, `fred.stlouisfed.org` | 200 | public download pages |
| `api.bls.gov` (v2, keyless) | "daily threshold … has been reached" on the first request | the keyless quota is per address |
| `apps.bea.gov` | 200 with an empty body without a key | |
| `www.philadelphiafed.org` | 200; the Real-Time Data Set page exists | its files were not read |

The vendor hosts were added to this session's network on 2026-12-05 for this survey.

### Vintage counts and representation (Q5, Q8)

All vintages of four series, downloaded from ALFRED, counted as full snapshots (every
observation in every vintage) and as change-only rows (an observation whose value is new
or differs from its previous vintage: ALFRED's realtime periods).

| Series | Vintages | First vintage | Observations now | Snapshot rows | Change-only rows | Rows per observation | Observations ever revised | Most revisions of one observation | Median days from `obs_date` to first release |
|---|---|---|---|---|---|---|---|---|---|
| PAYEMS | 862 | 1955-05-06 | 1,055 | 528,176 | 13,697 | 13.0 | 1,054 | 23 | 35 |
| GDPC1 | 421 | 1991-12-04 | 319 | 102,737 | 4,190 | 13.1 | 319 | 19 | 120 |
| ICSA | 909 | 2009-05-28 | 3,126 | 2,423,312 | 7,811 | 2.5 | 1,120 | 9 | 5 |
| T10Y3M | 3,174 | 2014-01-27 | 11,233 | 30,569,579 | 11,236 | 1.0 | 2 | 1 | 0 |

Reading the table:

- Every GDPC1 observation has been revised, up to 19 times: chain re-basing restates the
  whole history. PAYEMS likewise (benchmark revisions every February).
- The median lag is from FRED's `obs_date`, which is the first day of the period for
  monthly and quarterly series and the week's Saturday for ICSA. PAYEMS at 35 days is the
  first Friday of the next month; GDPC1 at 120 days is the advance estimate about 30
  days after the quarter ends.
- **ALFRED dates a daily spread on its own observation day**: T10Y3M's median lag is
  0 days (90th percentile 1). Its `realtime_start` cannot be read as "public before the
  session opened", which is why a value is used only from the next session (Q8).
- Values in the first vintage of a series carry its whole back history as known on that
  date, already revised: ICSA's first vintage (2009-05-28) holds values back to 1967.

### The candidate inventory (Q2)

68 ids were checked on FRED and ALFRED. The table of the 41 proposed, with each one's
span, vintage coverage and measured lead or lag at NBER turning points, is in the
[decision brief](indicators-decision-brief.md#the-candidate-inventory). Findings that
change the seed list (MEASURED):

| Id | Finding |
|---|---|
| `BAMLH0A0HYM2` (ICE high-yield OAS) | FRED holds it from 2023-12-05 only: three years, and so do its vintages |
| `SP500` | ten years on FRED (from 2016-12-05), and no ALFRED vintage list |
| `USALOLITONOSTSAM` (OECD CLI, seed id) | ended 2024-01; `USALOLITOAASTSAM` is current |
| `AMDMNO` | not a FRED id |
| `USSLIND` (Philadelphia Fed leading index) | ended 2020-02 |
| ALFRED coverage | begins 2009 to 2014 for ICSA, IC4WSA, NFCI, CFNAI, USPHCI, W875RX1, CMRMTSPL, M2REAL, the daily spreads and BAA10Y; 1955 to 1972 for PAYEMS, AWHMAN, HOUST, UNRATE, UEMPMEAN, INDPRO (1927) |
| Treasury rates | ALFRED holds vintages of DGS10, DGS3MO and DTB3 from 2005-06-28 (5,164 vintages). fafnir dated every pre-2026 Treasury vintage by rule (`estimated`). Replacing them would change `fn_risk_free`, which guardrail 10 forbids: noted, not proposed |
| NBER dates | from `USREC`: peaks 1948-11 … 2020-02 (12), troughs 1949-10 … 2020-04 (12) |

## Corrections to the survey of 2026-12-05

| Survey claim | Correction |
|---|---|
| "fafnir pins the `dismal` version it needs" | dismal has no release; nothing can be pinned yet |
| dismal's `--raw` is the API's document | It is a re-serialisation that drops the response metadata |
| `equity-screening` has a top-down mode | It is planned for 0.3, not built |
| portable v0.4 needs macro scenarios | The roadmap does not say so; it is a proposal, not a need on record |
| The rate DQ checks only need to keep returning the same results | They are unscoped and would misfire on any non-rate series; they need scoping, not only a regression test |
| fafnir's legacy `duk` repository | Unreachable from this session; status unconfirmed |
| fu reads by running `duk` | It imports `duk`'s library (`duk.datasource.panels`), as ADR 0025 decided |

## What is still unmeasured

| Item | Why not | Who can |
|---|---|---|
| FRED API behaviour: `realtime_start/end` over the full range, `output_type`, the vintage-dates limit per request, the current 120-a-minute quota | No FRED API key in this session (the API answers 400 without one) | A session with `FRED_API_KEY`, or the operator with `dismal` on the host |
| BLS v2 behaviour and quota | The keyless lane answered "daily threshold … reached" on the first request: the keyless quota is per address, and this session's address is shared (MEASURED) | A session with `BLS_API_KEY` |
| BEA | The API returns an empty body without a key (MEASURED) | A session with `BEA_API_KEY` |
| Host disk, memory and root free space today | No host access from this session | The operator: `df -h`, `free -m`, `fafnir status` |
| Landing size of a real dismal payload | dismal could not reach FRED from here | The operator, in the backfill pilot |
| fafnir's on-disk row cost for the new shape | No database here | The operator, in the backfill pilot |
