# Commands, and who runs them

`F=/opt/fafnir/.venv/bin/fafnir`, `FU=/opt/fu/.venv/bin/fu`, each as
`sudo -u fafnir …` (the sudo rule names the absolute path; fafnir-dba, "Check the
environment").

| Command | Changes | Who |
|---|---|---|
| `$F factor status [--json]` | nothing | you |
| `$F factor nightly --dry-run [--today D] [--json]` | nothing (no summary written) | you |
| `$F factor runs [--model M] [--since D] [--json]` | nothing | you |
| `$F factor verify` | nothing (reads every byte) | you |
| `duk factor models \| returns \| diagnostics …` | nothing | you |
| `scripts/factor_update.sh` (re-run a night) | computes and loads the missing sessions | you, after `factor nightly --dry-run` shows the plan |
| `$F factor load <artifact> --dry-run` | nothing | you |
| `$F factor load <artifact>` | promotes a run | you, after its dry run, for a night or a short backfill |
| `$FU --format json backfill …` for days or weeks | writes artifacts (no database writes) | you |
| `$F factor verify --repair` | finishes renames, removes stale staging | you, after `verify` names the problem |
| `$F factor verify --prune-superseded` | deletes superseded files past retention | the nightly; you only on disk pressure, after `verify` |
| a full-history backfill load | the model's history | **operator** (M9; the owner confirms in advance) |
| `$F factor promote … --yes` | makes a version production | **operator** |
| `$F factor purge … --yes` | deletes a version's files | **operator** |
| `$F factor registry sync <file>` | publishes definitions and versions | **operator** |
| deploying a fu release; editing `[factor]` settings | what the nightly computes | **operator** |
| `$F db migrate` | the schema | **operator** |

Never: `--force` of any kind; editing or deleting anything under `store_dir` or a
`factor.*` row; editing an artifact before a load; lowering `nightly_min_bar_share`
or a diagnostic threshold to make a night pass.
