# Automations: the nightly job, its budgets, and what may be changed

## What runs, and why the order is load-bearing

Three scheduled jobs, one after the other, after US settlement. All are
incremental and idempotent — a missed day is caught up on the next run.

1. **The daily load**, `fafnir-daily` (`scripts/daily_update.sh`, `daily.log`).
   It runs one of two nights, by `[general] primary_price_vendor` (#111); the log's
   first line names it (`primary vendor: sharadar`), and `fafnir status` prints
   `Primary    : sharadar (FMP secondary on)`. Sharadar mode has run since the
   cutover (2026-10-22); FMP mode is the rollback, and the code default:

   ```
   ensure-horizon → ingest symbol-changes → ingest securities → ingest tracked
     → ingest delisted → ingest prices → vendor link --new → ingest actions
     → adjust --changed → ingest rates → ingest classification --nightly
     → ingest attribute-snapshot → ingest short-interest → factor verify --prune-superseded --quick → db refresh-marts → status
   ```

   Sharadar mode, from the cutover:

   ```
   ensure-horizon → ingest sharadar → ingest fundamentals
     → [fmp_secondary] ingest tracked, prices, actions --allow-secondary → adjust --changed
     → ingest rates → ingest tips → ingest indicators → ingest tips-estimates
     → ingest classification --nightly → ingest attribute-snapshot → ingest short-interest
     → factor verify --prune-superseded --quick → db refresh-marts → status
   ```

   `ingest rates` (0050, ADR 0027) loads the Treasury rates from FRED through the
   `dismal` command, in either mode. It is `upkeep`-wrapped: a missing key, a
   missing `dismal` or a FRED outage warns and never costs the night its marts.
   Its run is `ops.ingestion_run` with `source = 'fred'`, `endpoint = 'rates'`.
   `ingest tips` (0078, ADR 0046) reads Treasury's Fiscal Data API for new TIPS
   auctions and, on the night of a CPI release, the next month's reference CPI. Its run
   is `source = 'fiscaldata'`, `endpoint = 'tips'`. `ingest tips-estimates` reads the
   Federal Reserve Board's real yield curve and the real yields `ingest indicators` has
   just loaded, and estimates a price for every TIPS. Its run is `source = 'fedcurve'`,
   `endpoint = 'tips-estimates'`; a night that adds one day writes about 55 rows, and the
   night after the Fed posts a week, about 300. Both `upkeep`-wrapped.
   `ingest classification --nightly` (0052, ADR 0028) reads the day's SEC EDGAR
   index and the headers of new filings by known CIKs, then rebuilds those
   securities' SIC intervals. `upkeep`-wrapped too: a missing `[edgar] user_agent`
   or an EDGAR outage warns. Its run is `ops.ingestion_run` with
   `source = 'edgar'`, `endpoint = 'daily-index'`.
   `ingest attribute-snapshot` (0054, ADR 0030) records each security's exchange,
   vendor category, trading currency and fund and ETF flags where they changed: the
   only history those attributes will ever have. `upkeep`-wrapped: a failure warns,
   and `attribute_snapshot_stale` flags a snapshot stopped for over four days. Its
   run is `ops.ingestion_run` with `source = 'fafnir'`,
   `endpoint = 'attribute-snapshot'`.
   `ingest short-interest` (0077, factor library FL-0) archives FINRA's twice-monthly
   short interest files; on most nights it finds nothing new. `upkeep`-wrapped: FINRA
   being down warns, and `short_interest_missing` flags a file over ten days late. Its
   run is `ops.ingestion_run` with `source = 'finra'`, `endpoint = 'short-interest'`.
   `factor verify --prune-superseded --quick` (M6, ADR 0026 §7) removes the factor
   store's files of runs superseded more than `[factor] artifact_retention_days`
   ago, and loaded run artifacts that old; it checks the store against
   `factor.partition` by row counts (no checksums). `upkeep`-wrapped: it exits 4
   when the store and its register disagree, the night goes on, and the dq run's
   `factor_store_register` flags it. It writes no `ops.ingestion_run` row. The
   factor run itself (`fu compute`, then `fafnir factor load`) is not in the
   nightly until milestone M10; a run is loaded by hand, and its load is
   `ops.ingestion_run` with `source = 'fu'`, `endpoint = 'factor_load'`.

   `ingest fundamentals` (#106) applies the SF1 delta `ingest sharadar` fetched, and
   `refresh-marts` then refreshes the factor panel. It is `upkeep`-wrapped: a
   fundamentals failure warns and never costs the night's prices.

2. **The factor step**, `fafnir-factors` (`scripts/factor_update.sh`, `factors.log`,
   22:50 ET, `After=fafnir-daily.service`, `Before=fafnir-dq.service`, `MemoryMax=2G`;
   ADR 0029 §3). `fafnir factor nightly`: fu compute for the production model's
   sessions after its last promoted one, up to the latest session whose price load
   is complete, then `factor load` and `fu diagnose`; the summary is
   `factor-nightly.json` beside the logs. It is the
   [fafnir-factors skill](../../fafnir-factors/SKILL.md)'s to triage. A failed
   factor step never touches the night's prices, and the DQ sweep still runs.

   **The regime step**, `fafnir-regime` (`scripts/regime_update.sh`, `regime.log`,
   22:50 ET, `After=fafnir-daily.service`, `Before=fafnir-dq.service`, `MemoryMax=1G`;
   ADR 0036 §4). `fafnir regime nightly`: `fu regime compute` for the published
   model in `[regime] model_file` as of each date its input composite's usable
   vintage changed after its last run, then `regime load`; the summary is
   `regime-nightly.json`. Most nights it computes nothing. Unset `model_file` is a
   no-op (exit 0). It is the
   [fafnir-indicators skill](../../fafnir-indicators/SKILL.md)'s to triage.

3. **DQ**, `fafnir-dq` (`scripts/run_dq_checks.sh`, `dq.log`): `dq run` (the SQL
   checks, the fundamentals checks since #102, then dorq per `[dq] engine`), then
   `dq list`. Its timer is 23:00 ET, but
   the unit is `After=fafnir-daily.service fafnir-factors.service
   fafnir-regime.service`, so it starts when the load, the factor step and the
   regime step end. A
   DQ failure (dorq exiting) does not mark the load failed.

   It is the night's **only** `dq run`. Up to v1.4.0 the daily ran one too, so
   there were two `dq-shadow` runs a night and the second, narrower one replaced
   the first's shadow file. One `dq-shadow` row in `ops.ingestion_run` a night,
   started after `fafnir-daily` ended, is the healthy shape.

   With `[dq] dorq_statements = true` the same `dq run` then runs dorq on the
   statements: their whole history, as of the night's session, into
   `<dorq_shadow_dir>/statements/<as-of>.jsonl` while `dorq_statements_shadow`
   holds (doc/dorq.md, *Statements*). That is a second dorq row a night, endpoint
   `dq-statements-shadow`, with its own watermark. Nothing removes a shadow night;
   `fafnir dq shadow-prune` plans which ones no audit cycle needs, and is an
   operator's `--delete` (doc/dorq.md, *Pruning the shadow directory*). Its params
   carry:
   - `reports`;
   - `bytes_out`, dorq's output;
   - `dorq_max_rss_mb`, dorq's peak memory.

   `dq.log` says `dorq statements <version> (as of <date>, <seconds> s, dorq peak
   <MB> MB)`. It judges a night once, as the bars do, and its failure is a `dq run`
   failure, not the load's. `fafnir status` shows its newest run under the `dorq`
   line.

   **A row left `started`, with no `finished_at`, is a run the kernel killed.** The
   first host night (2026-11-07, run 787) was OOM-killed this way, before #219's fix.
   Read `systemctl show fafnir-dq.service -p Result -p MemoryPeak` (`oom-kill`), not
   the journal. The run's working directory under `dorq_work_dir` is pruned by a
   later run, once it is 6 hours old.

   It runs after a failed load too. dorq then finds no session newer than the night
   it last judged, says so in `dq.log` and writes no run row, no file and no
   watermark. **No `dq-shadow` row after a failed daily is expected, not a second
   failure.** Before that guard, the 2026-10-31 night (Sharadar SFP 503) re-judged
   10-29 and replaced its shadow file. After the operator re-runs the load,
   `fafnir-dq` judges the new session as usual; `dq run --rerun` re-judges a night
   on purpose.

The first four are **universe maintenance** and their order is not arbitrary:

1. **`symbol-changes` first.** To the screener a renamed ticker is
   indistinguishable from a new listing. Run the security master first and it
   mints a *second* security for a company fafnir already holds, stranding its
   prices, actions and watermark on a ticker nothing will ever close.
2. **`securities`** re-reads the screener, so a security that listed today enters
   scope today. A new security has no watermark, so the price step pulls its full
   history on the same run.
3. **`tracked`** refreshes the declared universe (funds — no listing venue to be
   screened on). It goes *after* the security master because both write through
   the same upsert on the same key, and going second is what makes the declared
   `asset_type` and venue the ones that stand.
4. **`delisted`** marks what stopped trading *before* prices asks it for bars.

The three universe steps run through an `upkeep` wrapper: if one fails the job
warns and carries on to prices, rather than costing the night's data for every
symbol. Nothing is swallowed — the failure is still an `ops.ingestion_run` row
with `status = 'failed'`, which is why that query is on the monitoring list.

### The Sharadar night (`fafnir ingest sharadar`, #98)

The switch itself, with its checks, verification queries and rollback triggers, is
operations.md › *Cutover to Sharadar as primary* (#120). On the morning after a
cutover, run that section's verification; this one is for every night after.

From the cutover (`[general] primary_price_vendor = "sharadar"`, #125), one command
does universe, prices and actions for the securities Sharadar feeds, and
`daily_update.sh` runs it (#111). Before the cutover only `--dry-run` is allowed.

```
source sharadar-bulk --tables tickers,actions --force → source sharadar-delta
  → ingest sharadar-master → ingest sharadar-universe
  → ingest sharadar-prices --nightly → ingest sharadar-actions --backfill --gap-fill
  → source sharadar-prune
```

A failed step stops the night non-zero, and every step is safe to re-run. The one
exception is SF1's delta in step 2: a failure prints `!! fundamentals delta failed`
and the night goes on, since it feeds the fundamentals, not the prices.

**A Sharadar outage is retried.** When steps 1 or 2 stop on Sharadar's availability
(retries run out on 429/5xx, timeouts, dropped connections) the command exits 75 and
`daily_update.sh` runs it again: after 15 minutes, 30 minutes, then hourly, inside a
4 h window (`FAFNIR_RETRY_DELAYS`, `FAFNIR_RETRY_WINDOW`). So on a bad night:
- **Several failed `bulk:*`/`delta:*` runs** in `ops.ingestion_run` is one night
  retrying, not several failures.
- **A long `fafnir-daily`** (up to about 5 h) is that night waiting.
- **DQ and the dump** start after the final attempt.
- **A failed unit with exit status 75** means the vendor was still down at the end
  of the window. Probe it (an unauthenticated `curl -s -o /dev/null -w '%{http_code}'
  .../SFP?ticker=SPY` answers 200 when it is up) and have the operator re-run.
- **Exit status 1** is a fault, not an outage: read the run's `error_message` before
  anyone re-runs.

The night's runs are all `source = 'sharadar'`:

| Endpoint | Step | Read in `params` |
|---|---|---|
| `bulk:tickers`, `bulk:actions` | the whole-file downloads | `file_id`, `rows`, `superseded` |
| `delta:stocks`, `delta:funds` | SEP/SFP rows by `lastupdated` | `lastupdated.gte`, `rows`, `file_id`, `dates` (a year back is normal: the vendor restamps history it adjusts) |
| `delta:fundamentals` | SF1 rows by `lastupdated` (#106); `dates` are filing dates | as above. A failed one does not stop the night |
| `master:tickers`, `master:actions` | the vendor tables | |
| `universe` | renames, delistings, listings; fed rows held inactive (`inactive:flagged`, `inactive:open`, `inactive:resolved`) | the counts |
| `prune` | files nothing reads any more | `deleted` (by reason), `bytes_freed`, `kept`, `foreign`, `failed` |
| `prices:nightly` | the bars | `through` (last delta file applied per table), `counts` (`new`, `revised`, `unchanged`, `kept:<source>`), `by_date` |
| `actions` | splits and dividends | `skipped.near_existing` |

Diagnosing it:
- **No bars tonight.** Look for a `delta:*` run that failed, or one with `rows = 0`,
  which records no file. Then read `prices:nightly`'s `through`: the nightly reads
  the delta files after it, so a failed night is re-read the next.
- **`kept:fmp` is expected.** It means a security taken over from FMP keeps FMP's
  bars. To replace them, use `vendor correct`, never the nightly.
- **`revised` counts only material changes.** That is `vendor correct`'s price test,
  or volume beyond 1%. A history restamped after a split recovers to within rounding
  and stays `unchanged`.
- **FMP as secondary.** While `[general] fmp_secondary` is true (`fafnir config get
  fmp_secondary`), the night runs FMP's `tracked`, `prices` and `actions` with
  `--allow-secondary`, upkeep-wrapped. They load only what FMP still feeds: funds
  and unlinked securities (`repo.fmp_fed`). A failure there warns and does not
  stop the marts.
- **"`fafnir ingest prices` is FMP's, and ... primary_price_vendor is sharadar"**
  is the guard working: in Sharadar mode FMP's six loaders refuse without
  `--allow-secondary`. A cron line or runbook step that hits it is FMP's night
  trying to resume. Do not add the flag to make it pass; find out why it ran.
- **The fundamentals** (#106) come after `ingest sharadar`: `fafnir ingest
  fundamentals`, run `sharadar/fundamentals:nightly`, applies the SF1 deltas after
  its last `params.through`. Reading it:
  - **`No fundamentals backfill yet`** in `daily.log`, and no run: no backfill has
    finished, or a reset emptied the statements. The deltas wait; that is by design
    until `--backfill` runs (backfill.md, #92). A backfill that quarantined rows
    (`status = 'partial'`) has finished. Up to v3.0.1 it did not count, so the step
    waited after a backfill as well: check the last `fundamentals` run's status
    before re-running one.
  - **A failed `delta:fundamentals` run, or a failed `fundamentals:nightly`**: the
    night still loaded prices, and the next night re-reads from the same point. Two
    nights running is worth a look: the SF1 delta's error names its cause (a filter
    not applied, a repeated row, a date too full to read).
  - **The deltas the nightly counts as applied** are those up to its `through`, or
    up to the file the last *whole* backfill read (`params.whole = true`), if newer.
    `sharadar-prune` reads the same state, so an applied SF1 delta ages out after
    45 days and a pending one is kept.
  - **Timing.** `delta:fundamentals` and `fundamentals:nightly` durations, and the
    gap between the `Refreshed mart.*` log lines around `mart.fundamental_panel`.
    Past 15 minutes the panel gets its own timer (operations.md, *Fundamentals in
    the night*).
- **Rollback** is `vendor feed --vendor fmp --all-linked`, then the setting back to
  `"fmp"` (operations.md, "Primary vendor switch and rollback"). FMP resumes from
  its watermarks and never overwrites a Sharadar row.
- **The five dry runs before the cutover** are `fafnir ingest sharadar --dry-run`
  after FMP's night. Their price step reports per trade date `fmp_agrees`,
  `fmp_differs`, `new` and `fmp_only`. Read the night's own date; the differences
  are what #98 asks to have explained.

## Diagnosing a night

```sql
-- which step dominated the window
SELECT endpoint, status, started_at, finished_at - started_at AS duration,
       rows_inserted, rows_quarantined, bytes_downloaded
  FROM ops.ingestion_run
 WHERE started_at > current_date - 1 ORDER BY started_at;

-- what failed, recently
SELECT * FROM ops.ingestion_run WHERE status IN ('failed','partial')
 ORDER BY started_at DESC LIMIT 20;
```

Or via the tools: `ingestion_runs(since=…)` and `ingestion_runs(status="failed")`.

Host side — all read-only, safe to run freely:

```bash
scripts/monitor.sh                     # all ten sections; non-zero if any tripped
scripts/monitor.sh disk timers backups # or narrow it
scripts/monitor.sh --quiet             # only what tripped
systemctl list-timers 'fafnir-*'
journalctl -u fafnir-daily -n 200 --no-pager
fafnir status
```

`monitor.sh` sections: `status dq disk timers journal backups runs bandwidth sharadar slow`.
`bandwidth` is by vendor, and FMP's budget counts FMP's bytes alone. `sharadar`
shows the newest delta fetch, nightly load and file download, and the file ledger.
In Sharadar mode it warns when the last weeknight's `prices:nightly` did not
succeed.
It changes nothing, by design — it exists because these checks are spread across
the fafnir CLI, the OS and psql, which makes them easy to half-do at 8am.

### Vendor gaps in the nightly report

`scripts/collect_facts.sh` runs `fafnir source vendor-gaps` (reads only) into a
`VENDOR GAPS` section, and the morning email lists them with what is new since the
previous night. Each is a live security FMP stopped serving: in the nightly
universe, its last bar two or more sessions behind, its newest payload an
open-ended request that returned nothing newer, 95% of its venue ahead of it, and
not on the delisted feed. They are for an FMP ticket (an operator task), not for the
queue: their `stale` flags stay open (`references/dq-playbooks.md`, `stale`).

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir source vendor-gaps --json
```

### What the price load holds back

From v1.5.0 the nightly price load never overwrites a stored bar by more than
`[prices] restatement_max_ratio` (1.25, close) or `restatement_max_volume_ratio` (3):
it keeps the bar and flags `price_restatement_conflict`. A night with many is the
vendor restating, not the load failing; `ops.ingestion_run` stays `success`. An
explicit `ingest prices --from` re-fetch overwrites, records `params.restated` and
`restated_count`, and resolves the conflicts on its dates. A volume difference with
both sides at or below `restatement_min_volume` (100) is FMP rounding an odd lot to
a round lot: never a conflict; the stored volume is kept and counted in
`params.restatement_odd_lot_kept` (G7).

## The two budgets

**Bandwidth** — 50 GB/month on the FMP Professional plan, counted in FMP's bytes
alone (`source = 'fmp'`); Sharadar's downloads are their own:

```sql
SELECT date_trunc('month', started_at) AS m, source, sum(bytes_downloaded)
  FROM ops.ingestion_run GROUP BY 1, 2 ORDER BY 1, 2;
```

**Requests** — the actual constraint on the nightly window, and dominated by one
step. In FMP mode `ingest actions` *ships* in `symbol` mode: a full split and dividend
history for every active security, every night — ~16,000 requests and about an hour
to capture a few hundred changed rows. In Sharadar mode it runs as the secondary
(`--allow-secondary`), over what FMP still feeds: about 4,000 funds and unlinked
names (`repo.fmp_fed`). The alternative (`actions_mode = "auto"`,
ADR 0007) costs ~2 requests plus a first-load for anything newly minted and a 1/30
reconciliation slice.

**Never assume which mode is running.** The shipped default is not the deployed
setting: this warehouse has been on `auto` since 2026-09-01, and reading the mode
from this file instead of from the data nearly cost the most important finding of
the 2026-09-10 session. Read it from the run:

```sql
SELECT started_at, params->>'mode' AS mode
  FROM ops.ingestion_run
 WHERE job_name = 'corporate-actions'
 ORDER BY started_at DESC LIMIT 1;
```

Under `auto`, `corporate_action_drift` is the 30-night evaluation of that mode, and
its drift rate — about 2% of each nightly reconciliation slice — is an
operator-facing number, not queue noise. Report it as evidence, not as flags.

**You may run the probe. You may not flip the switch.**

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir source probe-actions   # 2 + 2N requests, writes nothing
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir source probe-fund <SYM>  # only if funds are held
```

Report the verdict. Only `calendar_complete` justifies the change, and the change
itself is an operator edit to `~/.fafnirrc` — on any other verdict the sweep
silently drops dividends, which is worse than an hour of requests. Then watch
`corporate_action_drift` for a full 30-night cycle; an empty queue after that is
the evidence the switch was right, and until then it is only a reasonable bet.

## Other maintenance

| Task | Command | Notes |
|---|---|---|
| Partitions & calendar horizon | `fafnir db ensure-horizon` | in the nightly; rolls automatically |
| Mart refresh | `fafnir db refresh-marts` | after any repair that changes core. Refreshes every view in `maintenance.MATVIEWS` (`mart.security_latest`, then since #100 `mart.fundamental_panel` and since #101 `mart.security_fundamentals_latest`), each committed on its own; since #96 a view that fails makes it exit non-zero naming the view (and fails the nightly), where it used to retry plainly and report success. The fundamentals views' first refresh after their migrations (0037, 0038) is plain, later ones concurrent |
| Re-adjust | `fafnir adjust [--symbol X]` | **also after a price reload** — dividend factors are valued against the prior raw close, so new prices change them |
| Reconciliation | `scripts/reconcile.sh AAPL,MSFT,SPY,BRK-B` → `fafnir source reconcile` | weekly (`fafnir-reconcile`, Sun 06:00 ET), the last 30 days of a sample; reports, never overwrites. Each date is judged by whose bar the warehouse holds: **DRIFT** when it is FMP's own and FMP now serves another, **DIFFERS** when it is Sharadar's and FMP disagrees; `vendor correct`'s dates and operator edits are expected. FMP serving nothing falls back to Sharadar's last 5 sessions. Exits non-zero only when nothing could be compared (#117) |
| Backups | `scripts/backup_dump.sh`, `backup_offsite.sh` | dump **every** schema, not a subset; then copy the factor store's published files to `<backup_dir>/factor-store/` once each (`--no-store` skips it), which `backup_offsite.sh` ships with the dumps. The copy keeps files the store pruned or purged |
| Sharadar bulk files | `fafnir source sharadar-bulk [--tables …] [--force]` | operator-run for SEP, SFP and SF1; the Sharadar night re-downloads TICKERS and ACTIONS. Downloads whole tables to `[sharadar] bulk_dir` (`<sha256>.csv.zip`) and records each in `landing.sharadar_file`; loads nothing into core. A table already on record is skipped unless `--force`. Runs are `source = sharadar`, `endpoint = bulk:<table>`. The files are **not** backed up (re-downloadable while subscribed) |
| Sharadar deltas | `fafnir source sharadar-delta [--tables SEP,SFP,SF1] [--since D]` | step 2 of the Sharadar night (SF1 since #106). Rows stamped `lastupdated` from the newest file's fetch day less 3 days, as `<sha256>.csv` with `kind = 'delta'`. A newly minted security reads every delta still on disk, from its link's start |
| SF1 statements | `fafnir ingest fundamentals [--backfill] [--symbols …] [--period …] [--dry-run]` | the nightly runs it after the Sharadar step (#106); `--backfill` is operator-run, and `scripts/backfill_fundamentals.sh` runs a re-run (a fresh SF1 file, the backfill, the marts, the report). `--backfill` reads the current SF1 full file; without it, the SF1 deltas since the last `sharadar/fundamentals:nightly` run (`params.through`), and nothing until a backfill has loaded the statements. Writes the three statement tables (versions on two timelines, ADR 0018), committed per vendor key; a re-run writes nothing. Runs are `source = sharadar`, `endpoint = fundamentals` or `fundamentals:nightly`. Flags: `fundamentals_*` |
| EDGAR classification backfill | `scripts/classification_backfill.sh start\|stop\|status\|log` | operator-run (sudo). A transient unit, `fafnir-classification-backfill`, runs `ingest classification --backfill` from the watermark (`edgar`/`filing-headers`) and then `--rebuild`; it interrupts itself (SIGINT) before the nightly, or within 20 s of a daily started by hand, and resumes after. While it runs, `ops.ingestion_run` shows `source = 'edgar'`, `endpoint = 'filing-headers'` at `started` with live counts; runs it interrupted end `failed` with `KeyboardInterrupt`, which is expected, not a fault. State and history in `/var/lib/fafnir/classification-backfill/`, log `/var/log/fafnir/classification-backfill.log`. Starting and stopping it are the operator's |
| Sharadar files on disk | `fafnir source sharadar-prune [--dry-run] [--keep-days N]` | step 7 of the Sharadar night. It keeps each table's current full file, the deltas the nightly has not applied, 45 days of applied ones, and superseded files for `[sharadar] keep_days` (7) plus the newest of each table, and the TICKERS file a kept SEP, SFP or SF1 full file was fetched with (#238). It deletes the rest, and a killed run's `.*.part` and `.sharadar-sort-*` after 24 hours. A deleted file's ledger row stays, `status = 'deleted'`. It refuses when a current file is missing from `bulk_dir`. `monitor.sh sharadar` warns past `FAFNIR_SHARADAR_WARN_GB` (8) |

On backups, the trap worth knowing: skipping `mart` because it is derived and
`meta` because it is "only bookkeeping" gives a restore that is not a working
warehouse. `meta.schema_migration` is what stops `fafnir db migrate` re-applying
everything, and without the `mart` views there is nothing for `refresh-marts` to
refresh.

## What you may and may not do

**May, freely** — every read: `monitor.sh`, `systemctl status`,
`list-timers`, `fafnir status`, `fafnir dq list`, `fafnir db status`,
`duk -S db …`, and all the MCP read tools.

**Not `journalctl`, despite the example above.** Reading another unit's journal
needs the `adm` or `systemd-journal` group and `claude` is in neither, so
`journalctl -u fafnir-daily` is a dead end rather than a permission to be asked
for. Use `ops.ingestion_run` for what ran, how long it took and how it ended;
propose the `journalctl` line for the operator when only the journal will do.

**May, with the dry run shown first** — repairs in scope of the flag being worked:
`ingest prices --symbols`, `ingest actions --symbols`, `ingest delisted`,
`ingest symbol-changes`, `adjust --symbol`, `db refresh-marts`, `dq resolve`,
`dq accept`, `dq recheck`, `dq reopen`, `track rm --closed`, `security merge` /
`merge-rename` / `dismiss-rename` / `dedupe`.

**A first load has no `--from` default of its own on a warehouse predating the
2026-09-10 DQ fixes**: `ingest prices` asked FMP with no start date, and the vendor
answered with its own ~5-year window. Always pass an explicit `--from` when
re-backfilling a truncated history, whichever version is deployed.

**Propose, never run** — `scripts/reset_data.sh`, `scripts/backfill_fundamentals.sh`
(it downloads SF1 whole and rewrites the statements), `fafnir db rollback`,
`fafnir db migrate`, `fafnir security descope` (ADR 0012: irreversible, and its dry
run too, since the settings deny the command by prefix), edits to `~/.fafnirrc`,
timer and unit changes,
`systemctl restart/stop`, anything touching `/etc`.

**Never** — edit the deployed checkout at `/opt/fafnir` (rule 7: it is deployed,
not developed; a fix there is invisible to the repo and destroyed by the next
`git pull`). Code changes — a new DQ check, a third OHLC alias, a loader guard —
go to the repository as a branch and a PR, and reach the host only after merging.

Two things deliberately **not** automated, and the reasons, since they will be
suggested:

- **A scheduled agent triage.** Before the queue is understood, a robot closing
  flags on a timer is the same mistake as a robot opening them. Revisit once the
  resolution record has been read by a human for a month.
- **Agent-driven service restarts.** systemd state is an operator decision. Report
  `systemctl status`; do not act on it.

## Upgrading a deployment onto migration 0021

`fafnir db migrate` **fails** on a least-privilege install until the role exists,
because `CREATE ROLE` needs `CREATEROLE` which the migrator does not have. The
error is actionable and this is the same behaviour migration 0001 has for the other
three roles.

Roles are cluster-global, so if another database on the same cluster already has
`fafnir_ops` the migration just works and the statement below is a no-op — "role
already exists" is not a problem to report. One statement, as a superuser, then
migrate normally (the role is the operator's, as a superuser; the migrate is
level B, on the owner's authorization: fafnir-dba rule 13):

```bash
sudo -u postgres psql -d fafnir -c 'CREATE ROLE fafnir_ops NOLOGIN;'
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db migrate
```
