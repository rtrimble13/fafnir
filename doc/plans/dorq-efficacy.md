# Plan: dorq efficacy

- Status (2026-12-31): **in progress** (approved 2026-11-23). Phase 1 was closed by
  the owner on 2026-12-16. Phase 2's items are built (fafnir DE-24 to DE-26; dorq
  through 0.24.0, whose DQ403 rework for thin names is rtrimble13/dorq#78), and its
  measurement is under way: `2026-12-17-bars` on dorq 0.23.1, then `2026-12-30-bars`
  and `2026-12-30-st` on 0.24.0, a new pool. One more bars cycle on 0.24.0 is due, on
  the next ordinary night.
  Phase 3's items (DE-31 to DE-35) are released in dorq 0.25.0 to 0.29.0, and fafnir
  passes `leverage` for DE-32; the host keeps dorq 0.24.0 until this pool is measured.
  The log is under [Status](#status).
  Tracking: [#267](https://github.com/rtrimble13/fafnir/issues/267).
- dorq's side of the plan, with the code-level findings, is in the dorq repository at
  `doc/plans/dorq-efficacy-plan.md` (tracked in
  [rtrimble13/dorq#40](https://github.com/rtrimble13/dorq/issues/40)). This file is fafnir's side: the success bar, the
  decisions, the integration and measurement work, and the gate.
- It comes from a review of dorq v0.14.0 (commit e013694) against fafnir v3.2.0 and
  the shadow nights 2026-11-06 to 11-20.

## Goal

dorq replaces fafnir's SQL data-quality checks in a domain (bars, statements) only
when it is **significantly better in both precision and recall**. The measure is an
audit that neither engine selected.

**dorq stays a general-purpose data-quality tool.** Nothing in it is customised for
fafnir. Anything that is fafnir's lives here, in fafnir's code, or in `/etc/fafnir`
(configuration, profiles, priors files). An agent working on a dorq item builds the
general capability; an agent working on a fafnir item uses it.

## Success bar (decided 2026-11-23)

Per domain, on the audit sample (DE-03, DE-04):

| Measure | Bar |
|---|---|
| Precision at warn and above | ≥ 0.85 (the plan's §8) |
| Precision at error | ≥ 0.95 |
| Recall on confirmed errors among flagged bars (decision 11) | ≥ SQL's, one-sided 95% paired test, on at least about 100 confirmed errors |
| Queue volume, as written, new per night and standing | ≤ 30% of SQL's, both after the queue's guards and withholding |
| Calibration (expected calibration error of `p_error`) | ≤ 0.05 |

Every measure is taken on **the night's scope** (decision 9): the bars a nightly dorq
run judges, not the old history only the SQL checks rescan.

The recall line's ~100 confirmed errors may be pooled over consecutive cycles of one
domain and one dorq version (DE-06, `dq compare --audit ... --pool`; doc/dorq.md,
"The audit"). Only that line is pooled: every other measure, and each cycle's
usability, stays per cycle.

Until a domain meets the bar on two consecutive audit cycles, dorq stays in shadow
there. **The statements cutover (#221, PR #241) waits for the gate (#276).**

## Decisions (operator, 2026-11-23)

1. **The bar.** As above.
2. **A vendor value that faithfully reproduces the filing is not a data error**, even
   when it breaks an accounting identity or a tie. This matches the by-rule accepts of
   10-30 and 11-11. dorq's identity and tie checks report at warn only with positive
   evidence of a stored value that differs from its source (dorq DE-11).
3. **Isolated missed sessions on ultra-thin series** (a vendor skipping a day on which
   an ETF traded 9 shares) need not be caught by dorq alone. The same miss across many
   series of one feed must be caught (dorq DE-21). A second-source check (DQ8xx) is
   deferred.
4. **A newest-bar verdict may wait 1 to 3 nights at info.** The exception is evidence
   that does not depend on the bars after (dorq DE-13). fafnir re-judges the last 5
   sessions each night (`SINCE_OVERLAP_SESSIONS`).
5. **dorq's input may grow, and its record keys may change.** The new inputs:
   - per-bar `source` and load date;
   - `--meta` group keys, `peer_group` and `leverage`.

   Each change ships behind a minor version, with fafnir's change in lockstep.
6. **Claude verifies every label; there is no human spot check.** The safeguards are
   in DE-03:
   - every label cites its outside source and the value read;
   - no label is judged from either engine's output;
   - a blind second verification by an independent agent on a random 10% of each
     cycle, with the cycle re-verified when agreement falls below 90%;
   - no personal data in any outside request.
7. **Access to `rtrimble13/dorq`.** The fine-grained token was extended to the dorq
   repository (contents, issues, pull requests) on 2026-11-23.
8. **Order.** Measurement, then precision, then recall, then depth. Re-measure on the
   audit after each phase.

## Decisions (operator, 2026-12-02)

Taken on the first two Phase 1 bars cycles (`2026-11-30-bars`, `2026-12-01-bars`).
Scored on every judged unit, dorq trailed SQL on recall. Split by where the units sit,
dorq led on the night's own bars: weighted precision 0.41 against 0.21, and 12
weighted errors found against 8. It lost on old history, which the SQL checks rescan
every night and a nightly dorq run reads only for the securities its backfill pass
takes. Strict precision also scored DQ304 0 of 7 on 2026-12-01 where 5 of the 7 were
real errors, because verifiers named a stopped feed `missing_bar` on one night and
`stale_feed` on the other.

9. **The gate judges the night's scope.** Precision, recall and calibration are on
   the units a nightly dorq run is built to judge: the run's window (from its `since`,
   less the 3-day slack, or a condition reaching into it), and the whole history of
   the securities its backfill pass took; everything when the run was `--full`, and
   on statements. Units outside it stay drawn, verified and labelled, and are
   reported beside the verdict for information. Finding defects in old history is a
   separate job with its own owner and measure (a periodic `dq run --engine dorq
   --full`, or an SQL history sweep), not the nightly engine's cutover test.
10. **How a cycle is run** is [audit/coordinator.md](../audit/coordinator.md),
    which every audit session follows. Among its rules:
    - draw from an *ordinary* night, not the night after a repair day;
    - a ruling the coordinator makes where the brief reads two ways follows the
      brief's wording, prefers `unverifiable` where the evidence is one-sided, is
      applied to every unit by a fresh agent (never by editing a verdict), and goes
      into the brief by a pull request before the next cycle;
    - the six rules from `2026-12-01-bars` are in [verifier-bars.md](../audit/verifier-bars.md);
    - DQ304 names a missing bar as well as a stale feed (`BAR_FAULTS`), and the gate
      reads a bars fault's codes from its kind as the table stands, for every cycle.

    dorq's own share of the gap is DE-17 (dorq#66): `p_error` is overconfident
    (ECE 0.52-0.57) and five codes were mostly wrong on the judged units.

## Decisions (operator, 2026-12-11)

Taken after seven Phase 1 bars cycles (`2026-11-30-bars` to `2026-12-10-bars`, with
`2026-12-02-bars` withdrawn). Pooled, the recall line held 79 confirmed errors. Twelve
of them were among the bars neither engine reported, each drawn at random with a
weight near 1,400. That was 98% of the line's weight, so n_eff stayed near 3 and the
interval near ±0.45 however many cycles were added.

11. **The recall line is on the flagged bars.** A confirmed error among the units
    drawn only from the unflagged strata (`none:random`, `none:near`) was missed by
    both engines by construction, so it cannot tell them apart.
    - The gate's recall line, its paired test and its error count are on the units
      at least one engine reported (`dq compare`, 3.34.0). On the seven cycles that
      gives 67 errors, n_eff 44.7, dorq 0.684 against SQL 0.545, a difference of
      +0.140 with a lower bound of −0.048: not met, but now narrowing with each
      cycle.
    - The blind spot, errors neither engine reports, is printed every cycle as a
      rate with its interval and the bars a night it stands for. It is a recall
      target for Phase 2, chiefly the thin-ETF sessions missing when the shadow runs
      (#285), never a test between the engines.
    - Phase 1 closes when the pooled line is decided (lower bound above 0, or upper
      bound below 0), with one dorq version, ordinary nights and second agreement
      of 90% or more. The ~100-error floor stays on the cutover gate.
    - Considered and not taken: keeping the single weighted line, which cannot
      narrow; and drawing more unflagged bars, which adds only more ties.

## What the review found

### Measured, 2026-11-23

| | dorq | SQL |
|---|---|---|
| Bars, precision on verified labels (5 nights, 106 of 225 judged) | warn+ 0.67, error 0.98. DQ301 1.00 and DQ304 0.98; every judged DQ201, DQ203, DQ107 and DQ705 false | n/a |
| Bars, recall on confirmed errors | 8/37 (11-13); 0/9 (11-19, 11-20) | 37/37; 6-7/9 |
| Bars, new flags against SQL | −70% (11-20) | |
| Statements, standing warn+ | 225,995 (104,365 as written) | 213 (after ~164k accepts) |
| Statements, EDGAR-verified precision (~200 conditions) | ~0.40 (DQ941 0.00, DQ904 0.21) | n/a |
| Statements, recall on confirmed errors excluding ytd | 83/95, partly sampled from dorq's reports | 31/95 |
| Statements, ytd labels | 17/821 | 821/821, by construction |

**Too small and too circular to decide anything.** The judged sets are tiny: last
night 0 of 91 bar reports could be judged. Most labels derive from SQL dispositions,
which makes SQL's recall circular. And 35% of dorq's bar warn+ (DQ403, DQ705, DQ107)
has never been judged at all.

### Why dorq is not yet better: four general mechanisms

Detail and file:line evidence are in the dorq plan.

1. **It reports, at warn, hypotheses the data cannot yet decide.**
   - On the newest bars, a bad print cannot be ruled out until 5 bars later. Example:
     the 13 ProShares ETFs that split ex 11-19 with no split row were reported as bad
     prints, a repair that would delete correct bars.
   - A statement identity break with no evidence either way is an error at p 0.912.
   - Cash ties and period gaps use a fixed p 0.85. These two codes are 61% of the
     statement volume.
2. **Cross-sectional evidence flows one way.**
   - The cohort test sees only near-daily series and only downgrades its members. So
     a vendor's delivery gap across thin ETFs is missed: most of the bar recall gap.
   - Peer splits skip the newest bars.
3. **Persistence is judged too locally.** Statement breaks are judged against ±2
   periods. Price moves share one prior set across leveraged ETFs, micro caps,
   closed-end funds and large caps.
4. **Fixed heuristics that calibration cannot reach:** DQ403, DQ107, DQ705, DQ902,
   DQ904, DQ941. Calibration also ignores `verified`.

### Integration defects on fafnir's side

- **The history pass misses rewritten histories.** `backfill_securities` selects by
  operator overrides, so `vendor correct`, merges and re-pulls are never re-judged. On
  11-20, 351 rewritten securities were not, and dorq missed the seams they left
  (#273).
- **`--meta` carries four fields.** dorq's fund-family evidence (`peer_group`),
  `tick_size` and `--market` are supported but unused (#274).
- **The statements nightly streams ~283k info reports** (`--show-info`, 87k of them
  DQ919) that the queue never keeps (#271).
- **The statements comparison is uneven.** dorq's figure counts before withholding;
  SQL's counts after ~164k accepts (#269).

## The plan

| Phase | Key | Repo | Item | Issue |
|---|---|---|---|---|
| 0 Measurement | DE-01 | dorq | Survey-weighted evaluation and a two-engine comparison (dorq-eval, calibrate) | [dorq#41](https://github.com/rtrimble13/dorq/issues/41) |
| | DE-02 | dorq | Calibration honours `verified`; one map per code | [dorq#42](https://github.com/rtrimble13/dorq/issues/42) |
| | DE-03 | fafnir | An engine-independent audit sample, verified by Claude, with weights | [#268](https://github.com/rtrimble13/fafnir/issues/268) |
| | DE-04 | fafnir | `dq compare --audit`: the gate as decided | [#269](https://github.com/rtrimble13/fafnir/issues/269) |
| | DE-05 | fafnir | Baseline audit before any model change | [#270](https://github.com/rtrimble13/fafnir/issues/270) |
| | DE-06 | fafnir | Pool audit cycles for the recall line (about 100 confirmed errors across nights) | [#295](https://github.com/rtrimble13/fafnir/issues/295) |
| 1 Precision | DE-11 | dorq | A series-level model for identity and tie breaks; "unexplained" is not an error by default | [dorq#43](https://github.com/rtrimble13/dorq/issues/43) |
| | DE-12 | dorq | One condition, one report | [dorq#44](https://github.com/rtrimble13/dorq/issues/44) |
| | DE-13 | dorq | Provisional findings are pending | [dorq#45](https://github.com/rtrimble13/dorq/issues/45) |
| | DE-14 | dorq | The heuristic bar checks (DQ403, DQ107, DQ705) become models or info | [dorq#46](https://github.com/rtrimble13/dorq/issues/46) |
| | DE-15 | fafnir | Statements nightly input | [#271](https://github.com/rtrimble13/fafnir/issues/271) |
| | DE-16 | fafnir | Adopt dorq's per-condition record keys | [#272](https://github.com/rtrimble13/fafnir/issues/272) |
| | DE-17 | dorq | Bars: calibrated `p_error`; the codes the Phase 1 audit found weak (DQ501, DQ401, DQ202, DQ205, DQ703) | [dorq#66](https://github.com/rtrimble13/dorq/issues/66) |
| 2 Recall | DE-21 | dorq | Cross-sectional evidence in both directions, with configurable group keys | [dorq#47](https://github.com/rtrimble13/dorq/issues/47) |
| | DE-22 | dorq | Optional per-bar `source` and load-date columns: seams and load cohorts | [dorq#48](https://github.com/rtrimble13/dorq/issues/48) |
| | DE-23 | dorq | DQ916's recall on quarters stored year to date (17/821) | [dorq#49](https://github.com/rtrimble13/dorq/issues/49) |
| | DE-24 | fafnir | The history pass selects by `loaded_at` | [#273](https://github.com/rtrimble13/fafnir/issues/273) |
| | DE-25 | fafnir | `peer_group`, `tick_size` and `--market` | [#274](https://github.com/rtrimble13/fafnir/issues/274) |
| | DE-26 | fafnir | Per-bar source and `loaded_at` in the export | [#275](https://github.com/rtrimble13/fafnir/issues/275) |
| 3 Depth | DE-31 | dorq | Compare like vintages (DQ932, DQ904, DQ903) | [dorq#50](https://github.com/rtrimble13/dorq/issues/50) |
| | DE-32 | dorq | A class-conditional price model; `leverage` in `--meta` | [dorq#51](https://github.com/rtrimble13/dorq/issues/51) |
| | DE-33 | dorq | Heavier real-change tails in share counts; DQ922 once per period; the DQ931 lag floor | [dorq#52](https://github.com/rtrimble13/dorq/issues/52) |
| | DE-34 | dorq | DQ941 learns the issuer's cadence | [dorq#53](https://github.com/rtrimble13/dorq/issues/53) |
| | DE-35 | dorq | Every constant configurable and calibratable; statement settings per profile | [dorq#54](https://github.com/rtrimble13/dorq/issues/54) |
| Gate | DE-40 | fafnir | Go/no-go per domain | [#276](https://github.com/rtrimble13/fafnir/issues/276) |

"dorq#N" in the issue column is an issue in `rtrimble13/dorq`.

## Status

| Date | Event |
|---|---|
| 2026-11-23 | Review of dorq 0.14.0. Plan approved; fafnir issues #267-#276 opened |
| 2026-11-23 | Token extended to `rtrimble13/dorq`; dorq issues #40-#54 and dorq PR #55 (its plan doc) opened |
| 2026-11-23 | DE-01 (dorq#56) and DE-02 (dorq#57) merged into dorq 0.15.0, untagged; DE-03 and DE-04 merged (#278). DE-05, the baseline, waits for a run on the host |
| 2026-11-24 | DE-13 (dorq#45) implemented on dorq's `claude/wizardly-einstein-pgcegr`, in 0.15.0: a provisional bar finding the bar itself does not settle waits at info (`detail.pending`). The baseline is unaffected: the host runs 0.14.0, and a build of dorq's main reports `0.15.0-dev`. fafnir now states the oldest dorq it runs, `DORQ_MIN_VERSION` 0.13.0 ([releasing.md](../releasing.md#which-dorq)). fafnir needs no change for it: the bars run passes no `--show-info`, so a pending finding is not written until a later night, re-judging the last 5 sessions (`SINCE_OVERLAP_SESSIONS`), settles it (decision 4) |
| 2026-11-25 | DE-11 (dorq#64) released in dorq 0.17.0. DE-12 (dorq#65) merged and released in dorq 0.18.0: one condition, one report, four statement checks re-keyed. DE-16 (#272) implemented on `claude/wizardly-einstein-pgcegr`: fafnir judges those checks' conditions by atoms (`condition_atoms`, each keyed as dorq before 0.18.0 keyed one), so `dq compare --statements` and the audit compare a night on 0.18.0 with one before it like with like (on dorq's synthetic universes, 20-145 spurious new and 35-278 spurious closed conditions by exact keys, none by atoms); an accepted SQL flag carries a folded report only where it covers all of it; the statements ingest withholds a report the queue holds under its earlier keys; `dq recheck` keeps an earlier flag open while its condition is reported under a key the queue lacks, and closes it as re-keyed once the queue has it. fafnir reads both releases, so `DORQ_MIN_VERSION` stays 0.13.0 |
| 2026-11-25 | DE-16 merged (#289), fafnir 3.5.0. DE-15 (#271) implemented on `claude/wizardly-einstein-pgcegr`, the last of Phase 1: the statements nightly runs at warn and above (no `--show-info`: about 283k info reports a night, 87k of them DQ919's, that nothing at warn and above reads), `[dq] dorq_statements_info` or `dq run --statements-info` adding them on demand and `dq recheck` always; its `--actions` are the splits SF1's share counts were stored by, the ledger's current Sharadar ACTIONS file, not `core.corporate_action` and its spin-as-split rows (#283); and `dq export-labels --drop-unverified` keeps the by-rule labels out of a calibration with a dorq before 0.16.0, which does not read `verified`. Phase 1's items are all in: the next step is the Phase 1 audit cycle on the host (decision 4), after DE-05's baseline |
| 2026-11-29 | **DE-05, the baseline** (#270): one cycle per domain on the 2026-11-25 night, the newest run by dorq 0.14.0, by fafnir 3.4.0 (before 3.6.0's statements input and 3.7.0's `stale`/`gap`; the host went from 3.4.0 to 3.8.0 on 11-27). Verified blind by fresh agents on outside sources, with the rules then decided in `doc/audit/` (#296). **Bars** (`2026-11-25-bars`): 206 drawn, 199 judged, 39 confirmed errors (29 missing sessions, mostly thin ETFs), agreement 1.000. dorq: precision 0.050 at warn and above, 0.095 at error; recall 0.076; ECE 0.802; volume 0.192 standing, 1.531 new. SQL: precision 0.097, recall 0.461. Paired difference −0.385 (lower bound −0.578). Verdict: not enough errors yet. **Statements** (`2026-11-25-st`): 191 drawn and judged, 109 confirmed errors, agreement 0.900. dorq: precision 0.270 at warn and above (0.343 before withholding), 0.326 at error; recall 0.044; ECE 0.386; volume 1707 times SQL's standing, 3.3 times new. SQL: precision 0.437, 0.700 at error, recall 0.266. Paired difference −0.222 (lower bound −0.366). Verdict: not met on all six lines. The bars frame of one night holds too few errors for the recall line: DE-06 (#295) pools it over cycles, and the baseline pools only with another 0.14.0 night |
| 2026-11-29 | DE-06 (#295) implemented on `claude/wizardly-einstein-pgcegr`, fafnir 3.9.0: `dq compare --audit ... --pool` judges the recall line on the named cycles' confirmed errors together, each unit keeping its weight; one domain and one dorq version, a window that skips no stored cycle; each night's run records the fafnir that ran it (`params.fafnir_version`), and pooling warns when the nights' differ or one is unknown. The next step is the Phase 1 audit cycle on a night run by dorq 0.18.0 and fafnir 3.8.0 or later (2026-11-27 on), then Phase 2 (decision 8) |
| 2026-12-02 | Phase 1 bars cycles `2026-11-30-bars` (154 drawn, 135 judged, 24 errors) and `2026-12-01-bars` (199 drawn, 146 judged, 26 errors) verified, both with second agreement 1.000. The statements cycle `2026-11-30-st` was posted on #267. Decisions 9 and 10: the gate judges the night's scope, DQ304 names a missing bar, and [audit/coordinator.md](../audit/coordinator.md) is the runbook. Six brief rules came from `2026-12-01-bars`. dorq's calibration and weak codes are DE-17 (dorq#66). The third bars cycle comes from an ordinary night, then `--pool` |
| 2026-12-02 | 3.12.0 deployed. The bars cycles' scoped counts match the prediction in #302. `dq compare --audit` on a statements cycle crashed in 3.12.0 (a local variable shadowed the night's scope); 3.12.1 (#303) fixes it. The DQ304 change re-scores the bars baseline: 19 of its confirmed missing sessions, thin ETFs whose bars came late, were DQ304 reports that 3.11.0 scored as naming the wrong fault. dorq's precision at warn and above on `2026-11-25-bars` is now 0.553 on every unit (0.560 in scope), against 0.050 posted on #270 |
| 2026-12-03 | Third Phase 1 bars cycle `2026-12-02-bars` (157 drawn, 138 judged, 31 confirmed errors, second agreement 1.000; nine brief rules decided, three units re-judged) **withdrawn from the gate**: night 12-02's `fafnir-daily` was OOM-killed inside the Sharadar price load (run 1825; 12-02 bars for 1 of 5,826 ETFs), and the DQ sweep and dorq shadow ran on the partial load. Its 26 stale-feed errors and DQ303's 22 of 22 are that crash, so the night was not ordinary; the labels stay verified, for calibration. Posted on #267, then corrected. [audit/coordinator.md](../audit/coordinator.md) now checks that the night's load finished. The fourth cycle comes from night 12-03; the pool skips 12-02 once `--pool` can leave a withdrawn cycle out |
| 2026-12-04 | Fourth Phase 1 bars cycle `2026-12-03-bars` (151 drawn, 127 judged, 13 confirmed errors, second agreement 1.000; five brief rules decided, nine units re-judged), the first ordinary night on the 8 GB host (fafnir 3.18.0, dorq 0.18.0, no backfill). In scope: dorq precision 0.500 at warn and above (0.583 at error) against SQL's 0.039; standing volume met. Pooled over 11-30, 12-01 and 12-03: 50 confirmed errors, n_eff 2.2, recall not met; unweighted, 19 errors only dorq named against 6 only SQL did. Two random units (weight about 1,390 each) carry the weighted line, both a wrong high or low under a matching close, which neither engine reads: whether such faults count toward the recall target is open |
| 2026-12-05 | Fifth Phase 1 bars cycle `2026-12-04-bars` (178 drawn, 141 judged, 14 confirmed errors, second agreement 1.000; four brief rules decided, four units re-judged), dorq 0.18.0, fafnir 3.22.1. The night followed a repair day: its backfill pass took the 20 securities repaired on 12-04 (the 1997-12-31 seam and MUD), drawn by the operator's choice and named in the note. In scope (130 judged, 10 errors): dorq precision 0.386 at warn and above (0.500 at error) against SQL's 0.391; recall 0.600 against 0.733; standing volume met (0.274), new not (1.300); ECE 0.542. Pooled over 11-30, 12-01, 12-03 and 12-04 (12-02 stepped over, withdrawn): 60 confirmed errors, n_eff 2.2, recall not met (0.015 against 0.013, lower bound -0.542); unweighted, 23 errors only dorq named against 7 only SQL did (exact McNemar p 0.0026). The weighted line is still the two random H/L-only units (RCD 11-30, NSPR 12-03); the question whether such faults count stays open. Posted on #267 |
| 2026-12-09 | Sixth Phase 1 bars cycle `2026-12-08-bars` (128 drawn, below the aim of 150 because dorq wrote 9 standing reports that night; 119 judged, 22 confirmed errors, second agreement 1.000; no unit re-judged, four brief clarifications), dorq 0.18.0, fafnir 3.29.0, no backfill pass. Night 12-07 was skipped: its backfill pass took 60 securities after two repair days. 11 of the errors are HIND sessions of 2017-18 whose underflowed FMP bars were deleted on 12-06, outside the night's scope. In scope (102 judged, 9 errors): dorq precision 0.444 at warn and above (0.571 at error) against SQL's 0.106; recall 0.003 against 0.003; **both volume lines met for the first time** (standing 0.019, new 0.143); ECE 0.484. Pooled over 11-30, 12-01, 12-03, 12-04 and 12-08 (12-02 withdrawn): 69 confirmed errors, n_eff 3.2, recall not met (0.011 against 0.010, lower bound -0.450); unweighted, 25 errors only dorq named against 9 only SQL did (exact McNemar p 0.0045). Posted on #267 |
| 2026-12-10 | Seventh Phase 1 bars cycle `2026-12-09-bars` (142 drawn, 132 judged, 21 confirmed errors, second agreement 1.000; three brief rules decided, two units re-judged), dorq 0.18.0, fafnir 3.32.2, no backfill pass. 15 of the errors are outside the night's scope (13 HIND sessions of 2017-18 deleted on 12-06, JXJT 2025, UOKA 2026-03). In scope (111 judged, 6 errors): dorq precision 0.200 at warn and above (0.333 at error) against SQL's 0.000; recall 0 against 0; both volume lines met (standing 0.010, new 0.000); ECE 0.700. Pooled over 11-30, 12-01, 12-03, 12-04, 12-08 and 12-09 (12-02 withdrawn): 75 confirmed errors, n_eff 5.3, recall not met (lower bound -0.337); unweighted, 25 errors only dorq named against 9 only SQL did (exact McNemar p 0.0045). High/low-only faults decided (option C, #405): `bad_range`, kept out of the recall line. Posted on #267 |
| 2026-12-11 | Eighth Phase 1 bars cycle `2026-12-10-bars` (126 drawn, 122 judged, 21 confirmed errors, second agreement 1.000; no new rule), dorq 0.18.0, fafnir 3.32.2, no backfill pass. Night 12-10's Sharadar fundamentals load failed (run 1992, fixed in #408); a failed fundamentals run does not make a night non-ordinary for a bars draw (operator). 11 errors are outside scope (10 HIND, JXJT 2025). In scope (107 judged, 10 errors): dorq precision 0.600 at warn and above (0.400 at error; DQ304 6 of 8) against SQL's 0.097; recall 0.223 against 0.285; standing volume met (0.020), new not (0.375); ECE 0.276. Pooled over seven cycles: 85 errors, n_eff 5.3, lower bound -0.336; unweighted 29 against 10 (p 0.0017). With 3.33.2 deployed, six high/low-only labels were re-imported as `bad_range` (labels 3905-3910): the recall line holds 79 errors, n_eff 3.3, lower bound -0.445, not met. More cycles add flag-stratum errors without narrowing the interval; a split recall line is proposed on #267, for decision |
| 2026-12-11 | Decision 11 (#267): the recall line is on the flagged bars, and the blind spot (errors among bars neither engine reported) is printed as a rate, out of the line (`dq compare`, 3.34.0). On the seven cycles the pooled line holds 67 errors, n_eff 44.7 (from 3.3), dorq 0.684 against SQL 0.545, lower bound −0.048: not met. Phase 1 closes when the pooled line is decided |
| 2026-12-12 | Ninth Phase 1 bars cycle `2026-12-11-bars` (152 drawn, 149 judged, 38 confirmed errors, second agreement 1.000), dorq 0.18.0, fafnir 3.35.0, backfill pass 1 security; the night's 73,392 historical price revisions (vendor, outside the window) did not make it non-ordinary (as night 12-04). Two rulings into the brief: a search-tool summary is not a source; `date_shift` needs the whole bar to be the neighbour's. 18 errors outside scope (15 HIND, SCON 2006, UOKA 2026-03, RITR 2026-10). In scope (126 judged, 20 errors): dorq precision 0.500 at warn and above and at error (DQ304 6 of 8) against SQL's 0.143; recall on flagged bars 0.525 against 0.250 (lower bound −0.023); standing volume met (0.027), new not (0.350); ECE 0.250. Pooled line over eight cycles: 80 errors, n_eff 55.5, dorq 0.661 against SQL 0.502, difference +0.159, lower bound −0.007: not yet decided |
| 2026-12-16 | Tenth Phase 1 bars cycle `2026-12-15-bars` (163 drawn, 157 judged, 24 confirmed errors, second agreement 1.000; six rulings into the brief, one unit re-judged twice), dorq 0.18.0, fafnir 3.49.0, backfill pass 1 security (a new listing); night 12-14 skipped (backfill of 254 securities after a repair day). 17 errors outside scope (16 SVM sessions of 2015-17, when it traded OTC as SVMLF between two listings; SMUP 2026-01). In scope (135 judged, 7 errors): dorq precision 0.444 at warn and above (0.500 at error) against SQL's 0.000; recall on flagged bars 0.667 against 0.333 (lower bound +0.014); both volume lines met (standing 0.017, new 0.167); ECE 0.418. **Pooled line over nine cycles: 86 errors, n_eff 60.5, dorq 0.662 against SQL 0.492, difference +0.169, lower bound +0.013: met.** Every Phase 1 close condition holds (one dorq version, ordinary nights, second agreement 1.000 on every cycle); closing Phase 1 is recommended on #267, for the owner's decision |
| 2026-12-16 | **Phase 1 closed** by the owner on [#267](https://github.com/rtrimble13/fafnir/issues/267#issuecomment-7782731062). The pool over the nine cycles is dorq 0.18.0's Phase 1 measurement; a new dorq version starts a new pool. Next, in the order of decision 8: DE-17 (dorq#66, the last precision item, built now and deployed on its own so one cycle measures it), then Phase 2, recall: DE-24 (#273), DE-25 (#274), DE-21 (dorq#47), DE-22 (dorq#48) with DE-26 (#275), and DE-23 (dorq#49). The blind spot (rate 0.006 over the nine cycles) and the high/low-only faults (`bad_range`) are Phase 2's recall targets; the cutover gate's ~100-error floor is unchanged |
| 2026-12-16 | Phase 2 started (operator). DE-24 (#273) implemented on `claude/de-24-history-pass`, fafnir 3.51.0: the history pass also takes a security whose bars before the window were written since the previous night (`loaded_at`), corrected or reverted by `vendor correct` (`ops.vendor_correction`), or moved onto it by a merge (which now records itself in `ops.ingestion_run`, endpoint `security-merge-bars`). Over `dorq_backfill_max` it judges the deliberate rewrites first, then the most bars written, and records the rest in `params.backfill.left_out`, where it used to judge none. `params.backfill.reasons` and `deliberate` say why, so the runbook's repair-day test reads `deliberate`: every night now carries the vendor's own revisions (`loaded`) in its pass, and so in its scope |
| 2026-12-16 | DE-25 (#274) implemented on `claude/de-25-dorq-context`, fafnir 3.58.0: the bars run's `--meta` carries `peer_group`, a fund's family derived from the sponsor's brand its name starts with (no vendor field holds it), with at least three members in the security master; and `--market` sends SPY's raw bars (`[dq] dorq_market`). `tick_size` is not passed: fafnir holds none, and dorq infers the same grid. `leverage` waits for dorq DE-32. On a real dorq 0.18.0, five ETFs of one family halving together are one DQ601 family cohort; on the newest bar they wait for dorq DE-21 (DQ601 on provisional moves). The replay of night 2026-11-19 runs on the host |
| 2026-12-16 | DE-26 (#275) implemented on `claude/de-26-bars-provenance`, fafnir 3.61.0: the bars export carries each bar's `source` and `loaded_on` (the UTC date of `loaded_at`) to dorq 0.19.0 and later (dorq DE-22, rtrimble13/dorq#48), and the bars as before to an older one. `dorq_load_cohort` (DQ306) is cross-sectional and one condition a load day. On the test's bars, a history stitched from two writers at ×1.18, dorq 0.19.0-dev reports `history-segment` at the seam, naming both, and nothing without the columns. The replay of 2026-11-21's history pass over the `vendor correct` securities (the 1997-12-31 seams) runs on the host once 0.19.0 is installed |
| 2026-12-18 | Phase 2's first bars cycle, `2026-12-17-bars` (night 12-17, dorq 0.23.1, fafnir 3.68.2; a new pool, decision 11): 171 units, 35 confirmed errors, 13 unverifiable; the second verification agrees 18/18 after a re-verification under ten rulings, now in the bars brief. On the night's scope: dorq strict precision 0.252 at warn and above and 0.182 at error; recall on flagged bars dorq 0.575 against SQL 0.354, lower bound −0.077; DQ403 right on 0 of 14 (strict), the bulk of the precision shortfall; volume standing met (0.083), new not (2.615); blind spot 2 of 83. Verdict: not enough errors (14 of about 100). The pack fetcher (`scripts/audit/fetch_bars.py`) now reads Nasdaq's older dates from its 10-year history. [#267](https://github.com/rtrimble13/fafnir/issues/267#issuecomment-7849455366) |
| 2026-12-30 | Phase 3 built: DE-31, DE-34, DE-33, DE-35 and DE-32 released in dorq 0.25.0 to 0.29.0 (rtrimble13/dorq PRs 82 to 86). fafnir 3.94.0 is their side of it: the bars run's `--meta` carries `leverage`, the multiple a fund's name states (no vendor field holds it; about 1,200 of 14,500 funds), which closes what DE-25 (#274) left for DE-32; `dq export-calibration` writes a refit's input at a size the host can fit, the documented one having read all of `core.daily_price` into memory; and the install steps name 0.29.0. `DORQ_MIN_VERSION` stays at 0.13.0, since fafnir reads nothing new of the output. dorq leaves a label with no `verified` out of a fit, not only one marked `false`, so a repair teaches it only once stated and verified. A new dorq version on the host starts a new audit pool |
| 2026-12-31 | Phase 2's cycles on dorq 0.24.0, night 12-30 (fafnir 3.91.1): **bars** `2026-12-30-bars`, 135 drawn, 129 judged, 15 confirmed errors, second agreement 13/13; **statements** `2026-12-30-st`, 170 judged, 111 confirmed errors, second agreement 14/17, then 17/17 after four rulings (now in the brief) and a re-verification. Every measured line is below its bar: strict precision at warn and above 0.065 (bars) and 0.235 (statements), at error 0.273 and 0.252; ECE 0.859 and 0.629; volume standing 4.2 and 20,534 times SQL's, new 5.1 and 15. Recall on flagged units: bars dorq 0.444 against SQL 0.333 (lower bound −0.266), statements 0.162 against 0.396 (−0.395). Blind spot: bars 4 of 73, statements 30 of 58, 20 of them with a wrong `cash_and_equivalents`. Verdict: not enough errors on either (9 and 81 of about 100). [#267](https://github.com/rtrimble13/fafnir/issues/267#issuecomment-8259027854) |

## For agents working an item

- **Read before starting:** this file, the dorq plan, and the item's issue (its
  acceptance criteria are the definition of done).
- **Bars and statements are separate domains.** Each meets the bar, and cuts over, on
  its own.
- **A dorq item must make sense for any user of dorq.** If it only makes sense for
  fafnir, it is a fafnir item, a configuration, or a profile.
- **Never judge a label from either engine's output.** Labels follow DE-03's protocol,
  and the audit is the only evidence the gate (#276) accepts.
- **Running an audit cycle?** Follow [audit/coordinator.md](../audit/coordinator.md)
  step by step: night choice, the freeze, packs, verifiers, rulings, import, the gate.
- **After each phase,** run an audit cycle and record the result in the status table
  above and on #267.
