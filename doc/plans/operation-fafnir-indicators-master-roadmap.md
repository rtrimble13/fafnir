# Operation Fafnir: Economic Indicators — master roadmap

- Status (2026-12-28): **Approved at Gate B on 2026-12-06. In build; EI-12, the
  close-out, in progress.** fafnir's EI-2 to EI-6, EI-13 and EI-14's code are built and
  their migrations applied (0057 to 0069); the full core load ran on 2026-12-12 (EI-8,
  run 2027); EI-9's nightly step runs (runs 2049 and 2079, 2026-12-15 and 12-16). dismal's EI-1 and
  the operator's EI-P1 are done (2026-12-25 and 12-22), and two of EI-10's three skills
  are built (alpha-tango, 2026-12-25). The
  composites are computed on the host: the 2026-12-18 night's DQ run was the first to
  check their vintages, and a composite now counts as known when a declared member
  is (#475, 3.74.1; the recheck on the host is the operator's). `composite rebuild --verify` passed on the host, and EI-13 was
  closed on 2026-12-28. No regime version is
  published: the regime backfill, `fu regime evaluate` and the owner's review come
  first (fu#22, #350). Each milestone's
  status is in [indicators-roadmap.md](indicators-roadmap.md#milestones). Gate A was
  decided on 2026-12-05 and 2026-12-06. Every ADR below is Accepted, and its number was
  claimed when its planning pull request merged. The milestones and issues are on
  GitHub. Each migration number is claimed when the pull request that adds the
  migration merges. What is left is in the
  [traceability table](#requirements-traceability) and the
  [Phase 3 validation](../indicators/validation.md).
- This document covers the whole operation. Each repository has its own roadmap with
  the detail:

  | Repository | Its roadmap | Its ADRs (accepted 2026-12-06) |
  |---|---|---|
  | `rtrimble13/fafnir` (this one) | [indicators-roadmap.md](indicators-roadmap.md) | [0031](../adr/0031-indicator-registry-lifecycle-and-classification.md) to [0036](../adr/0036-regime-probabilities-from-fu-artifacts.md) |
  | `rtrimble13/dismal` | [`docs/roadmap.md`](https://github.com/rtrimble13/dismal/blob/main/docs/roadmap.md) | `docs/adr/` 0021 (release-on-merge, supersedes 0006), 0022 (full-vintage and release-calendar output) |
  | `rtrimble13/fu` | [`ROADMAP.md`](https://github.com/rtrimble13/fu/blob/main/ROADMAP.md) | `docs/adr/` 0011 (indicator diagnostics), 0012 (the regime model) |
  | `rtrimble13/alpha-tango` | [`docs/roadmap.md`](https://github.com/rtrimble13/alpha-tango/blob/main/docs/roadmap.md) | `docs/adr/0003` (the macro-research domain) |
  | `rtrimble13/portable` | [`docs/roadmap.md`](https://github.com/rtrimble13/portable/blob/main/docs/roadmap.md) | `docs/adr/0062` (indicators are read through `duk`) |
  | `rtrimble13/dorq` | none: no dorq change in this operation | — |
  | `rtrimble13/fit`, `rtrimble13/arima-garch` | the roadmap notes in [Appendix B](#appendix-b-roadmap-notes-for-fit-and-arima-garch), applied after Gate B (rtrimble13/fit#10, rtrimble13/arima-garch#160) | — |

- Companions:
  - The inputs: the [current-state survey](indicators-current-state.md) and the
    [decision brief](indicators-decision-brief.md).
  - Planning: the [test strategy](indicators-test-strategy.md) and the
    [sizing report](indicators-sizing.md).
  - The [inventory](../indicators/inventory.toml) and its
    [catalogue](../indicators/catalogue.md).
- Two ADR series share the number 0032: fafnir's ADR 0032 is on vintages, and
  portable's ADR 0032 is on fafnir through `duk`. Documents in other repositories write
  "fafnir's ADR 0032".

## Contents

- [Mission](#mission)
- [What was decided](#what-was-decided)
- [Milestones](#milestones)
- [Dependencies](#dependencies)
- [Gates](#gates)
- [Operator actions](#operator-actions)
- [Decided at Gate B](#decided-at-gate-b)
- [Known limitations](#known-limitations)
- [Requirements traceability](#requirements-traceability)
- [Definition of done](#definition-of-done)
- [Decision log](#decision-log)
- [Appendix A: labels](#appendix-a-labels)
- [Appendix B: roadmap notes for fit and arima-garch](#appendix-b-roadmap-notes-for-fit-and-arima-garch)

## Mission

Store U.S. leading, coincident and lagging economic indicators in fafnir with every
revision, and read them as they were known on any date. Build the tooling to load,
check, serve, diagnose and operate them, for four uses: economic analysis, factor
modelling, capital market assumptions and portfolio optimization.

At the end:

- fafnir holds the 26 core series, 2 recession labels and 3 inputs, with every ALFRED
  vintage. A registry lets series be added, retired and reclassified at any time with
  no schema change.
- Three panels, three composites and a business-cycle regime probability are read as
  of any date or as latest. The reads go through `duk macro`, the HTTP API and MCP, each
  with a lineage block.
- dismal serves FRED's full vintage history and release calendar under a versioned
  contract, and releases on merge.
- fu has time-series and macro diagnostics, and a regime model estimated nightly and
  stored in fafnir.
- alpha-tango has a macro-research domain with three skills. fafnir has a
  `fafnir-indicators` operations skill.
- portable records, in ADR 0062, how it will read indicators. fit and arima-garch have
  roadmap notes, if the owner approves them.

**Out of scope** (EI-R15):

- paid data;
- forecasting models, nowcasts included;
- any change to dorq, to the dorq validation plan, or to the factor platform's plans
  and ADRs;
- the legacy `duk`, `fred`, `bls` and `bea` repositories;
- any change to the Treasury and risk-free reads.

## What was decided

The owner's Gate A answers, in summary. They are dated in the
[decision log](#decision-log) and recorded as ADRs in the repository each binds.

| Question | Decision | ADR |
|---|---|---|
| Capabilities (Q1) | The four uses, plus real-time versus revised research, macro betas, a real-time recession reading with a skill, and regime-conditional premia | fu 0011; alpha-tango 0003 |
| Inventory (Q2) | 26 core series (4 derived by fafnir; BAA10Y dropped 2026-12-09), 2 labels, 3 inputs; 12 extended later; no paid data | fafnir 0034; the [inventory](../indicators/inventory.toml) |
| Loading (Q3) | ADR 0027's path generalised: dismal's full-vintage mode, a landing table, append-only realtime periods, a restartable backfill, a nightly upkeep step, production loads by the operator | fafnir 0035; dismal 0022 |
| Diagnostics and dorq (Q4) | fafnir's SQL checks own the gate; dorq runs in shadow with no change; fu gains a generic time-series layer and a macro layer | fafnir 0035; fu 0011 |
| Space (Q5) | No volume grows; the pilot measures | [sizing report](indicators-sizing.md) |
| Registry (Q6) | A new registry beside `core.economic_series`; desired state in a reviewed file, applied by `sync` (operator); append-only audit; purge operator-only | fafnir 0031 |
| Classification (Q7) | Canonical and empirical records; one panel at a time, plus `none` and `label`; effective-dated; NBER monthly dates | fafnir 0031 |
| Vintages (Q8) | ALFRED realtime periods; a flagged lag rule before coverage, excluded by default; date plus release time; next session by default | fafnir 0032 |
| Panels (Q9) | Long storage; native, session and month-end grids with age; transforms within one vintage; **three CB-style composites in v1**, with vintages | fafnir 0033 |
| Sources (Q10) | FRED first; BLS and BEA only where FRED lacks a series, and as a DQ cross-check; a licence class; US only | fafnir 0034 |
| `duk` (Q11) | `duk macro series\|panel\|obs\|vintages\|calendar`; vendor modes store nothing; bulk reads require `as_of` or `latest` | fafnir 0033 |
| fu (Q12) | Diagnostics now; a macro style factor optional later; no time-series model family | fu 0011 |
| Regime (Q12) | **A Markov-switching model on the composites, estimated in fu, stored in fafnir nightly**; filtered probabilities only; never a forecast | fu 0012; fafnir 0036 |
| portable (Q12) | ADR 0062 and a roadmap entry; no code | portable 0062 |
| alpha-tango (Q12) | `economic-dashboard`, `recession-indicators`, `business-cycle-regime` | alpha-tango 0003 |
| fit, arima-garch (Q12) | In scope only as appropriate. A change needs a compelling reason. Their design obligations are met by fafnir's panels; roadmap notes applied after Gate B | [Appendix B](#appendix-b-roadmap-notes-for-fit-and-arima-garch) |
| Operations (Q13) | Nightly after rates; alerting through the nightly report and DQ; a `fafnir-indicators` skill; operator actions agreed; **dismal adopts release-on-merge** | fafnir 0035; dismal 0021 |

## Milestones

| ID | Milestone | Repository | Depends on | R-IDs |
|---|---|---|---|---|
| [EI-P1](https://github.com/rtrimble13/fafnir/milestone/18) | Operator readiness: `BLS_API_KEY` and `BEA_API_KEY` in `/etc/fafnir/fafnir.env`; outbound access to `api.bls.gov` and `apps.bea.gov`; the pinned dismal release installed; free disk and memory measured | operator | EI-1's release (for the pin) | EI-R14 |
| [EI-1](https://github.com/rtrimble13/dismal/milestone/1) | dismal: release-on-merge; the full-vintage FRED mode and release-calendar outputs under a versioned JSON contract with raw text values; contract tests on synthetic fixtures; BLS and BEA paths for series FRED lacks; its first release | dismal | — | EI-R2, EI-R4, EI-R5, EI-R10, EI-R11 |
| [EI-2](https://github.com/rtrimble13/fafnir/milestone/19) | Registry, lifecycle, classification, audit, vintage, landing and release-calendar tables (one migration); the inventory file and `fafnir indicators sync\|add\|retire\|reclassify\|status`; the catalogue generator and its CI drift check; a Treasury regression test | fafnir | — (EI-1's contract for the landing shape) | EI-R1, EI-R2, EI-R4, EI-R7, EI-R8 |
| [EI-3](https://github.com/rtrimble13/fafnir/milestone/20) | The registry-driven loader `fafnir ingest indicators`; landing; restartable backfill; lag rules and bounds set from the data | fafnir | EI-1, EI-2 | EI-R2, EI-R3, EI-R4, EI-R9 |
| [EI-4](https://github.com/rtrimble13/fafnir/milestone/21) | Mart: as-of and latest reads; native, session and month-end grids with age; transforms within one vintage; derived spreads and ratios; state views; lineage blocks; fafnir's leakage test | fafnir | EI-2 (EI-3 for real data) | EI-R1, EI-R3, EI-R4 |
| [EI-5](https://github.com/rtrimble13/fafnir/milestone/22) | Indicator DQ checks; dorq shadow profiles; the nightly report section | fafnir | EI-3 | EI-R10, EI-R13 |
| [EI-6](https://github.com/rtrimble13/fafnir/milestone/23) | `duk macro` (warehouse and vendor modes), the HTTP API reads, the MCP `read` and `ops` tools | fafnir | EI-4 | EI-R5 |
| [EI-7](https://github.com/rtrimble13/fu/milestone/1) | fu: a generic time-series diagnostics layer and `fu.diagnostics.macro`; the leakage test extended; on demand through `fu macro series\|betas\|predict\|premia`; the owner reviews the first results | fu | EI-6 (fixtures before) | EI-R6, EI-R10 |
| [EI-8](https://github.com/rtrimble13/fafnir/milestone/24) | Backfill: the pilot of six series, the pilot review, the full core load with the owner's confirmation | fafnir, operator | EI-3, EI-4, EI-5, EI-P1 | EI-R2, EI-R14 |
| [EI-9](https://github.com/rtrimble13/fafnir/milestone/25) | Automation: the nightly step, the report section, the `fafnir-indicators` skill, runbooks | fafnir | EI-8 | EI-R9, EI-R12 |
| [EI-13](https://github.com/rtrimble13/fafnir/milestone/26) | Composites: leading, coincident and lagging, CB-style, per as-of date, stored with vintages | fafnir | EI-8 (the pilot for method checks) | EI-R1, EI-R3, EI-R4 |
| EI-14 ([fu](https://github.com/rtrimble13/fu/milestone/2), [fafnir](https://github.com/rtrimble13/fafnir/milestone/27)) | The regime model: fu's model kind and nightly run; fafnir's contract, loader, tables, DQ and reads; the owner reviews before the first version is published | fu, fafnir, operator | EI-13, EI-7 | EI-R1, EI-R3, EI-R6, EI-R15 |
| [EI-10](https://github.com/rtrimble13/alpha-tango/milestone/1) | alpha-tango's macro-research domain: ADR 0003; `economic-dashboard` and `recession-indicators` after EI-6 and EI-13; `business-cycle-regime` after EI-14 | alpha-tango | EI-6, EI-13, EI-14 | EI-R12 |
| EI-11 | Consumers: portable ADR 0062 and a roadmap entry; the fit and arima-garch notes (applied only if approved) | portable, fit, arima-garch | Gate B | EI-R11 |
| [EI-12](https://github.com/rtrimble13/fafnir/milestone/28) | Documentation complete, traceability evidence, Phase 3 validation, handover | all | all | EI-R8, EI-R11 |

**Later, named but not scheduled:**

- **EI-L1** ([fu milestone](https://github.com/rtrimble13/fu/milestone/3)): an optional macro style factor through fu's add-factor workflow. It is taken
  only if EI-7 shows added explanatory power. It would be a new model version, and only
  the owner publishes one.
- **EI-L2**: the Philadelphia Fed's Real-Time Data Set for history before ALFRED's
  coverage (`vintage_source` `rtdsm`).
- **EI-L3**: the 12 extended series, through the add-series workflow.
- Also later: an equity index proxy from fafnir's prices (the composite's missing S&P 500
  member, with its own ADR); same-session availability for pre-open releases; release-aware
  morning loads.

The milestone numbers follow the order of the brief, not the order of work: EI-13 and
EI-14 come after EI-8 in the build.

## Dependencies

```
EI-1 (dismal) ──► release ──► EI-P1 (pin, keys, hosts) ──────────────┐
EI-2 ──► EI-3 ──► EI-4 ──► EI-5 ──────────────────────────────────────┤
                    │                                                 ▼
                    └──► EI-6 ──► EI-7 (fu) ──┐                     EI-8: pilot ─► review ─► full load
                           │                  │                       │
                           │                  │                       ▼
                           │                  │                     EI-9 (nightly, skill)
                           │                  │                       │
                           │                  ▼                       ▼
                           │                 EI-14 (fu + fafnir) ◄── EI-13 (composites)
                           │                  │                       │
                           ▼                  ▼                       ▼
                       EI-10: dashboard, recession ─────► business-cycle-regime
EI-11 (portable ADR, notes): at Gate B, no build dependency
EI-12: after all
```

- **In parallel from the start:** EI-1 and EI-2.
- **On fixtures before real data:** EI-4, EI-6 and EI-7 can begin against synthetic
  vintages.
- **The longest path:** EI-2 → EI-3 → EI-8 (pilot, review, load) → EI-13 → EI-14 →
  `business-cycle-regime`. The pilot review and the regime model's first-version review
  are the owner's, so they set the pace.

## Gates

Work stops at each gate until the owner approves.

| Gate | Before | What is reviewed |
|---|---|---|
| **Gate B: planning approval** | any milestone, issue, label or build work; ADRs to Accepted; planning PRs merged | this document, every repository's roadmap and ADRs, the inventory and catalogue, the test strategy, the sizing report, the draft issues, the [open items](#decided-at-gate-b) (passed 2026-12-06) |
| Pilot review | the full core load | the six pilot series: vintage counts against ALFRED, the lag rules and bounds set, DQ results, dorq shadow results, measured rows, size and time against the [sizing report](indicators-sizing.md), and a sample of as-of reads checked by hand against ALFRED |
| Production load | the full core backfill in production | the owner's explicit confirmation, after a logical dump |
| Destructive SQL | any `DROP`, `TRUNCATE`, unscoped `DELETE` or `UPDATE`, and any purge, at any time | the owner's explicit confirmation |
| Licence reading (**done 2026-12-09**, ADR 0034's amendment) | loading `UMCSENT` and the regional Fed series; `BAA10Y` dropped | the owner's reading of each series' terms, recorded in the inventory (ADR 0034) |
| Regime model review | publishing the first regime model version | its evaluation against NBER dates (filtered and smoothed paths, each labelled), parameter stability across the expanding window, and convergence across the backfill (fu ADR 0012) |
| Phase 3 sign-off | handover | the traceability evidence, the leakage tests, a backfill reproduced from landing, real-time versus revised results on the core panel |

## Operator actions

| Action | Needed by |
|---|---|
| Install and pin the first dismal release that has the full-vintage mode | EI-3 on the host, EI-8 |
| `BLS_API_KEY`, `BEA_API_KEY` in `/etc/fafnir/fafnir.env`; outbound `api.bls.gov`, `apps.bea.gov` | before any agency read (the DQ cross-check; extended series) |
| Measure free space and memory on the host (`df -h`, `free -h`) | the pilot review |
| Apply the EI-2 migration in production; upgrade the host after each release | EI-2 on |
| `fafnir indicators sync` in production after each reviewed inventory change | EI-3 on |
| Run the pilot and the full backfill, after a logical dump | EI-8 |
| Read and record the licence terms of `UMCSENT`, `BAA10Y` and the regional Fed series (done 2026-12-09; BAA10Y dropped from the core tier the same day) | EI-8 |
| Install fu's regime model on the host and enable its nightly step | EI-14 |
| Publish the first regime model version (after review) | EI-14 |

## Decided at Gate B

The owner approved the planning set on 2026-12-06 with these words: "Drop the probit;
approve the rest of Gate B." The six open items were settled as follows.

1. **The recession probit is dropped.** It gives the probability of a recession within the
   next twelve months, which is a forecast, and EI-R15 stands. No probit is built in any
   repository. `recession-indicators` reports only readings of the present:
   - the real-time Sahm rule, cross-checked against FRED's `SAHMREALTIME`;
   - the term spreads' inversion history as known at T;
   - the composites and the filtered regime probability;
   - the measured lead table, labelled as measured on revised data.
2. **Agent `sync` on the host.** An agent may run `fafnir indicators sync` only with
   the owner's authorisation for that change, as ADR 0031 has it. Otherwise the
   operator runs it.
3. **The label `area:indicators`** was created in fafnir on 2026-12-06.
4. **The fit and arima-garch notes** are applied as documentation only, in
   rtrimble13/fit#10 and rtrimble13/arima-garch#160
   ([Appendix B](#appendix-b-roadmap-notes-for-fit-and-arima-garch)).
5. **statsmodels** is allowed in fu as a test-only dependency, as an independent reference
   for the procedures it covers. The runtime stays on numpy and scipy (fu's ADR 0011).
6. **The composites** keep base year 2016 and a minimum member share of one half
   (`cb_style_v1`).

## Known limitations

These come from the data. They are stated in the catalogue and in every guide that uses
the reads.

- **Real-time history is short for many series.** ALFRED's coverage starts in 2009 to
  2014 for ICSA, CMRMTSPL, W875RX1, the spreads' published versions and others
  (MEASURED). Before that, values are dated by a conservative lag rule and are revised
  values, flagged `lag_rule`. Strict real-time reads exclude them.
- **Recession labels before 2014 are hindsight.** USREC's vintages start in 2014, and
  NBER announces turns months late. Until NBER's announcement table is read in EI-2,
  earlier labels are flagged.
- **Several canonical components have weak or short evidence.** Both new-orders series
  and the inventory-to-sales ratio start in 1992 and have three or fewer turns.
- **No recession probability is forecast.** The probit was dropped at Gate B. A reader who
  wants one must build it outside this operation.
- **The composites are not the Conference Board's indexes.** They have no S&P 500 member,
  public substitutes replace three components, and there is no trend adjustment.
- **Third-party series** are stored for the owner's use only, and FRED truncates some of
  them (ICE three years, S&P ten years).
- **Release times** are the registry's usual time, not observed per release. The
  next-session rule makes this immaterial until a same-session option exists.
- **The regime model's genuine real-time record is short.** The coincident members
  have ALFRED vintages only from 2010 to 2013. The only NBER recession since then is
  2020's, so earlier recessions are evaluated in pseudo real time, from revised data
  dated by rule. fu's evaluation reports the two separately.
- **The regime probability is a model's filtered estimate.** Its parameters change as
  the window grows. It is not NBER's dating and not a forecast.

## Requirements traceability

The evidence column is filled in as milestones close; EI-12 completed it on 2026-12-16
for everything built (#351). Pull requests and issues are fafnir's unless a repository
is named. **Open** names what a row still waits for. The host evidence is in
[the Phase 3 validation](../indicators/validation.md).

| ID | Requirement | Delivered by | Evidence |
|---|---|---|---|
| EI-R1 | Separate leading, coincident and lagging panels, point in time, with effective-dated membership | EI-2 (classification), EI-4 (panels), EI-13 (composites), EI-14 (regime) | Classification records, effective-dated and append-only (#379, migration 0057); panel reads by the record in force at T (#387, migration 0058; `test_indicator_reads.py`); the composites `cb_style_v1` (#422, migration 0062); the regime tables and reads (#430, #431). 31 core series registered in production in their panels (#344). **Open:** the regime model's first version (#350) |
| EI-R2 | Every vintage stored and never overwritten; as-known-at-T and latest reads | EI-1 (full-vintage mode), EI-2 (append-only table), EI-3, EI-4, EI-8 | dismal's full-vintage mode (rtrimble13/dismal#6); `core.indicator_vintage` append-only by trigger (#379); the loader and backfill (#386); as-of and latest reads (#387). Production: 1,163,434 vintages loaded with 0 quarantined, a second load adding 0; every fetched series stores exactly ALFRED's vintage dates, USREC and USRECM's extra dates explained as FRED's own (#344) |
| EI-R3 | Minimal look-ahead: availability date and time; panels align on availability; leakage tests | EI-2, EI-4 (fafnir's leakage test), EI-7 (fu's), EI-13, EI-14 | `available_on` and the next-session rule (#379, #386; ADR 0032); fafnir's leakage test, `test_indicator_leakage.py` (#387); the composites' (`test_indicator_composite.py`, #422); the regime loader refuses smoothed and in-sample paths (`test_regime_artifact.py`, #430); fu's leakage test (rtrimble13/fu#15). On the host, 81 of 81 as-of reads match ALFRED's documents by hand (#344) |
| EI-R4 | Lineage: source, release, vintage, ingestion run, landing payload, dismal version, lineage block | EI-2, EI-3, EI-4, EI-6, EI-13, EI-14 | Landed documents with contract, dismal version and sha256 (#379, #386); lineage blocks on every read (#387, #399); a composite's inputs per computation (#422); a regime run's manifest (#425, #430). A backfill reproduced from landing alone: 27 of 27 fetched series (#344; [validation](../indicators/validation.md#1-a-backfill-reproduced-from-landing-alone)) |
| EI-R5 | `duk` connectivity: warehouse (DSN, HTTP API), vendor modes through dismal, MCP | EI-1, EI-6 | `duk macro` with its warehouse and vendor modes (#399, EI-6 #341); the HTTP API reads and the MCP `macro_*` tools (#399, #342); `duk macro regime` and MCP `macro_regime` (#431) |
| EI-R6 | Statistical diagnostics for factor modelling | EI-7; EI-14 (regime-conditional premia) | fu's generic time-series layer and `fu.diagnostics.macro` (rtrimble13/fu#12 to #17), `fu macro premia` included (fu#17). **Open:** the first diagnostics on the warehouse and the owner's review, with the real-time versus revised comparison (rtrimble13/fu#18; [validation](../indicators/validation.md#2-real-time-versus-revised-on-the-core-panel)) |
| EI-R7 | Series lifecycle: add, retire, reclassify at any time, with no schema change, audited | EI-2; exercised on a real series in EI-12 | `fafnir indicators sync\|add\|retire\|reclassify\|status` and the audit log (#379; `test_indicator_registry.py`); 31 adds in production, each with its event, pull request, inventory commit and the owner's authorisation (#343, #344). **Open:** the add, reclassify and retire of one real series ([validation](../indicators/validation.md#3-a-series-added-reclassified-and-retired-end-to-end)) |
| EI-R8 | Complete documentation | EI-2 (catalogue and drift check), every milestone, EI-12 | The catalogue generated from the inventory, its CI drift check in `docs-gate` (#379); every milestone's docs in its pull request under the docs gate; the guide with examples ([indicators.md](../indicators.md)), the data dictionary, the runbooks ([operations.md](../operations.md#the-indicator-registry)), ADRs 0031 to 0036 with their amendments; the handover index ([validation](../indicators/validation.md#handover-where-everything-is)) (#351) |
| EI-R9 | Automation, agent-operable | EI-3, EI-9 | The loader, restartable by series (#386); the nightly step after the rates (#417, 3.37.0); the `fafnir-indicators` skill (#420); `fafnir indicators report` in the morning email (#398); the regime's nightly step (#436). **Open:** three clean nights after the full core load (#345), and the skill's issue (#346) |
| EI-R10 | Thoughtful tests | the [test strategy](indicators-test-strategy.md); EI-1 to EI-7, EI-13, EI-14 | dismal's contract tests on synthetic fixtures (rtrimble13/dismal#9); fafnir's schema, registry, loader, reads, leakage, DQ, serving, composite and regime tests (`test/fafnir/test_indicator*.py`, `test_regime*.py`), run on every pull request; fu's statistics against published values (rtrimble13/fu#12, #13) |
| EI-R11 | Planning artifacts in every affected repository | the planning set (this document and those it links) | the Phase 1 pull requests (fafnir #330 and each repository's, linked [above](#operation-fafnir-economic-indicators--master-roadmap)); the fit and arima-garch notes (rtrimble13/fit#10, rtrimble13/arima-garch#160) |
| EI-R12 | Skills: operations in fafnir, analysis in alpha-tango | EI-9, EI-10 | The `fafnir-indicators` operations skill (#420). alpha-tango's `economic-dashboard` and `recession-indicators`, 0.1.0 each (rtrimble13/alpha-tango#54, #55). **Open:** `business-cycle-regime`, after the regime model's first version (rtrimble13/alpha-tango#13) |
| EI-R13 | DQ: dorq as far as possible without customising it for fafnir | EI-5 (shadow profiles, no dorq change) | The SQL indicator checks and dorq's shadow profiles, with no dorq change (#398, #422, #439); dorq's shadow findings on the core load reported and every one explained (204 findings, #344; 96 at the pilot, #343) |
| EI-R14 | Capacity sized | the [sizing report](indicators-sizing.md); measured at the pilot review | Measured at the pilot and the full core load: 1,231,127 vintage rows in 255 MB against an estimate of 0.3 million and 60 MB, NFCI being 77% of them; the host has room ([sizing report](indicators-sizing.md#measured-the-full-core-load-2026-12-12); #343, #344, #420). Nightly growth is measured over EI-9's three nights (#345) |
| EI-R15 | Scope: no change to dorq validation or the factor platform plans; no paid data; no forecasting models | all; the probit [dropped at Gate B](#decided-at-gate-b) | No dorq change in the operation (dorq's row [above](#operation-fafnir-economic-indicators--master-roadmap)); FRED and public agencies only, each series' licence recorded (ADR 0034 and its amendment of 2026-12-09); the regime model is filtered only and no read projects a probability forward (ADR 0036; `test_regime_manifest_schema.py`, #425). **Open:** the regime model's review before its first version (#350) |

## Definition of done

- Every decision is an Accepted ADR, and every roadmap is current.
- The 26 core series, 2 labels and 3 inputs are loaded in production with every ALFRED
  vintage. The nightly step adds new vintages and passes its DQ checks. dorq's shadow
  results are reported.
- The three panels and three composites read as of any date and as latest, through
  `duk macro`, the API and MCP, with lineage blocks. The leakage tests pass.
- A series has been added, reclassified and retired end to end on a real series through
  the reviewed file and `sync`, with audit rows.
- fu's diagnostics have run on the core panel, and the real-time versus revised
  comparison is reported.
- The regime model's first version is reviewed and published, runs nightly, and is
  served.
- alpha-tango's three skills are released and documented, and an agent has used each on
  real data.
- Documentation is complete: data dictionary, catalogue, guide with examples, runbooks.
- Measured size and time are reported against the sizing report's estimates, and the
  traceability table has evidence in every row.
- The Treasury and risk-free reads are byte-for-byte unchanged, as the regression test
  shows.

## Decision log

| Date | Decision | By | Where recorded |
|---|---|---|---|
| 2026-12-05 | Q1: the four capabilities plus four further analyses | owner | [brief](indicators-decision-brief.md#gate-a-decisions); fu 0011; alpha-tango 0003 |
| 2026-12-05, 2026-12-06 | Q2: no paid data feeds at this time; the lists stand (27 core, 2 labels, 12 extended) | owner | ADR 0034; inventory |
| 2026-12-06 | Q3: ADR 0027's path generalised | owner | ADR 0035; dismal 0022 |
| 2026-12-06 | Q4: SQL checks own the gate; dorq in shadow; no dorq change; fu's two layers | owner | ADR 0035; fu 0011 |
| 2026-12-06 | Q5: no volume grows; the pilot measures | owner | sizing report |
| 2026-12-05 | Q6: registry beside the Treasury tables; reviewed file plus operator sync; audit; purge operator-only | owner | ADR 0031 |
| 2026-12-05 | Q7: canonical and empirical; one panel at a time; effective-dated; NBER monthly | owner | ADR 0031 |
| 2026-12-05 | Q8: ALFRED realtime periods; flagged lag rule; date plus time; next session, with a same-session option later | owner | ADR 0032 |
| 2026-12-05, 2026-12-06 | Q9: as recommended, plus three composites in v1, CB-style, expanding windows, per as-of date | owner | ADR 0033 |
| 2026-12-06 | Q10: FRED first; agencies only where FRED lacks a series; licence class; US only | owner | ADR 0034 |
| 2026-12-06 | Q11: `duk macro` | owner | ADR 0033 |
| 2026-12-06 | Q12 fu: diagnostics now; a macro style factor optional later | owner | fu 0011 |
| 2026-12-06 | Q12 regime: a statistical regime model, in fu, stored in fafnir nightly, filtered only | owner | fu 0012; ADR 0036 |
| 2026-12-06 | Q12 portable: ADR 0062 and a roadmap entry | owner | portable 0062 |
| 2026-12-06 | Q12 alpha-tango: three v1 skills | owner | alpha-tango 0003 |
| 2026-12-06 | Q12 others: fit and arima-garch only as appropriate, with design obligations and roadmap notes; legacy repositories untouched | owner | Appendix B |
| 2026-12-06 | Q13: nightly after rates; `fafnir-indicators` skill; operator actions; dismal adopts release-on-merge | owner | ADR 0035; dismal 0021 |
| 2026-12-06 | Phase 1 proposals: ADR and milestone numbering; the registry tables; `cb_style_v1`; the open items | lead engineer | this planning set |
| 2026-12-06 | **Gate B: the planning set approved; the recession probit dropped (EI-R15 stands)**; agent `sync` only with per-change authorisation; `area:indicators` created; fit and arima-garch notes applied; statsmodels test-only in fu; composite base year 2016 and half-member rule | owner | [Decided at Gate B](#decided-at-gate-b); ADRs accepted in every repository |
| 2026-12-09 | Licence reading: FRED data stored for the owner's own use; UMCSENT loaded `third_party`; the Reserve Banks' series `third_party`; **BAA10Y dropped from the core tier** on Moody's terms (NFCI stays the credit signal), so the core is 26 panel series and 27 fetched | owner | ADR 0034, amendment of 2026-12-09; inventory |

## Appendix A: labels

The existing labels cover nearly everything: `area:*`, `type:*`, `owner:operator`,
`owner:claude-code`, `size:*`, `vendor:fred`, `critical-path`, `optional`,
`no-docs-needed`. Gate B approved one new label, **`area:indicators`**, created on
2026-12-06. Other repositories use their own labels: dismal and fu have
none to speak of, alpha-tango uses `skill-proposal`, and portable uses `area:*`. Their
draft issues name them.

## Appendix B: roadmap notes for fit and arima-garch

The owner brought fit and arima-garch into scope "only as appropriate", and any change
to them needs a compelling reason. Nothing in this operation requires a change to
either. Their design obligations are met on fafnir's side, in the panel reads
([ADR 0033 §6](../adr/0033-indicator-panels-transforms-and-composites.md)). The notes
below were approved at Gate B and applied as documentation-only changes:

- fit: `docs/ROADMAP.md`, under M3, in rtrimble13/fit#10.
- arima-garch: `docs/cli.md`, beside its planned exogenous-variable support, in
  rtrimble13/arima-garch#160. arima-garch has no roadmap file, and that list is where its
  future work is recorded.

The text as proposed:

**fit** (`rtrimble13/fit`, roadmap note):

> *Economic indicators in fafnir (Operation Fafnir: Economic Indicators).* fafnir
> proposes to store U.S. macro series with every vintage, read as of a date through
> `duk macro`. If fit later prices inflation-linked bonds, the index ratio needs
> non-seasonally-adjusted CPI-U (`CPIAUCNS`) as published, with its release dates. That
> series is not in fafnir's core inventory. It would be added through fafnir's
> add-series workflow when fit needs it. No change to fit is planned.

**arima-garch** (`rtrimble13/arima-garch`, roadmap note):

> *Exogenous regressors from fafnir (Operation Fafnir: Economic Indicators).*
> Exogenous variables are on this repository's own future list (`docs/cli.md`).
> When they are built, fafnir's `duk macro panel … --for-series DATES.csv --lag 1
> --format csv` writes indicators lagged to t−1 on the series' own dates, as known
> on each date, as plain CSV. The intent is that arima-garch reads that file and
> needs no knowledge of fafnir. No change to arima-garch is planned. Forecasting
> with these regressors is this repository's work, not fafnir's.
