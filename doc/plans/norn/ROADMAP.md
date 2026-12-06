# norn roadmap

norn is one of several repositories in a single project: adding return and volatility
estimates and forecasts to the fafnir market-data warehouse. The project's milestones
are numbered once, in the master roadmap, and this file uses those numbers:
[`doc/plans/operation-fafnir-forecasts-master-roadmap.md`](../operation-fafnir-forecasts-master-roadmap.md)
in rtrimble13/fafnir. The decisions behind it are in the
[open-questions memo](../forecast-open-questions.md) and in [`docs/adr/`](docs/adr/).

Status on 2026-12-06: **G1 passed; drafted in fafnir, moved at VM-A1. Nothing is built.**
The ADRs are *Proposed* and become *Accepted* at gate G1. The issues below are drafts:
they are created in `rtrimble13/norn` at G1, with the labels shown, and their numbers
replace the draft IDs (`A4-3`) in a follow-up commit.

Requirement IDs (RV1 to RV17) are the master's. In short: RV1 estimates and forecasts
at every horizon; RV2 minimal look-ahead; RV3 accuracy built in; RV4 lineage; RV5 `duk`
connectivity; RV6 diagnostics; RV7 series added and removed through a registry; RV8
documentation; RV9 automation and agent operability; RV10 tests; RV11 roadmaps, ADRs
and issues; RV12 skills; RV13 usable by backtests, CMAs, `po` and `risky`; RV14
independence from the efforts in flight; RV15 data quality; RV16 capacity; RV17 purely
additive.

## How to use this file

Pick the first issue whose **Blocked by** list is closed. Each issue names its goal,
the ADRs that bind it, and acceptance criteria that a reviewer can tick. A milestone
closes when its exit criteria are met and recorded under it as "As built", as fu's
roadmap does. A decision the ADRs left open is recorded as an ADR amendment in the
same pull request that settles it.

## Milestones in this repository

| ID | Milestone | Depends on | RV-IDs | Status |
|---|---|---|---|---|
| VM-A1 | Scaffold | G1; the repository created (operator) | RV9, RV11 | not started |
| VM-A4 | Estimation core | VM-A1, fafnir VM-A3; the cross-check on VM-A0 | RV1, RV2, RV9 | not started |
| VM-A5 | Returns and CMAs | VM-A4 | RV1, RV13 | not started |
| VM-A6 | Artifacts and runs | VM-A4, fafnir VM-A2 (the contract) | RV4, RV7 | not started |
| VM-A8 | Scoring and diagnostics (norn's part) | VM-A5, VM-A6; loaded through fafnir VM-A7 | RV3, RV6 | not started |
| VM-A11 | Backfill (norn's part) | VM-A8, fafnir VM-A9 and VM-A10, G2; VP1 before the full load | RV1, RV2, RV3, RV16 | not started |
| VM-A12 | Skills and runbooks (norn's part) | VM-A11's pilot | RV9, RV12 | not started |
| VM-A14 | Phase A handover (norn's part) | all of Phase A | RV8, RV11 | not started |
| VM-B1 | F(h) | VM-B0 (fu M9 loaded) | RV1 | waits on fu M9 |
| VM-B2 | Specific volatility and composed security variance | VM-B1 | RV1, RV3 | waits on fu M9 |
| VM-B3 | Factor-premia forecasts and factor-implied returns | VM-B0 | RV1, RV13 | waits on fu M9 |
| VM-B5 | ETF look-through (norn's part) | VM-B2, fafnir VM-B4 | RV1, RV13 | waits on fu M9 and N-PORT |
| VM-C1 | Breakeven and survey inflation in the CMAs | the macro effort | RV1 | waits on the macro effort |
| VM-C2 | VIX as benchmark and HAR regressor | the macro effort | RV1, RV3 | waits on the macro effort |
| VM-C3 | Real-growth inputs | the macro effort | RV1 | waits on the macro effort |

What norn waits on elsewhere:

| Milestone | Repository | What norn needs from it |
|---|---|---|
| VM-A0 | arima-garch | exit codes, a deterministic restart seed, the Normal log-likelihood constant, no wall-clock in the model file, full-precision forecasts, a filter-only path, released: the cross-check's preconditions |
| VM-A2 | fafnir | the manifest and registry JSON schemas, `contract_version` 1 and `registry_version` 1, and the model-hash rule |
| VM-A3 | fafnir | `panel_bars`, adjusted OHLC with a lineage block |
| VM-A7 | fafnir | `fafnir forecast load` accepting norn's fixture artifact |
| VM-A9, VM-A10 | fafnir | `duk forecast` reads and output DQ, before the pilot |
| VM-B0, VM-B4 | fafnir, fu | fu M9 loaded and `duk factor` at that state; N-PORT holdings |

## Phase A

### VM-A1 — Scaffold

Scope: the repository, the package skeleton, CI, the version gate, release automation
and the documents drafted in fafnir moved in. Depends on: G1; `rtrimble13/norn`
created (operator). RV-IDs: RV9, RV11. ADRs: [0001](docs/adr/0001-package-and-release.md),
[0009](docs/adr/0009-agent-operability.md).

Deliverables:

- `pyproject.toml` (Python 3.11+, NumPy, pandas, SciPy, pyarrow, jsonschema, `arch`
  pinned exactly); `src/norn/` with the module layout of `CLAUDE.md`; `norn
  --version`; `norn.errors` with `ExitCode` and the error classes; `norn._planned`.
- The full command surface of ADR 0009, each unbuilt command exiting 1 and naming its
  milestone, with the JSON envelope.
- `scripts/bootstrap.sh`, `scripts/install.sh`, `scripts/check_version.py`,
  `scripts/release.py`, a `Makefile` (`install`, `lint`, `format`, `types`, `test`,
  `crosscheck`, `version`, `version-check`, `bump`, `check`, `clean`), CI on Linux and
  the release workflow, copied from fu with the paths changed.
- The drafts moved in: `README.md`, `CLAUDE.md`, this file, `docs/adr/0001`–`0009`,
  `docs/methodology.md`, `docs/test-strategy.md`, `.claude/skills/README.md`; a
  `docs/performance-budgets.md` drawn from fafnir's sizing report; `CHANGELOG.md`.

Tests: interface (one test per command for its JSON shape and exit code); the version
gate's own tests, as fu's.

Exit criteria: `make check` passes from a clean clone after `scripts/bootstrap.sh`; a
pull request changing `src/` without a bump fails CI; merging a bumped pull request
publishes `v0.1.0`; the drafts in fafnir are replaced by pointers.

#### Drafted issues

**A1-1 — Create the package skeleton and the command surface** ([norn#1](https://github.com/rtrimble13/norn/issues/1))
- Labels: `op-forecasts`, `milestone:VM-A1`
- Goal: an installable `norn` whose every command parses, prints the JSON envelope and
  says which milestone builds it.
- RV-IDs: RV9. ADRs: 0001, 0009. Blocked by: the repository's creation (operator).
- Acceptance:
  - [ ] `pip install -e .[dev]` works; `norn --version` prints `__version__`
  - [ ] `arch` is pinned to one exact version in `pyproject.toml`
  - [ ] every command of ADR 0009 exists; each unbuilt one exits 1 naming its milestone
  - [ ] `--format json` prints one object with `command`, `norn_version`, `status`
  - [ ] `norn.errors.ExitCode` has the seven codes; a test asserts their values
  - [ ] the module layout matches `CLAUDE.md`, with `norn.evaluation.generic` importing nothing from norn

**A1-2 — CI, the version gate and release automation** ([norn#2](https://github.com/rtrimble13/norn/issues/2))
- Labels: `op-forecasts`, `milestone:VM-A1`
- Goal: every version on `main` is a release, enforced by CI.
- RV-IDs: RV9, RV11. ADRs: 0001. Blocked by: A1-1.
- Acceptance:
  - [ ] `scripts/check_version.py` copied from fu, `VERSION_FILE` = `src/norn/__init__.py`, with its tests
  - [ ] `make bump BUMP=…` sets the version and dates the changelog section
  - [ ] CI runs lint, mypy (strict on the package), tests and the version gate on Linux
  - [ ] the release workflow tags and publishes on merge; `v0.1.0` appears after the first merge
  - [ ] a placeholder `crosscheck` job exists and is skipped until A4-13 lands

**A1-3 — Move the planning drafts in and replace them in fafnir** ([norn#3](https://github.com/rtrimble13/norn/issues/3))
- Labels: `op-forecasts`, `milestone:VM-A1`
- Goal: one copy of norn's founding documents, in norn.
- RV-IDs: RV8, RV11. ADRs: 0001. Blocked by: A1-1.
- Acceptance:
  - [ ] the drafts are committed unchanged in substance; links into fafnir rewritten as GitHub URLs
  - [ ] the ADRs keep Status *Proposed* or *Accepted* as G1 left them
  - [ ] a fafnir pull request replaces each draft under `doc/plans/norn/` with a pointer
  - [ ] `docs/performance-budgets.md` states the nightly and backfill budgets from fafnir's sizing report and ADR 0037

**A1-4 — Bootstrap and install scripts** ([norn#4](https://github.com/rtrimble13/norn/issues/4))
- Labels: `op-forecasts`, `milestone:VM-A1`
- Goal: a clean clone reaches `make check` with one script; the host installs a release with another.
- RV-IDs: RV9. ADRs: 0001. Blocked by: A1-1.
- Acceptance:
  - [ ] `scripts/bootstrap.sh` creates `.venv` and installs editable with dev tools
  - [ ] `scripts/install.sh` installs into `PREFIX` (default `/opt/norn`) and links `norn`
  - [ ] `make check` passes from a clean clone

### VM-A4 — Estimation core

Scope: the data layer on `duk`, the coverage universe, realized estimators, EWMA,
GARCH-t, GJR-skew-t with κ, HAR, aggregates, the walk-forward driver (monthly refit,
daily filter, rolling window), the fallback rule, and the two-layer cross-check against
arima-garch. Depends on: VM-A1; fafnir VM-A3 for the exit (work starts on fixture
panels); the cross-check on VM-A0. RV-IDs: RV1, RV2, RV9. ADRs:
[0002](docs/adr/0002-engine-arch-with-arima-garch-cross-check.md),
[0004](docs/adr/0004-coverage-universe-aggregates-and-asset-classes.md),
[0005](docs/adr/0005-walk-forward-cadence-and-fallback.md),
[0006](docs/adr/0006-data-in-artifacts-out.md).

Deliverables: `norn.data` (`DukSource`, `FixtureSource`); `norn.universe`;
`norn.realized`; `norn.volatility` (`ewma`, `garch`, `har`); `norn.aggregates`;
`norn.walkforward`; `norn.model` holding the configuration's numbers; the golden
fixture and its generator; the cross-check job.

Tests ([test strategy](docs/test-strategy.md)): synthetic recovery (1); the reference
cross-check (2); closed forms (3); leakage (4); walk-forward integrity (5); the golden
fixture's realized and volatility values (9); only `norn.data` imports `duk` (10).

Exit criteria: synthetic recovery within the stated tolerances for GARCH-t, GJR-skew-t
(κ included) and HAR; both cross-check layers pass on the committed set; the leakage
and walk-forward tests pass; the golden values match; one synthetic year of 5,300
securities runs inside the budget pro rata, measured; `norn.data` reads `panel_bars`
from a released fafnir.

#### Drafted issues

**A4-1 — The data layer: `DukSource` and `FixtureSource`** ([norn#5](https://github.com/rtrimble13/norn/issues/5))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: every read norn makes, in one module, returning panels plus lineage blocks.
- RV-IDs: RV2, RV4. ADRs: 0006. Blocked by: A1-1; the `panel_bars` part by fafnir VM-A3.
- Acceptance:
  - [ ] the Phase A reads of ADR 0006 decision 2, each returning its lineage block
  - [ ] `DukSource` refuses a fafnir older than the release with `panel_bars` (exit 3)
  - [ ] `FixtureSource` serves the same columns from Parquet
  - [ ] a test: no module but `norn.data` imports `duk`
  - [ ] `panel_classification` is read only when the configuration enables sectors, and the gate refuses otherwise
  - [ ] the open error-level DQ flags read in bulk (fafnir ADR 0036 §1); if `duk` has no such read, an issue in fafnir adds it and this box waits on it

**A4-2 — The golden fixture and its generator** ([norn#6](https://github.com/rtrimble13/norn/issues/6))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: one synthetic, reviewable fixture every test and example runs on.
- RV-IDs: RV10. ADRs: 0006. Blocked by: A4-1 (the column contract).
- Acceptance:
  - [ ] `scripts/make_golden_fixture.py` generates it from a committed seed; two runs are byte-identical
  - [ ] about 50 securities × about 3 years of XNYS sessions, with the hard cases listed in the test strategy
  - [ ] rates, calendar, bars, universe, attribute snapshots and a fu `factor_specific` extract (the delisting row's `total_return`, flagged `return_imputed`) for one of the two delistings only
  - [ ] the planted failed fit fails for a stated reason code
  - [ ] it writes the database seed and the expected bulk reads for fafnir's CI (the expected outputs follow in A6-2)

**A4-3 — The coverage universe** ([norn#7](https://github.com/rtrimble13/norn/issues/7))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: who is covered on each origin, decided once, with every shortfall counted.
- RV-IDs: RV1, RV2. ADRs: 0004. Blocked by: A4-1.
- Acceptance:
  - [ ] common stock, ETFs and funds while they trade; entry on the first bar, exit after the last
  - [ ] the history requirements of ADR 0004 decision 2, with counts by reason
  - [ ] the instrument type before the first attribute snapshot is the `*_current` attribute, recorded as a limitation
  - [ ] the golden fixture's delisted names are present up to their last bar

**A4-4 — Realized estimators** ([norn#8](https://github.com/rtrimble13/norn/issues/8))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: the Phase A realized estimates, from the one total-return definition.
- RV-IDs: RV1. ADRs: 0003, 0004. Blocked by: A4-1, A4-2.
- Acceptance:
  - [ ] trailing total and excess returns (1, 3, 6, 12, 36, 60 months), log returns per methodology §2
  - [ ] close-to-close (21, 63, 252), EWMA (λ = 0.94), Yang–Zhang and Parkinson (21, 63), downside semideviation
  - [ ] one value of each worked by hand on the fixture
  - [ ] range estimators refused with `no_range` for a fund priced at NAV and for a window over the configured share of `ohlc_degenerate` bars; counted, never zero; a stock's single one-trade bar used as printed

**A4-5 — EWMA volatility state** ([norn#9](https://github.com/rtrimble13/norn/issues/9))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: the benchmark's daily state and its derived horizons.
- RV-IDs: RV1. ADRs: 0003, 0005. Blocked by: A4-3.
- Acceptance:
  - [ ] daily next-session variance from 63 sessions on
  - [ ] the derived horizon is h times the next-session variance (closed form, tested)
  - [ ] the day-over-day ratio is never below √λ on the fixture (fafnir's SQL check, asserted here too)

**A4-6 — GARCH-t and GJR-skew-t fits through `arch`** ([norn#10](https://github.com/rtrimble13/norn/issues/10))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: accepted fits on the rolling window, with norn's acceptance checks.
- RV-IDs: RV1. ADRs: 0002, 0005. Blocked by: A4-3.
- Acceptance:
  - [ ] fits on the most recent at most 2,520 sessions, minimum 504
  - [ ] a fit is accepted only if converged, persistence < 1 and parameters inside configured bounds; otherwise a reason code
  - [ ] parameters, log-likelihood, observations, `training_start`, `training_end` recorded in float64
  - [ ] fits are byte-identical across two runs and two processes
  - [ ] `arch`'s forecast functions are not used for any stored value

**A4-7 — The fixed-parameter filter, κ, the term structure, the cap and blend, VaR and ES** ([norn#11](https://github.com/rtrimble13/norn/issues/11))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: everything after the fit, in norn's code, from the methodology.
- RV-IDs: RV1. ADRs: 0002, 0005. Blocked by: A4-6.
- Acceptance:
  - [ ] the daily filter advances the stored state by one session; it equals `arch`'s `fix()` filter at matched backcast to 1e-10 relative
  - [ ] κ = E[z²·1{z<0}] computed numerically per GJR-skew-t fit and stored; κ = 0.5 for a symmetric t to 1e-12; against simulation for a skewed t within the simulation's error
  - [ ] horizons 1–252 from the exact persistence α + β + γκ match the closed form and a long simulation
  - [ ] the cap and blend above 63 sessions follows the methodology's rule and numbers from the configuration
  - [ ] VaR and ES at 95% and 99%, 1 and 10 days, from the fitted distribution; the 10-day scaling is labelled an approximation
  - [ ] the standardized quantile and ES constants at 95% and 99% stored with each fit's parameters, for `duk`'s derive-on-read (fafnir ADR 0032 §3)

**A4-8 — HAR-RV** ([norn#12](https://github.com/rtrimble13/norn/issues/12))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: HAR re-estimated at month-end, its 1-, 5- and 21-session values stored daily.
- RV-IDs: RV1. ADRs: 0003, 0005. Blocked by: A4-4 (the realized measure).
- Acceptance:
  - [ ] estimated on the same rolling window as the GARCH refits
  - [ ] recovers known coefficients on a simulated HAR process
  - [ ] where the realized measure needs a range and the bar has none, refused with `no_range`

**A4-9 — Aggregates: the market and size buckets** ([norn#13](https://github.com/rtrimble13/norn/issues/13))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: point-in-time aggregates whose returns feed every model at the aggregate level.
- RV-IDs: RV1, RV2. ADRs: 0004. Blocked by: A4-3.
- Acceptance:
  - [ ] member weights on session s from caps at the close of s − 1; bucket membership from the review date
  - [ ] the aggregate return equals the weighted member returns on a hand-built example
  - [ ] a configuration asking for sector aggregates exits 3 naming fafnir ADR 0028's gate
  - [ ] an aggregate with a pending member has a pending target (exercised in A8-1)

**A4-10 — The walk-forward driver and the fallback rule** ([norn#14](https://github.com/rtrimble13/norn/issues/14))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: daily origins, month-end refits and the recorded fallback, in one place.
- RV-IDs: RV2, RV9. ADRs: 0005. Blocked by: A4-6, A4-7, A4-8.
- Acceptance:
  - [ ] daily origins for state; month-end origins for stored horizons; refits on the month's last session
  - [ ] every stored forecast has `training_end ≤ origin`; a planted violation is refused (exit 4)
  - [ ] fallback steps 1–3 of ADR 0005 with `fallback_max_age_months` from the configuration; each fallback row carries its code and reason
  - [ ] an unknown failure is an error (exit 1), never mapped to the nearest reason code

**A4-11 — Synthetic recovery tests** ([norn#15](https://github.com/rtrimble13/norn/issues/15))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: the centrepiece test: known processes, recovered parameters and forecasts.
- RV-IDs: RV10. ADRs: 0002. Blocked by: A4-6, A4-7, A4-8.
- Acceptance:
  - [ ] GARCH-t, GJR-skew-t (κ included) and HAR simulated from fixed seeds, recovered within tolerances derived from the sample size
  - [ ] a planted one-session misalignment of returns is detected
  - [ ] runs in CI in under a minute

**A4-12 — The leakage test** ([norn#16](https://github.com/rtrimble13/norn/issues/16))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: outputs at t do not move when anything after t does.
- RV-IDs: RV2. ADRs: 0005, 0006. Blocked by: A4-10.
- Acceptance:
  - [ ] alter every input dated after t (prices, bars, rates, statements known later, universe events, fu's imputed delisting rows); outputs at t and before are identical
  - [ ] a statement perturbed after its period end but before its knowledge date is caught
  - [ ] every reader in `norn.data` is in the test; adding a read without extending it fails a check

**A4-13 — The two-layer cross-check against arima-garch** ([norn#17](https://github.com/rtrimble13/norn/issues/17))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: an independent implementation checks norn's GARCH path on every pull request.
- RV-IDs: RV10. ADRs: 0002. Blocked by: A4-7; **arima-garch VM-A0 released**.
- Acceptance:
  - [ ] CI builds `ag` at a pinned arima-garch release, cached by tag; the job is required for merge
  - [ ] layer 1: at fixed parameters, norn's filter with arima-garch's initialisation and `ag`'s filter-only path agree on every filtered variance and every horizon 1–252 to 1e-10 relative, under Normal and t
  - [ ] layer 1: norn's filter with `arch`'s backcast agrees with `arch`'s `fix()` to 1e-10 relative
  - [ ] layer 2: each tool's fitted parameters evaluated under both likelihood definitions; under its own definition each scores at least as well as the other within the stated tolerance; any shortfall reported per series, never averaged
  - [ ] the committed series include simulated GARCH-t and a sample of real-shaped synthetic series; no real data is committed
  - [ ] the tolerance chosen for layer 2 is recorded in an ADR 0002 amendment

**A4-14 — Timing and memory on a synthetic year** ([norn#18](https://github.com/rtrimble13/norn/issues/18))
- Labels: `op-forecasts`, `milestone:VM-A4`
- Goal: evidence that the estimation core fits the budgets before artifacts are written.
- RV-IDs: RV16. ADRs: 0005. Blocked by: A4-10.
- Acceptance:
  - [ ] `scripts/time_run.py`: one synthetic year, 5,300 securities, every Phase A volatility model, 4 cores
  - [ ] wall time and peak memory recorded in `docs/performance-budgets.md` against the budget
  - [ ] the month-end refit night and an ordinary night measured separately

### VM-A5 — Returns and CMAs

Scope: the security-return benchmarks, asset-class proxies, the CMAs with stated
assumptions and bands, the asset-class covariance, the reverse-optimization
cross-check, and long-horizon volatility. Depends on: VM-A4. RV-IDs: RV1, RV13. ADRs:
[0003](docs/adr/0003-catalog-benchmarks-and-promotion.md),
[0004](docs/adr/0004-coverage-universe-aggregates-and-asset-classes.md).

Deliverables: `norn.returns`, `norn.cma`, `norn.covariance`; the configurations of
`us_ret_v1@1` and `us_cma_v1@1` in `norn.model`.

Tests: closed forms (3) for the shrinkage, the CAPM arithmetic and the yield-and-roll
approximation; the covariance PSD refusal; the leakage test extended to the new
inputs (4); the golden values (9).

Exit criteria: return benchmarks at 21, 63, 126 and 252 sessions with predictive
standard deviations on the fixture; CMAs for every class with a proxy, absent classes
listed; a non-PSD covariance refused (exit 4); the reverse-optimization cross-check
reported beside the CMAs.

#### Drafted issues

**A5-1 — Security-return benchmarks** ([norn#19](https://github.com/rtrimble13/norn/issues/19))
- Labels: `op-forecasts`, `milestone:VM-A5`
- Goal: the shrunk mean and the CAPM-implied return, month-end, with predictive standard deviations.
- RV-IDs: RV1, RV13. ADRs: 0003. Blocked by: VM-A4 (A4-3, A4-9).
- Acceptance:
  - [ ] James–Stein shrinkage toward the peer mean as the methodology defines the peer
  - [ ] CAPM-implied: rf + Vasicek-shrunk β × ERP, the ERP from the configuration
  - [ ] horizons 21, 63, 126, 252 at month-end; 252 sessions of history required
  - [ ] one security worked by hand for each
  - [ ] no 1- or 5-session return forecast is produced

**A5-2 — Asset-class proxies** ([norn#20](https://github.com/rtrimble13/norn/issues/20))
- Labels: `op-forecasts`, `milestone:VM-A5`
- Goal: one return series per class, from its stated proxy, never spliced.
- RV-IDs: RV1. ADRs: 0004. Blocked by: A4-1, A4-9.
- Acceptance:
  - [ ] the classes and proxies of ADR 0004 decision 8, by `security_id`, in `us_cma_v1`'s configuration
  - [ ] Treasury duration buckets from the curve read as of each origin
  - [ ] a class before its proxy lists is absent, and its absence is listed in the output

**A5-3 — CMAs and bands** ([norn#21](https://github.com/rtrimble13/norn/issues/21))
- Labels: `op-forecasts`, `milestone:VM-A5`
- Goal: 3-, 5- and 10-year assumptions per class, geometric and arithmetic, with bands.
- RV-IDs: RV1, RV13. ADRs: 0003, 0008. Blocked by: A5-2.
- Acceptance:
  - [ ] equity by building blocks with fixed inflation and real-growth assumptions from the configuration, stated as assumptions in every table
  - [ ] Treasuries by starting yield plus roll-down; cash from DTB3
  - [ ] geometric and arithmetic forms; bands per the methodology
  - [ ] changing an assumption changes the model hash (tested)

**A5-4 — Asset-class covariance** ([norn#22](https://github.com/rtrimble13/norn/issues/22))
- Labels: `op-forecasts`, `milestone:VM-A5`
- Goal: Ledoit–Wolf and EWMA covariance over the classes present, PSD or refused.
- RV-IDs: RV1, RV13. ADRs: 0003, 0004. Blocked by: A5-2.
- Acceptance:
  - [ ] computed over the window in which every present class has data
  - [ ] the Ledoit–Wolf shrinkage intensity matches a hand computation on a small example
  - [ ] a planted non-PSD input is refused (exit 4), never repaired
  - [ ] symmetric to machine precision; packed upper triangle in the artifact

**A5-5 — Reverse-optimization cross-check and long-horizon volatility** ([norn#23](https://github.com/rtrimble13/norn/issues/23))
- Labels: `op-forecasts`, `milestone:VM-A5`
- Goal: implied returns from stated reference weights beside the CMAs; 3-, 5- and 10-year volatility.
- RV-IDs: RV1, RV13. ADRs: 0003. Blocked by: A5-3, A5-4.
- Acceptance:
  - [ ] reference weights are in the configuration and named in every output
  - [ ] the implied returns are reported, never substituted for a CMA
  - [ ] long-horizon volatility for aggregates and classes at 756, 1,260 and 2,520 sessions, month-end, labelled as a track record without significance claims

### VM-A6 — Artifacts and runs

Scope: the writer, the manifest (contract v1, vendored), run state, `norn compute`,
`norn backfill` in chunks, `norn run reproduce`, model versions and the series
registry export, and the lifecycle commands. Depends on: VM-A4; fafnir VM-A2 for the
contract. RV-IDs: RV4, RV7. ADRs: [0006](docs/adr/0006-data-in-artifacts-out.md),
[0008](docs/adr/0008-versions-registry-and-lifecycle.md),
[0009](docs/adr/0009-agent-operability.md).

Deliverables: `norn.artifacts` (writer, manifest, registry, `config_hash`, vendored
schemas); `norn.state`; `norn.run`; `norn.reproduce`; `norn.library`; the commands
`compute`, `backfill`, `run reproduce`, `registry export`, `series add`, `series
retire`, `model new`, `model publish`.

Tests: artifact contract (7); reproduction and determinism (8); interface (10),
including the lifecycle refusals.

Exit criteria: a fixture artifact validates against the vendored schema and is
accepted by fafnir's loader (VM-A7's test); `config_hash` reproduces fafnir's example;
a run reproduced from its manifest matches; a chunked backfill equals one run within
tolerance and resumes after interruption; a published version cannot be edited.

#### Drafted issues

**A6-1 — Vendor the contract and the model hash** ([norn#24](https://github.com/rtrimble13/norn/issues/24))
- Labels: `op-forecasts`, `milestone:VM-A6`
- Goal: fafnir's schemas, byte for byte, and one `config_hash`.
- RV-IDs: RV4, RV7. ADRs: 0006, 0008. Blocked by: fafnir VM-A2 released.
- Acceptance:
  - [ ] `forecast-manifest.schema.json` and `forecast-registry.schema.json` under `src/norn/artifacts/schema/`, sha256 recorded in `tests/test_registry.py`
  - [ ] fafnir's example manifest and registry validate
  - [ ] `norn.artifacts.registry.config_hash` reproduces the example model's published hash
  - [ ] norn's term structure, cap and blend, and VaR/ES reproduce the expected derived values in the contract's examples, the same values `duk.datasource.forecast_horizons` is held to (fafnir ADR 0038)
  - [ ] no other module computes a hash of a model

**A6-2 — The artifact writer and manifest** ([norn#25](https://github.com/rtrimble13/norn/issues/25))
- Labels: `op-forecasts`, `milestone:VM-A6`
- Goal: complete, self-describing artifacts in the contract's layout and encoding.
- RV-IDs: RV4. ADRs: 0006. Blocked by: A6-1, VM-A4.
- Acceptance:
  - [ ] the five security datasets by year and the small tables, sorted, with `run_id`
  - [ ] zstd 3, dictionary off, BYTE_STREAM_SPLIT on floats; float32 values, float64 state and parameters
  - [ ] missing is null, never NaN or zero
  - [ ] the manifest's code block names `norn_version`, `norn_git_sha`, `arch_version`; every read's lineage; file checksums and row counts
  - [ ] the writer refuses (exit 4) an artifact with `training_end > origin`, a non-finite stored value or a summary that disagrees with the rows
  - [ ] bytes per security-date measured on the synthetic year and recorded
  - [ ] the golden fixture's expected outputs (the artifact and the expected `duk forecast` reads) generated and committed for fafnir to copy

**A6-3 — Run state, the derived run id and `norn compute`** ([norn#26](https://github.com/rtrimble13/norn/issues/26))
- Labels: `op-forecasts`, `milestone:VM-A6`
- Goal: a run that starts from the previous run's state and names itself from its inputs.
- RV-IDs: RV4, RV9. ADRs: 0006. Blocked by: A6-2.
- Acceptance:
  - [ ] state under `--state-dir`, one immutable directory per model version and session, recorded as a `norn_state` input
  - [ ] a run without its state refuses (exit 3); state staged and checked before publishing
  - [ ] the run id is a uuid5 of the inputs; recomputing gives the same id and bytes
  - [ ] a dirty checkout refused unless `--allow-dirty` (research only)
  - [ ] `--run-type daily` writes `live`; `backfill` and `research` write `backfilled`

**A6-4 — `norn backfill` in chunks** ([norn#27](https://github.com/rtrimble13/norn/issues/27))
- Labels: `op-forecasts`, `milestone:VM-A6`
- Goal: long ranges in month-end-aligned chunks with a lookback buffer, resumable.
- RV-IDs: RV9, RV16. ADRs: 0005, 0009. Blocked by: A6-3.
- Acceptance:
  - [ ] chunk boundaries on month-ends; each chunk reads its lookback buffer
  - [ ] an interrupted backfill resumes from its last completed chunk
  - [ ] chunked output equals one run within the reproduction tolerance
  - [ ] peak memory depends on the chunk size, measured at two sizes

**A6-5 — `norn run reproduce`** ([norn#28](https://github.com/rtrimble13/norn/issues/28))
- Labels: `op-forecasts`, `milestone:VM-A6`
- Goal: re-run any manifest and prove the match.
- RV-IDs: RV4. ADRs: 0006. Blocked by: A6-3.
- Acceptance:
  - [ ] identical flags, counts, codes and identifiers; floats within 1e-9 relative
  - [ ] a changed input marker, state or diagnostics configuration is reported by name
  - [ ] a mismatch exits 6

**A6-6 — Model versions and the registry export** ([norn#29](https://github.com/rtrimble13/norn/issues/29))
- Labels: `op-forecasts`, `milestone:VM-A6`
- Goal: `us_vol_v1@1`, `us_ret_v1@1`, `us_cma_v1@1` defined and exported as fafnir reads them.
- RV-IDs: RV7. ADRs: 0008. Blocked by: A6-1.
- Acceptance:
  - [ ] the three configurations in `norn.model`, every output-changing number in them
  - [ ] each series a registry row (target, model, method, horizons, level, role)
  - [ ] realized estimators registered as model-independent definitions with `definition_version`
  - [ ] `norn registry export` validates against the vendored schema
  - [ ] a published version whose configuration no longer hashes to its value is refused (exit 3)

**A6-7 — The lifecycle commands** ([norn#30](https://github.com/rtrimble13/norn/issues/30))
- Labels: `op-forecasts`, `milestone:VM-A6`
- Goal: series and model versions added and retired without a schema change.
- RV-IDs: RV7, RV9. ADRs: 0008, 0009. Blocked by: A6-6.
- Acceptance:
  - [ ] `norn series add` writes a definition and a series-only registry file at `research`; the production hash does not move
  - [ ] `norn model new --add/--remove/--set` writes a draft and its registry file; the predecessor is byte-for-byte unchanged
  - [ ] removing a benchmark that a remaining challenger is scored against is refused
  - [ ] `norn model publish` requires `--yes` or `--dry-run`; a published file is never rewritten
  - [ ] `norn series retire` refuses a production series without a replacement, allows only `deprecated` with one; `--purge` exits 2 naming `fafnir forecast purge`
  - [ ] every writing command has `--dry-run`

### VM-A8 — Scoring and diagnostics (norn's part)

Scope: realized targets at maturity, the pending rule, the generic and model
evaluation layers, accuracy aggregates, fit diagnostics, thresholds, `norn score` and
`norn diagnose`. fafnir loads the results in its part. Depends on: VM-A5, VM-A6;
fafnir VM-A7 to load. RV-IDs: RV3, RV6. ADRs:
[0003](docs/adr/0003-catalog-benchmarks-and-promotion.md),
[0007](docs/adr/0007-evaluation-and-diagnostics.md).

Deliverables: `norn.evaluation.generic`, `norn.evaluation.model`, `DiagnosticsConfig`
version 1, `norn score`, `norn diagnose`, the evaluation report used for promotion.

Tests: scoring correctness on hand-computed examples (6); no target before maturity
and the pending rule (6); import isolation of the generic layer (10); a planted breach
exits 5.

Exit criteria: every statistic matches its hand-computed example; a target spanning an
unloaded delisting is pending and is scored once the return arrives, with aggregates
recomputed; accuracy rows carry pending and refused counts and never pool live with
backfilled; fafnir loads a fixture score artifact.

#### Drafted issues

**A8-1 — Realized targets, maturity and the pending rule** ([norn#31](https://github.com/rtrimble13/norn/issues/31))
- Labels: `op-forecasts`, `milestone:VM-A8`
- Goal: targets built only after maturity, survivorship-free, with pending and refused counted.
- RV-IDs: RV2, RV3. ADRs: 0003, 0007. Blocked by: A6-3.
- Acceptance:
  - [ ] target for origin t, horizon h built from sessions t+1…t+h only when the as-of is ≥ t+h; earlier refuses (exit 4)
  - [ ] a window with a delisting uses fu's imputed delisting return (the `total_return` on the row fu flags `return_imputed`), with the fu run recorded in the target's lineage; without it the target is `pending`
  - [ ] a fund or ETF that closes gets zero after its last bar; another uncovered security is `refused`, counted by reason
  - [ ] an aggregate with a pending member is pending
  - [ ] a later score run resolves a pending target when the return arrives and recomputes the aggregates it touches (fixture: the second delisting's return added)

**A8-2 — The generic evaluation layer** ([norn#32](https://github.com/rtrimble13/norn/issues/32))
- Labels: `op-forecasts`, `milestone:VM-A8`
- Goal: one implementation of every forecast test, importing nothing from norn.
- RV-IDs: RV3, RV6. ADRs: 0007. Blocked by: A1-1.
- Acceptance:
  - [ ] QLIKE, MSE, Mincer–Zarnowitz, Diebold–Mariano, Kupiec, Christoffersen (independence and conditional coverage), the methodology's ES backtest, out-of-sample R², Clark–West, Newey–West HAC
  - [ ] each matches a hand-computed example committed with its arithmetic
  - [ ] the HAC lag count has no default; a test that h-session callers pass ≥ h − 1
  - [ ] a test: the module imports nothing else from norn

**A8-3 — The model evaluation layer and accuracy aggregates** ([norn#33](https://github.com/rtrimble13/norn/issues/33))
- Labels: `op-forecasts`, `milestone:VM-A8`
- Goal: every series scored against its target and its benchmark, aggregated with its denominators.
- RV-IDs: RV3, RV6. ADRs: 0007. Blocked by: A8-1, A8-2.
- Acceptance:
  - [ ] aggregates by series, level, horizon, month, provenance, `input_dq` and fallback
  - [ ] each row: scored, pending and refused counts
  - [ ] live and backfilled never pooled
  - [ ] fit diagnostics: Ljung–Box on z and z², sign bias for GJR, convergence and fallback rates by reason, persistence and κ distributions, refit-to-refit parameter change, HAR coefficient signs, term-structure consistency
  - [ ] fu's one-day risk forecasts scored when the fixture holds a fu run; absent fu runs are reported, not zero

**A8-4 — Thresholds, `norn diagnose` and `norn score`** ([norn#34](https://github.com/rtrimble13/norn/issues/34))
- Labels: `op-forecasts`, `milestone:VM-A8`
- Goal: alerts from exit codes, thresholds outside the model hash.
- RV-IDs: RV6, RV9. ADRs: 0007, 0009. Blocked by: A8-3.
- Acceptance:
  - [ ] `DiagnosticsConfig` version 1 recorded as a `norn_diagnostics` input; its hash in the run id, not in the model hash
  - [ ] `norn diagnose` exits 5 on any breach and lists breaches in JSON; `--diagnostics FILE` re-judges without changing the artifact
  - [ ] `norn score` is idempotent for the same as-of
  - [ ] first thresholds written, marked for review at G3

**A8-5 — The evaluation report for promotion** ([norn#35](https://github.com/rtrimble13/norn/issues/35))
- Labels: `op-forecasts`, `milestone:VM-A8`
- Goal: the evidence a model version is published on, reproducible from stored runs.
- RV-IDs: RV3. ADRs: 0003, 0007. Blocked by: A8-3.
- Acceptance:
  - [ ] each challenger against its benchmark per level and horizon: QLIKE, Diebold–Mariano with HAC lags ≥ h − 1, with and without fallback rows, live and backfilled apart
  - [ ] the long-horizon and CMA track records, explicitly without significance claims
  - [ ] names the model version, origins, runs and pending count it rests on

### VM-A11 — Backfill (norn's part)

Scope: the pilot (1–3 years, reviewed at G3), the independent audit (G4), the full
history from 2001 (G5, after VP1). The loads, promotions and host runs are the
operator's, through fafnir's `fafnir-forecasts` skill. Depends on: VM-A8; fafnir VM-A9,
VM-A10; G2; VP1 before the full load. RV-IDs: RV1, RV2, RV3, RV16.

Deliverables: the pilot runs and their report; the audit's findings closed; the chunk
plan and measured full backfill; the first published versions.

Tests: the audit (beyond CI); reproduction of a real pilot run from its manifest (8).

Exit criteria: G3, G4 and G5 passed; the full history from 2001-01-02 loaded; measured
time, memory and bytes against fafnir's sizing report.

#### Drafted issues

**A11-1 — The pilot and its report (G3)** ([norn#36](https://github.com/rtrimble13/norn/issues/36))
- Labels: `op-forecasts`, `milestone:VM-A11`
- Goal: 1–3 years of every Phase A family on the real universe, with the evidence G3 reviews.
- RV-IDs: RV1, RV3, RV16. ADRs: 0003, 0005, 0007. Blocked by: VM-A8, fafnir VM-A9 and VM-A10, G2.
- Acceptance:
  - [ ] the pilot runs as `research`, loaded to fafnir's development store by the operator
  - [ ] accuracy against the benchmarks (A8-5's report), DQ results (SQL and dorq), fallback and pending counts
  - [ ] measured time, memory and bytes against the sizing report
  - [ ] the thresholds of A8-4 reviewed and amended in ADR 0007 if changed

**A11-2 — Close the independent audit (G4)** ([norn#37](https://github.com/rtrimble13/norn/issues/37))
- Labels: `op-forecasts`, `milestone:VM-A11`
- Goal: a reviewer who did not write the code checks walk-forward, point-in-time and scoring against the methodology.
- RV-IDs: RV2, RV3, RV10. ADRs: 0005, 0007. Blocked by: A11-1.
- Acceptance:
  - [ ] each finding recorded in this roadmap with its status
  - [ ] each fix has a test that fails on the audited release
  - [ ] the owner signs off G4

**A11-3 — Publish the first versions on the pilot's evidence** ([norn#38](https://github.com/rtrimble13/norn/issues/38))
- Labels: `op-forecasts`, `milestone:VM-A11`
- Goal: `us_vol_v1`, `us_ret_v1` and `us_cma_v1` published, with each challenger `active` only where it beat its benchmark.
- RV-IDs: RV3, RV7. ADRs: 0003, 0008. Blocked by: A11-2.
- Acceptance:
  - [ ] the evaluation report states, per family, horizon and level, which challengers beat their benchmark
  - [ ] those that did are `active`; those that did not stay `candidate`: computed, stored, scored, never the default
  - [ ] the owner's decision at G3 recorded; it is revisited at G6 on the full history
  - [ ] `norn model publish --yes` run by the owner's decision; registry files handed to the operator
  - [ ] an ADR records the evaluation and the decision

**A11-4 — The full backfill (G5)** ([norn#39](https://github.com/rtrimble13/norn/issues/39))
- Labels: `op-forecasts`, `milestone:VM-A11`, `owner:operator`
- Goal: full history from 2001-01-02, in chunks, outside the nightly window and never beside fu's M9 backfill.
- RV-IDs: RV1, RV16. ADRs: 0005, 0006. Blocked by: A11-3, VP1, G5.
- Acceptance:
  - [ ] a chunk plan with expected time per chunk, from A11-1's measurements
  - [ ] every chunk's run id, time, peak memory and bytes recorded
  - [ ] one chunk reproduced from its manifest on the host

### VM-A12 — Skills and runbooks (norn's part)

Scope: the `add-series`, `retire-series` and `promote-model` skills under
`.claude/skills/`, and the runbooks they cite. fafnir writes the `fafnir-forecasts`
skill and the unit. Depends on: VM-A11's pilot. RV-IDs: RV9, RV12. ADR:
[0009](docs/adr/0009-agent-operability.md).

Deliverables: three skills with references; `docs/runbooks/` (adding a series,
retiring a series, a new model version and its promotion, reproducing a run).

Tests: interface tests of the commands the skills call already exist (VM-A6); the
skills are exercised end to end, not unit-tested.

Exit criteria: an agent has added and retired a real series end to end with the
skills, before G6.

#### Drafted issues

**A12-1 — The `add-series` skill and runbook** ([norn#40](https://github.com/rtrimble13/norn/issues/40))
- Labels: `op-forecasts`, `milestone:VM-A12`
- Goal: an agent adds a series from specification to a draft model version, handing host steps to fafnir.
- RV-IDs: RV7, RV12. ADRs: 0008, 0009. Blocked by: A11-1.
- Acceptance:
  - [ ] states what the agent does unasked and what needs the owner, as fu's add-factor does
  - [ ] specification, implementation, the leakage test and a value by hand, research runs, evaluation against the benchmark, ADR, pull request
  - [ ] refusals table: each exit code and message the commands give, and what it means
  - [ ] cites `docs/runbooks/add-series.md`; hands host steps to `fafnir-forecasts`

**A12-2 — The `retire-series` skill and runbook** ([norn#41](https://github.com/rtrimble13/norn/issues/41))
- Labels: `op-forecasts`, `milestone:VM-A12`
- Goal: soft retirement, through a new version when the series is in production.
- RV-IDs: RV7, RV12. ADRs: 0008, 0009. Blocked by: A11-1.
- Acceptance:
  - [ ] the two cases (not in production; in production) with their commands
  - [ ] the purge described only as fafnir's operator command, after the owner confirms
  - [ ] cites `docs/runbooks/retire-series.md`

**A12-3 — The `promote-model` skill and runbooks** ([norn#42](https://github.com/rtrimble13/norn/issues/42))
- Labels: `op-forecasts`, `milestone:VM-A12`
- Goal: a draft version to production, with every gate the owner holds.
- RV-IDs: RV9, RV12. ADRs: 0003, 0008, 0009. Blocked by: A11-3.
- Acceptance:
  - [ ] backfill (owner-approved), evaluation report, `model publish --yes` (owner), then registry sync, load and `fafnir forecast promote` (operator)
  - [ ] never proposes a challenger as `active` without an evaluation report showing it beat its benchmark
  - [ ] cites `docs/runbooks/new-model-version.md` and `docs/runbooks/reproduce-run.md`

**A12-4 — Exercise the skills on a real series** ([norn#43](https://github.com/rtrimble13/norn/issues/43))
- Labels: `op-forecasts`, `milestone:VM-A12`
- Goal: the master's definition of done: a real series added and retired end to end by an agent.
- RV-IDs: RV7, RV12. ADRs: 0008. Blocked by: A12-1, A12-2.
- Acceptance:
  - [ ] a real series added (for example a horizon or an aggregate), evaluated, and retired
  - [ ] every command and hand-off recorded in the pull request
  - [ ] any defect found filed and fixed before G6

### VM-A14 — Phase A handover (norn's part)

Scope: documentation complete, norn's rows of the traceability matrix, G6's evidence.
Depends on: all of Phase A. RV-IDs: RV8, RV11.

Deliverables: the methodology completed; usage guides with runnable examples (CLI,
library, reading diagnostics and accuracy); the artifact contract reference generated
from the vendored schema; this roadmap current; norn's rows of the master's
traceability matrix with evidence.

Exit criteria: every example runs in CI against the fixture; a real run reproduced
from its manifest; measured disk, memory and runtime reported against the sizing
report; G6 signed off.

#### Drafted issues

**A14-1 — Complete the documentation** ([norn#44](https://github.com/rtrimble13/norn/issues/44))
- Labels: `op-forecasts`, `milestone:VM-A14`
- Goal: a reader can use and audit norn without the code.
- RV-IDs: RV8. ADRs: all. Blocked by: A12-4.
- Acceptance:
  - [ ] methodology complete; usage guides with examples that run in CI
  - [ ] the artifact contract reference generated from the vendored schema
  - [ ] every ADR *Accepted*, with amendments for what building changed

**A14-2 — G6 evidence from norn** ([norn#45](https://github.com/rtrimble13/norn/issues/45))
- Labels: `op-forecasts`, `milestone:VM-A14`
- Goal: norn's rows of the traceability matrix, with evidence in each.
- RV-IDs: RV4, RV11, RV16. ADRs: 0006. Blocked by: A11-4.
- Acceptance:
  - [ ] a real historical run reproduced from its manifest on the host, matching
  - [ ] the full-history accuracy report from norn's evaluation layer
  - [ ] measured disk, memory and runtime against the sizing report
  - [ ] every RV row norn delivers has a link to its evidence

## Phase B

Starts when fu's M9 is loaded into production and `duk factor` is released at that
state (VM-B0). **Each milestone writes its own ADR when it starts**, because its design
depends on the factor data as loaded; the issues below are completed with that ADR.
Each Phase B series names the fu model version it reads, and a new fu production
version is a new norn model version for every series that reads it.

### VM-B1 — F(h)

Scope: the horizon term structure of fu's factor covariance, from fu's factor returns
and its one-session covariance. Depends on: VM-B0. RV-IDs: RV1. ADRs: a new norn ADR
at the start; [0003](docs/adr/0003-catalog-benchmarks-and-promotion.md) (covariance
scope).

Deliverables: F(h) for the stored horizons, its storage agreed with fafnir, its
scoring against realized factor covariance.

Tests: closed forms for the term structure (3); PSD on every origin; synthetic
recovery on simulated factor returns (1); the leakage test extended to the factor
reads (4).

Exit criteria: F(h) PSD on every origin or refused; scored against realized factor
covariance; the ADR accepted.

#### Drafted issues

**B1-1 — Decide the F(h) method and its storage**
- Labels: `op-forecasts`, `milestone:VM-B1`
- Goal: an accepted ADR for the term-structure method, the fu version read, and what fafnir stores versus derives.
- RV-IDs: RV1, RV11. ADRs: new; 0003, 0006. Blocked by: VM-B0.
- Acceptance:
  - [ ] the method, its horizons and its scoring decided against fu's loaded data
  - [ ] the storage and derive-on-read split agreed with fafnir's Phase B ADR
  - [ ] the registry rows name the fu model version

**B1-2 — Implement F(h)**
- Labels: `op-forecasts`, `milestone:VM-B1`
- Goal: F(h) on every origin, PSD or refused.
- RV-IDs: RV1. ADRs: B1-1's. Blocked by: B1-1.
- Acceptance:
  - [ ] matches the closed form on a small example
  - [ ] a non-PSD result refused (exit 4), never repaired
  - [ ] synthetic recovery and the leakage test extended to `factor_returns` and `factor_covariance`

### VM-B2 — Specific volatility and the composed security variance

Scope: volatility models (GARCH, HAR or EWMA) on fu's specific returns; the composed
security variance x′F(h)x + s²(h); promotion over Phase A's univariate models only by
beating them (QLIKE, Diebold–Mariano). Depends on: VM-B1. RV-IDs: RV1, RV3. ADRs: a new
norn ADR; [0003](docs/adr/0003-catalog-benchmarks-and-promotion.md),
[0007](docs/adr/0007-evaluation-and-diagnostics.md).

Deliverables: specific-volatility series; the composed variance; the evaluation
report against the univariate models.

Tests: composition worked by hand; synthetic recovery of specific-volatility
parameters; leakage over exposures (an exposure is used only from its date); scoring
on hand-computed examples (6).

Exit criteria: the composed variance scored against EWMA, GARCH and HAR at 1, 21 and 63
sessions on the same securities; primary only where it wins, by the ADR 0003 rule.

#### Drafted issues

**B2-1 — Decide the specific models and the composition**
- Labels: `op-forecasts`, `milestone:VM-B2`
- Goal: an accepted ADR for the specific-return models, exposure timing and coverage gaps.
- RV-IDs: RV1, RV11. ADRs: new; 0003. Blocked by: B1-2.
- Acceptance:
  - [ ] the model for specific returns chosen with evidence from fu's loaded pilot
  - [ ] the rule for securities fu does not cover: they keep the univariate forecast, flagged

**B2-2 — The composed variance and its evaluation**
- Labels: `op-forecasts`, `milestone:VM-B2`
- Goal: x′F(h)x + s²(h) per covered security, and the comparison that decides whether it is primary.
- RV-IDs: RV1, RV3. ADRs: B2-1's; 0003, 0007. Blocked by: B2-1.
- Acceptance:
  - [ ] composition matches a hand example to 1e-12
  - [ ] the evaluation report against the univariate models at 1, 21 and 63 sessions, HAC lags ≥ h − 1
  - [ ] primary only where it beats them; otherwise the univariate model stays primary and the report says so

### VM-B3 — Factor-premia forecasts and factor-implied returns

Scope: forecasts of the factor premia and the security returns they imply, scored
against Phase A's benchmarks (out-of-sample R², Clark–West). Depends on: VM-B0.
RV-IDs: RV1, RV13. ADRs: a new norn ADR;
[0003](docs/adr/0003-catalog-benchmarks-and-promotion.md).

Deliverables: premia forecasts; factor-implied returns at 21, 63, 126 and 252
sessions; their evaluation report.

Tests: hand-computed implied returns; the leakage test over exposures and factor
returns; scoring on hand-computed examples (6).

Exit criteria: scored against the shrunk mean and CAPM-implied benchmarks; `active`
only by beating them.

#### Drafted issues

**B3-1 — Decide the premia method**
- Labels: `op-forecasts`, `milestone:VM-B3`
- Goal: an accepted ADR for premia estimation, shrinkage and horizons, including decay after publication.
- RV-IDs: RV1, RV11. ADRs: new; 0003. Blocked by: VM-B0.
- Acceptance:
  - [ ] the method and its benchmark comparison decided
  - [ ] what is stored and what is derived agreed with fafnir

**B3-2 — Factor-implied returns and their scoring**
- Labels: `op-forecasts`, `milestone:VM-B3`
- Goal: implied returns scored against Phase A's track records.
- RV-IDs: RV1, RV13. ADRs: B3-1's; 0007. Blocked by: B3-1.
- Acceptance:
  - [ ] out-of-sample R² and Clark–West against both benchmarks, HAC lags ≥ h − 1
  - [ ] promoted only by beating them; the report states the result either way

### VM-B5 — ETF look-through (norn's part)

Scope: N-PORT holdings carried as units between filings, look-through exposures and
composed risk for US-equity ETFs, refused below 95% covered weight; returns-based
exposures as the cross-check and the method before 2019. Depends on: VM-B2; fafnir
VM-B4 (N-PORT). RV-IDs: RV1, RV13. ADRs: a new norn ADR (VM-B5's, per the master);
[0004](docs/adr/0004-coverage-universe-aggregates-and-asset-classes.md).

Deliverables: look-through exposures and risk; the returns-based cross-check.

Tests: units drifting with prices on a hand example; the leakage test over holdings
(used only from the filing's acceptance date); the coverage refusal.

Exit criteria: look-through for every eligible US-equity ETF, with the coverage rule
applied and the cross-check reported.

#### Drafted issues

**B5-1 — Decide look-through**
- Labels: `op-forecasts`, `milestone:VM-B5`
- Goal: an accepted ADR for units between filings, the residual for cash, fees and uncovered holdings, and the coverage threshold.
- RV-IDs: RV1, RV11. ADRs: new; 0004. Blocked by: B2-2, fafnir VM-B4.
- Acceptance:
  - [ ] the 95% covered-weight rule and the residual stated
  - [ ] eligibility (US-equity ETFs only) stated, with what is excluded and why

**B5-2 — Look-through exposures and risk**
- Labels: `op-forecasts`, `milestone:VM-B5`
- Goal: ETF risk consistent with fu's covariance where holdings allow it.
- RV-IDs: RV1, RV13. ADRs: B5-1's. Blocked by: B5-1.
- Acceptance:
  - [ ] holdings used only from their acceptance date (leakage test)
  - [ ] below 95% covered weight refused; the ETF keeps its univariate forecast, flagged
  - [ ] returns-based exposures reported beside holdings-based ones, and used alone before 2019

## Phase C

Starts when the macro effort serves its series by vintage. Each milestone is a new
version of the model it changes, with its own ADR, and extends the leakage test to its
new read by vintage.

### VM-C1 — Breakeven and survey inflation in the CMAs

Scope: replace `us_cma_v1`'s fixed inflation assumption with breakeven and survey
inflation, read by vintage through `duk`. Depends on: the macro effort. RV-IDs: RV1.
ADRs: a new norn ADR; [0003](docs/adr/0003-catalog-benchmarks-and-promotion.md),
[0008](docs/adr/0008-versions-registry-and-lifecycle.md).
Deliverables: a new `us_cma_v1` version. Tests: leakage by vintage; a CMA worked by
hand. Exit criteria: the new version's CMA tables name the source and vintage of the
inflation input.

#### Drafted issues

**C1-1 — Read inflation by vintage and decide its use**
- Labels: `op-forecasts`, `milestone:VM-C1`
- Goal: an accepted ADR and a `norn.data` read of breakeven and survey inflation as known at each origin.
- RV-IDs: RV1, RV2. ADRs: new; 0006. Blocked by: the macro effort's release of the series.
- Acceptance:
  - [ ] the read added to `norn.data` and the leakage test
  - [ ] a vintage published after the origin is never used

**C1-2 — A `us_cma_v1` version with inflation from data**
- Labels: `op-forecasts`, `milestone:VM-C1`
- Goal: CMAs whose inflation term is data, not an assumption.
- RV-IDs: RV1. ADRs: C1-1's; 0008. Blocked by: C1-1.
- Acceptance:
  - [ ] a new version through `norn model new`; the predecessor unchanged
  - [ ] every CMA table states the source and vintage

### VM-C2 — VIX as benchmark and HAR regressor

Scope: VIX as a benchmark for the market's volatility and a regressor in its HAR
model. Depends on: the macro effort. RV-IDs: RV1, RV3. ADRs: a new norn ADR;
[0003](docs/adr/0003-catalog-benchmarks-and-promotion.md).
Deliverables: a new `us_vol_v1` version. Tests: leakage by vintage; HAR-X recovery on
simulated data. Exit criteria: the market's HAR-X scored against EWMA and VIX.

#### Drafted issues

**C2-1 — Read VIX and decide its roles**
- Labels: `op-forecasts`, `milestone:VM-C2`
- Goal: an accepted ADR for VIX as benchmark and regressor, and its read.
- RV-IDs: RV1, RV2. ADRs: new; 0003. Blocked by: the macro effort's release of VIX.
- Acceptance:
  - [ ] the read added to `norn.data` and the leakage test
  - [ ] the variance-scale conversion of VIX stated in the methodology

**C2-2 — HAR-X for the market**
- Labels: `op-forecasts`, `milestone:VM-C2`
- Goal: a market HAR with VIX, promoted only by beating EWMA.
- RV-IDs: RV1, RV3. ADRs: C2-1's; 0003, 0007. Blocked by: C2-1.
- Acceptance:
  - [ ] synthetic recovery of HAR-X coefficients
  - [ ] scored against EWMA and VIX; active only by beating EWMA

### VM-C3 — Real-growth inputs

Scope: replace `us_cma_v1`'s fixed real-growth assumption with real-growth inputs,
read by vintage. Depends on: the macro effort. RV-IDs: RV1. ADRs: a new norn ADR;
[0008](docs/adr/0008-versions-registry-and-lifecycle.md).
Deliverables: a new `us_cma_v1` version. Tests: leakage by vintage; a building block
worked by hand. Exit criteria: the equity building blocks name the source and vintage
of their growth input.

#### Drafted issues

**C3-1 — Read real growth by vintage**
- Labels: `op-forecasts`, `milestone:VM-C3`
- Goal: an accepted ADR and a `norn.data` read of real-growth series as known at each origin.
- RV-IDs: RV1, RV2. ADRs: new; 0006. Blocked by: the macro effort's release of the series.
- Acceptance:
  - [ ] the read added to `norn.data` and the leakage test

**C3-2 — A `us_cma_v1` version with real growth from data**
- Labels: `op-forecasts`, `milestone:VM-C3`
- Goal: equity building blocks whose growth term is data.
- RV-IDs: RV1. ADRs: C3-1's; 0008. Blocked by: C3-1.
- Acceptance:
  - [ ] a new version through `norn model new`; the predecessor unchanged
  - [ ] every CMA table states the source and vintage

## Later

Not in this project; each would be its own ADR and, where it changes outputs, its own
model version: EGARCH; forecast combinations; filtered historical simulation; Nyblom
stability tests; DCC for asset classes; variance targeting; extraction of
`norn.evaluation.generic` into its own package when a second consumer exists.
