# norn

norn is a forecasting engine for the [fafnir](https://github.com/rtrimble13/fafnir)
market-data warehouse. It will compute, point in time and reproducibly, for US
securities, aggregates of them and asset classes:

- **realized estimates**: trailing total and excess returns, close-to-close, EWMA and
  range-based volatility, downside semideviation;
- **volatility forecasts**: EWMA (the benchmark), GARCH(1,1)-t, GJR(1,1)-skew-t and
  HAR-RV, at horizons of 1 to 252 sessions, with VaR and ES;
- **security-return benchmarks**: the James–Stein shrunk mean and the CAPM-implied
  return;
- **capital market assumptions** for asset classes at 3, 5 and 10 years, with bands and
  an asset-class covariance;
- after fu's backfill, **factor-based security risk** and **factor-implied expected
  returns** from fu's factor model.

Every forecast is scored against what actually happened and against its benchmark,
and the scores are stored beside it. norn reads the warehouse only through fafnir's
`duk` utility and writes its results as self-describing run artifacts, which fafnir
loads into its `forecast` schema and store and serves through `duk forecast`, the HTTP
API and MCP.

The name: fafnir is from Norse myth, and the Norns are the figures who know what is to
come.

## Status

**Planned; drafted in fafnir, moved at VM-A1.** These documents live in
`rtrimble13/fafnir` under `doc/plans/norn/` until the repository `rtrimble13/norn` is
created at milestone VM-A1, after the planning gate G1. Nothing is built.

| Document | What it is |
|---|---|
| [`ROADMAP.md`](ROADMAP.md) | Milestones, exit criteria, dependencies and the drafted issues |
| [`docs/adr/`](docs/adr/) | Decisions 0001–0009, *Proposed* until G1 |
| [`docs/methodology.md`](docs/methodology.md) | Conventions, models, scoring: the numbers' definitions |
| [`docs/test-strategy.md`](docs/test-strategy.md) | What is tested, and what deliberately is not |
| [`CLAUDE.md`](CLAUDE.md) | The working agreement for agents |
| [`.claude/skills/`](.claude/skills/README.md) | The three planned skills, written at VM-A12 |

norn is one repository in a larger project. Its master roadmap, with the decisions,
the milestones and the names every document uses, is in fafnir:
[`doc/plans/operation-fafnir-forecasts-master-roadmap.md`](../operation-fafnir-forecasts-master-roadmap.md),
and the evidence behind the decisions is in the
[open-questions memo](../forecast-open-questions.md).

## Install (planned)

Linux, Python 3.11 or later. `arch` is pinned to one exact version.

From a checkout, into `/opt/norn` with `norn` linked into `/usr/local/bin`:

```bash
scripts/install.sh
```

Or with pip, into an environment of your own:

```bash
pip install git+https://github.com/rtrimble13/norn
```

To develop it:

```bash
scripts/bootstrap.sh
make check
```

On the warehouse host norn needs fafnir (for `duk`) installed in the same environment,
at the release that serves `panel_bars`. Its artifacts, state and working files go on
the data volume, never the root disk:

```ini
[forecast]
artifact_dir = /mnt/fafnir-data/forecast-artifacts
norn_state_dir = /mnt/fafnir-data/norn-state
norn_work_dir = /mnt/fafnir-data/norn-work
```

## Use (planned)

Every command takes `--format json` before the command name and prints one JSON object.

Compute a month of volatility forecasts from the golden fixture, then score and
diagnose them:

```bash
norn --format json compute --model us_vol_v1@1 --fixture tests/fixtures/golden \
    --from 2003-06-02 --to 2003-06-30 --run-type research \
    --state-dir /tmp/norn-state --out /tmp/norn-out
norn --format json score --fixture tests/fixtures/golden --as-of 2003-12-31 \
    --artifact /tmp/norn-out/<run_id> --out /tmp/norn-score
norn --format json diagnose /tmp/norn-out/<run_id>
```

On the host, `--dsn` reads the warehouse through `duk`, and the nightly unit
`fafnir-forecasts` runs `norn compute`, `norn score` and `norn diagnose` through
fafnir's `scripts/forecast_update.sh`.

Reproduce a past run from its manifest:

```bash
norn --format json run reproduce /mnt/fafnir-data/forecast-artifacts/<run_id>/manifest.json
```

Exit status: `0` ok; `1` unexpected error, or a command not built yet; `2` usage; `3`
input unavailable or invalid; `4` output invariant failed; `5` diagnostic threshold
breached; `6` reproduction mismatch.

Reading forecasts is `duk`'s, not norn's:

```bash
duk forecast vol AAPL --as-of 2026-11-30 --horizon 21 --model us_vol_v1 --provenance live
```

## Releases

Every version that reaches `main` is a release: a pull request that changes what ships
raises the version with `make bump BUMP=patch|minor|major`, and merging it publishes the
tag and the GitHub release. See [ADR 0001](docs/adr/0001-package-and-release.md).

## Related repositories

| Repository | Role |
|---|---|
| [fafnir](https://github.com/rtrimble13/fafnir) | The warehouse: reads (`duk`), the `forecast` schema and store, the loader, `duk forecast`, the nightly unit |
| [fu](https://github.com/rtrimble13/fu) | The factor model: the delisting return, and Phase B's inputs. norn copies its pattern |
| [arima-garch](https://github.com/rtrimble13/arima-garch) | The independent reference for norn's GARCH cross-check in CI |
| [alpha-tango](https://github.com/rtrimble13/alpha-tango) | The analyst skills of the `risk-and-forecasting` domain |
| [portable](https://github.com/rtrimble13/portable) | `po` and `risky`, which read forecasts through `duk` |
