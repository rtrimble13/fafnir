# Fafnir Documentation Index

Fafnir is a research-grade financial market data warehouse on PostgreSQL + Python,
read through the `duk` CLI.

## Start here

- [README](../README.md) — overview, quick start, project layout
- [Architecture](architecture.md) — layers, ERD, role model, key decisions
- [Data Dictionary](data_dictionary.md) — every table/column: grain, source, units,
  adjustment status, cadence

## Operating it

- [Install on a Hetzner Cloud Server](install_hetzner.md) — end-to-end fresh install:
  provision, harden, PostgreSQL 16, fafnir, schedule, backups
- [Initial Setup & Backfill](backfill.md) — stand up the DB and backfill history:
  FMP first, then Sharadar's population, dead issuers and fundamentals; also
  [confirming the price feed](backfill.md#confirming-the-price-feed) and
  [clearing data for a reload](backfill.md#clearing-data-for-a-reload)
- [Ingestion](ingestion.md) — Sharadar's files and nightly, the rules every vendor
  follows (feed assignment, precedence), the adjustment step, watermarks; FMP as the
  secondary vendor (endpoint→table map, the restatement guard)
- [Operations Runbook](operations.md) — setup, daily upkeep, monitoring,
  [working the DQ queue](operations.md#working-the-dq-queue),
  [venue transfers](operations.md#venue-transfers) ([ADR 0014](adr/0014-venue-transfer-is-not-a-delisting.md)),
  reconciliation, recovery, backups
- [dorq](dorq.md) — the Bayesian data-quality engine: install, configure, the
  shadow period, `dq compare`, labels (`dq export-labels`, `dq label`), calibration
  ([ADR 0013](adr/0013-dorq-dq-engine.md)); the audit verifiers' briefs for
  [bars](audit/verifier-bars.md) and [statements](audit/verifier-statements.md)
- [duk CLI](duk.md) — reading the warehouse (`db`, the default) or a vendor's API
  directly (`fmp`, `sharadar`); also
  [from Claude Code on a laptop](duk.md#from-claude-code-on-a-laptop): the socket
  tunnel, the agent role, and the Bash sandbox
  and [without a tunnel](duk.md#without-a-tunnel-the-http-api): the HTTP API and
  its API keys ([ADR 0021](adr/0021-http-api-and-api-keys.md))
- [Operations Agent](agent.md) — running an agent on the host for DQ triage,
  automation diagnosis and data questions: roles, MCP wiring, audit, revocation
- [Nightly Report Email](nightly_report.md) — the agent's morning summary of the
  automations and the DQ queue: schedule, mail transport, what it can and cannot see
- [Standard Reports](reports.md) — Stand-to on the host, Project update and
  Housekeeping in the cloud: one project list
  ([projects.toml](plans/projects.toml)), the `project:*` and `owner:operator`
  label contract, and the collector behind all three
- [Fundamentals](fundamentals.md) — the researcher's guide: SF1's statements on two
  timelines (ADR 0018), point-in-time reads, the look-ahead rules, the factor panel
- [Factor data](factors.md) — the daily equity factor model: exposures, factor returns
  and risk since 1999, what the numbers mean and how to read them, with tested examples;
  and its [validation and handover](factors/validation.md)
- [Releasing and Upgrading](releasing.md) — every version on main is a release:
  `make bump` in the pull request, published on merge
  ([ADR 0022](adr/0022-every-version-on-main-is-a-release.md)); deploying it to the
  host, and which of `--version`, `git describe` and `pip show` answers which
  question

## Growing it

- [Extending](extending.md) — the roadmap; add a source, fundamentals, MCP server
- Plans (proposed, not yet implemented):
  - [`duk ls <company>` company summary](plans/duk-company-summary.md) — per-company
    meta, price/action statistics, fundamentals seam, and open DQ flags
  - [Database-operations agent](plans/db-operations-agent.md) — an on-host Claude
    skill plus MCP server for DQ triage, automation assistance and data
    comprehension; the `fafnir_ops` read tier and the three-tier privilege model
    (**implemented** — see [agent.md](agent.md) and
    [ADR 0010](adr/0010-on-host-operations-agent.md))
  - [fafnir-dba skill enhancements](plans/fafnir-dba-skill-enhancements.md) — what
    the 2026-09-10 DQ session got wrong or had to derive from source, and the skill
    changes that followed: the flag-durability matrix, the environment check, the
    operator-directed bulk mode (**applied**)
  - [fafnir-dba skill enhancements, 2026-09-15](plans/fafnir-dba-skill-enhancements-2026-09-15.md)
    — what the outlier session got wrong or nearly got wrong, and the skill changes
    that followed: the outlier classification order, the plausibility gate, the
    survivorship check before deleting a segment, computed dry-run predictions
    (**applied**)
  - [fafnir-dba skill enhancements, 2026-10-22](plans/fafnir-dba-skill-enhancements-2026-10-22.md)
    — what closing out the Sharadar backfill (#76, #77, #79, #80, #81) taught the
    skill: the order that cleared 33,906 dead-history outliers, §2k's tests with
    thresholds, a scoped "already gone" set by id, and dorq `--full`'s effect on the
    shadow file (**applied**)
  - [Sharadar adoption](plans/sharadar-adoption.md) — the plan, revised 2026-10-18:
    Sharadar (Bundle, max history) became the system of record in one warehouse — it
    fills the history FMP never had and corrects what FMP has wrong — while FMP
    dropped to a lower tier; six phases, the issue dispositions, the decision log and
    a retrospective; tracked in [#41](https://github.com/rtrimble13/fafnir/issues/41)
    (**implemented**)
  - [Sharadar COA assessment](plans/sharadar-coa-assessment.md) — the courses of
    action considered and why COA 2-M was chosen (reference)
  - [Market-data vendor assessment](plans/fafnir-vendor-assessment.md) — the vendor
    comparison the adoption plan cites (reference)
  - [Fundamentals on SF1](plans/fundamentals-sf1.md) — the fundamentals build plan,
    retargeted to Sharadar SF1: knowledge intervals, share terms, the panel (#85; signed
    off 2026-10-25)
  - [Fundamentals build prompt (FMP era)](plans/fundamentals-build-prompt-fmp.md) —
    the original fundamentals build prompt, retargeted to SF1 in SA-0801 (reference)
  - [dorq efficacy](plans/dorq-efficacy.md) — how dorq comes to replace the SQL checks
    only where it is significantly better in precision and recall: the success bar,
    the operator's decisions of 2026-11-23, the audit, and phases DE-01 to DE-40;
    dorq stays general purpose; tracked in [#267](https://github.com/rtrimble13/fafnir/issues/267)
    (**in progress**: Phase 1 closed 2026-12-16, Phase 2 being measured)
  - [Operation Fafnir: master roadmap for the factor expansion](plans/operation-fafnir-master-roadmap.md)
    — the whole project across fafnir, `fu`, alpha-tango and portable: what was
    decided, milestones P1 and M0a to M12, dependencies, gates, operator actions,
    known limitations and the requirements traceability table (**built**; the history
    loaded on repaired prices 2026-12-27; the review of its new diagnostics, production
    and the nightly are open)
  - [Factor platform: fafnir's roadmap](plans/factor-platform-roadmap.md) — fafnir's
    milestones with tables, loaders, reads, checks and exit criteria: treasury rates
    (M0a), point-in-time classification from EDGAR (M0b), the `factor` schema (M2),
    bulk panel reads (M3), the loader and store (M6), `duk factor` (M7), the nightly
    (M10)
  - [Factor platform: test strategy](plans/factor-platform-test-strategy.md) — which
    test lives in which repository, the golden fixture, and what nobody writes
  - [Factor platform: sizing report and performance budgets](plans/factor-platform-sizing.md)
    — the server as measured on 2026-12-02, the Parquet pilot, disk and memory
    estimates, growth, and what the backfill must measure
  - [Factor library expansion: roadmap](plans/factor-library-roadmap.md) — the
    follow-on to the factor expansion: candidate styles and descriptors in batches
    FL-0 to FL-5, their order, dependencies and gates (**approved 2026-12-20**,
    FL-0 in progress), with its [research report](plans/factor-library-research.md)
  - [Schemas of the files exchanged with fu: the run manifest and the factor registry](schemas/README.md)
  - [Operation Fafnir: Economic Indicators — master roadmap](plans/operation-fafnir-indicators-master-roadmap.md)
    — leading, coincident and lagging indicators with every vintage, across fafnir,
    dismal, fu, alpha-tango and portable: decisions, milestones EI-P1 to EI-14,
    gates, traceability and the decision log (**approved at Gate B 2026-12-06**,
    built and loaded nightly; the regime model's first version and the close-out, EI-12,
    are open). With
    [fafnir's roadmap](plans/indicators-roadmap.md) (milestones and draft issues),
    the [test strategy](plans/indicators-test-strategy.md), the
    [sizing report](plans/indicators-sizing.md), the
    [catalogue](indicators/catalogue.md) and its [inventory](indicators/inventory.toml),
    [reading indicators as of a date](indicators.md),
    [NBER's turn dates](indicators/nber_turns.toml) and
    [the Phase 3 validation and handover](indicators/validation.md);
    the inputs are the [current-state survey](plans/indicators-current-state.md) and
    the [decision brief](plans/indicators-decision-brief.md)
  - [Operation Longevity Planning: master roadmap](plans/operation-longevity-master-roadmap.md)
    — a retirement-income plan on the ARVA framework, across portable, beans, fit,
    fafnir and alpha-tango: a TIPS ladder for essential spending, `po`'s risky sleeve
    and a budget recalculated each year; decisions, milestones LP-0 to LP-10, gates
    and known limitations (**decisions approved 2026-12-19**; LP-1, `spend budget`,
    shipped in portable 0.36.0; LP-2 is next)
  - [TurningBull blog: roadmap](plans/turningbull-blog-roadmap.md) — a monthly article
    drafted by agents on these projects' evidence and edited by the owner; milestones
    BLOG-1 to BLOG-5 and a review in April 2027
  - [Operation Proving Ground: roadmap](plans/operation-proving-ground-roadmap.md) — the
    alpha-tango SOPs run end to end on five invented households and the owner's own
    plan, with four model portfolios as benchmarks; milestones PG-0 to PG-7, privacy
    rules and the test each skill must pass (**approved 2026-12-30**; PG-0 and PG-1
    done, the pilot case in progress)
  - [Fund look-through: roadmap](plans/fund-look-through-roadmap.md) — what the funds
    hold added to the stocks held directly, so that exposure is known by issuer, across
    fafnir, portable and alpha-tango; milestones LT-0 to LT-8, five decisions and the
    dependency on VM-B4 (**approved 2026-12-31**; LT-1, the `duk` read, is next)
- Architecture Decision Records:
  - [ADR 0001 — Raw prices + adjustment factors](adr/0001-raw-prices-plus-adjustment-factors.md)
  - [ADR 0002 — Surrogate security_id & bitemporal readiness](adr/0002-surrogate-security-id-and-bitemporal-readiness.md)
  - [ADR 0003 — Postgres now, TimescaleDB later](adr/0003-postgres-now-timescale-later.md)
  - [ADR 0004 — Unadjusted price feed](adr/0004-unadjusted-price-feed.md)
  - [ADR 0005 — The universe maintains itself](adr/0005-automatic-universe-maintenance.md)
  - [ADR 0006 — A declared universe alongside the screened one (select mutual funds)](adr/0006-curated-fund-universe.md)
  - [ADR 0007 — Corporate actions load incrementally (market-wide calendar sweep)](adr/0007-incremental-corporate-actions.md)
  - [ADR 0008 — Remote `duk` under per-person credentials, and a local stdio MCP server](adr/0008-remote-duk-access-and-mcp.md)
  - [ADR 0009 — `mart` is the whole read seam, and definer-rights views are how](adr/0009-mart-is-the-read-seam.md)
  - [ADR 0010 — An on-host operations agent: a fourth read tier, and mutations stay on the CLI](adr/0010-on-host-operations-agent.md)
  - [ADR 0011 — One version, written in source, tagged `vX.Y.Z`](adr/0011-versioning.md)
  - [ADR 0012 — Warrants, rights and units are out of scope](adr/0012-warrants-rights-units-out-of-scope.md)
  - [ADR 0013 — dorq, a Bayesian DQ engine, beside the SQL checks](adr/0013-dorq-dq-engine.md)
  - [ADR 0014 — A venue transfer is not a delisting](adr/0014-venue-transfer-is-not-a-delisting.md)
  - [ADR 0015 — Multi-vendor provenance, precedence and audited corrections](adr/0015-multi-vendor-provenance-and-precedence.md)
  - [ADR 0016 — Sharadar's permaticker is the identity authority; survivorship floor 1998](adr/0016-sharadar-identity-and-survivorship-floor.md)
  - [ADR 0017 — Vendor access is one library inside fafnir, not a distribution per vendor](adr/0017-vendor-access-is-one-library-not-a-distribution-per-vendor.md)
  - [ADR 0018 — Bitemporal fundamentals on Sharadar SF1](adr/0018-bitemporal-fundamentals.md)
  - [ADR 0019 — fafnir derives its metrics; vendor metrics are not read](adr/0019-derived-metrics-not-vendor-metrics.md)
  - [ADR 0020 — a security nothing feeds is frozen, not stale](adr/0020-an-unfed-security-is-frozen-not-stale.md)
  - [ADR 0023 — A factor data platform: a Barra-style daily cross-sectional model, stored with lineage](adr/0023-factor-data-platform.md)
  - [ADR 0024 — Factor storage: a `factor` schema in Postgres, and a Parquet store for security-level panels](adr/0024-factor-storage-postgres-and-parquet.md)
  - [ADR 0025 — Bulk point-in-time panel reads in `duk`, each with a lineage block](adr/0025-bulk-point-in-time-panel-reads.md)
  - [ADR 0026 — Factor outputs are loaded from `fu`'s run artifacts; model versions are immutable](adr/0026-factor-outputs-load-from-run-artifacts.md)
  - [ADR 0027 — Treasury rates from FRED, loaded through `dismal`](adr/0027-treasury-rates-from-fred.md)
  - [ADR 0028 — Point-in-time industry classification from SEC EDGAR filing headers](adr/0028-point-in-time-classification-from-edgar.md)
  - [ADR 0029 — Factor pipeline operations: on the warehouse host, after the nightly load, checked by the SQL DQ framework](adr/0029-factor-pipeline-operations.md)
  - [ADR 0030 — The estimation universe's attributes: SEC filer status on the date, and a nightly snapshot of the rest](adr/0030-estimation-universe-attributes-point-in-time.md)
  - [ADR 0031 — An indicator registry beside the Treasury tables, changed by a reviewed file and an audited sync](adr/0031-indicator-registry-lifecycle-and-classification.md)
  - [ADR 0032 — Indicator vintages are ALFRED's realtime periods; usable from the next session](adr/0032-indicator-vintages-and-availability.md)
  - [ADR 0033 — Indicator panels, transforms and composites, read through `duk macro`](adr/0033-indicator-panels-transforms-and-composites.md)
  - [ADR 0034 — Indicator sources: FRED first, agencies only where FRED lacks a series, a licence on every series](adr/0034-indicator-sources-precedence-and-licensing.md)
  - [ADR 0035 — Indicator loading, data quality and operations](adr/0035-indicator-loading-dq-and-operations.md)
  - [ADR 0036 — Regime probabilities estimated by fu, loaded from its run artifacts](adr/0036-regime-probabilities-from-fu-artifacts.md)
  - [ADR 0045 — Fund holdings from SEC Form N-PORT, filing by filing, for a named list of funds](adr/0045-fund-holdings-from-nport.md)
  - [ADR 0046 — TIPS: Treasury's terms and index ratios as published, prices estimated daily](adr/0046-tips-reference-data-and-prices.md)
  - [ADR 0047 — Funds loaded by hand: the record, prices from a file, and published splits](adr/0047-funds-loaded-by-hand.md)

## Reference

- Configuration template: [`etc/fafnirrc`](../etc/fafnirrc)
- Cron schedule: [`etc/crontab.example`](../etc/crontab.example)
- systemd unit templates: [`etc/systemd/`](../etc/systemd/)
- Migrations: [`sql/migrations/`](../sql/migrations/)
- Batch scripts: [`scripts/`](../scripts/)
- Agent configuration templates: [`etc/agent/`](../etc/agent/)
- Agent skill (DQ playbooks, data semantics): [`.claude/skills/fafnir-dba/`](../.claude/skills/fafnir-dba/)
- Agent skill (the nightly factor step): [`.claude/skills/fafnir-factors/`](../.claude/skills/fafnir-factors/)
- Agent skill (the nightly forecast step): [`.claude/skills/fafnir-forecasts/`](../.claude/skills/fafnir-forecasts/)
