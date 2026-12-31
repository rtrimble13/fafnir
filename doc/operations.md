# Operations Runbook

Day-to-day upkeep of a fafnir deployment (bare-metal Postgres on Linux).

## One-time setup

Provisioning a cloud host from nothing? Use
**[install_hetzner.md](install_hetzner.md)** — it walks the whole path (server, OS
hardening, PostgreSQL 16 install and tuning, service user, schedule, backups). The
condensed version:

```bash
# 1. PostgreSQL 16 running locally; create the roles, database and schema.
#    setup_db.sh uses FAFNIR_ADMIN_DSN (a superuser conn) to create the three roles
#    and a database owned by FAFNIR_DB_OWNER (default fafnir_ingest), then migrates
#    and seeds as that ordinary role -- no superuser beyond the admin connection.
export FAFNIR_ADMIN_DSN="host=localhost dbname=postgres user=postgres"
export FAFNIR_DSN="host=localhost dbname=fafnir user=fafnir_ingest"
export PGPASSWORD=...                # ingest role password; FAFNIR_DB_PASSWORD is
                                     # ignored when FAFNIR_DSN is set (see backfill.md §3)
export FMP_API_KEY=...
export SHARADAR_API_KEY=...          # the primary vendor; read from the environment only
                                     # (/etc/fafnir/fafnir.env on a host), never ~/.fafnirrc
export FAFNIR_SQL_DIR=/opt/fafnir/sql

scripts/setup_db.sh

# 2. Assign role passwords (out of band) and harden grants as needed.
#    psql -c "ALTER ROLE fafnir_ingest PASSWORD '...';" etc.

# 3. Initial historical backfill (resumable).
scripts/initial_backfill.sh 2010-01-01

# 4. Sharadar on top: backfill.md › "Sharadar initial population", then the
#    cutover below (primary_price_vendor = "sharadar").
```

## Daily upkeep

A single cron entry runs `scripts/daily_update.sh` after US settlement. It is
incremental and idempotent — a missed day is caught up on the next run. Install:

```bash
crontab etc/crontab.example   # edit paths/times first
```

**Production runs Sharadar mode** since the cutover of 2026-10-22: `ingest sharadar`,
the fundamentals, FMP as the secondary for what it alone feeds, then the marts
([FMP mode and Sharadar mode](#fmp-mode-and-sharadar-mode)). FMP mode, described
first below, is the default on a fresh install, which starts from FMP
([backfill.md](backfill.md)), and the night a rollback returns to.

In FMP mode the daily job performs, in order:
`ensure-horizon → security thaw --unfed → ingest symbol-changes → ingest securities
→ ingest tracked → ingest delisted → ingest prices → vendor link --new → ingest
actions → adjust → refresh-marts`. `security thaw --unfed` clears the frozen-feed
markers a Sharadar night stamped, since FMP feeds what it minted (ADR 0020); most
nights there is none. `vendor link --new` links tonight's new listings to Sharadar
([ingestion.md](ingestion.md#linking-to-a-vendors-identity)). Like the universe
steps, both warn and carry on if they fail. That is FMP's night; in Sharadar mode
the job runs `ingest sharadar`, then the fundamentals from SF1's delta, then the
marts ([FMP mode and Sharadar mode](#fmp-mode-and-sharadar-mode)).

Data quality is a second job, `fafnir-dq` (`scripts/run_dq_checks.sh`), which runs
once the daily has finished; the cron example chains it in the same entry. It is
the night's only `dq run`: a DQ failure does not mark the load failed, and its
queue summary goes to its own log. dorq judges a night once: a second run with no new
session (after a failed load, on a holiday, or by hand) says so and writes nothing,
and `dq run --rerun` re-judges on purpose ([dorq.md](dorq.md)). With `[dq]
dorq_statements`, the same `dq run` then has dorq judge the statements' whole
history, into `<dorq_shadow_dir>/statements/` until their cutover
([dorq.md](dorq.md#statements)). It is a second `ops.ingestion_run` row a night
(`dq-statements-shadow`), and it too judges a night once. Its run row and `dq.log`
line carry dorq's peak memory. On a small host, cap the unit with a `MemoryMax=`
drop-in, so that a night outgrowing it is killed inside its own cgroup and not beside
Postgres ([dorq.md](dorq.md#memory-on-the-host)).

The first four steps are **universe maintenance**, and their order is load-bearing:

1. **`ingest symbol-changes`** applies ticker renames to the security that already
   holds the history (FB → META keeps one `security_id`). It runs first because to
   the screener a renamed ticker is indistinguishable from a new listing — run the
   security master first and it mints a *second* security for a company fafnir
   already has, stranding its prices, corporate actions and price watermark on a
   ticker nothing will ever close.
2. **`ingest securities`** re-reads the screener, so a security that listed today —
   an IPO, a spin-off, a new ETF — enters scope. It reports how many were new. A
   new security has no price watermark, so the price step below pulls its full
   available history on the same run; nothing else is needed.
3. **`ingest tracked`** refreshes the *declared* universe — `ref.tracked_symbol`,
   the symbols no screener returns because they have no listing venue (mutual funds,
   principally). It runs *after* the security master, not before: both write through
   the same upsert on the same key, and going second is what makes the declared
   `asset_type` and venue the ones that stand for a symbol that appears in both.
4. **`ingest delisted`** marks what stopped trading, before prices asks it for bars.
   Funds are recorded on the `MUTF` pseudo-venue, which is deliberately outside
   `SCREENER_EXCHANGES`, so this sweep cannot reach them — retiring a fund is
   `fafnir track rm <SYMBOL> --closed <date>`.

Bandwidth: the security-master refresh is ~5 screener requests per venue-page pass
(a few MB), once a night. The declared universe costs one `profile` request per
tracked symbol, plus the usual price/splits/dividends calls — about four requests a
night per fund, which is noise against the budget. Requests, not bytes, are the
constraint on the nightly window; see *Switching corporate actions to the incremental
path* below for the step that dominates it.

### FMP mode and Sharadar mode

`daily_update.sh` reads `[general] primary_price_vendor` (`fafnir config get
primary_price_vendor`) and runs one of two nights (#111). A value that does not
validate stops it before anything loads.

- **FMP mode (`"fmp"`, the default).** The job above runs, unchanged. FMP feeds the
  securities it minted that no other vendor feeds. Sharadar feeds the dead issuers
  it minted (#71), and nothing loads those nightly.
- **Sharadar mode (`"sharadar"`, from the cutover, #125):**

  ```
  ensure-horizon → ingest sharadar → ingest fundamentals
    → [fmp_secondary] ingest tracked, prices, actions --allow-secondary → adjust --changed
    → db refresh-marts → status
  ```

  - **`fafnir ingest sharadar`** is the universe, prices and actions for the
    securities Sharadar feeds, in seven steps:
    1. TICKERS and ACTIONS downloaded whole;
    2. the SEP, SFP and SF1 deltas (a failed SF1 delta warns and the night goes
       on: it feeds the fundamentals, not the prices);
    3. the vendor master;
    4. renames, delistings and new listings;
    5. the bars;
    6. the splits and dividends;
    7. the prune of the files nothing reads any more, keeping a week of them.

    [ingestion.md](ingestion.md#sharadar-as-primary-prices-and-actions-98) has each
    step. It is the payload, so a failure stops the night before the marts, as a
    failed `ingest prices` does in FMP mode.
  - **A Sharadar outage is waited out.** When what stopped steps 1 or 2 was
    Sharadar's availability, the command exits 75 (`EX_TEMPFAIL`). That covers 429s,
    5xx answers, timeouts and dropped connections that outlast the client's own four
    tries. `daily_update.sh` then runs it again after 15 minutes, 30 minutes, then
    hourly, about 3¾ h of waiting in all. Each attempt picks up where the last
    stopped. Any other failure exits 1 and stops the night at once: a 4xx, a header
    drift, a delta that repeats rows. On 2026-10-31 SFP answered 503 and the night
    stopped at 02:31 UTC with no prices. It would now have tried five more times,
    the last at about 06:20 UTC.
    - **Where to see it.** `daily.log` has a `stopped on a vendor outage (attempt N,
      exit 75)` line per retry, and `ops.ingestion_run` has each attempt's failed
      run. A night that waited is a long `fafnir-daily`. `fafnir-dq` and
      `fafnir-dump` start after it, since they are ordered `After=` it and the
      retries happen inside the one unit. That is why this is not systemd's
      `Restart=`: between restarts the unit is inactive, and DQ could start on a
      half-loaded night.
    - **Settings,** in `/etc/fafnir/fafnir.env`: `FAFNIR_RETRY_DELAYS` (seconds,
      space-separated; default `900 1800 3600 3600 3600`) and `FAFNIR_RETRY_WINDOW`
      (default `14400`). No attempt starts more than the window after the script
      did, so the night stays inside the unit's `TimeoutStartSec=6h`.
      `FAFNIR_RETRY_WINDOW=0` turns retrying off. A value of either that is not
      whole seconds (`4h`) stops the retrying where it is read, with a line in the
      journal saying so.
    - **Giving up** exits 75 and fails the unit as before. DQ still runs, and the
      operator re-runs the night once the vendor answers. FMP mode's night is not
      retried.
  - **`fafnir ingest fundamentals`** applies the SF1 delta step 2 fetched to the
    statement tables, and the marts refreshed after it carry the change into the
    factor panel. It warns and carries on if it fails, so the fundamentals never
    cost the night's prices; see [Fundamentals in the night](#fundamentals-in-the-night).
  - **FMP as secondary**, while `[general] fmp_secondary` is true (the default).
    - **What it loads.** FMP's loaders load only what FMP still feeds
      (`repo.fmp_fed`): the funds, and the securities with no Sharadar link.
    - **Errors.** Each step warns and carries on, like the universe steps: an FMP
      outage must not cost the marts the Sharadar night's data.
    - **When to turn it off.** Set it false once the reduced FMP tier (#128) no
      longer serves them. They then stop updating for good: Sharadar carries no
      mutual funds, and no other fund vendor was adopted (Tiingo was dropped on
      2026-10-30).
    - **Off: they are frozen, not stale (ADR 0020).** On the `false` branch the
      night runs `fafnir security freeze --unfed --yes`: every security FMP alone
      fed, in the nightly universe and not yet marked, gets
      `core.security.feed_frozen_on` (its last bar) and a note. The freshness check
      skips a frozen security, `dq recheck --check stale` closes any flag written
      before the marker, and `dq compare` and dorq judge it as not fed. It still
      reads as actively trading, with its ticker open; the screener shows
      `feedFrozenOn` beside it. On the `true` branch the night runs `security thaw
      --unfed --yes` first, so turning FMP back on is the one config change, and
      FMP mode's night runs it first too, so a rollback clears them as well. A
      feeding link to another vendor (`vendor feed`, `vendor link accept`) thaws a
      security on its own.
  - **Not run:** FMP's universe sweeps (`symbol-changes`, `securities`, `delisted`)
    and `vendor link --new`. Sharadar's universe step replaces them (ADR 0016).
  - **FMP's loaders refuse to write in Sharadar mode.** `ingest symbol-changes`,
    `securities`, `tracked`, `delisted`, `prices` and `actions` exit with an error
    unless given `--allow-secondary`. So a stray cron line, or a runbook command such
    as `initial_backfill.sh` or `reset_data.sh`'s next steps, cannot resume FMP's
    night. A deliberate run for FMP's securities passes the flag.

**Before the cutover**, run the dry run after FMP's night on five nights:

```bash
fafnir ingest sharadar --dry-run 2>&1 | tee -a sharadar-dry-run.log
```

- **What it does.** It downloads that night's files and refreshes the vendor tables,
  and writes nothing else. Its price step compares the FMP securities linked to
  Sharadar with the bars FMP loaded, per trade date: `fmp_agrees`, `fmp_differs`,
  `new` (FMP lacks it) and `fmp_only` (Sharadar lacks it).
- **What to check.** The night's own date should be nearly all `fmp_agrees`. Explain
  the rest before the cutover.
- **Sizes.** The download is under 0.1 GB of TICKERS and ACTIONS, plus the deltas.
  One day of SFP was 2.3 MB, because the vendor restamps a fund's history when it
  distributes.

### Fundamentals in the night

Since #106 the fundamentals ride the Sharadar night: they used to be a weekly job
because FMP's statements cost 126k requests, and SF1's delta is one small file
(1,105 rows over four days when it was measured).

1. **Step 2 of `fafnir ingest sharadar`** fetches SF1's rows stamped `lastupdated`
   since the last SF1 file, as a delta file in the ledger (`sharadar/delta:fundamentals`).
2. **`fafnir ingest fundamentals`** applies the deltas its last run did not
   (`sharadar/fundamentals:nightly`, `params.through`).
3. **`fafnir db refresh-marts`** refreshes the factor panel and the latest snapshot.
4. **`fafnir-dq`**, after the night, runs the fundamentals checks (#102).

What can go wrong, and what happens then:
- **The SF1 delta fails.** Step 2 prints `!! fundamentals delta failed` and the night
  goes on. The run is `failed` on record (`monitor.sh` lists failed runs), and the
  next night's delta starts from the same date, so nothing is lost.
- **The load fails.** `daily_update.sh` prints `!! 'fafnir ingest fundamentals'
  failed` and carries on to the marts. The deltas stay pending, and the next night
  applies them.
- **No backfill yet.** Until `fafnir ingest fundamentals --backfill` has loaded the
  statements ([backfill.md](backfill.md#the-fundamentals-backfill-92)), the step
  prints `No fundamentals backfill yet` and loads nothing. The deltas wait for it.
  So does a night after `reset_data.sh --scope fundamentals`.
- **Its wall-clock.** #106 adds the SF1 delta and its load to the night. The panel's
  refresh, in `refresh-marts` since #100, recomputes every month-end and is the larger
  part. Measure both on production, as there is no staging, and record them on #106:

  ```bash
  psql "$FAFNIR_DSN" -c "SELECT endpoint, finished_at - started_at AS took
    FROM ops.ingestion_run WHERE endpoint IN ('delta:fundamentals', 'fundamentals:nightly')
    ORDER BY ingestion_run_id DESC LIMIT 2;"
  grep 'Refreshed mart' /var/log/fafnir/daily.log | tail -3   # the panel: its line less the one before
  ```

  Past 15 minutes the panel moves to a timer of its own,
  `etc/systemd/fafnir-fundamentals.*.in`, and this section says why.

**A re-run** of the backfill, after a reset, a loader fix or a security linked
after it, is `scripts/backfill_fundamentals.sh`:

```bash
scripts/backfill_fundamentals.sh --dry-run          # what it would write
scripts/backfill_fundamentals.sh                    # fresh SF1 file, backfill, marts, report
scripts/backfill_fundamentals.sh --keep-file        # resume, reading the same file
scripts/backfill_fundamentals.sh --symbols ZZA,ZZB  # securities with no statements yet
```

- **A whole run starts from a fresh SF1 file.** The nightly then takes over from it:
  the deltas recorded before the file count as applied, since the file holds them. A
  whole run from an old file would put the values of the deltas applied since back
  to the old ones, so `--keep-file` is for resuming, or a file fetched today.
- **`--symbols`** reads the current file and leaves the deltas pending, for
  securities that hold no statements yet.
- **When.** Run it in the day, inside `tmux`, never across the night's timer.

### Primary vendor switch and rollback

**The switch** is the cutover (#125), after the five dry runs above. Both steps go
in before the next night:
1. **Move the feeds.** Run `fafnir vendor feed --vendor sharadar --all-linked
   --dry-run` to see what moves, then run it without `--dry-run`. FMP stops feeding
   every linked security at once.
2. **Set the mode.** Set `primary_price_vendor = "sharadar"` in the rc file, then
   check it: `fafnir config get primary_price_vendor` prints `sharadar`. The next
   night's `daily.log` opens with `(primary vendor: sharadar)`.

**The rollback** is the same two steps reversed:
1. **Give the feeds back.** `fafnir vendor feed --vendor fmp --all-linked` returns
   to FMP the securities it minted. Sharadar's dead issuers keep their feed.
2. **Set the mode back** to `primary_price_vendor = "fmp"`.

The next night is FMP's. It first clears any frozen-feed marker the Sharadar nights
stamped (ADR 0020), then its loaders resume from their watermarks. The rows Sharadar
wrote in the nights between stay: under precedence FMP never overwrites a row
another vendor wrote, so it fills only the dates Sharadar did not. There is nothing
to delete or reclaim
([ingestion.md](ingestion.md#which-vendor-feeds-a-security-adr-0015)).

Do both steps of either. The setting picks the night, and the feeds pick which
vendor loads each security; with only one of them, a linked security is loaded by
the wrong vendor or by none. Both nights and the rollback between them are tested in
`test/scripts/test_daily_update_modes.py`.

### Mutual funds loaded by hand

For a mutual fund no vendor feeds, which since FMP was switched off is every new one
([ADR 0047](adr/0047-funds-loaded-by-hand.md)). Migration 0079 comes first (`fafnir db
migrate`). The funds here are invented; keep real ones out of issues and pull requests.

```bash
F="sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir"

# 1. Once per fund. --cik is the trust's SEC number, if you have it.
$F fund add ZZGRX --name "Example Growth Fund" --cik 1234567

# 2. Whenever you have new prices. - reads standard input, so a file on your own
#    computer needs no copying: ssh -T HOST "$F fund prices - --fund ZZGRX" < zzgrx.csv
$F fund prices /tmp/zzgrx.csv --fund ZZGRX --dry-run
$F fund prices /tmp/zzgrx.csv --fund ZZGRX

# 3. Whenever the fund publishes new splits.
$F fund mix /tmp/zzgrx-splits.csv

$F fund list                          # how current each fund is
duk ph ZZGRX -s 2026-01-01 -e 2026-12-31 --adj
duk fund mix ZZGRX
```

**The price file** is a CSV with a header. Columns come in any order and others are
ignored and named.

| Column | Holds |
|---|---|
| `date` | `2026-12-31` or `12/31/2026` |
| `nav` (or `price`, `close`) | The NAV **as published**, not adjusted for distributions. May be empty on a row that has a distribution. |
| `distribution`; or its parts, such as `dividend`, `income`, `capital gains` | US dollars per share, **on the ex-date**. The parts are added up. Optional. |
| `symbol` (or `fund`, `ticker`) | For a file with several funds. Otherwise use `--fund`. |

```csv
date,nav,income,capital gains
2026-12-21,20.20,,
2026-12-22,18.58,0.12,1.50
```

- **Load distributions.** On the ex-date the NAV falls by what was paid. Without the
  distribution that reads as a loss, and total returns are wrong. The load says when a
  fund has none on file. They may come in a file of their own.
- **Daily, weekly or monthly NAVs all load.** Daily is best: returns and risk are only as
  fine as the prices. Weekly or monthly ones raise one `sparse_coverage` flag; accept it.
- **Files may overlap.** What is stored already is passed over. A value that differs stops
  the load and is named; `--revise` takes the file's, where an earlier file loaded it.
- **A refused file loads nothing.** Every problem is listed: fix them and load it again.
- **"Not whole cents"** means the file looks adjusted for distributions, such as Yahoo's
  "Adj Close". Use the plain NAV or close. `--any-precision` is for a fund that does
  publish fractions of a cent.

**The split file** has one line per label.

```csv
symbol,as_of,dimension,label,percent,source
ZZGRX,2026-12-31,asset_class,US Equity,92.5,fact sheet
ZZGRX,2026-12-31,asset_class,Cash,7.5,fact sheet
ZZGRX,2026-12-31,region,North America,96,fact sheet
ZZGRX,2026-12-31,country,United States,94,fact sheet
ZZGRX,2026-12-31,sector,Information Technology,31.2,fact sheet
```

- `dimension` is `asset_class`, `region`, `country` or `sector`. Leave out what the fund
  does not publish.
- Name the number column `percent` for 35, or `weight` for 0.35.
- `--fund`, `--as-of` and `--source` stand in for those columns. `published` is optional:
  the day the figures came out, for reads as of a past date.
- Shares may add up to less than 100%, and the load says by how much. Over 101% is
  refused.
- To correct a date, load it again. `fafnir fund delete-mix ZZGRX --as-of D` removes one
  loaded under the wrong date.

**Try the SEC first for holdings.** Most US mutual funds file every position each quarter.
With the fund's CIK set, `fafnir holdings funds add ZZGRX --purpose other` follows it
([Fund holdings](#fund-holdings)), and only holdings can be added up by company. ETFs and
funds that file nothing can have splits too.

To stop loading a fund, `fafnir fund remove ZZGRX`; everything loaded stays. If the fund
closed, also `fafnir security delist`. To undo single NAVs use `fafnir prices delete`,
and for a distribution `fafnir actions delete`.

### Tracking a mutual fund

This is FMP's route, for the funds FMP feeds while `[general] fmp_secondary` is true. It
does nothing while FMP is off; use [the files](#mutual-funds-loaded-by-hand).

```bash
fafnir source probe-fund VFIAX        # FIRST -- confirm the NAV series is raw
fafnir track add VFIAX --note "core US equity sleeve"
fafnir ingest tracked --allow-secondary                 # mints it (the nightly job also does this)
fafnir ingest prices --symbols VFIAX --allow-secondary  # no watermark yet -> full history
fafnir ingest actions --symbols VFIAX --allow-secondary && fafnir adjust --symbol VFIAX
fafnir track list                     # what is declared, and whether it is loaded
```

`probe-fund` is not optional ceremony. `core.daily_price` is defined as raw and
fafnir's own factors are the only adjustment in the system; that is verified for
equities and not for funds. The probe measures NAV across the largest distribution
on record — a raw series drops by about the distributed amount, an
already-reinvested one does not. If it does not drop, loading fund distributions as
corporate actions would adjust every one of them twice.

To stop tracking one, say which kind of stopping it is. `fafnir track rm VFIAX`
halts the pulls and leaves the security active — so `dq run` will flag it stale
every night. `fafnir track rm VFIAX --closed 2027-03-31` retires it the ordinary
way: `delisted_date` stamped, ticker period closed, every bar kept.

### Switching corporate actions to the incremental path

This is FMP's loader, and with it FMP's `probe-actions`. Since the cutover (2026-10-22)
`ingest actions` runs as the secondary vendor, for what FMP alone still feeds;
Sharadar's actions come from its ACTIONS table (`ingest sharadar-actions`).

`ingest actions` ships in `symbol` mode: a full split and dividend history for every
active security, every night. That is ~16,000 requests and about an hour of the nightly
window to capture a few hundred changed rows, and the only reason it is still the
default is that the alternative has to be verified against your own API key first.

```bash
fafnir source probe-actions                  # 2 + 2N requests, writes nothing
fafnir source probe-fund <YOUR FUND>         # only if you hold funds
```

On `calendar_complete`, set `actions_mode = "auto"` in `[general]`. The nightly job then
costs ~2 requests plus a first-load for anything newly minted and a 1/30 reconciliation
slice, and `daily_update.sh` needs no edit. On any other verdict, leave it alone — the
verdict names what is missing, and a sweep that silently drops a dividend is worse than
an hour of requests.

For the first month, watch the reconciliation:

```sql
SELECT security_id, record_key, detail FROM ops.data_quality_flag
WHERE check_name = 'corporate_action_drift' AND resolved_at IS NULL;
```

An empty queue after a full 30-night cycle means every security has been checked against
the per-symbol feed and the sweep agreed. That is the evidence the switch was right;
until then it is only a reasonable bet. Rows in it name the securities where the calendar
missed something — the data is already repaired, the flag is telling you the sweep cannot
be trusted for that asset type.

> **First run after upgrading.** A deployment whose universe was built with
> `--limit` (the README quick start uses `--limit 500`) gets the *rest* of the
> universe on its first nightly security-master load. None of those securities has
> a price watermark, so the next `ingest prices` pulls full history for every one —
> a multi-hour run and a large download against the 50 GB/month budget. The loader
> warns when a run brings in 100+ new listings. If you see that on an intentionally
> limited universe, run `scripts/initial_backfill.sh` deliberately (it is resumable
> and chunked) rather than letting the nightly discover it.

The three universe steps are run through a `upkeep` wrapper in `daily_update.sh`: if
one fails, the job warns and carries on to prices rather than costing the night's
data for every symbol. Nothing is swallowed — the failure is still an
`ops.ingestion_run` row with `status = 'failed'`, which is why that query is on the
monitoring list below.

### When a rename cannot be applied automatically

`fafnir status` ends with a **Renames** section when a rename is waiting on a
human. That happens when the new ticker already belongs to a *different* listed
security that carries its own price history — two live claims on one ticker, which
usually means fafnir was not running when the rename happened and the security
master minted the new ticker as its own company in the meantime. The loader will
not merge two price histories silently, so it changes nothing and raises a
`symbol_change_conflict` DQ flag.

```sql
-- the review queue: 'conflict' only, so a dismissed feed row drops out of it
SELECT old_symbol, new_symbol, change_date, detail FROM core.symbol_change
 WHERE status = 'conflict' ORDER BY change_date DESC;
```

A duplicate that holds *no* prices, actions or factors needs no decision at all —
the sweep folds it into the surviving security by itself and says so in the log.
Everything below is for the conflicts it cannot.

**First, work out which kind you have.** The two look identical in `fafnir status`
and need opposite treatment:

```sql
SELECT f.record_key->>'old_symbol'      AS old_sym,
       f.record_key->>'new_symbol'      AS new_sym,
       (f.detail->>'change_date')::date AS change_date,
       o.cusip AS old_cusip, n.cusip AS new_cusip,
       o.cik   AS old_cik,   n.cik   AS new_cik,
       (SELECT max(trade_date) FROM core.daily_price WHERE security_id = o.security_id)
                                        AS old_last_bar
  FROM ops.data_quality_flag f
  LEFT JOIN core.security o ON o.primary_symbol = f.record_key->>'old_symbol'
  LEFT JOIN core.security n ON n.primary_symbol = f.record_key->>'new_symbol'
 WHERE f.check_name = 'symbol_change_conflict' AND f.resolved_at IS NULL;
```

**Matching CUSIP/ISIN → one company, two rows.** The rename is real; a
security-master load that ran before the rename sweep minted the new ticker as its
own security and the price loader then filled it. Merge the duplicate into the row
that holds the history:

```bash
fafnir security merge-rename GREE VIP --dry-run     # always first
fafnir security merge-rename GREE VIP -m "backfill minted VIP as a duplicate"
fafnir db refresh-marts
```

The old ticker's row survives and keeps its `security_id`; the duplicate is
absorbed and deleted. On the overlap the survivor's bars win. It **refuses** unless
the vendor's identifiers agree and the overlapping sessions agree on OHLC — read
the blockers rather than reaching for `--force`. Adjustment factors are recomputed
for you; the mart refresh is not.

**Differing CUSIP/ISIN, or both tickers still trading → not a rename.** The feed
does emit these: a pre-launch ticker shuffle among securities that all went on to
trade concurrently, or the same change emitted in both directions. Neither can ever
clear itself, because both securities stay live and neither gives up the ticker:

```bash
fafnir security dismiss-rename QAU SCAU \
    -m "pre-launch ticker shuffle; both listed 2026-08-04 and still trading"
```

This changes no price data and merges nothing. It writes the terminal `dismissed`
status (0018), which is what actually stops the nightly retry — resolving the DQ
flag alone would not, because the sweep re-detects the conflict and re-flags it the
same night. A dismissal requires `-m`: it is a judgement about the *feed*, and the
next person needs to know why.

Both commands close the `symbol_change_conflict` flag for you.

If neither fits — you fixed the underlying state some other way — re-run
`fafnir ingest symbol-changes`, which retries every non-terminal row and reaches
`applied` or `ignored` on its own.

The `symbol_change_conflict` DQ flag is raised on the night a conflict is first
seen, not on each nightly retry, so one unresolved rename does not inflate the
open-flag count night after night. `core.symbol_change` is the durable queue; the
flag is only the notification.

## Cutover to Sharadar as primary

The one-time switch of the nightly to Sharadar (#125). **Done on production** on
Thursday 2026-10-22 on v2.0.0, and it held for five sessions (#125, #126); the runbook
stays for a new host or a return after a rollback. Run it on a Monday, so a week
of weeknights follows to watch it. Its core is the two steps under
[Primary vendor switch and rollback](#primary-vendor-switch-and-rollback); this
section adds the checks, verification and communication around them. Run `fafnir`
as the service user, `sudo -u fafnir -H bash -c 'set -a; . /etc/fafnir/fafnir.env;
set +a; fafnir …'`, and the queries in `psql` as the ops role.

### Preconditions

- **Gate GO on #122.** The corrections are applied, every unlinked active non-fund
  security has a reason, and five `ingest sharadar --dry-run` nights have run with
  their differences explained.
- **The release is deployed.** That is v2.0.0 (#124), per
  [releasing.md](releasing.md#deploying-it). `fafnir --version` names it, and
  `fafnir db status` shows every migration applied.
- **No night in progress.** Work before 22:30 ET, and check
  `systemctl list-timers 'fafnir-*'`.

### Steps

1. **Say so.** Comment on #125 that the cutover is starting, naming the release.
2. **Dump:** `sudo -u fafnir /opt/fafnir/scripts/backup_dump.sh`. Record the path
   from its `wrote …` line on #125. This comes before any command that writes.
3. **Link what FMP minted since the last night:** `fafnir vendor link --vendor
   sharadar --new`. Then list the unlinked active non-fund securities by reason:

   ```sql
   SELECT coalesce(f.detail->>'reason', '(no flag)') AS reason, count(*)
     FROM core.security s
     LEFT JOIN LATERAL (
           SELECT detail FROM ops.data_quality_flag f
            WHERE f.security_id = s.security_id
              AND f.check_name IN ('vendor_xref_unmatched', 'vendor_xref_ambiguous')
            ORDER BY f.detected_at DESC LIMIT 1) f ON true
    WHERE s.is_actively_trading AND NOT s.is_fund
      AND NOT EXISTS (SELECT 1 FROM core.security_vendor_xref x
                       WHERE x.security_id = s.security_id
                         AND x.vendor = 'sharadar' AND x.valid_to IS NULL)
    GROUP BY 1 ORDER BY 2 DESC;
   ```

   The counts should match the gate's. A `(no flag)` row is a security without a
   reason: decide it with `fafnir vendor link show <SYMBOL> --evaluate`
   ([Resolving vendor links](#resolving-vendor-links)). These securities stay
   FMP's.
4. **Move the feeds:** `fafnir vendor feed --vendor sharadar --all-linked
   --dry-run`, then the same without `--dry-run`, with `--by <your name>`. Put
   the counts it prints on #125.
   - **Not `--vendor tiingo --funds`.** Tiingo has no loader and was not adopted
     (2026-10-30), so the funds would be fed by no one. FMP keeps them as the
     secondary.
5. **Set the mode.** In `/var/lib/fafnir/.fafnirrc`, under `[general]`, set
   `primary_price_vendor = "sharadar"`. Leave `fmp_secondary` at its default,
   true. Check that `fafnir config get primary_price_vendor` prints `sharadar`,
   and that `fafnir status` opens with `Primary    : sharadar (FMP secondary on)`.
6. **The first night.** Let the timer start it at 22:30 ET, or start it then by
   hand with `sudo systemctl start fafnir-daily.service`. Starting earlier loads a
   day whose bars are not all out. Watch it with `journalctl -u fafnir-daily -f`.
   Its log opens `(primary vendor: sharadar)`, and `fafnir-dq` follows it.
7. **Next morning,** run the verification below and post its counts on #125, and
   a line on #41. Counts only: no prices.

### Verification after the first night

Set the cutover's trading day once, in `psql`: `\set cutover '2026-10-22'`, using
the actual date.

1. **The night ran.** `scripts/monitor.sh sharadar runs timers` is clean.
2. **The fed securities' new bars are Sharadar's:**

   ```sql
   SELECT p.source, count(*) AS bars, count(DISTINCT p.security_id) AS securities
     FROM core.daily_price p
     JOIN core.security_vendor_xref x
       ON x.security_id = p.security_id AND x.vendor = 'sharadar'
      AND x.is_feed AND x.valid_to IS NULL
    WHERE p.trade_date >= :'cutover'
    GROUP BY 1;
   ```

   Expect one row, `sharadar`. Any `fmp` row is FMP writing into a security it no
   longer feeds.
3. **FMP wrote only as the secondary:**

   ```sql
   SELECT endpoint, count(*) AS runs, sum(rows_inserted) AS rows
     FROM ops.ingestion_run
    WHERE source = 'fmp' AND started_at >= :'cutover'
    GROUP BY 1 ORDER BY 1;
   ```

   - **Expected:** the secondary's loaders only: `profile` (`ingest tracked`),
     `historical-price-eod/non-split-adjusted` (`ingest prices`) and the
     `corporate-actions` endpoints.
   - **Must not appear:** `symbol-change`, `stock-list` or `delisted-companies`.
     These are FMP's universe sweeps, which no longer run.
4. **Freshness.** Fed, actively trading securities with a bar on the cutover day:

   ```sql
   SELECT count(*) AS fed_active,
          count(*) FILTER (WHERE EXISTS (
              SELECT 1 FROM core.daily_price p
               WHERE p.security_id = s.security_id
                 AND p.trade_date = :'cutover')) AS with_bar
     FROM core.security s
     JOIN core.security_vendor_xref x
       ON x.security_id = s.security_id AND x.vendor = 'sharadar'
      AND x.is_feed AND x.valid_to IS NULL
    WHERE s.is_actively_trading;
   ```

   The shortfall should be about the dry runs' `fmp_only` count for a night: halts
   and names Sharadar does not price.
5. **The night's own counts:**

   ```sql
   SELECT ingestion_run_id, status, params->'counts' AS counts
     FROM ops.ingestion_run
    WHERE source = 'sharadar' AND endpoint = 'prices:nightly'
    ORDER BY ingestion_run_id DESC LIMIT 1;
   ```

   - `new` is about the fed active count.
   - `kept:fmp` is the FMP history the deltas reached back over.
   - `quarantined:*` is small.
   - `unserved` is small, and its securities are not the same ones night after
     night ([ingestion.md](ingestion.md#sharadar-as-primary-prices-and-actions-98)).
6. **Flag deltas.** The flags raised since the cutover, by check:

   ```sql
   SELECT check_name, count(*) AS flags, count(DISTINCT security_id) AS securities
     FROM ops.data_quality_flag
    WHERE detected_at >= :'cutover'
    GROUP BY 1 ORDER BY 2 DESC;
   ```

   Compare the result with the week before: the same query, with `detected_at >=
   :'cutover'::date - 7 AND detected_at < :'cutover'`. A check that is new, or
   several times its usual size, needs a look before the second night. See
   dq-playbooks › *After the cutover* in the fafnir-dba skill.

### Rollback: when

Roll back on any one of these:
- **The night keeps failing.** The Sharadar night fails two weeknights running,
  with no fix in hand for the third.
- **The delta does not come.** The SEP/SFP delta fails or comes back empty for a
  weekday (`monitor.sh sharadar`), and the vendor has not explained why by the next
  night.
- **Bars go missing.** Verification 4's shortfall is several times the dry runs'
  `fmp_only`, two nights running.
- **Bars go wrong at scale.** A spike of `price_*` quarantines, or of
  `sharadar_split_ratio_mismatch` on the capture day, across many securities.

Verification 2 or 3 failing is a bug, not a reason to roll back. FMP's loaders
refuse to write in Sharadar mode without `--allow-secondary`, so find the cron line
or command that passed it.

### Rollback: how

The two steps under [Primary vendor switch and rollback](#primary-vendor-switch-and-rollback):
`fafnir vendor feed --vendor fmp --all-linked`, then `primary_price_vendor =
"fmp"`, both before the next night.
- **What stays.** Sharadar's rows, and the corrections, stay. Do not revert or
  delete them: FMP fills only the dates Sharadar did not.
- **Say so** on #125 and #41, naming the trigger.
- **The second seam.** The rollback date becomes another vendor seam. Record it in
  the plan's decision log beside the cutover date.

## Monitoring

```bash
fafnir status                 # securities, price rows, latest date, open DQ flags, Sharadar,
                              # then the statements and the panel once SF1 is loaded
fafnir dq list                # the open queue, by check and severity
scripts/run_dq_checks.sh      # gaps/outliers/freshness + open-flag summary
scripts/monitor.sh            # all of the below in one pass; non-zero if any tripped
```

`scripts/monitor.sh` exists because the checks in this section are spread across
the fafnir CLI, the OS and psql, which makes them easy to half-do at 8am. It runs
the lot — status, the DQ queue, disk, timers, journal, backup age, failed runs,
bandwidth by vendor, the Sharadar night, the factor platform (`fafnir factor
status`: the last nightly factor step, each production model's latest session,
breaches, open factor flags, the store's disk), `pg_stat_statements` — and
reports; it changes nothing. Narrow it
with section names (`scripts/monitor.sh disk timers backups`) or `--quiet` to see
only what tripped.

`fafnir status` appends a block once statements are loaded (#102), after every
existing line, which stays byte for byte as it was:

```
Statements : income 2000000, balance 2000000, cash 2000000 rows (fiscal 1990-03-31 to 2026-09-30)
             versions 5990000, in force 3600000; restated 2390000, corrected 10000
             known filed 3590000, observed 2390000, estimated 10000
Panel      : 2400000 rows  (latest 2026-09-30)
```

- **rows** per table, every row on both timelines; the fiscal-date range across them;
- **versions**: the rows not superseded (each a knowledge version), **in force**
  today, **restated** (version 2 on), and **corrected** (rows a vendor correction
  replaced);
- **known**: the current versions by `knowledge_source`;
- **Panel**: its rows and latest month-end, or `not refreshed` until the first
  `fafnir db refresh-marts` after migration 0037.

The figures are round and invented, not production's.

Things to watch:
- **Open DQ is a count of problems, not of runs** — a standing condition is flagged
  once and stays one row until someone sets `resolved_at`, however many nights it
  goes unfixed, so a rising count means new problems. True for data already in the
  table as well: migration 0016 collapsed the duplicates a warehouse running before
  0014 had accumulated, so the number did not just stop growing, it dropped to the
  problems it always should have been counting. The exception is `price_*`,
  which repeats by design (see
  [data_dictionary.md](data_dictionary.md#opsdata_quality_flag--quarantineanomaly-queue-grain-dq_flag_id));
  filter it out when you want the count of distinct issues (`fafnir dq list` says
  so on the summary when `price_*` is in the table). Nothing sets `resolved_at`
  automatically — a flag you have worked stays open until you close it, with
  [`fafnir dq resolve`](#working-the-dq-queue).
- **Company-name drift** — `security_company_name_drift` flags in
  `ops.data_quality_flag`. The security master keys a listed security on
  `(source, symbol)` (0012), which assumes one issuer per ticker. This check is the
  safety net under that assumption: if two listed companies ever shared a symbol,
  the second would silently *update* the first instead of inserting, and the tell
  is the company name changing into something unrelated while the ticker stays put.
  ```bash
  fafnir dq list --detail --check security_company_name_drift
  ```
  The `detail` column carries the old name, the incoming one and the similarity
  score that tripped it; `--json` gives them unabridged.
  It is **advisory**: a genuine same-ticker rebrand (Google → Alphabet) trips it
  too, as does a vendor switching to an abbreviation (International Business
  Machines → IBM). Confirm the `security_id` still describes one company — the
  price history either continues sensibly across the name change or it does not —
  then close it with a note saying which (`fafnir dq resolve <id> --note "..."`). Escalate only if two different issuers really are sharing
  the ticker, which would mean the identity assumption is wrong for your universe.
  The flag is raised once, on the night the name changes, not nightly.
- **Unapplied renames** — the `Renames` line in `fafnir status`. Each one is a
  company whose identity is currently split across two `security_id`s.
- **Sharadar** — once `fafnir ingest sharadar-master` has run, `fafnir status` ends
  with a block for the vendor's own tables. A host that has never loaded them prints
  the lines above unchanged.
  ```
  Sharadar   : stocks 6319 listed, 14692 delisted
               funds 6394 listed, 3612 delisted
               fundamentals 5519 listed, 12347 delisted
               insiders 5593 listed, 6670 delisted
               events 142852; last load 2026-10-19 17:08 (master:actions, run 5, success)
  ```
  - **The counts** are `core.vendor_security` rows by table and delisted flag, and
    the `core.vendor_security_event` row count.
  - **The last load** is the newest `master:*` run. A status other than `success`
    there is a failed load: its `error_message` in `ops.ingestion_run` says why.
- **New listings** — the `New (7d)` line, with the vendor that minted them: FMP's
  screener before the cutover, Sharadar's listings after it. A week of zero on a
  working key means the universe step is not running, and the universe is quietly
  going stale. The `Primary` line above it names the night's mode.
- **The Sharadar night** — `scripts/monitor.sh sharadar` lists the newest
  successful delta fetch, nightly price load and file download, and the file ledger
  by table. In Sharadar mode it warns when the last weeknight's `prices:nightly` did
  not succeed. The night runs Mon–Fri, so on a Monday that is Friday's.
- **Freshness** — `fafnir status` latest date should track the last trading day.
  Stale securities raise `stale` DQ flags.
- **Quarantine spikes** — a jump in `ops.data_quality_flag` (warn/error) on a load
  signals a source change or bad data. Investigate the `landing.fmp_raw` payload;
  Sharadar's are the files `landing.sharadar_file` ledgers under `[sharadar] bulk_dir`.
  A load where *every* bar quarantines as `price_missing_or_nonnumeric_ohlc` points
  at FMP renaming the OHLC fields; the loader accepts `open…close` and
  `adjOpen…adjClose`, so a third spelling would need adding to `_OHLC_ALIASES`.
- **Flattened bars** — `price_scale_collapse` counts bars whose OHLC the money
  column's scale crushed to one value. `core.daily_price` money is `NUMERIC(20, 6)`
  and `ROUND_HALF_UP` puts the quarantine cliff at **5e-7**, so a security quoted
  between roughly 5e-7 and 1.5e-6 is not rejected — it is stored with
  `open = high = low = close`, and downstream that is indistinguishable from a
  genuine no-trade day. Returns and volatility computed over a run of them are
  fictional rather than merely wrong. The flag records the source high/low it lost,
  because `core.daily_price` no longer has them:
  ```bash
  fafnir dq list --detail --check price_scale_collapse
  ```
  A security with a long run of these cannot be represented at this scale. Widening
  the column is a full rewrite of every `core.daily_price` partition; excluding the
  security is cheaper and keeps the warehouse honest about what it holds. Resolving
  the flag does neither — it is the measurement, not the decision.
- **Price levels, not just counts** — a wrongly-adjusted feed is internally
  consistent and passes every structural check. The deep-history spot check in
  [backfill.md §7](backfill.md#7-verify) is the one that catches it; it is worth
  re-running after any change to the price loader.
- **Bandwidth** — sum `ops.ingestion_run.bytes_downloaded` over the month, by
  vendor. The 50 GB budget is FMP's, so only FMP's bytes count against it; a
  Sharadar bulk download is not charged to it:
  ```sql
  SELECT date_trunc('month', started_at) AS m, source, sum(bytes_downloaded)
  FROM ops.ingestion_run GROUP BY 1, 2 ORDER BY 1, 2;
  ```
- **Failed runs** —
  ```sql
  SELECT * FROM ops.ingestion_run WHERE status IN ('failed','partial')
  ORDER BY started_at DESC LIMIT 20;
  ```

## Adding a reader (a person, or an agent)

Per-person and per-agent roles are deployment facts, not schema — migration `0001`
owns the three functional roles and `0021` the fourth, but who is a *member* of
them belongs here ([ADR 0008](adr/0008-remote-duk-access-and-mcp.md),
[ADR 0010](adr/0010-on-host-operations-agent.md)).

Three tiers, and the tier is the whole of the authorization:

| Tier | Group role | Reads | For |
|---|---|---|---|
| app | `fafnir_app` | `mart`, `ref` | `duk` from a laptop, apps, an MCP read profile |
| research | `fafnir_read` | + `core` | notebooks, ad-hoc analysis |
| ops | `fafnir_ops` | + `ops`, `landing`, `meta` | an operations agent on the host |

A reader with no SSH access is the exception to "a role per reader": it holds an
[API key](#api-keys), and every key reads at the app tier through one role.

Adding a person:

```bash
sudo adduser --disabled-password --gecos '' rob
sudo install -d -m 700 -o rob -g rob /home/rob/.ssh
sudo -u rob tee /home/rob/.ssh/authorized_keys <<'KEY'
restrict,port-forwarding,command="/usr/sbin/nologin" ssh-ed25519 AAAA... rob@laptop
KEY
sudo chmod 600 /home/rob/.ssh/authorized_keys
```

```sql
CREATE ROLE rob LOGIN IN ROLE fafnir_app;
ALTER ROLE rob SET default_transaction_read_only = on;
ALTER ROLE rob SET statement_timeout = '60s';
ALTER ROLE rob SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE rob CONNECTION LIMIT 8;

-- The same person's agents (Claude Code on their laptop, an MCP client) get a role
-- of their own: a smaller budget, and NOLOGIN stops them without stopping the
-- person (ADR 0008 §2).
CREATE ROLE rob_mcp LOGIN IN ROLE fafnir_app;
ALTER ROLE rob_mcp SET default_transaction_read_only = on;
ALTER ROLE rob_mcp SET statement_timeout = '20s';
ALTER ROLE rob_mcp SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE rob_mcp CONNECTION LIMIT 4;
```

```
# /etc/postgresql/16/main/pg_ident.conf
fafnirmap  rob  rob
fafnirmap  rob  rob_mcp
```

```
# /etc/postgresql/16/main/pg_hba.conf -- once per installation, not per person,
# and ABOVE "local all all peer": first match wins. Without it that generic line
# admits only a role named exactly like the OS user, so rob connects and rob_mcp
# fails with 'Peer authentication failed'. agent.md adds the same line.
local   all   +fafnir_app   peer map=fafnirmap
```

Then `sudo systemctl reload postgresql@16-main`. Using these roles from Claude Code
on the laptop is [duk.md](duk.md#from-claude-code-on-a-laptop).

No database password is issued at any tier — the SSH key is the credential and
peer authentication over the socket is the mechanism. Revocation has two
independent switches, either sufficient: remove the key, or
`ALTER ROLE rob NOLOGIN` / `REVOKE fafnir_app FROM rob`.

Adding an **agent** is the same shape plus a sudoers rule and an MCP
registration — the whole procedure, with the audit and revocation queries, is
[agent.md](agent.md).

> **Upgrading onto migration `0021`.** It creates `fafnir_ops`, which needs
> `CREATEROLE` the migrator does not have on a least-privilege install, so
> `fafnir db migrate` fails with an actionable error until the role exists. Same
> behaviour `0001` has for the other three. One statement, once:
>
> ```bash
> sudo -u postgres psql -d fafnir -c 'CREATE ROLE fafnir_ops NOLOGIN;'
> sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db migrate
> ```

### API keys

A reader that cannot use SSH reads through the HTTP API with a key
([ADR 0021](adr/0021-http-api-and-api-keys.md); setting the service up is
[install_hetzner.md §14](install_hetzner.md#14-the-http-api-optional)). A key is
the fourth kind of reader and the only one that is not a Postgres role: every key
reads as `fafnir_api`, a member of `fafnir_app`, so a key reads what the app tier
reads and nothing more.

```bash
fafnir api key create rob-laptop --note "Rob, MacBook"      # prints the key, once
fafnir api key create portable-ci --expires-days 90
fafnir api key list                                         # live keys
fafnir api key list --all                                   # and the revoked ones
fafnir api key revoke rob-laptop
```

- **One key per device or job, named for it.** The name is what `revoke` takes
  and what the logs attribute a query to. A shared key cannot be revoked for one
  holder.
- **The key is shown once.** `ops.api_key` holds its SHA-256. A lost key is
  revoked and replaced, never recovered. `create` prints it alone on standard
  output, so it can be piped straight into a secrets manager.
- **Give anything unattended an expiry.** An expired key is refused with *this key
  has expired* and stays in the list until revoked.
- **Revocation takes up to 30 seconds** on a running service (its key cache).
  Restart `fafnir-api` to make it immediate.
- **Rotating** is `revoke` then `create` under the same name, or `create` a second
  name, move the reader, then `revoke` the first.
- **Third-party indicator series are the owner's alone** (ADR 0034 §4). A key is
  served `third_party` series only if it was issued with `--third-party`:
  `fafnir api key create rob-laptop --third-party`. Every other key, and every key
  issued before migration 0061, is withheld them, and every read it makes names
  what was withheld. `fafnir api key list` shows which (`3RD PARTY`: served or
  withheld). A key's flag never changes: to give or take it away, revoke the key
  and issue a new one. Never issue it for a key that leaves the owner's hands.

Who read what:

```bash
journalctl -u fafnir-api --since today | grep 'key=rob-laptop'
# 203.0.113.7 POST /v1/reads/price_history status=200 key=rob-laptop read=price_history ms=14 bytes=2210
```

```sql
-- Queries running now, by key.
SELECT application_name, state, query_start, left(query, 60)
  FROM pg_stat_activity WHERE application_name LIKE 'fafnir-api:%';
```

The log line carries the key's name, the read and the outcome. It never carries
the key or a read's arguments.

Turning the API off without touching the keys: `sudo systemctl stop fafnir-api`,
or `ALTER ROLE fafnir_api NOLOGIN` to stop it at the database. Closing 443 at the
Cloud Firewall takes it off the internet and leaves it running for the host.

## Working the DQ queue

`fafnir dq run` writes flags; `fafnir dq list` and `fafnir dq resolve` are how they
get worked. With `[dq] engine = "both"`, dorq runs after the SQL checks and, until
the shadow period ends, writes to `[dq] dorq_shadow_dir` rather than the queue; read
each night with `fafnir dq compare` ([dorq.md](dorq.md)). Its statements run, once
`[dq] dorq_statements` is on, has a shadow period of its own: read it with `fafnir
dq compare --statements` ([dorq.md](dorq.md#the-statements-shadow-period)). The two take the **same** selection options, so the workflow is to
narrow with `list` until the page is the problem you mean, then re-run the same
options under `resolve`.

> Running the operations agent ([agent.md](agent.md))? Its playbooks —
> per-`check_name`, with the diagnosis and the repair for each — are
> `.claude/skills/fafnir-dba/references/dq-playbooks.md`, and they are worth
> reading as a runbook whether or not an agent is doing the triage. Its
> resolutions are attributed `resolved_by = 'claude'`, so
> `fafnir dq list --state resolved` shows what it decided and why.

> Starting from a **symbol** rather than from the queue? `duk -S db ls <TICKER>`
> shows that security's open flags alongside its price coverage and corporate
> actions, which is usually enough to tell a real data problem from a real market
> event. It reads `mart` only, so it works from a laptop; it shows counts and the
> bars flagged, but not `detail` or resolution notes — for those, and to resolve
> anything, come back to `fafnir dq list --detail --symbol <TICKER>` on the
> warehouse host ([ADR 0009](adr/0009-mart-is-the-read-seam.md)).

```bash
fafnir dq list                                    # what is open, by check and severity
fafnir dq list --detail --check gap --limit 20    # the individual gaps
fafnir dq list -d --symbol AAPL --state all       # one security, open and resolved
fafnir dq list --check 'price_*' --since 2024-08-01
fafnir dq list --json                             # same rows, for a script
```

`--detail` switches from the per-check summary to the flags themselves, with the
`record_key` and `detail` JSONB rendered inline. Trailing `*` globs a check family
(`price_*`, `security_*`). `--state` picks the open queue (default), the resolved
record, or both.

Closing a flag records **who** and **why** — the judgement is the part `resolved_at`
alone does not keep:

```bash
fafnir dq resolve 12841 12842 --note "exchange holiday, no bar expected"
fafnir dq resolve --check gap --symbol AAPL --note "backfilled" --yes
fafnir dq resolve --check outlier --since 2024-08-01 --dry-run
fafnir dq reopen 12841                            # undo; the note goes with it
```

`--by` overrides the recorded resolver (it defaults to the OS user). `--dry-run`
prints what would close and changes nothing. A resolve by filter asks for
confirmation unless you pass `--yes`; a resolve by id does not.

Guard rails, because this closes rows in bulk:
- **Ids or filters, never both, never neither.** An unfiltered resolve would close
  the entire queue — including problems nobody has looked at — and `reopen` cannot
  put that back, because it cannot know which rows were open a moment earlier.
- **An unknown `--symbol` is fatal.** A mistyped ticker that fell through as "no
  security filter" would widen the command to the whole universe.
- **An already-resolved flag is never rewritten**, so re-running a resolve is a
  no-op rather than a silent re-attribution of someone else's decision to you. Ids
  that did not close are reported, one line each, saying which.

**Resolving is a judgement, not a repair.** Closing a flag frees that condition's
slot in `ux_dq_flag_open_condition`, so if the problem is still in the data the next
`fafnir dq run` flags it again — which is the check telling you it never went away,
not a bug. Fix the data (backfill the gap, load the missing corporate action) if you
want it to stay closed.

### Correcting what the vendor has wrong

When the feed itself is wrong — a duplicate or misdated split, a split it never
reported, a bar that belongs to another instrument — a re-fetch returns the same
thing, and a hand-written `DELETE` comes back on the next load. These commands make
the correction and record it in `ops.operator_override`, which the loaders consult:

```bash
fafnir actions list --symbol KEEX --type split                # ids, dates, source
fafnir actions delete 820263 -m "pre-announced duplicate of the 09-09 split" --dry-run
fafnir actions add --symbol OSCX --ex-date 2026-09-03 --split 1:3 -m "..." --dry-run
fafnir actions redate 3637912 --ex-date 2026-09-03 -m "..." --dry-run
fafnir prices delete --symbol MMSRX --non-session -m "weekend NAV echoes" --dry-run
fafnir prices delete --symbol OSCX --date 2026-09-08 -m "stale pre-split print" --dry-run
fafnir prices shift --symbol WLL --from 2004-01-01 --to 2022-07-01 --days 1 -m "..." --dry-run
fafnir prices rescale --symbol EQC --from 1990-01-02 --to 1997-10-16 --factor 20 \
    --volume-factor 1/20 -m "..." --dry-run
fafnir prices set --security-id 12325 --date 2012-08-01 --open 53.11 --high 53.32 \
    --low 52.71 --close 53.10 --volume 4012300 -m "<source>: <values read>" --dry-run
fafnir override list                                          # the record
fafnir override revoke 14 -m "FMP corrected it"               # undo one
```

- **Durable.** A deleted key is set aside by the calendar sweep, the per-symbol pull,
  the reconciliation and the price loader for as long as the override is active. An
  added or re-dated action is stored with `source = operator`; the loaders never
  overwrite it, and the reconciliation does not report it as withdrawn.
- **Recorded.** `--note` is required. A delete keeps the row as it stood in
  `detail`, so nothing is lost that `override list --json` cannot show.
- **Dry run is the real thing, rolled back.** It performs the edit — every refusal
  and constraint included — prints the factor change, and rolls back.
- **Factors are recomputed** in the same transaction. Follow with
  `fafnir dq recheck --check outlier` for the flags the correction settles, then
  `fafnir db refresh-marts`.
- **Deleting a bar on a real session** leaves a hole that `fafnir dq run` reports as a
  gap, and the loader will not refill it while the override stands. Do it only when
  no bar is better than the one stored; non-session bars (`--non-session`) have no
  such cost. A session that traded, with a bar whose values are wrong and an outside
  source that has the right ones, is `prices set` instead (below).
- **Revoking a delete does not write the row back** — run
  `fafnir ingest actions --symbols SYM` or `fafnir ingest prices --symbols SYM --from
  D --to D` to fetch the vendor's current version, with `--allow-secondary` in
  Sharadar mode. For a security Sharadar feeds, run `fafnir ingest sharadar-actions
  --backfill --symbols SYM` or `fafnir ingest sharadar-prices --backfill --symbols
  SYM`, which read the ledger's current full file. `--symbols` names the security
  holding the ticker today; for an older row on a reused ticker (ServiceMaster's
  beside Silvercorp's SVM) give `--security-id ID` instead. A re-date is two
  overrides; revoke both.

#### Bars at the wrong date or the wrong scale

Deleting is the wrong repair for a history whose bars are real prices filed under the
wrong key: FVI and WLL carry every bar one calendar day early (Sunday bars that are
Monday's session, no Fridays), and EQC's pre-1997-10-17 decade is stored at 1/20 of the
traded price. The vendor's payload has the same defect, so a re-fetch changes nothing.

- **`prices shift --days N`** moves every bar in `--from..--to` by N calendar days,
  prices untouched. The dry run prints bars per weekday before and after — a correct
  one-day shift turns `Sun Mon Tue Wed Thu` into five weekdays. A history that is only
  partly misdated shows Fridays in the *before* row; narrow the range. Refused, naming
  the dates: a bar landing on a stored bar outside the range, on a day the venue
  calendar has no session (`--allow-non-session` overrides it), in the future, or
  outside the venue calendar's span altogether — which `--allow-non-session` does *not* override, since
  a date the calendar has never heard of is a mistyped `--days`, not a holiday. Corporate actions stay
  where they are unless `--with-actions`; the dry run lists the ones in the range with
  their weekdays, so you can see whether the vendor misdated them too.
- **`prices rescale --factor F [--volume-factor V]`** multiplies every price (and
  vwap) in the range by F and volume by V, rounded to a share. The dry run prints the
  closes either side of both ends of the range, before and after — a correct factor
  turns both joins into ordinary sessions. Every rescaled bar goes through the price
  loader's own validation; one the loader would quarantine (sub-resolution, out of
  range) or flag (a range the rounding flattens) refuses the whole edit.
- **The fabricated split.** Where the vendor scaled a pre-split era by the ratio and
  also carries a split row to match (HUN 2014: bars 10x with a 10:1 split), the repair
  is both commands: `prices rescale` the era back to as-traded, then
  `actions delete` the split (or keep the split and leave the bars, if the split was
  real and only the bars are wrong — the raw jump on the ex-date tells you which).
  Doing one without the other applies the scale twice in the adjusted series.
- **Durable and undoable.** Each bar becomes a `delete` of the vendor's row (kept
  whole) and an operator `add` in its place (`source = operator`), all sharing one
  `edit` id. The price loader sets aside vendor bars on both dates. `fafnir override
  revoke <any id of the edit>` undoes the whole edit and writes the vendor bars back
  exactly as they stood — unlike a plain delete, whose undo leaves the key empty. A
  `--with-actions` shift is undone with them: the corporate actions it re-dated go
  back to their own ex-dates too, so the adjusted series cannot be left a session out.
- **An operator bar is not a target for other edits.** `prices delete`, a second
  shift or rescale over it, and a `security split-history` range that covers it are
  refused until the edit is revoked; plan one edit from the vendor's bars.
- **Follow with** `fafnir dq recheck --check outlier --check gap` (a shift can open or
  close gaps), then `fafnir db refresh-marts`. Adjustment factors are recomputed in
  the same transaction when the security has corporate actions.
- **History only.** A security still trading whose vendor keeps misdating or
  mis-scaling *new* bars is not fixed by an edit of the past; those arrive on dates
  the edit does not cover.

#### A fund's NAV stored distribution-adjusted before a seam: `prices unadjust-fund`

About one FMP-fed mutual fund in ten stores FMP's *distribution-adjusted* NAV before
some date and the raw NAV from it on (#381). `fafnir adjust` then counts every
distribution before that seam twice, and the raw closes understate the NAV (CGOAX,
2016-03-31: 7.755337 stored for a NAV of 15.68). Since v3.51.0:

```bash
fafnir prices fund-seams --verdict seam            # reads only; a few minutes
fafnir prices fund-seams --symbol CGOAX --json
fafnir prices unadjust-fund --symbol CGOAX -m "<seam, the raw NAV checked against>" --dry-run
fafnir prices unadjust-fund --all-seams -m "#381" --dry-run
```

- **The verdict.** `seam`: the closes are off the cent (FMP's six-decimal adjusted
  NAV) up to one date and whole cents after it, and the large distributions'
  ex-date drops agree (adjusted-like before, raw-like after; the table shows
  `adjusted/raw` counts each side). `raw`: no close off the cent. `adjusted_throughout`
  (off the cent to the end), `mixed` (off the cent only here and there) and `unclear`
  (the drops disagree with the decimals) are not repaired: look at them by hand.
- **The repair.** FMP's adjusted NAV is the raw NAV times one factor per
  distribution between the bar and the seam, `close_ex / (close_ex + amount)` on the
  raw ex-date close. Walking back from the seam's raw bar undoes it. On CGOAX this
  gives Yahoo's raw close to the cent (15.68, 18.96, 31.22 on 2016-03-31,
  2019-12-31, 2021-09-30). Prices are rounded to the cent and volume is unchanged.
- **Before writing,** read the dry run's notes: the multiplier on the first bar, the
  join at the seam (the last repaired close against the seam's raw one, an ordinary
  session's move), and the ex-date drops once repaired, which should all be
  raw-like. Check one or two funds against an outside raw NAV (Yahoo's chart API
  `close`, not `adjclose`).
- **Refused:** a split on or before the seam, bars before it from another vendor,
  or bars an operator already edited. FMP's adjusted series is then not this one
  transform of the stored bars.
- **Durable and undoable,** as a rescale: one edit per fund (kind `unadjust`),
  `fafnir override revoke <edit>` restores FMP's bars. `--all-seams` commits each
  fund as it goes; run it again to resume (a repaired fund reads `raw`).
- **Size.** Each bar is two `ops.operator_override` rows. The dry run of
  `--all-seams` gives the bar count; at several hundred bytes a row, check the
  database volume's free space first, and run it in batches with `--symbol` if it
  is tight.
- **Follow with** `fafnir dq resolve` for the `dividend_exceeds_price` flags #381
  left open (CGOAX, ENGIX, ENGLX, HIMGX, MMSRX, NESGX), which the recompute no
  longer raises, then `fafnir db refresh-marts`.

#### One wrong bar on a real session: `prices set`

**Use `set`, not `delete`,** when the session traded, the stored bar's values are
wrong, and an outside source has the right ones (since v3.10.0, #297). The DE-05
audit's cases:

- DHR 2012-08-01: the prior close was carried flat; Yahoo has 53.11 / 53.32 / 52.71 /
  53.10.
- BRZX 2026-11-16 and 11-17: stored at 17.80 on no volume, while it traded at 16.38
  and 16.42.
- TOVX 2026-11-23: volume stored as 0, against about 862k shares traded.
- MERCQ 2026-11-20: a flat 0.18 on 4.0M shares, against 0.24 on 984k.

Deleting any of these leaves a gap on a session that traded, which every return
series and the `gap` check pay for, and a re-fetch returns the same bar.

```bash
fafnir prices set --security-id 12325 --date 2012-08-01 --open 53.11 --high 53.32 \
    --low 52.71 --close 53.10 --volume 4012300 \
    -m "Yahoo chart v8 2012-08-01: O 53.11 H 53.32 L 52.71 C 53.10 V 4,012,300" --dry-run
```

- **Give the whole bar** (`--open --high --low --close --volume`, and `--vwap` if the
  source has one), as the source shows it. A vendor vwap is not carried over: it
  described the vendor's bar.
- **The note is the evidence.** Name the source and the values read there, as an
  audit verdict does.
- **The dry run** prints the stored and the new bar, and the closes either side, so
  you see whether the new close joins its neighbours.
- **Refused:**
  - a date with no stored bar (a missing session is not a wrong bar);
  - a day that is not a session on the venue's calendar (that bar is deleted);
  - a bar an operator already wrote (revoke that edit first);
  - a bar the price loader would quarantine (an OHLC inconsistency, a zero,
    sub-resolution or out-of-range price, a negative volume);
  - a bar equal to the stored one.
- **Stored like a rescale.** The vendor's bar is kept whole in a `delete` override
  and the operator's written in its place (`source = operator`), as one edit (`detail.transform.kind
  = set`). The loader sets the vendor's copy of the date aside, and `fafnir override
  revoke <edit>` writes the vendor's bar back exactly.
- **Factors** are recomputed when the close changes and the security has corporate
  actions: a dividend after the date is valued against it.
- **A label.** With `--reason data_error` (the default) the edit is exported as a
  `bar_corrected` label, expecting a wrong price's codes where a price changed and a
  wrong volume's where the volume did.
- **Follow with** `fafnir dq recheck --check outlier --check gap`, then `fafnir db
  refresh-marts`.

### A spin-off is a split row

**The rule: a spin-off is adjusted as one split row on its ex-date, whose ratio
carries the total-return factor (spin-as-split).** `core.corporate_action` holds
splits and dividends only, and the adjustment engine turns a split row into a price
factor, so this is the one form that puts a spin-off into the adjusted series. FMP
files its spin-offs this way; Sharadar's ACTIONS records them as `spinoff` events,
which `ingest sharadar-actions` keeps in `core.vendor_security_event` and never
converts. An operator adds the row.

The factor makes the ex-date's adjusted return a holder's total return: the parent's
ex-date close against itself plus what one parent share received, valued at the
spun-off company's ex-date close.

```
factor = parent_close_ex / (parent_close_ex + shares_received x spun_close_ex)
split  = 1 / factor, written N:D        # e.g. 224278:100000 for factor 0.44587
```

VHI, 2007-03-27 (0.4776 TIMET per Valhi share; Valhi 8-K): 13.95 / (13.95 + 0.4776 x
36.30) = 0.44587, so 224278:100000, and the ex-date adjusted return is +6.3%. A
distribution with cash in it adds the cash to the denominator (NVRI 2026-06-01).

```bash
fafnir actions list --symbol VHI --type split
fafnir actions delete 589630 -m "FMP's 1 - D/P spin factor: +15.3% on the ex-date against a holder's +6.3%" --dry-run
fafnir actions add --security-id 14556 --ex-date 2007-03-27 --split 224278:100000 --spin-factor -m "<filing, prices, formula>" --dry-run
```

`--spin-factor` marks the row a spin factor (`split_kind`, since v3.8.0, #283): it
adjusts prices like any split, and no share count or volume. Always pass it for a
spin-off; `actions list` shows the ratio as `224278:100000 spin factor`.

- **FMP's own factor is 1 − D/P,** the value distributed over the parent's close the
  session before. For a small spin-off the two agree; for a large one FMP's overstates
  the ex-date return (VHI: +15.3%, a 59% distribution). Replace it when the
  difference is material: delete FMP's row, then add the operator's.
- **No row is the other wrong answer.** Without one, the adjusted series shows the
  ex-date drop as a loss (CTVA 2026-10-01: −84%).
- **A spin factor that is not marked is read as a share change.** Every split row is
  `shares` until marked, and a `shares` row:
  - scales adjusted volume before the ex-date by the ratio;
  - puts share counts carried across the ex-date in the day's terms with it, so
    `mart.fn_daily_market_cap`, the screener and the factor panel overstate the cap
    by the ratio from the ex-date until the first balance sheet filed after it (VHI:
    255.9M shares, about 2.24 times its 114.1M, from 2007-03-27 to 2007-05-07).
  Marked `spin_factor`, it does neither, and the adjusted prices are the same.
- Name the filing, the prices and the formula in `--note`; the row is the record.

#### Marking spin factors

FMP's spin-offs arrive as split rows, and nothing in a ratio says it is one (21:20
is a stock dividend), so `fafnir actions mark-spins` marks what the warehouse's own
evidence names:

- **`operator_note`:** an operator's split whose add names a spin-off in its note
  (the repairs above);
- **`sharadar_spinoff`:** an FMP split on the ex-date of a `spinoff` or
  `spinoffdividend` in Sharadar's ACTIONS for the security's key
  (`core.vendor_security_event`), whose ratio is above 1. A spin factor's ratio is
  (P_ex + value) / P_ex, so it always is.

A ratio below 1 on a spin-off's date is a share consolidation, not a spin factor
(since v3.50.0, #384): spin-offs are often paired with a reverse split. The rule
leaves it a share split and `--all` says which case it is:

- **`round reverse`** (sides of 10 or less in lowest terms: 1:2, 1:3): the date's
  share split (EXPE 1:2 and TripAdvisor, 2011-12-21; SBRA 1:3, 2010-11-16). Leave it
  `shares`; if the spin-off's value is not in the adjusted series, add it beside the
  split (below).
- **`spin folded in`** (any other reverse ratio): FMP's product of the share ratio
  and the spin factor in one row (MSI 400:1617 is 1-for-7 with Motorola Mobility).
  Split it in two from the filing: delete FMP's row, then add the share split and
  the spin factor on the date.

Every other candidate is left a share split too: a ratio with a side of 1,000 or
more, or a spin-off event within 7 days of a split. `--all` lists them with the
nearest event, to classify by hand with `actions kind`, from the filing.

**An operator's `actions kind` is final.** A row whose kind an operator set (basis
`operator` in `ops.split_kind_change`) is never a candidate again, so a later
`mark-spins` does not undo `actions kind --shares`. Rows an earlier run marked
`sharadar_spinoff` with a ratio below 1 (before v3.50.0) are listed on every run,
until an operator sets each one:

```bash
fafnir actions mark-spins --dry-run --all
fafnir actions mark-spins
fafnir actions kind 3637912 --spin-factor -m "<filing: what was distributed, the formula>" --dry-run
fafnir db refresh-marts
```

- Each change is recorded in `ops.split_kind_change`, with its basis and evidence.
  `actions kind <ID> --shares` undoes a marking, recorded the same way.
- Adjustment factors are recomputed in the same transaction (the volume factor reads
  the kind). Adjusted closes do not move, but one case does: a cash dividend on a
  spin factor's ex-date is valued against the raw prior close, not re-based by the
  spin factor as a split's would be (#286's rule is for share splits).
- A re-run marks only what is new, so run it after a spin-off reaches both feeds.
- Rows that #384 names as likely the same case, to re-check from the filings: KSU
  665666 (1:2, 2000-07-13), WBD 20269 (1:2, 2008-09-18), RRD 661736 (1:3,
  2016-10-03; repaired by hand, below), ENOV 552001 (1:3, 2022-04-05) and HON 19605
  (1:2, 2026-06-29).
  The kind is the row's, and no loader writes it: FMP revising a marked row's ratio
  keeps it, and `actions redate` and `security split-history` carry it. A row that
  is deleted and comes back from the feed (a revoked `actions delete`) comes back
  `shares`; `mark-spins` marks it again where a rule holds.

#### A reverse split and a spin-off on one ex-date

A security can hold a share split and a spin factor on the same ex-date (since
v3.50.0, migration 0070, #392): `core.corporate_action` is unique on
`(security_id, action_type, ex_date, split_kind)`. The adjusted prices multiply both
in; adjusted volume and the share counts read the share split only. ENOV,
2022-04-05 (Colfax 1-for-3, then 1 ESAB per post-split share; ESAB closed at 44.88):

```bash
fafnir actions kind 552001 --shares -m "Colfax 1-for-3 (8-K)"
fafnir actions add --security-id 13992 --ex-date 2022-04-05 --split 163707:100000 \
    --spin-factor -m "ESAB, 1 per post-split share: 70.45 / (70.45 + 44.88)" --dry-run
```

The adjusted ex-date move becomes −1.6%, not −40%. For a row with the spin folded in
(MSI, LDOS, HLT, DD), delete FMP's row and add both halves: `actions add --split
1:7` and `actions add --split <1/factor> --spin-factor` on the date. A loader's
revision lands on its own row on the date, or on the share split, never on the
operator's spin factor; `override revoke` of either add removes that row only.

Before 0070 the spin factor had to go on a non-session day just before the ex-date
(RRD's 8292735 on Sunday 2016-10-02). That covers the same bars and needs no change.

### A dividend on a split's ex-date is per post-split share

**The rule (since v3.4.0, #286): when a split and a cash dividend share an ex-date,
the dividend is stored per post-split share.** `fafnir adjust` values it against the
prior raw close times the split's den/num, so a 1-for-2 doubles that close and a
2-for-1 halves it. The Sharadar loader already writes it that way:
`split_product_after` restores a dividend's split-adjusted `value` with the splits
*strictly after* its ex-date. FMP and operator rows are mixed. Before v3.4.0 the
rule was the reverse, and the factor read every such dividend against the
pre-split close.

AVZO, 2026-11-23 (Rallybio's merger distribution, with a 1-for-2): Sharadar filed
$27.80 per new share against a prior close of 15.47. Valued pre-split, the factor was
negative, so the dividend was skipped and the adjusted series fell 86%. Valued
post-split, (30.94 − 27.80) / 30.94 = 0.1015, and the dividend applies.

The adjusted move on the ex-date is then **+33%**, not the holder's +3.4%. A dividend
factor (P − D)/P makes the ex-date's adjusted return C₁ / (P − D) − 1, while a
holder's total return is (C₁ + D) / P − 1. The two agree only when the price falls by
exactly the dividend. For an ordinary dividend the gap is negligible. For a
distribution worth most of the price, the adjusted series amplifies whatever the
price did besides going ex. AVZO's ex-day close was 4.19 against 30.94 − 27.80 =
3.14 predicted, so the adjusted return is 4.19 / 3.14 − 1 = +33%. The holder's total
return was (4.19 + 27.80) / 30.94 − 1 = +3.4%. The spin-as-split formula above, which
divides by the ex-date close, is the one that gives a holder's return exactly.

`dividend_split_basis_suspect` names the rows the ex-day open says were stated
otherwise. Restate a pre-split amount (`fits: pre_split`) by **multiplying** it by the
split price factor s (den/num): a 1-for-10 is ×10, a 2-for-1 is ×½. The restated
dividend factor is then exactly the old (P − D)/P.

**Take the amount from the filing, not from the flag.** A vendor's amount can be on
neither basis. RIG's 2007-11-27 reclassification paid $33.03 in cash and 0.6996 shares
per old share (Transocean 10-K 2009). FMP stored 33.03 × 0.6996 = 23.11, so
restating that number would have given 33.03, not the right 33.03 × 2500/1749 =
47.21. A `pre_split` reading can also be wrong. EFSH's $0.13125 of 2022-08-03 was
declared per post-split share; its open was a real fall, so its flag is accepted,
not restated.

```bash
fafnir actions list --symbol OPNW --type dividend
fafnir actions delete <id> -m "pre-split amount on the 1:10's ex-date (#286): 0.15 per old share" --dry-run
fafnir actions add --symbol OPNW --ex-date 2026-09-29 --dividend 1.50 -m "<filing>; 0.15 per old share x 10" --dry-run
```

A `fits: no_dividend` row is a distribution the shares did not go ex on: usually one
filed twice, at its pre-announced date as well as its real one. Delete it, citing
the filing. Both commands recompute the factors.

### A dividend the close does not fall by

**The convention (owner, 2026-12-22, #490): fafnir keeps its own dividend factor,
not CRSP's.** `fafnir adjust` multiplies every close before an ex-date by
(P0 − D) / P0, P0 the raw close before the ex-date (on the post-split basis when a
split shares the date, above). So the adjusted series' ex-date return, and
`mart.fn_total_return_panel`'s `total_return`, is

    P1 / (P0 − D) − 1          fafnir
    (P1 + D) / P0 − 1          CRSP, a holder's

The two differ by D · (P1 − (P0 − D)) / (P0 · (P0 − D)). That is zero when the price
falls by exactly D, and second order when it falls by about D, so on correct data
they agree. They part only when the price does not move as the dividend says, and
then fafnir's return is larger by about the yield. That is almost always a dividend
that is misdated or spurious. QUIP's $7.00 special, redated to 1999-05-11, shows
14.00 / (19.375 − 7.00) − 1 = +13.1% here against (14.00 + 7.00) / 19.375 − 1 = +8.4%.
The 1999 phantom distributions repaired on 2026-12-21 (JEF, NRT, APT, ONIT, SHEN)
were found by these returns. Switching would rewrite every stored adjusted price and
hide that signal. A distribution worth most of the price magnifies the rest of the
day's move the same way (AVZO above).

**`dividend_no_drop`** (`dq run`, warn, one flag per dividend keyed by its
`ex_date`, `table_name = core.corporate_action`) flags the cash dividends where the
two part. For each dividend of a security that is not a fund or an ETF:

- P0 is the last raw close within 10 days before the ex-date, times the den/num of
  any split rows on the ex-date. P1 is the first close on or within 10 days after
  it that traded: a zero-volume bar is the vendor carrying the last trade's close,
  which cannot show a drop, so it is passed over, and a dividend with no traded bar
  in those 10 days is not judged (#496; on the first night 93 of the 770 flags read
  such a carry). m is the market's raw return over the same two dates, from `[dq] dorq_market`
  (SPY, the reference dorq uses; 0 before SPY's first bar, or with none).
- The **drop share** is (P0 · (1 + m) − P1) / D: 1 when the close fell by the
  dividend net of the market, 0 when it did not fall at all.
- **Flagged** when the drop share is below 0.5 (the midpoint of those two readings),
  D / P0 is at least 3%, and D / P0 is at least 6 times the security's noise: 1.4826
  times the median absolute raw close-to-close return of its last 20 returns before
  the ex-date (at least 10 of them, or it is not judged).

The two size rules keep ordinary dividends out. A 1% quarterly dividend on a stock
that moves 2% a day fails the midpoint on noise alone about two ex-dates in five,
and its phantom return, if it were one, is inside that day's move. Six times the
noise puts the midpoint three standard deviations out. The 3% floor stands in for
the noise rule on a series whose closes barely move, whose measured noise is zero.

Tuned on the 2026-12-21 classification of the 55 1999 distributions over 10% of the
price with no ex-date drop. From the classification's own closes (12 to 14 returns
each, the market taken as flat):

| Class | Rows | Flagged | Not flagged |
|---|---|---|---|
| A misdated (JEF, QUIP, FAJ) | 3 | 3 | — |
| B spurious (NRT, SHEN, APT, NHYDY, ONIT) | 8 | 7 | APT 1999-04-13, 5.8 × noise: one tick is 4% of a $0.75 price |
| C price not on the traded scale | 19 | 14 | 5 inside their noise (ARGO ×2, CXW, NMR, UL) |
| D probably real | 9 | 6 | CFKY, CKCRQ (noise); WTS: its same-day split row offsets the dividend, so the expected close is the close (drop share 1.0) |
| F funds | 16 | — | 16 skipped |

Each flagged row would need the market to have risen at least 4.7% that session to
clear, and an A or B row at least 7.0%.

The check reads one bounded index probe per dividend for its prior close, a second
only for a dividend of 3% or more, and the noise window only for those that did not
drop. On a synthetic warehouse (3.1M bars, 36,000 dividends) it took about 2.7
seconds, as long as the `outlier` scan over the same bars. `dq recheck --check
dividend_no_drop` re-runs it, and `ingest sharadar-actions --prune-outside-span`
closes the flag of a dividend it removes.

**Working one** is the playbook's (`.claude/skills/fafnir-dba/references/dq-playbooks.md`,
`dividend_no_drop`): find the session the close does fall by D (`actions redate`),
or show that the dividend is not the security's (`actions delete`), or accept it with
the filing when it is real and the price is what it is. A flag on a price series that
is off the traded scale (class C) is a price repair first.

### Separating two issuers held on one security

A reused ticker arrives from the vendor as one continuous history — Sotheby's to
2019 and a SPAC listed in 2026, both under `BID` — and the price loader stores all
of it on the security that holds the ticker today. The outlier check then flags the
jump where one issuer ends and the next begins, and `sparse_coverage` flags the
years in between. Deleting the old issuer's bars would lose the only copy of a
delisted company's history. Move them instead:

```bash
fafnir security split-history --security-id 6598 --to 2019-10-02 \
    --new-symbol BID --new-name "Sotheby's" -m "..." --dry-run        # read the plan
fafnir security split-history --security-id 423773 --from 2020-11-13 --to 2021-06-10 \
    --into-security-id 7027 --restore-deleted -m "..." --dry-run      # already held
fafnir security split-history --security-id 6598 --into-security-id 900123 \
    --undo -m "wrong boundary" --dry-run                              # take it back
```

- **What moves.** Bars and corporate actions dated `--from`..`--to` (from the first
  bar by default), and every DQ flag about one of those dates. Security-level flags
  (`sparse_coverage`) stay, for `dq recheck` to judge.
- **Where to.** `--new-symbol`/`--new-name` mints a delisted security with
  `source = operator` and a closed ticker period; the live ticker still resolves to
  the source. `--into-security-id` moves into a security that already exists; a
  session it already holds must match on every field — prices, volume and vwap — for
  the split to treat it as the same bar and only remove it from the source. Any
  difference refuses the split, because the source's row is the one that would be
  deleted.
- **Durable.** Each moved key stays suppressed on the source by a `delete` override,
  so a load of the ticker's full history does not put it back. A minted destination
  is never fed: every loader universe excludes `source = operator`, and an explicit
  `ingest prices --symbols` that resolves to one loads nothing. Moved actions are
  stored on the destination as operator rows.
- **The suppression is the moved vendor's.** It sets aside rows from the vendor
  whose rows the split moved (the override's `detail.row.source`, FMP so far), not
  every vendor. A vendor linked to the source by its own key serves the source
  issuer's row for a moved date, which is exactly the row the split left missing:
  `ingest sharadar-prices --backfill` and `--gap-fill`, and `ingest sharadar-actions`,
  load it. FMP's loaders still read every key. The NILE split of 2026-09-17 is the
  case: Blue Nile's 2004–2017 bars moved off the row Sharadar feeds as GPUS
  (formerly DPW, Ault), which then could not take its own bars for those years.
- **`--restore-deleted`** also moves bars in the range that `prices delete` had
  already removed (their rows are in the overrides). Those deletes stay in force.
- **Refused:** a range holding every bar the source has (that is `security merge`
  or a rename), a range that has not finished, one already split off, one holding a
  bar or action an operator re-dated or re-scaled (revoke that edit first — see
  above), and a blank note.
- **Undo** reverses exactly what the split recorded and deletes a minted destination
  left empty. It takes back **one split**: where two disjoint ranges were moved to the
  same destination, it undoes the most recent, so run it again for the one before. It
  is the only way back — `override revoke` on one of the split's own overrides is
  refused, because lifting one key's suppression while the destination keeps its copy
  would leave that session on both securities after the next load. It also refuses
  while the source holds a row of its own on a moved key (another vendor's, loaded
  since): putting the moved row back there would fail and its copy on the
  destination would still be removed. Delete those rows from the source first. Then run `fafnir dq recheck --check outlier --check gap --check
  sparse_coverage` and `fafnir db refresh-marts`, as after any split.

**The vendor-assisted path (#68).** When Sharadar knows the dead issuer, mint it from
Sharadar rather than as an operator row, so it carries its permaticker and Sharadar
can fill the dates FMP never had. `fafnir vendor overlap` finds these cases before
anything is minted: it flags the FMP security `vendor_history_overlap` (`kind =
dead_issuer`) with the dead issuer's permaticker, the overlapping range, its bar
count and five sampled closes against Sharadar's.

```bash
fafnir vendor overlap --dry-run                       # counts; writes nothing
fafnir vendor overlap                                 # flag, refresh, resolve
fafnir dq list --check vendor_history_overlap --detail
```

Then, for a flag whose samples agree (the FMP row holds the dead issuer's bars):
1. `fafnir vendor mint-delisted --permaticker K --allow-overlap` (#71) mints the dead
   issuer's row, empty, with `source = sharadar` and its link.
2. `fafnir security split-history --security-id <fmp> --from … --to …
   --into-security-id <minted row> -m "..." --dry-run`, then without `--dry-run`, moves
   FMP's bars for that era onto it. The destination is empty, so nothing conflicts,
   and FMP's bars keep `source = fmp`.
3. The Sharadar backfill (#75) then fills only the dates FMP never had.

Do **not** use `--new-symbol` here: it mints an operator row, which no vendor feeds.

Two other cases:
- **The FMP row is the dead issuer** (it is delisted, unlinked, and the samples agree):
  link it with `vendor link accept` instead of minting a second row.
- **The samples disagree:** the bars are another issuer's. Mint the dead issuer with
  `--allow-overlap` and move nothing. Check the ratio first: closes that disagree by
  one constant factor (×0.1, ×125) are the same issuer at FMP's wrong scale, not
  another issuer, and minting it would put its history on two rows.

The next `vendor overlap` resolves a flag once its overlap is gone.

**Warrants, rights and units are never minted** (ADR 0012). Sharadar files a SPAC's
unit as a common stock's secondary class, so `vendor overlap` and `mint-delisted`
read the ticker as the security-master loads do, with and without the number
Sharadar appends to a reused dead ticker (`HCMAU1` is a unit). Neither evaluates
one; `vendor overlap` resolves an open flag on one with a note naming the kind, and
both report how many they left out. `[general] exclude_instruments` decides which
kinds, and a declared symbol (`track add`) is kept.

### Venue transfers

A company that moves its listing to another exchange and keeps its ticker can
look delisted to the vendor. On 2026-10-05 ET, SUN, SUNC, USAC, DDS and DDT moved
from the NYSE to the Texas Stock Exchange (**TXSE**; never TSX, which is Toronto).
FMP's delisted feed reported each move as a delisting, its screener and profile
called each security inactive on the NYSE, and both froze them. FMP's price feed
went on serving their bars. [ADR 0014](adr/0014-venue-transfer-is-not-a-delisting.md)
records the design.

**What the nightly does now.** In FMP mode:

- **The delisting sweep** asks the price feed before stamping a recent delisting.
  If the vendor has bars *after* the date, the security is left trading and
  flagged `security_delisting_contradicted` (warn). Its `detail` holds the feed's
  venue, the bars after the date (count, first, last), and the median volume
  before and after.
- **The price universe** keeps a listed security with a bar in the last 30 days,
  whatever the vendor's `isActivelyTrading` says. When the universe load turns a
  row inactive while its last bar is within 5 sessions, it raises
  `security_inactive_but_trading` (info): often the first sign of a move.

In Sharadar mode, `ingest sharadar-universe` declines a `delisted` event that the
security's own bars contradict, flagging `security_delisting_contradicted`, and raises
`security_inactive_but_trading` (warn) on a fed security held inactive while it
trades, with `detail.next = venue_transfer` when the vendor lists the same ticker on
another venue ([A fed security held inactive](#a-fed-security-held-inactive)).

**Deciding a `security_delisting_contradicted` flag.** The bars cannot tell a move
between listed venues from a move to OTC, so the flag waits for you. Until you
decide, the sweep declines that record every night (`pending_decision`), and the
run is marked `partial`. Volume does not decide it either: USAC traded 18% of its
median on its first TXSE day.

1. Look for a public notice of a move: the issuer's investor relations or press
   releases, or the new exchange's listing alerts.
2. **It moved to another listed venue** → `security venue-transfer`.
3. **It left for OTC, or stopped trading** → `security delist`.
4. Neither is clear → leave the flag open. The security keeps loading.

```bash
fafnir security venue-transfer 12441 --venue TXSE --date 2026-10-05 \
    -m "NYSE->TXSE 2026-10-05 (Energy Transfer press release, 2026-09-10)" --dry-run
fafnir security venue-transfer 12441 --venue TXSE --date 2026-10-05 \
    -m "NYSE->TXSE 2026-10-05 (Energy Transfer press release, 2026-09-10)" --yes
fafnir security delist 4321 --date 2025-12-31 \
    -m "Left the NYSE for OTCQX (issuer notice)" --dry-run
fafnir db refresh-marts
```

**What `venue-transfer` does**, whether or not the sweep has stamped the security:

- **The dry run** prints:
  - the row before and after, and the ticker period it re-opens;
  - the bars after `--date` that show it trading on: for a security another
    vendor feeds (ADR 0015), that vendor's stored bars with volume, read from
    `core.daily_price` with no request; otherwise FMP's price feed (one request).
    FMP has been backup-only since 2026-11-07 and serves nothing for a fed row
    such as USAC after its move (#390);
  - the price watermark the next nightly resumes from;
  - the feed records it settles, and the flags it accepts or resolves.
- **The real run:**
  - reverses a stamped delisting, re-opening the ticker period it closed;
  - records the venue as an override the nightly load keeps, with the security
    active, until FMP names a venue other than the one it left (migration 0027);
  - accepts the contradiction flag for each feed record the move settles (the
    stamped delisting, and one dated `--date`), so the sweep declines them
    without asking, and resolves any `security_inactive_but_trading` flag;
  - records an audit row in `ops.ingestion_run` (source `operator`, endpoint
    `security-venue-transfer`).
- **It refuses** a ticker another listed security holds (fold that one in with
  `security merge` first), and one the vendor has no bar for *after* `--date`.
  A move to **OTC** is a delisting here: use `security delist`.
- **Prices load on their own.** The next nightly `ingest prices` resumes from the
  watermark, less the overlap, so the bars since the move arrive before `dq run`
  and raise no `gap` flags. A fed security's vendor goes on loading it as before.

**An announced move** (OBK, 2026-10-13) needs nothing in advance: the sweep and the
price universe keep it loading. Record it with `venue-transfer --date 2026-10-13`
once the vendor serves a bar after that date, whether or not it has been flagged,
stamped or turned inactive by then.

**A feed record dated otherwise than the move** raises one more flag the night the
sweep sees it. Run `venue-transfer` again, which accepts it, or `dq accept` it with
the same note.

**Checking a night's sweep.** The run records what it declined and why:

```sql
SELECT started_at, status, rows_inserted AS marked, rows_quarantined,
       params->'declined' AS declined, params->'prices_requested' AS requests
  FROM ops.ingestion_run WHERE endpoint = 'delisted-companies'
 ORDER BY started_at DESC LIMIT 5;
```

The `declined` reasons are:

- `known_transfer`: an accepted flag names the record (`venue-transfer` settled it);
- `pending_decision`: an open flag names it, and waits for you;
- `still_trading`: the vendor had bars after the date tonight, and a flag was raised;
- `fetch_failed`: the bars could not be read, so the sweep asks again tomorrow;
- `precedes_first_bar` and `traded_after`: the security's own bars contradict the
  delisting.

### A fed security held inactive

FMP's delisted feed reported many renames as delistings, and its screener then called
the old row inactive: NLOK when it became GEN, LVHB when it became BUFF. At the
Sharadar cutover (#125) those rows were linked by permaticker and fed, so each takes
the company's bars every night while fafnir holds it inactive on a ticker the company
no longer trades under. `stale` judges active rows only, and the marts' active
universe leaves them out. On 2026-10-24 there were 88.

**Found** by `ingest sharadar-universe` every night (step 4,
[ingestion.md](ingestion.md#sharadar-as-primary-universe-maintenance-93)): a
`security_inactive_but_trading` flag (warn, `detail.source = 'sharadar'`) whose
`detail.next` says what decides it:

```sql
SELECT s.primary_symbol, f.detail->>'vendor_ticker' AS vendor_ticker,
       f.detail->>'next' AS next, f.detail->'rename' AS rename,
       f.detail->>'held_by' AS held_by
  FROM ops.data_quality_flag f JOIN core.security s USING (security_id)
 WHERE f.check_name = 'security_inactive_but_trading' AND f.resolved_at IS NULL
   AND f.detail->>'source' = 'sharadar'
 ORDER BY 3, 1;
```

**`next = relist`**: list it trading again with `security relist`:

```bash
fafnir security relist 21009 -m "Innovator's LVHB, renamed BUFF 2020-07-17" --dry-run
fafnir security relist 21009 -m "Innovator's LVHB, renamed BUFF 2020-07-17" --yes
fafnir db refresh-marts
```

- **What it checks.** The vendor that feeds it lists the key live, and a bar with
  volume arrived within 5 sessions of the vendor's newest price date. A zero-volume
  row is not trading: Sharadar keeps printing them for a halted listing it has not
  called delisted. Otherwise it refuses.
- **What it changes.** A stamped delisting is reversed. Otherwise the row is listed
  as trading again. Where the vendor's ticker differs, the row moves to it by the
  rename sweep's rules (`repository.apply_rename`), dated by the vendor's own
  `tickerchangeto` event or `--rename-date`:
  - the old ticker's period ends the day before;
  - an empty row on the new ticker is folded in;
  - a stamped row is listed straight onto the new ticker, in the statement that
    reverses the stamp: its old ticker may be another issuer's by now. SATS was
    Strive's preferred four months after EchoStar became ECHO, and the listed rows
    of a source hold a ticker once, so listing the row on SATS on its way failed
    the merge with a `UniqueViolation` (2026-10-28);
  - the rename is recorded in `core.symbol_change` under the vendor, and its
    `symbol_change_conflict` flag closes.
- **The record.** The `security_inactive_but_trading` flags are resolved with the
  note, and an `ops.ingestion_run` row (source `operator`, endpoint
  `security-relist`) holds the row before and the rename.
- **What it never does.** No bar changes and nothing is deleted. `security delist`
  stamps it again.
- **The dry run** applies the change, shows the row after, and rolls it back.
- **It refuses:**
  - a row with history on the new ticker;
  - another listed row of the same source on the ticker the row would be listed on,
    named in the plan;
  - an open `security_delisting_contradicted` flag;
  - a row holding bars, and a delisting, from before its vendor link starts
    (`next = earlier_issuer`): an earlier issuer of a reused ticker, which
    `security split-history` separates first. A stamp with no bars before the
    link relists: RVI's row holds only Robinhood Ventures Fund I's bars, under
    Retail Value's 2022 delisting from FMP's delisted feed;
  - a same-ticker row the vendor lists on another venue: that is a move, and
    `security venue-transfer` records it and lists the row trading again.

  A rename onto another venue relists with a note: follow it with
  `venue-transfer` if the company moved.
- **The period a stamp closed** (`relist` and `venue-transfer` both read it,
  `repository.periods_closed_by_delisting`)
  is the row's period ending at the delisting date, unless a period of the ticker
  starts on or after that end: a later issuer listed it again, and re-opening
  would put two securities on it. An older issuer's period does not count, even
  though it starts after FMP's `1900-01-01` placeholder: OILT's 2011-2015 issuer
  and RVI's Retail Value (2018-2022), minted from Sharadar, hid the period their
  rows' stamps closed until #390.

**`next = venue_transfer`** (TXS, USAC, OILT on TXSE): [Venue transfers](#venue-transfers).
**`next = pending_decision`**: decide the open `security_delisting_contradicted` flag
first, the same way.

**`next = held`**: another row with history trades under the vendor's ticker
(`held_by`). Mostly that row is the same company, minted again by FMP's screener
under the new ticker with FMP's whole history, while the inactive row holds the
pre-rename years plus Sharadar's bars since the cutover: NLOK and GEN, NYCB and FLG,
68 pairs on 2026-10-24. Relist refuses them, and a plain `security merge` refuses
them too. Its guard needs the overlap equal and the identifiers to match, and the
two vendors differ for reasons that are not identity:
- **Rounding.** Sharadar's and FMP's copies of a session often differ by half a cent
  (NLOK and GEN disagree on 814 of 1,751 shared days).
- **Adjusted history.** FMP re-serves a renamed company's older history scaled for
  what came later: ALNT is 2/3 of AMOT before its 2021 3:2 split, BFH is 0.80 of
  ADS before the 2021 spin-off, FLG three times NYCB before its reverse split.
- **New identifiers.** A reverse split or a redomicile issues a new CUSIP.

Fold the re-mint into the fed row with `security merge --across-vendors`, naming
`held_by` first:

```bash
fafnir security merge 893 992 --across-vendors --dry-run      # GEN into NLOK
fafnir security merge 893 992 --across-vendors -m "Gen Digital: NLOK renamed GEN 2022-11-08" --yes
fafnir db refresh-marts
```

- **The guard reads the vendor, not the whole overlap.**
  - The survivor must be the fed row, and the vendor's master must list its key,
    live, under the victim's ticker.
  - The CIK must agree where both rows carry one, **or the vendor's master must
    give the fed key the victim's CIK**. A company that changes registrant is one
    security to the vendor, which then lists the new registrant's CIK, while the
    fed row keeps the old one: a redomicile (MTMT to MPU), a holding-company
    reorganisation (HHC to HHH), a de-SPAC under a new issuer (NCAC to PBM), a
    legal acquirer renamed (HTA to HR). The dry run reports that difference, with
    the vendor's CIK. Any other differing CIK is another registrant, and refuses.
  - At least 90% of the last 20 shared sessions must close within 1% of each
    other.
  - A differing CUSIP or ISIN is reported, not a blocker.
- **The fed row's bars win.** On a session both rows hold, the survivor's bar is
  kept, so the victim's adjusted copy goes. Its corporate actions from the
  survivor's first bar on go too, or a dividend would count twice. The dry run
  classifies the overlap (identical, within 1%, scaled, other) for the record.
- **Bars only the victim holds** move where they join the fed row's series: the
  nearest shared sessions agree within 1%. That covers GEN's Symantec years before
  NLOK's first bar.
  - **Bars that do not join** sit on another scale (CSU's SNDA prefix meets at
    0.94, IGAP's GCTK at 0.05). The merge refuses until you choose: `--unjoined drop`
    leaves them out, `--unjoined carry` moves them as they are.
  - **A split inside them** is not visible where the histories meet, so the dry run
    names any victim split before the survivor's first bar. Check those bars after
    the merge with `vendor correct --split-bearing --dry-run`.
- **The survivor takes the victim's name, CUSIP, ISIN and CIK**, which describe the
  instrument as it trades now; the run log keeps the old ones.
- **Then the survivor is relisted** on the vendor's ticker in the same transaction,
  by `security relist`'s own plan, so it refuses as relist does. The victim's
  `vendor_xref_*` flags are resolved, its other flags, overrides, corrections and
  watermarks move, and an `ops.ingestion_run` (operator,
  `security-merge-across-vendors`) records the evidence.
- **Not undoable.** The victim's id is retired, like any merge. The survivor keeps
  the fed row's id, the `merge-rename` convention (the row on the old ticker
  survives), so references to the re-mint's id (893 for GEN) must move to the
  survivor's.
- **`--force` does not apply.** The evidence is the guard.

Two exceptions are not one company held twice but two issuers on one row. BUFF held
Blue Buffalo until 2018 and FMP's copy of the Innovator fund after; CHGX held the
AXS fund until 2025 and a copy of Stance's. Separate those first
([Separating two issuers](#separating-two-issuers-held-on-one-security), or
`prices delete` and then `security delist` at the old issuer's end), and the fund's
own row becomes `next = relist`. Both were done on 2026-10-24.

### An FMP row left on a former ticker

The same company held twice the other way round: the fed row already trades on the
vendor's ticker, and FMP's row is left on the ticker the company was renamed away
from, inactive, with a copy of its history. MICS and RIME are the Singing Machine
renamed Algorhythm on 2024-09-09. `vendor link` flags the FMP row
`vendor_xref_ambiguous` with `reason = duplicate_of_linked`, naming the fed row as
`linked_security`: 909 of the 929 such flags on 2026-11-11 had this shape.

Plain `security merge` refuses most of them: the rename's new CUSIP, and rounding on
the shared sessions. Fold them with the same cross-vendor merge, victim first:

```bash
fafnir security merge 10114 10984 --across-vendors --dry-run
fafnir security merge 10114 10984 --across-vendors \
    -m "MICS renamed RIME 2024-09-09 (Sharadar 124528)" --yes
fafnir db refresh-marts
```

- **The guard reads the vendor's ticker history.**
  - The vendor's events must rename the fed key away from the victim's ticker
    (`tickerchangefrom`), and the survivor must already trade on the ticker the
    vendor lists the key as. On a chain (SMDM to MICS to RIME) the newest rename
    away from the victim's ticker counts.
  - Where the events date no rename but the vendor's master lists the victim's
    ticker among the key's related tickers, `--rename-date` dates it. A
    `--rename-date` that contradicts the events refuses.
  - The CIK must agree (zero-padding aside). The re-mint shape's allowance for a
    new registrant does not apply: nothing in the vendor's word says an older
    registrant's CIK was the key's. Where you know it was, a SPAC before its merger
    (AGC into GRAB), `--registrant-changed` says so: the difference is then reported,
    not a blocker, where the vendor gives the key the survivor's CIK. It puts the
    SPAC's pre-merger trading on the operating company's row, as the vendor carries
    it; decide that before passing it.
  - A delisted key does not refuse: the survivor is folded into as it stands, dead
    or alive, and nothing is relisted (the re-mint shape still refuses one).
  - The prices and the victim-only bars as for the re-mint shape above. "Today" is
    the last sessions the two rows share, the end of the victim's history.
- **The survivor keeps its own name, CUSIP, ISIN and CIK.** They are the current
  ones; the victim's are what the company was. The dry run reports the difference.
- **It is not relisted.** It trades on the vendor's ticker already.
- **The victim's ticker period moves into the survivor's history.** The merge
  deletes the victim's ticker periods with it, so the old ticker would address
  nothing. Instead it is recorded on the survivor, from the vendor's rename into
  that ticker (failing that, the victim's own period start, but never before its
  first bar: a period at the 1900 placeholder would claim a reused ticker's earlier
  issuer's dates) to the day before the rename away,
  and the survivor's period on the vendor's ticker (open, or closed at a dead
  company's delisting) starts at the rename: the
  history a rename applied in time would have left. `ticker_history` and `duk ph
  MICS` then reach the company. The dry run prints both periods, and refuses when
  the recorded period would overlap another security's period on that ticker (CHK
  held the old Chesapeake to 2020), or another security already starts the
  survivor's period there.
- **The run log** (operator, `security-merge-across-vendors`) records
  `mode = former_ticker`, the rename and the periods written.

### The fundamentals flags

`fafnir dq run` runs fourteen checks over the SF1 statements (#102), after the price
and security checks. `run_all` keeps its five keys and adds one per check; with no
statement tables (a database mid-migration) the new ones report 0 and run nothing.
The loader writes its own flags as it loads (#90). Every one has a playbook in
`.claude/skills/fafnir-dba/references/dq-playbooks.md` (*The fundamentals flags*).
`fafnir dq recheck` closes a flag of every one of them but
`fundamentals_unmapped_fields` once the check's own query no longer selects it: the
security has filed since, its statements have loaded, the vendor fixed a row, the
period's versions chain again after a repair on the host, or the check was
recalibrated. The six judgement checks (`fundamentals_gap`,
`fundamentals_currency_mismatch`, `fundamentals_suspicious_zero`,
`fundamentals_implausible_filing_lag`, `fundamentals_ytd_suspect` and
`fundamentals_version_chain`) gained their rule for the statements cutover
(DR-0914), which closes the thirteen checks' open flags by recheck. Coverage by
sector is in the `dq run` log.

**Recalibrated on production data (2026-10-28).** The first run over SF1 wrote about
308,000 flags, most of them what SF1 cannot express: noncontrolling and minority
interest, temporary equity, restricted cash, half-yearly and annual reporters, a
financial company's revenue net of losses. The checks now allow for those (the
playbooks say how), the identity and the cash-flow tie are one condition per period,
and two cash gaps that cancel are one flag on the balance sheet. After deploying,
`dq recheck` on those checks closes the flags the next `dq run` no longer writes.

#### What a restatement flag means

`fundamentals_restatement` says SF1's restated row for a period (MRQ, MRY) differs
from the version in force, so the loader added a version
([ADR 0018](adr/0018-bitemporal-fundamentals.md)):

- **Known from the load day.** SF1 does not date a restatement. The new version is
  `observed`, known from the day fafnir loaded it. The previous version's `known_to`
  is the same day. A read as of an earlier date still sees the figures as first
  reported, which is what a backtest should see.
- **One flag per security and run,** listing the periods and the fields that moved
  most, old against new. From the nightly it is `warn`: something was restated this
  week. From a backfill it is `info`: the backfill dates all of SF1's restated
  history to its own day, and most of it is a later filing's reclassified comparatives.
- **Nothing to repair.** The version is the record. Read the moves; an implausible one
  (a factor of 1,000, a sign) is a vendor error to check against EDGAR and report. Its
  fix arrives as a correction. Then resolve, saying what you read.
- **Not a correction.** `fundamentals_vendor_correction` is SF1 fixing its own
  first-reported row: the filing did not change, so no version is added. The row is
  replaced on the load timeline (`superseded_at`), and `fn_statements_as_of(as_of,
  load_as_of)` before the run reproduces what fafnir held.

```sql
-- A period's versions, both timelines.
SELECT version_no, known_from, known_to, knowledge_source, loaded_at, superseded_at,
       revenue, net_income
  FROM mart.v_income_statement_versions
 WHERE security_id = … AND period_type = 'annual' AND fiscal_date = '…'
 ORDER BY loaded_at, version_no;
```

#### Investigating a balance-sheet-identity failure

`balance_sheet_identity` compares total assets with total liabilities plus parent
equity, per period over its current versions, beyond the larger of 0.5% of assets and
1M of the reporting currency. `detail` carries the latest failing version's three
figures, the gap, the tolerance and a `reason`, and `versions` lists every failing
version.

1. **What is already allowed for.** SF1 has no balance for noncontrolling interest:
   where the period's income statement shows NCI income, a gap of assets over the rest
   is not flagged. Nor is one of up to 20% of assets before SFAS 160 (periods ending
   before 2009-12-15), when minority interest sat outside equity. A deficit with a
   gap of 20% of assets or more, or a shell company, is `temporary_equity`, `info`.
2. **Read the filing.** Find the balance sheet in the 10-K or 10-Q on EDGAR, and the
   line between liabilities and equity. Temporary (mezzanine) equity, such as
   redeemable preferred stock or redeemable NCI, sits outside both, and SF1 follows
   the filing. If the gap is that line, accept the flag and name it.
3. **One period or all.** Check the other versions of the period, and its neighbours:
   - a gap in one restated version and not the first-reported one is a restatement's
     reclassification;
   - a gap in every period is the company's structure, as in step 2;
   - a gap in one period alone, unexplained by the filing, is a vendor error.
     Report it.
4. **After a vendor fix.** A correction replaces the row under the same `version_no`.
   `fafnir dq recheck --check balance_sheet_identity` closes the flag once no current
   version of the period fails: dry run first.

The share that balances is in `scripts/fundamentals_report.sql`. The plan expects
over 99% (§13); a drop after a load is a load problem, not a hundred companies.

## Resolving vendor links

`fafnir vendor link` (the engine, [ingestion.md](ingestion.md#linking-to-a-vendors-identity))
links what it can prove from prices, and flags the rest `vendor_xref_unmatched` or
`vendor_xref_ambiguous`. A person decides those, and the decision is recorded with who made it and
why (#63). Every command takes `--symbol` or `--security-id`. `accept` and `reject` take `--by`
(default: the OS user) and `--dry-run`, and they commit before they print.

```bash
fafnir vendor link show META                    # links, rejections, open flags, candidates
fafnir vendor link show META --evaluate         # + what the engine decides today, with samples
fafnir vendor link accept --security-id 1234 --vendor-key 199059 \
    -m "B shares: CUSIP on the 10-K" --dry-run
fafnir vendor link reject --security-id 1234 --vendor-key 199058 \
    -m "the A shares" --dry-run
```

**`show`** writes nothing. Each candidate's status is one of:
- `linked`: the security's own open link;
- `candidate`;
- `rejected`;
- `no_overlap`: the ticker matches, but the dates never meet;
- `taken`: another security's open link holds the key. The engine still tests it: if it
  agrees, the security is `duplicate_of_linked`, naming the holder.

`--evaluate` prints the sampled closes. They are vendor data: keep them on the host.

**`accept`** opens a `match_method = manual` link:
- **When it starts:** `--from`, defaulting to where the two price histories meet.
- **What it resolves:** the security's open `vendor_xref_*` flags, with `--by` and the note.
- **A rejection of the same pair** is withdrawn.
- **What it refuses:**
  - a key another security's open link holds (a key is one security at a time: reject or close
    that link first);
  - replacing the security's own link when that link is its feed (moving a feed is #98's);
  - a start date on which a closed link to the same key already starts. Pass `--from` after it.
- **Any other open link of the security** is closed the day before the new one starts.

**`reject`** records the pair in `core.security_vendor_rejection`:
- **The engine** never proposes the pair again.
- **An open link to that key** is closed today, unless it is the security's feed.
- **The security's flags stay open:** it is still undecided, and the next `fafnir vendor link`
  looks again without the rejected key. Rejecting one of two `several_agree` candidates is
  usually enough for it to link the other.

Both decisions survive the engine:
- A linked security is outside the engine's scope.
- A rejected pair is never a candidate.
- The engine never moves a link, manual or not.

**Which to use for each flag:**

| Flag reason | Usual decision |
|---|---|
| `several_agree` | Reject the share class or duplicate that is not this security; the engine links the other. Or `accept` the right one when the evidence is outside the prices (CUSIP on a filing). |
| `duplicate_of_linked` | Another row of the linked security's issuer, usually a missed rename: fold it into `linked_security` with `security merge <security_id> <linked_security>` (dry run first). It moves the Sharadar link and any history the linked row lacks, and refuses when an identifier differs (a rename's new CUSIP) or the overlapping bars disagree: in #64 it merged 13 of 319 active duplicates and refused 306, which stay flagged. When the row is FMP's, left on a ticker the vendor renamed the key away from (the usual shape), use `--across-vendors` instead: [An FMP row left on a former ticker](#an-fmp-row-left-on-a-former-ticker). |
| `key_claimed_twice` | The same, with no live claimant on the vendor's current ticker: fold the rows; the next run links the survivor. |
| `price_disagrees` | Compare `duk -S db ph <SYM>` with `duk -S sharadar ph <SYM>`. A constant ratio is a split on one side only: fix that, then rerun. Noise means a different issuer: `reject`. |
| `no_candidate`, `insufficient_overlap` | Nothing to accept unless you know the key from elsewhere. Then `accept` with the evidence in `-m`. |
| `no_bars` | A shell with no history: `security dedupe`. |
| `vendor_history_disagrees` | Not a link question: the security is linked, and its samples listed in `detail.samples` disagree with Sharadar. `fafnir vendor correct` replaces them from Sharadar under ADR 0015, each replaced bar kept in `ops.vendor_correction`, and resolves the flag once every sampled date agrees ([ingestion.md](ingestion.md#correcting-fmps-bars-from-sharadar-75)). If the link itself looks wrong (`basis` `latest_price` or `identifier`, the confidence low, and the name differs), `reject` the key. |
| `not_covered_asset_type` | A mutual fund (about 4,600 in production); Sharadar does not price them. `dq accept` them, with a note. |

## Reconciliation

`scripts/reconcile.sh AAPL,MSFT,SPY,BRK-B [FROM_DATE]` compares a sample's raw closes
in the warehouse with FMP's, date by date, from `FROM_DATE` (default 30 days ago). The
weekly timer (`fafnir-reconcile`, Sunday 06:00 ET) runs it on
`FAFNIR_RECONCILE_SYMBOLS`. It reports; it does not overwrite. The script runs
`fafnir source reconcile` (#117), which can also be run by hand:

```bash
fafnir source reconcile AAPL,MSFT --from 2026-10-01
fafnir source reconcile AAPL --vendor sharadar        # the last 5 stored sessions
```

Each symbol's block names whose bars the warehouse holds, `warehouse (sharadar) vs
FMP` in Sharadar mode or `warehouse (fmp) vs FMP` for a security FMP feeds, and judges
each date by whose bar it holds there:

| Kind | Means | Verdict |
|---|---|---|
| `match` | the closes agree: exactly against the vendor that supplied the stored bar, within a cent or a basis point against another (`vendor correct`'s tolerance) | — |
| `corrected` | `vendor correct` replaced FMP's bar on that date (`ops.vendor_correction`) | expected |
| `operator` | an operator deleted, transformed or wrote the bar (`ops.operator_override`) | expected |
| `drift` | the stored bar is FMP's own and FMP now serves another or none, or FMP feeds the security and serves a bar the warehouse lacks | **DRIFT** |
| `differs` | the stored bar is another vendor's and FMP disagrees, or serves a bar the warehouse lacks | **DIFFERS** |
| `extra` | the warehouse holds another vendor's bar FMP does not serve: a gap the other vendor filled | — |

- **DRIFT** is the check it always was: FMP changed a bar it had served (a
  restatement, a late correction). For a security FMP still feeds, it is worth a look
  with `fafnir dq list --symbol X`.
- **DIFFERS** is the cross-vendor check, since the cutover: Sharadar's bar against
  FMP's. One date in a sample is usually one vendor's late correction. Many, or a
  level apart, is a split or a scale one vendor applied: look before deciding which is
  right.
- **When FMP serves nothing** for a symbol (an outage, or a tier without the
  unadjusted endpoint, #128), the symbol is compared with Sharadar over its last 5
  stored sessions instead, when `SHARADAR_API_KEY` is set: a check that the nightly
  loaded what the vendor serves. The block says so.
- **The exit status** is non-zero only when no symbol could be compared, so the
  timer's unit fails and the morning report shows it.

Corporate actions have their own automatic version of this, and it is not optional
housekeeping: in `calendar`/`auto` mode it is the only thing that can detect a gap in
the market-wide feed. `ingest actions` reconciles 1/`actions_reconcile_buckets` of the
universe against the per-symbol endpoints on every run, repairs what it finds and
raises `corporate_action_drift`. Setting the bucket count to 0 turns that off and
leaves the sweep unverified — do that only while running in `symbol` mode, where there
is nothing to verify.

It compares **raw** closes, and both sides are unadjusted — `core.daily_price` on one
side, FMP's `historical-price-eod/non-split-adjusted` (or Sharadar's `closeunadj`) on
the other — so a split in the compared window is not by itself a reason for the two
to disagree.

Once a second vendor loads, a vendor that outranks another replaces its rows only in
an explicit correction (ADR 0015), and each one is kept. `fafnir vendor corrections
list` shows them; `fafnir vendor corrections revert ID -m "why"` puts the replaced row
back exactly and recomputes the security's factors. See
[ingestion.md](ingestion.md#who-may-write-a-row-precedence-adr-0015).

## Treasury rates

The Treasury curve and the risk-free return (migration 0050,
[ADR 0027](adr/0027-treasury-rates-from-fred.md)). How the loader works is in
[ingestion.md](ingestion.md#treasury-rates-from-fred); what it stores, in the
[data dictionary](data_dictionary.md#economic-series-migration-0050-adr-0027).

### What the host needs

- **Migration 0050** (`fafnir db migrate`; an operator step). It creates the two
  tables and the mart seam and inserts the twelve series. Its down migration drops
  every stored rate: reload with `--backfill` after migrating back up.
- **The `dismal` command** (rtrimble13/dismal), installed where the `fafnir` user
  can run it, and named in `[fred] dismal_path` or `FAFNIR_DISMAL_PATH` if it is not
  on the nightly's `PATH` ([install_hetzner.md](install_hetzner.md#44-environment-file-secrets)).
- **`FRED_API_KEY`** in `/etc/fafnir/fafnir.env`. fafnir never reads it; `dismal`
  does, from the environment. A key is free from FRED.
- **Outbound HTTPS to `api.stlouisfed.org`.**

### The first load

```bash
sudo -u fafnir -H bash -c 'set -a; . /etc/fafnir/fafnir.env; set +a
  fafnir ingest rates --backfill --dry-run'      # every series, nothing written
sudo -u fafnir -H bash -c 'set -a; . /etc/fafnir/fafnir.env; set +a
  fafnir ingest rates --backfill'
```

Read the dry run before the real one. It is the first time this code meets FRED,
so check: every series answers (twelve lines, none `FAILED`); each one's span starts
where FRED's series starts; and `rejected` is 0. A series refused for its units is
FRED describing something other than a percent rate: stop and look. Every value of
a backfill is stored with an `estimated` vintage, the next weekday after its date.

Then check the read side:

```bash
duk yc -n 5                                   # the curve, from the warehouse, no note
psql "$FAFNIR_DSN" -c "SELECT count(*), count(rate_pct), min(trade_date)
                         FROM mart.fn_risk_free('1998-01-02', current_date)"
fafnir dq run                                 # rate_gap, rate_out_of_range, rate_stale
```

Expect some `rate_gap` flags from the history: an `info` flag for each stretch of
years the source did not publish a tenor, and a `warn` for each day the bond market
closed and the stock market did not, other than Columbus Day, Veterans Day and
MLK Day 1990–97 (which the check knows: `checks.RATE_BOND_HOLIDAYS`). Accept those with the reason
([playbook](../.claude/skills/fafnir-dba/references/dq-playbooks.md#rate_gap--sessions-with-no-rate)).

### Every night

`scripts/daily_update.sh` runs `fafnir ingest rates` before `db refresh-marts`, as
upkeep. The rates published today describe the last business day; the next session's
risk-free return reads them.

| Symptom | Meaning | Do |
|---|---|---|
| `dismal has no usable FRED API key` | `FRED_API_KEY` is not in the environment the command ran in | Add it to `/etc/fafnir/fafnir.env`; the nightly loads that file |
| `the dismal command was not found` | Not installed, or not on that `PATH` | Install it, or set `[fred] dismal_path` |
| Exit 75, `FRED could not be reached` | An outage or a rate limit | Nothing: the next night reads from ten days behind the last observation |
| `<CODE> FAILED: ... not percent` | FRED describes the series differently from its row | Do not load it; check the series id |
| `rate_stale` on a series | No new observation for more than five sessions | Read the last `rates` run's `params.failed_series` and `error_message` |
| `rate_carried` true on many sessions | The risk-free series is behind | The same; the return is being computed from an old rate, and says so |

After nights without a load, the catch-up dates what it missed by the release rule
on its own (a value more than seven days old when first seen is `estimated`). To
reload a span deliberately: `fafnir ingest rates --since 2026-11-01
--estimate-vintage`.

## TIPS

Treasury inflation-protected securities (migration 0078,
[ADR 0046](adr/0046-tips-reference-data-and-prices.md)): terms, auctions, the daily
reference CPI, and a price for every issue every business day, estimated unless you saved
Treasury's own. How the loaders work is in
[ingestion.md](ingestion.md#tips-terms-reference-cpi-and-prices); what they store, in the
[data dictionary](data_dictionary.md#tips-migration-0078-adr-0046).

### The first load

**Run it before spring 2027**, when Treasury retires the table that holds the reference
CPI from 2008 to November 2026. The host needs outbound HTTPS to
`api.fiscaldata.treasury.gov` and `www.federalreserve.gov`, and no key.

```bash
F="sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir"

# 1. The tables (seconds; nothing existing changes)
$F db migrate

# 2. The indicators: CPIAUCNS, DFII10, DFII20, DFII30. The FRED key is in the
#    nightly's environment file.
sudo -u fafnir -H bash -c 'set -a; . /etc/fafnir/fafnir.env; set +a
  cd /opt/fafnir
  S=CPIAUCNS,DFII10,DFII20,DFII30
  .venv/bin/fafnir indicators measure-lags --series $S   # lag rules 42, 21, 21, 21 hold?
  .venv/bin/fafnir indicators sync --dry-run             # four series to add
  .venv/bin/fafnir indicators sync --yes --pr N --reason "LP-5: TIPS inputs (#505)"
  .venv/bin/fafnir indicators backfill --series $S --dry-run
  .venv/bin/fafnir indicators backfill --series $S'

# 3. TIPS terms, auctions and reference CPI (about 20 seconds each)
$F ingest tips --dry-run
$F ingest tips

# 4. The price estimates since 1999 (about 30 seconds each)
$F ingest tips-estimates --dry-run
$F ingest tips-estimates
```

Then check it:

- `ingest tips` reports 110 TIPS and 272 auctions or more, over 142,000 index ratios
  checked, and nothing `REJECTED`.
- `ingest tips-estimates` reports about 224,000 estimates, to the last business day FRED
  has real yields for, and no note.
- A second run of either writes 0 new.
- `duk tips index -s 2026-12-31 -e 2026-12-31 --cusip 91282CRR4` gives an index ratio of
  1.00926, the one Treasury printed for that day's settlement.

If `measure-lags` proposes a longer lag rule than the inventory's, stop before the sync
and change the inventory first.

### Every night

`scripts/daily_update.sh` runs `ingest tips` after `ingest rates`, and
`ingest tips-estimates` after the indicators, both as upkeep. FRED has a day's real yields
on the next business day, so an estimate for Monday arrives on Tuesday night. The Fed
posts its curve about once a week; that night the week's estimates get a second version.

| Symptom | Meaning | Do |
|---|---|---|
| Exit 75 | Treasury or the Fed could not be reached | Nothing: the next night catches up |
| `no day after ...: DFII5, ... are not all held` | A real yield series is not synced, or its load failed | Step 2 above, or the last `indicators` run |
| `REJECTED` lines, exit 1; `tips_rejected` | The source sent something that was not stored | [Playbook](../.claude/skills/fafnir-dba/references/dq-playbooks.md#tips_rejected--the-source-sent-something-that-was-not-stored-error) |
| `tips_stale` | The reference CPI or the estimates are running out | [Playbook](../.claude/skills/fafnir-dba/references/dq-playbooks.md#tips_stale--tips-data-running-out-error) |

### Loading Treasury's own prices

An actual price takes an estimate's place in `duk tips prices`, and shows how far off the
estimate was. Worth doing on a day you build or value a ladder, in the evening, once the
closing price is posted:

1. Open Treasury's
   [price page](https://www.treasurydirect.gov/GA-FI/FedInvest/selectSecurityPriceDate) in
   a browser, choose the day, and save the page (HTML) or its CSV.
2. `fafnir ingest tips-prices FILE`, with `--date YYYY-MM-DD` for a CSV, which does not
   say its day. `--dry-run` first checks it.

Never script the page: its `robots.txt` asks automated readers to stay out. The saved
page's form was checked against the page of 2026-12-30. The CSV's was not, so read the
first one's dry run closely; a file in another form is refused, not guessed at.

## The indicator registry

An agent on the host works these runbooks through the
[`fafnir-indicators` skill](../.claude/skills/fafnir-indicators/SKILL.md) (EI-9, #346):
it reads the night, triages the `indicator_*` flags, and prepares, never runs, the
operator's backfills, calendar loads, purges and keyed re-runs. It runs a registry
write only with the owner's authorisation for that change.

The U.S. leading, coincident and lagging indicators (Operation Fafnir: Economic
Indicators, [the roadmap](plans/indicators-roadmap.md)) are registered from a
reviewed file, never by a migration
([ADR 0031](adr/0031-indicator-registry-lifecycle-and-classification.md)).
[`doc/indicators/inventory.toml`](indicators/inventory.toml) is the desired state;
`fafnir indicators sync` makes the registry match it. What exists so far is the
storage (migration 0057,
[data dictionary](data_dictionary.md#economic-indicators-migration-0057-adrs-00310032)),
the registry commands and the catalogue (EI-2), and the loader with its
measure-lags, calendar and replay commands (EI-3,
[ingestion.md](ingestion.md#economic-indicators-from-dismal)). The reads (EI-4,
migration 0058) are mart views and functions, read through `duk.datasource.macro`
([indicators.md](indicators.md)); with them come NBER's turn dates, loaded by
`fafnir indicators nber-sync` (the turns before 1980, known from a stated date,
need migration 0060). The checks are EI-5; the nightly step is
EI-9. The Treasury rates above are untouched: a separate family of tables,
unchanged byte for byte. The Phase 3 checks that close the operation, and an index of
every indicator document, are [the Phase 3 validation](indicators/validation.md).

### Applying migration 0057

`0057_indicators` creates nine tables, their triggers and the purge function, and
writes no row. It changes no existing object, so it takes seconds:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db status     # 0057 pending
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db migrate
```

Its down migration refuses while the event log, the landed documents or the
vintages hold a row: that history is not dropped by a rollback. Its header says how
to empty them deliberately, after a dump.

It merged numbered 0056, beside `0056_panel_bars` (3.23.0), and became 0057 in
3.24.0 before any release carried it. A database migrated from `main` in between
recorded it as 0056; `fafnir db migrate` moves that row to 0057 and records (or,
if its function is missing, applies) `0056_panel_bars`, changing no indicator
object. `fafnir db status` shows both as applied, or 0056 pending, before it runs.
A database migrated from the 3.23.0 release needs nothing.

### Applying migration 0058

`0058_indicator_mart` creates the indicator reads (mart views and functions, granted
to `fafnir_read`, `fafnir_app` and `fafnir_ops`), the NBER audit table
`core.nber_turn_event`, and a trigger that makes `core.nber_turn_announcement`
append-only. It writes no row and changes no Treasury object, so it takes seconds:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db status     # 0058 pending
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db migrate
```

Its down migration refuses while `core.nber_turn_event` holds a row.

### Applying migration 0060

`0060_nber_stated_turns` (3.29.0) adds `basis` to `core.nber_turn_announcement`:
`announced` for a turn the Business Cycle Dating Committee announced, `stated` for
a turn before 1980, known from the stated date 1980-06-03 (the owner's decision of
2026-12-07; [ADR 0033](adr/0033-indicator-panels-transforms-and-composites.md#amendment-2026-12-07-the-turns-before-1980-are-known-from-1980-06-03-migration-0060)).
Every turn already loaded becomes `announced`. The column is added with a constant
default, which PostgreSQL records without rewriting or updating a row, so the
append-only trigger is not tripped; the default is then dropped, so every later
insert states its basis. It also replaces `mart.v_nber_turn_announcement` (which
gains `basis`, keeping its grants) and the label function (a month a stated turn
decides reads `label_basis = 'stated'`). No Treasury object changes. It takes
seconds:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db status     # 0060 pending
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db migrate
```

Then load the 57 stated turns from the file ([below](#nber-turn-announcement-dates)):
the file's twelve announced turns are already loaded and unchanged, and the stated
ones are new keys. Its down migration refuses while any turn is `stated`: dropping
the column would make such a turn read as an announcement.

### Applying migration 0061

`0061_indicator_serving` (3.31.0, EI-6) is what serving the indicator reads
needs: `mart.v_indicator_release_calendar` (the release calendar, which the read
tiers could not reach in `core`), `mart.v_indicator_licence` (each series' licence
as served, a derived one as its most restrictive input) and
`ops.api_key.serves_third_party`. Every existing key becomes `false`: withheld
third-party series. It writes no other row and replaces no view or function, so it
takes seconds. **Migrate, then restart the API**, in that order:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db status     # 0061 pending
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db migrate
sudo systemctl restart fafnir-api                         # serve the new reads
journalctl -u fafnir-api -n 5 --no-pager                  # started, no fault
```

The running service holds the reads it imported when it started, so it serves
`duk macro` only after the restart; until then a `duk macro` command over the API
answers *this server has no read 'panel_indicators'*. Restarting before the
migration is the wrong order: the new code looks up each key's
`serves_third_party`, so every request fails until 0061 is applied. The MCP server
is started per session by its client and needs nothing.

Then issue the owner's key(s) that should read third-party series
([API keys](#api-keys)): `fafnir api key create NAME --third-party`, and revoke the
old one. Its down migration drops the two views and the column; every key is then
as it was.

### Applying migration 0062

`0062_indicator_composites` (3.39.0, EI-13) adds the composites' three tables
(`core.indicator_composite_computation`, `_read`, `_value`), their mart views,
and the reads that serve a composite: it replaces `mart.fn_indicator_value`,
`_obs_dates`, `_last_obs`, `_vintages`, `_panel_members`, `mart.v_indicator_latest`
and `mart.v_indicator_series` (a composite's method version), and
`core.fn_indicator_purge` (a composite's rows go with it; an input a stored
composite read is refused). It writes no row, so it takes seconds:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db status     # 0062 pending
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db migrate
sudo systemctl restart fafnir-api                         # serve the composites
```

Its down migration refuses while any composite computation is stored: purge the
composites first. It restores every replaced function and view as 0057 and 0058
wrote them (a test compares the texts).

### Applying migration 0069

`0069_indicator_published_within_period` (3.49.0) adds one column,
`core.indicator_series.published_within_period` (false for every row), the
place of the inventory's rule for a survey that publishes its month before it ends
([ADR 0035](adr/0035-indicator-loading-dq-and-operations.md#amendment-2026-12-15-surveys-published-within-their-period-3490),
decision 3 of 2026-12-09). It writes no row, so it takes seconds. The inventory
declares UMCSENT and NOCDFSA066MSFRBPHI; the registry learns it from a sync, which
needs the owner's authorisation (ADR 0031):

```bash
F="sudo -u fafnir /opt/fafnir/.venv/bin/fafnir"
$F db status                                       # 0069 pending
$F db migrate                                      # the operator's
$F indicators sync --dry-run                       # 2 updates: published_within_period false -> true
$F indicators sync --yes --pr N --reason "..."     # with the owner's authorisation text
$F dq recheck --check indicator_vintage_chain --dry-run
```

On the core load the recheck closes the surveys' 403 `available_before_period_end`
errors (UMCSENT 264, the Philadelphia Fed's 139) and leaves the two vintages ALFRED
dates 1961-08-29 for August 1961 (PAYEMS, UNRATE), which are the owner's. Its down
migration drops the column; the next `dq run` then flags the surveys again.

### Applying migration 0071

`0071_forecast_run_partition` (3.72.0, #364) adds one view,
`mart.v_forecast_run_partition`: every registered forecast file, current or not,
with `is_current` and `removed_at`, for `duk forecast … --run RUN_ID`. It writes no
row and changes no other object, so it takes seconds. Restart `fafnir-api` after it,
as after every release.

```bash
F="sudo -u fafnir /opt/fafnir/.venv/bin/fafnir"
$F db status                                       # 0071 pending
$F db migrate
sudo systemctl restart fafnir-api
```

A pinned read opens a superseded run's files for as long as they are in the store:
`fafnir forecast verify --prune-superseded` removes them after the retention period,
and a read of that run then refuses with the date they were removed.

### Applying migration 0070

`0070_split_and_spin_factor_on_one_date` (3.50.0, #392) changes two keys and no
row: `core.corporate_action` becomes unique on `(security_id, action_type, ex_date,
split_kind)`, so a share split and a spin factor can share an ex-date, and
`ops.operator_override`'s one active add per key becomes one per key and kind. Both
rebuild an index: about a minute on the host's 930k actions.

```bash
F="sudo -u fafnir /opt/fafnir/.venv/bin/fafnir"
$F db status                                       # 0070 pending
$F db migrate
$F actions mark-spins --dry-run --all              # the rows to re-check (#384)
```

Then repair the cases #392 lists, one at a time, from the filings
([A reverse split and a spin-off on one ex-date](#a-reverse-split-and-a-spin-off-on-one-ex-date)),
and `fafnir db refresh-marts`. Its down migration refuses while any date holds both
kinds: revoke the operator's half of each pair first.

### Applying migration 0065

`0065_regime` (3.44.0, EI-14) adds the regime tables (`core.regime_model`,
`core.regime_run`, `core.regime_probability`, append-only by trigger) and their
mart views, `mart.v_regime_realtime` among them. It writes no row and replaces
nothing, so it takes seconds:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db status     # 0065 pending
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db migrate
```

Its down migration refuses while any regime run or model is stored: they are the
real-time path, which a rollback would lose.

### `fafnir indicators sync`

```bash
fafnir indicators sync --dry-run                         # what would change
fafnir indicators sync --dry-run --format json           # the plan as one object
fafnir indicators sync --yes --pr 412 --reason "EI-3: lag rules and bounds"
```

- **Off a terminal** (a script, an agent), `--yes` or `--dry-run` is required; on a
  terminal it shows the plan and asks. A write needs `--reason` and `--pr` (the pull
  request that reviewed the file); `--by` overrides the login recorded as the actor,
  and `--authorised-by` records the owner's authorisation for an agent's sync.
- **A dry run writes nothing**: no event, no run row, nothing. It plans under the
  same lock as a real sync and rolls back.
- **One event per change**, in `core.indicator_event`: the actor, the reason, the
  pull request and the git commit of `inventory.toml` that was applied. A sync
  refuses an inventory with uncommitted changes, or one outside a git checkout, so
  the commit on the event is the content that was applied.
- **Active needs a lag rule and bounds.** A series the file would make active
  without `lag_rule_days` (a derived series needs none: its availability is its
  inputs') and `bounds` is refused. Nothing is defaulted.
- **A series is applied whole or not at all.** An entry with any refused part
  writes nothing; the other entries are applied. The command then exits 1.
- **Identity never changes**: `source`, `source_code`, `frequency`, `geography` and
  a composite's panel. A different series is a new code.
- **History is appended, in date order.** A series' first lifecycle and
  classification records hold from the start (`-infinity`), whatever dates the
  entry states. After that:
  - **retire**: add `retired_from = YYYY-MM-DD` to the entry. Loading stops from
    that date; the history stays, and a read as of an earlier date still has the
    series. A retirement is not moved once made.
  - **reactivate**: replace `retired_from` with `active_from`, a later date.
  - **reclassify**: change `panel` (or `canonical`, or the `empirical` evidence)
    and set `classification_from`, a date after the record in force. The record
    before it stays.
  A date that is not after the record it follows is refused.
- **Nothing leaves by sync.** A registered series the file no longer lists is
  reported and the command exits 1; retire it instead. A purged code in the file is
  refused: a purged code is never registered again.
- **Source-stated fields** (`units`, `seasonal_adjustment`, `release_id`,
  `release_time_et`) are set where the file states them and left alone where it
  does not. `measure-lags` prints what FRED states for the first three; the
  loader never writes them, and refuses a FRED series whose units or seasonal
  adjustment the registry lacks or FRED now states otherwise.

It exits 0 when the registry matches the file afterwards, 1 when anything was
refused or is registered but not in the file, and 2 on a usage error. Running it
twice changes nothing the second time.

**What the first sync will do.** Refuse all 46 entries of the approved inventory (47 before BAA10Y was dropped, 2026-12-09):
no fetched series has a lag rule or bounds yet, and no derived series or composite
has bounds. `measure-lags` proposes them for the FRED series from the vintages (the
inventory's header says so), and the sync applies nothing until a reviewed change
sets them.

### Single changes: `add`, `retire`, `reclassify`

For an operator in a hurry. Each writes one event with no inventory commit, and
prints the inventory edit that must follow in a pull request; until it merges,
`sync --dry-run` shows the file and the registry apart (and a sync refuses to undo
the change).

```bash
fafnir indicators add T10Y2Y --inventory ~/inventory.toml --yes --reason "..."
fafnir indicators retire HOUST --from 2027-01-01 --yes --reason "..."
fafnir indicators reclassify PERMIT --panel coincident --from 2027-01-01 \
    --yes --reason "..."          # --canonical "source": default, the current one
```

`add` reads the entry from the file given (a working copy holding it) under the
same rules as sync. Each takes `--dry-run`, `--pr`, `--by`, `--authorised-by` and
`--format json`.

### `fafnir indicators status`

Writes nothing. Lists every registered series (tier, source, state and since when,
panel of use, vintages held) and what `sync` would do. `--format json` adds
`in_sync`. It exits 0 either way. An agent on the host may run it and
`sync --dry-run`; it may run a sync only with the owner's authorisation for that
change, recorded with `--authorised-by` (ADR 0031 §2). The MCP `ops` profile's
read-only `macro_registry_status` tool reports the same registry: each series' state,
last availability and age, and licence as served (EI-6,
[#342](https://github.com/rtrimble13/fafnir/issues/342);
[agent.md](agent.md)).

### `fafnir indicators measure-lags`

Proposes each FRED series' lag rule, bounds, release, units and seasonal adjustment
from its whole ALFRED history, and prints the inventory lines to add. It **writes
nothing**: not the inventory, not the registry, not the database (it needs none).

```bash
fafnir indicators measure-lags --series PAYEMS,GDPC1,ICSA,INDPRO,UMCSENT
fafnir indicators measure-lags --tier core --format json > /tmp/proposals.json
fafnir indicators measure-lags --series PAYEMS --document PAYEMS=payems.json --offline
```

For each series: every vintage (`dismal fred data ID --vintages all`), FRED's
description (`--raw --meta --latest`) and its release (`dismal fred series release
ID`). The proposal, each line with its evidence as a comment:

- **`lag_rule_days`** (ADR 0032 §2): the longest first-release lag, plus 7 days,
  rounded up to a whole week, at least 7. A lag is the first vintage in which an
  observation has a value, less its period's end. Two kinds are left out, since
  their first vintage dates when history was filled in, not a release:
  - observations first valued in ALFRED's **first vintage**, which republished the
    back history and so dates when ALFRED began;
  - history **added later**: an observation first valued after a newer one was.
    Releases extend a series at its newest end, so a value appearing behind it was
    added to the history. Examples: PAYEMS back to 1939 in 1961, NFCI to 1971 in
    2017, USREC to 1854 in 2011. Observations first valued together in one
    vintage, as when a release catches up after a delay, all count. The count left
    out is in the comment and in `history_added_left_out` (3.36.0; before it, these
    made lag rules of decades).

  The median, the 90th percentile and the five longest lags are reported. A longest
  lag more than twice the 90th percentile is marked `REVIEW`, for example a delayed
  release such as the fall 2025 shutdown's. The rule is still the measured one, and
  a person decides.
- **`bounds`**: every value in every vintage, minimum to maximum, widened by half the
  range on each side and rounded outward to the power of ten below the half-range; a
  series never below zero keeps zero as its floor. This is fafnir's rule: ADR 0035 §4
  asks for bounds from the history and does not say how.
- **`release_id`**, **`units`**, **`seasonal_adjustment`**: as FRED states them.

It never invents a value: a series whose history has no first release after ALFRED's
first vintage, or whose values never change, gets no proposal for that line, and
says why (`# NOT PROPOSED`). A BLS or BEA series has no vintages to measure: its lag
rule and bounds are set by hand. A derived series needs no lag rule. `--document
CODE=PATH` measures a saved `dismal.fred.vintages` document instead of asking dismal;
`--offline` asks dismal nothing (no units, adjustment or release then). It exits 0
when every series got a lag rule and bounds, 1 otherwise, 75 when FRED could not be
reached.

The owner reviews the edit in a pull request; after it merges, `sync` applies it.

### Loading the indicators, in order

The first load on a host, each step the operator's:

1. **Install dismal v0.2.2**, pinned ([install_hetzner.md](install_hetzner.md#42-virtualenv)),
   with `FRED_API_KEY` (and `BLS_API_KEY`, `BEA_API_KEY` for those series) in
   `/etc/fafnir/fafnir.env`. `dismal --version` says 0.2.2.
2. **Migrate** to 0057 ([above](#applying-migration-0057)); EI-3 adds no migration.
3. **Measure**: `fafnir indicators measure-lags --series <the pilot six>`, then the
   rest of the core tier. Writes nothing.
4. **Edit the inventory** with the proposals (and the hand-set lines of any BLS, BEA
   or derived series), in a pull request the owner reviews and merges.
5. **Sync**: `fafnir indicators sync --dry-run`, then `--yes --pr N --reason ...`.
   The series become active.
6. **Calendar**: `fafnir indicators calendar --start 1990-01-01 --end <a year ahead>
   --dry-run`, then without `--dry-run`. Loaded before the vintages, so the loader
   can name each vintage's release date. On the first load its NAME column shows
   `-`: a release's name is filled by the backfill's release lookup (step 7), and
   later runs print it. FRED lists a release's dates to the end of the current year
   (the first load, 2026-12-12, held dates to 2026-12-31), not a year ahead; the
   nightly step re-reads the calendar so it keeps moving (below).
7. **Pilot**: `fafnir indicators backfill --series <the pilot six> --dry-run`, then
   for real, then `fafnir indicators replay` and a second `fafnir ingest indicators
   --series <the six>` that must add nothing
   ([backfill.md](backfill.md#economic-indicators-ei-3-ei-8)). Then gather the
   pilot review's evidence: `fafnir indicators pilot-review --format markdown`
   ([below](#fafnir-indicators-pilot-review)), with `df -h`, `free -h` and dismal's
   installed size beside it, posted to
   [#343](https://github.com/rtrimble13/fafnir/issues/343). The pilot review
   (EI-8) decides the full core load: the owner approves it there.

**The nightly step** (EI-9, 3.37.0; the composites since 3.69.0). `scripts/daily_update.sh`
runs, after `ingest rates` and as upkeep:

```bash
fafnir indicators calendar --start <35 days ago> --end <400 days ahead>   # UTC dates
fafnir ingest indicators                                                  # every active series
fafnir indicators composite update                                        # the composites (3.69.0)
```

The calendar is re-read every night because FRED lists a release's dates only to the
end of the current year, and `indicator_release_missed` and the report's expected
releases read it; a date already held stays, nothing is deleted. The load takes each
series' vintages from its watermark. Neither step can stop the night: a FRED outage,
a missing key or a dismal failure is reported (`!! ... failed` in the journal, a
failed run row, the INDICATORS section of the nightly report) and the next night
resumes. The daily unit reads `FRED_API_KEY` from `/etc/fafnir/fafnir.env` like the
rates step. To re-run one night by hand, the operator runs the same two commands with
the key in the environment (the one-line `sudo bash -c 'set -a; .
/etc/fafnir/fafnir.env; ...'` form of the backfill). A failed series is in its table
(`FAILED: ...`) and in `params.failed_series` of its run; the flags it raised
(`indicator_rejected`, `indicator_metadata_drift`) are in the DQ queue. A metadata
drift is resolved by checking FRED's change and, if it is the same series, putting
the new units or adjustment in the inventory and syncing; a different series is a
new code.

### The composites: `fafnir indicators composite`

`EI_LEADING`, `EI_COINCIDENT` and `EI_LAGGING` (ADR 0033 §5, cb_style_v1; EI-13,
[#347](https://github.com/rtrimble13/fafnir/issues/347)) are computed from their
members' stored vintages, as of every date on which a member gained one, and
stored as `derived` vintages (change-only) with what each computation read. How
to read them: [indicators.md](indicators.md#composites).

- `fafnir indicators composite measure [--composite CODE]` computes each
  composite's whole history from what is loaded and writes nothing: the range of
  its values and the bounds measure-lags' rule gives them. It works for a
  composite the inventory lists and the registry does not.
- `fafnir indicators composite update [--composite CODE] [--as-of DATE]
  [--dry-run]` computes every date after the last computation (the first run:
  the whole history) and stores what changed, in one ingestion run
  (`fafnir/indicator-composites`), committing every 250 dates. `--dry-run`
  writes nothing, not even the run row. It is incremental: a night computes only
  the dates its new vintages made (it re-reads the members' vintages to rebuild
  the state, a stream, not a load).
- `fafnir indicators composite rebuild --verify [--composite CODE] [--no-flag]`
  recomputes every stored computation from the set its rule names and compares:
  values, members present, base, the counts of what was read, and that no date a
  member gained a vintage lacks a computation. A difference is an
  `indicator_composite_mismatch` flag (error), once per composite and first
  date, and exit 1. It rewrites nothing: a fix is a new derivation version.

**A vintage loaded late** (a backfill of a past date) is read from the next
computation on: what was stored as of earlier dates is not rewritten, because
each computation records the vintage ids it could see (`vintage_high_water`).
`rebuild --verify` holds every computation to exactly that set, so a late load
is not a mismatch.

**First run** (each step the operator's; the inventory's members registered and
loaded, #344):

1. **Migrate** to 0062 ([above](#applying-migration-0062)).
2. **Measure**: `fafnir indicators composite measure --format json`. Writes
   nothing; takes the time of a first update (below).
3. **Edit the inventory**: each `[[composite]]` entry's `bounds = ["low", "high"]`
   from `measure`'s `proposed_bounds`, in a pull request the owner reviews and merges. Nothing defaults
   them: `sync` refuses a series without bounds.
4. **Sync**: `fafnir indicators sync --dry-run`, then `--yes --pr N --reason ...`.
   The three composites become registered and active.
5. **Update**: `fafnir indicators composite update --dry-run`, then
   `fafnir indicators composite update`. The first computes the whole history.
6. **Verify**: `fafnir indicators composite rebuild --verify`; exit 0.

From then on the nightly step above keeps them current (3.69.0): `composite update`
after `ingest indicators`, a few seconds a night. Before the sync it finds no
composite registered and does nothing.

Measured on a synthetic history at the core load's scale (about a million
vintages, 918,000 of them NFCI's weekly restatements; `scripts/measure_composites.py`):
see the timings in [the table below](#composite-timings).

#### Composite timings

Measured 2026-12-13 on a 4-core cloud container, PostgreSQL 16 on the same
machine, 1,018,860 synthetic vintages (917,540 of them NFCI's) and 16,938
Treasury rows; each command a process of its own, its peak resident set its own.

| Step | Wall time | Peak memory | What it did |
|---|---|---|---|
| First `composite update` (the whole history) | 137 s | 80 MB | 34,690 computations (EI_LEADING 26,454, EI_LAGGING 5,171, EI_COINCIDENT 3,065); 612,558 rows stored |
| `composite rebuild --verify` | 71 s | 109 MB | every computation recomputed; 0 mismatches, exit 0 |
| A night's `composite update` (1,319 new vintages) | 8 s | 82 MB | 2 computations, 692 rows |

The composites' three lineage tables then held 110 MB.

**A membership change** (a member added, retired or reclassified in the
registry) is refused by `update`: the stored computations read the old members,
and cb_style_v1 with other members is a new derivation version (ADR 0033 §5).

**The composites are not judged by the SQL checks or dorq** (derived vintages
are skipped, as for the derived spreads); `rebuild --verify` is their check.
Their bounds are required by `sync` and read by no check today.

### The regime runs: `fafnir regime load`

The business-cycle regime model ([ADR 0036](adr/0036-regime-probabilities-from-fu-artifacts.md);
EI-14, [#349](https://github.com/rtrimble13/fafnir/issues/349)) is estimated by fu
(`fu regime compute --as-of T`, its ADR 0012) on a composite as known at T, and
loaded here. What is stored is the **filtered probability** of each state
(contraction, expansion) for the run's reference month, the last month the composite
had as of T: a filtered probability, not a forecast. The tables are in
[the data dictionary](data_dictionary.md#regime-runs-migration-0065-ei-14).

```bash
fafnir regime load /var/fafnir/regime-artifacts/<run_id> --dry-run
fafnir regime load /var/fafnir/regime-artifacts/<run_id> [--json]
```

The load validates the manifest against the regime contract
([schemas/README.md](schemas/README.md)), refuses a run that did not converge,
recomputes the model's hash from its document, and refuses any file but
`probability.parquet` and `parameter.parquet` and any probability row but the
reference month's: a smoothed probability or an in-sample path cannot come in. A
model version is registered from its first run; a label already registered with
another document, or a document registered under another label, is refused, as is
a second daily (or backfill) run of a model for the same date. Then it **repeats
the input read**: the composite as of T through duk, with the arguments the
manifest's first lineage block records, and requires the same digest of
`[obs_date, value_exact]`, months, latest `realtime_start`, rows dated by rule and
derivation version. Loading is idempotent by run id. Exit codes: 0 loaded or
already loaded, 1 unexpected, 2 usage, 3 invalid or a registry conflict (nothing
written), 4 a DQ check refused it (its flag is written; nothing else).

| Check | Fires when | Severity | Key |
|---|---|---|---|
| `regime_input_mismatch` | the load's repeated read differs from the manifest's input record, or fafnir refuses the read (the run used data fafnir would not serve as of T) | error | `run_id`, `model` |
| `regime_probability_invalid` | a probability outside [0, 1], or the two not summing to 1 within 1e-9 | error | `run_id`, `model` |
| `regime_run_missing` | `fafnir dq run`: a model version with a daily run whose input composite has a vintage, available on D, that no daily or backfill run as of a date after D has used, judged from D + 2 (a night's grace) | warn | `model`, `available_on` |

**Triage.** `input_mismatch`: compare the detail's two sides. A late load of the
composite's members (the composite recomputed as of an earlier date) or a run made
against another warehouse is the usual cause; recompute the run with fu as of the
same date and load it, then resolve the flag by hand. `probability_invalid` is a
defect in fu: the owner's. `run_missing` closes when a run after the vintage loads
(the loader closes it, as does `fafnir dq recheck`).

**The real-time path** is `mart.v_regime_realtime`: per model version and as-of
date, the daily run, or the backfill run where there is none. The history before
the first nightly run is the operator's backfill (`fu regime backfill`, then a load
per artifact). Readers use `duk macro regime`, the API or MCP's `macro_regime`
([indicators.md](indicators.md#regime-probabilities)). The nightly step that runs
fu when a composite gains a vintage is [below](#the-nightly-regime-step).

### The nightly regime step

`fafnir-regime` (`scripts/regime_update.sh`, `regime.log`; 22:50 ET,
`After=fafnir-daily.service`, `Before=fafnir-dq.service`; 3.47.0, ADR 0036 §4) runs
`fafnir regime nightly`:

1. **The model** is `[regime] model_file`: the regime model file fu wrote and the
   owner published (`fu regime publish --yes`). It must be `published`, its document
   must hash to the hash it records, and that hash must be the one fafnir registered
   for its label. Unset, the step does nothing and exits 0.
2. **The plan** (read-only): the model's last daily or backfill run, and the dates
   its input composite's usable vintage changed, the day after each vintage's
   `available_on` (the rule `fu regime backfill` uses). The night's work is each such
   date after the last run, up to today. Most nights a composite gains no vintage and
   there is nothing to do.
3. **Compute and load**, one date at a time, oldest first: `fu regime compute
   --as-of T --run-type daily --model-file F --dsn [factor] fu_dsn --out [regime]
   artifact_dir`, then the load above, in the same process. The first failure stops
   the night. What loaded before it stays, and the next night starts from it.

```bash
fafnir regime nightly --dry-run [--today D] [--json]   # what tonight would compute
fafnir regime status [--json]                          # the morning report's REGIME
```

The summary is `regime-nightly.json` beside the logs (the latest) and a line of
`regime-nightly.jsonl` (the history); `fafnir regime status` reads it with each
model's latest real-time row and the open `regime_*` flags, and the morning report
carries it as REGIME.

| Status | Exit | Meaning | What to do |
|---|---|---|---|
| `loaded` | 0 | one or more runs computed and loaded | nothing |
| `nothing_to_do` | 0 | no vintage since the last run | nothing |
| `not_configured` | 0 | `[regime] model_file` is not set | nothing, until the first version is published and backfilled |
| `not_backfilled` | 1 | the model has no daily or backfill run loaded | the first run, below |
| `gap_too_large` | 1 | more than `[regime] nightly_max_runs` (10) dates to catch up | `fu regime backfill` over the gap, then a load per artifact |
| `misconfigured` | 2 | `[factor] fu_dsn` or `fu_bin` missing, or the model file unreadable | set it |
| `model_file_invalid`, `model_mismatch` | 3 | the file is a draft, was edited, or is not the version fafnir registered | deploy the published file; a changed document is a new version (ADR 0036 §2) |
| `compute_failed` | fu's | `fu regime compute` refused (4: the estimate refused, with its record and no artifact; 3: the input) | a refused estimate is the owner's: the model, not the night. Rerun the night once the cause is fixed |
| `load_failed` | the loader's | the load refused the run (3 invalid, 4 a DQ check) | triage the flag as [above](#the-regime-runs-fafnir-regime-load) |

**The first version's review** (fu#22) runs through the wrapper, as the agent
(3.88.0; [agent.md](agent.md) makes the folder and its ACL first):

```bash
H=/usr/local/sbin/fafnir-host
$H fu regime new --version 1 --out us_cycle_v1-1.json            # the draft
$H fu regime backfill-history --model-file us_cycle_v1-1.json \
   --from 1970-01-02 --to 2026-12-28 --include-lag-rule    # research runs (B); the window needs 120 months from 1960-01
$H fu regime evaluate --model-file us_cycle_v1-1.json --out review-1 --nber USREC
$H fu regime publish us_cycle_v1-1.json --dry-run                 # --yes is the owner's
```

Without `--include-lag-rule` a date before the composite's first published vintages is
refused (exit 3): its months rest on lag-rule dates. With it the run is pseudo real
time, and its manifest says so; only research runs take it.
The runs land in `<artifact_dir>/research/runs/us_cycle_v1-1/` and are never loaded;
the report is `<artifact_dir>/research/evaluations/review-1.md`. After publication,
`$H fu regime backfill-history` on the published file writes `--run-type backfill`
runs into `[regime] artifact_dir`, which step 2 below loads.

**The first run** (each step the operator's, after the owner publishes the first
version; fafnir [#350](https://github.com/rtrimble13/fafnir/issues/350)):

1. Migrate to 0065 and deploy fu at the release that published the version.
2. Backfill: `fu --format json regime backfill --from D --to T --model-file F
   --run-type backfill --dsn DSN --out [regime] artifact_dir`, then
   `fafnir regime load` each artifact it wrote, oldest first.
3. Set `[regime] model_file = F`, then `fafnir regime nightly --dry-run`: it plans
   the dates after the backfill's last.
4. `sudo scripts/install_timers.sh regime`.

Every row the step loads is a filtered probability; not a forecast. Nothing in the
step computes a later month's probability (EI-R15).

### `fafnir indicators pilot-review`

The evidence the owner's pilot review gate reads (EI-8,
[#343](https://github.com/rtrimble13/fafnir/issues/343); the master roadmap's
[gates](plans/operation-fafnir-indicators-master-roadmap.md#gates)). It **writes
nothing**: one read-only transaction (`SET TRANSACTION READ ONLY`), rolled back,
and no network call. It refuses a warehouse without migration 0057's tables or
0058's reads.

```bash
F=/opt/fafnir/.venv/bin/fafnir
sudo -u fafnir $F indicators pilot-review                     # the pilot six
sudo -u fafnir $F indicators pilot-review --format markdown > /tmp/pilot-review.md
sudo -u fafnir $F indicators pilot-review --series PAYEMS,GDPC1,ICSA,INDPRO,AWHMAN,T10Y3M \
    --format json                                             # a substituted pilot
df -h; free -h; du -sh /opt/dismal                            # the shell's facts, beside it
```

`--series` defaults to the pilot six (PAYEMS, GDPC1, ICSA, INDPRO, UMCSENT,
T10Y3M). T10Y3M stands in for BAA10Y, which the owner left out of the pilot on its
licence reading (2026-12-09, [ADR 0034](adr/0034-indicator-sources-precedence-and-licensing.md));
it is derived, so the pilot backfills the other five and the review computes it. `--inventory` names the file `vintages_measured` is read from (default the
repository's). `--format markdown` is what goes into the issue: a header with the
fafnir version, the series and the time it ran (the database's `now()`, labelled
as such: it is not evidence), then one table per section. `--format json` is one
object with sorted keys; every decimal is text, never a float.

What it reports, per series and in total:

| Section | What | A problem (`!!`) when |
|---|---|---|
| Registry | the latest lifecycle record, the lag rule, the bounds | the series is not registered or not active, or a fetched series has no lag rule, or any series no bounds |
| Vintages | distinct `realtime_start` dates stored, against the `vintage_dates` of the series' latest landed full-vintage document (ALFRED's own list as of that load; only stored dates up to its last one are compared, so a later nightly load is no difference), with the inventory's `vintages_measured` (Phase 0) beside | the counts differ, or a date is in one list and not the other (named), or no full-vintage document is landed |
| Size | per series: vintage rows and their bytes (`pg_column_size`), landed documents and their bytes as stored (after JSONB and TOAST compression) and as received, and the bytes per realtime period both ways; per table: rows, series held and `pg_total_relation_size`; beside the [sizing report](plans/indicators-sizing.md)'s estimates | never: the owner compares |
| Scale-up | each table's rows and bytes × 27 ÷ the series it holds: linear in the series count, to the core tier's 27 fetched series (28 before BAA10Y was dropped, 2026-12-09), and labelled ESTIMATE | never |
| Time | each `indicators-backfill` run that named the series: status, the run's wall time, the series' new and rejected rows, and its own seconds: from its landed documents' stamp (its transaction's start) to the next series' stamp, or the run's end | no backfill run names the series, a run did not end `success`, or it failed the series |
| DQ | the open `indicator_*` flags of the series, by check and severity, and dorq's newest shadow run beside them (shadow: gates nothing) | any open flag (the exit criterion is "DQ clean or explained"), no shadow run on file, or a series the shadow run did not judge |
| Hand checks | three as-of reads per FRED series: the 25th, 50th and 75th percentile of its distinct `realtime_start` dates (nearest rank, no randomness); for each vintage date V, the latest observation that vintage stored, read as of V + 1 day, strict, through `mart.fn_indicator_transform` (the read `duk macro` makes); the ALFRED page to open (choose vintage V) and the FRED API request that answers the same (add `&api_key=`) | fafnir serves no value, or a value or vintage other than the stored row's |

A person opens each hand check's ALFRED page and compares the value; the command
fetches nothing. A withdrawn value is served as no value, as ALFRED shows `.`.
`df -h`, `free -h` and dismal's installed size are the shell's, recorded beside the
output. Exits 0 whatever it finds, like `fafnir indicators report`.

### `fafnir indicators purge`

Deletes a retired series and everything stored for it: its vintages, landed
documents, lifecycle and classification records, and its registry row. The events
stay, with a `purge` event counting what went. It is the operator's alone: no MCP
tool reaches it, and only `fafnir_ingest` may call `core.fn_indicator_purge`.

```bash
scripts/backup_dump.sh                                    # a fresh dump first
fafnir indicators purge HOUST --confirm HOUST --dry-run   # what would go
fafnir indicators purge HOUST --confirm HOUST --yes --reason "..."
```

It refuses unless:

- the series is retired, and no other series takes it as an input;
- `--confirm` repeats the code;
- **a logical dump taken after the series' last write** is in the backup directory
  (`--backup-dir`, else `$FAFNIR_BACKUP_DIR`, else `/var/backups/fafnir`, the
  directory `scripts/backup_dump.sh` writes to). A dump is a `fafnir_*.dump` file
  that `pg_restore -l` reads; its listing must name this database, hold the data
  of the five tables the purge deletes from and the event log, and give a creation
  time (to the second, read in UTC) strictly after the series' last write: its
  latest event, lifecycle or classification record, vintage or landed document. A
  dump of only the indicator tables qualifies. The command lists every dump it
  passed over and why.

The dump is how a purge is undone: restore the series' rows from it
(`pg_restore -a -t ...` into a scratch database, then copy). A dump started while a
write to the series was still uncommitted could miss it; the loader stops for a
retired series, so a purge never races one.

### NBER turn announcement dates

The recession labels (`USREC`, `USRECM`) read as of a date use only the turns known
before it, from `core.nber_turn_announcement`
([indicators.md](indicators.md#recession-labels-and-nbers-dates)): the twelve the
committee announced (`basis = 'announced'`, known from each announcement) and the
57 before 1980 (`basis = 'stated'`, known from 1980-06-03). The table is loaded
from the reviewed file
[`doc/indicators/nber_turns.toml`](indicators/nber_turns.toml), 69 turns, in the
registry's style:

```bash
fafnir indicators nber-sync --dry-run                       # what would be added
fafnir indicators nber-sync --dry-run --format json
fafnir indicators nber-sync --yes --pr 412 --reason "NBER's turn dates, as read"
```

On a warehouse that loaded the twelve announced turns under 3.26.0, after
migration 0060 the dry run shows 57 to add (0 announced, 57 stated) and 12
unchanged; the write adds them, one `core.nber_turn_event` each, and edits none of
the twelve. On a warehouse that loaded none, it adds all 69.

- **A write needs** `--yes` (off a terminal), `--reason`, `--pr` (the pull request
  that reviewed the file) and a committed file: each turn and its
  `core.nber_turn_event` row record the file's git commit. `--by` and
  `--authorised-by` work as for `sync`. A dry run writes nothing.
- **Append-only.** A loaded turn is never edited (a trigger refuses it). A file
  that gives a loaded turn another date or source is refused for that turn, the
  rest is applied, and the command exits 1; no correction path is built yet, so
  such a change goes to the owner. A loaded turn missing from the file is reported,
  never removed, and also exits 1.
- **Idempotent.** A second run adds nothing.
- **What the file checks** before anything is written (file schema 2): each
  `turn_month` is a first of the month, `announced_on` is after it, `basis` is
  stated on every turn and never defaulted, `source_ref` is a page on
  www.nber.org, `evidence` is `DOCUMENTED` or `MEASURED`, peaks and troughs
  alternate, and announcements come in order. An `announced` turn cites its
  announcement page. A `stated` turn's month is before January 1980, its
  `announced_on` equals the file's `stated_known_from`, which must be 1980-06-03,
  and it cites NBER's chronology page. A person checks each date against the page
  it cites; no test can.
- **A loaded turn's basis is part of the turn**: a file that changes it is refused
  like a changed date.

### The catalogue

[`doc/indicators/catalogue.md`](indicators/catalogue.md) is generated from the
inventory, never edited:

```bash
fafnir indicators catalogue            # rewrite it
fafnir indicators catalogue --check    # fail when it is stale
```

The docs gate runs the check on every pull request, from the checkout without
installing fafnir (`PYTHONPATH=src python3 -m fafnir.indicators.catalogue --check`),
so a change to the inventory carries its regenerated catalogue in the same pull
request. A malformed inventory fails the check too.

### Indicator data quality

ADR 0035 §4 gives the gate on indicator data to fafnir's SQL checks; dorq runs
beside them in shadow ([dorq.md](dorq.md#indicators)). The checks run with every
`fafnir dq run` that runs the SQL engine (the nightly's included), after the rest,
on a warehouse with migration 0057; each reads only the indicator tables, and no
rate check reads them (a test holds both ways). Their flags are in the DQ queue
like any other, keyed by series code (`security_id` is empty).

| Check | Fires when | Severity | Key |
|---|---|---|---|
| `indicator_release_missed` | a release date the calendar expected for a series brought it no vintage (below) | warn | `series_code`, `release_date` |
| `indicator_stale` | the day after the next period's end plus the series' `lag_rule_days` has passed with no value for it | warn | `series_code`, `last_obs_date` |
| `indicator_out_of_range` | any vintage's value outside the registry's `bound_low`..`bound_high` (a value on a bound is inside) | error | `series_code`, `obs_date`, `realtime_start` |
| `indicator_rebased` | one vintage restates at least 12 observations, and 90% of those held just before it, by nearly one ratio (10th to 90th percentile within 0.5% of the median) that is not 1 (at least 0.5% from it) | warn | `series_code`, `realtime_start` |
| `indicator_vintage_chain` | an `available_on` before the period's end (`reason: available_before_period_end`; for a series the inventory declares `published_within_period`, or a derived one with a declared member or input, before the observation's own date), or a vintage not after the one before it (`out_of_order`) | error | `series_code`, `obs_date`, `realtime_start`, `reason` |
| `indicator_revision_outlier` | a revision (new value less the previous, or the log ratio where every value is positive) more than 10 robust deviations (1.4826 x MAD) from the series' median revision, over more than 20 revisions, and more than 10 units in the last decimal the two values state; a vintage on an annual or benchmark release date, or one revising 12 or more observations at once (a restatement), left out of both (ADR 0035, 2026-12-15) | warn | `series_code`, `obs_date`, `realtime_start` |
| `indicator_rejected` | the loader quarantined a value (EI-3) | error | `series_code`, `obs_date`, `realtime_start` |
| `indicator_metadata_drift` | the source's title, units, frequency or adjustment differs from the registry's (EI-3) | error | `series_code`, `field` |
| `indicator_composite_mismatch` | `indicators composite rebuild --verify` rebuilt a stored composite computation differently (EI-13) | error | `series_code`, `derivation_version`, `first_as_of` |

**When a release is expected.** A series' usual lag is read from its own latest 24
first releases (period end to ALFRED's first vintage): the fastest (`lag_min`) and
the spread to the slowest (`lag_spread`). A release date of the series' release is
expected when it is the first on or after the end of the period it was due to
publish next, plus `lag_min`; so a monthly series in a daily release is expected
once a month. It is judged once `lag_spread` nights have passed after it, and only
for dates on or after the series' first load. The flag's detail gives the release,
the period held, the date it was due from, the next release date and both lags.

Not built, and why: `indicator_mirror_disagreement` has no series marked for the agency
cross-check and no agency path to read (ADR 0034 §3 makes it extended-tier only):
the owner's decision.

**Triage.**

- `release_missed`: `fafnir indicators status` and the night's load
  (`fafnir indicators report`). A failed series reloads with the next night; a
  release the source moved is a calendar question (`fafnir indicators calendar`).
  A release that came late closes the flag on `fafnir dq recheck`.
- `stale`: the series stopped. Check the source; a series discontinued at the
  source is retired (`fafnir indicators retire`), not left to flag.
- `out_of_range`: the value or the bound is wrong. A bound too tight is widened in
  the inventory and synced; `dq recheck` then closes the flag. A wrong value is the
  source's, and its vintage stays (vintages are append-only, and the check judges
  every vintage, not only the latest): accept the flag with a note. A later
  revision does not close it.
- `rebased`: a reviewer confirms it against the source's notes (a new base year or
  unit). A rebasing is real data: accept the flag with the source's note, and
  check the registry's bounds and units still hold.
- `vintage_chain`: a loader or source fault, never a market event: the owner's.
- `revision_outlier`: compare with the source's release notes; a real revision is
  accepted.
- `composite_mismatch`: the flag's detail lists the first differences (date,
  month, stored and rebuilt). A stored row cannot change (append-only), so a
  mismatch means the vintage table changed under it (a purge, a hand edit) or
  the code computes differently from the version that stored it: the owner's.
  It is closed by hand once explained; a fix of the method is a new derivation
  version.

`fafnir dq recheck` covers the six SQL checks (it closes what no longer holds; the
two dated ones are judged on the US Eastern date); the loader's two and
`indicator_composite_mismatch` are closed by hand.

**dorq.** `[dq] dorq_indicators = true` (off by default) adds dorq's indicator
run, in shadow only, to `dq run --engine both`; `fafnir dq run --indicators-only`
runs it alone. `[dq] dorq_indicators_config` names another base profile than the
committed `etc/dorq/indicators/dorq.toml`. Its file is
`<dorq_shadow_dir>/indicators/<date>.jsonl`.

**Derived series are not judged.** dorq and the SQL indicator checks judge stored,
fetched series only. A derived series (T10Y3M, T10Y2Y, T10YFF, TOTALSL_PI) is
computed on read from inputs that are checked where they are held: the Treasury
rates by the rate checks, indicator inputs by these. Its registry bounds are
required (ADR 0031) but no check reads them today. `pilot-review` does not count a
derived series as one dorq missed (3.36.1).

**The nightly section.** `fafnir indicators report` (`--night YYYY-MM-DD`,
`--format json`) prints the indicators section of the morning email
([nightly_report.md](nightly_report.md)): the night's load, the releases expected
that night and whether each came, quarantined values, registry drift, the open
`indicator_*` flags, and dorq's shadow beside the SQL checks. It reads only.

## Industry classification history

Each security's SIC code over time, from SEC EDGAR filing headers (migration 0052,
[ADR 0028](adr/0028-point-in-time-classification-from-edgar.md)). How the loader
works is in [ingestion.md](ingestion.md#industry-classification-from-sec-edgar); what
it stores, in the
[data dictionary](data_dictionary.md#classification-history-migration-0052-adr-0028).
**The factor backfill (M9) does not start until this history is loaded and the
owner has signed off its review** (roadmap, M0b).

### What the host needs

- **Migration 0052** (`fafnir db migrate`; an operator step). It creates the landing,
  history and map tables and the mart seam. Its down migration drops every header
  read: a reload is the whole backfill again.
- **`[edgar] user_agent`** in `~fafnir/.fafnirrc` (or `FAFNIR_EDGAR_USER_AGENT`): a
  name and a contact address the SEC can write to, such as
  `"fafnir-warehouse ops@<your domain>"`. The SEC requires one; the command refuses
  to start without it. Use your own; the template's `admin@example.invalid` is a
  placeholder.
- **Outbound HTTPS to `www.sec.gov`.**

### The backfill, over several nights

About a million header reads at 8 a second, roughly 35 hours, plus one compressed
index (1 to 6 MB) per quarter. It must stay out of the nightly's window (22:30 to
about 00:45 Eastern, when `fafnir-daily` then `fafnir-dq` run): the nightly reads
EDGAR too, and the SEC allows 10 requests a second per host. Rehearse first:

```bash
F=/opt/fafnir/.venv/bin/fafnir
sudo -u fafnir $F ingest classification --backfill --from 2024Q1 --to 2024Q1 \
    --limit 50 --dry-run                     # rehearse: the first meeting with EDGAR
```

Then let `scripts/classification_backfill.sh` run it in the background (since
3.20.1). It needs an operator with sudo; run it from the checkout or anywhere else:

```bash
scripts/classification_backfill.sh start     # launch, or resume where it stopped
scripts/classification_backfill.sh status    # state, quarters done, rate, the last runs
scripts/classification_backfill.sh stop      # stop cleanly; `start` resumes
scripts/classification_backfill.sh log 100   # the worker's log
```

`start` launches a transient systemd unit, `fafnir-classification-backfill`, as
`fafnir` with the daily's environment file, log directory and hardening. Its worker
runs one long `ingest classification --backfill` from the watermark to the last
complete quarter (the nightly reads the current one), then
`ingest classification --rebuild` once. Each invocation spends minutes choosing the
securities with a CIK before it reads anything, so the worker does not run one
quarter at a time.

- **The nightly.** Before each launch the worker waits until `fafnir-daily` and
  `fafnir-dq` are idle with no queued job and neither timer fires within 30 minutes,
  three checks in a row. While the loader runs it checks every 20 seconds; when the
  nightly comes due it interrupts the loader, waits the night out and resumes by
  itself, about 05:45 UTC on weekdays. A daily started by hand is caught the same
  way, within 20 seconds. Before 3.22.3 the unit had `Conflicts=fafnir-daily.service`,
  which stopped the paused worker for good at every daily's start (2026-12-05, 03:31
  UTC); a backfill started with an older copy of the script needs `start` again each
  morning.
- **Stopping.** `stop`, like every interruption, sends SIGINT: the loader unwinds,
  its run is marked `failed` (`KeyboardInterrupt`), and every header batch committed
  (200 a commit) stays. A build cut short is rolled back whole. A restart re-reads
  the current quarter's index and skips what landed. Never `kill -9` it: that leaves
  the run at `started`.
- **EDGAR errors.** Since 3.22.1 (#322) the loader passes over a filing the SEC
  will not serve after its own retries (an HTTP 502 or 504, say), reads it once more
  at the end of the quarter after a 30-second pause, and records any still
  unanswered in the run (`unanswered` in `--json` and in `ops.ingestion_run.params`).
  The quarter still counts as read. Ten unanswered in a row, or more than 2% of a
  quarter's reads (and more than ten) still unanswered after the second read, mean
  EDGAR is down: the run ends with exit 75, after landing what it had read. Then, if
  that run landed new headers, the worker tries again a minute later and starts its
  count of failures over. Runs that land nothing (EDGAR is really down, or one filing never answers)
  wait 10 minutes each, and the worker gives up after six in a row. `start` resumes
  after that. On its first day (2026-12-04) the backfill landed about 2 headers a
  second, and a single 502 ended a run every 10 to 30 minutes. That made the
  original rule, six exit-75 runs in a row whatever they landed, end the backfill
  within two hours (3.20.1 fixed this before release).
- **Unanswered headers.** Each CIK has at most one chosen filing a quarter, so a
  header passed over only means a change of code is seen at that CIK's next filing.
  To fetch one later, read its quarter again: `ingest classification --backfill
  --from 1996Q2 --to 1996Q2`. Only the headers not yet landed are read, and the
  watermark never moves back. List them with
  `SELECT ingestion_run_id, params->'result'->'unanswered_filings' FROM
  ops.ingestion_run WHERE source = 'edgar' AND (params->'result'->>'unanswered')::int > 0`.
- **Empty quarterly indexes.** EDGAR serves the quarterly indexes of 2012 Q2, Q3
  and Q4 with their header and no filing (`form.gz`, `form.idx`, `master` and
  `company`, 214 to 462 bytes against 5 MB for 2012 Q1; checked 2026-12-09), while
  every daily index of those quarters is whole. Since 3.32.1 a quarter whose index
  lists no filing is read from its daily indexes, and the run says so (`from days`,
  `quarters_from_days` in `--json`); a quarter with neither stops the backfill
  there. A backfill run on an older version passed those three quarters in seconds
  with no header and moved its watermark past them. Read them again, after the
  backfill has finished (two loaders together pass the SEC's 10 requests a second):

  ```bash
  sudo -u fafnir $F ingest classification --backfill --from 2012Q2 --to 2012Q4
  ```

  It reads about 190 daily indexes and the headers they choose, builds the CIKs it
  landed, and leaves the watermark where it is. Since 3.32.1 neither watermark
  moves back: a `--from`/`--to` over an earlier quarter, or `--nightly --date` on
  an earlier day, reads it and leaves the watermark alone (before, a `--date` on a
  past day set the nightly's watermark to it, and the next nightly read every
  daily index since).
- **Days passed with no index (2026-12-07 on).** From 2026-12-07 EDGAR publishes
  a day's `company` index alone. Up to 3.33.0 the nightly read only `form`, took each
  such day for a holiday and moved its watermark past it, landing no header after
  2026-12-04. Since 3.33.1 it reads the `company` index, and a weekday with no index
  of either kind no longer moves the watermark. The days already passed are read
  again by date, after the deploy; the watermark does not move back:

  ```bash
  sudo -u fafnir $F ingest classification --nightly \
      --date 2026-12-07 --date 2026-12-08 --date 2026-12-09 --date 2026-12-10
  ```

  Add each later weekday the runs on 3.33.0 or earlier list as `(no index)`
  (`SELECT ingestion_run_id, params->'result'->'days' FROM ops.ingestion_run WHERE
  source = 'edgar' AND endpoint = 'daily-index' ORDER BY 1 DESC LIMIT 5`). Each day
  should print its index's filings and land headers.
- **The estimate is a floor.** `status` prices every quarter left at the size of
  the last finished one. EDGAR grew for years after 1993, so the true figure is
  higher until the late quarters.
- **Intervals arrive at the end.** Headers landed just before an interruption are
  built into intervals only by the final `--rebuild`, so `classification_missing`
  falls only then.
- **Where things are.** State, run history and the installed worker copy are in
  `/var/lib/fafnir/classification-backfill/`; the log is
  `/var/log/fafnir/classification-backfill.log`. A reboot ends the unit: `status`
  says the worker never recorded a stop, and `start` resumes.

To run it by hand instead, in slices outside the nightly's window, each resuming
from what is landed:

```bash
sudo -u fafnir $F ingest classification --backfill --from 1993Q1 --to 1999Q4
sudo -u fafnir $F ingest classification --backfill      # from the watermark to last quarter
```

Read the dry run first. It is the first time this code meets EDGAR at volume, so
check: `headers` shows reads and few `not on EDGAR`; `without a code` is small (it is
the count of headers whose block for the CIK gave no SIC code); and the `layouts`
in `--json` split between `legacy` (1990s) and `bracketed`. A slice that stops
(an outage, a kill) is run again as it was: what landed is not read twice, and the
watermark moves only over quarters read whole.

Then check the read side and the queue:

```bash
fafnir classification show AAPL               # its intervals, and how each is known
psql "$FAFNIR_DSN" -c "SELECT knowledge_source, count(*)
                         FROM mart.fn_classification_as_of('2005-06-30')
                        GROUP BY 1"
fafnir dq run                                 # the classification_* checks
```

### The industry map

The Fama-French 49 industries come from Kenneth French's data library ("Detail for
49 Industry Portfolios", the `Siccodes49` file). Download it on a machine that can
reach the library, copy it to the host, and load it as a version:

```bash
sudo -u fafnir $F classification map load Siccodes49.txt --version ff49-v1 --dry-run
sudo -u fafnir $F classification map load Siccodes49.txt --version ff49-v1
```

The parser is strict: every industry 1 to 49 once, ranges inside 0000-9999 and
upward, no SIC code in two industries. It loaded the published file unchanged on
2026-12-11 (`ff49-v1`, 5,054 codes, sha256 `5d0c29b0…c24827f`; the file is kept in
`/var/lib/fafnir/ref/`). If a later file's dry run refuses a line, report the line
rather than editing the file. The file's sha256 is stored with the version, and a
version never changes; a new file is a new version. `fu` reads its own copy of the
same file, checked by the same sha256 (fu ADR 0004), and keeps it in its repository's
`maps/`.
The model's own grouping (26 industries) is `fu`'s `maps/industry_map.csv`, checked by
the hash in the model's configuration. A `grouped` version can hold it here too, from
CSV (`--format csv`).

### Every night

`scripts/daily_update.sh` runs `fafnir ingest classification --nightly` after the
rates and before `db refresh-marts`, as upkeep.

| Symptom | Meaning | Do |
|---|---|---|
| `EDGAR needs a declared User-Agent` | `[edgar] user_agent` unset | Set it (above) |
| Exit 75, `left N filings ... unanswered` | An outage, or the SEC throttling: ten headers in a row, or over 2% of a day's, unanswered on two reads (one or a few are passed over and recorded instead, since 3.22.1) | Nothing: the next night catches up from the daily-index watermark |
| `unanswered N ... passed over` in the nightly's output | A few headers EDGAR did not serve on two reads; the day still counts as read | Nothing, usually; to fetch them, re-read the quarter with `--backfill --from Q --to Q` (above) |
| `EDGAR has no daily index for N weekdays in a row` | EDGAR published neither a `form` nor a `company` index for more than three weekdays: it has stopped publishing what the nightly reads, or moved it. The nightly built what it read before them; `index_missing` in the run's `params.result` lists the days, and the watermark stays before the first (since 3.33.1) | Look at `https://www.sec.gov/Archives/edgar/daily-index/YYYY/QTRn/` for what it publishes now; the nightly reads the days once they are readable |
| `HTTP 403` | The SEC refused the client, usually for its User-Agent or its rate. (A missing file's 403, EDGAR's `AccessDenied` XML, is read as absence since 3.18.1, not reported) | Check the user agent; lower `rate_per_sec` |
| `classification_stale` on a security | Its latest header is over six quarters old | A company that stopped filing, or a CIK the nightly does not reach: `fafnir classification show` |
| `classification_flip` | A code changed and changed back within four quarters | Read both headers on EDGAR; a header error is accepted with the evidence |

To rebuild every interval from what is landed (after a fix to the building rules):
`fafnir ingest classification --rebuild`. It reads nothing from EDGAR.

### The review, before the factor backfill

The owner signs off the history on one report (roadmap, M0b, "Review"):

```bash
psql "$FAFNIR_DSN" -X -f scripts/classification_review.sql > classification-review.txt
psql "$FAFNIR_DSN" -X -v seed=second -f scripts/classification_review.sql   # another sample
```

It is read-only and lifts the statement timeout for its own session; allow about ten
minutes. Its sections:

| Section | What it shows | Read it for |
|---|---|---|
| 0 | What is loaded; intervals resting on a form not public on its filing date | That list must be empty: a row means the 3.35.0 rebuild (`--rebuild`) has not run |
| 1 | Each year's last session: the coverage universe with a `filed` interval, a `carried_back` one and none, by count and by cap; the 15 largest with none on the latest | Years where cap without a code is material, and why (no CIK, no matched filer) |
| 2 | Code changes per year, across two-digit SIC and across Fama-French 49; the 50 largest by cap on the day | Spikes (2000 and 2001 were header-layout artefacts before 3.35.0), and changes a reader can judge by eye |
| 3 | Headers with no code, by year and layout, and how many keep a code in the field's text | Codes a rebuild would read (`code_in_text`) |
| 4 | Codes the published map leaves out | `fu`'s grouping places them (the unmapped bucket) |
| 5 | Twenty changes, a fixed sample per `seed`, with the EDGAR links of the filing that set the new code and the one before | Check each against the company's history |

The coverage universe here is fafnir's statement of `fu`'s: an own-class security, not a
fund or ETF by today's flags, with a bar and a market cap on the session. The gate
itself, 95% of **estimation-universe** cap on every month-end from 1999, needs `fu`'s
estimation universe: `fu industries census` (fu 0.13.0) reports it.

## Fund holdings

What the asset-class proxies and the index trackers held, from SEC Form N-PORT
(migration 0076, [ADR 0045](adr/0045-fund-holdings-from-nport.md)). How the loader
works is in [ingestion.md](ingestion.md#fund-holdings-from-form-n-port).
**One quarter is loaded first, and no other quarter until the owner has reviewed it**
(ADR 0045 §8).

The host needs migration 0076 (`fafnir db migrate`, an operator step; additive, every
table starts empty), and the `[edgar] user_agent` and HTTPS to `www.sec.gov` the
classification loader already uses. Run it outside the nightly window (22:30 to about
00:45 Eastern): the nightly reads EDGAR too, and the SEC's limit is per host.

### The one-quarter trial

```bash
F="sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir"

# 1. The list: eight proxies, eight trackers, two exceptions.
$F holdings funds add VTI EFA EEM IEI AGG BIL TIP MUB --purpose asset_class_proxy
$F holdings funds add SPY QQQ DIA IJH IWM VEA VWO BND --purpose index_tracker
$F holdings funds add DBC --purpose asset_class_proxy --no-nport \
    --note "commodity pool: files no Form N-PORT"
$F holdings funds add GLD --purpose other --no-nport \
    --note "grantor trust holding gold: files no Form N-PORT"
$F holdings funds list

# 2. Rehearse on one fund: reads the SEC, writes nothing.
$F ingest holdings --quarter 2026Q4 --fund SPY --dry-run

# 3. Load the quarter, and keep the report.
$F ingest holdings --quarter 2026Q4
$F holdings trial 2026Q4
$F holdings trial 2026Q4 --json > /tmp/holdings-trial-2026Q4.json
$F holdings show VTI --by-issuer
$F holdings show AGG --by-issuer
```

Step 3 reads one header for every filing of the funds' trusts. iShares Trust files
several hundred a quarter, so allow some minutes.

**Reading the trial.** `loaded`: the fund's report is stored. `no_filing`: the fund is
linked and filed nothing in the quarter. `unlinked`: no filing states the fund's
ticker under its CIK; look at the trust's rows in `landing.nport_filing`. `exception`:
it files none. RESOLVED is the share of net assets in positions fafnir holds as a
security: near 100 is expected for a US stock fund, and near 0 for a bond fund, since
fafnir holds no bonds. COMPANIES WITH A CIK is what counts there: the corporate
weight whose issuer is known, bonds included.

| What you see | What it means | What to do |
|---|---|---|
| `unanswered` | EDGAR did not answer for some filings | Run the quarter again; it reads only those |
| `refused` | A filing did not read; its document is landed | Report it. After a fix: `ingest holdings --rebuild` |
| `WEIGHT %` far from 100 | Derivatives or securities lending, or a misread | Compare with the filing on EDGAR before trusting it |
| Exit 75 | EDGAR is down or refusing | Try later |

To undo the trial while 0076 is still the last migration, `fafnir db rollback --steps 1`
drops its tables with everything loaded.

## The attribute snapshot

`fafnir ingest attribute-snapshot` records, per security, the exchange, the vendor
category, the trading currency and the fund and ETF flags, the attributes fafnir holds
only as of today and that `fu`'s estimation universe reads that way
([ADR 0030](adr/0030-estimation-universe-attributes-point-in-time.md)). Their history
exists only from the first snapshot on, so the step runs every night, after the
classification (`scripts/daily_update.sh`, an upkeep step).

```bash
F=/opt/fafnir/.venv/bin/fafnir
sudo -u fafnir $F ingest attribute-snapshot --dry-run     # counts; writes nothing
sudo -u fafnir $F ingest attribute-snapshot               # the first one: every security
sudo -u fafnir $F ingest attribute-snapshot --json        # nightly: the changes
```

The first run writes a row for every security (about 34,000); each later run writes
a row only for a security whose attributes changed, dated the run's day in US
Eastern time. Running it twice on a day replaces that day's rows; it refuses a
`--date` behind a snapshot already recorded. `attribute_snapshot_stale` flags a
snapshot that has begun and not succeeded for more than four days: a change made
while it is stopped is recorded when it next runs, dated that day. Check the run with
`SELECT * FROM ops.ingestion_run WHERE endpoint = 'attribute-snapshot' ORDER BY
started_at DESC LIMIT 3`.

`duk panel attribute-snapshots -s D -e D -o DIR` exports it for `fu`'s
`scripts/measure_estu_attributes.py --snapshot`, the measurement the M9 pilot review
reads.

## The short interest archive

`fafnir ingest short-interest` keeps every equity short interest file FINRA publishes
([ingestion](ingestion.md#short-interest-from-finra)). After migration 0077, load the
history once, outside the nightly window:

```bash
F=/opt/fafnir/.venv/bin/fafnir
sudo -u fafnir -H $F ingest short-interest --backfill --dry-run    # downloads and reads; writes nothing
sudo -u fafnir -H $F ingest short-interest --backfill              # about two minutes, 0.9 GB of database
psql "$FAFNIR_DSN" -c "SELECT count(*), sum(rows), sum(rows_rejected), min(settlement_date),
                              max(settlement_date) FROM mart.v_short_interest_file"
```

On 2026-12-31 that was 216 files, 4,107,122 rows, none rejected, from 2017-12-29 to
2026-12-15. The backfill lists any date FINRA no longer serves as `not at FINRA`. Those files were
saved on 2026-12-31, in the project's shared files as
`short-interest/finra-short-interest-2026-12-31.tar`, with their hashes: unpack it on the
host and run `$F ingest short-interest --from-dir DIR`. The host needs outbound HTTPS to
`cdn.finra.org`.

The nightly does the rest: a new file twice a month. If the history was never loaded, the
first night loads it.

| Symptom | Meaning | Do |
|---|---|---|
| `not at FINRA: 1 settlement date(s)` for the latest date | Not uploaded yet: up to a week after its publication | Nothing |
| `short_interest_missing` | A file more than ten days late | Look for it on FINRA's [files page](https://www.finra.org/finra-data/browse-catalog/equity-short-interest/files); the nightly takes it when it appears |
| `FAILED: no column ...` | FINRA changed the layout | A code change (`fafnir.sources.finra`). The nightly asks again for a year |
| `<date> replaced` | FINRA uploaded a changed file | Nothing: both versions are kept |

## The factor registry

The factor platform ([master roadmap](plans/operation-fafnir-master-roadmap.md)) is
being built in milestones. What exists so far is the `factor` schema (migration
0049, [data dictionary](data_dictionary.md#schema-factor)), the registry command,
and the loader with the Parquet store and the commands around it (milestone M6,
[below](#loading-factor-runs)). The nightly unit that runs `fu` and the loader
arrives with milestone M10; until then a run is loaded by hand.

### Applying migration 0049

`0049_factor_schema` creates the `factor` schema, its tables, its grants and the
ten `mart.v_factor_*` views. It changes no existing object and reads no data, so
it takes seconds. It is applied like every migration, by the operator, after the
pull that brings it:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db status     # 0049 pending
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db migrate
```

It needs no extension and no new role. The down migration drops the schema with
everything in it; its header says how to keep a copy first.

### Settings

`[factor]` in the rc file ([etc/fafnirrc](../etc/fafnirrc)):

| Setting | Default | What it is |
|---|---|---|
| `store_dir` | `var/fafnir/factor` | The factor store: Parquet files of security-level data. On the host, `/mnt/fafnir-data/factor`. |
| `artifact_dir` | `var/fafnir/factor-artifacts` | Where `fu` writes a run's artifact and the loader reads it. Beside the store, never inside it. |
| `artifact_retention_days` | 30 | Days an artifact is kept after its load, and a superseded run's files after they were superseded. |

`fafnir config get factor_store_dir` and `fafnir config get factor_artifact_dir`
print the first two for scripts. Both are on the data volume, and the store's
staging directory is inside the store, so a load's final renames stay on one
filesystem (ADR 0024 §3).

**Reading the store** (`duk factor exposures` and `specific`, milestone M7). A read
opens files under `FAFNIR_FACTOR_STORE`, else `[factor] store_dir` of the reading
process's `~/.fafnirrc`. For the HTTP API that is the `fafnir-api` service: give it
`Environment=FAFNIR_FACTOR_STORE=/mnt/fafnir-data/factor` (or a `[factor]` section in
its user's rc file), and read access to the store's files; a client never names a
path. A store the service cannot find answers *the factor store … is not a directory
on this host*; a file the register names but the disk lacks answers *… is registered
but not in the store*: run `fafnir factor verify --repair`.

### `fafnir factor registry sync`

`fu` owns the definitions of factors and models. fafnir stores them so that a run
can be checked against them and a reader can see what a model is. `fu` exports its
registry as one JSON file, and this command loads it:

```bash
fafnir factor registry sync registry.json --dry-run    # say what would change
fafnir factor registry sync registry.json
fafnir factor registry sync registry.json --json       # the plan as one JSON object
```

What it does:

- **Adds** factors, model versions and index definitions the warehouse does not hold.
- **Updates** what may still change: any factor's name, description, definition
  reference and version, inputs, lookback and status; and a model version that is
  still `draft`.
- **Publishes** a draft model version when the file says `published`.
- **Refuses the whole file** when it would change a model version that has left
  `draft`: a different configuration, a different factor set, a re-based index, or
  a return to `draft`. A change that alters outputs is a new model version
  ([ADR 0026](adr/0026-factor-outputs-load-from-run-artifacts.md)). Nothing in a
  refused file is written, including its harmless parts.
- **Never deletes.** A stored factor the file no longer lists is left as it is and
  named in the output. Retiring a factor is `"status": "retired"`: the row, its
  history and its lineage stay.
- **Never sets `production`.** That is fafnir's own command, with the loader (M6).

Running it twice changes nothing the second time. It exits 0 when the file was
applied or changed nothing, and 1 when the file was malformed or refused, with one
`Refused:` line per reason.

### The registry file

The shape is [`doc/schemas/factor-registry.schema.json`](schemas/factor-registry.schema.json),
and [`doc/schemas/examples/factor-registry.example.json`](schemas/examples/factor-registry.example.json)
is a small valid file. In outline:

```json
{
  "registry_version": 1,
  "factors": [
    {"code": "size", "name": "Size", "factor_family": "style",
     "definition_ref": "fu.descriptors.size", "definition_version": "1",
     "inputs": {"reads": ["panel_prices"]}, "lookback_sessions": 1,
     "first_observed_date": "1999-01-04", "status": "active"}
  ],
  "models": [
    {"name": "us_equity_v1", "version": "1", "model_family": "barra_xs",
     "start_date": "1999-01-04", "status": "published",
     "config": {"...": "the full configuration"},
     "config_hash": "<sha256>",
     "factors": [
       {"code": "size", "role": "style", "position": 0, "definition_version": "1",
        "orthogonalize_against": [], "descriptor_weights": {"log_market_cap": 1.0}}
     ],
     "indices": [
       {"factor": "size", "method": "pure_factor",
        "base_date": "1999-01-04", "base_level": 100.0}
     ]}
  ]
}
```

Three rules the schema cannot state, which the command enforces:

- A model's factor `position`s are exactly 0 to n-1, each once. They are the column
  numbers of the packed covariance matrix and of the exposure columns in Parquet.
- Every code a model names is in the file's `factors`.
- `config_hash` is the hash of the model document, below. A file whose hash does
  not match what it says is refused.

### The model hash

`config_hash` identifies a model version: two versions with different hashes are
different models, and the same hash under another name is refused as a duplicate.
`fu` writes it into every run's manifest, and the loader refuses a run whose hash
is not the stored one. Both sides compute it the same way:

1. Build the **model document**: an object with exactly four keys.
   - `model_family`
   - `start_date` (`YYYY-MM-DD`)
   - `config`
   - `factors`: the model's factors in `position` order, each an object with
     exactly `code`, `role`, `position`, `definition_version` (empty string when
     absent or null), `orthogonalize_against` (a list of codes, in order; empty
     when absent or null) and `descriptor_weights` (an object; empty when absent
     or null). The hash function applies these defaults itself.
2. Serialise it as JSON with object keys sorted, no whitespace between tokens
   (`,` and `:` as separators) and non-ASCII characters written as themselves.
   A number with an integral value is written as an integer, so `5.0` and `5`
   are one number with one hash; any other number is written in its shortest
   form that reads back to the same value (Python's `repr` of the float). NaN
   and infinities are refused.
3. Take the sha256 of the UTF-8 bytes, as lower-case hex.

The name, the version label, the status and the index definitions are not in the
document: none of them changes a number. `fafnir.factor.registry.config_hash` is
the implementation, and the example file's model hashes to
`0001f1cc35eca239ca028e1ca6a2223c66be87c7a8de9ecfd514c3bbc3fe7016`, which a test
pins on this side and `fu` reproduces on its own.

---

## Loading factor runs

`fu` computes a run and writes an artifact: a directory named for its `run_id`, with
`manifest.json`, the security-level Parquet files and five small files (ADR 0026
§1). `fafnir factor load` puts it in the warehouse. A run is loaded once; every
later step reads the store and the `factor` tables, not the artifact.

### `fafnir factor load`

```bash
F=/opt/fafnir/.venv/bin/fafnir
sudo -u fafnir $F factor load /var/fafnir/factor-artifacts/<run_id> --dry-run
sudo -u fafnir $F factor load /var/fafnir/factor-artifacts/<run_id>
```

Four steps, and a failure in any of the first three changes nothing a reader sees
(ADR 0026 §3):

1. **Validate.** `manifest.json` against the manifest schema; every file it lists
   against its sha256, rows, columns, Arrow types and dates; no file it does not
   list. Then the registry: the model version by name and version, with the
   manifest's `config_hash`; every factor and index the files name is the model's;
   the exposure files carry exactly the transformed columns the model's rule stores
   (`config.artifact.transformed_rule`, a rule for every style, and a `market_cap`
   column: contract version 2; a version 1 manifest is refused), and a style whose
   transformed value is recovered has its `restandardize_*` diagnostics on every
   date; every descriptor column of a descriptor file is a float32 descriptor a
   registered model names (its own model's for a modelled run, any registered
   version's for a descriptor-only run); every date is an NYSE session (a
   whole-run diagnostic has none). A
   draft model's research runs load; its daily and backfill runs wait for it to be
   published.
2. **Stage.** The security-level files are copied into `<store_dir>/.staging/<run_id>/`
   and verified there.
3. **Check.** The run-level factor checks run on the staged data (the
   [catalogue](data_dictionary.md#the-check-catalogue), and the DBA skill's
   playbooks). An `error` stops the load.
4. **Promote.** One transaction records the run in `factor.run`, replaces the small
   tables' rows for its dates, registers its files in `factor.partition`, makes it
   current in `factor.current_run`, and marks `superseded` any earlier run left
   current for no session. Then the files are renamed into place.

| Exit | Meaning | What to do |
|---|---|---|
| 0 | Loaded, or already loaded | Nothing. A second load of the same artifact does nothing, apart from finishing renames a crash left. |
| 1 | Unexpected error, the store or the filesystem included | Read the message. If the run was committed (it is in `fafnir factor runs`), `fafnir factor verify --repair` finishes its renames. |
| 2 | Usage error | |
| 3 | The artifact failed validation; nothing was staged | The message names the file and the check. A `run_id` already loaded from a different manifest is refused: a run is immutable, so a different result needs a new run from `fu`. |
| 4 | A factor DQ check failed on the staged data; nothing was promoted | The conditions are in the output (`--json`) and on the load's `ops.ingestion_run` row (`params.conditions`). Fix the cause in `fu` or its inputs and compute again. |

These are `fu`'s codes too (its ADR 0010), so the nightly script reads one table.
Warnings (`factor_coverage` holes, `factor_estu_size`, `factor_return_outlier`,
`factor_imputation_rate`) do not stop a load; they are written as flags.

### `fafnir factor runs`

```bash
sudo -u fafnir $F factor runs --model us_equity_v1 --since 2026-01-01
```

The loaded runs, newest first, with how many sessions each is still current for.
A run whose every session a later run recomputed is `superseded`; its record and
manifest stay for good (ADR 0026 §6).

### `fafnir factor verify`

```bash
sudo -u fafnir $F factor verify            # read every byte: checksums
sudo -u fafnir $F factor verify --repair   # finish renames, remove stale staging
```

The store against `factor.partition`: every registered file is published with its
rows and checksum; no file outside staging is unregistered; no staging is left over.
Exits 0 when the store matches (after any repair) and 4 when a problem remains.
`--repair` finishes a rename a crash interrupted (the file is in staging and
registered) and removes staging of a run the database never recorded. It never
deletes a published file: a `missing`, `row_count`, `checksum` or `unregistered`
problem is for a person. A missing file is restored from the backup copy
(`<backup_dir>/factor-store/`, below) or recomputed from its run's manifest
(`fu run reproduce`).

### Retention

`fafnir factor verify --prune-superseded` removes the files of runs superseded more
than `[factor] artifact_retention_days` days ago, with their register rows, and the
loaded artifact directories older than that under `artifact_dir` (ADR 0026 §7). The
nightly runs it (`scripts/daily_update.sh`, with `--quick`: footers only, no
checksums), as upkeep. The run records and manifests are never removed.

### Model versions: `fafnir factor promote` and `fafnir factor purge`

Both are the owner's decisions: run the dry run, read it, then `--yes`. The agent
may run either once the owner has authorized it (ADR 0010, amendment 2026-12-21):
`promote` as one item of a plan (level B), `purge` alone, one at a time (level C).

```bash
sudo -u fafnir $F factor promote --model us_equity_v1 --version 2 --dry-run
sudo -u fafnir $F factor promote --model us_equity_v1 --version 2 --yes
```

`promote` makes a published version with a loaded run production, and the name's
previous production version superseded (ADR 0026 §5). Do it after the version's
backfill is loaded and its diagnostics reviewed.

```bash
sudo -u fafnir $F factor purge --model us_equity_v1 --version 0 --dry-run
sudo -u fafnir $F factor purge --model us_equity_v1 --version 0 --yes
```

`purge` removes a version's exposure files and their register rows. It refuses the
production version and the version before it, whose files the retention rule keeps.
Run records, manifests and the small tables stay.

### Backups of the store

The store is outside the database, so `pg_dump` does not see it.
`scripts/backup_dump.sh` copies its published files to
`<backup_dir>/factor-store/` after each dump (`--no-store` skips it), and
`scripts/backup_offsite.sh` ships that copy with the dumps. A published file never
changes, so each is copied once. The copy does not follow the store's deletions: a
pruned or purged file stays in it until it is removed by hand. The store's location
for the script is `FAFNIR_FACTOR_STORE_DIR` (default `/mnt/fafnir-data/factor`).

## The nightly factor step

Each weeknight the `fafnir-factors` unit computes the day for the production model
and loads it (ADR 0029 §3). It runs `scripts/factor_update.sh`, which runs
`fafnir factor nightly`; the unit is ordered after `fafnir-daily` and before
`fafnir-dq`, so the DQ sweep sees the night's factor data. The decisions are in
`src/fafnir/factor/nightly.py`, and the agent's procedures for all of this are the
[`fafnir-factors` skill](../.claude/skills/fafnir-factors/SKILL.md).

### Settings

In `[factor]` of the service user's rc file (`etc/fafnirrc` documents each):

| Setting | Meaning |
|---|---|
| `nightly_model` | The model name the nightly computes, its production version (`us_equity_v1`) |
| `fu_bin` | The `fu` executable (`/opt/fu/.venv/bin/fu`; [releasing.md](releasing.md#deploying-fu)) |
| `fu_dsn` | The connection `fu` reads through, a `fafnir_app` member; `FAFNIR_FU_DSN` wins |
| `fu_state_dir` | Where `fu` keeps the state each run leaves for the next |
| `fu_sic_map`, `fu_industry_map` | The industry maps the production version was published with |
| `fu_config` | The model settings file, if the version was published with one |
| `fu_model_file` | The model file the version was published from (fu's `--model-file`), for every version but fu's built-in one: `/opt/fu/models/us_equity_v1-4.json` for v1.4 |
| `fu_diagnostics` | The diagnostics thresholds file, if not fu's defaults |
| `nightly_max_sessions` | The most sessions one night computes (10); a longer gap is a backfill |
| `nightly_min_bar_share` | A session's price load counts as complete at this share of the median bar count of the five sessions before it (0.95) |

The maps, `fu_config` and `fu_model_file` are part of the model's hash: the nightly refuses to
compute when the deployed `fu` with these files does not produce the production
version's `config_hash`. Install the unit with `sudo scripts/install_timers.sh
factors` (it is in the default set). Until a model is production, the step exits 0
saying so.

### What a night does

1. **Plan.** The sessions after the production version's last promoted session, up
   to the latest session whose price load is complete. A session counts as loaded
   only at `nightly_min_bar_share` of its baseline: a night killed inside the price
   load leaves a session that looks loaded and is not (2026-12-02), and it is never
   computed. A missed night is caught up by the next one, from the last promoted
   session.
2. **Identity.** `fu registry export` must give the production version's name,
   version and `config_hash`.
3. **Compute.** `fu compute --run-type daily` for the range, into `artifact_dir`.
4. **Load.** `fafnir factor load` of the artifact, in the same process.
5. **Diagnose.** `fu diagnose` on it.

The summary goes to `<log_dir>/factor-nightly.json` (the latest) and a line of
`factor-nightly.jsonl`; the unit's log is `<log_dir>/factors.log`. Plan a night
without running it:

```bash
sudo -u fafnir $F factor nightly --dry-run   # also checks the settings and fu's model
sudo -u fafnir $F factor status          # what monitor.sh's `factors` section reads
```

### A failed nightly factor run

Read `<log_dir>/factor-nightly.json`: its `status`, `exit_code` and `alerts` say
which step stopped. The night's prices are in whatever happened here.

| Status (exit) | Meaning | What to do |
|---|---|---|
| `loaded` (0) | Loaded and diagnosed clean | Nothing. |
| `loaded_with_breaches` (0) | Loaded; `fu diagnose` found thresholds breached | The load stays. Read the breaches (`duk factor diagnostics --breached`). Usually a market day; a breach on an invariant (`constraint_residual`, `pure_factor_max_error`, `index_consistency_max_error`) is a defect in `fu`: stop and escalate. |
| `nothing_to_do` (0) | The last promoted session is the latest complete one | Nothing; a re-run of a loaded night ends here. |
| `no_production_model` (0) | No version of `nightly_model` is production | Nothing until the model is promoted (M9). |
| `no_complete_session` (1) | None of the last 15 sessions has a complete price load | The price load is the problem: fix it first (`fafnir status`, the DBA skill). The next night catches up. |
| `not_backfilled` (1) | The production version has no promoted session | Load its history (below) before the nightly can continue it. |
| `gap_too_large` (1) | More sessions are missing than `nightly_max_sessions` | Backfill the range (below); the nightly then continues. |
| `misconfigured` (2) | A setting above is missing | Set it; run `factor_update.sh` by hand or wait for the next night. |
| `fu_config_mismatch` (3) | The deployed `fu`, with its maps and config, computes another model | Deploy the `fu` release and the files the production version was published with ([releasing.md](releasing.md#deploying-fu)). Never re-publish the version to match. |
| `fu_failed` (1-4) | `fu registry export` failed | Read the message; usually `fu_bin` or a map file. |
| `compute_failed` (1-4) | `fu compute` failed: `3` an input (a read, the state, the maps), `4` an output invariant | `3`: the alert names the input; fix it and re-run. `4`: a defect in `fu` on this data: escalate, do not re-run until it is understood. |
| `load_failed` (1, 3, 4) | The load refused the artifact (`3`) or a factor DQ check failed on it (`4`); nothing was promoted | As [`fafnir factor load`](#fafnir-factor-load)'s exit table says. A `1` after a commit: `fafnir factor verify --repair`. |
| `diagnose_failed` (1) | `fu diagnose` itself failed; the load is kept | Run it by hand on the artifact; the run's diagnostics are in the store either way. |

Re-run a night after fixing the cause (it computes only what is still missing):

```bash
sudo -u fafnir -H bash -c 'set -a; . /etc/fafnir/fafnir.env; set +a; \
    cd /opt/fafnir && FAFNIR_LOG_DIR=/var/log/fafnir scripts/factor_update.sh'
```

### A backfill of a date range

A gap longer than `nightly_max_sessions`, a model version's history, or a range to
recompute. `fu backfill` computes it in chunks, resumable; each chunk's artifact is
loaded in date order. Use the nightly's `--state-dir`, so the nightly continues
from where the backfill ends.

Run it under a 4 GB memory cap, the backfill's budget since 2026-12-19 (fu's
`docs/performance-budgets.md`; the nightly unit stays at 2 GB). The full year 2025
peaked at 1,985 MiB under 2 GB on fu 0.22.0 (fu#45), too close to that cap for a
longer range. `--chunk year` (fu's default) pays the year's reads once.

**Never at the same time as norn's forecast backfill** (ADR 0043 §6). Both take an
exclusive `flock -n` on `/var/log/fafnir/backfill.lock`, so the second one to start
refuses at once rather than competing for memory. `--wait` keeps `systemd-run` (and
so the lock) held until `fu` exits. A range longer than a few weeks (a model
version's history; M9's full history is about 7 hours) also runs wholly outside the
nightly window: not between 22:00 and 01:00 ET (the nightly and its DQ run), nor
between 03:45 and 05:30 ET (the dump and the offsite copy). For a 7-hour run, start
between 05:30 and about 14:30 ET.

```bash
FU=/opt/fu/.venv/bin/fu
sudo flock -n /var/log/fafnir/backfill.lock \
  systemd-run --unit fu-backfill --uid fafnir --gid fafnir --collect --wait \
    -p MemoryMax=4G -p MemorySwapMax=0 -p StandardOutput=truncate:$PWD/backfill.json \
    $FU --format json backfill --from 2026-11-02 --to 2026-11-27 \
    --chunk year --dsn "$FAFNIR_FU_DSN" --sic-map <file> --industry-map <file> \
    --state-dir <fu_state_dir> --out <artifact_dir>
# each chunk's "artifact", in date order:
sudo -u fafnir $F factor load <artifact_dir>/<run_id> --dry-run
sudo -u fafnir $F factor load <artifact_dir>/<run_id>
```

**The agent runs the same thing through `fu-host`** (fu#60; [agent.md](agent.md),
step 4; it is `fafnir-host fu`), which supplies the lock, the cap, the paths and the DSN itself and
refuses to start in the windows above:

```bash
H=/usr/local/sbin/fu-host                        # as the agent, without sudo
$H --show backfill --model-file us_equity_v1@3 --from 2026-11-02 --to 2026-11-27
$H backfill --model-file us_equity_v1@3 --from 2026-11-02 --to 2026-11-27
$H backfill-history --model-file us_equity_v1@3 --from 1999-01-04 --to 2026-12-18
```

**To compute years again whose inputs were repaired** (a rescale, a wrong-instrument
move), add `--recompute` (fu 0.30.0, fu#71). Without it `fu backfill` reports a stored
chunk `already_done`. Start at the first year a repair touches and go to the last
session the model holds:

```bash
$H --show backfill-history --recompute --model-file us_equity_v1@4 --from 1999-01-04 --to 2026-12-23
$H backfill-history --recompute --model-file us_equity_v1@4 --from 1999-01-04 --to 2026-12-23
```

The old runs and states stay where they are, so allow the range's size again in the
artefact folder. If it is interrupted, run it again **without** `--recompute`. From its
first stored chunk on, every later `fu` run continues from the recompute, and a night
that starts beyond what it has reached ends `compute_failed` (3) and names the session
to continue to. Load the new runs in date order, all of them before the next night:
each supersedes the old one for its dates.

`backfill` takes at most 2 calendar years; `backfill-history` takes any range and
starts only between 05:30 and 14:30 ET. A draft version's runs, and every
`fu-host compute` (research), go to `<artifact_dir>/research/` with a state
directory of their own and are never loaded. Exit 75 means the lock was held or
the clock was in a window: try later.

**A full-history load into production is the owner's decision in advance**
(milestone M9); a range of days or weeks is routine. Since fu#60 the owner
authorizes it and the agent may run it (level B, [ADR 0010](adr/0010-on-host-operations-agent.md),
amendment 2026-12-21). A recomputed range supersedes
the runs it covers (ADR 0026 §6): the earlier runs' records stay and their files go
after the retention period.

### A new model version

A change that alters any output is a new version (ADR 0026 §5). The order:

1. **Publish.** `fu registry export` with the new configuration;
   `fafnir factor registry sync <file> --dry-run`, then without; the version is a
   draft until the file says `published`. The agent's form of this step, with
   `fu-host stage-model`, `publish` and `export` and the sha256 rehearsal, is in the
   `fafnir-factors` skill (`references/commands.md`, "Publishing a version").
2. **Backfill** its history (above), into the same store under its own `model_id`.
3. **Compare** with production: `duk factor returns --model NAME@NEW` against the
   production version, `fu diagnose` on its runs, and the factor DQ flags. The
   owner reviews.
4. **Promote** (the owner's decision; the agent runs it once authorized, level B):
   `fafnir factor promote --model NAME --version
   NEW --dry-run`, then `--yes`. The previous version becomes superseded; its files
   stay under the retention rule. Deploy the matching `fu_model_file` (or `fu_config`) and maps the same
   day, or the next night stops at `fu_config_mismatch`.

### Restated source data

When fafnir corrects history a model read (a price fix, a restated statement, a
new split), the stored factor data for those dates still reflects the old input:
runs are immutable and nothing recomputes them on its own. Recompute the affected
range with a backfill (above) once the correction is loaded; the new runs supersede
the old ones for those dates. A restatement older than the model's lookbacks
touches exposures for up to a year after it (momentum and beta read 252 sessions):
recompute from the corrected date to the present, or accept the old figures for
that period and record why. Never edit a stored run.

### Disk pressure in the store

`fafnir factor status` (and monitor.sh's `factors` section) reports the store's
size and its filesystem's use; it warns at 85%. In order:

1. `fafnir factor verify --prune-superseded` removes what retention allows now.
2. Lower `[factor] artifact_retention_days` for loaded artifacts, if they are what
   fills it (`du -sh <artifact_dir>`).
3. Purge a version that is neither production nor the one before it
   (`fafnir factor purge`, the owner's decision: level C).
4. Grow the volume (Hetzner volumes grow online; install_hetzner.md).

Never delete a published file by hand: the register would still name it, and
`factor_store_register` flags the hole.

### Restoring the store from backup

`fafnir factor verify` lists every registered file that is `missing` or fails its
`checksum`. For each:

1. Copy it back from `<backup_dir>/factor-store/<path>` (or the offsite copy) to
   `<store_dir>/<path>`, owned by `fafnir`.
2. If no copy exists, recompute it: `fu run reproduce <manifest>` re-runs the
   file's run from its manifest (`factor.run.manifest`; written to a file) into a
   scratch directory, and copies the file from there. Its bytes are identical when
   the reproduction matches (exit 0); exit 6 means it does not, and the file is not
   to be replaced from it: escalate.
3. `fafnir factor verify` again: every file's checksum is the register's.

A whole lost store is the same, file by file, from the backup copy; the database
dump restores the register (`factor.partition`) and the small tables.

### Adding and retiring a factor

These change `fu`'s code, so their runbooks are `fu`'s
([adding](https://github.com/rtrimble13/fu/blob/main/docs/runbooks/add-factor.md),
[retiring](https://github.com/rtrimble13/fu/blob/main/docs/runbooks/retire-factor.md)),
with its `add-factor` and `retire-factor` skills. They end here: a new model version (above) and its backfill.

## The forecast platform

The forecast platform ([master roadmap](plans/operation-fafnir-forecasts-master-roadmap.md),
[fafnir's roadmap](plans/forecast-platform-roadmap.md)) is being built in
milestones. What exists so far is the `forecast` schema (migration 0059,
[data dictionary](data_dictionary.md#schema-forecast)): the registry, the run
record, the small results, the targets and accuracy, and the sixteen
`mart.v_forecast_*` views; the contract with norn (the manifest and registry
schemas); the registry command, [below](#fafnir-forecast-registry-sync); and the
loader with its companions, [`fafnir forecast load`](#fafnir-forecast-load),
[`runs`](#fafnir-forecast-runs) and [`verify`](#fafnir-forecast-verify) (VM-A7's
first part, A7.1), which load the security-level files of a run; and the operator's
version commands [`promote` and `purge`](#fafnir-forecast-promote-and-purge), retention
([`verify --prune-superseded`](#retention-verify---prune-superseded)) and the
[backup mirror](#the-forecast-stores-backup-mirror) (A7.2); and the load of `norn
score`'s runs, [score runs](#score-runs-targets-the-pending-register-accuracy-and-diagnostics),
with the pending register's count in [`fafnir forecast status`](#fafnir-forecast-status)
(VM-A8, A8.1).

### Applying migration 0059

`0059_forecast_schema` creates the `forecast` schema, its tables, its triggers, its
grants and the sixteen `mart.v_forecast_*` views. It changes no existing object and
reads no data, so it takes seconds. Take a logical dump first (issue A2.3 asks
for one), then apply it like every migration, after the pull that brings it:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db status     # 0059 pending
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db migrate
```

If the indicators migrations (0057, 0058) arrive in the same pull, all are pending
and `db migrate` applies them in order. The migration needs no extension and no new
role: `fafnir_ingest` writes the schema, `fafnir_ops` reads it, and `fafnir_read`
and `fafnir_app` (norn's `norn_app` is a member) read only the views. To check
after it:

```bash
psql -d fafnir -c '\dn forecast'
psql -d fafnir -U <a fafnir_app login> -c 'SELECT count(*) FROM mart.v_forecast_series'   # 0
```

Three of its foreign keys point outside the schema: two to `core.security`
(an asset class's proxy ETF, a pending security target) and one to
`ops.ingestion_run`. `fafnir security merge` (and `merge-rename`) moves a
security's history to the survivor and deletes the merged-away row; once a
forecast row names that security (as an asset class's proxy, or a pending
target), the merge fails with a foreign-key error and rolls back, rather than
orphaning the row. Nothing repoints forecast rows yet: report such a merge rather
than working around it. The down migration drops
the schema with everything in it, and leaves the Parquet files on disk; its header
says how to keep a copy first and how to get the data back.

### Applying migration 0066

`0066_panel_dq_flags` adds the read norn's input rule uses, `duk panel dq-flags`
([duk.md](duk.md#dq-flags--data-quality-flags-on-bars)): a view and a function in
`mart`, a small date-parsing function in `ops`, and one partial index on
`ops.data_quality_flag`. The index is built inside the migration's transaction, so
writes to the DQ queue wait for it (seconds for the queue's 1.5 M rows): apply it
outside the nightly, after a dump, then restart the API so it serves the new read:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db status     # 0066 pending
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db migrate
sudo systemctl restart fafnir-api
duk panel dq-flags -s 2026-01-01 -e 2026-12-31 --json     # the lineage block
```

The down migration drops the four objects; the queue is unchanged.

### Settings

`[forecast]` in the rc file ([etc/fafnirrc](../etc/fafnirrc)). Nothing of the
forecast platform is on the root disk: on the host each directory is on the data
volume, owned by the service user, mode 0750 (issue VP1.2 of the [roadmap](plans/forecast-platform-roadmap.md#vp1-issues)).

| Setting | Default | What it is |
|---|---|---|
| `store_dir` | `var/fafnir/forecast` | The forecast store: Parquet files of security-level forecasts, registered in `forecast.partition`. On the host, `/mnt/fafnir-data/forecast`. |
| `artifact_dir` | `var/fafnir/forecast-artifacts` | Where norn writes a run's artifact and the loader reads it. Beside the store, never inside it. |
| `norn_state_dir` | `var/fafnir/norn-state` | norn's run state between runs (its `--state-dir`). |
| `norn_work_dir` | `var/fafnir/norn-work` | norn's scratch space while it computes, and its `TMPDIR`. |
| `artifact_retention_days` | 30 | Days an artifact is kept after its load, and a superseded run's files after they were superseded. |
| `score_keep_days` | 270 | Days after its last origin a model run's artifact is kept for `norn score`, whatever `artifact_retention_days` says (ADR 0038 §5, amended). |

`fafnir config get forecast_store_dir` and `fafnir config get forecast_artifact_dir`
print the first two for scripts. The nightly step's keys come with VM-A12.

### `fafnir forecast registry sync`

norn owns the definitions of series, aggregates, asset classes and model versions.
fafnir stores them so that a run can be checked against them and a reader can see
what a forecast is ([ADR 0039 §7](adr/0039-forecast-outputs-load-from-run-artifacts.md)).
norn exports its registry as one JSON file (`norn registry export`), and this
command loads it:

```bash
fafnir forecast registry sync registry.json --dry-run    # say what would change
fafnir forecast registry sync registry.json
fafnir forecast registry sync registry.json --json       # the plan as one JSON object
```

What it does:

- **Adds** series, aggregates, asset classes and model versions the warehouse does
  not hold.
- **Updates** what may still change: a series', aggregate's or asset class's
  description, definition version, inputs and other fields, a status that moves
  forward, and a model version that is still `draft`.
- **Publishes** a draft model version when the file says `published`.
- **Refuses the whole file**, writing nothing of it, harmless parts included, with
  one `Refused:` line per reason, when it would:
  - change a model version that has left `draft`: a different configuration, a
    different series list, or a return to `draft`. A change that alters outputs is
    a new model version;
  - move a status backward. A series moves only `research` → `candidate` →
    `active` → `deprecated` → `retired`, an aggregate `gated` → `active` →
    `retired`, an asset class `active` → `retired`;
  - name a `fu_model_ref` (Phase B: the fu model version a series reads, written
    `NAME@VERSION`) that `mart.v_factor_model` does not hold. Sync fu's registry
    first;
  - retire a series that the `production` version of a model names. Remove it in
    a new version, promote that version, and retire it then;
  - change what a stored value means (`target`, `level`, `method`, `unit`,
    `horizons`, `stored_horizons`, `cadence`) for a series that a version past
    `draft` names: a different series is a new code;
  - name a benchmark, a proxy aggregate or a proxy security that is neither in the
    file nor stored.
- **Never deletes.** A stored series the file no longer lists is left as it is and
  named in the output. Retirement is `"status": "retired"`: the row, its history
  and its lineage stay. Removing a version's files is `fafnir forecast purge`
  (VM-A7), an operator act.
- **Never sets `production`.** That is `fafnir forecast promote` (VM-A7).

Running it twice changes nothing the second time. It exits 0 when the file was
applied or changed nothing, and 1 when the file was malformed or refused.

### The registry file

The shape is [`doc/schemas/forecast-registry.schema.json`](schemas/forecast-registry.schema.json),
and [`doc/schemas/examples/forecast-registry.example.json`](schemas/examples/forecast-registry.example.json)
is a small valid file. In outline:

```json
{
  "registry_version": 1,
  "series": [
    {"code": "sec_vol_gjr_skewt", "name": "Security volatility, GJR-GARCH(1,1) skew-t",
     "target": "variance", "level": "security", "method": "gjr_skewt",
     "unit": "variance_per_session", "horizons": [1, 5, 10, 21, 63, 126, 252],
     "stored_horizons": [], "cadence": "daily",
     "definition_ref": "norn.volatility.garch", "definition_version": "1",
     "min_history_sessions": 504, "benchmark": "sec_vol_ewma", "status": "candidate"}
  ],
  "aggregates": [
    {"code": "us_market", "name": "US market", "kind": "market",
     "universe": "common_stock", "weighting": "cap_prior_close",
     "definition": {"...": "the membership rule"}, "status": "active"}
  ],
  "asset_classes": [
    {"code": "us_equity", "name": "US equity", "construction": "aggregate",
     "proxy_aggregate": "us_market", "first_origin": "2001-01-02"}
  ],
  "models": [
    {"name": "us_vol_v1", "version": "1", "model_family": "volatility",
     "start_date": "2001-01-02", "status": "published",
     "config": {"...": "the full configuration"},
     "config_hash": "<sha256>",
     "series": [
       {"code": "sec_vol_ewma", "role": "benchmark", "position": 0, "definition_version": "1"},
       {"code": "sec_vol_gjr_skewt", "role": "challenger", "position": 1, "definition_version": "1"}
     ]}
  ]
}
```

Rules the schema cannot state, which the command enforces: `horizons` ascending,
each once, and `stored_horizons` among them; a model's series `position`s exactly 0
to n-1, each once (the order of its column groups in the wide Parquet files);
every series a model names in the file's `series`; and `config_hash` the hash of
the model document, below.

### The forecast model hash

`config_hash` identifies a forecast model version, as it does a factor model's: two
versions with different hashes are different models, and the same hash under
another version label is refused as a duplicate. norn writes it into every run's
manifest, and the loader refuses a run whose hash is not the stored one.
norn computes it in `norn.artifacts.registry.config_hash`, fafnir in
`fafnir.forecast.registry.config_hash`, by this rule
([ADR 0039 §7](adr/0039-forecast-outputs-load-from-run-artifacts.md)):

1. Build the **model document**: an object with exactly five keys.
   - `name`
   - `model_family`
   - `start_date` (`YYYY-MM-DD`)
   - `config`
   - `series`: the model's series in `position` order, each an object with
     exactly `code`, `role`, `position` and `definition_version` (empty string
     when absent or null).
2. Serialise it as JSON with object keys sorted, no whitespace between tokens
   (`,` and `:` as separators) and non-ASCII characters written as themselves.
   A number with an integral value is written as an integer, so `100.0` and `100`
   are one number with one hash; any other number is written in its shortest form
   that reads back to the same value (Python's `repr` of the float). NaN and
   infinities are refused.
3. Take the sha256 of the UTF-8 bytes, as lower-case hex.

Unlike the factor rule, the **name is in the document** (ADR 0039 §7, norn ADR
0008 §4): `us_vol_v1` and a model with its configuration under another name are
different models. The version label and the status are not: neither changes a
number. The forecast rule is a copy of the factor rule's serialisation, not an
import of it, so a change to one cannot move the other's hashes. The example
file's models hash to

- `us_vol_v1@1`: `51edf18948be4ad0aa821539b6920dca95e7f78781581a9697425138a5924c77`
- `us_cma_v1@1`: `d31e67422cfa920f2917791f9a10fd467748d352f5a20dd67c874f6def934fc1`

which a test pins on this side and norn reproduces on its own.

### `fafnir forecast load`

Loads one norn run artifact into the forecast store and the `forecast` tables
([ADR 0039 §3](adr/0039-forecast-outputs-load-from-run-artifacts.md)). The agent
runs it with `--dry-run` first; a full-history load is the operator's.

```bash
fafnir forecast load /var/fafnir/forecast-artifacts/<run_id> --dry-run
fafnir forecast load /var/fafnir/forecast-artifacts/<run_id>
fafnir forecast load /var/fafnir/forecast-artifacts/<run_id> --json   # one JSON object
```

It runs four steps, and a failure in any of the first three changes nothing a
reader can see:

1. **Validate.** The manifest parses against
   [`doc/schemas/forecast-manifest.schema.json`](schemas/forecast-manifest.schema.json)
   (contract version 1). Every file it lists exists with its sha256, rows, columns,
   Arrow types and Parquet encodings: dictionary encoding is refused in every
   column, every float must be `BYTE_STREAM_SPLIT`, and every file zstd
   ([ADR 0038 §4](adr/0038-forecast-storage.md)). Every row carries the run's id,
   every origin of a file is one of the run's, and no file is present that the
   manifest does not list. Then the registry: the model version exists with the
   manifest's `config_hash` and family; a `draft` or `superseded` version takes only
   a `research` run; every series a file names is one of the version's (for the
   realized set, a registered `realized` series); every `security_id` is in
   `core.security`; every origin is an NYSE session.
2. **Stage.** The files are copied to `<store_dir>/.staging/<run_id>/` and verified.
3. **Check.** The structural checks below run on the staged data.
4. **Promote.** Under an advisory lock, one transaction writes the `forecast.run`
   row, registers the files in `forecast.partition` and designates the run origin
   by origin; then the files are renamed into place, at
   `<dataset>/model=<model_id>/year=YYYY/<run_id>.parquet` for a model's datasets and
   `security_realized/year=YYYY/<run_id>.parquet` for the realized set. The load is
   recorded in `ops.ingestion_run` (`source` `norn`, `endpoint` `forecast_load`).

**Provenance** ([ADR 0040 §3](adr/0040-forecast-point-in-time-rules.md)). The
loader decides it from its own promotion time (`forecast.run.loaded_at`, read from
the database's clock once the lock is held), never norn's: an origin is `live` when
the run is `daily`, claims `live`, and is promoted before 09:30 New York time on the
next session; every other origin is `backfilled`. A nightly run that caught up a
missed origin is therefore `mixed`. A live claim that fails the rule is stored
backfilled and the load says so (`norn claimed live, but N origin(s) were promoted
after the next open`); `fafnir forecast runs` marks such a run with `*`. A
backfilled claim is never upgraded.

**Designation** ([ADR 0040 §4](adr/0040-forecast-point-in-time-rules.md)). For each
origin, `forecast.designated_run` names the run a reader gets: the latest-promoted
live run if any, else the latest-promoted backfilled one. A backfill over a live
origin leaves it (`kept by an earlier live run`); a same-night live re-run replaces
the first (`later_live`); a later backfill replaces a backfill (`later_backfill`); a
live row replaces a backfilled one (`live_over_backfill`). A `research` run is
designated nowhere. A run designated for no origin any more is `superseded`, and a
file is current (`forecast.partition.is_current`, what `mart.v_forecast_partition`
shows) while its run is designated for an origin it holds.

**Idempotent by `run_id`.** Loading a promoted run again changes nothing, says
`already loaded`, and finishes any rename a crash left. The same `run_id` with a
different manifest is refused: a run is immutable, and a different result is a
different run.

**A CMA model's run** writes small tables only (`cma`, `cma_implied`,
`asset_class_covariance` and `aggregate_forecast`), and they load into
`forecast.<table>` for the origins the run is designated for. Each table holds the
designated run's rows only. For every origin a run is designated for, the model's rows
in every small table are replaced by its rows, with that origin's provenance. A
research run is designated nowhere, so its small tables are checked and loaded
nowhere: a CMA's figures reach `forecast.cma` only from a published version's
backfill or daily run.

Every class and aggregate a CMA run names must be registered first: run `norn
registry export` for the model, then `fafnir forecast registry sync` on the file.
norn 0.32.0 and later write both into the file. The covariance arrives as one row per
cell. The loader gathers each matrix into `packed_upper`, with its classes in the
order of the diagonal, and its `method` from the series' registered method.

**Not loaded yet.** A manifest that lists `param` or `aggregate_state` (the fits and
the daily state of the aggregates, which only a volatility run that walks the
aggregates writes) is refused whole, exit 3, never loaded in part. The scoring outputs
load: [score runs](#score-runs-targets-the-pending-register-accuracy-and-diagnostics).

| Exit | Meaning |
|---|---|
| 0 | Loaded, or already loaded |
| 1 | Unexpected error, the store or the filesystem included. If the run was committed, `fafnir forecast verify --repair` finishes its renames |
| 2 | Usage error |
| 3 | The artifact failed validation; nothing was staged |
| 4 | A structural check failed on the staged data; nothing was promoted |

#### The structural checks

Each states one property and a tolerance, and any of them refuses the load (exit
4). A condition names the file, the series and the rule, with the number of rows
that broke it and the first three.

| Check | Property |
|---|---|
| `forecast_manifest_rows` | Every origin has rows (in `security_state`, or `security_realized` for the realized set); the manifest's `universe` (securities per origin, min and max), `input_dq_rows`, `fits`, `nonconverged` and `fallback` by reason are what the files hold. Each file's own row count is held at step 1. A CMA run's small tables are unique on their keys |
| `forecast_finite` | Every float value finite (a null is a refusal and allowed); every key column non-null |
| `forecast_variance_positive` | Every stored variance (`<series>__var_h<N>`, `variance`) > 0 |
| `forecast_params` | Where the fit is used (no `fallback_reason`), φ = α + β + γκ < 1; 0 ≤ κ ≤ 1; ν > 2; `converged` false only with a `fallback_reason`; `training_start ≤ training_end ≤ refit_date`; for every state row, its series' refit ≤ the origin and that refit's `training_end` ≤ the origin ([ADR 0040 §1](adr/0040-forecast-point-in-time-rules.md)). A refit made before the run's first origin is not in the run and is counted, not judged |
| `forecast_term_structure` | Stored horizon variances non-decreasing in h (relative tolerance 1e-6, for float32), an aggregate's or class's long horizons included; CMAs: `outcome_p05 ≤ outcome_p25 ≤ exp_return_geo ≤ outcome_p75 ≤ outcome_p95`, `assumption_low ≤ exp_return_geo ≤ assumption_high`, `exp_return_arith ≥ exp_return_geo`; the reverse-optimization cross-check: a class in the matrix exactly when it has a weight and an implied return, weights in [0, 1], δ > 0 |
| `forecast_covariance_psd` | Each asset-class covariance is whole: its cells are exactly the upper triangle packed by rows, each named for its row's and column's classes; its figures (`n_classes`, `n_months`, `shrinkage`, `psd_min_eig`) are the same on every cell; and it states a shrinkage exactly when it is Ledoit–Wolf. Its smallest eigenvalue is ≥ −1e-12 × its trace, recomputed by the loader and never read from `psd_min_eig` |
| `forecast_ewma_floor` | For each EWMA series (method `ewma`), σ²ₜ₊₁ ≥ λ σ²ₜ over consecutive origins of the run, λ the model configuration's `ewma_lambda` (relative tolerance 1e-9) |
| `forecast_targets` | A security or aggregate target matures after its origin; it is pending exactly when its return and variance are null, and then it has its reason; its variance is not negative; an aggregate's pending members are among its members, and an aggregate with one is pending. The run's `pending_target` rows are its pending security targets, key for key. Rows are unique on their key. A score run's `counts.pending` by reason is its targets' pending rows |
| `forecast_accuracy` | An accuracy row's `origin_month` is a month's first day, its provenance `live`, `backfilled` or `any`, its horizon positive, its counts not negative and `n_flagged_input ≤ n`. Accuracy and diagnostic rows are unique on their natural keys |

Every load reports what is not checked (`not_checked` in `--json`):
- A stored horizon's consistency with the derived ones it borders waits for the
  derivation in `duk forecast` (VM-A9).
- `counts.refused` and `counts.pending` cannot be seen in the files, so they are
  stored as norn states them.
- A CMA run's `counts.universe`, the classes present at each origin, is stored as norn
  states it, because a present class may be refused every figure.

### Score runs: targets, the pending register, accuracy and diagnostics

`norn score` writes two kinds of run, each loaded with `fafnir forecast load` like
any other ([ADR 0039](adr/0039-forecast-outputs-load-from-run-artifacts.md) and its
amendment of 2026-12-16, [ADR 0040 §7-§8](adr/0040-forecast-point-in-time-rules.md)):
the targets, a realized-set run (model null) holding `security_target`,
`pending_target` and, where norn scores them, `aggregate_target`; and per model a
run of its `accuracy` and `diagnostic` rows. Their manifests state a `purpose`,
`score` or `rescore_pending` (the rescoring after fu's delisting return arrives). A
scoring output in a manifest with no purpose is refused, exit 3. Load the targets
run and each model's run after the runs they scored:

- **What step 1 adds.** Every run a model's score run names (`norn_run` inputs) is
  loaded, from the manifest whose sha256 it names, is a run of the same model
  (name, version, `config_hash`), and is stored with the provenance it was scored
  as (a `mixed` run may be scored as either). Every series an accuracy or diagnostic
  row names is one of the model's; every entity code is an aggregate or asset class
  in the registry, or a security in `core.security`. A factor-level row waits on
  Phase B. Any of these refuses the load, exit 3.
- **Never designated.** A score run supersedes no compute run and is designated for
  no origin: `fafnir forecast runs` shows its type as `backfill/score` or
  `daily/rescore_pending` and `DESIGNATED` 0.
- **Targets.** `security_target` files go to the store at
  `security_target/year=YYYY/<run_id>.parquet`, current at once: a reader keeps the
  latest-loaded row per key. A `score` run's file retires an earlier score run's
  file of the same year whose origins it covers, and a targets run left with no
  current file is superseded (retention removes its files); a `rescore_pending`
  run retires nothing. `aggregate_target` rows replace the stored row of their key.
- **The pending register.** Each `pending_target` row is registered in
  `forecast.pending_target` (a key already there keeps the run that first wrote it
  pending). A score run's security target that is no longer pending resolves its
  key: `resolved_run_id` is the run, `resolved_at` its promotion time. Nothing is
  ever scored without its delisting return, and nothing pending is dropped.
- **Accuracy** rows are current values: each replaces the stored row of its
  natural key (model, series, horizon, level, entity, slice, month, measure,
  provenance) unless that one was computed later (`computed_at`, the manifest's
  `finished_at`), so loading an older score run late never undoes a rescoring. The
  load reports how many were new, replaced and kept.
- **Diagnostics** are kept per run, with the threshold each was judged against and
  `breached`, so a breach is data (`mart.v_forecast_diagnostic WHERE breached`;
  `duk forecast diagnostics --breached` arrives with VM-A9).

`--json` adds `purpose` and `scoring`: `pending_registered`, `pending_resolved`,
`aggregate_target`, `accuracy` (`inserted`, `replaced`, `kept`), `diagnostic`,
`breached` and the `retired` target files.

### `fafnir forecast status`

```bash
fafnir forecast status
fafnir forecast status --json
```

The pending register: open pending targets (and the oldest delisting among them),
resolved ones, and **resolvable** ones, whose delisting return `duk factor specific`
now serves (a `return_imputed` row with a return dated after the target's
`delisting_date`, read from the production factor model). Resolvable targets are
a `!!` line: run `norn score --rescore-pending` over their months and load its
runs. When the factor read cannot be made (no production factor model, no factor
store) resolvable is `unknown`, with the reason on a `!!` line, never zero. The
production models' latest origins, the last night, breaches and the store's disk
are [the nightly step's](#the-nightly-forecast-step).

### `fafnir forecast runs`

```bash
fafnir forecast runs                              # newest first
fafnir forecast runs --model us_vol_v1@1 --since 2025-01-01
fafnir forecast runs --model realized             # the realized set
fafnir forecast runs --provenance mixed --json
```

Each run's model, type (with a score run's purpose), origins, provenance as stored
(`*`: norn claimed live), status and how many origins it is designated for. `forecast.run` holds the rest:
the manifest, the input lineage, the code versions and `row_counts` (rows per
output, the counts the loader saw in the files, and norn's refusals and pending
targets).

### `fafnir forecast verify`

```bash
fafnir forecast verify              # every registered file, by checksum
fafnir forecast verify --quick      # row counts from the footers only
fafnir forecast verify --repair     # finish renames and removals, drop orphan staging
fafnir forecast verify --prune-superseded
fafnir forecast verify --backup-dir /var/backups/fafnir/forecast-store --prune-backup
```

Compares the store with `forecast.partition`: every registered file is published
with its rows and sha256; a file the register says was removed is gone; nothing
under the dataset directories is unregistered; no staging is left over. `--repair`
completes a rename a crash interrupted between the commit and the rename, completes
a removal a crash interrupted after its commit (a file whose row already has
`removed_at`), and removes the staging of a run the database never recorded; it
never deletes a file the register still names. `--store-dir` checks another copy
of the store than `[forecast] store_dir`. Exit 0 when the store (and the backup
copy, with `--backup-dir`) match after any repair, 4 when a problem remains.

#### Retention: `verify --prune-superseded`

ADR 0038 §5's rule, applied by `--prune-superseded`:

| What | Kept |
|---|---|
| Run records, manifests, designations, every Postgres row | always |
| Files of the production version and the one before it | always (refused by `purge`) |
| Files of older versions | until `fafnir forecast purge` |
| Files of a superseded run | `artifact_retention_days` (30) after it was superseded |
| Run artifact directories in `artifact_dir` | `artifact_retention_days` after the run's load, and a model run's while `norn score` may read it (below) |

A superseded run's files go once `superseded_at` is more than
`artifact_retention_days` old: their `forecast.partition` rows get `removed_at`
(and stay, not current), the rows are committed, then the files are deleted. An
artifact directory goes only if it is named for a run `forecast.run` holds and has
a manifest; one fafnir never loaded is the operator's, whatever its age. `norn
score` reads the forecasts it scores from the runs' artifacts, so a model run's
directory also stays while its last origin is within `score_keep_days` (270) and
while an open pending target's rescoring needs its month or the 124 days before it
(ADR 0038 §5, amended 2026-12-17); a realized-set run and a score run keep the 30
days only. The [nightly step](#the-nightly-forecast-step) runs this; it is safe to
run by hand, and a dry look first is plain `verify`.

### The stored forecast checks

`fafnir dq run` runs nine checks on what readers get after promotion (ADR 0042
§3-§4, VM-A10): `forecast_bounds`, `forecast_coverage`,
`forecast_ewma_floor_boundary`, `forecast_store_register`, `forecast_run_gap`,
`forecast_pending_resolvable`, `forecast_pending_age`, and the two interim checks
for dorq's measured gaps, `forecast_stale_run` and `forecast_missing_session`, each
tagged with the dorq issue that retires it. They flag and never block; the queue
rows, their keys and their playbooks are in the data dictionary and the `fafnir-dba`
skill's `dq-playbooks.md`. They judge the designated rows of every model version,
whichever runs they come from, so a boundary between two runs is judged too (the
loader sees one run). They read the store at `[forecast] store_dir`; the pending
check reads fu's delisting returns through `duk factor specific`, and says so when it
cannot (nothing is flagged on a guess). The forecast nightly (VM-A12) will run them
scoped to its runs' origins (`dq.checks.run_forecast_checks(..., run_ids=...)`),
because `fafnir-dq` has run by then. `dq recheck` closes `forecast_run_gap`,
`forecast_pending_age` and `forecast_pending_resolvable`; the rest read files and
close by `dq resolve` once the corrected run is loaded.

### `fafnir forecast dq` and the dorq forecast profile

`fafnir forecast dq` is the forecast nightly's step 6 (ADR 0043 §4), and can be run
by hand: the stored checks above, scoped to `--run-id`'s origins, then dorq on the
production models' daily volatility series (ADR 0042 §5, `fafnir.dq.dorq_forecasts`).

```bash
fafnir forecast dq --run-id <run_id> --as-of 2026-12-15 --json
fafnir forecast dq --model us_vol_v1@1 --as-of 2026-12-15   # a pilot's version
fafnir forecast dq --no-dorq                                # the SQL checks only
```

dorq is sent one point series per security, series and model version, the annualized
volatility √(252 σ²) of each designated row over `[forecast] dorq_lookback_sessions`
NYSE sessions (260), with `ref.trading_calendar`'s NYSE sessions as its calendar; it
reports from the session after its watermark (endpoint `forecast-dq`) less five
sessions, so a spike dorq still holds as provisional is reported on a later night.
Its findings go to `[forecast] dq_output_dir/<as-of>.jsonl` (with a `.meta.json`)
and to the queue as `forecast_dorq_<check>`; the run is an `ops.ingestion_run` row,
source `dorq`, endpoint `forecast-dq`. None of it is under `[dq] dorq_shadow_dir`
(refused if it is), so `dq compare`, `sample`, `audit`, the labels and recheck never
meet it.

**A dorq failure is a warning.** A missing binary or profile, a dorq older than
0.18.0 (S3's), a refused profile or a dorq error leave the command's exit status 0
and its `dorq.status` `failed` with the reason in `dorq.warning`; the run's row says
`failed`, and the watermark stays where it was, so the next night reports the
missed sessions. `[forecast] dorq_enabled = false`, the default, gives `disabled`.

**Installing the profile (A10.3, the operator).** Copy `etc/dorq-forecast.toml.example`
to `/etc/fafnir/dorq-forecast.toml`, check it with `dorq config show --config
/etc/fafnir/dorq-forecast.toml` (an unknown key is an error), create
`/mnt/fafnir-data/forecast-dq` owned by the service user, mode 0750, and set in
fafnirrc:

```toml
[forecast]
dorq_enabled = true
dorq_config = "/etc/fafnir/dorq-forecast.toml"
dq_output_dir = "/mnt/fafnir-data/forecast-dq"
```

The profile is S3's: `kind = "point"`, a log transform, `positive_point_series`,
bounds 0.01–3.0 on the annualized volatility, daily, XNYS, at warn and above. The pass
always passes `--config`, never `--isolated` (dorq#74). Two gaps S3 measured stay with
the interim SQL checks until dorq ships them: stale runs (dorq#71) and a single
missing session (dorq#72); `test/fafnir/test_forecast_dorq.py` asserts both as misses,
so it fails, and the interim check retires, when a dorq release closes either.

### `fafnir forecast promote` and `purge`

Operator commands, each with `--dry-run` first and then `--yes`:

```bash
# A volatility or return version: one evaluation report run per challenger series.
fafnir forecast promote --model us_vol_v1 --version 2 \
    --evaluation sec_vol_garch_t=<run-id> --evaluation sec_vol_gjr_skewt=<run-id> \
    --evaluation sec_vol_har_rv=<run-id> --dry-run
# A CMA version: the owner's recorded review instead.
fafnir forecast promote --model us_cma_v1 --version 1 \
    --owner-review "R.T., 2027-01-04, memo 12" --dry-run

fafnir forecast purge --model us_vol_v1 --version 1 --dry-run
```

**`promote`** makes a published version production; the name's previous
production version becomes `superseded` (ADR 0039 §7). It is refused for a draft,
for a version with no loaded daily or backfill run (a research run does not
count), and, unless the version is a CMA, without `--evaluation SERIES=RUN_ID` for
every challenger series (norn ADR 0003 §6). The run named must have stored
accuracy rows for that series of this version: another version's evaluation does
not stand for it. A CMA version (`model_family = 'cma'`) needs `--owner-review`
instead. The evidence and the superseded version are recorded in
`ops.ingestion_run` (`source = 'fafnir'`, `endpoint = 'forecast_promote'`).
Accuracy is stored by VM-A8; until it is, only a version without challenger
series, or a CMA, can be promoted.

**`purge`** removes a version's security-level files. It is refused for the
production version and for the one before it (the superseded version promoted
most recently). The files' rows get `removed_at`; run rows, designations, the
small tables, accuracy and every other Postgres row stay. The realized set belongs
to no version and is never purged. Its dry run lists the files and counts the
**live origins** they hold: a backfill cannot recreate a live row (ADR 0040 §3),
so a purge of live origins is final for them. The rows are committed before any
file is deleted; `verify --repair` finishes a purge a crash interrupted.

### The forecast store's backup mirror

`scripts/backup_dump.sh` mirrors the forecast store into
`<backup_dir>/forecast-store/` after the dump, by the register rather than the
directory (ADR 0038 §6), through `fafnir forecast verify --backup-dir
<backup_dir>/forecast-store --prune-backup`:

- A registered file absent from the copy is copied through a hidden partial file
  and kept only if its sha256 is the register's. A present copy is checked by size
  and sha256; a bad one is replaced from the store's good file.
- A copy of a file the store removed (purge or retention) is deleted once
  `removed_at` is more than `FAFNIR_BACKUP_RETAIN_DAYS` (14) old, so every dump
  still kept restores with its files. Each deletion is logged in
  `forecast-store/removed/YYYY-MM-DD.json`: path, sha256, run, model version, why
  (`purge` or `retention`), and when the store removed it.
- A registered file missing from the store is reported (`missing_from_store`) and
  its copy kept: the copy exists to bring it back. A copy nothing ever registered
  is reported (`unregistered_copy`) and kept. Staging is never copied.

A problem is a warning, not a failed dump: the script carries on and exits 4 at the
end, and `backup.log` holds the report. `--no-store` skips both stores.
`FAFNIR_FORECAST_STORE_DIR` overrides `[forecast] store_dir`, and the step is
skipped while the directory does not exist. To restore a file, copy it back from
`forecast-store/` to the same relative path in the store and run
`fafnir forecast verify`.

## The nightly forecast step

Each weeknight the `fafnir-forecasts` unit computes the night's origins for the
realized set and each production forecast model, and loads them (ADR 0043). It runs
`scripts/forecast_update.sh`, which runs `fafnir forecast nightly`; the unit fires
at 23:10 ET with no jitter and is ordered after `fafnir-dq`, so the night's input
flags are known when norn reads them. The decisions are in
`src/fafnir/forecast/nightly.py`.

### Settings

In `[forecast]` of the service user's rc file (`etc/fafnirrc` documents each),
beside the store's:

| Setting | Meaning |
|---|---|
| `nightly_models` | The model names computed, each one's production version (`us_vol_v1`, `us_ret_v1`, `us_cma_v1`); a name with no production version is skipped, and said |
| `norn_bin` | The `norn` executable (`/opt/norn/.venv/bin/norn`) |
| `norn_dsn` | The connection `norn` reads through, `norn_app`, a `fafnir_app` member; `FAFNIR_NORN_DSN` wins |
| `norn_workers` | norn's worker processes, at most the host's cores (4) |
| `norn_diagnostics` | A diagnostics thresholds file for `norn score` and `norn diagnose`, if not norn's |
| `nightly_max_sessions` | The most origins one night computes per model (10); a longer gap is a backfill |
| `nightly_min_bar_share` | A session's price load counts as complete at this share of the median bar count of the five sessions before it (0.95), the factor step's rule |
| `score_keep_days` | Days after its last origin a model run's artifact is kept for `norn score` (270; [retention](#fafnir-forecast-verify)) |

Every directory the step writes (`store_dir`, `artifact_dir`, `norn_state_dir`,
`norn_work_dir`, `dq_output_dir`) must be off the root filesystem: the night
refuses to start otherwise (ADR 0043 §7). Install the unit with `sudo
scripts/install_timers.sh forecasts` (it is in the default set). Until a model is
production, and with no realized set loaded, the step exits 0 saying so.

### What a night does

1. **Preflight.** The directories above, `norn_bin` and `norn_dsn`.
2. **Plan.** The latest session whose price load is complete. For the realized set
   and each production version: the origins after its last designated one, up to
   that session, all in one `daily` run. A missed night is caught up by the next:
   the loader stores the origins it promoted after their next open as
   `backfilled` and tonight's `live` (ADR 0040 §3). The summary marks a month-end
   night (`month_end`, `refit`): norn refits then.
3. **Identity.** `norn registry export` must give each production version's name,
   version and `config_hash`.
4. **Compute.** `norn compute --realized`, then `norn compute --model` for each,
   `--run-type daily`, into `artifact_dir`, with `TMPDIR` in `norn_work_dir`.
5. **Load.** `fafnir forecast load` of each artifact, in the same process. One
   model's failure leaves the others' loads standing.
6. **Score.** `norn score --as-of` the price session over the months of origin
   whose targets can have matured in the last 63 sessions (norn's longest scored
   horizon), reading every production version's designated runs of those months,
   and of the refits before them, from `artifact_dir`, with fafnir's provenance (a
   caught-up, `mixed` run is scored as `backfilled`). Then `--rescore-pending` over
   the months of the pending targets whose delisting return fu now serves. Each
   score run is loaded, its targets first, then each model's accuracy, and
   `norn diagnose` judges each accuracy run: a breach is reported and the load
   kept. A night with nothing to compute still scores, so a re-run after a failed
   score step reaches it.
7. **Checks.** The stored forecast checks on the night's runs, then dorq when
   `dorq_enabled`. They flag; they never undo a promotion.
8. **Retention.** `fafnir forecast verify --prune-superseded`, under [its keep rule](#fafnir-forecast-verify).

The summary goes to `<log_dir>/forecast-nightly.json` (the latest) and a line of
`forecast-nightly.jsonl`; the unit's log is `<log_dir>/forecasts.log`. The script
tells the step how tonight's `fafnir-dq` ended (`--dq-sweep`): a failed sweep does
not stop the night, and the plan's notes say the flags were read as they stood.

```bash
sudo -u fafnir $F forecast nightly --dry-run     # what tonight would compute
sudo -u fafnir $F forecast status                # the platform's health; "!!" lines are problems
```

`fafnir forecast status` reports each production model's latest origin against the
last complete price session, the breached diagnostics of its promoted runs, the open
forecast flags, the pending register, the last night's outcome and the store's disk.

### A failed nightly forecast run

Read `<log_dir>/forecast-nightly.json`: its `status`, `exit_code` and `alerts` say
which step stopped. The night's prices and factors are in whatever happened here.

| Status (exit) | Meaning | What to do |
|---|---|---|
| `loaded` (0) | Computed, scored and loaded | Nothing. |
| `loaded_with_breaches` (0) | Loaded; `norn diagnose` found thresholds breached | The loads stay. Read the breaches (`duk forecast diagnostics --breached`, the summary's `diagnose`). A VaR coverage breach on a stressed market day is expected now and then; a run of them is a model question for the owner. |
| `nothing_to_do` (0) | Every target's last designated origin is the latest complete session | Nothing; a re-run of a loaded night ends here. |
| `no_production_model` (0) | No name in `nightly_models` has a production version | Nothing until one is promoted (VM-A11). |
| `planned` (0) | A dry run | Nothing ran. |
| `no_complete_session` (1) | None of the last 15 sessions has a complete price load | The price load is the problem: fix it first. The next night catches up. |
| `not_backfilled` (1) | A production version, or the realized set, has no designated origin | Load its history by the backfill runbook first. |
| `gap_too_large` (1) | More origins are missing than `nightly_max_sessions` | A backfill (`norn backfill` with the nightly's `--state-dir`, each chunk loaded in date order); the nightly then continues. |
| `misconfigured` (2) | A directory on the root filesystem, no `norn`, no `norn_dsn` | Fix the setting; run `forecast_update.sh` by hand or wait for the next night. |
| `norn_config_mismatch` (3) | The deployed norn does not export the production version, or exports another hash | Deploy the norn release the production version was published with. Never re-publish the version to match. |
| `compute_failed` (1-4) | `norn compute` failed for a target; the others went on | `3`: an input (the alert names it); fix it and re-run. `4`: an output invariant: a defect in norn on this data; escalate, do not re-run until it is understood. |
| `load_refused` (1, 3, 4) | The loader refused an artifact; nothing of that run was promoted | As [`fafnir forecast load`](#fafnir-forecast-load)'s exit table says. |
| `score_failed` (1, 3, 4) | `norn score` failed, or an artifact it reads is no longer in `artifact_dir` (3); the night's forecasts stay loaded | `3` with "no longer in": restore the named artifacts (a backfill's output) or score those months by hand with `norn score --from --to`, then load the runs. Otherwise norn's message names the input or the invariant; a re-run of the night scores again. |
| `diagnose_failed` (1) | `norn diagnose` itself failed; the loads stay | Run it by hand on the accuracy artifact the alert names. |
| `check_failed` (4) | The stored checks or dorq could not run; the loads stand | Run `fafnir forecast dq` by hand and read its error. |

Re-run a night after fixing the cause (it computes only what is still missing):

```bash
sudo -u fafnir -H bash -c 'set -a; . /etc/fafnir/fafnir.env; set +a; \
    cd /opt/fafnir && FAFNIR_LOG_DIR=/var/log/fafnir scripts/forecast_update.sh'
```

The monitor's `forecasts` section (`scripts/monitor.sh forecasts`) turns each `!!`
line of `fafnir forecast status` into a problem, and the morning report reads the
same command's output (`collect_facts.sh`'s FORECASTS section) beside
`fafnir-forecasts`' unit result.

### A backfill of a range of origins

A gap longer than `nightly_max_sessions`, a model version's history, or a range to
recompute. It is run by hand, never by the unit (ADR 0043 §6): in chunks of a year,
each loaded in date order, resumable, with the nightly's `--state-dir` so the
nightly continues where it ends. Not between 22:00 and 01:00 ET nor 03:45 and
05:30 ET, and never while a `fu backfill` runs: both take the same lock.

```bash
N=/opt/norn/.venv/bin/norn
flock -n /var/log/fafnir/backfill.lock \
  sudo -u fafnir $N --format json backfill --model us_vol_v1@1 --from 2025-01-02 \
    --to 2025-12-31 --chunk year --dsn "$FAFNIR_NORN_DSN" \
    --state-dir /mnt/fafnir-data/norn-state --out /mnt/fafnir-data/forecast-artifacts \
    --workers 4 > backfill.json
# each chunk's artifact, in date order:
python3 -c 'import json; [print(c["artifact"]) for c in json.load(open("backfill.json"))["chunks"]]' |
  while read -r art; do sudo -u fafnir $F forecast load "$art" || break; done
```

**The agent runs it through `fafnir-host norn`** (fu#60; [agent.md](agent.md), step
4), which supplies the lock, the cap, the paths and the DSN, and refuses the windows
above:

```bash
H=/usr/local/sbin/fafnir-host                    # as the agent, without sudo
$H --show norn backfill --model us_vol_v1@1 --from 2025-01-02 --to 2025-12-31
$H norn backfill --model us_vol_v1@1 --from 2025-01-02 --to 2025-12-31 --workers 4
$H norn backfill-history --model us_vol_v1@1 --from 2000-01-03 --to 2026-12-18
$H norn score --from 2025-01 --to 2025-12      # months the night did not reach
```

`backfill` takes at most 2 calendar years and is the agent's; `backfill-history`
is a model's history, which the owner authorizes in advance (VM-A11; level B, [ADR
0010](adr/0010-on-host-operations-agent.md), amendment 2026-12-21 (2)).

The realized set is backfilled the same way with `--realized` in place of `--model`
(`--model realized` through the wrapper).
A backfill's origins are stored `backfilled`; one the nightly already holds `live`
keeps its live row (ADR 0040 §3, §4). Then `fafnir forecast nightly --dry-run`
shows the nightly continuing from the backfill's last origin.

### A new forecast model version

A change that alters outputs is a new version (norn ADR 0008), never an edit:

1. norn: `norn model new` writes the version's file; the owner publishes it (`norn
   model publish --yes`), and `fafnir forecast registry sync` loads the registry
   (a dry run first).
2. Backfill its history (above), with its `--model-file` where norn needs one, and
   load it. It is `published`, not production: the nightly ignores it.
3. Compare: `norn report` over the overlap with the production version, and the
   challenger series' evaluation runs loaded, `duk forecast accuracy` beside the
   production version's.
4. Promote, the owner's decision, with an issue that starts with a dump (ADR 0043
   §8); the agent runs it once the owner authorizes it (level B, ADR 0010,
   amendment 2026-12-21 (2)): `fafnir forecast promote --model NAME --version V
   --evaluation SERIES=RUN_ID ... --dry-run`, then `--yes`. The next night computes the new version,
   after its `norn registry export` agrees ([releasing.md](releasing.md#deploying-norn)).

The previous version's files stay (ADR 0038 §5) until `fafnir forecast purge`, the
owner's decision one purge at a time (level C).

### Pending targets after fu's backfill

A target whose window holds a delisting waits for fu's imputed return (ADR 0040 §8).
When fu's backfill or nightly loads it, `fafnir forecast status` counts the targets
now **resolvable**, and the next night rescores their months with `norn score
--rescore-pending` and loads the runs; the summary's `score.rescore_pending` says
which months. By hand, for months the night has not reached:

```bash
sudo -u fafnir $N --format json score --rescore-pending --as-of <last session> \
    --from 2024-06 --to 2024-08 --dsn "$FAFNIR_NORN_DSN" --run-type backfill \
    --out /mnt/fafnir-data/forecast-artifacts --artifact <each designated run of those months> ...
```

The runs those months need are kept for it ([the keep rule](#fafnir-forecast-verify)).

### Restated source data

A price or action correction that changes inputs norn already read: recompute the
affected origins with a backfill of that range (above) and load it. The new rows are
`backfilled`; an origin designated `live` keeps its live row, which stays the
record of what was known that night (ADR 0040 §4). Its months are rescored by the
next nights' score step while they are within the 63 sessions; older months by
`norn score --from --to` by hand.

### A `forecast_dorq_*` flag

dorq's findings on the production versions' daily volatility series (ADR 0042 §5),
in the queue with the series, model and origin. They flag; they never undo a
promotion. Read the series around the origin (`duk forecast vol SYMBOL --model M
-s ... -e ...`) and the security's prices: a market event the
series follows is resolved with a note; a value the model could not have meant (a
jump with no price move, a stuck series) is evidence for the owner, and the fix is
a corrected run or a new version, never an edited row. The playbooks are in the
`fafnir-dba` skill's `dq-playbooks.md`.

### Disk pressure in the forecast store

`fafnir forecast status` warns at 85% of the store's filesystem. In order:

1. `fafnir forecast verify --prune-superseded` (the nightly runs it): superseded
   runs' files after 30 days, and artifacts norn no longer scores.
2. The artifacts under `artifact_dir` that no run in `forecast.run` names are the
   operator's to remove, after checking none is a backfill still being loaded.
3. Older model versions: `fafnir forecast purge`, the operator's, a dry run first.
4. Otherwise the data volume grows (VP1); `score_keep_days` is never lowered below
   what norn scores to make room.

Restoring a file from the backup mirror is in [the forecast store's backup
mirror](#the-forecast-stores-backup-mirror).

### Deploying norn, and adding or retiring a series

Deploying a norn release, and checking it computes the production versions, is
[releasing.md, "Deploying norn"](releasing.md#deploying-norn). Adding and retiring a
series are norn's lifecycle (`norn series add|retire`, `norn model new`; norn ADR
0008), each a new model version here.

## Maintenance tasks

- **Partitions & calendar horizon** — kept rolling automatically by
  `fafnir db ensure-horizon` in the daily job (extends to
  `max(current_year + horizon_extra_years, calendar_end_year)`), so no yearly config
  edits are needed. To force a specific target: `fafnir db ensure-horizon --through-year 2035`;
  to create an explicit fixed range instead: `fafnir db ensure-partitions --start-year 2028 --end-year 2030`.
- **Mart refresh** — `fafnir db refresh-marts` (also part of the daily job). It refreshes
  every materialized view in `fafnir.db.maintenance.MATVIEWS`, in order:
  `mart.security_latest`, then the factor panel `mart.fundamental_panel` (#100), then
  `mart.security_fundamentals_latest` (#101), and the views later builds append. It prints
  each view and how it was refreshed.
  - **The screener** (`mart.security_latest`) reads `mart.v_security_attributes` since
    #109: the feeding vendor's sector and industry, and a market cap and beta derived
    where they can be. Its refresh computes every security's beta from a year of
    returns, so it takes longer than it did. Record its time with #106's. To set FMP's
    frozen values against the new ones, run
    `psql "$FAFNIR_DSN" -X -f scripts/attributes_report.sql`, which prints aggregates
    only, and post the output on #109.
  - **The panel** is created empty by migration 0037, and the latest snapshot by 0038, so
    the first refresh after deploying them is plain and every read before then is refused. It recomputes every month-end from
    1998: 45 s on a synthetic thousand securities; production's is recorded on #92 and,
    in the night, on #106. Past 15 minutes it moves to its own timer
    ([Fundamentals in the night](#fundamentals-in-the-night)).
  - **CONCURRENTLY** where the view holds data, so readers keep the old rows meanwhile. A
    view that has never been populated gets a plain refresh.
  - **The fallback.** If PostgreSQL still refuses CONCURRENTLY because the view is
    unpopulated or has no unique index, the attempt is rolled back to a savepoint and
    the view refreshed plainly.
  - **Failures (since #96).** Any other error is a failure. Each view commits on its
    own, so one that fails neither undoes nor stops the rest. The command then exits
    non-zero naming every view that failed, and so does the daily job, which runs it
    unwrapped.
    - **Before #96,** any error was retried as a plain refresh. A broken view could report
      success, and outside autocommit the retry met an aborted transaction.
    - **When it fails,** read the error it names, fix the view's cause, and run it again.
      The marts it did refresh are current.
- <a id="the-stored-price-span"></a>**The stored price span** — `core.security_price_span`
  holds each security's first and last trade date, which `mart.v_security_lifecycle`
  (and so `mart.v_security_universe`, duk's `panel universe` and fu's reads) give
  (0072, [#473](https://github.com/rtrimble13/fafnir/issues/473)). Triggers on
  `core.daily_price` keep it in the same transaction as every write, so nothing needs
  doing after a load or a repair.
  - **What they miss**: a TRUNCATE, DETACH or write made on one yearly partition
    directly, rather than through `core.daily_price`. `fafnir db price-span` compares
    the table with the bars and lists what differs (exit 1); `--repair` rewrites those
    rows from the bars and checks again. It reads every bar once: minutes on the host.
  - **The weekly reconcile** (`scripts/reconcile.sh`, `fafnir-reconcile.timer`) runs
    `fafnir db price-span --repair` before it compares vendors. A difference it repairs
    is printed in `reconcile.log`; one it finds after a TRUNCATE of the whole table
    (`scripts/reset_data.sh`) is impossible, since the truncate trigger empties the span
    too.
  - **A write the span disagrees with** is a defect in a trigger, not in the data:
    `--repair` mends the rows, and the issue should say which write it was.
- **Re-run adjustments** — `fafnir adjust` (whole universe) or `fafnir adjust --symbol AAPL`.
  Run it after any price reload as well as after an actions load: dividend factors
  are valued against the prior raw close, so new prices can change them.
- **Upgrade the deployed code** — `git -C /opt/fafnir pull`, then reinstall only if
  dependencies changed and `fafnir db migrate` only if `sql/migrations/` gained a
  file. Full procedure, including which of `fafnir --version`, `git describe` and
  `pip show` to trust: [releasing.md](releasing.md). To ask what is deployed right
  now:

  ```bash
  sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir --version   # the code on disk
  sudo -u fafnir -H git -C /opt/fafnir describe --tags       # the commit, e.g. v0.2.0
  ```

  A `v0.2.0-3-gabc1234` from `describe` means three commits past the tag — the host
  is on something between releases, which is worth knowing before you conclude a
  defect is unfixed.

### Descoping an instrument kind

[ADR 0012](adr/0012-warrants-rights-units-out-of-scope.md) takes warrants, rights
and units out of scope. Deploying the release stops new ones being minted.
Removing the ones already held is a one-time operator step, and it is
**irreversible**:

```bash
F="sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir"
scripts/backup_dump.sh                                # 1. a restorable copy first
K="--keep GRP-UN"   # Granite REIT's units: delisted from NYSE 2025-12-31, history kept
$F security descope $K --dry-run > descope-dry-run.txt    # 2. read every line
$F security descope $K -m "ADR 0012" --yes > descope.txt  # 3. one transaction
$F db refresh-marts                                   # 4. drop them from the marts
```

- **Keeping one.** A ticker that still lists is declared once with
  `fafnir track add`, and every descope skips it. A security that no longer lists
  is named with `--keep SYMBOL` on each run instead, because declaring a delisted
  ticker makes `ingest tracked` mint it again as a new security. Both show at the
  top of the dry run (`Kept, declared …` / `Kept, --keep …`). A `--keep` that names
  nothing the run would remove stops the run before anything changes.
- **If `GRP-UN` was declared** under the earlier version of this runbook, undo that
  before the descope: `$F track rm GRP-UN`. If `ingest tracked` has run since, check
  `SELECT security_id, delisted_date FROM core.security WHERE primary_symbol =
  'GRP-UN'`. A second, listed row is the duplicate it minted. Fold it into the
  delisted original with `$F security merge <duplicate_id> <original_id>
  --dry-run`, then without `--dry-run`, before the descope. `--keep GRP-UN` keeps
  every row under the ticker, the duplicate included.
- **What goes with each security:** bars, corporate actions, factors, profiles,
  ticker periods, watermarks, operator overrides and DQ flags. Rename records are
  kept, with `security_id` set to NULL.
- **Renames still in conflict that name one of them are dismissed**, and their
  `symbol_change_conflict` flags resolved. The dry run lists each one (`Unresolved
  rename, dismissed with them: …`). Left open, they could never resolve, or, with
  their blocker gone, would be left to the sweep to decide alone.
- **The audit record** is the `ops.ingestion_run` row with source `operator` and
  endpoint `security-descope`. It names every symbol and id removed, every rename
  dismissed, and what was kept (`kept_declared`, `kept_by_option`).
- **Order matters.** Run this only after the release that stops the minting is
  deployed. Before that, the next nightly load mints the removed securities back,
  with full history. For the same reason, a `--kind` that
  `[general] exclude_instruments` does not exclude is refused.
- **Not while the nightly job runs.** It still loads prices for these securities
  until they are gone, and its inserts collide with the deletes. Either the
  descope fails and rolls back whole, or the night's whole `ingest prices` run
  aborts on the first bar for a security the descope removed. Check
  `systemctl list-timers 'fafnir-*'` and run it in the day.

## Recovery

- **Interrupted backfill** — just re-run `scripts/initial_backfill.sh` (FMP mode; it
  refuses in Sharadar mode); watermarks resume per symbol.
- **Suspected bad load** — the raw payload is in `landing.fmp_raw` (by endpoint +
  symbol + `fetched_at`); Sharadar's are the files `landing.sharadar_file` ledgers
  under `[sharadar] bulk_dir`. Re-pull the window to upsert corrected values.
- **Suspected bad *feed*** — `fafnir source probe-prices` checks that FMP's
  unadjusted endpoint really is unadjusted (3 requests, writes nothing). See
  [backfill.md](backfill.md#confirming-the-price-feed).
- **Reload that must replace, not top up** — `scripts/reset_data.sh --scope <scope>`
  clears prices / actions / landing / everything, keeping migrations, partitions and
  reference data. Dry run by default; `--yes` to execute. Scope table in
  [backfill.md](backfill.md#clearing-data-for-a-reload).
- **Adjustment factors failed** — `fafnir adjust` commits per security and flags one
  it cannot compute (`adjustment_failed`) instead of ending the run; those securities
  keep their previous factors (none on a first backfill, stale afterwards) until
  fixed. Past 1% of the universe failing it exits non-zero — that is systemic — and
  it stops early if the first 50 fail without a success. See
  [backfill.md](backfill.md#when-step-5-adjustment-factors-stops).
- **Schema rollback** — `fafnir db rollback --steps N` (uses the `.down.sql`).
  Never roll back in a way that drops `core.daily_price` history without a backup.

## Ending a vendor subscription

Sharadar's licence (§10) gives 30 days from termination to delete every copy of
its data, and an affidavit if asked ([ADR 0015](adr/0015-multi-vendor-provenance-and-precedence.md) quotes it). The subscription runs
to 2027-10-18; the renewal reminder is 2027-09-18. What ending it would take is
known in advance from one report:

```bash
scripts/reset_data.sh --scope vendor:sharadar --bulk-dir /var/lib/fafnir/landing/sharadar
```

It writes nothing and refuses `--yes`. It prints counts only, so its output can be
kept or posted. It lists:
- the rows Sharadar supplied (`source = 'sharadar'`: bars, actions, the securities it
  minted, their ticker periods);
- the rows that hold its data: its master and events, the links (their `evidence`
  holds sampled closes), the `vendor_*` DQ flags (their `detail` does too), the
  corrections it made, its watermarks, and the file ledger;
- the operator edits on securities it minted, which a person has to decide about;
- the files under `[sharadar] bulk_dir`, and the dumps under `$FAFNIR_BACKUP_DIR`.

**The 30-day checklist,** if the day comes:
1. **Run the report** and keep its output.
2. **Restore FMP's rows.** List the active corrections with `fafnir vendor corrections
   list` and revert them with `fafnir vendor corrections revert ID... -m "..."`. Each
   revert puts back the FMP row Sharadar replaced (ADR 0015 §5).
3. **Delete Sharadar's rows.** There is no command for this yet: #70 built the report
   only, because plan v2 made deletion a licence-event job. Write and review it then,
   in the report's order: the rows it supplied (minted securities last, after the
   operator edits on them are decided), then its master, events, links, rejections,
   flags and watermarks.
4. **Delete the files** under `[sharadar] bulk_dir`. The ledger's rows can go with
   them.
5. **Let the dumps expire, or delete them.** `backup_dump.sh` keeps 14 days by
   default, inside the 30. The off-site copy follows only when
   `FAFNIR_BACKUP_MIRROR=yes` (the default); otherwise delete it there by hand.
6. **Refresh the marts** (`fafnir db refresh-marts`), and delete anything exported
   by hand: CSVs, notebooks, saved `duk` output.
7. **Run the report again.** Every count should read 0.

## Backups

The whole warehouse is rebuildable from `landing` + the sources, but rebuilding
costs hours and FMP bandwidth. Dumps are cheaper:

```bash
scripts/backup_dump.sh              # whole database, custom format, 14-day retention
scripts/backup_dump.sh --globals    # + role definitions (needs a superuser connection)
scripts/backup_offsite.sh           # push the dump directory off the server
```

Dump **every** schema, not a hand-picked subset. Skipping `mart` because it is
derived and `meta` because it is only bookkeeping gives you a restore that is not
a working warehouse: `meta.schema_migration` is what stops `fafnir db migrate`
re-applying every migration on the restored copy, and without the `mart` views
there is nothing for `fafnir db refresh-marts` to refresh.

Scheduling both, and practising the restore, are in
[install_hetzner.md §9](install_hetzner.md#9-backups).

The dump script also copies the two Parquet stores pg_dump cannot see: the factor
store once per file ([Backups of the store](#backups-of-the-store)), and the
forecast store as a mirror that follows its register
([The forecast store's backup mirror](#the-forecast-stores-backup-mirror)).

**Sharadar's files are not backed up, by decision.** The dump holds the file ledger,
`landing.sharadar_file`, but not the files it names under `[sharadar] bulk_dir`,
and `backup_offsite.sh` copies only the dump directory. There are two reasons:
- The files are re-downloadable while the subscription lasts, and a fresh
  download is the current one anyway.
- Off-site copies of a vendor's whole tables are the licence's question, not a
  backup's.

What a restore brings back is everything loaded from them: the Sharadar rows are
in `core`, and they are in the dump. After a restore onto a new host, ledger rows
whose files are gone describe nothing; the next bulk download records the files
again. As Sharadar rows reach `core`, the dump grows with `core.daily_price`
(see [backfill.md](backfill.md#disk-budget-with-sharadar)).
