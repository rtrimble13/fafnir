# Triage: from the night's status to its runbook

Runbooks are in [operations.md › The nightly forecast step](../../../../doc/operations.md#the-nightly-forecast-step).
A night reports its **first** failure; read every alert, because one model's failure
leaves the others' loads standing and a scoring failure leaves the forecasts loaded.

| Status (exit) | First evidence | Likely cause | Next |
|---|---|---|---|
| `loaded` (0) | — | — | Nothing. |
| `nothing_to_do` (0) | `plan.notes` | Already loaded and scored; or tonight's price load incomplete | If a note says the load was incomplete, check the price load (fafnir-dba); tomorrow catches up. |
| `no_production_model` (0) | `duk forecast models --status production` | No version promoted yet | Nothing until VM-A11's promotions. |
| `loaded_with_breaches` (0) | `diagnose.runs[].breaches`; `duk forecast diagnostics --breached` | A market day (VaR coverage on a stressed day), or a model problem | Report with the values. The same breach night after night is a model question for the owner, never a threshold to loosen. |
| `no_complete_session` (1) | `plan.notes`; `fafnir status` | The price load failed or was partial for many sessions | fafnir-dba. Never lower `nightly_min_bar_share`. |
| `not_backfilled` (1) | `plan.notes`; `fafnir forecast runs --model M` | A version promoted, or the realized set, with no history loaded | Its backfill (operations.md, "A backfill of a range of origins"): a model's history is level B, on the owner's authorization. |
| `gap_too_large` (1) | `plan.notes`: origins since the last designated one | Nights missed (host down, repeated failures) | Backfill the gap through `fafnir-host norn backfill` (it uses the nightly's state directory), each chunk loaded with a dry run first. Yours up to 2 calendar years; a longer history is level B. |
| `misconfigured` (2) | `alerts` names the setting or directory | A `[forecast]` directory on the root filesystem, no `norn_bin`, no `norn_dsn` | Propose the fix to the operator (the rc file and the volume are theirs). Never move a directory onto the root disk to get past it. |
| `norn_config_mismatch` (3) | `alerts`: the deployed model and hash against production's | norn upgraded with output changes, or the wrong tag checked out | Deploy the matching norn tag: `fafnir-host deploy norn vX.Y.Z`, level B, on the owner's authorization (releasing.md, "Deploying norn"). Never re-publish to match. |
| `compute_failed` (3) | `alerts`; `forecasts.log` | A read failed (duk, the database), norn's state for the origin before is missing | Fix the input; re-run the night with `fafnir-host night forecasts` (dry run first: `forecast nightly --dry-run`). |
| `compute_failed` (4) | `alerts` | An output invariant did not hold | A norn defect on this data: escalate with the target and origins; do not re-run until it is understood. |
| `load_refused` (3) | `runs.<model>.load.message`, or `score.*.runs.*` | The artifact failed validation (registry, checksum, origins, contract) | Usually a norn/registry mismatch; read the message, escalate if it names the contract. |
| `load_refused` (4) | the load's `ops.ingestion_run.params.conditions` | A structural check failed on the staged run; nothing of it was promoted | Read the conditions with fafnir-dba's forecast playbooks; a defect in norn or its inputs, not a flag to accept. |
| `score_failed` (3), "no longer in" | `alerts` names the runs | An artifact scoring reads was pruned or never kept (a backfill loaded from elsewhere) | Restore it from the backfill's output, or score those months by hand (`fafnir-host norn score --from --to`), then load. Never shorten what is scored to get past it. |
| `score_failed` (1, 3, 4) | `alerts`: norn's message | A month not whole, two runs of one provenance for an origin, a read | Read the message: a run superseded but still promoted for some origins is a registry question to escalate; a read is fixed and the night re-run. The forecasts stay loaded either way. |
| `diagnose_failed` (1) | `diagnose.runs[].error` | `norn diagnose` could not read the accuracy artifact | The loads are kept; run it by hand on the artifact and report. |
| `check_failed` (4) | `checks.error` | The stored checks or dorq could not run | Run `fafnir forecast dq --run-id …` by hand and read its error. The promotions stand. |
| a `dorq:` alert, exit 0 | `checks.dorq.warning` | dorq missing, older than its floor, or its profile refused | A warning, never a failure: report it; the operator installs or fixes dorq. |
| resolvable pending left after a night | `score.rescore_pending`; `forecast status` | The rescoring's runs not in `artifact_dir`, or the factor read failed (`unknown`) | operations.md, "Pending targets after fu's backfill". |
| unit failed, no summary | `forecasts.log`; `systemctl show fafnir-forecasts.service` | Killed: `MemoryMax=2G` or `TimeoutStartSec=30min`, or the host rebooted | Re-run after checking memory (`free -h`) and that no backfill overlapped; repeated OOM is a norn memory regression to escalate. |
