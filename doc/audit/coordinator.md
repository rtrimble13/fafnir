# Running an audit cycle: the coordinator's runbook

The procedure for the session that **coordinates** a dorq audit cycle
([dorq.md](../dorq.md#the-audit-the-cutover-gate-de-03-de-04),
[plans/dorq-efficacy.md](../plans/dorq-efficacy.md), #267). Follow it step by step.
It records what Phase 1 (cycles `2026-11-30-*` and `2026-12-01-bars`) settled; the
decisions behind it are the plan's decisions 9 and 10.

**The coordinator never judges.** A session that has seen the flag queue, a shadow
file or `ops.dq_audit_item.engines` knows what the engines said. It picks the night,
draws, fetches the outside sources, briefs the verifiers, rules where the brief is
ambiguous, imports and runs the gate. Every verdict comes from a fresh agent that saw
only the worksheet (or packs), the brief and outside sources.

```bash
F="sudo -u fafnir /opt/fafnir/.venv/bin/fafnir"
```

## 1. Before anything

- Read the plan, this file and the brief(s) for the domain:
  [verifier-bars.md](verifier-bars.md), [verifier-statements.md](verifier-statements.md).
- Know what is deployed: `$F --version`, `git -C /opt/fafnir describe --tags`. The
  briefs the verifiers get are the deployed copies under `/opt/fafnir/doc/audit/`.
- Work on disk (`~/<cycle-dir>`), not in a tmpfs scratchpad: packs and caches run to
  hundreds of megabytes on a 3.8 GB host.

## 2. Choose the night

Draw from the newest night run by the dorq and fafnir under test, **the morning after
its shadow lands** (the bars and statements shadows finish about 05:30-05:45 UTC).
The night must be **ordinary**:

- its run's backfill pass took few securities (`params.backfill.securities` on the
  bars run; tens, not the 54 of 2026-12-01). A night after a repair day (a `vendor
  correct`, `vendor mint-*`, bulk `prices`/`actions` overrides) puts that day's
  messiest histories in the frame and says little about an ordinary night. From
  fafnir 3.51.0 (DE-24) the pass also takes the securities whose older bars the
  vendor revised that night (`params.backfill.reasons.loaded`), which every night
  has. Read the repair-day test on `params.backfill.deliberate`, the securities
  rewritten by an operator, a correction or a merge, or minted; a large `loaded`
  count alone is the vendor's ordinary revision (73,392 bars on night 12-11, which
  stayed ordinary). Whether such a night is ordinary is the operator's to rule on
  the first cycle that meets one;
- its run succeeded, recorded `fafnir_version`, and was not `--full`;
- **the night's load finished.** `fafnir-dq` and the dorq shadow run on their own
  timers, so they judge a partial warehouse when `fafnir-daily` fails mid-load (night
  2026-12-02: OOM-killed inside the Sharadar price load, 12-02 bars for 1 of 5,826
  ETFs; its cycle was drawn and later withdrawn). Before drawing, check that the daily
  run that preceded the shadow succeeded and that no Sharadar run of that night is left
  `started`:

  ```bash
  systemctl show fafnir-daily.service -p Result -p ExecMainStartTimestamp -p ExecMainExitTimestamp
  ```

  ```sql
  SELECT ingestion_run_id, endpoint, status FROM ops.ingestion_run
   WHERE source = 'sharadar' AND started_at > :run_start - interval '3 hours'
     AND started_at < :run_start AND status <> 'success';
  ```

  `Result=success` and no rows, or the night is not ordinary. **For a bars draw, a
  failed Sharadar `fundamentals:*` run does not count** (operator, 2026-12-11): the
  bars shadow reads no statements, and its bars loaded whole (night 2026-12-10, run
  1992, a duplicate key fixed in #408). A statements draw still needs it to succeed;
- the bars cycles you will pool are consecutive nights of one dorq version.

```sql
SELECT ingestion_run_id, endpoint, status, started_at,
       params->>'since' AS since, params->>'full' AS full,
       params->'backfill'->>'securities' AS backfilled,
       params->'backfill'->>'deliberate' AS deliberate,
       params->'backfill'->'reasons' AS reasons,
       params->>'dorq_version' AS dorq, params->>'fafnir_version' AS fafnir
  FROM ops.ingestion_run
 WHERE source = 'dorq' AND started_at > now() - interval '2 days'
 ORDER BY ingestion_run_id;
```

If the night is not ordinary, skip it and say why in the next cycle's note.
If that is found only after the cycle was drawn, withdraw it: its labels stay, and
the pool steps over it, naming it and the reason.

```bash
$F dq audit withdraw <cycle> -m "<why the night was not ordinary>" --dry-run
$F dq audit withdraw <cycle> -m "<why the night was not ordinary>"
```

**Nothing may have changed since the shadow.** Before drawing, confirm that no flag was
resolved or accepted, no override made or revoked, and no load ran after the night's
dorq run started:

```sql
SELECT 'resolved', count(*) FROM ops.data_quality_flag WHERE resolved_at > :run_start
UNION ALL SELECT 'accepted', count(*) FROM ops.data_quality_flag WHERE accepted_at > :run_start
UNION ALL SELECT 'override', count(*) FROM ops.operator_override WHERE created_at > :run_start
UNION ALL SELECT 'revoked', count(*) FROM ops.operator_override WHERE revoked_at > :run_start
UNION ALL SELECT 'loads', count(*) FROM ops.ingestion_run
           WHERE started_at > :run_start AND source <> 'dorq';
```

All zero, or the cycle's snapshot no longer matches what dorq judged.

## 3. Draw

Cycle id `<night>-bars` / `<night>-st`, seed `MMDD` of the night, targets as Phase 1:

```bash
$F dq sample --domain bars --cycle 2026-12-02-bars --night 2026-12-02 --seed 1202 \
   --random 60 --per-check 15 --dry-run > bars.dry.txt
$F dq sample --domain bars --cycle 2026-12-02-bars --night 2026-12-02 --seed 1202 \
   --random 60 --per-check 15 > bars.real.txt
# statements: --domain statements --cycle <night>-st --random 50 --per-check 8
```

The real draw must print the same strata and counts as the dry run. Aim for at least
about 150 units. Never re-draw a stored cycle with another seed: a new cycle needs a
new id and a note.

**The freeze starts now.** No `dq accept`, `dq resolve`, repair or override on a drawn
unit until its cycle's verdicts and second verdicts are imported. Defects the
verifiers find on the way are written down and acted on after the freeze.

## 4. Worksheets and packs

```bash
$F dq audit worksheet <cycle> > ws.jsonl
$F dq audit worksheet <cycle> --second > ws2.jsonl
python3 -I /opt/fafnir/scripts/audit/fetch_bars.py ws.jsonl packs/bars   # Yahoo + Nasdaq
python3 -I /opt/fafnir/scripts/audit/fetch_events.py packs/bars          # splits/divs since
python3 -I /opt/fafnir/scripts/audit/fetch_st.py ws.jsonl packs/st sec-cache  # EDGAR
```

The fetchers read nothing from the warehouse and send a generic User-Agent (EDGAR: a
placeholder contact, as SEC asks). **No personal data goes in any outside request.**
Run them in the background; the bars fetch takes about 15 minutes for 200 items.
Count the packs with no source and say so.

## 5. Verifiers

**The second verifier first.** Copy `ws2.jsonl` and the brief into a directory
outside the coordinator's working tree (`~/<cycle>-second/`). Launch one fresh agent
on it; it fetches its own sources and reads nothing the first pass writes.

**Primaries** once the packs are done: fresh agents, about 50 items each, in parallel.
Each prompt gives exactly:

1. the deployed brief, and the cycle's rulings file if there is one (section 6);
2. its pack list, and its output path (`verdicts/<domain>-N.jsonl`) and work directory;
3. the format: one JSON line per item, in item order (`item`, `verdict`, `kind`,
   `source`, `value`, `note`, optional `first`/`last`; statements also `line_items`);
4. the prohibitions: no `fafnir` CLI, no fafnir MCP tools, no SQL or `psql`; no file
   but the ones named and its own work files (no other verdicts, the second's
   directory, memory, shadow or flag files);
5. outside sources only, fetched with the generic User-Agent, about a second apart,
   never getting around bot protection; `unverifiable` when the brief's rules cannot
   be met;
6. a request to report, at the end, every place it read the brief two ways.

Give the coordinator's own reasoning about any unit to no verifier.

## 6. Rulings

When verifiers read the brief two ways (they say so in their reports, or batches
treat one case differently), **rule before importing**:

- Write the ruling in the cycle's rulings file (`RULES-<cycle>.md`), following the
  brief's wording. Where the evidence is one-sided, prefer `unverifiable` to `error`
  or `correct`: a label is ground truth, and one source cannot settle a disagreement.
- Apply it to every batch. Find the units it affects from the verifiers' own notes
  and verdicts, and send them to **one fresh agent** with the brief, the rulings and
  their packs. **Never change a verdict yourself.** Replace those lines with its
  verdicts before importing.
- Put the ruling into the brief by a pull request before the next cycle, and tell the
  operator. Until the PR is deployed, give later verifiers the rulings file too.

Rulings decided so far are in the briefs, each dated with the cycle it came from.

## 7. Validate and import

Merge the batch files and check, with a script: one line per worksheet item, in item
order; every verdict `error`, `correct` or `unverifiable`; every non-unverifiable
verdict has `kind`, `source` and `value`. Then:

```bash
$F dq audit verdicts <cycle> - --by claude --dry-run < verdicts-final.jsonl
$F dq audit verdicts <cycle> - --by claude < verdicts-final.jsonl
$F dq audit verdicts <cycle> - --second --by claude-second --dry-run < second.jsonl
$F dq audit verdicts <cycle> - --second --by claude-second < second.jsonl
$F dq audit list
```

Check in SQL that the labels committed:

```sql
SELECT class, count(*), bool_and(verified), min(label_id), max(label_id)
  FROM ops.dq_label WHERE sample_id = '<cycle>' AND revoked_at IS NULL GROUP BY 1;
```

The second verification must agree on at least 90% of the units both judged. Below
it, the cycle is not usable until the units named are re-verified by a fresh agent,
which gets the blind worksheet rows, the brief and the cycle's rulings. Store a new
first verdict with `--replace`; a new second verdict is sent again with `--second`
alone (`--replace` is refused there) and overwrites the stored one, so keep the first
file. Report the agreement at each stage. The freeze ends once both imports are
verified.

## 8. The gate

```bash
$F dq compare --audit <st-cycle>                                   # statements
$F dq compare --audit <bars-1> --audit <bars-2> --audit <bars-3> --pool   # bars
```

- **The verdict is on the night's scope** (decision 9): the run's window and the
  histories its backfill pass took. The report counts the judged units outside it
  and ends with the gate on every unit, for information. Report both, and never
  present the whole-frame numbers as the verdict.
- **Bars pool** the recall line over consecutive cycles of one dorq version
  (about 100 confirmed errors in scope). Statements are judged per cycle.
- Read **strict** precision (the code names the fault) as the bar. Give **fault**
  precision beside it (`--json`): the gap between them is how often a report found a
  real error under another code.
- The recall line is on the **flagged** units (decided 2026-12-11, #267). An error
  among the units drawn only from `none:random` or `none:near` is missed by both
  engines by construction: the gate counts it in the unit line and prints it in the
  blind-spot rate, out of the line. Report the blind spot each cycle, with its
  biggest class, as a measure, never as a comparison.
- **Phase 1 closes** when the pooled recall line is decided: its lower bound above 0
  (met) or its upper bound below 0 (failed), with every cycle on one dorq version,
  ordinary nights, and second agreement of 90% or more. Tell the operator when it is.

**Report**: draft the #267 comment (cycles, units, verdicts, the gate lines, the
scope, what was ruled, the side findings) and **ask the operator before posting**. On
statements, give the errors with and without the units whose only fault is
`cash_and_equivalents` (owner, 2026-12-31); the gate itself is not changed.
Then record the cycle in the plan's status table.

## 9. After the freeze

Hand the side findings to triage (the fafnir-dba skill): each is a defect a verifier
found on an outside source, with the source in its label's note.
