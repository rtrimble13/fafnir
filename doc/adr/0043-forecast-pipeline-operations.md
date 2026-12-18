# ADR 0043: Forecast pipeline operations: on the warehouse host, after the DQ sweep, in its own budget, with the backfill kept apart

- Status: Accepted (G1, 2026-12-06)
- Date: 2026-12-06
- Status note (2026-12-17, #373): **§2, §4 and §5 built** in fafnir 3.67.0 and
  3.68.0: `fafnir forecast nightly|status`, `scripts/forecast_update.sh`, the
  `fafnir-forecasts` units, and scoring, rescoring and `norn diagnose` in the night.
  The score step reads the runs it scores from their artifacts, which
  [ADR 0038 §5](0038-forecast-storage.md#amendment-2026-12-17-an-artifact-is-kept-while-norn-scores-it)
  now keeps for it. Two choices the decision left open: a night with nothing to
  compute still scores, and a caught-up (`mixed`) run is scored as `backfilled`.
  The monitor, the morning report and the skill are #374 and #375.
- Decided at: G0 ([doc/plans/forecast-open-questions.md](../plans/forecast-open-questions.md),
  Q5 and Q8, with Q4b for the checks' place in the night)
- To be implemented by: milestones VP1 (the volumes), VM-A11 (the backfill) and
  VM-A12 (the unit, monitoring, runbooks and the `fafnir-forecasts` skill) of the
  [forecast platform roadmap](../plans/forecast-platform-roadmap.md)
- Related: [ADR 0010](0010-on-host-operations-agent.md) (the on-host operations
  agent), [ADR 0029](0029-factor-pipeline-operations.md) and its amendments (the
  factor step, the precedent for each part), [ADR 0038](0038-forecast-storage.md),
  [ADR 0039](0039-forecast-outputs-load-from-run-artifacts.md),
  [ADR 0040](0040-forecast-point-in-time-rules.md), [ADR 0042](0042-forecast-data-quality.md),
  the [sizing report](../plans/forecast-platform-sizing.md)
- RV-IDs: RV9, RV12, RV14, RV16

## Context

The host's night is already full. Under `scripts/install_timers.sh`, US Eastern,
weekdays: `fafnir-daily` at 22:30 (up to 300 s of jitter); `fafnir-factors` at
22:50, `After=fafnir-daily`, `Before=fafnir-dq`, `MemoryMax=2G`, a one-hour timeout
and a ten-minute budget; `fafnir-dq` at 23:00 (up to 300 s), `After=` both, with a
two-hour timeout. Then the dump at 04:00 and the offsite copy at 04:45.

The host was re-measured on 2026-12-06: 4 vCPU, 7 GiB of memory (4 available), a
79 GB data volume with 44 GB free, a 79 GB backup volume with 29 GB free, and a
root disk at 84% that grew 2 GB in four days, from dorq's statement shadow files,
which are not this project's (memo, Q5).

Spike S4 measured norn's compute: about 1.0 s per security-year on one core, three
quarters of it refits; seconds on an ordinary night; about 2–4 minutes on a
month-end refit night on 4 cores; about 9–18 hours on 4 cores for the full
backfill (34 h single core for the coverage universe, 70 h for every priced
security).

## Decision

1. **norn runs on the warehouse host**, in its own virtual environment with `arch`
   pinned, a checkout of its release tag owned by `fafnir` (as fu is, ADR 0029
   amendment item 9). It reads through `duk` over a local connection as a member of
   `fafnir_app`, and holds no writable role.
   The checkout and its virtual environment sit on the data volume
   (`/mnt/fafnir-data/norn`), not the root disk, which has no room to spare
   ([fafnir#331](https://github.com/rtrimble13/fafnir/issues/331)).

2. **One unit, after the DQ sweep.** `fafnir-forecasts.service` runs
   `scripts/forecast_update.sh`, which runs `fafnir forecast nightly`. It is
   `After=postgresql.service fafnir-dq.service`, with `Wants=postgresql.service`
   and no `Requires=`. Its timer fires at **23:10 ET, Monday to Friday, with no
   jitter**: after `fafnir-dq`'s latest start (23:05), so the sweep's job is
   already queued or running and `After=` holds it back until the sweep ends.
   - **After `fafnir-dq`** so the night's input flags are known when norn reads
     them ([ADR 0042](0042-forecast-data-quality.md) §1).
   - **Outside the factor unit's budget.** It runs after both, and never shares
     their ten minutes.
   - **Its own scoped output checks at its end**, because `fafnir-dq` has already
     run: the SQL checks of ADR 0042 §3–§4 on the night's runs, and the dorq
     forecast profile (§5).
   - `install_timers.sh` gains the short name `forecasts`; `etc/crontab.example`
     gains the line.

3. **Its limits** (proposed from S4; measured at the pilot, G3):

   | Limit | Value | Why |
   |---|---|---|
   | Budget | 15 minutes | an ordinary night is seconds; a month-end refit night 2–4 min on 4 cores |
   | `TimeoutStartSec` | 30 minutes | the guard against a hung read, not the budget |
   | `MemoryMax` | 2G | the factor step's cap; the two never run at once, so PostgreSQL keeps the rest. To be confirmed at VM-A11 |

   norn's worker count is a setting, at most the host's 4 cores. A night that would
   compute more than a configured number of origins stops with exit 1: it is a
   backfill, run by hand, as the factor step's `nightly_max_sessions` decides.

4. **The night's order**, each step a non-interactive command with a documented exit
   code and JSON output:
   1. **Plan.** The origins since the last promoted run of each production model,
      using only sessions whose price load is complete by the factor step's measured
      rule (ADR 0029 amendment, item 2), under its own setting. The deployed norn's
      `norn registry export` must give each production version's name, version and
      `config_hash`, or the night stops before computing (exit 3).
   2. **Compute.** `norn compute`, writing an artifact under
      `[forecast] artifact_dir`.
   3. **Load.** `fafnir forecast load`: validate, stage, structural checks.
   4. **Promote**, in the load's transaction (ADR 0039 §3).
   5. **Score.** `norn score` for the targets that matured tonight, and for pending
      targets whose delisting return is now loaded; `norn diagnose` on the result;
      both loaded as runs.
   6. **Checks.** The scoped SQL checks, the interim checks and the dorq profile.
      They flag and alert; they never undo a promotion.
   7. **Summary.** One line of JSON, `forecast-nightly.json` (and a line of a
      `.jsonl` history) beside the factor step's, to the journal and the morning
      report. `fafnir forecast status` reads it.

5. **Failure stops and alerts; promotion is never partial.** A failing step stops
   the night with its exit code, using the factor step's table: 0 success, 1
   unexpected or a gap, 2 configuration, 3 an input refused, 4 a check failed; norn's
   diagnostic breach is reported and does not undo a load. A run is promoted whole
   or not at all; one model's failure leaves another's promoted run standing. A
   scoring failure leaves the forecasts loaded. A missed night is caught up by the
   next, and the caught-up origins are `backfilled` (ADR 0040 §3).
   `scripts/monitor.sh` gains a `forecasts` section from `fafnir forecast status`:
   the last step's non-zero exit; a production series' latest origin behind the last
   complete session; an open error-severity forecast flag; a breach; the store's
   filesystem at 85%.

6. **The backfill**, by hand (VM-A11), never in the nightly unit:
   - **In chunks** of one calendar year of origins (about 20–40 minutes on 4 cores),
     each loaded in order; resumable from norn's watermarks in `norn_state_dir` and
     the promoted runs in `forecast.run`.
   - **Outside the nightly window.** A chunk does not start between 22:00 and 01:00
     ET, nor between 03:45 and 05:30 ET (the dump and the offsite copy).
   - **Never at the same time as fu's M9 backfill.** The forecast backfill takes an
     exclusive `flock -n` on `<log_dir>/backfill.lock`, and refuses to start while a
     `fu backfill` process runs. The factor platform's backfill runbook
     (`doc/operations.md`) gains the same `flock` around `fu backfill`: a change to
     a runbook, not to the factor platform's code.
   - **The full-history load into production waits on G5** and on VP1's volumes.

7. **Host capacity** (Q5). Both the data and the backup volume grow to **160 GB
   before G5**. No more CPU or memory. **No forecast data file goes on the root
   disk**: the store (`/mnt/fafnir-data/forecast`), the artifacts
   (`/mnt/fafnir-data/forecast-artifacts`), norn's state
   (`/mnt/fafnir-data/norn-state`), its working files (`/mnt/fafnir-data/norn-work`,
   also norn's `TMPDIR`) and the dorq forecast output (`/mnt/fafnir-data/forecast-dq`).
   The nightly refuses to start (exit 2) if any of them resolves to the root
   filesystem. Logs, the summary and the lock files are kilobytes and stay in
   `log_dir` with the factor step's.

8. **Production mutations are the operator's.** Migrations, the full load,
   `fafnir forecast promote`, `purge`, and any DROP, TRUNCATE or unscoped DELETE or
   UPDATE are each an `owner:operator` issue that starts with a logical dump
   (`scripts/backup_dump.sh`). The `fafnir-forecasts` skill, beside `fafnir-dba` and
   `fafnir-factors`, proposes these commands and never runs them, as ADR 0029 §6
   decides for the factor step.

## Consequences

- The night ends about 20 minutes later on a refit night; the dump at 04:00 is
  hours away.
- A forecast never waits on, or delays, the price load, the factor step or the DQ
  sweep. If the sweep fails, the forecast step still runs, and its summary says the
  input flags were read as they stood.
- The two backfills cannot overlap while both runbooks are followed; the process
  check catches a factor backfill started without the lock.
- Runbooks written at VM-A12: a failed night, a backfill, a new model version, a
  series added or retired, restated inputs, disk pressure, and restoring the store.

## Alternatives considered

- **Chain into the factor unit's budget.** Ten minutes is the factor step's, and a
  refit night alone would use a third of it.
- **Before `fafnir-dq`.** The night's input flags would not be known, and the
  sweep's two-hour timeout would sit behind a new job.
- **A separate compute host.** A tunnel for the reads and a transfer for the
  artifacts, for a job of minutes.
- **More CPU for the backfill.** The backfill fits in chunks on 4 vCPU (Q5).
- **A documented rule alone against concurrent backfills.** Relies on memory; the
  lock costs one line in each runbook.

## Amendment, 2026-12-18: the norn checkout at `/opt/norn`

The owner installed norn at `/opt/norn` on 2026-12-13 and, upgrading it to 0.31.0 on
2026-12-18, kept it there rather than move it to `/mnt/fafnir-data/norn` (#355). §1
is amended: the release checkout and its virtual environment sit at `/opt/norn`,
beside `/opt/fafnir` and `/opt/fu`, owned by `fafnir`, mode 0755 as they are (0750
until 2026-12-18), and `[forecast] norn_bin` defaults to `/opt/norn/.venv/bin/norn`. What grows stays on the data
volume as §7 decides: norn's state and working files (`norn-state`, `norn-work`,
also its `TMPDIR`), the store, the artifacts and the forecast DQ output. The
checkout and its environment change size only with a release; the root disk had
17 GB free that day, and the #331 tripwire (3 GB) still applies.

The checkout was installed at mode 0750, which left it unreadable to every account
but the service user's; nothing in it calls for that. It is norn's public repository
and its virtual environment, as `/opt/fu` is fu's, and the keys stay in
`/etc/fafnir/fafnir.env` (root:fafnir, 0640). On 2026-12-18 the owner opened it to
0755, after checking it held no file outside the repository, so the agent reads norn's
deployed version and code as it reads fu's. The directories on the data volume (§7)
stay 0750.
