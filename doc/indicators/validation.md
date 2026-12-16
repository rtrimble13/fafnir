# Economic indicators: Phase 3 validation and handover (EI-12)

- Status, 2026-12-16: **in progress** ([#351](https://github.com/rtrimble13/fafnir/issues/351)).
  The documentation and the traceability evidence are complete for what is built. Of
  the three Phase 3 validations, the reproduction from landing has its evidence; the
  real-time versus revised comparison waits for fu's first run on the warehouse; the
  lifecycle exercise waits for the owner's choice of series.
- Part of [Operation Fafnir: Economic Indicators](../plans/operation-fafnir-indicators-master-roadmap.md):
  the milestone is [EI-12](../plans/indicators-roadmap.md#ei-12--documentation-and-handover),
  and the gate it ends at is the master roadmap's
  [Phase 3 sign-off](../plans/operation-fafnir-indicators-master-roadmap.md#gates).
- The checks here are not CI tests. They run on the host, against production, and are
  evidence for the gate ([test strategy](../plans/indicators-test-strategy.md#on-the-host)).

This page says how each Phase 3 validation is run, what passes, and where its
evidence is recorded. Each result is posted on #351 and summarised in the table
below. The [requirements traceability](../plans/operation-fafnir-indicators-master-roadmap.md#requirements-traceability)
table links here for the rows that need it.

## Where things stand

| Validation | What passes | Status | Evidence |
|---|---|---|---|
| [A backfill reproduced from landing alone](#1-a-backfill-reproduced-from-landing-alone) | `fafnir indicators replay` exits 0 for every fetched series | **passed 2026-12-12**; re-run at sign-off | [#344](https://github.com/rtrimble13/fafnir/issues/344): 27 of 27 fetched series match; the pilot's 5 of 5 on [#343](https://github.com/rtrimble13/fafnir/issues/343) |
| [Real-time versus revised on the core panel](#2-real-time-versus-revised-on-the-core-panel) | fu's `macro predict` reported on as-of and latest reads of the core panel, both shown | **open**: fu's first run on the warehouse | [rtrimble13/fu#18](https://github.com/rtrimble13/fu/issues/18) (the run and the owner's review); the command is [rtrimble13/fu#17](https://github.com/rtrimble13/fu/issues/17) |
| [A series added, reclassified and retired end to end](#3-a-series-added-reclassified-and-retired-end-to-end) | three reviewed inventory changes, three syncs, their audit rows, and reads before and after each date | **open**: the owner chooses the series | — |
| [The rest of the sign-off](#4-the-rest-of-the-sign-off) | traceability, leakage tests, sizing against measured, the Treasury regression | traceability filled for what is built; the tests pass in CI | the [traceability table](../plans/operation-fafnir-indicators-master-roadmap.md#requirements-traceability) |

## 1. A backfill reproduced from landing alone

**What it shows.** The warehouse can be rebuilt from `landing.economic_payload` with no
call to FRED, so a lost or doubted vintage table is recoverable from what fafnir
already holds (EI-R2, EI-R4).

**How it runs.** `fafnir indicators replay` re-parses each fetched series' landed dismal
documents in landing order, with the loader's own rules, each load's date and the
calendar as that load found it, and compares the rows with `core.indicator_vintage`
([ingestion.md](../ingestion.md#economic-indicators-from-dismal)). It writes nothing
(it rolls back), asks dismal nothing and needs no FRED key, so an agent on the host
may run it:

```bash
F=/opt/fafnir/.venv/bin/fafnir
sudo -u fafnir $F indicators replay                    # every fetched series registered
sudo -u fafnir $F indicators replay --format json > /tmp/replay.json
```

It exits 0 when every series matches and 1 on any difference. A lag rule changed since
a load makes that load's `lag_rule` rows differ, because the replay uses today's
registry. That is a finding to explain, not a fault.

**Evidence so far.**

- The pilot, 2026-12-12: the five fetched pilot series match after backfill run 2024
  ([#343](https://github.com/rtrimble13/fafnir/issues/343)).
- The full core load, 2026-12-12: all 27 fetched series match after backfill run 2027,
  1,163,434 rows ([#344](https://github.com/rtrimble13/fafnir/issues/344)). A second
  `ingest indicators` (run 2028) added nothing, so the load is idempotent too.

**At sign-off.** Run it once more, after the nightly step has landed several nights of
new vintages (EI-9's three clean nights, [#345](https://github.com/rtrimble13/fafnir/issues/345)).
That extends the evidence from the backfill to the nightly loads. Post the exit code,
the series count and any difference with its explanation on #351.

## 2. Real-time versus revised on the core panel

**What it shows.** The difference between what was known on each date and what is
known now, measured on the core panel with the same regression run both ways. It is
the research use the operation was built for (Q1), and the evidence that the as-of
reads are not quietly the latest ones (EI-R3, EI-R6).

**Who runs it.** fu, not fafnir. fafnir serves the two reads; fu's `fu macro predict`
(fu's EI-7.6, [rtrimble13/fu#17](https://github.com/rtrimble13/fu/issues/17)) runs the
regression on as-of and latest reads and reports both. Its first run on the warehouse,
with the owner's review, is [rtrimble13/fu#18](https://github.com/rtrimble13/fu/issues/18).
The test strategy places the comparison in [fu's tests](../plans/indicators-test-strategy.md#fu).

**fafnir's side, to check by hand.** The same comparison is readable directly, for a
spot check of what fu reads ([indicators.md](../indicators.md#real-time-against-revised)):

```bash
for p in leading coincident lagging; do
  duk macro panel $p --as-of 2024-03-15 -s 2023-01-01 -e 2024-02-01 --wide --csv > asof_$p.csv
  duk macro panel $p --latest           -s 2023-01-01 -e 2024-02-01 --wide --csv > latest_$p.csv
done
duk macro panel coincident --as-of 2026-12-01 --grid month_end -s 2008-01-01 --wide --csv > diagonal.csv
```

The as-of and latest files differ wherever a value was revised after the as-of date.
The month-end grid gives the real-time diagonal: each month as known on its own last
session.

**What is recorded on #351.** fu's report (or a link to it on fu#18), naming the panel,
the as-of dates, the reads' lineage blocks and the fafnir and fu versions, with both
results side by side. The coincident members have ALFRED vintages only from 2010 to
2013, so the report says how much of each sample is genuinely real time
([Known limitations](../plans/operation-fafnir-indicators-master-roadmap.md#known-limitations)).

## 3. A series added, reclassified and retired end to end

**What it shows.** A series' whole lifecycle runs through the reviewed file and `sync`
on a real series, with no migration and an audit row for every step (EI-R7,
[ADR 0031](../adr/0031-indicator-registry-lifecycle-and-classification.md)).
It is the master roadmap's [definition of done](../plans/operation-fafnir-indicators-master-roadmap.md#definition-of-done).

**Which series.** The owner's choice. The proposal is **`TCU`** (Capacity Utilization:
Total Index), an extended-tier series not yet registered:

- it is public, from FRED, monthly, with 388 ALFRED vintages from 1996-11-15, so the
  load is small and needs no licence decision;
- it is in no composite, so a reclassification changes no stored composite;
- its own catalogue entry already argues for a reclassification: it is catalogued
  coincident, and Phase 0 measured it leading at peaks (median −12 months, n = 6) and
  coincident at troughs (0, n = 7) ([catalogue](catalogue.md)).

Retiring it ends its loading from the stated date; its history stays, and EI-L3 can
reactivate it later with `active_from`. Any other extended series works the same way.

**The steps.** Every inventory change is a pull request the owner reviews, and every
sync is the operator's, or an agent's with the owner's authorisation quoted in
`--authorised-by` ([operations.md](../operations.md#fafnir-indicators-sync); the
[`fafnir-indicators` skill](../../.claude/skills/fafnir-indicators/SKILL.md)).
Commands that ask dismal (`measure-lags`, `backfill`) need the FRED key, so the
operator runs them.

1. **Add.** `fafnir indicators measure-lags --series TCU` proposes the lag rule, bounds,
   release, units and seasonal adjustment. Put them in TCU's inventory entry, regenerate
   the catalogue (`fafnir indicators catalogue`), and open pull request A. After it
   merges: `sync --dry-run` (one `add`), `sync --yes --pr A --reason "..."`, then
   `indicators backfill --series TCU --dry-run`, the backfill, and
   `indicators replay --series TCU`.
2. **Reclassify.** In pull request B, set `panel = "leading"` (with `canonical` saying
   on what basis) and `classification_from = D1`, no earlier than the day of the sync, so that no
   as-of read already made changes. After it
   merges: `sync --dry-run` (one `reclassify`), then the sync.
3. **Retire.** In pull request C, set `retired_from = D2`, a date after D1 and again no earlier than
   the day of the sync. After it
   merges: `sync --dry-run` (one `retire`), then the sync.

The single commands (`add`, `retire`, `reclassify`) are not used here: the point is the
file and `sync`.

**The evidence.** After each step, and posted on #351 with the pull request:

```sql
-- The audit rows: one per change, each with its pull request and inventory commit.
SELECT event_id, occurred_at, actor, authorisation, command, action, pull_request,
       inventory_commit, change
  FROM core.indicator_event WHERE code = 'TCU' ORDER BY event_id;

-- The effective-dated records: the old record stays, the new one starts on its date.
SELECT basis, panel, source, effective_from, effective_to
  FROM mart.v_indicator_classification WHERE code = 'TCU' ORDER BY basis, effective_from;
SELECT state, effective_from, effective_to
  FROM mart.v_indicator_lifecycle WHERE code = 'TCU' ORDER BY effective_from;
```

And the reads, which are what a user sees:

- `fafnir indicators status` and `sync --dry-run` show the registry matching the file
  after each sync (exit 0).
- **Reclassified:** `duk macro panel coincident --as-of <before D1>` has TCU and
  `duk macro panel leading --as-of <before D1>` does not; as of a date after D1, the
  reverse. A series is in one panel at a time (ADR 0031 §4).
- **Retired:** the nightly loads from D2 skip TCU, a panel as of a date from D2 leaves
  it out, and a read as of a date before D2 still serves it.
- `git diff` shows that no migration, and no change outside `doc/indicators/`, was
  needed.

## 4. The rest of the sign-off

The master roadmap's [Phase 3 sign-off](../plans/operation-fafnir-indicators-master-roadmap.md#gates)
also reviews these. Each is already evidenced; the owner reads them with the three
validations above.

- **The traceability table** has evidence in every row for what is built, and names
  what is still open ([master roadmap](../plans/operation-fafnir-indicators-master-roadmap.md#requirements-traceability)).
- **The leakage tests** run in CI on every pull request:
  `test/fafnir/test_indicator_leakage.py` (every read as of T ignores every vintage
  available on or after T), the composite leakage cases in
  `test/fafnir/test_indicator_composite.py`, the regime artifact's refusals in
  `test/fafnir/test_regime_artifact.py`, and fu's own (fu's EI-7.4,
  [rtrimble13/fu#15](https://github.com/rtrimble13/fu/issues/15)).
- **Size and time against the sizing report.** Measured at the pilot and at the full
  core load ([sizing report](../plans/indicators-sizing.md#measured-the-full-core-load-2026-12-12)):
  `core.indicator_vintage` holds 1,231,127 rows in 255 MB against an estimate of about
  0.3 million rows and 60 MB, because NFCI re-estimates its whole history every week
  (943,056 rows); without NFCI the other 26 series hold 288,071 rows, near the
  estimate. The backfill took 24 s for the pilot's five series and 8 min 48 s for the
  other 22. The host has room. Nightly growth is measured over EI-9's three nights.
- **The Treasury regression.** `test/fafnir/test_indicators_treasury_regression.py`
  captures every Treasury read, `duk yc -S db` and the rate checks' SQL as bytes, with
  the indicator migrations rolled back, applied one by one, and applied to the head
  with indicator rows loaded. All must be identical, and are.

## Handover: where everything is

| For | Read |
|---|---|
| Reading the indicators, with examples | [indicators.md](../indicators.md) |
| Every series, its panel, licence and evidence | the [catalogue](catalogue.md), generated from the [inventory](inventory.toml) (CI fails when they drift) |
| Every table, view and function | the [data dictionary](../data_dictionary.md#economic-indicators-migration-0057-adrs-00310032), and its [views and functions](../data_dictionary.md#economic-indicators-views-and-functions) |
| Loading, backfill, replay | [ingestion.md](../ingestion.md#economic-indicators-from-dismal), [backfill.md](../backfill.md#economic-indicators-ei-3-ei-8) |
| The registry, sync, migrations, composites, regime runs, DQ | [operations.md](../operations.md#the-indicator-registry) |
| The nightly step and the morning report | [operations.md](../operations.md#loading-the-indicators-in-order), [nightly_report.md](../nightly_report.md) |
| Operating them on the host as an agent | the [`fafnir-indicators` skill](../../.claude/skills/fafnir-indicators/SKILL.md) |
| Serving: `duk macro`, the API, MCP | [indicators.md](../indicators.md#over-the-api-and-mcp), [agent.md](../agent.md) |
| Why it is built this way | ADRs [0031](../adr/0031-indicator-registry-lifecycle-and-classification.md) to [0036](../adr/0036-regime-probabilities-from-fu-artifacts.md) |
| What is planned and what is left | the [master roadmap](../plans/operation-fafnir-indicators-master-roadmap.md) and [fafnir's roadmap](../plans/indicators-roadmap.md) |
