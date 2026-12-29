# ADR 0029: Factor pipeline operations: on the warehouse host, after the nightly load, checked by the SQL DQ framework

- Status: Accepted
- Date: 2026-12-02
- Implemented by: the nine factor checks and the store's backups and retention
  (fafnir 3.19.0, milestone M6; amendment below); the nightly step, its units,
  monitoring and the `fafnir-factors` skill (fafnir 3.22.0, M10's fafnir side;
  second amendment below); P1 (the host's rescale) done by the operator. Milestones
  P1, M6 and M10 of the
  [factor platform roadmap](../plans/factor-platform-roadmap.md)
- Related: [ADR 0010](0010-on-host-operations-agent.md) (the on-host operations
  agent), [ADR 0013](0013-dorq-dq-engine.md) (dorq beside the SQL checks),
  [ADR 0024](0024-factor-storage-postgres-and-parquet.md),
  [ADR 0026](0026-factor-outputs-load-from-run-artifacts.md),
  the [sizing report](../plans/factor-platform-sizing.md)
- R-IDs: R8, R11, R15, R16

## Context

Once a factor history exists, each session adds a day to it: `fu` computes the
day, fafnir loads it, and checks and diagnostics run. Four things had to be
decided: where `fu` runs, what starts it, how its outputs are checked, and where
the instructions for an agent operating it live.

The nightly today is systemd timers on the warehouse host (US Eastern):
`fafnir-daily` at 22:30 on weekdays, `fafnir-dq` at 23:00, the dump at 04:00, the
offsite copy at 04:45. `scripts/monitor.sh` exits non-zero when something has
tripped, and an agent writes a morning email from it
([nightly_report.md](../nightly_report.md)).

The host was measured on 2026-12-02 at 2 vCPU and 3.7 GiB of memory, with 1.0 GiB
available and swap in use. PostgreSQL is configured for an 8 GB machine
(`shared_buffers` 2 GB). A timing spike put `fu`'s compute at about 16 ms per
session and 0.64 GB for a year held in memory, so the model is small; the host is
smaller.

Data quality has two engines. The SQL checks in `src/fafnir/dq/checks.py` write
the flag queue. dorq (ADR 0013) runs beside them in shadow and is being validated
as their replacement for raw bars and statements, in a separate effort that this
project does not touch. dorq's own plan puts derived factor data outside its
scope.

fafnir keeps its operations skill in this repository
(`.claude/skills/fafnir-dba/`), next to the code and runbooks it cites. The
analyst skills that read the warehouse live in alpha-tango.

## Decision

### 1. `fu` runs on the warehouse host

`fu` is installed in its own virtual environment on the host and reads through
`duk` over a local connection, as a member of `fafnir_app` (`mart` and `ref`
only). It writes run artifacts to a directory the loader reads. It holds no
writable database role.

### 2. The host is rescaled to 4 vCPU and 8 GB

This is the machine the PostgreSQL settings were written for. The disks are
unchanged, so the rescale is reversible. It is an operator action and the first
item of milestone P1. Until it is done, no factor job runs on the host.

`fu` runs under a systemd `MemoryMax` of 2 GB and processes history in one-month
chunks with a lookback buffer, so its memory depends on the chunk and not on the
length of the history.

### 3. One unit, chained after the nightly load

A new unit, `fafnir-factors`, is ordered `After=fafnir-daily` and runs
`scripts/factor_update.sh`:

1. `fu compute` for the sessions since the last promoted run of the production
   model, writing an artifact;
2. `fafnir factor load` (validate, stage, check, promote; ADR 0026);
3. `fu diagnose` on the new sessions, and a load of its summary;
4. a one-line JSON summary on stdout for the journal and the morning report.

`fafnir-dq` is ordered after it, so the night's DQ run sees the factor data too.
The units are templates in `etc/systemd/` installed by
`scripts/install_timers.sh`, like the others. `etc/crontab.example` gains the
equivalent line.

Every step is a non-interactive command with a documented exit code and JSON
output. `fu` and `fafnir factor load` share one table of codes: `0` success, `1`
unexpected error, `2` usage, `3` input failed validation, `4` an invariant or DQ
check failed on the output, and for `fu` alone `5` a diagnostic threshold was
breached and `6` a reproduction did not match. Codes `1` to `4` stop the step; `5`
is reported and does not undo a load. A missed night is caught up by the next: step 1 computes from the
last promoted session, not from "today".

The factor step never blocks the price load. If it fails, prices, actions and
fundamentals for the day are already in.

### 4. Failures and threshold breaches reach the morning email

`scripts/monitor.sh` gains three conditions: the last `fafnir-factors` run failed;
the production model's latest session is older than the last trading day; an
error-severity factor flag or a diagnostic threshold breach is open. The morning
report shows the factor step's summary beside the others.

### 5. Factor DQ checks are SQL checks, written to be ported

The checks for factor data are `detect_*`/`check_*` pairs in
`src/fafnir/dq/checks.py`, with flags in `ops.data_quality_flag`, a row in the data
dictionary's catalogue and a playbook, as every check has. They are written
declaratively: each is one statement of an expected property with a tolerance, so
it can be expressed in another engine without being redesigned.

| Check | Property |
|---|---|
| `factor_coverage` | every security in the coverage universe has an exposure row on every session |
| `factor_estu_size` | the estimation universe is within a band of its trailing median |
| `factor_standardization` | each style: cap-weighted mean ≈ 0 and standard deviation ≈ 1 on the estimation universe |
| `factor_industry_constraint` | cap-weighted industry factor returns sum to ≈ 0 each session |
| `factor_index_consistency` | index level(t) = level(t−1) × (1 + factor return(t)) |
| `factor_return_outlier` | a factor return beyond a multiple of its trailing volatility |
| `factor_imputation_rate` | the share of imputed exposures for a factor above its threshold |
| `factor_store_register` | the Parquet files on disk match `factor.partition` (path, checksum, rows) |
| `factor_run_gap` | a session with no promoted run for the production model |

Checks that need security-level data read the store through the same reader `duk`
uses. The loader runs the set against staged data before promoting; `fafnir dq
run` runs it nightly against what is stored.

The roadmap carries an item to port these checks to dorq. It depends on the
outcome of dorq's validation and on dorq taking derived data into scope, which its
plan today does not. Nothing in dorq is changed by this project.

### 6. The operations skill for the factor pipeline lives here

A second skill, `.claude/skills/fafnir-factors/`, sits beside `fafnir-dba`. It
covers checking the nightly factor run, triaging a failure from the runbooks,
re-running or backfilling a date range, and reading the factor DQ flags. It calls
the commands above and does not duplicate them. Like `fafnir-dba`, it proposes
operator commands (a purge, a migration, a promotion of a model version to
production) and does not run them.

The skills for adding and retiring a factor live in the `fu` repository, because
those workflows edit `fu`'s code and tests; they hand the host-side steps to this
skill. The six analysis skills live in alpha-tango.

## Consequences

- One machine runs the database and the model. The memory cap and the chunked
  design are what keep the model from competing with PostgreSQL; the rescale is
  what gives either of them room.
- The nightly window gains a step with a budget of ten minutes
  ([sizing report](../plans/factor-platform-sizing.md)). The morning report covers
  it.
- A second repository's tool (`fu`) is deployed on the host, pinned by version,
  with its own upgrade step in [releasing.md](../releasing.md) when M10 lands.
- The factor checks join a flag queue that an agent already works. They are a
  different kind of flag: a breach usually means a recompute, not a vendor
  correction, and the playbooks say so.
- Runbooks to be written in M10: a failed nightly factor run, a backfill, adding a
  factor, retiring a factor, a new model version, restated source data, disk
  pressure, and restoring the store from backup.

## Alternatives considered

- **A separate compute host.** Protects the database's memory completely. It adds
  a machine, a tunnel for the bulk reads and a transfer step for the artifacts,
  for a job that needs about one gigabyte.
- **Keep the 3.7 GiB host and retune.** Lower `shared_buffers` to 1 GB and run `fu`
  in smaller chunks. It costs nothing and leaves no margin: the host swaps today.
- **A scheduled agent session runs the pipeline.** Flexible triage, but a
  production job would depend on an external service being available each night.
  The agent reads the result in the morning instead.
- **Factor checks in dorq from the start.** dorq is under validation and excludes
  derived data; building on it now would tie this project to that one.
- **Factor checks inside `fu` only.** `fu` checks its own invariants in its tests
  and diagnostics. The warehouse still has to check what arrived and what is
  stored, independently of the program that produced it.
- **All operations skills in alpha-tango.** One catalogue, but the skills would
  ship to analysts who cannot run them and would sit apart from the commands and
  runbooks they drive.

## Amendment (2026-12-03): the checks and the store's care as M6 built them

1. **Where the checks live.** The seven run-level checks are functions of one run's
   outputs in `fafnir.factor.checks`, so the loader (on staged files) and
   `fafnir dq run` (on stored data) run the same code. `factor_store_register` and
   `factor_run_gap` are about the store and the register as a whole, in
   `fafnir.ingest.factors`. `run_all` reports all nine as its last keys. They read
   Parquet files as well as tables, so they are not queries `dq recheck` re-runs: a
   flag is closed by `dq resolve` once the corrected run is loaded, or by
   `dq accept`, as the DBA skill's playbooks say.
2. **What the nightly re-checks.** The run-level checks judge a model's *stored*
   series over the dates of its runs loaded in the last 7 days, whichever runs the
   rows now belong to, so a run that a later one partly recomputed is not flagged
   for the gap the recomputation left. Its keys name the model and span, not a run.
   `factor_store_register` runs nightly on row counts from the footers;
   `fafnir factor verify` (by hand) reads every byte.
3. **`factor_standardization` checks half of its property.** The equal-weighted
   standard deviation of each style over the estimation universe is checked
   (1 within 1e-4: `fu` standardizes in float64 and stores float32). The
   cap-weighted mean is **not**: the exposure file carries no market cap, and
   rebuilding caps from regression weights would cover only the next day's
   regression rows. Checking it needs a `market_cap` column in the exposure file, a
   change to the artifact contract (`contract_version` 2) in `fu` and here together.
   Every load reports this in its `not_checked`.
4. **`factor_coverage` judges the run against itself**: every session has rows, the
   per-day and total counts are the manifest's summary, and no security has a hole.
   Coverage against the warehouse's own universe is not checked.
5. **The other tolerances**: the industry constraint and index levels within 1e-9
   (both are float64 throughout); the estimation universe within 25% of its trailing
   63-session median; a factor return within 8 standard deviations of its previous
   252; at most half the estimation universe imputed for a style on a date.
6. **Backups of the store** (ADR 0024 §5). `scripts/backup_dump.sh` copies the
   published files to `<backup_dir>/factor-store/` after the dump, each once
   (`rsync --ignore-existing`), and `scripts/backup_offsite.sh` ships the copy with
   the dumps. The copy does not follow the store's deletions: it exists to bring
   back a file the store lost.
7. **`fafnir factor verify`** exits 0 when the store matches its register (after
   any repair) and 4 when a problem remains, the code `fafnir factor load` uses for
   a failed check.

## Amendment (2026-12-04): the nightly step as M10 built it

1. **The deciding is Python, the script is a wrapper.** `scripts/factor_update.sh`
   runs `fafnir factor nightly` (`src/fafnir/factor/nightly.py`), which plans,
   checks fu's identity, runs `fu compute`, loads in-process with the M6 loader,
   and runs `fu diagnose`. The script only keeps two steps from overlapping
   (`flock` on `<log_dir>/factor_update.lock`), puts the night's summary in the log
   as one line, and passes the exit status on. The logic is tested as functions,
   not through bash.
2. **"Complete price load" is a measured rule.** §3 step 1 computes "the sessions
   since the last promoted run". The last session computed is the latest one whose
   raw bar count is at least `[factor] nightly_min_bar_share` (0.95) of the median
   count of the five sessions before it. The night of 2026-12-02 was killed inside
   the price load and left bars for 1 of 5,826 ETFs; a session like that is never
   computed, and the next night computes it once its load is complete.
3. **The deployed fu's identity is checked first.** `fu registry export` with the
   configured maps and settings must give the production version's name, version
   and `config_hash`; otherwise the step stops at `fu_config_mismatch` (exit 3)
   before computing. The loader would refuse the run anyway, after the work.
4. **A night computes at most `nightly_max_sessions` (10) sessions.** A longer gap,
   and a production version with no history, stop the step with exit 1: they are a
   backfill, run by hand (operations.md), not something to fit into the nightly's
   ten minutes.
5. **Exit codes, as built.** `0`: loaded; loaded with a diagnostic breach (§3: the
   load is kept; the summary, `fafnir factor status` and the morning email carry
   it); nothing to do; no production model yet. `1`: a gap, no history, no
   complete session, `fu diagnose` failing (the load is kept), or unexpected. `2`:
   a `[factor]` setting missing. `3`: the identity check, or fu or the loader
   refusing an input. `4`: an output invariant or a factor DQ check. A code from fu
   outside 1-4 is reported as 1.
6. **§3 step 3's "load of its summary" is the artifact's.** Since fu 0.5.0 a run's
   diagnostics are in its artifact (`diagnostic.parquet`) and the load stores them;
   `fu diagnose` judges them and its result goes in the night's summary
   (`<log_dir>/factor-nightly.json` and a line of `factor-nightly.jsonl`), which
   `fafnir factor status` reads. Nothing else is loaded.
7. **Ordering.** The timer is 22:50 ET with no jitter: after `fafnir-daily`'s
   latest start (22:30 plus 300 s) and before `fafnir-dq`'s earliest (23:00).
   `fafnir-factors.service` is `After=fafnir-daily.service`, `Before=fafnir-dq.service`,
   and `fafnir-dq.service` gained `After=fafnir-factors.service`.
   `TimeoutStartSec=1h` guards against a hung read; it is not the budget.
8. **§4's conditions live in `fafnir factor status`**, which prints each as a `!!`
   line: the last step's non-zero exit; a production model's latest session behind
   the last complete price session; an error-severity factor flag; a breach in the
   latest run; the store's filesystem at 85%. `scripts/monitor.sh`'s new `factors`
   section reports them; `scripts/collect_facts.sh` adds a FACTORS section and the
   unit's result to the morning evidence.
9. **fu on the host** is a checkout of its release tag at `/opt/fu` owned by
   `fafnir`, with its own venv and an editable install (releasing.md, "Deploying
   fu"), so the commit fu records in each manifest is the checkout's.

## Amendment (2026-12-29): a nightly flag's key does not hold the span judged

The nightly checks keyed each condition on the model and the span judged (`model`,
`from`, `to`). The span's end moves with every loaded session, so a condition
accepted one day was a new flag the next: three coverage holes accepted on
2026-12-28 were flagged again on 2026-12-29. From fafnir 3.90.1 the key is the model
and what the condition is about: a date and factor, or for a coverage hole its
security and the last session missing (`last_missing`). A later hole is a new flag; an
earlier one that opens under an accepted key is not. Flags already on file keep their
keys, and `write_factor_flags` still honours them for sessions inside their span.
