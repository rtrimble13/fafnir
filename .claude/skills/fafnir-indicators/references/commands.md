# Indicator commands, and who runs them

`F=/opt/fafnir/.venv/bin/fafnir`, run as `sudo -u fafnir $F …` (fafnir-dba: the
absolute path, never the bare name).

| Command | Writes | Needs the FRED key | Whose |
|---|---|---|---|
| `indicators report [--night D] [--format json]` | nothing | no | yours |
| `indicators status [--format json]` | nothing | no | yours |
| `indicators sync --dry-run [--format json]` | nothing | no | yours |
| `indicators replay [--series …]` | nothing | no | yours |
| `indicators pilot-review [--series …]` | nothing | no | yours |
| `indicators catalogue --check` | nothing | no | yours |
| `dq run --indicators-only` | dorq's shadow file and its run row | no | yours (shadow) |
| `dq recheck --check indicator_… [--dry-run]` | closes flags that no longer hold | no | yours, dry run first |
| `dq accept … --check indicator_…` | closes with a note, keeps the record | no | yours, dry run first, evidence in the note |
| `ingest indicators [--series …] [--dry-run]` | vintages, landing, a run row | **yes** | operator (a dry run too: it asks dismal) |
| `indicators calendar --start D --end D [--dry-run]` | release dates | **yes** | operator |
| `indicators measure-lags --series …` | nothing | **yes** | operator (writes nothing, but asks dismal) |
| `indicators backfill --series … [--dry-run]` | vintages, landing, a run row | **yes** | operator, always |
| `indicators sync --yes --pr N --reason … --authorised-by "…"` | registry, events | no | yours **only** with the owner's authorisation for that change |
| `indicators add / retire / reclassify … --yes` | registry, events | no | as sync |
| `indicators nber-sync --yes --pr N --reason …` | NBER turn dates | no | operator, or yours with the owner's authorisation |
| `indicators purge CODE --confirm CODE --yes` | deletes a retired series' data | no | operator, after a fresh dump |

## The keyed one-line form

The fafnir CLI does not load `/etc/fafnir/fafnir.env`, and the `claude` user cannot
read it. The operator runs a keyed command with the key exported to the `fafnir`
user and nothing else, writing to a directory you can read:

```bash
sudo bash -c 'set -a; . /etc/fafnir/fafnir.env; set +a; export FRED_TIMEOUT=300; cd /;
  F="sudo -u fafnir -H --preserve-env=FRED_API_KEY,FRED_TIMEOUT /opt/fafnir/.venv/bin/fafnir";
  O=<a directory you can read>;
  $F ingest indicators --series PAYEMS --dry-run > $O/ingest.dry.txt 2>&1; echo "exit $? $(date -u +%FT%TZ)" >> $O/exits.txt'
```

Give it to the operator on one line, with the output file names. Read the files and
`exits.txt` when they say it ran.
- Never ask for a wrapper script or a sudoers change to run it yourself.
- Never pipe it through `head`: fafnir-dba rule 11.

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
watermark, so a re-run by hand is for a failure the operator wants closed today.
Prepare it:
1. the two commands in the keyed form, with `--dry-run` first;
2. what the dry run should show: the series that failed, the new vintages expected
   from the calendar's releases;
3. then the real run.

Afterwards, check `indicators report --night <today>` and the run rows
(`ops.ingestion_run`, `source = 'dismal'`).

## A backfill

Prepared, never run (rule 3). Give the operator:
1. `indicators backfill --series … --dry-run` in the keyed form;
2. the expected rows: the dry run's count, checked against the full-vintage
   documents if any are saved;
3. the real command;
4. what follows it:
   - a second `ingest indicators --series …` that must add 0;
   - `indicators replay --series …` that must match;
   - `dq run --indicators-only` for dorq's shadow;
   - the SQL checks with the next `dq run`.

Record the owner's confirmation of a production backfill on its issue.
