# ADR 0035: Indicator loading, data quality and operations

- Status: Accepted (2026-12-06, at the owner's Gate B approval of the planning set for
  Operation Fafnir: Economic Indicators; rtrimble13/fafnir#330)
- Date: 2026-12-06
- Implemented by: milestones EI-3 (the loader), EI-5 (DQ), EI-8 (backfill) and EI-9
  (automation and the skill) of the [indicators roadmap](../plans/indicators-roadmap.md).
  EI-3 is built (3.25.0). EI-5 is built (3.30.0), but for one of §4's checks:
  `indicator_mirror_disagreement` waits for the owner. `indicator_composite_mismatch`
  came with the composites (EI-13, 3.39.0), written by `fafnir indicators composite
  rebuild --verify`. EI-8 and EI-9 are not started.
- Related:
  - [ADR 0010](0010-on-host-operations-agent.md): the operator executes production
    mutations.
  - [ADR 0013](0013-dorq-dq-engine.md): dorq in shadow.
  - [ADR 0027](0027-treasury-rates-from-fred.md) §5: the upkeep step.
  - [ADR 0029](0029-factor-pipeline-operations.md): the factor pipeline's operations,
    the precedent for a separate skill.
  - [ADR 0032](0032-indicator-vintages-and-availability.md): vintages.
- R-IDs: EI-R2, EI-R4, EI-R9, EI-R10, EI-R12, EI-R13
- Gate A: Q3, Q4(a), Q13 ([decision brief](../plans/indicators-decision-brief.md#gate-a-decisions))

## Context

ADR 0027's rates loader works on the host. It isolates each series in its own
transaction, supports a dry run, and has loaded 165,983 rows (run 1904, MEASURED).
Indicators need four things it does not have:

- a landing payload;
- vintages;
- a registry-driven series list;
- checks scoped to their own series. The rate checks are not scoped (current-state
  survey, item 5).

## Decision

### 1. The loader: `fafnir ingest indicators`

- **Driven by the registry**: every series that is `active` on the run date, or a named
  subset (`--series CODE …`).
- **One dismal command per series**, using the full-vintage mode (dismal ADR 0022): `dismal fred data ID --vintages all`, or `--realtime-start` from the
  series' watermark nightly. `output_type=1` only. dismal chunks the request by
  vintage date and rejoins periods split at a chunk boundary. The vintage limit per
  request is UNVERIFIED until dismal's keyed probe measures it. dismal's own example
  suggests FRED clips realtime periods to the requested window (UNVERIFIED), which is
  why the nightly read starts at the watermark and the loader treats a clipped
  period as the same vintage, not a new one.
- **Landing first.** Each response is written to `landing.economic_payload` with its
  hash, its dismal version and its contract version. Core rows are then parsed from the
  landed payload, never from the live response. A re-parse needs no vendor call.
- **One transaction per series.** One series' failure leaves the others alone. The
  watermark is the latest `realtime_start` stored for that series.
- **Idempotent** (ADR 0032 §1). A conflicting value is quarantined as
  `indicator_rejected`. It is never applied.
- **`--dry-run`** fetches and parses and writes nothing, not even a run row, as
  `ingest rates` does. **`--format json`** gives a per-series summary.
- **Refusals.** The loader refuses a series whose source metadata (units, frequency,
  seasonal adjustment) differs from the registry's, and raises
  `indicator_metadata_drift`. A dismal contract version it does not know is a hard
  stop.

### 2. Backfill: restartable, by the operator

`fafnir indicators backfill --series … | --tier core` runs the same loader from the
beginning of each series' history, one series at a time. It is restartable by series,
and it is throttled below FRED's documented limit of 120 requests a minute (DOCUMENTED
in dismal; the live figure is UNVERIFIED).

Sequence:

1. A **pilot** of six series: PAYEMS, GDPC1, ICSA, INDPRO, UMCSENT and BAA10Y.
2. The pilot review gate, with sizes and times measured against the sizing report.
3. The full core load, after a logical dump and the owner's explicit confirmation.

The operator runs every production backfill.

### 3. Nightly: an upkeep step after rates

`upkeep fafnir ingest indicators` runs in `scripts/daily_update.sh` after
`ingest rates`. The day's releases at 08:30, 10:00 and 14:00 ET are out by the 22:30 ET
run. After it come the composite step (`fafnir indicators composite update`) and, once
EI-14 exists, the regime step ([ADR 0036](0036-regime-probabilities-from-fu-artifacts.md)).

As upkeep, a failure is reported and does not stop the night. The nightly report gains
an indicators section listing:

- the series loaded;
- new vintages;
- expected releases with no new vintage;
- quarantined values;
- registry drift.

Alerting goes through that report and the DQ queue. There is no new channel.

### 4. DQ: fafnir's SQL checks own the gate

Each check is scoped to indicator series only and is registered in the existing check
framework.

| Check | Fires when | Severity |
|---|---|---|
| `indicator_release_missed` | a release the calendar expected has brought no new vintage by the next night | warn |
| `indicator_stale` | no new observation within the series' cadence plus its lag rule | warn |
| `indicator_out_of_range` | a value outside the registry's hard bounds | error |
| `indicator_rebased` | the ratio of a vintage to the previous one is nearly constant across the history (a new base year or unit) | warn; the reviewer confirms |
| `indicator_vintage_chain` | an `available_on` before the period's end, or vintages out of order | error |
| `indicator_revision_outlier` | a revision far outside the series' own revision history (robust scale), **excluding** vintages on release dates the calendar marks `annual` or `benchmark` | warn |
| `indicator_metadata_drift` | the source's title, units, frequency or seasonal adjustment changed | error |
| `indicator_mirror_disagreement` | FRED and the agency differ for a series marked for the cross-check | warn |
| `indicator_rejected` | the loader quarantined a value | error |
| `indicator_composite_mismatch` | a composite recomputed from the vintages differs from the stored one | error |

**dorq runs in shadow** on the latest vintage of each series:

- DQ108 for bounds;
- DQ201 and DQ202 on the log or difference scale;
- DQ305 for monthly and quarterly gaps.

Its profiles live in fafnir (`etc/dorq/indicators/`). Its findings are compared with the
SQL checks in the nightly report and do not gate anything (ADR 0013). **No dorq change
is made in this operation.** dorq has no notion of a point-series vintage. Adding one is
a dorq roadmap item for the owner to raise there, separate from the dorq validation
plan.

### 5. The skill and runbooks

A new on-host skill, **`fafnir-indicators`**, is modelled on `fafnir-factors`. It
covers:

- reading the nightly indicators section and the DQ flags;
- re-running a night;
- the add, retire and reclassify workflow;
- preparing, but never performing, a backfill, a sync or a purge.

Runbooks live in `doc/operations.md`. `fafnir-dba` gains a pointer to it.

## Consequences

- Each night adds a dismal call per active series, about 30 in core. That is well within
  FRED's limit, and each call returns only new vintages.
- Landing grows by under 0.1 GB a year, because nightly pulls are incremental
  ([sizing report](../plans/indicators-sizing.md)).
- The rate checks and the rates loader are unchanged.
- dorq shadow results for monthly and quarterly series measure its calibration on them
  for the first time.

## Alternatives considered

- **Extend `ingest rates`.** One loader, but it would need the registry, landing and
  vintages, and its refusal rules would have to be relaxed for the Treasury series.
- **Re-pull whole histories nightly.** Simpler, but about 3.6 GB of landing a year for a
  hundred series. Rejected.
- **dorq as the gate.** It has no vintage concept, so it cannot check a revision chain.
- **Extend `fafnir-dba`.** It is already long, and the add, retire and reclassify
  workflow is a runbook of its own, as the factor platform's was.

## Amendment 2026-12-09: the owner's decisions on what EI-5 left open

EI-5 (3.30.0, #398) built §4's checks and left six questions to the owner, who decided
them on 2026-12-09:

1. **Thresholds.** The checks' numeric thresholds are estimates until the EI-8 pilot
   measures them. They are calibrated from the pilot's data, using `fafnir indicators
   pilot-review`'s evidence, before the full core load.
2. **History is judged**, not only new vintages: the full load needs it, and the pilot
   shows how much it raises.
3. **`available_before_period_end` on `UMCSENT`.** Michigan publishes a preliminary
   reading before the month ends. If the pilot flags it, the series is exempted by a
   rule declared in the inventory, never by loosening the check. FRED states that it
   publishes `UMCSENT` a month late at the source's request, so FRED's vintages may
   never trip the check: the pilot decides whether the rule is needed.
4. **dorq's profile** stays on the latest vintages, in shadow, until the pilot shows
   how its findings compare with the SQL checks.
5. **`indicator_mirror_disagreement`** is built once the BLS and BEA keys are on the
   host (EI-P1).
6. **CI has no dorq binary.** Accepted: the shadow tests use a fake, and dorq itself is
   checked on the host.

The EI-8 pilot's series changed on the same date: T10Y3M stands in for BAA10Y (§2's
pilot; [ADR 0034](0034-indicator-sources-precedence-and-licensing.md), amendment of
2026-12-09).

## Amendment 2026-12-12: the nightly step re-reads the calendar (EI-9, 3.37.0)

§3's step is built as two upkeep commands after `ingest rates`: `fafnir indicators
calendar` over a window from 35 days back to 400 days ahead (UTC), then `fafnir ingest
indicators`. The calendar re-read is added because the first load (2026-12-12) showed
that FRED lists a release's dates only to the end of the current year: loaded once,
the calendar would leave `indicator_release_missed` and the report's expected
releases with nothing to expect from January. It is cheap (one dismal call per
release, about twenty) and change-only: a held date stays, nothing is deleted. The
composite step (EI-13) and the regime step (EI-14) follow `ingest indicators` when
they are built.

## Amendment 2026-12-15: what an ordinary revision is (3.48.1)

§4's `indicator_revision_outlier` left out "vintages on release dates the calendar
marks `annual` or `benchmark`". Nothing marks them: FRED does not supply a release
date's kind, and the reviewed file 0057 made room for was never written. The first
`dq run` over the full core load (2026-12-15) therefore judged every restatement
observation by observation, as if it were one month's revision: 177,297 warnings,
98% of them in vintages that revised a dozen observations or more (INDPRO's base
years, GDPC1's comprehensive revisions, PAYEMS's benchmarks, NFCI's weekly
re-estimation of its whole history). Under amendment 1 of 2026-12-09 (thresholds are
calibrated from the data), the check now reads two things from the vintages
themselves:

1. **A restatement is not an ordinary revision.** A vintage that revises at least
   12 observations at once (`INDICATOR_REVISION_RESTATEMENT`, the same twelve as
   `indicator_rebased`'s minimum) is left out of both the judging and the history,
   as the calendar's marks were to do. An ordinary vintage revises one to six: on
   PAYEMS, INDPRO, GDPC1, ICSA and PI the 90th percentile is 1 to 6, the 95th 22 to
   1,639. A calendar mark still excludes a vintage of any breadth, if one is ever
   written. `indicator_rebased` still judges the uniform restatement.
2. **No revision is judged finer than its values state.** A revision is an outlier
   only if it is also more than 10 units in the last decimal of the coarser of its
   two values (relative to the smaller value on the log scale). NFCI was published
   to two decimals until 2020 and to five since; against the five-decimal MAD
   (0.00033), each two-decimal revision of one unit scored about 20 robust scales.

Measured on the host's vintages with the new query: about 271 warnings instead of
177,297 (BUSLOANS 197, TOTALSL 30, ICSA 16, ULCMFG 8, CMRMTSPL 6, PI 6, W875RX1 4,
PAYEMS 2, NEWORDER 2; NFCI, INDPRO, USPHCI and GDPC1 none). NFCI is no longer judged
at all: every one of its vintages restates its history, so it has no ordinary
revision to compare one with, and dorq's shadow profile reads its latest vintage.
BUSLOANS's are small revisions (0.14% to 0.9%) against a very tight ordinary history
(MAD 0.009%), about six a year: real, and left to the reviewer rather than to a
threshold for one series.

`indicator_vintage_chain` is unchanged. Its 405 errors of 2026-12-15 are
`available_before_period_end` on UMCSENT (264) and the Philadelphia Fed's survey
(139), which publish within their month, and one vintage each of PAYEMS and UNRATE
dated 1961-08-29 for August 1961 by ALFRED. Amendment 3 of 2026-12-09 decides the
surveys: an exemption declared in the inventory, a separate change.

## Amendment 2026-12-15: surveys published within their period (3.49.0)

Decision 3 of 2026-12-09 is built. The core load's first `dq run` (2026-12-15) gave
`indicator_vintage_chain` 403 `available_before_period_end` errors on the two surveys:
UMCSENT 264 and NOCDFSA066MSFRBPHI 139. Each is exactly an ALFRED vintage dated inside
its own month: Michigan's final reading 1 to 12 days before the month ends (median 4),
the Philadelphia Fed's survey on the third Thursday, 3 to 16 days before (median 12).
FRED's one-month delay for UMCSENT does not reach its archived vintages, so the pilot's
question is answered: the rule is needed.

- The inventory declares `published_within_period = true` on the two series, with that
  evidence. Migration 0069 holds it in `core.indicator_series` (false for every other
  row), and `fafnir indicators sync` writes it, as an update the owner authorises.
- For a declared series, `available_before_period_end` means known before the
  observation's own date (the first day of a month), not before its period's end. A
  vintage known before its month began is still an error, and every undeclared series
  is judged as before: the check is not loosened.
- The two remaining errors, a vintage of PAYEMS and one of UNRATE that ALFRED dates
  1961-08-29 for August 1961, are not surveys of this kind and are left to the owner.


## Amendment 2026-12-19: a composite is known when a declared member is (3.74.1)

The first `dq run` over the composites' derived vintages (night of 2026-12-18) gave
`indicator_vintage_chain` 404 `available_before_period_end` errors on EI_LEADING,
every month from 1998-08 to 2026-12. Each falls on the day UMCSENT or
NOCDFSA066MSFRBPHI, the two declared leading members, published that month, and none
before the month began. The composite was right: a derived series is available when
its inputs are, which is why the inventory refuses `published_within_period` on one.
The check only read the declaration on the series itself.

- A derived series is judged as declared when one of its inputs is declared: a member
  of the composite it computes (`composite_of`), or a series its `inputs` name. The
  bound is the observation's own date, as for a survey; a vintage known before its
  month began is still an error.
- Every other series is judged as before. EI_COINCIDENT and EI_LAGGING have no
  declared member, so EI_COINCIDENT's vintage for August 1961, which follows PAYEMS's
  ALFRED date, stays an error beside PAYEMS's and UNRATE's.
- One level of inputs is read. No composite member is itself derived from a declared
  series today; one that is would need the rule to follow it.
