# Extending Fafnir

Fafnir is built to grow. This guide covers the roadmap and the patterns to add new
sources, tables, and consumers.

## Roadmap

| Milestone | Adds | Status |
|---|---|---|
| **Initial release** | security master, daily OHLCV, corporate actions, dual-mode duk | ✅ shipped |
| **Sharadar** | permaticker identity, dead-issuer history from 1998, corrections to FMP history, nightly feed; `duk -S sharadar` | ✅ the primary vendor since 2026-10-22 — [plan](plans/sharadar-adoption.md); its close-out is #131 |
| **Fundamentals** | bitemporal statements on Sharadar SF1, point-in-time panel; derived metrics; `duk fs` / `fa` | ✅ shipped — [guide](fundamentals.md); the production load is #92 |
| **Economic series** | FRED, BLS, BEA time series; treasury curve for `duk yc` (db) | Treasury rates from FRED: built in v3.14.0 (migration 0050, `fafnir ingest rates`, `duk yc -S db`; [ADR 0027](adr/0027-treasury-rates-from-fred.md), milestone M0a of the factor platform), and backfilled on the host (run 1904). **Economic indicators** (leading, coincident and lagging panels with every vintage, three composites, a regime probability; `duk macro`): ✅ built — the registry (EI-2, migration 0057), the loader and backfill (EI-3), the point-in-time reads (EI-4), the DQ checks with dorq in shadow (EI-5), `duk macro`, the API and MCP (EI-6), the composites (EI-13, migration 0062) and the regime tables and reads (EI-14, migration 0065); the 26 core series, 2 labels and 3 inputs loaded in production with every ALFRED vintage (2026-12-12, #344) and loaded nightly (EI-9). Open: EI-9's three clean nights, the regime model's first version, and the Phase 3 validation ([validation](indicators/validation.md), #351) — [guide](indicators.md), [master roadmap](plans/operation-fafnir-indicators-master-roadmap.md), [fafnir's roadmap](plans/indicators-roadmap.md), [catalogue](indicators/catalogue.md), ADRs 0031–0036 |
| **TIPS** | terms, reference CPI, index ratios, prices and real yields of inflation-protected Treasuries, for a ladder held to maturity | built, not loaded yet: migration 0078, `fafnir ingest tips`, `tips-estimates` and `tips-prices`, `duk tips`; [ADR 0046](adr/0046-tips-reference-data-and-prices.md) (LP-5) |
| **Factor platform** | a Barra-style daily factor model computed by `fu`: treasury rates, point-in-time industry history, bulk panel reads, a `factor` schema and Parquet store, a loader, `duk factor`, nightly automation | ✅ built — the inputs, the `factor` schema (migration 0049), the loader, `duk factor` and the nightly step; `us_equity_v1` version 4 loaded for 1999 to 2026 (2026-12-27, on repaired prices). Open: the owner's review of its new diagnostics, production and the nightly ([validation](factors/validation.md), #512) — [guide](factors.md), [master roadmap](plans/operation-fafnir-master-roadmap.md), [fafnir's roadmap](plans/factor-platform-roadmap.md), ADRs 0023–0030 |
| **Forecasts** | return and volatility estimates and forecasts computed by `norn`, scored against their benchmarks: a `panel_bars` read, a `forecast` schema and Parquet store area, a loader, `duk forecast`, output DQ, nightly automation | built, no forecasts loaded yet — the planning set approved (G1, 2026-12-06), the engine cross-checked (G2, 2026-12-07), all eleven `duk forecast` commands built (3.84.0). Open: the pilot (G3), which waits for `duk forecast` live on the host (#365) and the dorq forecast profile (#368) — [master roadmap](plans/operation-fafnir-forecasts-master-roadmap.md), ADRs 0037–0044 |
| **MCP server** | agentic read access over `mart`, plus an on-host ops tier | ✅ shipped |
| **Intraday** | `core.intraday_bar` (TIMESTAMPTZ) | planned |

## Adding a new data source

1. **Client.** Add `src/fafnir/sources/<name>.py` subclassing `BaseSource`
   (`sources/base.py`) — you inherit throttling, retry/backoff, bandwidth
   metering and secret redaction. Implement domain methods returning parsed
   payloads. Add its API key to `FafnirConfig`, from the environment, and have the
   loader pass it to the client, as `SharadarClient(api_key, …)` takes its key.

   `sources/sharadar.py` is the worked example:
   - **Endpoints as class constants** (`T_SEP`, `T_TICKERS`, ...), so a correction
     is one line.
   - **The key masked by value.** The client sets `self._secrets = (api_key,)`, and
     `BaseSource` masks that value in everything it logs or raises, on top of the
     `api_key=` pattern `redact_secrets` already knows. A key echoed in an error
     body, a header or a dict's repr has no `param=` in front of it.
   - **Every API mechanic labelled by its evidence** in the module docstring:
     `DOCUMENTED` (the vendor says so) or `UNVERIFIED` (nobody does yet), each one
     a probe item, with the base URL overridable from config. The repository
     adopts an endpoint on a probe's evidence, not its documentation (ADR 0007).
   - **The key in a header, not the URL**, where the vendor allows it
     (`x-api-key`): requests renders URLs into its exceptions, and a URL with no
     key cannot leak one. Never forward that header to a redirect's host: the
     bulk download follows its 302 by hand, without the key.
   - **A key that never touches the rc file** when it is the warehouse's primary
     feed: `FafnirConfig.sharadar_api_key` reads `SHARADAR_API_KEY` only.
   - **A `fafnir source ping --vendor <name>`** that makes one request and writes
     nothing, so an operator can check the key and the endpoint before any load.
   - **Nothing from the warehouse.** A module in `sources/` imports the standard
     library, `requests`, `fafnir.logging_config` and other `sources` modules only
     ([ADR 0017](adr/0017-vendor-access-is-one-library-not-a-distribution-per-vendor.md));
     `test/fafnir/test_sources_boundary.py` fails on anything else. What needs the
     database -- a probe that uses the loader's validation, a reader that looks a
     file up in a ledger, a report over `core` -- lives in `ingest/` beside the
     loader (`ingest/fmp_probe.py`, `ingest/sharadar_ledger.py`,
     `ingest/vendor_gaps.py` are the three that moved). `duk -S <name>` is an
     adapter over the same client, never a second one.
2. **Schema.** Add a migration `sql/migrations/NNNN_<name>.up.sql` (+ `.down.sql`)
   for the new tables. A vendor time series fits a tidy shape, as the economic
   series would have:
   `core.economic_series(series_id, source, title, units, frequency, seasonal_adj)`
   and `core.economic_observation(series_id, obs_date, value, vintage_date, loaded_at)`
   — note `vintage_date` for point-in-time (ALFRED-style) revisions.
3. **Loader.** Add `src/fafnir/ingest/<name>.py` using `RunLog`, `land_payload`,
   watermarks, and key-based upserts — mirror `ingest/daily_price.py`.
4. **CLI.** Add an `ingest <name>` subcommand in `fafnir/cli.py`.
5. **Tests.** Unit-test validation; integration-test idempotency + a point-in-time
   read.

## Adding fundamentals (bitemporal)

> **Shipped in v3.0.0 (2026-10-26).** [fundamentals.md](fundamentals.md) is the
> guide and [plans/fundamentals-sf1.md](plans/fundamentals-sf1.md) the design (#85):
> statements from Sharadar SF1, each version with a knowledge interval (`known_from` /
> `known_to`) and a load timeline, stored in the share terms of its `known_from`. The
> sketch below is the original FMP-era idea, kept for its history; where it differs,
> the build wins.

Model statements **bitemporally** so restatements version rather than overwrite:

```
core.income_statement(security_id, fiscal_date, period,
                      filing_date, valid_from, valid_to,
                      revenue NUMERIC(24,2), net_income NUMERIC(24,2), ...,
                      reported_currency, ingestion_run_id, loaded_at)
  grain: (security_id, fiscal_date, period, filing_date)
```

Point-in-time queries filter `filing_date <= as_of_date`. `period` is pinned to
FMP's vocabulary (`annual`/`quarter`) at the boundary. The surrogate id and the
three-timeline design (ADR 0002) make this additive.

## The MCP server

**Shipped** — `src/fafnir_mcp/`, a `fafnir-mcp` console script, and an `mcp`
optional dependency group. Two profiles, and the difference between them is a
privilege decision rather than a convenience:

| Profile | Role | Reads | Tools |
|---|---|---|---|
| `read` | member of `fafnir_app` | `mart`, `ref` | `resolve_symbol`, `price_history`, `screen_securities`, `list_sectors`/`list_industries`, `security_profile`, `dq_summary`, `statements_as_of`, `factor_row`, `factor_screen` |
| `ops` | member of `fafnir_ops` (0021) | + `core`, `ops`, `landing`, `meta` | + `dq_queue`, `dq_triage`, `dq_totals`, `ingestion_runs`, `watermarks`, `landing_payload`, `sharadar_files`, `schema_state`, `sql_read` |

The `read` profile is the surface [ADR 0008 §3](adr/0008-remote-duk-access-and-mcp.md)
specifies and runs from a laptop through the §11 tunnel unchanged. The `ops`
profile is for an agent on the warehouse host and is settled in
[ADR 0010](adr/0010-on-host-operations-agent.md) — including why it may run
free-form read-only SQL when the `read` profile may not. Deploying either is
[doc/agent.md](agent.md).

Three rules for anyone extending it:

- **Reuse `duk.datasource.db`.** Every read-profile tool is backed by it, so an
  agent and a person reading the same security get the same rows. A tool with its
  own SQL for something `duk` already reads is a second read path that will
  eventually disagree with the first.
- **The tool layer imports no MCP SDK.** `fafnir_mcp/tools.py` takes plain
  arguments and returns plain dicts; `server.py` is the only SDK-facing file.
  That keeps validation, row caps and error wording unit-testable without an SDK
  installed, and confines a major SDK bump to one module.
- **Profiles are enforced by registration, not by a check at call time.** An
  ops-only tool must not exist on the read profile — `test_profiles.py` asserts
  the registered tool set for exactly this reason, since both profiles are built
  by the same function and the read profile looks complete either way.

A new tool needs: the implementation in `tools.py`, registration in `server.py`
under the right profile, its name in `test_profiles.py`'s `READ_TOOLS` or
`OPS_ONLY_TOOLS`, and — if it reads a new relation — a `mart` view or a
`fafnir_ops` grant, whichever tier it belongs to.

## Schema change hygiene

- Migrations are code: versioned, reviewed, reversible, one logical change each.
  Never edit an applied migration (the runner detects checksum drift) — add a new
  one.
  - The single exception is a revision that leaves an already-migrated database
    *identical* — e.g. relaxing the privileges a statement needs. Then record the
    previous checksum in `SUPERSEDED_CHECKSUMS` (`src/fafnir/db/migrate.py`) so
    existing deployments are re-stamped instead of reporting drift they cannot
    act on. Anything that touches the schema still needs a new migration.
- Backfills are separate, batched, restartable — not an unbounded `UPDATE`.
- Never change a fact table's grain in place; that is a data-loss risk. Plan it
  explicitly with a new table + migration.
