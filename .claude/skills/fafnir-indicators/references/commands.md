# Indicator commands, and who runs them

`F=/opt/fafnir/.venv/bin/fafnir`, run as `sudo -u fafnir $F …` (fafnir-dba: the
absolute path, never the bare name). A command that needs the FRED key runs as
`$H fafnir …`, `H=/usr/local/sbin/fafnir-host`, called **without** sudo: it runs
the same CLI as `fafnir` with `/etc/fafnir/fafnir.env` loaded by systemd, the way
the units run it. Levels: ADR 0010, amendments 2026-12-21 (SKILL.md rule 3).

| Command | Writes | Needs the FRED key | Level |
|---|---|---|---|
| `indicators report [--night D] [--format json]` | nothing | no | yours |
| `indicators status [--format json]` | nothing | no | yours |
| `indicators sync --dry-run [--format json]` | nothing | no | yours |
| `indicators replay [--series …]` | nothing | no | yours |
| `indicators pilot-review [--series …]` | nothing | no | yours |
| `indicators catalogue --check` | nothing | no | yours |
| `dq run --indicators-only` | dorq's shadow file and its run row | no | yours (routine) |
| `dq recheck --check indicator_… [--dry-run]` | closes flags that no longer hold | no | yours (routine), dry run first |
| `dq accept … --check indicator_…` | closes with a note, keeps the record | no | **B** (the owner authorizes it after the dry run; evidence in the note) |
| `$H fafnir ingest indicators [--series …] [--dry-run]` | vintages, landing, a run row | **yes** | yours (routine), dry run first |
| `$H fafnir indicators calendar --start D --end D [--dry-run]` | release dates | **yes** | yours (routine) |
| `$H fafnir indicators measure-lags --series …` | nothing | **yes** | yours |
| `$H fafnir indicators backfill --series … [--dry-run]` | vintages, landing, a run row | **yes** | the dry run yours; the run **B** |
| `indicators sync --yes --pr N --reason … --authorised-by "…"` | registry, events | no | **B**: the owner's authorisation for that change, quoted (rule 2) |
| `indicators add / retire / reclassify … --yes` | registry, events | no | as sync |
| `indicators nber-sync --yes --pr N --reason …` | NBER turn dates | no | **B** |
| `indicators purge CODE --confirm CODE --yes` | deletes a retired series' data | no | **C**, alone, after a fresh dump |
| `$H dismal fred\|bls\|bea …` | nothing (dismal reads the source) | **yes** | yours |
| `$H fu regime new --version V --out FILE [--from FILE] [--set K=V] [--dry-run]` | a draft model file in `<regime_artifact_dir>/models/` | no | yours |
| `$H fu regime compute --model-file FILE --as-of D` | a research run (never loaded) | no | yours |
| `$H fu regime backfill --model-file FILE --from D --to D` (≤ 2 calendar years) | a draft's: research runs; a published version's: runs fafnir loads | no | yours |
| `$H fu regime backfill-history --model-file FILE --from D --to D` | as backfill, any length | no | **B** |
| `$H fu regime evaluate --model-file FILE --out LABEL [--nber USREC] [--level X] [--confirm-months N]` | the review report, `research/evaluations/LABEL.md` | no | yours |
| `$H fu regime publish FILE --dry-run` / `--yes` | marks the file published | no | the dry run yours; `--yes` the **owner's** decision (fu ADR 0012 §18) |

Write each keyed command's output to a file you can read and `tail` it; never pipe
it through `head` (fafnir-dba rule 11):

```bash
H=/usr/local/sbin/fafnir-host; O=~/runs/$(date -u +%F)
mkdir -p $O; $H fafnir ingest indicators --series PAYEMS --dry-run > $O/ingest.dry.txt 2>&1
echo "exit $?" >> $O/ingest.dry.txt
```

## The regime model's first version (fu#22, #350)

`fafnir-host fu regime …` (3.88.0) runs fu's regime commands as `fafnir` with fu's
DSN, under the backfill lock and the clock for the runs. Model files live in
`<regime_artifact_dir>/models/` (default `/mnt/fafnir-data/regime-artifacts`, the
`[regime] artifact_dir` the nightly loads from; the operator creates it with the
agent's read ACL). A draft's runs go to its own folder,
`research/runs/<file>/`, because `fu regime evaluate` refuses a folder holding
another version's runs. The order: `regime new` (the draft) → `regime
backfill-history` over the evaluation window (B) → `regime evaluate` → the owner
reads the report and runs, or authorizes, `regime publish FILE --yes` → a
published version's `backfill-history` into the folder fafnir loads, then `fafnir
regime load` each artifact, oldest first (operations.md, "The first run"). A
`--set` change after a review is a new file (`regime new --from`), never an edit.

## Exit codes

- `ingest indicators`: 0 every series loaded; 1 a series failed; 75 every failure was
  the source being unreachable (FRED down: the next night retries).
- `indicators calendar`: 1 if a release failed.
- `indicators composite update`: 0 when it stored, or found nothing to compute (no
  composite registered, or no new vintage); 1 when a composite was refused (a
  membership change, an unregistered composite named with `--composite`).
- `indicators sync`: 0 when the registry matches the file afterwards; 1 when anything
  was refused or is registered but not in the file; 2 on a usage error.
- `indicators replay`: 0 when every series matches.
- `measure-lags`: 0 every series got a lag rule and bounds; 1 otherwise; 75 FRED
  unreachable.
- `report`, `status` and `pilot-review` exit 0 whatever they find.

## Re-running a night

The nightly's indicator steps (EI-9, `scripts/daily_update.sh` after `ingest rates`;
the composite update since 3.69.0, a no-op until a composite is registered):

```bash
fafnir indicators calendar --start <35 days ago> --end <400 days ahead>   # UTC dates
fafnir ingest indicators                                                  # every active series
fafnir indicators composite update                                        # the composites (3.69.0)
```

Neither can stop the night. A failed series reloads the next night from its
watermark, so a re-run by hand is for a failure the owner wants closed today. It is
routine recovery and yours: the commands above through `$H fafnir`, `--dry-run`
first, with what it should show (the series that failed, the new vintages expected
from the calendar's releases), then the real run.

Afterwards, check `indicators report --night <today>` and the run rows
(`ops.ingestion_run`, `source = 'dismal'`).

## A backfill

Level B (rule 3). Prepare it and show the owner:
1. `$H fafnir indicators backfill --series … --dry-run`;
2. the expected rows: the dry run's count, checked against the full-vintage
   documents if any are saved;
3. the real command, which you run once the owner authorizes it;
4. what follows it:
   - a second `ingest indicators --series …` that must add 0;
   - `indicators replay --series …` that must match;
   - `dq run --indicators-only` for dorq's shadow;
   - the SQL checks with the next `dq run`.

Record the owner's confirmation of a production backfill on its issue.
