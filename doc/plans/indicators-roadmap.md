# Economic indicators: fafnir's roadmap

- Status (2026-12-27): **Approved at Gate B, 2026-12-06. In build:** EI-2 to EI-6,
  EI-8, EI-13 and EI-P1 done or built (the composites computed on the host), EI-9 and EI-14 in progress, EI-12 (the close-out) in progress
  (see [the milestone table](#milestones)). The milestones are on GitHub, and every
  draft issue in the [appendix](#appendix-draft-issues) is filed; each heading names
  its issue.
- Scope: fafnir's milestones of
  [Operation Fafnir: Economic Indicators](operation-fafnir-indicators-master-roadmap.md),
  plus the operator's milestone. The other repositories' milestones are summarised
  where fafnir depends on them, and detailed in their own roadmaps.
- Decisions: [ADR 0031](../adr/0031-indicator-registry-lifecycle-and-classification.md)
  to [ADR 0036](../adr/0036-regime-probabilities-from-fu-artifacts.md), accepted 2026-12-06.
- Companions: the [test strategy](indicators-test-strategy.md), the
  [sizing report](indicators-sizing.md), the [inventory](../indicators/inventory.toml)
  and its [catalogue](../indicators/catalogue.md).
- Numbers: the next free migration on `main` is 0056 and the next free ADR is 0031.
  Both are claimed when the pull request merges. Every milestone that adds a migration
  is at least a minor release ([releasing.md](../releasing.md)).

## Contents

- [What fafnir builds](#what-fafnir-builds)
- [Milestones](#milestones)
- [EI-P1 — Operator readiness](#ei-p1--operator-readiness)
- [EI-2 — Registry, lifecycle and vintage tables](#ei-2--registry-lifecycle-and-vintage-tables)
- [EI-3 — Loader and backfill command](#ei-3--loader-and-backfill-command)
- [EI-4 — Mart panels](#ei-4--mart-panels)
- [EI-5 — Indicator DQ](#ei-5--indicator-dq)
- [EI-6 — duk macro, the API and MCP](#ei-6--duk-macro-the-api-and-mcp)
- [EI-8 — Backfill](#ei-8--backfill)
- [EI-9 — Automation and the operations skill](#ei-9--automation-and-the-operations-skill)
- [EI-13 — Composites](#ei-13--composites)
- [EI-14 — Regime probabilities](#ei-14--regime-probabilities)
- [EI-12 — Documentation and handover](#ei-12--documentation-and-handover)
- [Later](#later)
- [Appendix: draft issues](#appendix-draft-issues)

## What fafnir builds

- **A registry** of indicator series, with lifecycle, classification and audit. It
  sits beside the Treasury tables and leaves them untouched. Its desired state is a
  reviewed file.
- **An append-only vintage table** holding ALFRED's realtime periods, with landing
  payloads and a release calendar.
- **A loader** driven by the registry, with a restartable backfill and a nightly
  upkeep step.
- **Mart reads**: three panels on three grids, transforms within one vintage, derived
  spreads, composites with their own vintages, and regime probabilities.
- **DQ checks** in the SQL framework, plus dorq in shadow.
- **Serving**: `duk macro`, the HTTP API and MCP tools.
- **Operations**: the `fafnir-indicators` skill and runbooks.

## Milestones

| ID | Milestone | Depends on | R-IDs | Status |
|---|---|---|---|---|
| [EI-P1](https://github.com/rtrimble13/fafnir/milestone/18) | Operator readiness | dismal's first release (EI-1) | EI-R14 | done 2026-12-22 (#332): `dismal` 0.2.1 installed (every indicator run records it), FRED reached from the host, and the host's disk and memory measured at the pilot (#343); the BLS and BEA keys confirmed by the operator, their reads first exercised by the first BLS or BEA load |
| [EI-2](https://github.com/rtrimble13/fafnir/milestone/19) | Registry, lifecycle and vintage tables | — | EI-R1, EI-R2, EI-R4, EI-R7, EI-R8 | built (3.23.0, #379; the migration is 0057, applied 2026-12-09): #333, #334, #335 |
| [EI-3](https://github.com/rtrimble13/fafnir/milestone/20) | Loader and backfill command | EI-1, EI-2 | EI-R2, EI-R3, EI-R4, EI-R9 | built (3.25.0); the host steps are EI-8 |
| [EI-4](https://github.com/rtrimble13/fafnir/milestone/21) | Mart panels | EI-2 | EI-R1, EI-R3, EI-R4 | built (3.26.0, migration 0058): #339, #383; the turns before 1980 are known from 1980-06-03, the owner's decision of 2026-12-07 (3.29.0, migration 0060) |
| [EI-5](https://github.com/rtrimble13/fafnir/milestone/22) | Indicator DQ | EI-3 | EI-R10, EI-R13 | built (3.30.0): #340, eight of the ten checks and dorq in shadow; `indicator_composite_mismatch` came with the composites (EI-13, #347; 3.39.0), `indicator_mirror_disagreement` waits for the owner; the exit criteria are met at EI-8's pilot |
| [EI-6](https://github.com/rtrimble13/fafnir/milestone/23) | `duk macro`, the API and MCP | EI-4 | EI-R5 | built (3.31.0, migration 0061): #341, #342; the API serves the reads once the operator migrates and restarts `fafnir-api` ([operations.md](../operations.md#applying-migration-0061)) |
| [EI-8](https://github.com/rtrimble13/fafnir/milestone/24) | Backfill: pilot, review, full core | EI-3, EI-4, EI-5, EI-P1 | EI-R2, EI-R14 | done 2026-12-12: the pilot ran and was reviewed (#343, recommendations agreed); the full core load (#344, run 2027) ran with the owner's confirmation after a logical dump, 1,163,434 vintages, replayed from landing; its revision-outlier flags are under review on #344 |
| [EI-9](https://github.com/rtrimble13/fafnir/milestone/25) | Automation and the operations skill | EI-8 | EI-R9, EI-R12 | in progress: the nightly step (#345: calendar re-read and `ingest indicators`, 3.37.0) is built; the skill (#346) is merged (#420, 2026-12-13) and deployed, its acceptance test open; the nightly step runs (2026-12-15 run 2049, 12-16 run 2079); exit: three clean nights after the full core load, whose result is not recorded on #345 yet |
| [EI-13](https://github.com/rtrimble13/fafnir/milestone/26) | Composites | EI-4, EI-8 (pilot) | EI-R1, EI-R3, EI-R4 | built (3.39.0, migration 0062): #347; the operator migrates, measures the bounds, syncs them by a reviewed inventory change, then runs `composite update` and `rebuild --verify` ([operations.md](../operations.md#the-composites-fafnir-indicators-composite)); #344's load is done (closed 2026-12-16); the composites are computed on the host (first checked by the 2026-12-18 night's DQ run), and a composite is known when a declared member is (#475, 3.74.1); `rebuild --verify` is not recorded |
| [EI-14](https://github.com/rtrimble13/fafnir/milestone/27) | Regime probabilities (fafnir's part) | EI-13; fu's regime model | EI-R1, EI-R3, EI-R4, EI-R5, EI-R15 | in progress: built: the contract (#348, #425, both closed), the tables, `fafnir regime load` and the DQ checks (#349, 3.44.0); the reads (`duk macro regime`, the API, MCP `macro_regime`; 3.45.0); the nightly step (`fafnir regime nightly` and `status`, the `fafnir-regime` unit; 3.47.0); open: the composites in the night (EI-9), the operator's backfill, the first version (#350) |
| [EI-12](https://github.com/rtrimble13/fafnir/milestone/28) | Documentation and handover (fafnir's part) | all | EI-R8, EI-R11 | in progress (#351): the docs and the traceability evidence are complete for what is built; of Phase 3, the reproduction from landing has passed, and the real-time versus revised comparison (fu#18) and the lifecycle exercise are open ([validation](../indicators/validation.md)) |

The other milestones belong to other repositories:

- EI-1 is dismal's.
- EI-7 and fu's half of EI-14 are fu's.
- EI-10 is alpha-tango's.
- EI-11 is portable's, with the fit and arima-garch notes.

All of them are in the [master roadmap](operation-fafnir-indicators-master-roadmap.md#milestones).

---

## EI-P1 — Operator readiness

**Scope.** Operator actions on the host. None of them is code in this repository.

| Action | Why | Needed by |
|---|---|---|
| Install the first dismal release with the full-vintage mode (v0.2.0 in dismal's roadmap), pinned by version | The loader calls it (ADR 0035) | EI-3 on the host |
| `BLS_API_KEY` and `BEA_API_KEY` in `/etc/fafnir/fafnir.env` | The keyless BLS lane is exhausted on shared addresses, and BEA answers nothing without a key (MEASURED) | any agency read |
| Outbound HTTPS to `api.bls.gov` and `apps.bea.gov` | The same | any agency read |
| Record `df -h` and `free -h` | The sizing report's unknowns | the pilot review |

**Exit criteria.**

- `dismal --version` on the host reports the pinned release.
- `dismal fred data PAYEMS --vintages all --format json` returns realtime periods
  under the `dismal.fred.vintages` contract (dismal ADR 0022).
- `dismal bls` and `dismal bea` each return one known series.
- Free space is recorded in the pilot review.

---

## EI-2 — Registry, lifecycle and vintage tables

**Scope.** [ADR 0031](../adr/0031-indicator-registry-lifecycle-and-classification.md)
and the storage half of [ADR 0032](../adr/0032-indicator-vintages-and-availability.md).

### Tables (one migration, with a `.down.sql`)

- `core.indicator_series`
- `core.indicator_lifecycle`
- `core.indicator_classification`
- `core.indicator_event`
- `core.indicator_vintage`, append-only by trigger. Its key is
  `(indicator_id, obs_date, realtime_start)`. Values are stored as `NUMERIC` with
  `value_text`.
- `landing.economic_payload`
- `core.indicator_release`, `core.indicator_release_date`
- NBER's announcement dates: a small reference table, filled from a reviewed file. Its
  source was read in EI-4 (#383); the turns before 1980 are known from a stated date
  and marked `stated` (migration 0060).

Grants follow the existing roles. Every column gets a comment.
`doc/data_dictionary.md` gains the tables and fixes its stale line ("not loaded yet").

### Commands

| Command | What it does |
|---|---|
| `fafnir indicators sync [--dry-run\|--yes] [--format json]` | Applies `doc/indicators/inventory.toml` to the registry, one event per change. Refuses an `active` series with no lag rule or bounds |
| `fafnir indicators add\|retire\|reclassify CODE …` | Applies one change, then prints the inventory edit it needs |
| `fafnir indicators status [--format json]` | Reports drift between the file and the registry, lifecycle states and last loads |
| `fafnir indicators purge CODE --confirm CODE` | Operator only. Refuses unless a dump after the last load exists |
| `fafnir indicators catalogue [--check]` | Writes `doc/indicators/catalogue.md` from the inventory. `--check` fails on drift |

### Other deliverables

- **CI.** `fafnir indicators catalogue --check` runs in the docs gate.
- **A Treasury regression test.** It reads `fn_risk_free`, `v_treasury_rate*`,
  `duk yc -S db` and the rate checks on the fixture database before and after the
  migration, and requires byte-identical output.

### Tests

- Migration up, down and up.
- Append-only triggers reject `UPDATE` and `DELETE`.
- Sync is idempotent, and its dry run writes nothing.
- Reclassification and retirement leave as-of reads before their effective date
  unchanged.
- The catalogue drift check fails on a changed inventory.
- The Treasury regression test passes.

### Exit criteria

- The migration runs on development and on a copy of production; the owner's operator
  applies it in production.
- `sync --dry-run` against the committed inventory lists 34 rows to add: 28 fetched,
  4 derived (33 and 27 since BAA10Y was dropped on 2026-12-09), and the 2 labels counted among the fetched (see the catalogue). It also
  lists 3 composites, and refuses every series whose lag rule is not yet set. That
  refusal is expected until EI-3.

---

## EI-3 — Loader and backfill command

**Scope.** [ADR 0035](../adr/0035-indicator-loading-dq-and-operations.md) §1–§2, and the
loading half of [ADR 0034](../adr/0034-indicator-sources-precedence-and-licensing.md).

### Deliverables

- `fafnir.sources.fred` gains the full-vintage call (`dismal fred data ID --vintages all`,
  contract `dismal.fred.vintages`), the series-to-release lookup
  (`dismal fred series release ID`) and the release calendar
  (`dismal fred releases calendar RELEASE_ID --start D --end D`). `fafnir.sources` still imports nothing from
  the warehouse (ADR 0017).
- `fafnir.sources.bls` and `fafnir.sources.bea` go through dismal, for the series FRED
  lacks. Nothing in core uses them yet; the DQ cross-check does.
- `fafnir ingest indicators [--series …] [--dry-run] [--format json]`. For each series:
  land, parse, insert absent rows, quarantine conflicts, then advance the watermark.
- `fafnir indicators backfill (--series … | --tier core) [--dry-run]`. It is
  restartable by series and throttled.
- `fafnir indicators measure-lags --series …` (read-only). It computes each series' first-release
  lags over ALFRED's coverage and proposes `lag_rule_days` and bounds for the
  inventory. The owner reviews the result in a pull request.
- Release-calendar load, for every release in the registry over an explicit range.

### Tests

The loader tests of the [test strategy](indicators-test-strategy.md#loader):

- synthetic dismal output covering every `vintage_source`;
- a revision, a withdrawal (`.`), a rewritten history (quarantined), and a re-pull
  (no rows);
- an unknown contract version (refused);
- metadata drift (refused);
- one series failing (the others load).

### Exit criteria

- On the development host, the pilot's six series load.
- `measure-lags` proposals are merged into the inventory.
- A second run inserts nothing.
- `--dry-run` writes nothing, not even a run row.

---

## EI-4 — Mart panels

**Scope.** [ADR 0033](../adr/0033-indicator-panels-transforms-and-composites.md) §1–§4
and §7, and the read rules of ADR 0032 §3–§5.

### Deliverables

- The vintage reads `mart.fn_indicator_as_of(as_of, …)` and `mart.v_indicator_latest`.
  `realtime_end` is derived on read.
- The three grids. Session and month-end values are carried forward with `age_days`.
- `mart.fn_indicator_transform`: `level`, `diff`, `pct`, `log_diff`, `yoy`, computed
  within one vintage set.
- Derived spreads (`T10Y3M`, `T10Y2Y`, `T10YFF`) and the ratio `TOTALSL_PI`, computed
  on read. The Treasury legs are read through `mart.v_treasury_rate` only.
- `real_time=strict|dated`.
- `mart.v_indicator_state` per panel.
- Bulk reads in `duk.datasource.panels` (`panel_indicators`, `panel_indicator_vintages`).
  These require `as_of` or `latest=True`, and carry lineage blocks with the requested
  `as_of`.

### Tests

- **fafnir's leakage test**: change every vintage after T; every as-of-T read is byte
  identical.
- Hand-computed as-of values on a synthetic revised series.
- A year-on-year change within one vintage, against a deliberately revised base month.
- A spread's availability is the later of its legs.
- A `lag_rule` row read as of a date before its `realtime_start`: excluded under strict,
  flagged `dated_by_rule` under dated; read as an ordinary vintage from its
  `realtime_start` on.
- The session grid never uses a value on its `available_on` day.

### Exit criteria

On the pilot data:

- as-of reads for 20 dates, checked by hand against ALFRED's pages, match;
- the lineage block names the runs and payloads.

---

## EI-5 — Indicator DQ

**Scope.** [ADR 0035](../adr/0035-indicator-loading-dq-and-operations.md) §4.

### Deliverables

- The ten `indicator_*` checks, each scoped to indicator series only.
- dorq shadow profiles in `etc/dorq/indicators/`: DQ108, DQ201 and DQ202 on the stated
  scale, and DQ305.
- The nightly report's indicators section.
- No change to the rate checks or to dorq.

### Tests

- Each check fires on a synthetic case built to trip it, and stays silent on its near
  miss.
- `indicator_revision_outlier` ignores an annual revision the calendar marks.
- No `rate_*` check sees an indicator row.

### Exit criteria

- The pilot's DQ results are in the pilot review.
- No check is in error on clean pilot data, or the reason is explained.

### Status

Built in 3.30.0 (#340). The six SQL checks fafnir runs are in `fafnir.dq.checks`
(with `dq recheck`), beside the loader's two (`indicator_rejected`,
`indicator_metadata_drift`, EI-3); the dorq profile is `etc/dorq/indicators/dorq.toml`,
run by `fafnir.dq.dorq_indicators` in shadow only; the section is
`fafnir indicators report` (`fafnir.indicators.report`), in `collect_facts.sh`'s
`INDICATORS`. `indicator_composite_mismatch` came with the composites (EI-13, #347;
3.39.0), written by `composite rebuild --verify`. One check is not built:
`indicator_mirror_disagreement` needs a series marked for the
agency cross-check and a path to the agency's values (ADR 0034 §3: extended tier
only), which is the owner's decision. The exit criteria wait for EI-8's pilot.
[operations.md](../operations.md#indicator-data-quality) has the runbook.

---

## EI-6 — `duk macro`, the API and MCP

**Scope.** [ADR 0033](../adr/0033-indicator-panels-transforms-and-composites.md) §6.

### Deliverables

- **`duk macro series|panel|obs|vintages|calendar`** (`regime` comes in EI-14), with
  these options:
  - `--as-of`, `--latest`, `--grid native|session|month_end`, `--transform`,
    `--wide`, `--real-time strict|dated`;
  - `--for-series DATES.csv --lag 1 --format csv`;
  - exact decimal text in JSON.
- Vendor modes `-S fred|bls|bea`, which run dismal and store nothing.
- `SERVED_READS` entries for the HTTP API.
- MCP `read` tools `macro_catalogue`, `macro_panel`, `macro_series` and
  `macro_calendar`, and `ops` tools for registry status, ingestion and indicator DQ.
  `test_profiles.py` is updated.
- Documentation: `doc/duk.md`, and a new guide `doc/indicators.md` with worked examples.
  The examples include an as-of read, a vintage history, real-time versus revised, and
  the real-time Sahm rule.

### Tests

- The duk contract tests:
  - CLI and library outputs agree;
  - bulk reads refuse a call with neither `as_of` nor `latest`;
  - a bare CLI call says "latest (revised)";
  - JSON values are decimal text;
  - the CSV for one series lags by exactly one session.
- The MCP profile test.

### Exit criteria

- The API on the host serves the reads after its restart.
- An MCP client reads a panel as of a date.

---

## EI-8 — Backfill

**Scope.** ADR 0035 §2. The operator runs every production step.

1. **Pilot**: PAYEMS, GDPC1, ICSA, INDPRO, UMCSENT and T10Y3M. The licence reading was
   done on 2026-12-09 ([ADR 0034](../adr/0034-indicator-sources-precedence-and-licensing.md),
   amendment): UMCSENT is loaded as `third_party`, and the owner left BAA10Y out of the
   pilot, with T10Y3M in its place. T10Y3M is derived from Treasury data, so the pilot
   fetches five series. The owner dropped BAA10Y from the core tier the same day, so the
   full core load (#344) does not store it.
2. **Pilot review** (owner): see the master roadmap's [gates](operation-fafnir-indicators-master-roadmap.md#gates).
   Measured rows, size and time are compared with the [sizing report](indicators-sizing.md).
   `fafnir indicators pilot-review` gathers the evidence, read-only, for the issue
   ([operations.md](../operations.md#fafnir-indicators-pilot-review)).
3. **Full core load**: a logical dump, then the owner's explicit confirmation, then the
   backfill of the remaining core series and inputs.

**Exit criteria.**

- Every core series loaded.
- Vintage counts within ALFRED's for each.
- DQ clean or explained.
- Measured size recorded in the sizing report.

---

## EI-9 — Automation and the operations skill

**Deliverables.**

- `upkeep fafnir ingest indicators`, then `fafnir indicators composite update` (after
  EI-13), in `scripts/daily_update.sh` after `ingest rates`.
- The nightly report section.
- `.claude/skills/fafnir-indicators/`, modelled on `fafnir-factors`. Its scope:
  - read the night;
  - triage the `indicator_*` flags;
  - re-run;
  - add, retire and reclassify through the file and `sync`;
  - prepare, never perform, backfills, syncs and purges.
- Runbooks in `doc/operations.md`, and a pointer from `fafnir-dba`.

**Exit criteria.**

- Three consecutive nights load new vintages with no unexplained flags.
- An agent using the skill triages a planted flag correctly.

---

## EI-13 — Composites

**Scope.** [ADR 0033](../adr/0033-indicator-panels-transforms-and-composites.md) §5.

### Deliverables

- `fafnir indicators composite update [--as-of …]` and
  `fafnir indicators composite rebuild --verify`.
- Derivation `cb_style_v1`.
- Composites stored as `derived` vintages, with member lineage.
- `duk macro panel composites`.
- The `indicator_composite_mismatch` check.

### Tests

- Hand-computed composite on a three-member synthetic panel: the symmetric change, the
  expanding-window scaling and the cumulation.
- Leakage: change any member vintage after T, and the composite as of T is unchanged.
- Fewer than half the members present gives `NULL`.
- An inverted member.
- Rebuild matches stored.

### Exit criteria

- Composites cover the loaded history.
- Their turning points against NBER dates are reported in the regime model review.

Built in 3.39.0 (#347, migration 0062): `fafnir.indicators.composite` (the method,
no database) and `fafnir.indicators.composite_run` (update, measure, verify), the
three composite tables and the reads that serve them, `duk macro panel composites`
and MCP's `macro_panel(panel="composites")`, and `indicator_composite_mismatch`.
The choices §5 left open are in ADR 0033's amendment of 2026-12-12. The full core
load they waited for is done (2026-12-12, #344); of the exit criteria,
`composite rebuild --verify` on the host is not recorded yet.
- The listed differences from the Conference Board's indexes are documented in the
  catalogue and the guide.

---

## EI-14 — Regime probabilities

**Scope.** [ADR 0036](../adr/0036-regime-probabilities-from-fu-artifacts.md). fu's
half is its ADR 0012.

### Deliverables

- `doc/schemas/regime-manifest.schema.json`. It is designed here first and copied into
  fu.
- `core.regime_model`, `core.regime_run`, `core.regime_probability`, and
  `mart.v_regime_realtime`, in one migration.
- `fafnir regime load RUN_DIR [--dry-run]`.
- The regime nightly step, run when a composite gained a vintage.
- DQ: `regime_probability_invalid`, `regime_run_missing`, `regime_input_mismatch`.
- `duk macro regime`, the API read, the MCP tool `macro_regime`.

### Tests

- The contract validates fu's example manifest.
- A run with a mismatched input vintage is refused.
- A non-converged run is refused.
- A smoothed-probability artifact, or one carrying an in-sample path, is refused by the
  production loader.
- No read projects probabilities forward.

### Exit criteria

- The historical real-time path is backfilled by the operator.
- The owner reviews and publishes the first regime model version.
- The nightly step runs for three release days.

---

## EI-12 — Documentation and handover

- Data dictionary, catalogue, `doc/indicators.md`, runbooks and ADRs complete.
- `doc/extending.md`'s row marked built.
- The master roadmap's traceability evidence filled in.
- Phase 3 validation:
  - a backfill reproduced from landing alone;
  - real-time versus revised on the core panel;
  - a series added, reclassified and retired end to end.
- How each is run, what passes and where its evidence goes:
  [the Phase 3 validation](../indicators/validation.md), which also indexes the
  documentation for handover.

---

## Later

- **EI-L2: the Real-Time Data Set.** A source in `fafnir.sources`, `vintage_source`
  `rtdsm`, for the core variables it covers.
- **EI-L3: the extended inventory.** Twelve series, through the add-series workflow.
- **An equity index proxy** from fafnir's prices and caps. It needs its own ADR, and it
  completes the leading composite.
- **Same-session availability** for pre-open releases (ADR 0032 §3). Also
  release-aware morning loads.
- **Converging the Treasury tables into the registry.** It needs its own ADR, and
  nothing needs it now.

---

## Appendix: draft issues

These were the drafts for Gate B. Gate B approved them on 2026-12-06, and each is filed
on its milestone with the label `area:indicators` (created the same day); the heading
names the issue. The text below is the plan as approved: the issue is where work and
any change of scope are recorded.

Other repositories' drafts are in their own roadmaps, and are listed at the end of this
appendix.

Each fafnir issue records:

- **Goal**
- **Acceptance**: acceptance criteria
- **Deps**: dependencies
- **MS**: milestone
- **R-IDs**
- **Files**: files likely touched
- **Docs**: docs to update
- **Labels**

### fafnir

**F1. EI-P1: Operator readiness for indicators.** ([#332](https://github.com/rtrimble13/fafnir/issues/332))
- **Goal:** The host can run dismal's full-vintage mode and reach BLS and BEA.
- **Acceptance:** the EI-P1 exit criteria, recorded in the issue.
- **Deps:** dismal's first release.
- **MS:** EI-P1.
- **R-IDs:** EI-R14.
- **Files:** none.
- **Docs:** `doc/operations.md` (prerequisites).
- **Labels:** `owner:operator`, `area:ops`, `type:gate`.

**F2. EI-2: Indicator registry, lifecycle, classification, audit, vintage, landing and calendar tables.** ([#333](https://github.com/rtrimble13/fafnir/issues/333))
- **Goal:** ADR 0031 and ADR 0032's storage, in one reversible migration.
- **Acceptance:**
  - the migration runs up, down and up;
  - the append-only triggers work;
  - the Treasury regression test is byte identical;
  - every column has a comment;
  - the data dictionary is updated.
- **Deps:** none.
- **MS:** EI-2.
- **R-IDs:** EI-R1, EI-R2, EI-R4, EI-R7.
- **Files:** `sql/migrations/00NN_indicators.{up,down}.sql`, `src/fafnir/db/repository.py`, `test/…`.
- **Docs:** `doc/data_dictionary.md`, `doc/architecture.md`.
- **Labels:** `area:indicators`, `type:schema`, `size:L`, `critical-path`.

**F3. EI-2: `fafnir indicators sync|add|retire|reclassify|status|purge`.** ([#334](https://github.com/rtrimble13/fafnir/issues/334))
- **Goal:** Registry changes come only from the reviewed file, audited.
- **Acceptance:**
  - sync is idempotent;
  - `--dry-run` writes nothing;
  - every change has an event row;
  - an active series without a lag rule or bounds is refused;
  - purge refuses without a fresh dump;
  - all commands take `--format json`.
- **Deps:** F2.
- **MS:** EI-2.
- **R-IDs:** EI-R7, EI-R9.
- **Files:** `src/fafnir/cli.py`, `src/fafnir/indicators/registry.py`.
- **Docs:** `doc/operations.md`.
- **Labels:** `area:indicators`, `size:M`.

**F4. EI-2: The inventory file, the catalogue generator and the CI drift check.** ([#335](https://github.com/rtrimble13/fafnir/issues/335))
- **Goal:** `doc/indicators/inventory.toml` generates `catalogue.md`, and CI fails on
  drift.
- **Acceptance:**
  - the generated catalogue matches the committed one;
  - a changed inventory with a stale catalogue fails the docs gate.
- **Deps:** F3.
- **MS:** EI-2.
- **R-IDs:** EI-R8.
- **Files:** `src/fafnir/indicators/catalogue.py`, `.github/workflows/docs-gate.yml`.
- **Docs:** `doc/indicators/`.
- **Labels:** `area:indicators`, `size:S`.

**F5. EI-3: Full-vintage FRED client and the BLS and BEA sources.** ([#336](https://github.com/rtrimble13/fafnir/issues/336))
- **Goal:** `fafnir.sources` calls dismal's full-vintage, series-release and
  release-dates modes, and its BLS and BEA paths.
- **Acceptance:**
  - parses dismal's contract and refuses an unknown version;
  - keeps raw text values;
  - the sources boundary test still passes.
- **Deps:** dismal EI-1.
- **MS:** EI-3.
- **R-IDs:** EI-R2, EI-R5.
- **Files:** `src/fafnir/sources/fred.py`, `bls.py`, `bea.py`.
- **Docs:** `doc/ingestion.md`.
- **Labels:** `area:indicators`, `vendor:fred`, `size:M`.

**F6. EI-3: `fafnir ingest indicators` and `fafnir indicators backfill`.** ([#337](https://github.com/rtrimble13/fafnir/issues/337))
- **Goal:** ADR 0035 §1–§2.
- **Acceptance:**
  - the loader tests in the test strategy;
  - per-series isolation;
  - a watermark;
  - a re-pull inserts nothing;
  - a conflict is quarantined.
- **Deps:** F2, F5.
- **MS:** EI-3.
- **R-IDs:** EI-R2, EI-R3, EI-R4, EI-R9.
- **Files:** `src/fafnir/ingest/indicators.py`.
- **Docs:** `doc/ingestion.md`, `doc/backfill.md`.
- **Labels:** `area:indicators`, `size:L`, `critical-path`.

**F7. EI-3: `fafnir indicators measure-lags` and the release calendar.** ([#338](https://github.com/rtrimble13/fafnir/issues/338))
- **Goal:** Lag rules and bounds proposed from the data. Release dates loaded.
- **Acceptance:**
  - proposals for the pilot series are merged into the inventory by pull request;
  - the calendar loads for an explicit range.
- **Deps:** F6.
- **MS:** EI-3.
- **R-IDs:** EI-R3.
- **Files:** `src/fafnir/indicators/lags.py`.
- **Docs:** `doc/indicators.md`.
- **Labels:** `area:indicators`, `size:S`.

**F8. EI-4: As-of and latest reads, grids, transforms, derived spreads, state views.** ([#339](https://github.com/rtrimble13/fafnir/issues/339))
- **Goal:** ADR 0033 §1–§4 and §7.
- **Acceptance:**
  - fafnir's leakage test;
  - hand-computed as-of and year-on-year values;
  - spread availability;
  - strict and dated modes;
  - lineage blocks carry `as_of`.
- **Deps:** F2.
- **MS:** EI-4.
- **R-IDs:** EI-R1, EI-R3, EI-R4.
- **Files:** `sql/migrations/00NN_indicator_mart.{up,down}.sql`, `src/duk/datasource/panels.py`.
- **Docs:** `doc/data_dictionary.md`, `doc/indicators.md`.
- **Labels:** `area:indicators`, `area:mart`, `size:L`, `critical-path`.

**F9. EI-5: Indicator DQ checks and dorq shadow profiles.** ([#340](https://github.com/rtrimble13/fafnir/issues/340))
- **Goal:** ADR 0035 §4.
- **Acceptance:**
  - each check fires on its synthetic case and is silent on its near miss;
  - no rate check sees indicator rows;
  - dorq profiles run in shadow;
  - the nightly report has the section.
- **Deps:** F6.
- **MS:** EI-5.
- **R-IDs:** EI-R10, EI-R13.
- **Files:** `src/fafnir/dq/checks.py`, `etc/dorq/indicators/`, `src/fafnir/report/`.
- **Docs:** `doc/dorq.md`, `doc/nightly_report.md`.
- **Labels:** `area:indicators`, `area:dq`, `size:M`.

**F10. EI-6: `duk macro` and its vendor modes.** ([#341](https://github.com/rtrimble13/fafnir/issues/341))
- **Goal:** ADR 0033 §6 on the CLI and library.
- **Acceptance:**
  - the duk contract tests;
  - decimal text in JSON;
  - `--for-series … --lag 1` CSV;
  - vendor modes store nothing and say so.
- **Deps:** F8.
- **MS:** EI-6.
- **R-IDs:** EI-R5.
- **Files:** `src/duk/cli.py`, `src/duk/datasource/`.
- **Docs:** `doc/duk.md`, `doc/indicators.md`.
- **Labels:** `area:indicators`, `area:duk-mcp`, `size:M`.

**F11. EI-6: HTTP API reads and MCP tools for indicators.** ([#342](https://github.com/rtrimble13/fafnir/issues/342))
- **Goal:** The same reads served by the API and MCP.
- **Acceptance:**
  - `SERVED_READS` entries;
  - the MCP `read` and `ops` tools;
  - `test_profiles.py`;
  - the API on the host serves them after restart (operator).
- **Deps:** F10.
- **MS:** EI-6.
- **R-IDs:** EI-R5.
- **Files:** `src/fafnir_api/`, `src/fafnir_mcp/server.py`.
- **Docs:** `doc/agent.md`.
- **Labels:** `area:indicators`, `area:duk-mcp`, `size:M`.

**F12. EI-8: Pilot backfill and review.** ([#343](https://github.com/rtrimble13/fafnir/issues/343))
- **Goal:** Six series loaded on the host and reviewed.
- **Acceptance:** the pilot review gate's evidence is posted to the issue, and the owner
  approves.
- **Deps:** F6–F9, F1.
- **MS:** EI-8.
- **R-IDs:** EI-R2, EI-R14.
- **Files:** none.
- **Docs:** `doc/plans/indicators-sizing.md` (measured).
- **Labels:** `owner:operator`, `type:gate`, `area:indicators`.

**F13. EI-8: Full core backfill in production.** ([#344](https://github.com/rtrimble13/fafnir/issues/344))
- **Goal:** Every core series loaded.
- **Acceptance:**
  - a logical dump and the owner's explicit confirmation are recorded;
  - vintage counts within ALFRED's;
  - DQ clean or explained.
- **Deps:** F12.
- **MS:** EI-8.
- **R-IDs:** EI-R2.
- **Files:** none.
- **Docs:** `doc/backfill.md`.
- **Labels:** `owner:operator`, `area:indicators`.

**F14. EI-9: Nightly indicators step and the report section.** ([#345](https://github.com/rtrimble13/fafnir/issues/345))
- **Goal:** ADR 0035 §3.
- **Acceptance:** three clean nights on the host.
- **Deps:** F13.
- **MS:** EI-9.
- **R-IDs:** EI-R9.
- **Files:** `scripts/daily_update.sh`.
- **Docs:** `doc/operations.md`, `doc/nightly_report.md`.
- **Labels:** `area:indicators`, `area:ops`, `size:S`.

**F15. EI-9: The `fafnir-indicators` skill and runbooks.** ([#346](https://github.com/rtrimble13/fafnir/issues/346))
- **Goal:** ADR 0035 §5.
- **Acceptance:** an agent triages a planted flag, and prepares a sync and a backfill
  without running either.
- **Deps:** F14.
- **MS:** EI-9.
- **R-IDs:** EI-R12.
- **Files:** `.claude/skills/fafnir-indicators/`.
- **Docs:** `doc/operations.md`, `.claude/skills/fafnir-dba/` (pointer).
- **Labels:** `area:indicators`, `area:ops`, `size:M`.

**F16. EI-13: Composites `cb_style_v1`.** ([#347](https://github.com/rtrimble13/fafnir/issues/347))
- **Goal:** ADR 0033 §5.
- **Acceptance:**
  - a hand-computed three-member composite;
  - leakage;
  - half-member rule;
  - an inverted member;
  - rebuild `--verify`;
  - the mismatch check.
- **Deps:** F8, F12.
- **MS:** EI-13.
- **R-IDs:** EI-R1, EI-R3, EI-R4.
- **Files:** `src/fafnir/indicators/composite.py`, the mart migration.
- **Docs:** `doc/indicators.md`, the catalogue.
- **Labels:** `area:indicators`, `size:L`.

**F17. EI-14: The regime manifest contract.** ([#348](https://github.com/rtrimble13/fafnir/issues/348))
- **Goal:** `doc/schemas/regime-manifest.schema.json`, designed here and copied into fu.
- **Acceptance:** it validates fu's example; the version is recorded.
- **Deps:** F16.
- **MS:** EI-14.
- **R-IDs:** EI-R4.
- **Files:** `doc/schemas/`.
- **Docs:** `doc/schemas/README`.
- **Labels:** `area:indicators`, `type:adr`, `size:S`.

**F18. EI-14: Regime tables, loader, DQ and reads.** ([#349](https://github.com/rtrimble13/fafnir/issues/349))
- **Goal:** ADR 0036.
- **Acceptance:**
  - the EI-14 tests;
  - the backfilled real-time path;
  - no forward projection served.
- **Deps:** F17; fu's regime model.
- **MS:** EI-14.
- **R-IDs:** EI-R1, EI-R3, EI-R4, EI-R5, EI-R15.
- **Files:** `sql/migrations/00NN_regime.{up,down}.sql`, `src/fafnir/regime/`, `src/duk/…`, `src/fafnir_mcp/`.
- **Docs:** `doc/indicators.md`, `doc/data_dictionary.md`.
- **Labels:** `area:indicators`, `type:schema`, `size:L`.

**F19. EI-14: Publish the first regime model version.** ([#350](https://github.com/rtrimble13/fafnir/issues/350))
- **Goal:** The owner reviews and publishes.
- **Acceptance:** the review evidence (master roadmap gates) is posted, and the owner
  publishes.
- **Deps:** F18.
- **MS:** EI-14.
- **R-IDs:** EI-R15.
- **Files:** none.
- **Docs:** none.
- **Labels:** `owner:operator`, `type:gate`.

**F20. EI-12: Documentation, traceability and Phase 3 validation.** ([#351](https://github.com/rtrimble13/fafnir/issues/351))
- **Goal:** The definition of done.
- **Acceptance:**
  - every traceability row has evidence;
  - a reproduction from landing;
  - real-time versus revised;
  - a series added, reclassified and retired end to end;
  - the `extending.md` row is marked built.
- **Deps:** all.
- **MS:** EI-12.
- **R-IDs:** EI-R8, EI-R11.
- **Files:** `doc/`.
- **Docs:** all.
- **Labels:** `area:indicators`, `size:M`.

### Other repositories (detail in their roadmaps)

| Repository | Drafts | Where |
|---|---|---|
| dismal | release-on-merge; the full-vintage mode and contract; series-release and release-dates outputs; contract tests; BLS and BEA paths; the first release | dismal `docs/roadmap.md` |
| fu | the generic time-series diagnostics layer; `fu.diagnostics.macro` and the leakage test; the regime model kind; the regime nightly run and its artifact | fu `ROADMAP.md` |
| alpha-tango | `economic-dashboard` 0.1.0 (creates the domain); `recession-indicators` 0.1.0; `business-cycle-regime` 0.1.0 | alpha-tango `docs/roadmap.md` |
| portable | providers: read `duk macro` panels as of a stated date (deferred until `po` or `risky` needs them) | portable `docs/roadmap.md` |
