# Factor platform: validation and handover (M12)

- Status, 2026-12-28: **in progress**
  ([#512](https://github.com/rtrimble13/fafnir/issues/512)). The documentation is
  written. The review of version 4's diagnostics on 2026-12-27 found a price fault that
  distorted its history from 1999 to early 2013 ([#515](https://github.com/rtrimble13/fafnir/issues/515)). The prices were
  repaired, and the history computed again and loaded, the same day. The owner's review of
  the new diagnostics is next.
- Part of [Operation Fafnir](../plans/operation-fafnir-master-roadmap.md). These checks
  end at its [Phase 4 sign-off](../plans/operation-fafnir-master-roadmap.md#gates), the
  owner's.
- The checks run on real data and are not CI tests
  ([test strategy](../plans/factor-platform-test-strategy.md)).

This page says how each check is run, what passes, and where its evidence is recorded.
Results are posted on #512 and summarised in the table. The
[traceability table](../plans/operation-fafnir-master-roadmap.md#requirements-traceability)
links here for the rows that need them.

## Where things stand

| Check | What passes | Status |
|---|---|---|
| [H1 The full-history diagnostics](#h1-the-full-history-diagnostics) | the owner has reviewed every year's diagnostics, and set the alert limits | **open**: reviewed 2026-12-27 and the limits set (fu 0.31.0); the repaired history is loaded, and its [new diagnostics](#h1-the-full-history-diagnostics) wait for the owner's review |
| [H2 Against Kenneth French's factors](#h2-against-kenneth-frenchs-factors) | market, size, value and momentum move with his, with the expected sign; the owner accepts the figures | **open**: can run now; needs his data files |
| [H3 A run reproduced from its manifest](#h3-a-run-reproduced-from-its-manifest) | `fu run reproduce` exits 0 on one historical year | **open**: can run now, on any year |
| [H4 The six analysis skills on real data](#h4-the-six-analysis-skills-on-real-data) | an agent has used each; attribution reconciles | **open**: waits for the API to open the factor store, or an agent on the host |
| [H5 A factor added and retired](#h5-a-factor-added-and-retired) | one real factor through both skills, end to end | **open**: waits for version 4 in production |
| [H6 Ten unattended nights, and the measurements](#h6-ten-unattended-nights-and-the-measurements) | ten sessions in a row; disk and memory against the sizing report | **open**: waits for the nightly unit |

Two more things the sign-off needs from the owner: the M0b classification review
recorded as signed off (its coverage gate passed on 2026-12-16), and version 4 promoted
to production.

## H1 The full-history diagnostics

**What it shows.** That the model behaves over 28 years, not only in the 1999 pilot.

**How it runs.** Every run's diagnostics are stored with the thresholds they were judged
by. Read them by run, and the breaches first:

```bash
duk factor runs --model us_equity_v1@4 --csv
duk factor diagnostics --run RUN_ID --breached --csv
duk factor diagnostics --run RUN_ID --csv
```

**What the review found** (2026-12-27, the history loaded on 2026-12-25: 28 runs by fu
0.30.0, 7,037 sessions). 14,375 rows are over their limits.

- **Symantec's market cap is 54.5 times too large until April 2011** ([#515](https://github.com/rtrimble13/fafnir/issues/515)): three splits
  that never happened, with the earlier prices scaled to match. The software factor's
  return follows that one stock's (correlation 0.60 to 0.66 from 2002 to April 2011, 0.18
  from April 2013 to 2016). No limit caught it: the largest single-stock influence on a
  day, `max_cooks_distance`, was stored and not judged.
- **14,055 are `winsor_hit_rate`**, the share of stocks whose descriptor was clipped on a
  day: residual volatility 4,536, earnings yield 2,819, investment 2,083, growth 1,871. The
  rate rose through the history and the limits were set on 1999 alone. 2024 to 2026 hold a
  third of them.
- **320 are bias statistics**, the check that forecast risk matches realized risk. Over the
  whole history the test portfolios score 1.00 and 1.02, where 1 is right. Single years
  miss both ways, because the forecast follows a change in volatility with a lag.
- **Everything else is inside its limits on every session.**

The owner accepted new limits, set on the full history, on 2026-12-27
([fu#77](https://github.com/rtrimble13/fu/pull/77), 0.31.0). They are fu's diagnostics
configuration, not the model's: changing one changes no exposure or return and needs no
new model version (fu ADR 0008).

**The history on repaired prices** (28 runs by fu 0.31.0, loaded 2026-12-27) replaced the
one reviewed above. Under the new limits 337 rows are breached, and the owner has not
reviewed them yet:

- **324 are bias statistics**: 295 of single factors and 29 of the two test portfolios.
- **13 are `max_cooks_distance`**, over its limit of 3. The largest are 6.30 on 2022-09-01
  and 6.22 on 2026-11-23. The highest value in 2005 fell from 19.1, on the old prices, to
  1.7.

**What is recorded.** Breaches by statistic, style and year; the decision on each limit;
anything the owner wants changed in the model, which would be a new version.

## H2 Against Kenneth French's factors

**What it shows.** That the model's market, size, value and momentum are what their names
say. His are long-short portfolios and fu's are regression estimates, so they should be
strongly related and not equal. It is a check of direction, not a target.

**How it runs.** Download his daily three factors and his daily momentum factor from his
data library, and unzip them. Then, in fu's checkout on the host:

```bash
python scripts/compare_french_factors.py --dsn "$FAFNIR_FU_DSN" --model us_equity_v1@4 \
    --french F-F_Research_Data_Factors_daily.CSV \
    --momentum F-F_Momentum_Factor_daily.CSV --from 1999-01-04 --to 2026-12-23
```

It prints the daily and monthly correlation of each pair, the slope, both volatilities,
and whether the sign is the expected one. fu's size factor is long large companies and
his SMB is long small ones, so that pair should be negative.

**What is recorded.** The script's output and the versions of his files. The script sets
no pass mark; the owner does.

## H3 A run reproduced from its manifest

**What it shows.** That a stored number can be computed again from what its run recorded:
the code, the configuration and the inputs.

**How it runs.** fu's
[runbook](https://github.com/rtrimble13/fu/blob/main/docs/runbooks/reproduce-run.md), on
one year of the stored history, with the fu version that computed it:

```bash
fu --format json run reproduce RUN_DIR/manifest.json --dsn "$FAFNIR_FU_DSN" \
    --sic-map SIC_MAP --industry-map INDUSTRY_MAP --state-dir STATE_DIR \
    --model-file models/us_equity_v1-4.json
```

Exit 0 is identical: the same flags, counts and identifiers, and floats within 1e-9
relative. Exit 6 is a difference, and the output lists it.

**When.** Soon after a history is computed. fafnir corrects prices in place, so a run stops
reproducing once a price it read is repaired. That is a stated limitation, not a fault,
and it is why this check is not left to the end.

**What is recorded.** The run id, the fu and fafnir versions, the exit code and any
difference with its explanation.

## H4 The six analysis skills on real data

**What it shows.** That the stored data answers the questions the project was built for.

**How it runs.** An agent uses each of alpha-tango's `factor-analysis` skills once on
`us_equity_v1@4`, on a real portfolio where the skill takes one:
`factor-exposure-report`, `factor-performance-attribution`, `factor-risk-decomposition`,
`factor-return-review`, `candidate-factor-evaluation` and `factor-model-health`.

**First.** The HTTP API cannot yet read stock-level factor data. On 2026-12-25 it answered
an exposures read with *the factor store var/fafnir/factor is not a directory on this
host*. The `fafnir-api` service needs `FAFNIR_FACTOR_STORE` set and read access to the
store ([operations.md](../operations.md#settings)). An agent on the host reads the
store directly and is not affected.

**What is recorded.** Each skill's report, and for attribution the reconciliation: factor
and specific contributions add to the total return within the tolerance `fu.analysis`
enforces.

## H5 A factor added and retired

**What it shows.** That factors can be added and removed at any time, by an agent, with
the owner deciding what goes into the model (R9, R15).

**How it runs.** fu's `add-factor` and `retire-factor` skills, on one real factor. The
proposal is **Earnings Quality**, the first candidate of the
[factor library expansion](../plans/factor-library-roadmap.md), so that the exercise also
evaluates a factor the model may adopt.

1. `add-factor`: the specification, the descriptor with its tests, its history, and
   `fu factor evaluate` against the production version.
2. The owner decides whether it goes into a new model version.
3. `retire-factor`: the candidate itself if it is not adopted. If it is, a factor that is
   no longer wanted.

**What is recorded.** The evaluation, the decision, and `duk factor models` before and
after, with the retired factor's row and history still there.

## H6 Ten unattended nights, and the measurements

**What it shows.** That the model runs by itself, inside the host's limits (R11). The
work is M9's and M10's; the result is recorded here.

**How it runs.** Once version 4 is in production, install the
[nightly factor step](../operations.md#the-nightly-factor-step). Ten sessions in a row
must end `loaded` or `loaded_with_breaches` with nobody stepping in. `fafnir factor
status` and the morning email show each.

The measurements are the ones the sizing report
[lists](../plans/factor-platform-sizing.md#what-m9-must-measure): bytes per stock and
session, the store's size, the database's growth, time per year, and peak memory.

**What is recorded.** The ten sessions with their status, and a measured figure beside
each estimate in the sizing report.

## Handover: where everything is

| For | Read |
|---|---|
| Reading factor data, with examples | [factors.md](../factors.md) |
| Every command and option | [duk.md](../duk.md#factor--the-factor-api) |
| Every table, view and file column | the [data dictionary](../data_dictionary.md#schema-factor); CI fails when it and the schema differ (`test/fafnir/test_factor_dictionary.py`) |
| How the pieces fit | [architecture.md](../architecture.md#the-factor-platform) |
| How each number is computed | fu's [methodology](https://github.com/rtrimble13/fu/blob/main/docs/methodology.md) |
| Running the model, reading diagnostics, attribution in code | fu's [guides](https://github.com/rtrimble13/fu/blob/main/docs/guides/README.md) |
| Adding and retiring a factor, a new version, reproducing a run | fu's [runbooks](https://github.com/rtrimble13/fu/tree/main/docs/runbooks) |
| The registry, loading, retention, the nightly step, restoring the store | [operations.md](../operations.md#the-factor-registry) |
| Treasury rates and classification from SEC filings | [ingestion.md](../ingestion.md#treasury-rates-from-fred), [industry classification](../ingestion.md#industry-classification-from-sec-edgar) |
| Operating it on the host as an agent | the [`fafnir-factors` skill](../../.claude/skills/fafnir-factors/SKILL.md) |
| The files exchanged with fu | [schemas](../schemas/README.md) |
| Why it is built this way | ADRs [0023](../adr/0023-factor-data-platform.md) to [0030](../adr/0030-estimation-universe-attributes-point-in-time.md), and fu's [ADRs](https://github.com/rtrimble13/fu/blob/main/docs/adr/README.md) |
| Analysing factor data with an agent | alpha-tango's [factor-analysis skills](https://github.com/rtrimble13/alpha-tango/tree/main/skills/factor-analysis) |
| What is planned and what is left | the [master roadmap](../plans/operation-fafnir-master-roadmap.md), [fafnir's roadmap](../plans/factor-platform-roadmap.md) and the [factor library](../plans/factor-library-roadmap.md) |
