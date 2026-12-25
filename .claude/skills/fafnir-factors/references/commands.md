# Commands, and who runs them

`F=/opt/fafnir/.venv/bin/fafnir` as `sudo -u fafnir …` (the sudo rule names the
absolute path; fafnir-dba, "Check the environment"). `H=/usr/local/sbin/fu-host`,
called by that path **without** `sudo` (it runs itself again through its own
sudoers line). It is `fafnir-host fu`: the same wrapper, which also runs norn,
dismal, keyed fafnir commands, a night and a deploy (`/usr/local/sbin/fafnir-host`,
`$G` below). Never call
`/opt/fu/.venv/bin/fu` against the warehouse yourself: you have neither the DSN nor
the folders, and `fu-host` holds the lock and the memory cap.

The levels are rule 3's (ADR 0010, amendment 2026-12-21). **A** is yours; **B** runs
once the owner has authorized that item after seeing its dry run; **C** likewise,
one purge at a time and never inside a plan; **D** is the operator's. Your
permission hook sorts them (ADR 0010, amendment 2026-12-21 (2)): A runs, B and C
ask, and that prompt is where the owner gives the authorization.

| Command | Changes | Level |
|---|---|---|
| `$F factor status [--json]` | nothing | A |
| `$F factor nightly --dry-run [--today D] [--json]` | nothing (no summary written) | A |
| `$F factor runs [--model M] [--since D] [--json]` | nothing | A |
| `$F factor verify` | nothing (reads every byte) | A |
| `duk factor models \| returns \| diagnostics …` | nothing | A |
| `$H --show VERB …` | nothing: prints the command it would run, and whether the clock or the lock would stop it | A |
| `$G night factors` (re-run a night) | computes and loads the missing sessions | A, after `factor nightly --dry-run` shows the plan |
| `$H compute --model-file M --from D --to D` | a research run in `<artifact_dir>/research/` (never loaded) | A, at most 2 calendar years |
| `$H backfill --model-file M --from D --to D [--chunk C]` | artifacts: a published version's in `<artifact_dir>`, a draft's in `research/` | A, at most 2 calendar years |
| `$H diagnose RUN_ID [--research]` | nothing in the warehouse | A |
| `$H stage-model FILE` | copies `/opt/fu/models/FILE` to `<artifact_dir>/models/`; never replaces a staged file | A |
| `$H export FILE` | writes `<artifact_dir>/models/<stem>.registry.json` | A |
| `$F factor load <artifact> --dry-run` | nothing | A |
| `$F factor load <artifact>` | promotes a run | A for a night, a gap, or a **published, non-production** version's runs over at most 2 calendar years, after its dry run; B for a full history; never a draft's |
| `$F factor verify --repair` | finishes renames, removes stale staging | A, after `verify` names the problem |
| `$F factor verify --prune-superseded` | deletes superseded files past retention | the nightly; A only on disk pressure, after `verify` |
| `$H publish FILE --dry-run` | nothing | A |
| `$H publish FILE --yes` | publishes the staged file: immutable from then on | **B** |
| `$F factor registry sync <file> [--dry-run]` | publishes definitions and versions in fafnir (frozen there) | **B** (the dry run is A) |
| `$H backfill-history --model-file M --from D --to D` | a version's full history | **B** (M9's rule) |
| `$H backfill-history --recompute --model-file M --from D --to D` (fu 0.30.0) | the years from D again, after a repair of their inputs, as new runs beside the old; every later run, the nightly's too, continues from them. Resume it without `--recompute` | **B**, whatever the range; load every chunk in date order before the next night |
| `$F factor promote … --yes` | makes a version production; undone by promoting the previous version | **B** |
| `$F db migrate` | the schema | **B**, one migration, once a dump newer than the last night exists; **D** if it needs a superuser |
| `$F factor purge … --yes` | deletes a version's files; cannot be undone | **C** |
| `$G deploy fu\|fafnir vX.Y.Z` (a released tag; `$G --show deploy …` first) | what the nightly computes | **B**; a migration it needs is a second B |
| editing `[factor]` settings or the maps | what the nightly computes | **D** |
| installing or changing `fafnir-host`, `fu-host`, the hook, `/etc/fafnir/fafnir-host.toml`, sudoers, your settings | your own access | **D** |

## Publishing a version (level B)

Once the owner has authorized publishing `NAME` version `V` (model file `MF`, e.g.
`us_equity_v1-4.json`, in the deployed fu's `models/`):

```bash
$H stage-model MF                      # A: the draft, copied beside fafnir's files
$H publish MF --dry-run                # A: show it
# the rehearsal: the same two steps on the repository's file, in your own scratch
# directory, never synced or loaded
mkdir -p ~/rehearsal && cp /opt/fu/models/MF ~/rehearsal/ && /opt/fu/.venv/bin/fu --format json model publish ~/rehearsal/MF --yes
/opt/fu/.venv/bin/fu --format json registry export --model-file ~/rehearsal/MF \
  --sic-map /opt/fu/maps/siccodes49.txt --industry-map /opt/fu/maps/industry_map.csv \
  --out ~/rehearsal/R                   # the maps fu-host uses: its --show prints them
$H publish MF --yes                    # B
$H export MF                           # writes <artifact_dir>/models/<stem>.registry.json
sha256sum <artifact_dir>/models/MF <artifact_dir>/models/<stem>.registry.json ~/rehearsal/*
# the two pairs must agree; any difference stops the plan
sudo -u fafnir $F factor registry sync <artifact_dir>/models/<stem>.registry.json --dry-run
sudo -u fafnir $F factor registry sync <artifact_dir>/models/<stem>.registry.json
```

Then the published file and registry file go to fu's `models/` in a pull request,
byte for byte (fu's `docs/runbooks/new-model-version.md`).

Never: `--force` of any kind; editing or deleting anything under `store_dir` or a
`factor.*` row; editing an artifact before a load; lowering `nightly_min_bar_share`
or a diagnostic threshold to make a night pass.
