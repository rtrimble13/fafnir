# Commands, and who runs them

`F=/opt/fafnir/.venv/bin/fafnir`, `N=/mnt/fafnir-data/norn/.venv/bin/norn`, each as
`sudo -u fafnir …` (the sudo rule names the absolute path; fafnir-dba, "Check the
environment"). norn connects as `norn_app` (`$FAFNIR_NORN_DSN`).

| Command | Changes | Who |
|---|---|---|
| `$F forecast status [--json]` | nothing | you |
| `$F forecast nightly --dry-run [--today D] [--json]` | nothing (no summary written) | you |
| `$F forecast runs [--model M] [--since D] [--provenance P] [--json]` | nothing | you |
| `$F forecast verify` | nothing (reads every byte) | you |
| `duk forecast models \| series \| runs \| vol \| var \| realized \| accuracy \| diagnostics …` | nothing | you |
| `$N --format json registry export --model M --out F` | writes F only | you |
| `$N --format json diagnose <artifact>` | nothing (exit 5 on a breach) | you |
| `scripts/forecast_update.sh` (re-run a night) | computes, loads and scores what is missing | you, after `forecast nightly --dry-run` shows the plan |
| `$F forecast load <artifact> --dry-run` | nothing | you |
| `$F forecast load <artifact>` | promotes a run (a compute or a score run) | you, after its dry run, for a night, a short backfill or a rescoring |
| `$N --format json backfill …` for days or weeks | writes artifacts and norn's state (no database writes) | you, under the backfill lock, outside 22:00-01:00 and 03:45-05:30 ET |
| `$N --format json score [--rescore-pending] …` | writes score artifacts | you, for months the night did not reach |
| `$F forecast dq --run-id R [--as-of D]` | flags (the stored checks and dorq) | you |
| `$F forecast verify --repair` | finishes renames, removes stale staging | you, after `verify` names the problem |
| `$F forecast verify --prune-superseded` | deletes superseded files and artifacts past retention (norn's keep rule applies) | the nightly; you only on disk pressure, after `verify` |
| a full-history backfill load | a model's history | **operator** (VM-A11; the owner confirms in advance) |
| `$F forecast promote --model M --version V … --yes` | makes a version production | **operator** |
| `$F forecast purge … --yes` | deletes a version's files | **operator** |
| `$F forecast registry sync <file>` that publishes | definitions and versions | **operator** |
| `$N model publish … --yes` | publishes a model version | **the owner** |
| deploying a norn release; editing `[forecast]` settings | what the nightly computes | **operator** |
| `$F db migrate` | the schema | **operator** |

Never: `--force` of any kind; editing or deleting anything under `store_dir`,
`artifact_dir` or a `forecast.*` row; editing an artifact before a load; lowering
`nightly_min_bar_share`, `score_keep_days` or a diagnostic threshold to make a night
pass; re-publishing a version to match a deployed norn.
