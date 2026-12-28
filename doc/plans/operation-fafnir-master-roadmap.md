# Operation Fafnir: master roadmap for the factor expansion

- Status (2026-12-28): **built, and version 4's full history loaded on repaired prices;
  the owner's review of its new diagnostics, production and the nightly are open.** fafnir
  is at 3.86.0 and `fu` at 0.31.0, whose alert limits are set on the full history (fu#77). `us_equity_v1` version 4 was published on
  2026-12-21 after the pilot reviews; the independent audit found nothing critical or
  major (fu#67). Its history is 28
  yearly runs from 1999-01-04 to 2026-12-23. The review on 2026-12-27 found Symantec's
  market cap 54 times too large until 2011 (#515); it was repaired, and the history computed
  again with fu 0.31.0 and loaded, the same day. No version is in production, so
  the nightly step is not installed. The owner's M0b sign-off is not recorded. M12, the
  documentation, was scoped and started on 2026-12-25; what is still to be shown on real
  data is in [the validation page](../factors/validation.md). The factor library
  expansion (FL-0 to FL-5) is approved and starts after M9 and M10 (#483).
- This is the one document that covers the whole project. Each repository has its
  own roadmap with the detail:

  | Repository | Its roadmap | Its ADRs |
  |---|---|---|
  | `rtrimble13/fafnir` (this one) | [factor-platform-roadmap.md](factor-platform-roadmap.md) | [0023](../adr/0023-factor-data-platform.md) to [0029](../adr/0029-factor-pipeline-operations.md) |
  | `rtrimble13/fu` | `ROADMAP.md` | `docs/adr/` 0001 to 0010 (0011 and 0012 are the Economic Indicators') |
  | `rtrimble13/alpha-tango` | `docs/roadmap.md` | `docs/adr/` (its first ADR log) |
  | `rtrimble13/portable` | `docs/roadmap.md` | `docs/adr/0058` |

- Companions here: the [test strategy](factor-platform-test-strategy.md) and the
  [sizing report](factor-platform-sizing.md).
- What follows this project: the [factor library expansion](factor-library-roadmap.md)
  (approved 2026-12-20), which grows `us_equity_v1` beyond its 14 styles in batches
  after M9 and M12. See [After this project](#after-this-project).

## Contents

- [Mission](#mission)
- [What was decided](#what-was-decided)
- [Milestones](#milestones)
- [Dependencies](#dependencies)
- [Gates](#gates)
- [Operator actions](#operator-actions)
- [Known limitations](#known-limitations)
- [Requirements traceability](#requirements-traceability)
- [Definition of done](#definition-of-done)
- [After this project](#after-this-project)

## Mission

Expand fafnir to hold factor data, and build the tools around it, so that the
warehouse supports trading-strategy research, performance attribution and risk
analysis.

At the end:

- `fu`, a new Python package, computes a Barra-style factor model from fafnir's
  data, reproducibly and point in time: exposures, factor returns, specific
  returns, a risk model and factor-mimicking indices.
- fafnir stores those outputs with lineage, loaded by an idempotent, validated
  loader, and serves them through `duk`.
- Diagnostics evaluate how exposures are built and how returns are estimated, and
  run every night.
- Factors can be added, evaluated, promoted and retired through a workflow an
  agent can carry out.
- alpha-tango has six skills for analysing factor data; `fu` and fafnir carry the
  skills for operating the platform.
- Every affected repository has ADRs, a roadmap and complete documentation.

Out of scope: options data (the next expansion), the validation of dorq and any
change to dorq, buying vendor data, and trade execution.

## What was decided

The owner approved these on 2026-12-02. Each is recorded as an ADR in the
repository it binds.

| Question | Decision | ADR |
|---|---|---|
| Model family | Barra-style cross-sectional only; a `model_family` field reserves a later principal-components model | fafnir 0023; fu 0002 |
| `fu`'s home and language | A standalone repository, pure Python. A timing spike put 28 years of compute at about two minutes, so C++ is not needed. Its release automation follows fafnir's and portable's (one version, a bump in the pull request, a release on merge) | fu 0001 |
| Frequency | Daily exposures and daily factor returns; exposures at the close of t−1 explain returns over t | fafnir 0023; fu 0002 |
| Risk model | In v1, in a simple form: specific returns, EWMA factor covariance, EWMA specific risk | fu 0007 |
| Universe | A coverage universe of primary-class securities with statements and a market cap; an estimation universe of liquid US common stock, reviewed monthly; delisting returns imputed from the recorded delisting reason | fu 0003 |
| Risk-free rate | **Treasury rates are added to fafnir**, from FRED through `dismal` | fafnir 0027 |
| Industries | **A point-in-time SIC history from SEC EDGAR is built before any backfill**, mapped to about 30 industries (26 as built) | fafnir 0028; fu 0004 |
| Factor set | A market factor, industries and 14 styles; history from January 1999 | fu 0005 |
| Storage | Small tables in a Postgres `factor` schema; security-level panels in a Parquet store that fafnir owns and serves | fafnir 0024 |
| Data flow | `fu` reads only through new bulk point-in-time `duk` reads; it writes run artifacts; a fafnir loader validates, stages, checks and promotes them | fafnir 0025, 0026; fu 0006 |
| Diagnostics | Inside `fu`, in two layers: a generic regression layer and a factor-specific one | fu 0008 |
| Versioning | Any output-changing change is a new, immutable model version; the latest run is current; the production version and one prior keep security-level data | fafnir 0026; fu 0009 |
| Skills | Six analysis skills in alpha-tango; add-factor and retire-factor in `fu`; daily factor operations in fafnir. Shared attribution and risk arithmetic lives in `fu` | alpha-tango ADRs; fu 0008, 0010; fafnir 0029 |
| portable | No code in this project. Its roadmap records that factor attribution and risk depend on fafnir's factor data | portable 0058 |
| Compute and scheduling | `fu` runs on the warehouse host, rescaled to 4 vCPU / 8 GB, in a systemd unit chained after the nightly load | fafnir 0029 |
| Data quality | Factor checks in fafnir's SQL check framework, with a later item to port them to dorq | fafnir 0029 |

Three of these changed the project as first written: two prerequisite milestones
were added (M0a, M0b); the skills are split across three repositories; and `fu`'s
release automation is not copied from alpha-tango, whose automation releases
skills one at a time and does not fit a Python package.

## Milestones

| ID | Milestone | Repository | Depends on | R-IDs | Status (2026-12-25) |
|---|---|---|---|---|---|
| P1 | Host readiness: rescale to 4 vCPU / 8 GB; restart the HTTP API service; FRED API key; outbound access to `api.stlouisfed.org` and `www.sec.gov`; `dismal` installed; grow the backup volume to about 120 GB within a year | operator | — | R11 | done (backup volume 158 GB, data volume 157 GB; the API service restarted after each release) |
| M0a | Treasury rates in fafnir: tables, `fafnir ingest rates`, `duk yc -S db`, DQ, docs | fafnir | P1 | R1, R6, R10 | built 3.14.0; loaded, nightly |
| M0b | Point-in-time classification history from SEC EDGAR: tables, `fafnir ingest classification`, the SIC-to-industry map, an as-of read, DQ, docs; reviewed before any backfill | fafnir | P1 | R1, R2, R6, R10 | loaded; coverage gate passed 2026-12-16; the pilots have run on it; the sign-off is not recorded |
| M1 | `fu` scaffold: package, CI, release automation, docs skeleton, build and install scripts, agent instructions | fu | — | R5, R13, R14 | built, fu 0.1.0 |
| M2 | Factor schema foundations: the `factor` schema, the Parquet store's layout and register, roles and grants, the manifest schema; development first | fafnir | — | R2, R3, R4, R6, R9 | built 3.13.0 |
| M3 | Bulk point-in-time panel reads in `duk`, each with a lineage block | fafnir | M0a, M0b | R5, R6, R7 | built 3.18.0 |
| M4 | `fu` exposure engine: data layer on `duk`, universe, descriptor framework, v1 descriptors, winsorize, standardize, impute, orthogonalize | fu | M1, M3 | R1, R2, R5, R9 | built, fu 0.2.0; host checks open |
| M4b | The estimation universe's attributes ([ADR 0030](../adr/0030-estimation-universe-attributes-point-in-time.md); fu ADR 0003 amendment): SEC filer status on the date from landed EDGAR forms (`panel_filings`), a nightly snapshot of the exchange, vendor category, fund flags and trading currency, and the measurement for the pilot review | fafnir, fu | M0b, M3, M4 | R1, R2, R6, R7, R11 | built (fafnir 3.20.0, fu 0.4.0) |
| M5 | `fu` estimation engine: constrained weighted least squares, factor and specific returns, regression statistics, pure-factor portfolios, index levels, the EWMA risk model, the run-artifact writer | fu | M4 | R1, R3, R4, R5, R6 | built, fu 0.3.0 (audit fixes 0.7.0); host checks open |
| M6 | Loader and store: `fafnir factor load`, store management, factor DQ checks | fafnir | M2, M5 (the artifact contract) | R2, R3, R4, R6, R11, R12 | built 3.19.0 |
| M7 | The `duk` factor read API and its usage docs | fafnir | M6 | R7, R10 | built 3.21.0 |
| M8 | Diagnostics in two layers and the analysis library (attribution, risk decomposition, candidate evaluation) in `fu`; diagnostic summaries loaded to fafnir | fu, fafnir | M5, M6 | R8 | built (fu 0.5.0; fafnir 3.19.0) |
| M9 | Backfill: a one-year pilot, a review, an independent audit of the estimation code, then the full history from 1999 | all | M0b reviewed, M6, M8 | R2, R3, R4, R6 | in progress (2026-12-28): the pilots reviewed and version 4 published (2026-12-21); the audit closed (fu#67); the full history loaded, 1999 to 2026 (fu#71, #503), its diagnostics reviewed, the price fault they showed repaired (#515) and the history recomputed and loaded again (2026-12-27, fu 0.31.0). Next: the owner's review of the new diagnostics, production |
| M10 | Daily automation (`fafnir-factors` unit), alerting, runbooks; the `fafnir-factors` operations skill in fafnir; the add-factor and retire-factor skills in `fu` | fafnir, fu | M9 | R9, R11, R15 | built (fafnir 3.22.0, fu 0.8.0); not installed |
| M11 | alpha-tango's `factor-analysis` domain: six analysis skills, released through its automation | alpha-tango | M7, M8 | R15 | built and released (alpha-tango, 2026-12-04 and 05: the six skills at 0.1.0, three at 0.2.0); the first run on real data waits for M9 |
| M12 | Documentation complete, the data dictionary gate, the traceability matrix, handover; Phase 4 validation | all | all | R10, R13 | in progress (2026-12-28): the documentation written (#508 to #511; fu#73 to #75, whose measured numbers can now be taken from the repaired history, loaded 2026-12-27); the [checks on real data](../factors/validation.md) and the sign-off are #512 |

portable has no milestone. Its roadmap and ADR 0058 record how it will read factor
data (through `duk`, after M7) when its own attribution and risk work begins.

## Dependencies

```
P1 ──► M0a ──┐
   └─► M0b ──┼──► M3 ──► M4 ──► M5 ──┬──► M8 ──┐
M1 ──────────┼───────────┘           │         │
M2 ──────────┴───────────────────────┴► M6 ──┬─┴──► M9 ──► M10 ──► M12
                                             └► M7 ──────────────► M11 ──► M12
M0b review (owner) ─────────────────────────────────► M9
```

What can run in parallel from the start: P1, M1 and M2. M0a and M0b need only P1's
outbound access. M4 can begin against fixture panels before M3 is finished, but
its exit needs M3's real reads.

The longest path is P1 → M0b → M3 → M4 → M5 → M6 → M9. M0b's fetch from EDGAR is
several nights and its review is the owner's, so it is started first.

## Gates

Work stops at each of these until the owner approves.

| Gate | Before | What is reviewed |
|---|---|---|
| Planning approval | any build work (M1 on) | this roadmap, the per-repository roadmaps, the ADRs, the test strategy, the sizing report |
| M0b review | M9 | classification coverage by year, unmatched and carried-back counts, a sample of changes checked by hand ([roadmap](factor-platform-roadmap.md#m0b--point-in-time-classification-history)) |
| Pilot review | the full backfill | one year of `us_equity_v1`: diagnostics, DQ results, measured size and time against the estimates; and the ESTU attribute measurement (fu's `scripts/measure_estu_attributes.py`, [ADR 0030](../adr/0030-estimation-universe-attributes-point-in-time.md)): the ESTU-dates on which the SEC filer status and the current category disagree, and those on which today's attributes and the snapshot disagree. A material difference stops the backfill for a decision. Also a decision on pre-2004 NASDAQ volume, which double-counts dealer trades (Gao and Ritter 2010) and enters Liquidity unadjusted: whether the full backfill needs a rule first ([factor library roadmap](factor-library-roadmap.md#where-it-sits-among-the-active-projects)) |
| Independent audit | the full backfill | a reviewer who did not write the estimation code checks it against the methodology and the point-in-time standard |
| Production load | loading full history into production | explicit confirmation; also for any DROP, TRUNCATE or unscoped DELETE or UPDATE at any time |
| Phase 4 sign-off | handover | full-history diagnostics; the comparison against Kenneth French's published factors; a run reproduced from its manifest; the traceability matrix |

## Operator actions

Things only the owner can do, with the milestone that needs each. Detail in
[P1](factor-platform-roadmap.md#p1--host-readiness).

| Action | Needed by |
|---|---|
| Rescale the host to 4 vCPU / 8 GB | M9; advisable before M0b's backfill |
| Restart the `fafnir-api` service (it served 3.10.0 while 3.12.1 was installed) | M3, M7 |
| FRED API key; `dismal` on the host; outbound access to `api.stlouisfed.org` | M0a |
| Outbound access to `www.sec.gov`; a contact string for the SEC's required User-Agent | M0b |
| Apply each migration in production; upgrade the host after each release | every fafnir milestone |
| Install `fu` on the host | M9 |
| Set `FAFNIR_FACTOR_STORE` for the `fafnir-api` service ([operations.md](../operations.md#settings)); without it the API refuses stock-level factor reads | H4 of the [validation](../factors/validation.md) |
| Promote `us_equity_v1` to production | M9 |
| Grow the backup volume to about 120 GB | within a year of M9 |

## Known limitations

These come from the data and are stated wherever the model's results are
described.

- **History starts in 1998.** Before the survivorship floor the universe is
  survivors only, so no model history is computed before 1999.
- **Delisting returns are imputed**, by rule from the recorded reason, not
  observed.
- **Market cap** steps at filing dates, has no float adjustment, and for a
  multi-class issuer sits on the primary class.
- **Restatements before 2026** are dated the day fafnir loaded them, so
  fundamentals read as first reported. Some knowledge dates are estimated and are
  flagged.
- **Industries** are the SEC's SIC assignments, which are coarse and sometimes
  odd; a security with no CIK match has no history; a change is dated at the first
  filing that shows it.
- **Spin-off adjustments** depend on rows an operator adds, so a spin-off's
  ex-date return can be wrong until one is.
- **Growth** is imputed and flagged until enough statement history exists, around
  2001 to 2003.
- **Reproducing a past run exactly** needs the inputs as they were. Fundamentals
  are bitemporal; prices are not.

## Requirements traceability

The evidence column is filled in as milestones close; M12 completed it on 2026-12-25 for
everything built (#511). Pull requests and issues are fafnir's unless a repository is
named. **Open** names what a row still waits for; H1 to H6 are the checks of
[the validation page](../factors/validation.md) (#512).

| ID | Requirement | Delivered by | Evidence |
|---|---|---|---|
| R1 | Barra-style cross-sectional model | M4, M5; inputs M0a, M0b | `us_equity_v1`: a market factor, 26 industries and 14 styles, estimated daily by fu (exposures 0.2.0, estimation 0.3.0; fu ADRs 0002 to 0007). Its inputs: Treasury rates (#306), industry history from SEC filings (#310). Four versions published, the fourth on 2026-12-21. An independent audit of the code found nothing critical or major (fu#67). **Open:** the owner's review of the full history (H1) and the comparison with published factors (H2) |
| R2 | Security-level exposures stored: raw, transformed, neutralized, model version, lineage | M2, M4, M6, M9 | The `factor` schema and the Parquet store (#305, migration 0049; #314); the raw, transformed and final values by the model's declared rule (#320, `test_db_factor_api_integration.py`). Loaded for version 4, 1999-01-04 to 2026-12-23, recomputed on repaired prices 2026-12-27 (#515) |
| R3 | Factor returns stored | M2, M5, M6, M9 | `factor.factor_return` with standard errors, and `factor.regression_stat` (#305, #314); loaded for the same sessions, recomputed 2026-12-27 (#515) |
| R4 | Factor-mimicking index levels stored | M2, M5, M6, M9 | `factor.index_level`, one pure-factor index per factor, checked to follow from the returns at load (`factor_index_consistency`, #314) and by `fu index rebuild`; loaded for the same sessions, recomputed 2026-12-27 (#515) |
| R5 | `fu` built | M1, M4, M5, M8 | [rtrimble13/fu](https://github.com/rtrimble13/fu), 0.1.0 to 0.31.0, each version on `main` a release |
| R6 | End-to-end lineage | M2 (run and register), M3 (lineage blocks), M5 (manifest), M6 (loader); checked by the reproduction in Phase 4 | `run_id` on every row; `factor.run` holds the code, the configuration hash and each input's lineage block, and `factor.partition` each file's checksum (#305, #312, #314); reads carry it on (#320, #424). `fu run reproduce` matches on the fixture, in fu's tests. **Open:** a historical run reproduced (H3) |
| R7 | `duk` serves factor data | M3 (inputs), M7 (outputs) | The bulk point-in-time reads (#312, #317, #382); `duk factor` and its library, HTTP API and MCP forms (#320, #329), with a guide whose examples run in CI ([factors.md](../factors.md), #510). **Open:** the API service's setting for the factor store, without which it refuses stock-level reads (#512) |
| R8 | Diagnostics for exposures and returns | M8; nightly in M10 | fu's regression and factor diagnostics (0.5.0; thresholds per style since 0.24.0), stored in `factor.diagnostic` for every run (#314); nine factor DQ checks. **Open:** the owner's review and the alert limits (H1), and the nightly (H6) |
| R9 | Factors added and removed at any time | M2 (registry, no schema change per factor), M4 (descriptor framework), M10 (skills); exercised on a real factor before handover | A factor is a registry row (`fafnir factor registry sync`, #305); the descriptor framework and the lifecycle commands (fu 0.2.0, 0.8.0). Versions 2 to 4 each changed a descriptor or a rule with no migration. **Open:** one real factor added and retired end to end (H5) |
| R10 | Complete documentation, data dictionary | every milestone; M12 | The [guide](../factors.md) (#510), the [data dictionary](../data_dictionary.md#schema-factor) with a CI check against the schema (#509), the [runbooks](../operations.md#the-factor-registry), ADRs 0023 to 0030; fu's README, guides and methodology (fu#73, fu#74, fu#75); the [index of it all](../factors/validation.md#handover-where-everything-is) (#511). **Open:** the methodology's measured dates and its worked example (fu#75) |
| R11 | Automation, agent-operable | M6 (non-interactive commands), M10 | `fafnir factor load` and its siblings, with exit codes and `--json` (#314); the nightly step, its monitoring and alerting (#323); the agent's host commands by level (#485, #486). **Open:** ten unattended sessions (H6) |
| R12 | Thoughtful tests | the [test strategy](factor-platform-test-strategy.md); M4, M5, M6, M7, M11 | The strategy's ten tests run in CI in the repository it names: estimator recovery, invariants, leakage, the frozen golden fixture and reproduction in fu (`tests/test_estimation.py`, `test_golden.py`, `test_run.py`); the loader, the contract, the DQ checks, the reads and the inputs' timing here (`test/fafnir/test_factor_*.py`, `test_rates.py`, `test_classification.py`, `test/duk/test_db_factor_api_integration.py`); each analysis skill's in alpha-tango |
| R13 | Roadmaps and ADRs in every affected repository | the planning set; kept current at each milestone | This document and those it links; fafnir ADRs 0023 to 0030, fu's 0001 to 0010, alpha-tango's 0002, portable's 0058 |
| R14 | `fu` scaffolding | M1 | fu 0.1.0: the package, CI, release automation, and its agent instructions |
| R15 | Skills | M10 (operations: fafnir, `fu`), M11 (analysis: alpha-tango) | The `fafnir-factors` skill (#323); fu's `add-factor` and `retire-factor` (0.8.0); alpha-tango's six `factor-analysis` skills, released 2026-12-04 and 05. **Open:** each used on real data (H4, H5) |
| R16 | Out of scope respected: no options data, no change to dorq | all | Factor checks are in fafnir's SQL framework (ADR 0029); nothing in this project changed dorq, and no options data is held |

## Definition of done

- Every decision is an Accepted ADR, and every roadmap is current.
- The `factor` schema and store are live in production, with the full history of
  `us_equity_v1` from 1999. Nightly runs are automated and pass their DQ checks.
- The `duk` factor API is released and documented with examples.
- Diagnostics run nightly. The owner has reviewed and signed off the full-history
  diagnostics.
- An agent has run the add-factor and retire-factor skills end to end on at least
  one real factor.
- The six alpha-tango skills are released through its automation and documented,
  and an agent has used each on real data. Attribution reconciles: factor and
  specific contributions sum to the total return within tolerance.
- The reproducibility and point-in-time leakage tests pass, and the comparison
  with Kenneth French's factors has been reported.
- Documentation is complete, with a data dictionary that matches the deployed
  schema.
- The traceability table above has evidence in every row.
- Measured disk and memory use are reported against the
  [sizing report](factor-platform-sizing.md)'s estimates.

## After this project

The [factor library expansion](factor-library-roadmap.md), approved by the owner on
2026-12-20 from its [research report](factor-library-research.md), is the next phase of
factor work. It changes none of the milestones above. What it asks of this project:

- **The pilot review** decides on pre-2004 NASDAQ volume (see [Gates](#gates)).
- **R9's real factor** can be the expansion's first candidate, Earnings Quality, so
  that the add-factor run the definition of done asks for also evaluates a factor the
  model may adopt.
- Its batches start after this project: FL-1 once M9's full history is loaded and M10
  runs nightly, and the rest after M12. Its FL-0 (a FINRA short-interest archive)
  can be built at any time, and its host step waits until the host no longer gates
  this project.
