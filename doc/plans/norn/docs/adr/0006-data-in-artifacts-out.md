# ADR 0006: Data comes in through duk; results go out as run artifacts

- Status: Accepted (G1, 2026-12-06)
- Date: 2026-12-06
- Decided at: G0, 2026-12-06 (memo Q3 option 1, Q5 encoding, Q11 (a))
- Related: [ADR 0005](0005-walk-forward-cadence-and-fallback.md),
  [ADR 0007](0007-evaluation-and-diagnostics.md),
  [ADR 0008](0008-versions-registry-and-lifecycle.md); fu ADR 0006 (the pattern);
  fafnir ADR 0009 (`mart` is the read seam), ADR 0025 (bulk panel reads), ADR 0032
  (forecast storage and encoding), ADR 0033 (forecast outputs load from run
  artifacts), ADR 0034 (point-in-time rules), ADR 0035 (`panel_bars`), ADR 0038 (`duk
  forecast` reads)
- RV-IDs: RV2, RV4, RV5, RV15, RV17

## Context

norn needs universe-wide point-in-time panels and must hand back large results:
about 78.6 M security-dates over 1999–2026 at the upper bound (memo Q5, S4). The
factor platform settled both directions for fu (fu ADR 0006; fafnir ADRs 0025, 0026):
reads through `duk`'s bulk panels with a lineage block, and results as a run
artifact that fafnir's loader validates, stages and promotes. The memo's Q3 chose the
same shape for forecasts, with a store of its own, a loader of its own and a
contract of its own, so that nothing the factor platform's M9 depends on changes.

S4 measured the layout on 500 securities over 2024 with real fits: a lean set of
daily values plus month-end rows and parameters is 84 bytes per security-date with
dictionary encoding off and BYTE_STREAM_SPLIT on float columns, against 142 with fu's
writer defaults; zstd level 9 gains nothing over level 3.

## Decision

### Reading

1. **norn reads the warehouse only through `duk`, and only in `norn.data`.** No SQL,
   no database driver, no knowledge of fafnir's tables. A capability `duk` lacks is
   added to `duk`, in fafnir. A test holds that only `norn.data` imports `duk`.
2. **The reads**, each returning a lineage block that norn copies into the manifest:

   | Read | Used for | Phase |
   |---|---|---|
   | `panel_prices` | total return (the one definition), raw and adjusted close, volume, market cap | A |
   | `panel_bars` (fafnir ADR 0035) | adjusted OHLC for Yang–Zhang, Parkinson and HAR's realized measure | A |
   | `panel_universe` | listing and delisting dates and reasons, instrument type | A |
   | `panel_attribute_snapshots` | instrument attributes point in time, from their first snapshot | A |
   | `panel_rates` | `rf_return` per session (`mart.fn_risk_free`) | A |
   | the XNYS calendar | sessions, month-ends, horizon windows | A |
   | `treasury_rates` (`duk yc`), as of each origin | the curve for the Treasury CMAs and duration buckets | A |
   | `panel_statements` | aggregate building blocks for the equity CMA | A |
   | the open error-level DQ flags on bars in a fit window or at the origin (fafnir ADR 0036 §1; the `duk` read fixed at VM-A4, added to `duk` if none serves them in bulk) | `input_dq` and the flag ids in lineage | A |
   | `factor_specific` (`duk factor specific`) | fu's imputed delisting return (the `total_return` on rows flagged `return_imputed`) for targets spanning a delisting, with the fu run it came from; fu's specific risk for scoring | A |
   | `panel_classification` | sector aggregates, once fafnir ADR 0028's history is loaded | A, gated |
   | `factor_models`, `factor_exposures`, `factor_covariance`, `factor_returns` | F(h), specific models, composed variance, factor premia | B |

   Production runs use `duk` over a database connection on the host; the HTTP API's
   limits suit research pulls only. `norn.data.DukSource` checks the fafnir version
   and refuses an older one; `norn.data.FixtureSource` serves the same tables from
   Parquet for every test.

### Writing

3. **norn writes files, never a database**, and holds no write credentials. A run
   writes a run artifact: a directory of Parquet files plus one `manifest.json`.
4. **Security-level datasets, partitioned by year**, sorted by `security_id`, then
   date. Model-independent datasets are `<dataset>/year=YYYY/`; model-dependent ones
   are `<dataset>/model=<name>.<version>/year=YYYY/`, norn's own token as fu's is
   (fafnir's loader resolves the model from the manifest and stores the files under
   its own id, fafnir ADR 0032 §2):

   | Dataset | One row per | Holds |
   |---|---|---|
   | `security_realized` | security, session | the realized estimates; model-independent |
   | `security_state` | security, session, model series | next-session variance; HAR's 5- and 21-session values; `input_dq`, the fallback flag, `fallback_reason` |
   | `security_param` | security, refit date, model series | parameters, κ, the standardized distribution's quantile and ES constants at 95% and 99%, log-likelihood, observations, `training_start`, `training_end`, `converged`, `fallback_reason`, and the blend's state (its shrunk long-run variance, set at each refit) (log-likelihood under `arch`'s definition) |
   | `security_monthend` | security, month-end origin, series, horizon | stored horizons: blended long-run variances, the long horizons, return forecasts with predictive standard deviation |
   | `security_target` | security, origin, horizon | the realized log return and variance at maturity, `matured_on`, `pending` with `pending_reason` (`delisting_return_not_loaded`, `member_pending`), the delisting return's source |

5. **Small tables**, one Parquet file each, for loading into Postgres: aggregate and
   asset-class realized estimates, state, parameters, month-end horizons and targets;
   the CMAs and their bands; the asset-class covariance (packed upper triangle);
   accuracy aggregates; diagnostics; and run counts (fallbacks, pending, refusals by
   reason). Every row carries `run_id`.
6. **Encoding, per fafnir ADR 0032.** zstd level 3; dictionary encoding off and
   BYTE_STREAM_SPLIT on float columns; float32 for panel values; **float64 for
   parameters and for the state from which horizons are derived**. Missing is null,
   never NaN and never zero.
7. **The exact columns are the contract's.** The table above is norn's proposal;
   fafnir's `doc/schemas/forecast-manifest.schema.json` and the file schemas of fafnir
   ADR 0033 govern where they differ.

### The manifest

8. **The manifest carries** `contract_version` (1); `run_id`; `run_type` (`daily`,
   `backfill`, `research`) and `provenance` (`live` or `backfilled`); the model's
   name, version and `config_hash`; the date range and origins; the code block
   (`norn_version`, `norn_git_sha`, `arch_version`, and the NumPy and SciPy versions);
   the diagnostics configuration and its hash; every read's lineage block, including
   the `norn_state` input a run started from; for every file its path, schema, row
   count and sha256; the summary counts; the limitations that apply; start and end
   times; and the host.
9. **The run id is derived**, a uuid5 of everything that determines the output: the
   model hash, name and version, the run type and dates, the code block, the starting
   state, the diagnostics configuration's hash and every read's lineage apart from
   the time it was read. Same inputs, same id, same bytes.
10. **Provenance.** `--run-type daily` writes `live`; `backfill` and `research` write
    `backfilled`. Whether a late daily run still counts as live is fafnir ADR 0034's
    rule, applied by the loader from the manifest's times, never by norn's clock.
11. **The contract is fafnir's.** norn vendors `forecast-manifest.schema.json` and
    `forecast-registry.schema.json` byte for byte under `src/norn/artifacts/schema/`,
    with fafnir's examples as test fixtures, and never edits them. A test records each
    copy's sha256. A change is made in fafnir first, under a new `contract_version` or
    `registry_version`, then copied.
12. **Run state.** A run that does not start at a model's first origin starts from the
    state the previous run stored under `--state-dir` (on the host,
    `norn_state_dir`): EWMA and GARCH states, current parameters, κ, HAR's lags, aggregate
    memberships. It is one immutable directory per model version and session,
    recorded in the next manifest by its sha256 and the run that wrote it. A run
    without the state it needs refuses to start (exit 3). State is staged and checked
    before the artifact is published, so a run never publishes and then fails.
13. **Reproduction.** `norn run reproduce <manifest>` re-runs a manifest against the
    same inputs and state: identical flags, counts, codes and identifiers; floats
    within 1e-9 relative on the same library versions. A mismatch exits 6.

## Consequences

- Point-in-time rules live in `duk`, once, and each run records what it read.
- norn is developed and tested without a database, on fixture panels.
- Prices are not bitemporal: a later correction changes a re-run, and the lineage
  block shows it. Live and backfilled rows are labelled for that reason.
- The forecast loader (fafnir VM-A7) owns staging, checks, promotion and retention;
  norn's responsibility ends at a complete, self-describing artifact.

## Alternatives considered

- **SQL from norn.** Breaks fafnir's read seam and puts point-in-time logic in two
  places.
- **Extending fu's contract and the factor loader (Q3 option 2).** Touches what M9
  depends on.
- **Storing every horizon (Q3 option 3).** Several times the storage and no
  derive-on-read; it would not fit the volumes (memo Q5).
- **fu's writer defaults.** About 70% larger on float columns.
