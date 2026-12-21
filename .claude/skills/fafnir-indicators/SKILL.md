---
name: fafnir-indicators
description: Operate fafnir's economic indicators on their own host: read the night's indicator load and its report section, triage the indicator_* DQ flags, prepare a re-run of a night, and prepare (never perform) a registry sync, a backfill, a calendar load or a purge. Also covers adding, retiring and reclassifying a series through doc/indicators/inventory.toml and `fafnir indicators sync`. Use whenever the task touches `fafnir indicators …`, `fafnir ingest indicators`, the INDICATORS section of the morning email, the indicator registry or inventory, dismal on the host, FRED vintages (ALFRED), the release calendar, or an indicator_* flag. For the rest of the warehouse (prices, the DQ queue in general, the nightly load) use fafnir-dba.
---

# fafnir indicators

Operating the economic indicators from the host they run on (ADRs 0031–0035). Four
jobs: **read the night**, **triage the flags**, **prepare a re-run**, and **change
the registry by the file**. The runbooks are
[operations.md › The indicator registry](../../../doc/operations.md#the-indicator-registry)
and the sections after it; this skill is how to walk them without making anything
worse.

Everything in [fafnir-dba](../fafnir-dba/SKILL.md)'s standing rules applies here
too: the absolute sudo form, facts from SQL and effects from the CLI, dry run
first, and verifying every effect in SQL. The indicator-specific rules:

## The standing rules

1. **The inventory file is the registry's desired state.** A series is added,
   retired, reactivated or reclassified by editing
   [`doc/indicators/inventory.toml`](../../../doc/indicators/inventory.toml) in a pull
   request the owner reviews, then `fafnir indicators sync`. Never write
   `core.indicator_*` by SQL; never use a migration for it (ADR 0031). The single
   commands (`add`, `retire`, `reclassify`) are for an operator in a hurry, and
   each still needs its inventory edit in a pull request afterwards.
2. **A registry write is yours only with the owner's authorisation for that
   change.** You may run `fafnir indicators sync --dry-run` and `status` at any
   time. A write (`sync --yes`, `add`, `retire`, `reclassify`) needs the owner's
   authorisation for that change, quoted word for word in `--authorised-by`, with
   `--pr` and `--reason` (ADR 0031 §2). Without it, prepare the command and its dry
   run and stop.
3. **Who runs what goes by level** (ADR 0010, amendments 2026-12-21; fu#60;
   [references/commands.md](references/commands.md) gives each command's level).
   Routine recovery is yours with no prompt: what the nightly runs itself
   (`indicators calendar`, `ingest indicators`, `indicators composite update`), and
   so is every read, `measure-lags` included. A backfill (`indicators backfill`)
   and an NBER sync are level B: prepare the command, its dry run's output, the
   expected counts and what to check afterwards; the owner authorizes it; then you
   run it (a yes to the plan that names it is the authorization, and the hook adds
   no prompt; fafnir-dba rule 13). A purge is
   level C, alone, after a logical dump taken after the series' last write: it is
   how a purge is undone.
4. **The FRED key reaches dismal, never you.** It is only in
   `/etc/fafnir/fafnir.env`, which you must not read. Every command that asks
   dismal (`ingest indicators`, `indicators backfill`, `calendar`, `measure-lags`,
   and their dry runs too) runs through `/usr/local/sbin/fafnir-host fafnir …`,
   which hands systemd that file for the run and shows you only the output; dismal
   itself runs as `fafnir-host dismal fred|bls|bea …`. A failure for want of the
   key in your own shell says nothing about the host.
5. **Vintages are append-only.** A stored vintage is never edited or deleted to
   make a check pass. A value that is wrong is the source's: its vintage stays, its
   flag is accepted with the source's note, and a later revision does not close it.
   `indicator_rejected` (a value changed under a stored key) is evidence, not a
   load to force.
6. **Never loosen a check to clear it.** A bound is widened only by an inventory
   edit with evidence (`measure-lags`, the source's history), reviewed in a pull
   request. Thresholds are the checks' configuration and change by a pull request
   with the evidence, never on the night.
7. **Derived series are not judged.** T10Y3M, T10Y2Y, T10YFF and TOTALSL_PI are
   computed on read. Neither the SQL checks nor dorq judge them; a problem in one
   is a problem in its inputs, judged where those are held (the Treasury rates, or
   the fetched series).
8. **dorq is shadow only.** Its indicator findings gate nothing and never reach the
   queue. Compare them with the SQL checks; do not act on them alone.

## Read the night

```bash
F=/opt/fafnir/.venv/bin/fafnir
sudo -u fafnir $F indicators report                  # the morning email's section; reads only
sudo -u fafnir $F indicators report --night 2026-12-15 --format json
sudo -u fafnir $F indicators status                  # registry, and how far from the file
```

[references/daily-check.md](references/daily-check.md) is the checklist: what each
part of the report means, and the SQL that confirms it.

## Triage the flags

[references/triage.md](references/triage.md) gives each `indicator_*` check: what it
means, how to tell a source event from a fault, the disposition and who decides. In
short:
- `release_missed`, `stale` and `revision_outlier` are read against the source;
- `out_of_range` is either the bound or the source's value;
- `rebased` is confirmed by a reviewer;
- `vintage_chain` is a loader or source fault, and the owner's to decide;
- `rejected` and `metadata_drift` come from the loader and are closed by hand.

## Re-run a night, backfill, calendar

[references/commands.md](references/commands.md): every command, whether it writes,
whether it needs the key, and its level. A night's
indicator steps cannot stop the nightly: a failed series reloads the next night
from its watermark, so a re-run is rarely urgent.

## Add, retire, reclassify, purge

[references/lifecycle.md](references/lifecycle.md): the file edit, the evidence each
needs, the pull request, the dry run, and the owner's authorisation. Identity
(`source`, `source_code`, `frequency`, `geography`) never changes: a different
series is a new code.

## Reporting

Say which night and series you looked at, the report's `!!` lines and the open
flags. Say what you ran, with the dry run you showed first, and what you prepared
for the operator or the owner and why. For a flag, name the source you checked it
against (FRED or ALFRED page, release notes) and what you ruled out.
