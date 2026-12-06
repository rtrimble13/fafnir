# CLAUDE.md — working agreement for `norn`

Read this before changing anything here. It is the standing context for every agent
session in this repository. When it is wrong, fix it in the same commit that makes it
wrong.

> **Draft.** Written in fafnir under `doc/plans/norn/` during planning, and moved into
> `rtrimble13/norn` at milestone VM-A1. Until then nothing below exists as code.

## What this is

`norn` computes point-in-time return and volatility estimates and forecasts from the
fafnir warehouse: realized estimates; volatility forecasts (EWMA, GARCH-t, GJR-skew-t,
HAR) with VaR and ES; security-return benchmarks; capital market assumptions (CMAs)
with an asset-class covariance; and, in Phase B, factor-based security risk and
factor-implied returns from fu's model. It scores every forecast against what happened
and against its benchmark. It reads through `duk` and writes run artifacts (Parquet
files plus a manifest) that fafnir's `fafnir forecast load` ingests. It is a Python
package and a non-interactive CLI, Linux only.

The numbers feed backtests, CMAs, `po` and `risky`. **A silently wrong number is the
worst failure this repository can have** — worse than a crash, worse than a missing
feature. When in doubt, refuse and explain.

## Status

| Area | Milestone | State |
|---|---|---|
| Package, CLI shell, CI, version gate, release automation, these documents moved in | VM-A1 | not started |
| Data layer, coverage universe, realized estimators, EWMA, GARCH-t, GJR-skew-t with κ, HAR, aggregates, walk-forward, fallback, the arima-garch cross-check | VM-A4 | not started |
| Security-return benchmarks, asset-class proxies, CMAs, asset-class covariance, reverse-optimization cross-check | VM-A5 | not started |
| Artifact writer, manifest (contract v1), run state, backfill, reproduce, model versions, registry export | VM-A6 | not started |
| Targets at maturity, the pending rule, the two evaluation layers, accuracy, diagnostics | VM-A8 (norn's part) | not started |
| The pilot, the audit, the full backfill | VM-A11 (norn's part) | not started |
| Skills `add-series`, `retire-series`, `promote-model`; runbooks | VM-A12 (norn's part) | not started |
| Handover | VM-A14 | not started |
| Phase B: F(h), specific volatility, factor-implied returns, ETF look-through | VM-B1, B2, B3, B5 | not started; waits on fu M9 |
| Phase C: inflation, VIX, real growth | VM-C1–C3 | not started; waits on the macro effort |

Keep this table current. `ROADMAP.md` has the detail.

## The invariants

Breaking one is a bug even if every test passes. If you think one is wrong, write the
next ADR; do not work around it.

1. **No look-ahead.** A forecast with origin t uses only data known at the close of t:
   prices, rates by their publication date, statements by their knowledge date,
   classification and attributes as of t. Every fitted parameter has
   `training_end ≤ origin`. The leakage test (docs/test-strategy.md) changes data
   dated after t and requires outputs at t to be unchanged; a new input path is added
   to that test in the same commit.
2. **Survivorship-free.** A security is never dropped because it later died. A target
   window that contains a delisting includes fu's imputed return; until that return is
   loaded the target is **pending**, never scored without it and never dropped. A fund
   or ETF that closes gets zero after its last bar; any other uncovered security is
   refused and counted (ADR 0003).
3. **One definition of total return**: fafnir's `panel_prices.total_return`. Models
   use log total returns; excess returns subtract ln(1 + `rf_return`). norn never
   rebuilds a return from prices and dividends.
4. **The warehouse is read only through `duk`, and only in `norn.data`.** No SQL, no
   database driver, no knowledge of fafnir's tables anywhere else. A capability `duk`
   lacks is added to `duk`, in fafnir.
5. **norn never writes to a database.** Its only output is a run artifact on disk (and
   the state and working files a run keeps, under `/mnt/fafnir-data` on the host).
6. **Every run is traceable.** The manifest records the norn version, git commit, the
   pinned `arch` version, the configuration hash, the diagnostics configuration and
   the lineage block of every read, including the state the run started from. Do not
   add an input that bypasses the manifest.
7. **A published model version is immutable.** Any change that alters outputs — a
   series, a parameter, a window, the fallback rule, a CMA assumption, an aggregate's
   breakpoints, an estimator's definition — is a new model version (ADR 0008).
8. **Forecasts are never overwritten.** A recomputation is a new run. Every row is
   `live` (made on its origin's night) or `backfilled`; a live forecast is never
   replaced by a backfilled one, and their accuracy is never pooled.
9. **A target is read only after maturity.** The realized target for origin t and
   horizon h is built only when session t + h has closed and is loaded; a score run
   that would read one earlier refuses.
10. **Deterministic.** The same inputs, configuration and code give the same run id
    and bytes. No wall-clock or locale dependence in computed values, no unordered
    iteration in output. Any randomness (optimizer starts, simulation in tests) takes
    a seed that is recorded in the configuration or the manifest.
11. **No silent defaults and no stubs that pretend to work.** A failed fit falls back
    only by the recorded rule, and the row is flagged with its reason code (ADR 0005).
    Missing data is reported and counted, never zero-filled. Unbuilt code raises
    `NotImplementedError` naming its milestone (`norn._planned.planned`). Never return
    a zero, an empty frame or a plausible value in place of an answer.
12. **Conventions are stated once**, in `docs/methodology.md` §2 (units, log returns,
    origin, horizon, target window, variance per session, annualization), after the
    master roadmap. Code and documents cite them; nothing redefines them.
13. **`norn.evaluation.generic` imports nothing else from norn** (ADR 0007, after fu
    ADR 0008). A test holds it to that.
14. **The CLI is an interface.** `--format json` output and the exit codes
    (`norn.errors.ExitCode`) are read by `scripts/forecast_update.sh` in fafnir.
    Changing either is a breaking change.
15. **The contract is fafnir's.** `src/norn/artifacts/schema/` holds byte-for-byte
    copies of fafnir's `doc/schemas/forecast-manifest.schema.json` and
    `forecast-registry.schema.json`, and the test fixtures include fafnir's examples.
    Never edit the copies: change fafnir's files first (a breaking change is a new
    `contract_version` or `registry_version`), copy them here, and update the
    checksums in `tests/test_registry.py`.
16. **The model hash is computed in one place**, `norn.artifacts.registry.config_hash`,
    by fafnir's rule. A manifest names its model by name, version and that hash, never
    by fafnir's id.

## Commands

```bash
scripts/bootstrap.sh        # create .venv, install norn editable with the dev tools
make check                  # everything CI runs: lint, types, tests, the cross-check, the version gate
make lint | types | test    # one at a time
make crosscheck             # the two-layer arima-garch cross-check (needs ag at its pinned release)
make format                 # apply ruff's fixes
make version                # this branch's version, main's, the last tag
make bump BUMP=minor        # set the version this branch releases
norn --version
norn --format json compute --model us_vol_v1@1 --from D --to D --dsn DSN \
   --state-dir DIR --out DIR --run-type daily            # --fixture DIR for Parquet
norn --format json backfill --model us_vol_v1@1 --from D --to D --chunk year ...  # resumable
norn --format json score --as-of D --dsn DSN --artifact RUN ... --out DIR  # matured targets, accuracy
norn --format json diagnose path/to/artifact            # exit 5 on a breached threshold
norn --format json run reproduce DIR/manifest.json ...  # exit 6 on a mismatch
norn --format json registry export --model us_vol_v1@1 --out registry.json
# The lifecycle (ADR 0008); every writing command takes --dry-run
norn --format json series add CODE --target T --method M --horizons H --level L --out DIR
norn --format json series retire CODE --registry F --status deprecated|retired \
   --production-model M [--replacement-model F]         # never purges
norn --format json model new --from us_vol_v1@1 --version 2 [--add DIR/series.json] \
   [--remove CODE] [--set P=V] --out models/us_vol_v1-2.json
norn --format json model publish models/us_vol_v1-2.json --yes   # the owner's decision only
```

Computing commands and `registry export` take `--model-file` for a version `norn model
new` made. Flags beyond those above are fixed when each command is built (ADR 0009).

Exit codes: `0` ok · `1` unexpected error · `2` usage ·
`3` input unavailable or invalid · `4` output invariant failed · `5` diagnostic
threshold breached · `6` reproduction mismatch.

## Releases

**Every version that reaches `main` is a release** (ADR 0001). The version is written
once, `__version__` in `src/norn/__init__.py`. A pull request that changes what ships
(`src/` or `pyproject.toml`) raises it with `make bump`, which also turns
`CHANGELOG.md`'s `[Unreleased]` into the release's dated section. CI's `version` job
(`scripts/check_version.py`) is the gate; merging publishes `vX.Y.Z`. Never tag by
hand. A change that alters computed values, or the pinned `arch` version, is at least a
minor release while the version is `0.y.z`.

## Where things go

```
src/norn/
  data.py          the only module that touches duk; FixtureSource for tests
  model.py         the model configuration: every number that changes an output
  universe.py      coverage universe, history requirements, delistings, the pending inputs
  realized.py      realized estimators (trailing returns, close-to-close, EWMA,
                   Yang–Zhang, Parkinson, semideviation) and realized targets
  volatility/      ewma.py; garch.py (GARCH-t and GJR-skew-t through arch, the fixed-
                   parameter filter, κ, the term structure, the cap and blend, VaR/ES);
                   har.py
  returns.py       security-return benchmarks: shrunk mean, CAPM-implied
  cma.py           asset-class proxies, CMAs and bands, reverse optimization
  covariance.py    asset-class covariance (Ledoit–Wolf, EWMA), PSD or refused
  walkforward.py   origins, refit schedule, rolling window, the fallback rule
  aggregates.py    the market and size buckets (sectors gated on fafnir ADR 0028)
  run.py           a run: walk-forward, models, artifact; backfill in chunks
  state.py         the state a run leaves for the next
  reproduce.py     re-run a manifest and compare
  library.py       the model and series lifecycle: series definitions, model files;
                   series add/retire, model new/publish
  artifacts/       the writer, the manifest, the registry file, config_hash and the
                   vendored schemas
  evaluation/      generic.py (no norn imports) and model.py (targets, pending,
                   accuracy, fit diagnostics)
  cli.py           the command; thin
  errors.py        exit codes, error classes, the fallback reason codes
tests/             tests; fixtures/golden is the generated fixture (make_golden_fixture.py)
scripts/           bootstrap, install, the version gate, the bump, the golden fixture,
                   timing runs
docs/adr/          decisions; docs/ holds the methodology and the test strategy
docs/runbooks/     adding and retiring a series, a model version, reproducing a run
.claude/skills/    add-series, retire-series, promote-model (VM-A12); host steps go
                   to fafnir's fafnir-forecasts
```

Forecast math lives in the library modules, never in `cli.py`. Diagnostic thresholds
are the diagnostics configuration (`norn.evaluation.model.DiagnosticsConfig`), not the
model's: a threshold never changes the model hash, but it is part of the run id (ADR
0007).

## How to work here

- **Check `docs/adr/` before redesigning anything.** If you disagree, write the next
  ADR; do not silently revert a decision.
- **Check `docs/methodology.md` before touching any calculation.** Conventions on
  timing, units and signs are fixed there (§2).
- **Tests land with the code they test** and follow `docs/test-strategy.md`: test what
  can silently produce a wrong number; skip trivial wrappers and coverage chasing. Keep
  CI to a few minutes.
- **Stay inside the budgets**: process history in month-end-aligned chunks with a
  lookback buffer; never hold a full history in memory; nothing on the host's root
  disk.
- **Never commit real warehouse data, run artifacts or credentials.** Fixtures are
  synthetic.
- **Ask before** publishing a model version (`norn model publish --yes`), promoting
  one, any full-history load, a purge (fafnir's, never norn's), anything that changes a
  published model version, any change to the contract, and upgrading the pinned
  `arch`.
- **Before declaring a task done:** `make check` is green, and a change to what ships
  carries its version and `CHANGELOG.md` section.

## Reference

- `ROADMAP.md` — milestones and drafted issues; the master roadmap is in
  rtrimble13/fafnir, `doc/plans/operation-fafnir-forecasts-master-roadmap.md`, with the
  decisions memo `doc/plans/forecast-open-questions.md`.
- `docs/adr/` — ADRs 0001–0009: package and release; the engine and the arima-garch
  cross-check; the catalog, benchmarks and promotion; coverage, aggregates and asset
  classes; walk-forward cadence and fallback; data in and artifacts out; evaluation and
  diagnostics; versions, registry and lifecycle; agent operability.
- `docs/methodology.md`, `docs/test-strategy.md`.
- fafnir ADRs 0031–0038: the platform, storage, loading, point-in-time rules,
  `panel_bars`, data quality, pipeline operations, `duk forecast`.
- fu (`rtrimble13/fu`): the pattern this repository copies, and the source of the
  delisting return and Phase B's inputs.
- arima-garch (`rtrimble13/arima-garch`): the independent reference for the GARCH
  cross-check.
