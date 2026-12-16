# Economic indicators: test strategy

- Status: **Approved at Gate B, 2026-12-06.** Part of
  [Operation Fafnir: Economic Indicators](operation-fafnir-indicators-master-roadmap.md).
- Principle: test what can **silently produce a wrong number**, not what raises an
  error that someone will notice. In this project the wrong number is almost always a
  value used before it was known, or a revised value presented as a first release.
- Fixtures are synthetic. No vendor value goes into a fixture, a test or a document
  (the operation's rule, and ADR 0034 for third-party series). A synthetic series is
  shaped like the real ones: it revises, gets withdrawn, has back history in its first
  vintage, and goes through annual revisions.
- Each repository runs its own tests in its own CI. This document lists them all so
  the gaps between repositories are visible.

## Contents

- [Where a wrong number could come from](#where-a-wrong-number-could-come-from)
- [dismal](#dismal)
- [Loader](#loader)
- [Registry](#registry)
- [Reads](#reads)
- [Composites](#composites)
- [DQ](#dq)
- [duk, API and MCP](#duk-api-and-mcp)
- [fu](#fu)
- [Regime](#regime)
- [alpha-tango and portable](#alpha-tango-and-portable)
- [On the host](#on-the-host)
- [What is not tested, and why](#what-is-not-tested-and-why)

## Where a wrong number could come from

| Risk | Where it would happen | The test that catches it |
|---|---|---|
| A value used before it was published | availability dating, the session grid | fafnir's leakage test; the session-grid test; fu's leakage test |
| A revised value shown as known earlier | `lag_rule` rows mixed into a real-time read | the strict and dated modes test |
| A transform mixing vintages | year-on-year change, ratios, spreads | the one-vintage transform test |
| A spread dated by one leg only | derived spreads | the spread availability test |
| A history rewritten silently | the loader on a conflicting re-pull | the quarantine test |
| A missing value read as zero | parsing FRED's `.` | the withdrawal test; dismal's raw-text contract test |
| A silent null for an unparsed output type | dismal's parser | dismal's refusal test |
| A composite scaled on future data | the expanding-window volatility | the composite leakage test |
| A regime probability using smoothed or future information | fu's estimation; the loader | the regime leakage test; the smoothed-artifact refusal |
| A Treasury read changed by this project | the shared schema | the Treasury regression test |
| A label used as a feature | the panel reads | the label exclusion test |

## dismal

These are dismal's tests (its ADR 0022). fafnir relies on them.

- **Contract tests** on recorded synthetic responses. They check that
  `dismal.fred.vintages`, `series_release` and `release_calendar` match their shipped
  JSON Schemas, and that values stay text, with `.` kept as `.`.
- **Refusal tests:**
  - an `output_type` other than 1 is refused;
  - a row with no value or an unparseable date stops the command;
  - a missing release id is an error, not 0.
- **Chunking:** a realtime period split at a chunk boundary is rejoined exactly once.
- **Determinism:** the calendar requires `--start` and `--end`, so the clock never
  enters.

## Loader

- Every `vintage_source` (`alfred`, `observed`, `calendar`, `lag_rule`) from one
  synthetic response, each dated by ADR 0032 §2.
- A revision adds a row. A withdrawal (`.`) adds a row with `value` `NULL`. A re-pull
  adds nothing.
- A changed value under an existing key is quarantined as `indicator_rejected`, and
  the stored row is unchanged.
- An unknown dismal contract version is refused before anything is written.
- Metadata drift (units, frequency or seasonal adjustment) is refused.
- One series fails and the others commit. Each watermark advances only for the
  series that loaded.
- `--dry-run` writes nothing, not even a run row.
- A backfill stopped midway and restarted gives the same rows as an uninterrupted one.
- Re-parsing from landing gives the same core rows as the live load.

## Registry

- `sync` is idempotent. Its dry run lists exactly the changes and writes nothing.
- Every change writes one event row with its reason and the inventory commit.
- An `active` series with no lag rule or bounds is refused.
- Retirement stops loading from its date. An as-of read before that date still shows
  the series.
- A reclassification effective at D leaves every panel read as of a date before D
  unchanged.
- Purge refuses without a fresh dump. It is the only path that deletes, and an agent
  cannot reach it through MCP.
- The catalogue's drift check fails when the inventory changes and the catalogue does
  not.
- **The Treasury regression test:** `fn_risk_free`, `v_treasury_rate*`, `duk yc -S db`
  and the rate checks give byte-identical output on the fixture database before and
  after the indicator migrations.

## Reads

- **fafnir's leakage test.** It changes or deletes every vintage with
  `available_on >= T`, and requires every read as of T to be byte identical. The reads
  covered are:
  - native, session and month-end grids;
  - every transform;
  - derived spreads and ratios;
  - composites;
  - the regime real-time view.

  A new read path joins this test in the same commit.
- **Hand-computed as-of values** on a synthetic series with three vintages, at dates
  between them, on them and after them.
- **Session rule.** A value is never used on its `available_on` session. It is used on
  the next session, and its `age_days` is right.
- **One vintage per transform.** A year-on-year change as of T, with the base month
  revised after T, uses the base as known at T.
- **Spread availability.** The spread's availability is the later of its legs'.
- **Strict and dated modes.** As of a date before a `lag_rule` row's `realtime_start`,
  strict excludes it and reports the gap, and dated includes it with `dated_by_rule`.
  As of its `realtime_start` or later, both read it as an ordinary vintage. Neither
  mode mixes a rule-dated value in unflagged.
- **Labels.** `USREC` is absent from a panel read unless named. As of T it shows only
  what was known at T where vintages exist, and is flagged `hindsight` before that.
- **The lineage block** names the runs, landing payloads, dismal versions, derivation
  versions and the requested `as_of`.

## Composites

- A three-member synthetic panel computed by hand. The check covers the symmetric
  change, the expanding-window scaling to month m, the normalised weights, the
  cumulation and the base-year rebasing.
- **Leakage:** a member vintage changed after T leaves the composite as of T unchanged.
  A member value changed after month m, but known at T, leaves months up to m
  unchanged in the composite's scaling.
- Fewer than half the members present gives `NULL` and a count. It never gives a
  partial sum.
- An inverted member (sign −1).
- `rebuild --verify` matches the stored rows. A planted difference raises
  `indicator_composite_mismatch`.
- A change of derivation is a new version. The old version's rows are untouched.

## DQ

Each `indicator_*` check fires on a synthetic case built to trip it and stays silent on
its near miss. In particular:

- `indicator_revision_outlier` ignores a revision on a release date marked `annual`;
- `indicator_rebased` fires on a constant-ratio restatement and not on an ordinary
  revision;
- no `rate_*` check reads an indicator row.

dorq's shadow profiles run in CI on synthetic monthly and quarterly series, to show
they execute. They are not tested for verdicts: their calibration is what the shadow
period measures.

## duk, API and MCP

- CLI and library outputs agree on the same read.
- A bulk read with neither `as_of` nor `latest` is refused.
- A bare CLI call prints "latest (revised)" on stderr and in the lineage block.
- JSON values are decimal text, never floats.
- `--for-series DATES.csv --lag 1 --format csv` writes exactly one session's lag on
  each given date, as known on that date.
- Vendor modes store nothing: the row counts before and after are equal, and the output
  says it is live vendor data.
- The MCP profile test: the `read` tools are present in `read`, the `ops` tools only in
  `ops`, and no tool can mutate the registry.
- A `third_party` series read by a non-owner API key is withheld and reported as
  withheld.

## fu

These are fu's tests (its ADRs 0011 and 0012).

- The generic time-series module imports nothing from fu, held by the existing AST
  test.
- Each statistic is checked against a published or hand-computed value on a synthetic
  series: HAC, Hodrick, ADF, KPSS, Stambaugh, Clark–West, Diebold–Mariano, Granger and
  the rest.
- fu's leakage test is extended to the indicator inputs, in the same commit as the
  input path.
- The real-time versus revised comparison runs the same regression on as-of and latest
  reads and reports both.

## Regime

- **Recovery:** on a synthetic two-state series with known parameters, the estimates
  and filtered probabilities recover them within a tolerance.
- **Leakage:** changing composite vintages after T leaves the filtered probability at T
  unchanged.
- **Determinism:** the same inputs and seed give the same artifact.
- **Non-convergence:** the artifact records it, and fafnir's loader refuses the run.
- **The loader refuses** a smoothed-probability artifact, an artifact with an in-sample
  path, and a manifest whose input
  vintages differ from fafnir's as-of read.
- **No read projects** probabilities forward.

## alpha-tango and portable

- **alpha-tango** skill evaluations, run under its own framework. Each skill states its
  as-of date and vintage, carries the lineage block, refuses to let latest stand in for
  as-of silently, and produces no forecast.
- **portable:** no code in this operation. When its reader is built, it adopts the
  decimal-text and lineage-`as_of` checks above (its ADR 0062).

## On the host

These are not CI tests. They are evidence for the gates.

- **Pilot review.** Vintage counts per series against ALFRED's own pages; 20 as-of reads
  checked by hand; measured size and time against the
  [sizing report](indicators-sizing.md).
- **Phase 3:**
  - a backfill reproduced from landing alone;
  - the real-time versus revised comparison on the core panel;
  - a series added, reclassified and retired end to end.

  Each is run as [the Phase 3 validation](../indicators/validation.md) says, and its
  evidence is posted on [#351](https://github.com/rtrimble13/fafnir/issues/351).

## What is not tested, and why

- **FRED's live behaviour** (vintage limits per request, period clipping) is measured
  by dismal's keyed probe and the pilot, not mocked. A mock would only encode an
  assumption.
- **The Conference Board's own index values** are proprietary and are not reproduced.
  Composites are tested for their arithmetic, not for agreement with the Conference
  Board.
- **NBER's announcement dates** come from a reviewed file. They are checked by a person
  against NBER's page, not by a test.
