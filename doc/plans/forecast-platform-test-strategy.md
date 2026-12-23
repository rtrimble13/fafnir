# Forecast platform: test strategy

- Status: planning document, 2026-12-06. Part of the planning set of the
  [master roadmap](operation-fafnir-forecasts-master-roadmap.md), reviewed at G1.
- Scope: every repository in the project. norn's own strategy
  ([in `rtrimble13/norn`](https://github.com/rtrimble13/norn/blob/main/docs/test-strategy.md), drafted here
  and moved there at VM-A1) has the detail of its tests; this document says which test lives where,
  what fafnir writes, and what nobody writes.
- Requirement: RV10, tests designed thoughtfully, not excessively. Modelled on the
  [factor platform's test strategy](factor-platform-test-strategy.md).

## Contents

- [Principle](#principle)
- [The tests, and where each lives](#the-tests-and-where-each-lives)
- [The golden fixture](#the-golden-fixture)
- [Where a property is tested twice, on purpose](#where-a-property-is-tested-twice-on-purpose)
- [What fafnir writes, by milestone](#what-fafnir-writes-by-milestone)
- [Which tests each milestone must land](#which-tests-each-milestone-must-land)
- [What nobody writes](#what-nobody-writes)
- [Budget: keeping CI to minutes](#budget-keeping-ci-to-minutes)
- [Beyond CI: validation](#beyond-ci-validation)

## Principle

Test the things that can silently produce a wrong number, and skip the rest. Test
each property once, in the layer that owns it.

A forecast platform can be wrong in ways that look fine:

- a volatility forecast fitted on a window that ran past its origin;
- a GJR-skew-t long horizon built with the symmetric weight 0.5 instead of the
  fit's κ (S2 found `arch`'s analytic forecast does exactly that);
- a horizon derived on read by `duk` differently from how norn scored it;
- an accuracy figure that quietly skipped the securities that later delisted;
- a backtest read that returned a forecast made after its as-of date;
- a load that half applied.

A crash is not the risk; a plausible number is. Each test below exists because it
would catch one such failure. Where two implementations of one rule must exist,
the test that holds them equal is named.

## The tests, and where each lives

| # | Test | What it would catch | Owning layer and repository | Milestone |
|---|---|---|---|---|
| 1 | **Synthetic recovery.** Simulate GARCH(1,1)-t, GJR(1,1)-skew-t and HAR processes, and cross-sections with known β and means, from known parameters and a seed; check the fit recovers them within a tolerance set by the simulation's sampling error (S1 measured bias ≤ 0.004 and RMSE 0.014 to 0.022 at its lengths), never tuned to pass. EWMA is checked exactly | An error in a model's specification, likelihood, distribution or parameter mapping; the shrinkage estimators (James–Stein, Vasicek β, Ledoit–Wolf) pulling the wrong way | norn (the model layer) | VM-A4, VM-A5 |
| 2 | **Reference cross-check, two layers**, against arima-garch. *At fixed parameters:* the filtered variances and every horizon's forecast agree to 1e-10 relative, with matched initialisation. *At fit level:* each tool's parameters are evaluated under both likelihood definitions, and a material shortfall by either tool is reported as a finding, never averaged away. GARCH only: arima-garch has no GJR | A GARCH implementation that is internally consistent but wrong; a silent change in the pinned `arch`'s behaviour | norn (the check, in its own CI job); **arima-garch** owns the tests of its VM-A0 fixes (exit codes, deterministic fits, the Normal log-likelihood constant, no wall-clock in the model file, full-precision forecasts, the filter-only path), which make it a trustworthy reference. **Blocked by VM-A0**; G2 requires it passing | VM-A0; VM-A4 |
| 3 | **Closed forms.** κ = E[z²·1{z<0}] is 0.5 for a symmetric t and matches simulation for a skewed one; each family's multi-step variance from its persistence (α + β + γκ for GJR) matches simulation; a horizon's variance is the sum of its sessions'; VaR and ES of the standardized t and skew-t match numerical integration; the ten-day scaling is the stated approximation; the cap and blend above 63 sessions follows its stated numbers; log, excess (ln(1 + `rf_return`)), geometric and arithmetic conversions and √252 annualization follow the conventions | A long-horizon or tail number that is wrong only at the horizons nobody looks at daily | norn (computes them); fafnir (`duk forecast`'s horizons derived on read are checked against norn's values through test 12) | VM-A4, VM-A5; VM-A9 |
| 4 | **Point-in-time leakage.** Change every input dated after t (prices, corporate actions, rates, DQ flags, fu's delisting return); every output with origin t must be unchanged. A new input path is added to this test in the same change that adds it | Look-ahead, in norn's as-of joins or in a bulk read | norn (on fixture panels); fafnir (`panel_bars`' as-of rule and its lineage block naming what was read; the DQ flags open at an origin from `detected_at` and `resolved_at`) | VM-A4 to VM-A6; VM-A3 |
| 5 | **Walk-forward integrity.** Refits only at month-ends, each on a window that ends at its origin, of at most 2,520 and at least 504 sessions; parameters fixed between refits and the daily filter using returns through t only; HAR re-estimated on the same schedule; the minimum histories (252, 504, 63) refused below, not filled; a failed fit takes the fallback rule and records it; an open input DQ flag produces the row, flagged, with the flag's ids in lineage; every row labelled `live` or `backfilled` | A backtest that looks out of sample and is not; a dropped or silently substituted forecast | norn (the driver) | VM-A4 |
| 6 | **Scoring correctness.** Each loss (QLIKE, squared error), the Diebold–Mariano test with HAC errors of at least h−1 lags, and the VaR and ES backtests on hand-computed cases. The target is sessions t+1 … t+h and is never read before it is complete. The pending rule: a window containing a delisting stays pending until fu's `return_imputed` is loaded, then is scored and the aggregates are recomputed; a fund or ETF that closes gets zero after its last bar; any other uncovered security is refused and counted; an aggregate with a pending member is pending. Flagged and unflagged, live and backfilled, are reported apart | Survivorship bias in the accuracy record; a significance claim with the wrong standard error; a model promoted on a wrong comparison | norn (the generic evaluation layer, which imports nothing else from norn, and the model layer) | VM-A8 |
| 7 | **Reproduction.** `norn run reproduce` on a manifest matches the original: flags, counts and identifiers exactly, floats within 1e-9 relative | An input that changed without the lineage showing it; hidden nondeterminism across machines | norn (on the fixture); the whole system at G6 (a real historical run) | VM-A6; VM-A14 |
| 8 | **Determinism.** The same inputs, configuration and code give a byte-identical artifact: twice in separate processes, and with one worker and with four. No wall-clock or locale in any value; output ordered | Worker scheduling or set iteration leaking into results; a fit that depends on a clock-seeded restart (arima-garch's defect, which `arch` does not have: S2 found its fits byte-identical across runs and processes) | norn | VM-A4, VM-A6 |
| 9 | **The schema and the loader**, against a real PostgreSQL. Migration 0059 up and down; least privilege on the `forecast` schema (writes only by the ingest role; reads through `mart.v_forecast_*`); nothing existing altered (RV17). Idempotency: loading twice gives the same state. Atomicity: a failure at any step leaves nothing visible, and an interrupted rename is repaired. Refusals: a tampered file, a reused `run_id` with different content, an unknown `contract_version`. The artifact contract from both sides: norn writes a fixture artifact that validates against its vendored schema, and fafnir accepts it. A purge removes the version from the store and from its backup copy (ADR 0038) | A partial, duplicated or unauthorised load; norn and the loader disagreeing about the interface; a backup that keeps what the store purged | fafnir (schema, loader, accepting side); norn (writing side of the contract) | VM-A2, VM-A7; VM-A6 |
| 10 | **`duk forecast` contract.** Each read (`models`, `series`, `runs`, `realized`, `vol`, `var`, `returns`, `cma`, `covariance`, `accuracy`, `diagnostics`) against the golden fixture's database and store, over a DSN and over the HTTP API, with the MCP tool listing: columns, types and units. The as-of rule (ADR 0040): a row made after `--as-of` is never returned. `--provenance live\|backfilled\|any`. A pending target reads as pending, never as a zero or a blank. A refused read (a sector aggregate before ADR 0028's history, a range-based estimate for a NAV-only fund) says so | A read whose columns, provenance or point-in-time rule changes unnoticed; a backtest that silently sees the future through the served path | fafnir | VM-A9 |
| 11 | **Output data quality.** Each SQL set-based check (finite values, positive variances, bounds, coverage against the universe and the XNYS calendar, term-structure consistency, the EWMA √λ floor, the asset-class covariance positive semi-definite, the manifest agreeing with the rows) and the two interim checks (stale runs of three or more, sessions missing against the calendar) trips on a fixture built to trip it and passes on the golden fixture. The dorq forecast profile on fixture series built from **S3's fault set**: a ×100 value, a ×100 era, a zero or negative value and a ×5 spike are caught at error; no finding at warn or above on the clean series; the stale run and the single missing session are asserted as **misses**, so the test changes when dorq ships its issues 1 and 2 and the interim checks are retired with it. dorq's findings land in the forecast-only namespace and never block a promotion | A wrong value stored and served because no check could see it; a dorq change that starts blocking production or writing into dorq-efficacy's sample | fafnir | VM-A10 |
| 12 | **The golden end-to-end test.** One fixture, generated from a seed: bulk reads → `norn compute` → artifact → `fafnir forecast load` → `duk forecast` reads, compared with stored expected values. **alpha-tango's** skill checks run against the same fixture's reads and produce their expected sections | A change that moves numbers without anyone deciding it should; a skill that reports a number the reads do not support | norn (the generator and the compute half); fafnir (the reads and the load half); alpha-tango (the skill checks) | VM-A6; VM-A7, VM-A9; VM-A13 |

## The golden fixture

One fixture serves tests 3 (its `duk` side), 9, 10, 11 and 12, so every layer is
tested against the same facts.

**What it holds.** About 50 securities over about three years: 504 sessions of
warm-up for a GARCH fit, then a year of origins with their month-end refits, so the
short horizons mature inside the fixture and the 126- and 252-session targets are
still open at its end. Built to include the hard cases:

- a split and a cash dividend, so total and log returns are checked across both;
- a delisting by bankruptcy, with fu's `return_imputed` supplied, and one by merger,
  without it, so one window is scored and one stays pending;
- an ETF, and a fund with NAV-only bars, so range-based estimators are refused for
  it and computed for the ETF;
- a stale stretch of repeated closes, which trips the interim check and leaves an
  input DQ flag open at an origin;
- a failed fit, which takes the fallback rule;
- a security with less than 504 sessions of history (EWMA and HAR only);
- the risk-free rate, part of the Treasury curve, the market and size-bucket
  aggregates, and two asset-class proxies, so the CMAs and the asset-class
  covariance are computed.

**How it is made.** By a script committed in norn (`scripts/make_golden_fixture.py`),
from a seed, never edited by hand. It writes three sets:

| Set | What | Used by |
|---|---|---|
| The database seed | securities, raw bars, corporate actions, rates, DQ flags; fu's `return_imputed` for the bankruptcy as a factor run artifact made by `fu` itself (as fafnir's factor fixtures are), not an imitation | fafnir's CI |
| The expected bulk reads | the `panel_bars` and `panel_prices` panels norn computes on | fafnir's CI (its reads must produce them); norn's CI (it computes on them) |
| The expected outputs | the run artifact, and the expected `duk forecast` reads, including horizons derived on read | norn's CI (its artifact must equal it); fafnir's CI (its load and reads must produce them); alpha-tango (its skill checks) |

**How fafnir's CI consumes it.** fafnir copies the three sets byte for byte into
`test/fixtures/forecast/golden/`, with checksums and a README naming the norn
version and commit that made them, as `test/fixtures/factor/` does for `fu`.
fafnir never runs norn in CI. Its integration tests (the `integration` marker, the
PostgreSQL 16 service, `FAFNIR_TEST_DSN`, a migrated and seeded database truncated
per test, a temporary directory for the store):

1. seed the database and check that `panel_bars` and `panel_prices` return the
   expected bulk reads;
2. load the expected artifact with `fafnir forecast load`;
3. check every `duk forecast` read, over the DSN and the API, against the expected
   reads: flags, counts and identifiers exactly, floats within 1e-9 relative.

The chain closes because both repositories are held to the same files: fafnir's
reads produce norn's inputs, norn's compute on those inputs produces the artifact,
and fafnir's load and reads of that artifact produce the expected outputs.

**When a deliberate change moves the expected values,** the change, the new values
and the reason are in one pull request in norn, followed by one in fafnir that
copies the files and updates the checksums. The same rule as the contract.

## Where a property is tested twice, on purpose

Four properties are checked in two places, and that is not duplication:

- **Horizons derived on read.** norn derives every horizon from the stored state to
  score and blend; `duk` derives them again to serve them (ADR 0044). Two
  implementations of one closed form must agree, so norn's values are the expected
  ones in the golden fixture and `duk`'s are checked against them (tests 3 and 10).
- **Point in time.** norn's as-of joins and fafnir's bulk reads can each leak the
  future; each is tested where it is written (test 4).
- **The artifact contract** is tested from each side, because either repository can
  break it (test 9).
- **Structural invariants** (finite, positive variances, positive semi-definite
  covariance) are asserted by norn on what it computes and checked by fafnir on what
  is stored (test 11). The second catches a load that corrupted or truncated a
  correct computation.

Everything else is tested in one layer.

## What fafnir writes, by milestone

| Milestone | Tests |
|---|---|
| VM-A2 | Migration 0059 up and down; least privilege on `forecast`; no existing object altered; one production version per model; the manifest and registry JSON schemas against fixtures; `fafnir forecast registry sync` adds, updates and retires a series without a schema change |
| VM-A3 | `panel_bars`: adjusted OHLC across a split and a dividend against hand-computed values; a bar or action recorded after the as-of is absent; the lineage block names what was read; a NAV-only bar passes through as it is (norn refuses the estimator, not fafnir); DSN and API agree |
| VM-A7 | Test 9's loader half: idempotency, atomicity, refusals; the partition register; retention; a purge leaves the store and the backup copy |
| VM-A8 | Accuracy and diagnostic rows load and recompute when a pending target is scored; the pending count is stored |
| VM-A9 | Test 10; test 12's load-and-read half |
| VM-A10 | Test 11 |
| VM-A12 | `scripts/forecast_update.sh`'s handling of each exit code, with the commands faked; the unit's ordering after `fafnir-dq` |

dorq's detection on the fault-set series (test 11) runs against a pinned dorq
release where the test environment has one, and is skipped with a reason where it
does not, as the integration tests are without `FAFNIR_TEST_DSN`. fafnir's side of
the profile (the namespace, never blocking) is tested with dorq's findings faked,
as `test/fafnir/test_dq_dorq_*.py` already do. No test reaches the production API,
FRED or the SEC.

## Which tests each milestone must land

A milestone does not close until its tests are merged and passing.

| Milestone | Repository | Tests it lands |
|---|---|---|
| VP1 | operator | none (host actions) |
| VM-A0 | arima-garch | Its own fixes: a failing command exits non-zero; a repeated fit gives identical bytes; the Normal log-likelihood includes −½·log 2π; the model file has no wall-clock time; forecasts at full precision; the filter-only path equals the forecast at fixed parameters. The Ljung–Box investigation ends in a test if it finds a defect |
| VM-A1 | norn | CI, the version gate, lint and types; the check that the generic evaluation layer imports nothing else from norn |
| VM-A2 | fafnir | See above |
| VM-A3 | fafnir | See above (test 4's fafnir half) |
| VM-A4 | norn | Tests 1 (volatility models), 2 (both layers, once VM-A0 is released), 3 (volatility closed forms, κ), 4 (on fixture panels), 5, 8 |
| VM-A5 | norn | Tests 1 (β, shrinkage, Ledoit–Wolf), 3 (return and CMA conventions); the covariance refused, not repaired, when not positive semi-definite; the reverse-optimization cross-check reproduces its stated reference weights |
| VM-A6 | norn | Test 7; test 8 on the artifact; test 9's writing side; the golden fixture generator and test 12's compute half; `norn series add\|retire` and `norn model new\|publish` change the registry and never the schema |
| VM-A7 | fafnir | See above |
| VM-A8 | norn, fafnir | Test 6; the scoring of fu's one-day risk forecasts on a fixture run; fafnir as above |
| VM-A9 | fafnir | See above |
| VM-A10 | fafnir | See above |
| VM-A11 | all | No new CI tests: the pilot, the audit and the measurements of [the sizing report](forecast-platform-sizing.md) (validation, below) |
| VM-A12 | fafnir, norn | fafnir as above; norn's skills run end to end on the golden fixture in a dry run |
| VM-A13 | alpha-tango | Test 12's skill checks: `volatility-outlook`, `capital-market-assumptions`, `expected-return-review` and `forecast-model-health` produce their expected sections from the golden fixture's reads, and their numbers reconcile with those reads |
| VM-A14 | all | Test 7 on a real historical run; the traceability matrix's evidence |
| VM-B1 | norn, fafnir | F(h) against its closed form and simulation; positive semi-definite at every horizon; its `duk` read |
| VM-B2 | norn, fafnir | Synthetic recovery for the specific-volatility models; x′F(h)x + s²(h) against a hand-computed case; promotion only on a passing comparison |
| VM-B3 | norn, fafnir | Factor-implied returns from known premia and exposures; scored against Phase A's benchmarks by test 6's machinery |
| VM-B4 | fafnir | N-PORT parsing on recorded filings; point in time by acceptance date (test 4 extended); landing to core idempotent; the fund identity map read as of a date, two funds of one trust kept apart, an unlinked ETF counted |
| VM-B5 | norn, fafnir | Look-through refused below 95% covered weight; units carried between filings against hand-computed weights; the returns-based exposures on a simulated ETF |
| VM-B6 | all | The golden fixture extended to Phase B; test 7 on a Phase B run |
| VM-C1 to VM-C3 | norn | Each macro input read by vintage, added to test 4 |

## What nobody writes

- Tests of trivial wrappers: a click command that only passes arguments through.
- Tests of `arch`'s internals. It is a pinned third-party library; norn tests its
  use of it (tests 1, 2, 3 and 8), not its optimizer.
- A comparison of fitted `arch` and arima-garch forecasts at a loose tolerance. S2
  showed they legitimately differ by initialisation (up to 47% at 252 sessions when
  persistence is near 1); a loose tolerance would hide that rather than control it.
  Test 2's two layers replace it.
- Mock-heavy tests of database internals. The loader is tested against a real
  PostgreSQL, or not at all.
- Snapshots of large outputs. The golden fixture is small on purpose, and it is the
  only stored-values test.
- Tests written to reach a coverage percentage.
- The same property at every layer. A model's arithmetic is tested in norn; fafnir
  does not re-test it through the loader. fu's delisting imputation is fu's; norn
  tests only that it reads the value and applies the pending rule.
- Tests of dorq's detection logic. dorq tests dorq; fafnir tests only what its
  forecast profile is configured to catch and miss, and where the findings go.
- Snapshot tests of a skill's report wording.
- Statistical "tests" of real market data in CI: that a model beats its benchmark,
  that a forecast correlates with VIX, that a CMA looks reasonable. Those are
  validation, done on the full history and reviewed by a person.
- Timing tests in CI.

## Budget: keeping CI to minutes

- **norn's suite** stays under about three minutes, as `fu`'s does:
  - simulations use fixed seeds and the shortest series that gives the stated
    tolerance, with the tolerance derived from the simulation's sampling error;
  - the golden fixture is computed once per test session and shared. Its fits
    (about 50 securities × 13 refits × 2 models, at the 20 to 57 ms a fit S1
    measured) take about a minute on one core and less on CI's cores;
  - Monte Carlo checks of the closed forms use enough draws for their stated
    tolerance and no more.
- **The cross-check (test 2)** is its own job in norn's CI. It uses arima-garch's
  pinned release, built once and cached, so the job is the comparison, not a C++
  build.
- **fafnir's added integration tests** stay under two minutes on top of today's.
- **Timing is not in CI.** Read, compute and load times are measured on the host at
  VM-A3, VM-A7, VM-A9 and VM-A11, and reported against the
  [sizing report](forecast-platform-sizing.md).

## Beyond CI: validation

Done on real data and reviewed by the owner. Not automated tests.

| When | What |
|---|---|
| G2 | S2's cross-check repeated on real data once VM-A0's fixes are released: both layers of test 2 on about 50 real securities, every shortfall reported as a finding |
| G3, VM-A11's pilot | One to three years of every Phase A family: accuracy against the benchmarks, the DQ results (SQL and dorq), the fallback and pending counts, and the measured size and time against the sizing report |
| G4 | An independent reading of the walk-forward, point-in-time and scoring code against norn's [methodology](https://github.com/rtrimble13/norn/blob/main/docs/methodology.md), by a reviewer who did not write it |
| G6 | The full-history accuracy report, with live and backfilled reported apart, flagged and unflagged apart, and the pending count stated; a real historical run reproduced from its manifest; measured disk, memory and runtime against the sizing report |
| G6 | The CMAs set beside the published long-term capital market assumptions of several major asset managers, as a check of direction and size, never a target |
| Phase B, VM-B2 | The decisive comparison Q12 left open: x′F(h)x + s²(h) against per-security GARCH, HAR and EWMA at 1, 21 and 63 sessions on the same securities (QLIKE, Diebold–Mariano) |
| Phase C, VM-C2 | The market volatility forecasts against realized volatility and against VIX |
