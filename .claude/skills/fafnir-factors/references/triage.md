# Triage: from the night's status to its runbook

Runbooks are in [operations.md › The nightly factor step](../../../../doc/operations.md#the-nightly-factor-step).

| Status (exit) | First evidence | Likely cause | Next |
|---|---|---|---|
| `loaded` (0) | — | — | Nothing. |
| `nothing_to_do` (0) | `plan.notes` | Already loaded; or tonight's price load incomplete and yesterday already promoted | If a note says the load was incomplete, check the price load (fafnir-dba); tomorrow's night catches up. |
| `no_production_model` (0) | `duk factor models` | No version promoted yet | Nothing until M9's promotion. |
| `loaded_with_breaches` (0) | `diagnose.breaches`; `duk factor diagnostics --breached` | A market day (a VIF or winsorization rate above its threshold on a volatile day), or a defect | Invariant names (`constraint_residual`, `pure_factor_max_error`, `index_consistency_max_error`): escalate as a fu defect. Others: report with the values; repeated nights of the same breach are worth a fu issue. |
| `no_complete_session` (1) | `plan.notes`; `fafnir status` | The price load failed or was partial for many sessions | fafnir-dba. Never lower `nightly_min_bar_share`. |
| `not_backfilled` (1) | `fafnir factor runs --model NAME` | A version was promoted with no history loaded | Operator: the version's backfill (operations.md, "A backfill of a date range"). |
| `gap_too_large` (1) | `plan.sessions`, `plan.last_promoted` | Nights missed (host down, repeated failures) | Backfill the gap: `/usr/local/sbin/fu-host backfill` (the nightly's state directory is its own), load each chunk with a dry run first. Yours up to 2 calendar years (level A); a longer history is level B, on the owner's authorization. |
| `misconfigured` (2) | `alerts` names the setting | A `[factor]` setting missing | Propose the setting to the operator (the rc file is theirs). |
| `fu_config_mismatch` (3) | `alerts`: the deployed model and hash vs production's | fu upgraded with output changes, or maps/config files changed | Operator: deploy the matching fu tag and files (releasing.md, "Deploying fu"). Never re-publish to match. |
| `fu_failed` (1-4) | `alerts` | `fu_bin` missing, a map file unreadable | Check the paths; operator if a file must be restored. |
| `compute_failed` (3) | `alerts`; `factors.log` | A read failed (duk, the database), the state for the session before is missing, a map | Fix the input; re-run with `fafnir-host night factors` (dry run first: `factor nightly --dry-run`). |
| `compute_failed` (4) | `alerts` | An output invariant did not hold | A fu defect on this data: escalate with the run's range; do not re-run until it is understood. |
| `load_failed` (3) | `load.message` | The artifact failed validation (registry, checksum, sessions, the transformed rule) | Usually a fu/registry mismatch; read the message, escalate if it names the contract. |
| `load_failed` (4) | `load.conditions`; the load's `ops.ingestion_run.params.conditions` | A factor DQ check failed on the staged data; nothing was promoted | Read the conditions with fafnir-dba's factor playbooks; a defect in fu or its inputs, not a flag to accept. |
| `load_failed` (1) | `load.message` | Store or filesystem error | `fafnir factor verify`, then `--repair` (dry run is `verify` alone) if it names an unfinished rename. Disk: operations.md, "Disk pressure". |
| `diagnose_failed` (1) | `alerts` | fu diagnose could not read the artifact | The load is kept; run `fu diagnose <artifact>` by hand and report. |
| unit failed, no summary | `factors.log`; `systemctl show fafnir-factors.service` | Killed: `MemoryMax=2G` or `TimeoutStartSec=1h`, or the host rebooted | Re-run after checking memory (`free -h`) and that no other heavy job overlapped; repeated OOM is a fu memory regression to escalate. |
