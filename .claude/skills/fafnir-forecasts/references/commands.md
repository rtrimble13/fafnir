# Commands, and who runs them

`F=/opt/fafnir/.venv/bin/fafnir` as `sudo -u fafnir $F …` (the sudo rule names the
absolute path; fafnir-dba, "Check the environment"). `H=/usr/local/sbin/fafnir-host`,
called **without** sudo: it runs norn as `fafnir` under the backfill lock and the
4 GB cap, with norn's DSN (`$FAFNIR_NORN_DSN`, which you never see), the artefact
folder and the models folder fixed, and refuses outside its windows. `$H --show …`
prints what it would run. Levels: ADR 0010, amendments 2026-12-21 (SKILL.md rule 3).

| Command | Changes | Level |
|---|---|---|
| `$F forecast status [--json]` | nothing | yours |
| `$F forecast nightly --dry-run [--today D] [--json]` | nothing (no summary written) | yours |
| `$F forecast runs [--model M] [--since D] [--provenance P] [--json]` | nothing | yours |
| `$F forecast verify` | nothing (reads every byte) | yours |
| `duk forecast models \| series \| runs \| vol \| var \| realized \| accuracy \| diagnostics …` | nothing | yours |
| `$H norn export M@V` | writes the registry file only | yours |
| `$H norn diagnose RUN` | nothing (exit 5 on a breach) | yours |
| `$H night forecasts` (re-run a night) | computes, loads and scores what is missing | yours, after `forecast nightly --dry-run` shows the plan |
| `$F forecast load <artifact> [--dry-run]` | promotes a run (a compute or a score run) | yours (routine), after its dry run, for a night, a short backfill or a rescoring |
| `$H norn backfill --model M@V --from D --to D` for days or weeks (at most 2 calendar years) | writes artifacts and norn's state (no database writes) | yours; the wrapper holds the lock and keeps the windows |
| `$H norn score --as-of D \| --from YYYY-MM --to YYYY-MM [--rescore-pending]` | writes score artifacts | yours, for months the night did not reach |
| `$H norn compute …`, `stage-model F` | research runs in `<artifact_dir>/research/`; a staged model file | yours |
| `$F forecast dq --run-id R [--as-of D]` | flags (the stored checks and dorq) | yours (routine) |
| `$F forecast verify --repair` | finishes renames, removes stale staging | yours, after `verify` names the problem |
| `$F forecast verify --prune-superseded` | deletes superseded files and artifacts past retention (norn's keep rule applies) | the nightly; yours on disk pressure, after `verify` |
| `$H norn backfill-history …` and its loads | a model's history | **B** (VM-A11; the owner confirms in advance) |
| `$F forecast promote --model M --version V … --yes` | makes a version production | **B** |
| `$F forecast registry sync <file>` that publishes (`--dry-run` first: yours) | definitions and versions | **B** |
| `$H norn publish F --yes` (`--dry-run`: yours) | publishes a model version | **B** |
| `$H deploy norn vX.Y.Z` (a released tag; `$H --show deploy …` first) | what the nightly computes | **B** |
| `$F db migrate` | the schema | **B**, a dump newer than the last night first |
| `$F forecast purge … --yes` | deletes a version's files | **C**, alone, after a dump |
| editing `[forecast]` settings, the wrapper, sudoers, your settings | your own access | **D**, the operator's |

Never: `--force` of any kind; editing or deleting anything under `store_dir`,
`artifact_dir` or a `forecast.*` row; editing an artifact before a load; lowering
`nightly_min_bar_share`, `score_keep_days` or a diagnostic threshold to make a night
pass; re-publishing a version to match a deployed norn.
