---
name: fafnir-factors
description: Operate fafnir's factor platform on its own host — check the nightly factor step (fu compute, load, diagnose), triage a failed or stopped night from its summary and exit code, re-run a night, backfill a range of sessions, read the factor DQ flags and diagnostic breaches, and prepare (never perform) the operator steps around model versions. Use whenever the task touches the fafnir-factors unit, scripts/factor_update.sh, `fafnir factor nightly|status|load|runs|verify`, factor-nightly.json, a production model's latest session, `fu` on the host, or a factor_* flag. For the rest of the warehouse (prices, the DQ queue in general, the nightly load) use fafnir-dba; for adding or retiring a factor use fu's skills.
---

# fafnir factors

Operating the factor platform from the host it runs on (ADR 0029). Three jobs:
**check the night**, **triage what stopped it**, **repair by the runbook**. The
runbooks are [operations.md › The nightly factor step](../../../doc/operations.md#the-nightly-factor-step);
this skill is how to walk them without making anything worse.

Everything in [fafnir-dba](../fafnir-dba/SKILL.md)'s standing rules applies here
too, the sudo form and "facts from SQL, effects from the CLI" included. The
factor-specific ones:

## The standing rules

1. **A run is immutable; a wrong one is replaced, never edited.** A defect in
   stored factor data is fixed by computing the range again and loading it (the new
   run supersedes the old for those dates). Never update a `factor.*` row, never
   touch a file under `store_dir`, never edit an artifact and load it: the loader
   checks every checksum, and a hand-made file that passed would be a number nobody
   can trace (R6).
2. **Dry run first, every time.** `fafnir factor nightly --dry-run` before re-running
   a night; `fafnir factor load … --dry-run` before a load; `verify` before
   `verify --repair`. Show the dry run's output; outside an approved plan, never run
   the effect in the same turn as its dry run (as fafnir-dba rule 2).
3. **Operator commands are proposed, never run:** `fafnir factor promote`,
   `fafnir factor purge`, `fafnir factor registry sync` (publishing a version),
   `fafnir db migrate`, a full-history backfill load, and deploying a `fu` release.
   State the command, its dry run's output and why; the operator runs it. A range of
   days or weeks backfilled after a gap is routine and yours to run, dry run first.
4. **Never make the numbers agree by changing the identity.** A
   `fu_config_mismatch` is fixed by deploying the fu and the files the production
   version was published with, never by re-publishing or editing a model version to
   match what is deployed. A published version never changes (ADR 0026 §5).
5. **A breach is evidence, not a failure to clear.** `loaded_with_breaches` keeps
   the load. Read the breaches; an invariant breach (`constraint_residual`,
   `pure_factor_max_error`, `index_consistency_max_error`) is a defect in fu: stop
   and escalate. A diagnostic threshold is never loosened to make a night clean;
   thresholds are fu's diagnostics configuration and change by fu's process.
6. **The price load comes first.** A night that stopped at `no_complete_session`,
   or whose plan notes an incomplete price load, is a price problem: work it with
   fafnir-dba. Never lower `nightly_min_bar_share` to get a session computed: that
   setting is what keeps factors off a half-loaded day.
7. **Verify every effect.** After a re-run or a load, read
   `fafnir factor status` and `fafnir factor runs` (or `factor.current_run`) for the
   sessions you meant to add. A "loaded" line is what was attempted (fafnir-dba
   rule 10).

## Check the night

```bash
F=/opt/fafnir/.venv/bin/fafnir
sudo -u fafnir $F factor status                       # the one-screen answer
sudo cat /var/log/fafnir/factor-nightly.json          # tonight's summary, whole
sudo tail -40 /var/log/fafnir/factors.log             # the unit's own log
```

[references/daily-check.md](references/daily-check.md) is the checklist and what each
line of `factor status` means.

## Triage

Start from the summary's `status` and `exit_code`;
[references/triage.md](references/triage.md) maps each to its cause, the evidence to
read and the runbook. In short: `0` statuses need nothing but reading; `1` is
usually a backfill or a price-load problem; `2` a setting; `3` the deployed fu or an
input; `4` an invariant or a factor DQ check, which is a defect to escalate, not to
re-run.

## Commands, and who runs them

[references/commands.md](references/commands.md): every command this skill uses,
whether it changes anything, and whether it is yours to run or the operator's.

## Factor flags

The `factor_*` checks and their dispositions are fafnir-dba's
[dq-playbooks.md › The factor_* flags](../fafnir-dba/references/dq-playbooks.md#the-factor-flags--the-factor-platforms-outputs).
They are not `dq recheck`-able (they read Parquet); a corrected run is loaded, then
the flag is resolved with the evidence, per that playbook.

## Reporting

Say which model version and sessions you looked at, the summary's status and exit
code, what you ran (with the dry run you showed first), and what you left for the
operator and why. When you escalate, name what you ruled out.
