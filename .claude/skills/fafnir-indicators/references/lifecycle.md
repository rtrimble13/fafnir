# Add, retire, reclassify, purge

The full rules are in
[operations.md › `fafnir indicators sync`](../../../../doc/operations.md#fafnir-indicators-sync)
and the sections after it. The sequence is always the same:

1. **The evidence.**
   - For a new FRED series: `fafnir-host fafnir indicators measure-lags --series
     CODE`. It is keyed, so it runs through the wrapper, and it writes nothing. Its proposed lag rule, bounds,
     release, units and seasonal adjustment come with their evidence as comments.
     A line marked `REVIEW` or `NOT PROPOSED` goes to the owner.
   - For a retirement: the source's notice that the series stopped.
   - For a reclassification: the classification evidence.
2. **The file.** Edit `doc/indicators/inventory.toml` on a branch, regenerate the
   catalogue (`indicators catalogue`), check it (`catalogue --check`) and open a pull
   request. The owner reviews and merges it.
3. **The dry run.** After the merge and deploy: `indicators sync --dry-run` (and
   `--format json`). It must show exactly the change the pull request made.
   - A series is applied whole or not at all.
   - An active series without a lag rule (fetched series only) or without bounds is
     refused.
4. **The authorisation.** Ask the owner to authorise the sync of that change. Quote
   their words in `--authorised-by` exactly as given.
5. **The sync.** `indicators sync --yes --pr N --reason "…" --authorised-by "…"`. Then
   `indicators status` (in sync) and the new rows of `core.indicator_event`: one per
   change, carrying the authorisation, the pull request and the inventory commit.
6. **The data.**
   - A new series gets its history by a backfill, level B: the owner authorizes it (commands.md).
   - A retired series stops loading from its date; its history stays.

## What each change is in the file

- **Add**: a new entry with identity, tier, panel, units, seasonal adjustment,
  `release_id`, `lag_rule_days` and `bounds`. A derived series needs no lag rule.
- **Retire**: `retired_from = YYYY-MM-DD`. A retirement is not moved once made.
- **Reactivate**: replace `retired_from` with `active_from`, a later date.
- **Reclassify**: change `panel` (or `canonical`, or the `empirical` evidence) and set
  `classification_from`, a date after the record in force.
- **Never**: removing an entry (a registered series missing from the file is reported
  and refused; retire it instead), changing identity, or reusing a purged code.

## Purge

Deletes a retired series and everything stored for it; the events stay. It is level C:
authorized alone, one purge at a time. Prepare it and show the owner:
1. a fresh dump (`scripts/backup_dump.sh`), taken after the series' last write;
2. `indicators purge CODE --confirm CODE --dry-run`;
3. the real command with `--yes --reason`, which you run once the owner authorizes it.

It refuses while another series takes the code as an input, or without a qualifying
dump.
