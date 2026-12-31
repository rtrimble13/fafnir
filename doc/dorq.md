# dorq: the Bayesian data-quality engine

[dorq](https://github.com/rtrimble13/dorq) is a linter for price series. Where the SQL
checks ask whether a move is larger than 50%, dorq asks whether a bar is a **data
error**. It weighs a bad print, a price at the wrong scale, an unreported split, a
history at the wrong date, a feed outage and a real move against each other, and
reports the probability of an error, the evidence, and the repair it suggests.
[ADR 0013](adr/0013-dorq-dq-engine.md) records why it runs beside the SQL checks
rather than instead of them. From dorq 0.13 it judges the financial statements too,
in a run of their own ([Statements](#statements)).

**Cutover is decided by the [dorq efficacy plan](plans/dorq-efficacy.md)** (#267). A
domain (bars, statements) cuts over only when an audit that neither engine selected
shows dorq significantly better in both precision and recall; until then it stays in
shadow. That plan's bar supersedes the cutover criteria stated below where they differ.

## Install

dorq is a single static binary, and fafnir needs dorq 0.13.0 or later: the first
release with every check fafnir reads, the statements' among them
([Statements](#statements)). That is `DORQ_MIN_VERSION` in `src/fafnir/dq/dorq.py`.
Every run checks the binary's version first and refuses an older one, and
`fafnir status` marks it (`TOO OLD`). A development build of dorq, one not made
from its tagged release, reports a version like `0.15.0-dev`: fafnir runs it when
`0.15.0` meets the minimum, with a warning in the log, since its flags name a
version no archive has. Production runs a release. Check a release archive,
unpack it and link it:

```bash
version=0.29.0
base="https://github.com/rtrimble13/dorq/releases/download/v${version}"
curl -fsSLO "${base}/dorq-${version}-linux-x86_64.tar.gz"
curl -fsSLO "${base}/SHA256SUMS"
sha256sum --check --ignore-missing SHA256SUMS
sudo tar --no-same-owner -xzf "dorq-${version}-linux-x86_64.tar.gz" -C /opt
sudo ln -sfn "/opt/dorq-${version}-linux-x86_64" /opt/dorq
/opt/dorq/bin/dorq --version
```

The archive unpacks to `/opt/dorq-<version>-linux-x86_64`, which is what the link
names. Keep `--no-same-owner`. Run as root, tar otherwise keeps the owner recorded
in the archive. From 0.8.0 that is root, but earlier archives recorded a uid from
the build machine. On the host that uid belongs to whichever local account has it,
and that account could then replace a binary the service user runs with the
warehouse's credentials. To upgrade, unpack the next version beside this one and
move the link. To roll back, move it back.

Or build it from source with the `release` preset (dorq's README). Either way the
binary is `/opt/dorq/bin/dorq`, which is `[dq] dorq_path`'s default.

The minimum moves in the pull request that first reads a newer dorq's output, in
lockstep with that dorq release (the efficacy plan's decision 5), and the
`version=` above moves with it. `test/fafnir/test_dorq_version.py` fails when the
install steps name a version below the minimum, or this section states another.
Before 0.13.0, the floor was 0.8.0: 0.7.0 refuses its whole actions file over a
dividend of zero, which `core.corporate_action` holds.

## Configure

In `~/.fafnirrc` (all optional):

```toml
[dq]
engine = "both"            # sql (default) | dorq | both -- what `fafnir dq run` runs
dorq_path = "/opt/dorq/bin/dorq"          # or FAFNIR_DORQ_PATH
dorq_config = "/etc/fafnir/dorq.toml"     # dorq's settings; empty: dorq's defaults
dorq_shadow = true         # dorq's flags to dorq_shadow_dir, not the queue
dorq_shadow_dir = "/var/lib/fafnir/dorq-shadow"   # absolute on a host: see below
dorq_work_dir = ""         # a run's working files; empty: dorq-work beside the shadow dir
dorq_lookback_sessions = 260              # bars per security on a nightly run
dorq_threads = 0           # 0: one per core; the output does not depend on it
dorq_backfill_max = 500    # most securities a night's backfill judges (see Window)
dorq_market = "SPY"        # the market reference (--market); empty sends none
dorq_statements = false    # dorq on the statements too: see Statements
```

`dorq_shadow_dir` defaults to `var/dorq-shadow`. Like `log_dir`'s default, it is
relative to the working directory, which suits a checkout and not a host. The
systemd units run from `/opt/fafnir`, so the nightly would write inside the
deployed git checkout. A `fafnir dq compare` run from any other directory would
then look somewhere else and find nothing. On a host, set an absolute path the
service user can write, such as one under its home (`/var/lib/fafnir` in
[install_hetzner.md](install_hetzner.md)). Not one under `/home`: the units run
with `ProtectHome=read-only`.

`dorq_work_dir` is where a run keeps its working files: the calendar, actions,
meta and items files beside dorq's input, and dorq's output before fafnir reads it.
Each run has a directory of its own there, removed when the run ends. The next run
prunes a directory that a killed run left, once it is 6 hours old. Empty, the
default, is `dorq-work` beside `dorq_shadow_dir`, so `/var/lib/fafnir/dorq-work` on
the host. It is on disk on purpose. Under a unit's `PrivateTmp` on a host whose
`/tmp` is a tmpfs, a file in the system temporary directory is memory. That was how
the first statements night on the host ran out of it (see
[Memory](#memory-on-the-host)).

`dorq_config` is dorq's own TOML. dorq ships fafnir's starting configuration at
`/opt/dorq/share/dorq/priors/fafnir.toml`. Point at it from a file of your own,
which the calibration fitted on this warehouse's labels joins later (see
[Calibrate](#calibrate)):

```toml
# /etc/fafnir/dorq.toml
include = ["/opt/dorq/share/dorq/priors/fafnir.toml"]
```

With `dorq_config` empty, dorq runs `--isolated` on its defaults. It never reads
a `dorq.toml` that happens to sit in the working directory.

`dorq config show --config /etc/fafnir/dorq.toml` prints the settings in effect.
It also prints a hash, but that is not the hash a run stamps on its reports.
Every flag carries `detail.dorq.config_hash`, and that hash covers the config file
**and** the options fafnir passes to `dorq check` **and** the calendar's content.
So it changes when `ref.trading_calendar` changes, even with the config file
untouched. `config show` takes only `--config` or `--isolated`, so it prints the
config file's own hash, a different number, and cannot reproduce a run's. On the
host, `config show` printed `c0195518ff64845f` while every row of the first shadow
night carried `119a126869e5c4f0`.

Use the run's hash to compare runs with each other. Two runs with the same hash
were judged under the same settings and calendar. Each run keeps it in
`ops.ingestion_run`, as `params.dorq_config_hash`. To see which config file a run
used, read the command line it logged:

```
dorq: /opt/dorq/bin/dorq check --config /etc/fafnir/dorq.toml - --format fafnir ...
```

`fafnir status` prints a `dorq` line, with its version and mode, once the engine
includes dorq or a binary is installed.

## What a run does

```bash
fafnir dq run --engine both            # the nightly: SQL checks, then dorq
fafnir dq run --engine dorq --full     # dorq over every bar of every security
fafnir dq run --engine dorq --no-shadow   # into the queue (after cutover)
```

1. **Export.** The bars stream from `COPY core.daily_price ... ORDER BY
   security_id, trade_date` straight into dorq's stdin. They are raw bars, as
   ADR 0001 stores them. To dorq 0.19.0 and later each bar also carries its
   provenance (DE-26, #275), in the column names dorq reads (dorq's
   doc/context.md, "Bars: source and load date"):
   - `source`, the writer that holds the bar (`fmp`, `tiingo`, `sharadar`,
     `operator`). Where it changes, a step to another level is evidence of a
     history stitched from two vendors, or an era of one inside the other's:
     `dorq_history_segment` (DQ205) reports it at the seam, naming both, where
     the step alone is under every outlier screen. The bars `vendor correct`
     relabelled (2026-11-21, the 1997-12-31 seams) are such seams;
   - `loaded_on`, the UTC date of `loaded_at`. UTC, not New York's: the nightly
     load starts at 23:15 New York time, so its rows can straddle New York's
     midnight, and never UTC's. Many securities with one pattern in the bars
     loaded on one day is one load fault, `dorq_load_cohort` (DQ306): the late
     fills written as zero-volume copies of the close before, behind the 35
     `no_valid_bar` labels, are its pattern. It is cross-sectional, so `dq
     recheck` and the backfill pass leave it alone, and it is one condition a
     load day (its record key is the day), whatever members the nights name.

   An older dorq is sent the bars without them, and reports as before. Beside
   the bars go four files:
   - `ref.trading_calendar` for the venue (`--exchange`, NASDAQ by default);
   - `core.corporate_action`, splits and dividends as stored. That includes
     dividends of zero, which the feed sends for funds and stocks alike and the
     schema allows. dorq reports each as `dorq_dividend_implausible` (DQ705) at
     warn: the feed lost the amount, or the event paid no cash;
   - the security master (`--meta`), every field fafnir passes:

     | Field | From |
     |---|---|
     | `security_id` | the series |
     | `asset_type` | `core.security.asset_type`; dorq's profiles match on it |
     | `nav_priced` | the rule `stale` uses (`NAV_PRICED_PREDICATE`) |
     | `exchange` | `core.security.exchange_code` |
     | `peer_group` | a fund's family, from DE-25 (#274): see below. Empty for an operating company, and for a fund with no family |
     | `leverage` | how many times its index a fund moves in a day, from DE-32 (dorq#51): see below. Empty for an operating company, and for a fund whose name states no multiple |

     **`peer_group`** is the sponsor's brand a fund's name starts with
     (`fund_family`): "ProShares UltraPro QQQ" is `proshares`, "First Trust Dow
     Jones Internet Index Fund" `first trust`, "Technology Select Sector SPDR Fund"
     `spdr`. No vendor field holds the sponsor (`core.security` carries the
     vendor's name, Sharadar's TICKERS has no sponsor column), so it is derived:
     the name is `core.security.company_name`, or the linked vendor's name when that
     is empty; a fund is `asset_type` etf or fund, or `is_etf` or `is_fund`; a
     brand of several words is in `FAMILY_BRANDS`, one named inside the name in
     `FAMILY_INSIDE`, and a first word that names no sponsor ("Ultra", "S&P",
     "The") gives none (`FAMILY_NOT_A_BRAND`). A family has at least three members
     in the whole security master, so a backfill pass over one security names the
     same family as the night. dorq reads it for DQ601: siblings moving by the
     same split ratio on the same day are each other's evidence of a split, and a
     cohort all of one family is a family splitting together, reported once. On
     2026-11-19, 13 ProShares ETFs split with no split row on file, and dorq,
     without it, reported 12 bad prints and one DQ203.

     **`leverage`** is the multiple a fund's name states (`fund_leverage`):
     "Direxion Daily Semiconductor Bull 3X Shares" is 3, "ProShares UltraShort QQQ"
     -2, "ProShares Short VIX Short-Term Futures ETF" -0.5. No vendor field holds it
     either. It is read from a number with its x, from ProShares' own words (Ultra,
     UltraPro, Short, UltraShort, UltraPro Short) and from "Double Long" and "Double
     Short"; about 1,200 of the warehouse's 14,500 funds have one. An inverse fund
     whose name gives no number has none, nor has a multiple above 5, which is a
     vendor's lost decimal point ("15X"). The name is today's, so a fund that changed
     its multiple carries the new one over its whole history. dorq 0.29.0 and later
     read it: a fund at 3 starts from a beta of 3 to the market, and the volatility
     expected of it is three times an unleveraged fund's, so its ordinary day is not
     read as a large move. An older dorq passes over the column.

     **`tick_size` is not passed.** fafnir holds no tick for a security, and dorq's
     own, from the date and price (the $0.01 grid above $1, $0.0001 below), is the
     one a column would repeat;
   - **the market reference** (`--market`, DE-25): every raw bar of `[dq]
     dorq_market`, `SPY` by default (SPDR's S&P 500 ETF: listed since 1993, never
     split, so its raw closes are a level series; its quarterly ex-dates drop it by
     about 0.3%, inside an ordinary day). dorq judges each move net of beta times
     the market's, so a crash day's fall is the market's, not every series' own,
     and reports the market's own extreme days as DQ602 (info, so not written by
     the bars run). The ticker resolves as the loaders resolve one. With no
     security holding it the run warns and goes without; empty sends none.

   dorq expects raw bars with the actions beside them. That is what lets it tell a
   split that is right from one that is misdated, inverted, missing from the bars
   or applied twice.
2. **Window.** A nightly run reads the last `dorq_lookback_sessions` sessions of
   bars, reports from five sessions before the previous run's as-of date, and
   judges staleness against the market's latest open session (`--as-of`). `--full`
   reads and reports everything. The first run has no previous date and reports
   the whole lookback.

   **A night is judged once.** When the market's latest session is a date a run
   already judged (its watermark), a nightly run judges nothing and says which run
   did: no session has loaded since. That is a failed load (2026-10-31: Sharadar's
   SFP answered 503, the night stopped before its prices, and `fafnir-dq` re-judged
   10-29), a market holiday, or `dq run` run a second time. A `--full` run's night
   counts as judged too. The SQL checks still run. `--rerun` judges the night again,
   over the span that night's run used (step 5, **Write**): the deliberate re-run
   after a repair. Skipping costs the next night nothing, since its backfill pass
   starts from the last run that judged a night.

   **Backfill.** A bar is judged on the nights whose window it falls in. History
   that arrives, or changes, behind the window falls in none. CELG-RI was minted
   on 2026-10-13 with bars back to 2022. The SQL checks have no window: they
   rescan every security's whole history each night, and wrote ten outliers on
   its history that night. dorq never saw those bars. So after the window, a
   nightly run judges the
   **whole history** of each security whose history before the window is new or
   was rewritten since the previous night's run started (`rewritten`, DE-24, #273):
   - `new`: minted since (`core.security.first_seen_at`), with bars before the
     window;
   - `override`: an operator override made or revoked since, on a date before the
     window: `prices delete|shift|rescale`, `actions add|delete|redate`, and
     `security split-history` (both sides of it);
   - `correction`: a `vendor correct` of a bar before the window, made or reverted
     since (`ops.vendor_correction`). A revert puts the old row back with its old
     `loaded_at`, so only that record dates it;
   - `merge`: `security merge`, `merge-rename`, `dedupe` or a merge across vendors
     that moved bars before the window onto the survivor since. The moved bars keep
     their own `loaded_at` and `ingestion_run_id`, so the merge records itself in
     `ops.ingestion_run` (source `operator`, endpoint `security-merge-bars`,
     `params` `survivor_id`, `victim_id`, `bars`, `first_date`), in the merge's own
     transaction;
   - `loaded`: any bar before the window written since
     (`core.daily_price.loaded_at`): the vendor revising its own history (the
     Sharadar price load revises 8,000-12,000 older bars on an ordinary night), a
     re-pull, `ingest sharadar-prices --gap-fill`, and the new rows of a `vendor
     correct`.

   On 2026-11-20 the `vendor correct` runs 1627-1630 rewrote 351 securities'
   histories, and the next night's pass, which then read only new securities and
   overrides, took 28 securities, none of them those 351. dorq never judged the
   seams they left (126 securities joined at 1997-12-31, 9 of them at 10-50%).

   The `loaded` rule reads `core.daily_price` by `loaded_at` before the window, which
   has no index: one sequential scan of the older partitions a night, as the SQL
   checks' own rescans make.

   It is the call `dq recheck` makes: those securities' bars, no `--since`. Of its
   reports it keeps those dated before the window (the window's own dates are the
   nightly run's), less cross-sectional rows (a cohort of a few new names means
   nothing) and stale-feed rows (the window judged staleness), and less any the
   night already holds. A re-run of the night measures "since" from the same
   previous night, so it takes the same securities, and any rewritten since.

   It judges at most `dorq_backfill_max` securities (500 by default). Over it, the
   deliberate rewrites (`new`, `override`, `correction`, `merge`) go first, then the
   rest by how many older bars were written, most first. It warns, and records the
   ones it left out (`params.backfill.left_out`). That many is a universe rebuild,
   and wants `--full` for the rest. A failure in the pass fails the run, so the
   watermark stays where it was and the next night takes the same securities.

   The Sharadar backfill (#77) is over the limit: `vendor mint-delisted` mints
   thousands of dead issuers in one night, and `ingest sharadar-prices --gap-fill`
   writes bars behind the window of thousands that already had a history. Run
   `fafnir dq run --engine dorq --full` once after them.

   Two things to know before a `--full` run in shadow mode (both met on the host on
   2026-10-22, #77):
   - **It replaces that night's shadow file.** Its as-of date is the market's latest
     session, the date the night's run already wrote. The next night's `dq compare`
     then counts "new per night" against a whole-history file, so that night's figure
     is meaningless. Copy the night's file aside first. If the figure matters, put
     it back (as `fafnir`) before the next morning's `dq compare`.
   - **It becomes the "previous night" of the next nightly run.**
     `previous_night_start` does not pass over full runs. The next night's backfill
     pass therefore takes what was minted or overridden since the full run started.
     Anything minted or overridden between the night's run and the full run is
     judged only in the full file. Run it before that day's repairs.
3. **Run.** `dorq check --format fafnir --exit-zero`. Each line is an
   `ops.data_quality_flag` row: `check_name` is `dorq_<check>` (`dorq_bad_print`,
   `dorq_scale_shift` …), `record_key` is `{"trade_date": …}`, and `detail` is
   dorq's whole report (`p_error`, `hypotheses`, `evidence`, `suggested_action`,
   `dorq.version`, `dorq.config_hash`).
4. **Filter.** Stale-feed reports (`dorq_stale_feed`, DQ304) on securities that
   are not actively trading, or that nothing feeds (`feed_frozen_on`, ADR 0020),
   are left out. This is the SQL `stale` check's own rule (`is_actively_trading
   AND feed_frozen_on IS NULL`), read when the run is made. dorq cannot tell a delisting
   from a feed outage: on the first shadow night, 1,127 of its 1,195 stale-feed
   reports were on securities fafnir already knew had stopped trading. Their other
   reports are kept. A delisted security's bars still go to dorq, so its history
   is still judged for bad prints, splits and the rest. The run logs how many it
   left out. `dq recheck` applies the same filter, so it closes an open
   `dorq_stale_feed` flag once its security stops trading.

   **Cohort gaps without the series that end.** DQ303 (`dorq_cohort_gap`) counts
   a series that stops before the as-of date as missing on the session after its
   last bar, and dorq's `--meta` has no field that says a series ends. When 3,946
   funds nothing feeds were frozen at their 2026-11-06 bar, every night with 11-09
   in its window reported "4,008 of 15,837 series ... have none on this one ... a
   failed load". A cohort also downgrades each member's DQ304 to info, below what
   the run reports, and names no members. So the false cohort hid real stale
   feeds: 37 thinly traded SFP ETFs that Sharadar stopped sending after 11-06,
   which the SQL `stale` check flagged on 11-11, had no dorq report at warn and
   above. So each cohort gap of a run over the whole universe is judged
   again without the securities fafnir knows end the session before its date: not
   actively trading or frozen (the rule above), with that session as their last
   bar and a bar on at least 19 of the 20 sessions ending there (DQ303 counts only
   the series it expected that day). They come out of the session's expected and
   missing counts, the expected misses shrink in proportion, and DQ303's own
   Poisson test runs at the config's `cohort_min_series` and `cohort_max_tail`
   (from `dorq config show`).
   - A cohort that no longer passes is left out, and counted in `dropped`. The
     11-02 cohort (66 of 15,838) held 11 securities delisted on 10-30; without
     them, 55 against 32.0 expected is not one.
   - One that still passes is kept, its figures and message restated on the rest,
     with dorq's own under `detail.fafnir`. It names its members, as
     `detail.detail.members` (where dorq writes a cohort's, so `dq compare` and the
     queue read them), with `detail.fafnir.members_estimated`. They are fafnir's
     estimate: the near-daily securities, not ended, with no bar on the date and a
     bar on the session before it or after it. Without the 3,954 that end on 11-06,
     11-09 is 54 of 11,883 against 24.1 expected: still a cohort, because the SFP
     ETFs that stopped together are one. It is now reported at error as what it
     is, naming 48 securities (30 of them stopped on 11-06).

   The ended securities' bars still go to dorq, so their history is still judged.
   Not undone: the downgrade itself. The members' stale tails are not in the run's
   output to restore, so a cohort left out leaves them unreported by dorq. The
   fix for that is in dorq: a series-end field in `--meta` that DQ303 honours.
5. **Write.** In shadow mode the rows go to `<dorq_shadow_dir>/<as-of>.jsonl`.
   Otherwise one set-based insert writes them, with the same two guards every SQL
   check carries: a condition already open, or accepted, is not written again. The
   as-of date goes to `ops.load_watermark`.

   A shadow file is named by its as-of date, and a `--rerun` for the same date
   replaces it. `dq compare` reads one file a night, so the re-run judges the
   same night: it takes `--since` from that night's run (the newest successful
   nightly run of the same endpoint for that date) and the same backfill
   securities. On unchanged data its file is byte for byte the first's; after a
   repair, it is a fair re-judgement of the same span. Up to v1.4.0 the second
   run reported only from five sessions before the night's own as-of date, and the
   nightly ran DQ twice (the daily, then `fafnir-dq`), so every night's file was
   the narrower one. DQ now runs once a night, from `fafnir-dq`
   ([operations.md](operations.md)). A second run without `--rerun` writes nothing
   (step 2), so the scheduled run on a night with no new session leaves the judged
   night's file as it stands.

**The run's record.** Each run has a row in `ops.ingestion_run` (`source =
'dorq'`, endpoint `dq-run` or `dq-shadow`), which the MCP `ingestion_runs` tool
shows. It is written before dorq starts, so a run that fails still leaves one:
`status = 'failed'`, with dorq's message in `error_message`, and the watermark
where it was. `started_at` and `finished_at` are the real times. `params` holds:

| Key | What |
|---|---|
| `dorq_version` | the binary's version (null on a failed run; dorq's exit message names it) |
| `dorq_config_hash` | the hash on the run's reports (null when dorq reported nothing) |
| `dropped` | the reports the filter left out, per check: `{"dorq_stale_feed": 1127, "dorq_cohort_gap": 1}` |
| `since`, `shadow`, `full` | the window's `--since`, whether the run went to the shadow, and whether it was `--full` |
| `backfill` | a nightly run's backfill: `securities` (how many were new or rewritten), `security_ids` (those it judged), `before` (the window's first date), `reports` (added), `reasons` (securities per reason: `new`, `override`, `correction`, `merge`, `loaded`; one security can have several), `deliberate` (securities with a reason other than `loaded`), and `left_out` (those over `dorq_backfill_max`, not judged). Runs before 3.51.0 have no `reasons`, and record a pass over the limit as `skipped` with `security_ids` empty |
| `holding` | the SQL flags' state as the run found them, for `dq compare`: `since` (how far before the window it reaches) and `states` (`{dq_flag_id: holding\|traded_since\|inactive}` for every `outlier`/`gap`/`stale` flag open at the run's start that compare can fetch). Absent above 20,000 flags |

**Runtime.** dorq checks while the bars stream in, so a run takes about as long as
the export. On a test cluster, 2.3M bars took these times:

| Step | Time |
|---|---|
| Postgres `COPY` of the bars, sorted, on its own | 3.1 s |
| The same `COPY` through `fafnir dq run` into dorq | 4.6 s |
| dorq alone, from a file, four threads | 1.4 s |

At that rate:
- a nightly window of ~8M bars (30,000 securities × 260 sessions) takes about
  16 s;
- a `--full` run over 150M bars takes about 5 minutes, nearly all of it Postgres
  reading and sorting the history.

Measured on the production host (3.8 GB RAM) on 2026-10-22: a `--full` run over all
84.9M bars (5.2 GB through dorq) took **6 min 3 s** at a peak of 668 MB RSS.

## The shadow period

Until dorq's flags have earned the queue, they go to the shadow directory. Each
morning:

```bash
fafnir dq compare                                    # the newest shadow night
fafnir dq compare --labels-from-db                   # with precision
fafnir dq compare /var/lib/fafnir/dorq-shadow/2026-10-1{2,3,4}.jsonl --labels-from-db
fafnir dq compare /var/lib/fafnir/dorq-shadow/2026-10-06.jsonl --json
```

`--labels-from-db` is the normal way to give it labels: the warehouse's own, as
`dq export-labels` would write them, read in process. On the host the agent and the
fafnir user share no writable directory, so a file is a detour; `dq export-labels
--out - | fafnir dq compare --labels -` is the pipe if one is wanted. Several files
are several nights, with a summary over their distinct conditions at the end; with
`--json` they come as `{"nights": [...], "all": {...}}`, and one file as before
(every v1.4.2 key, and v1.5.0's beside them).

- **Overlap.** Of the `outlier`, `gap` and `stale` flags keyed in the night's
  window, how many dorq also reports, by its successor codes:

  | SQL check | dorq codes |
  |---|---|
  | `outlier` | DQ2xx, DQ601, DQ7xx |
  | `gap` | DQ301, DQ303 |
  | `stale` | DQ304, DQ501 |

  Also: how many of dorq's reports no SQL check made.

  A flag is "also reported" when a successor report is about its security within
  the slack (`--slack`, three calendar days) of its date. So the flags fetched are
  those keyed from the window's first date less the slack to its last date plus
  the slack: a `stale` flag is keyed on the last bar's date, and DQ304 on the
  first missing session after it, so the two straddle the window's start. Every
  flag on a security the night backfilled is fetched too, at any date. A report
  is about:
  - the dates it spans, and the move a misdated split explains (DQ701 is keyed
    at the split's ex-date, the move at `detail.detail.move_date`);
  - its security, or for a cross-sectional row (no security), each security in
    `detail.detail.members`. dorq 0.9 writes it as a comma-separated string of
    series ids (`"9161,10640,11237"`), because every value in a dorq report's
    `detail.detail` is a scalar; a list is read too. `compare` before v1.4.2 read
    only a list, so v1.4.1's figures under-credit DQ601. dorq up to 0.8.1 does
    not write `members`, so its cohort rows cover no one. A cohort row counts
    once among dorq's reports.

  A flag written after the run is not one the night could have matched, and is
  left out.
- **Holding.** Recall is measured on the flags whose condition still **held**
  when dorq ran: open at the run's start (not resolved or accepted by then), and
  for `stale`, on a security with no bar between its `last_date` and the night,
  and not delisted by then. A `stale` flag stays open until `dq recheck` closes
  it, so a security that has traded since still carries one. On 2026-10-12, 12 of
  the 21 stale flags dorq did not report were like that, and 5 more were closed.
  The flags dorq did not report are counted by why: still holding (a miss),
  closed, traded since, inactive.

  The state is the one the run recorded (`params.holding`, the **holding
  snapshot**), not the one `compare` could compute later. `core.daily_price` as it
  stands later holds bars the night could not have seen: FMP delivered fifteen
  securities' missing bars in the 10-14 load, and the 10-12 night's stale recall
  moved from 23/25 to 8/10 after the fact. The 5-session re-read overwrites
  `loaded_at` and `ingestion_run_id`, so the bars cannot say what was there. A
  run from before v1.5.0 has no snapshot; its states are recomputed as of its
  start, and the output says so.
- **Before the window.** A `stale` flag keyed before the window is a condition
  that may still hold: a feed that stopped on 10-02 is still stopped on 10-14.
  Every `stale` flag open and holding at the run's start is fetched, whatever its
  date, and counted on its own line, against any DQ304/DQ501 report on that
  security dated from the flag's on. dorq up to 0.9 keys DQ304 on the first
  missing session and stops reporting once that date leaves `--since` (XJUL, XAPR,
  XFEB and FPAS on 10-14; VAI never), so the line shows misses until dorq 0.10
  keeps reporting a stale feed while it holds. `gap` flags are not fetched this
  way: a missing session in the middle of a history is a fact about one past
  date, which no nightly window reports again by design, so every open historical
  gap would count as a miss.
- **New flags per night.** The conditions in this night's file absent from the
  previous night's (the newest shadow file dated before it), of which the
  backfill pass's (`params.backfill`: its securities, dated before the window),
  against the `outlier`/`gap`/`stale` flags written between the two runs'
  starts. The cutover bar is 70% fewer. On the host: 10-13, dorq 91 (57 the
  history pass) against SQL 26; 10-14, 33 against 25. A night with no previous
  file says n/a.
- **Conditions.** dorq up to 0.9 keys a cross-sectional row on its date alone, so
  two cohorts on one date (a 2:1 group and a 3:2 group, 2026-10-06) shared a key
  and merged in every count. One rule, `fafnir.dq.dorq.condition_key`, keys them
  apart by the cohort's split `ratio` -- dorq 0.10's own key -- in compare's sets,
  the backfill's dedupe and the queue's `record_key`. Not by `members`: a cohort's
  membership changes as it is re-judged (six series on 10-12, five on 10-13), and
  dorq 0.8.1 writes none. A cohort gap (DQ303) is keyed on its date alone: there
  is one per session, and the members fafnir estimates for it change as series end.

  A report on a flag the queue *accepted* as a market fact is counted at the
  foot. With `--labels` it counts as false when it is of a DQ2xx code on that
  security and date. A cohort row or misdated split there is unlabelled: labels
  match as dorq-eval's do, not as the overlap does.
- **Precision.** Against the labels, per code, at warn and above, and at error:
  **strict** precision (right / judged) and **fault** precision ((right + other
  fault) / judged) -- DQ701 that found a real duplicate split row under the
  phantom-row code DQ702 is a fault, not a right. A coverage line says how many
  reports any label judged: 3, 12 and 2 of 89/145/116 with v1.4.2's export.
  Matching is dorq-eval's: a fault label within three days, with the code it
  expects, and a market fact on its date. A cohort fact (`series "*"` with
  `members`) covers only the cohort rows naming one of its members.

  A label judges a night only when the night's run started before its
  `applies_until`: a repair label stops applying when the repair was made. The
  WORX rescale of 2026-10-13 18:52 covered 2016-2026, and the 10-13 night ran at
  10-14 03:48, on the corrected bars: v1.4.2 scored nine reports against a repair
  dorq never saw. `--labels-ignore-time` turns this off (calibration-style use);
  `--verified-only` keeps the labels marked verified.

  Several files add a summary over their distinct conditions, each judged by the
  first night that reported it: the report the queue would have written. With the
  77 labels verified that week (hand-20261015.jsonl), the three nights 10-12..14
  were 239 conditions, 45 judged: 0.378 strict / 0.667 fault at warn and above,
  0.636 / 0.727 at error. (238 before the cohort key: two cohorts on 10-06.)

  With `--dorq-eval PATH` (by default `dorq-eval` beside `dorq_path`, when built
  there), dorq's own tool scores the same night against the same labels, and
  compare says where the two disagree, code by code and at error. dorq-eval is
  built with dorq's tests and not installed by default; it reads `dorq check
  --format csv`, so compare writes the night in that shape. Its "warn" row is
  warn only (compare's is warn and above), and it reads no `members`, so a
  cohort fact can differ.
- **Recall on confirmed errors.** With labels, compare measures both engines
  against the faults that were confirmed, not only dorq against the SQL flags.
  The confirmed errors are the `data_error` labels on one security that are about
  the night: their dates overlap the window within the slack, or they are on a
  security the night backfilled. They are scoped exactly as precision is: those
  that applied when the run started, and with `--verified-only`, those verified.
  On each, compare asks:
  - **dorq:** is a report at warn and above on it, matched as precision matches?
  - **The SQL checks:** is an `outlier`, `gap` or `stale` flag on its security,
    detected by the run's start and still open then, dated within the label's
    dates and the slack? A `stale` flag is dated at the feed's last bar, before
    the sessions it is about, so it counts when it spans them: from that bar to
    the day it was closed, or on while it is open.

  Both engines are asked what they were saying when the run started: dorq by the
  night's file, the SQL checks by their open flags. A flag closed before the run
  does not count. A bar fault is often closed by the load that made it. On
  2026-11-10 the vendor filled 28 thin ETFs' missing sessions with zero-volume
  carries of the prior close, and the night's re-check closed their `gap` and
  `stale` flags because a bar now existed. Counting those closed flags gave the
  SQL checks 28 of 28 on the wrong bars, against dorq's 0, three nights after
  neither engine could see them. The statements' recall still counts closed
  flags: a statement flag is closed by a person's judgement, not by a load.

  `found` needs a code the label expects. For an SQL flag, that is one of its
  check's successor codes, as in the overlap table. `any` takes any code. A table
  by the label's kind shows where the confirmations came from. The labels pool
  both engines' confirmations (repairs made on SQL flags, verdicts stated on
  dorq's reports), so neither engine's recall is 1 by construction. This
  mirrors the statements' recall. In `--json` it is `recall` (`labels`, `dorq`
  and `sql`, each with `found`, `any`, `recall` and `recall_any`, and
  `by_kind`). A summary over several nights does not carry it.

  **Why it exists.** The holding recall above is measured on the SQL flags, and
  most SQL `outlier` flags are real moves. Of the 247 in the 2026-11-11 night's
  window, 201 were closed, most accepted as market facts. dorq staying silent on
  those is right, and the holding recall counts it as a miss (14-22% on the
  November nights). This line asks the question the bar's recall clause is after:
  of the faults that were real, how many each engine reported. The bar's text
  below is unchanged; read its recall clause against both lines.

dorq plan §8 sets the cutover bar:
- precision of 0.85 or better at warn, and 0.95 or better at error;
- recall no lower than the SQL checks', on the conditions still holding;
- at least 70% fewer new flags a night;
- an expected calibration error of 0.05 or less.

It must hold over at least 20 sessions. Then set `dorq_shadow = false`.

### The audit: the cutover gate (DE-03, DE-04)

The bar above is measured on labels the queue derives, and those cannot show which
engine is better: most come from the SQL checks' own dispositions, and the
statements sample was drawn from dorq's reports. Since 2026-11-23 the cutover is
decided on an **audit cycle** instead (doc/plans/dorq-efficacy.md): a sample of one
night of one domain that neither engine selected, each unit drawn with a known
probability, each verified on an outside source.

```bash
F="sudo -u fafnir /opt/fafnir/.venv/bin/fafnir"
$F dq sample --domain bars --cycle 2026-11-24-bars --seed 1124 --dry-run   # the design
$F dq sample --domain bars --cycle 2026-11-24-bars --seed 1124             # store it
$F dq audit worksheet 2026-11-24-bars > ws.jsonl                # blind, for the verifier
$F dq audit verdicts 2026-11-24-bars - --by claude --dry-run < verdicts.jsonl
$F dq audit verdicts 2026-11-24-bars - --by claude < verdicts.jsonl
$F dq audit worksheet 2026-11-24-bars --second > ws2.jsonl      # the second verifier's
$F dq audit verdicts 2026-11-24-bars - --second --by claude-second < second.jsonl
$F dq compare --audit 2026-11-24-bars [--audit <the next cycle>] [--json]
$F dq compare --audit 2026-11-25-bars --audit 2026-11-28-bars --pool   # recall over both
$F dq audit list
```

The worksheet goes to stdout and the verdicts come from stdin (`-`): on the host
the agent and the fafnir user share no writable directory.

**The unit** is a bar or a missing session, `(security, trade date)`, or a
statement period, `(security, period type, fiscal date)`; `-` stands for the period
type of a finding about no one period (a stale filer). A report or flag is
*keyed* at the unit its own key names: its security, or each member of a
cross-sectional row, and the date it is about.

**The frame and its strata**, for the night (`--night`, default the newest):

| Stratum | What | Target (bars, statements) |
|---|---|---|
| `dorq:<code>` | dorq's conditions at warn and above, by code; on statements as written | `--per-code` 8, 6 |
| `dorq:error` | dorq's at error | `--errors` 25, 20 |
| `dorq:withheld` | statements: reports the ingest withholds (an accepted SQL predecessor) | `--withheld` 0, 10 |
| `sql:<check>:new`, `sql:<check>:standing` | the SQL checks' flags at warn and above open when dorq's run started, new since the previous night's run or older | `--per-check` 10, 6 each |
| `none:random` | units neither engine keyed: the window's bars and missing sessions (securities fed in the 20 sessions before it, not delisted or frozen); every statement period | `--random` 40, 30 |
| `none:near` | of those, bars near the thresholds: a move of 30-50%, a session missing on a series that traded 60-80% of those 20 sessions | `--near` 25, 0 |

A stratum's rate is its target over its frame size, at most 1. A unit's
**inclusion probability** is the largest rate of the strata it is in, and it is
drawn when the MD5 of `seed|domain|security|period type|date` (13 hex digits, as a
fraction) falls below it. Python computes the hash for the engines' units and
Postgres for the rest, with the same result, so a seed draws the same cycle on any
host, and a larger target keeps every unit a smaller one drew. The expected size is
the sum of the targets less the overlaps. `design` records, per stratum, the frame
size, target, rate and units drawn, and the volume each engine would have written.

**Blind verification** (decided 2026-11-23: Claude verifies every label, with no
human spot check). The worksheet gives each unit its number, its security and date,
and `data`: the data as it stood when drawn. For a bar that is the stored bar (or
none), five bars either side, the corporate actions within 30 days, the tickers that
day and whether it was a session. For a statement period it is every version of
each statement with the values of the items to verify, and the periods on file within
two years. It never gives the strata, the probability, what either engine said, or
a verdict. Item numbers follow the hash, not the strata. The items to verify on a
period are a core set (revenue, net income, shares; assets, liabilities, equity,
cash, shares outstanding; operating cash flow), the items any engine named on the
unit, and two more of each statement drawn by the seed, so the list does not show
which an engine named.

The verifier answers each unit with one JSON line:

```json
{"item": 17, "verdict": "error", "kind": "missing_bar",
 "source": "https://stooq.com/q/d/?s=abcd.us", "value": "2026-11-19: close 4.12, volume 5,300",
 "note": "The bar is missing; the quote shows a full session."}
{"item": 18, "verdict": "correct", "kind": "matches_filing",
 "source": "EDGAR 0000320193-25-000079", "value": "Revenues 94,036 (USD m), NetIncomeLoss 23,434"}
{"item": 19, "verdict": "unverifiable", "note": "No source carries this OTC fund before 2021."}
```

- `verdict` is `error`, `correct` or `unverifiable`. A verdict other than
  unverifiable must cite `source` (an EDGAR accession or URL, or a quote page) and
  `value`, what was read there. No label is judged from either engine's output, and
  no outside request carries personal data (a generic contact in the EDGAR
  User-Agent).
- `kind`, on bars: an error is `bad_price`, `bad_range` (only the high or low is
  wrong), `scale_error`, `wrong_history`,
  `date_shift`, `phantom_bar`, `missing_bar`, `stale_feed`, `bad_volume`,
  `unreported_split`, `split_misdated`, `split_wrong` or `dividend_wrong`; correct is
  `matches_source`, `no_trading` or `real_move`. On statements: an error is
  `wrong_value`, `scale_error`, `ytd_as_quarter`, `missing_period`, `wrong_period`,
  `duplicate_period` or `stale_filer`; correct is `matches_filing`, `filing_fact` (the
  stored value reproduces a filing that itself breaks an identity or tie: not a data
  error, decision 2) or `no_filing`.
- `first`/`last`, optional, give the span of the condition. It must hold the unit's
  date.
- On statements, `line_items` names the wrong items. Without it, the whole period is
  wrong (a missing period, a year to date stored as a quarter).

**Running a cycle**: [audit/coordinator.md](audit/coordinator.md) is the runbook for
the session that coordinates one (which night, the freeze, the packs, the verifiers,
rulings, import, the gate). Follow it.

**The verifier's briefs** are [audit/verifier-bars.md](audit/verifier-bars.md) and
[audit/verifier-statements.md](audit/verifier-statements.md): how to read each source,
the tolerances, and the rules decided on the DE-05 baseline (2026-11-29). On
statements, four rules decide verdicts the kinds above leave open:
`cash_and_equivalents` is the balance sheet's line, strictly, so cash that adds
restricted cash or deposits is wrong; a null quarter is wrong only where the quarter
can be derived from what was filed; a vendor's composite line matches when it sums to
a line or subtotal the filing presents; and a Q4 built from a restated year less
unrestated nine months is an error. The vendor's cash figure often breaks the first rule
([fundamentals.md](fundamentals.md#the-rules-every-ratio-follows)), so a cycle's report counts its errors with
and without the units whose only fault is cash; the gate still counts them all. Change a brief
only between cycles, and say in the
next cycle's `--note` which rules changed.

A verdict becomes labels: verified, `source` `audit:<cycle>`, with `sample_id`,
`sample_item` and `weight` = 1 / the inclusion probability. On bars an error expects
the codes its kind names (`missing_bar`: DQ301, DQ302, DQ303, DQ304, DQ305; the
table is `BAR_FAULTS` in `fafnir.dq.audit`), and a correct bar is a market fact on
every code. The gate reads a bars fault's codes from its kind as the table stands, not
as stored at import, so a change to the table applies to every cycle alike. DQ304 (a
stale feed) names a missing bar since 2026-12-02: a feed that stops while the
security trades leaves each session after it a missing bar, and verifiers judging one
session named it either way (#267).
On statements any code whose scope names the wrong item or period is right, and the
statements verified right are market facts at their current version. A report on an
older version stays unjudged. `--replace` re-verifies units already judged; their
labels are revoked. `dq export-labels` writes the labels with dorq's `sample` and
`weight` (dorq DE-01).

**The second verification.** A tenth of the cycle, rounded up and drawn by a second
hash, is verified again blind by an independent agent. Its verdicts go to the unit
(`--second`), never to the labels. The gate reports the agreement, the same verdict
on error or not. Below 90%, the cycle is not usable until the units named are
re-verified.

**The gate** (`dq compare --audit`), per cycle. It uses only the cycle's judged
units **in the night's scope**, each weighted by 1 / its inclusion probability.

**The night's scope** (decided 2026-12-02, #267). The gate judges what a nightly
dorq run is built to judge, read from the run's record (`params.since`,
`params.backfill.security_ids`, `params.full`):

- the bars of the night's window, from the run's `since` less the slack (3 days),
  or a condition whose label reaches into it (a stale feed that began before it);
- every bar of each security the run's backfill pass took (minted, or its history
  before the window rewritten, since the previous night: `params.backfill.reasons`);
- everything, when the run was `--full`, and on statements (every statements run
  reads the whole history).

The SQL checks rescan every history each night, so their standing flags put old
bars in the frame that no nightly dorq run reads. Those units stay drawn, verified
and labelled, but outside the verdict: the report counts them (`N judged units
outside it`) and closes with the gate on every unit, for information (`whole` in
`--json`). Finding defects in old history is a separate job with its own measure,
not the nightly engine's. The second verification's agreement is on every unit
either way: it measures the verification, not an engine. Pooling (`--pool`) pools
the scoped units.

- **Precision**, strict (right / judged) and fault (right or another fault), at warn
  and above and at error, for both engines, over what each keyed at the unit: dorq's
  reports as written (statements also before withholding), the SQL flags open when
  dorq ran. A point estimate is Hájek's ratio. Its 95% interval is Wilson's on Kish's
  effective n, (Σw)²/Σw². dorq's precision is also given per code.
- **Recall** on the cycle's confirmed errors (units with a fault label): found when
  a report or flag at warn and above covers the unit within the slack (3 days) with a
  code the fault names (`any`: with any code). dorq's are as written. The SQL
  checks' are detected by dorq's start, open or closed.
- **Faults no engine reads** (`bad_range`: a wrong high or low under a right open,
  close and volume; decided 2026-12-09,
  [#267](https://github.com/rtrimble13/fafnir/issues/267)). The price table's checks
  keep every stored high and low around the bar's open and close, so only another
  source shows such a range wrong, and neither engine reads one. Counted, each adds
  the same miss to both engines' recall, and one drawn at random (a weight near
  1,400) decides a pooled line alone. So the recall line, the paired test and the
  `not enough errors yet` count leave them out; the unit line counts them, and both
  engines' recall on them is printed apart (`unread` in `--json`). Precision judges
  a report on one like any fault (`bad_range` names `bad_price`'s codes).
- **The blind spot: errors among bars no engine reported** (decided 2026-12-11,
  [#267](https://github.com/rtrimble13/fafnir/issues/267)). A unit drawn only from
  the unflagged strata (`none:random`, `none:near`) that is a confirmed error was
  missed by both engines by construction, so it cannot tell them apart. Drawn at
  random it weighs about 1,400, and twelve such errors held the pooled line's n_eff
  near 3 over seven cycles, so more cycles could not narrow it. The recall line, the
  paired test and the `not enough errors yet` count are on the flagged units. The
  unit line counts the blind-spot errors, and the gate prints the blind spot as a
  rate: the weighted share of the judged unflagged units that are errors, with its
  interval, and the bars a night it stands for (`blind` in `--json`; in the pool,
  `estimated_bars_a_night`). It is a measure for recall work, never a comparison. A
  `bad_range` fault among them stays on the unread line.
- **The paired test.** The weighted difference, dorq's recall minus SQL's, with its
  one-sided 95% lower bound by Newcombe's hybrid score method (method 10, on the
  effective n), and the exact one-sided McNemar p on the unweighted discordant units.
  The recall line is met when the lower bound is above 0: dorq finds more at
  one-sided 95%. A tie is not met.
- **Calibration**: the expected calibration error of dorq's `p_error` over the
  reports keyed at judged units that were right or false, ten bins, weighted.
- **Volume as written**, from the cycle's design: dorq's distinct conditions at warn
  and above (statements: less those withheld) against the SQL checks' open flags at
  warn and above, standing; and new against the previous night.

Then one line per measure and the verdict. The verdict is `incomplete` while units
are pending or the second verification is missing. It is `not usable` below 90%
agreement, and `not enough errors yet` under about 100 confirmed errors. Otherwise it
is `met`, or `not met:` with the failing lines. With several `--audit` cycles it says,
per domain, how many consecutive cycles met. The cutover needs two. The gate's
precision lines take the point estimate against the bar; the interval is printed
beside it.

**Pooling the recall line** (`--pool`, DE-06,
[#295](https://github.com/rtrimble13/fafnir/issues/295), since 3.9.0). One night may
not hold about 100 confirmed errors: the bars baseline found 39 in 199 judged units,
most of them thin-ETF missing sessions, and raising one night's targets buys more of
those, not the errors the bar is about. With `--pool` the recall line is judged on
the named cycles' confirmed errors together.

- **Recall only.** Precision, calibration, volume, the second verification and each
  cycle's own verdict stay per cycle, as without it.
- **The estimate.** The cycles' judged units are stacked, each keeping its weight
  (1 / its inclusion probability in its own night's frame), so the pooled recall is
  the recall over the union of the nights' frames: Hájek's ratio, Wilson on Kish's
  n_eff over the pooled weights, Newcombe's paired bound on that n_eff, and the exact
  McNemar test on the pooled discordant units. `not enough errors yet` is judged on
  the pooled count. The blind spot is pooled the same way and printed apart.
- **Who may pool.** One domain and one dorq version; anything else is refused, naming
  the cycles. It warns, without refusing, when the nights were run by different
  fafnir releases, or by one not recorded: the SQL checks may have changed between
  them (#285 changed `stale` and `gap` in 3.7.0). Each shadow run records the fafnir
  that ran it since 3.9.0 (`params.fafnir_version`), and a cycle copies it into its
  design (`night_fafnir_version`); a cycle drawn from an earlier night has none.
- **Usable cycles only.** A pooled cycle with units pending, or its second
  verification missing or below 90%, makes the pooled verdict `incomplete` or `not
  usable`, naming the cycle.
- **The window cannot be chosen.** The window is the cycles named, by night. It may
  not skip a stored cycle of the domain between its first and last night, except one
  on a night it pools (a cycle drawn again), so a bad cycle cannot be left out.
- **The cutover rule is unchanged: two consecutive cycles met.** With `--pool`, a
  cycle's verdict (`verdict with the pooled recall line`, `pooled_verdict` in
  `--json`) takes its recall line and error count from the pool of itself and the
  cycles before it in the window, and the consecutive count reads those verdicts.
  `--json` adds a `pooled` object: the cycles, the pooled error count and n_eff,
  both engines' recall, the paired test, the line, the warnings and the verdict.

The bars baseline (`2026-11-25-bars`, dorq 0.14.0) pools only with another 0.14.0
bars cycle: an earlier night's, if its shadow file is still on disk.

Not measured: a statements cohort row (DQ951) is verified as a load, not on a filing,
and is left out; a report on an older version of a period is unjudged; and an error
on a line item outside a unit's list, which no engine named, is not looked for.

### Known false positives in dorq ≤ 0.8.1

Two kinds of report are false positives until dorq's next release fixes them.
Count them against dorq, but do not repair anything for them:
- **A cash dividend on file** is ignored by the price model. The ex-date's drop
  is reported as DQ203 (`dorq_unreported_split`) or DQ201 (`dorq_bad_print`):
  about 140 a year, mostly December fund distributions. The tell is a dividend
  on file at that date with `prev_close − dividend ≈ close`.
- **A split on file whose ratio matches the move** is reported anyway when share
  volume does not shift with it, as DQ202 (`dorq_scale_shift`): about 100 a year.
  The tell is `detail.hypotheses.explained_split`.

The cutover waits for the release that fixes both, and its 20 shadow sessions
start after it. The fafnir-dba skill's playbooks say how to work each one.

### Pruning the shadow directory

Nothing removes a shadow night: one file a night for bars, one under `statements/`,
and on the host the statements nights up to 2026-11-25 are about 660 MB each (#331).
They are the audit's evidence, so they are not simply deleted. `dq shadow-prune`
says which nights nothing needs and, only with `--delete`, removes them:

```bash
fafnir dq shadow-prune                                      # the plan; deletes nothing
fafnir dq shadow-prune --domain statements --before 2026-11-27
fafnir dq shadow-prune --domain statements --before 2026-11-27 --delete
fafnir dq shadow-prune --json
```

Per domain it keeps:

- **every audit cycle's night** (`ops.dq_audit_cycle`, withdrawn cycles too), matched
  by the file the cycle names or else by its night, so a cycle can be compared,
  pooled and sampled again;
- **the night before each of those**, because `dq compare` counts a night's new
  flags against the newest file dated before it;
- **the newest nights**, 14 by default (`--keep-recent`): the morning report and
  `dq compare` read the newest, and the next cycle will draw a recent one;
- every **`--keep`** night (one compared by hand, say), and with **`--before`**
  every night on or after that date.

Only files named `<YYYY-MM-DD>.jsonl` are nights. `labels.jsonl`, a `.tmp` a run
left and a `.gz` are listed as `not a night` and never deleted. The plan names a
cycle whose night is no longer on disk. The indicators' directory is not covered.

A deleted night cannot be compared or sampled again, so read the plan first, and run
it as the user that owns the files. When shadow ends for a domain, run it with
`--keep-recent 0`, check the kept list, delete, and record the kept nights in
`doc/plans/dorq-efficacy.md` (#331's closeout). Until then, removing the old large
statements nights no cycle used is optional: since 2026-12-11 the directory is on
the data volume.

## Labels

```bash
fafnir dq export-labels --out labels.jsonl --restore before.csv \
    --restore-actions actions-before.csv
fafnir dq export-labels --out - | fafnir dq compare --labels -
```

Write them anywhere but the shadow directory. `dq compare` takes the last
`*.jsonl` there as the newest night, and `labels.jsonl` sorts after the dated
files. `dq compare --labels-from-db` needs no file at all.

These are the warehouse's own decisions, in dorq's label format (dorq's
doc/labels.md). **A label is derived automatically only where the disposition is
unambiguous** -- a repair, an outlier or dorq flag accepted or resolved. An
accepted `gap` can mean "the session had no trades" (a market fact) or "the vendor
has no bar and never will" (a data error), and acceptance alone cannot say which,
so it is not guessed: a person states it (below).

| From | Label |
|---|---|
| a bar deleted (`prices delete`) | `data_error`, any code (`bar_deleted`) |
| a history shifted (`prices shift`) | `data_error`, DQ206 (`date_shift`) |
| an era rescaled (`prices rescale`) | `data_error`, DQ202 (`scale_era`) |
| a history moved to another security (`security split-history`) | `data_error`, DQ205 (`history_split`) |
| a split deleted (`actions delete`) | `data_error`, DQ702\|DQ704 (`split_deleted`): the bars do not move by it -- a phantom, or a duplicate of a real one |
| a split re-dated (`actions redate`) | `data_error`, DQ701 on the **original** ex-date (`split_redated`; `redated_to` names the corrected one) |
| a split added (`actions add --split`) | `context_gap`, DQ203 (`split_added`) |
| a dividend deleted (`actions delete`) | `data_error`, DQ705 (`dividend_deleted`) |
| a dividend added (`actions add --dividend`) | `context_gap`, DQ201\|DQ203 (`dividend_added`): a drop the missing dividend explains |
| an `outlier` accepted, or resolved with the bar unchanged and no repair near it | `market_fact` |
| an `outlier` closed by `dq recheck` once its split was loaded | `context_gap`, DQ203 (`split_loaded`) |
| a `dorq_*` flag accepted | `data_error`, its code |
| a `dorq_*` flag resolved with no repair near it | `market_fact`, its code |
| a row of `ops.dq_label` | as stated |

Only an override whose `reason` is `data_error` is a label. CELG-RI's 770 bars were
deleted on 2026-10-14 because a contingent value right does not belong, not because
a bar was wrong: `override set-reason --reason out_of_scope` says so, and they leave
the export. Every edit command takes `--reason data_error|out_of_scope|cleanup`.

The overrides keep each repaired row as it stood (`detail.row`): `--restore` writes
the bars out so dorq sees the evidence the repair removed, and `--restore-actions`
the deleted and re-dated corporate actions, in the shape of the `--actions` file
`dq run` sends. A re-dated split's corrected row is still on file at `redated_to`;
whoever restores the misdated one drops that one. Left out:
- flags the vendor's own correction closed, since nothing kept the bad bar;
- a re-dated dividend, which no check names;
- the actions a history split or a shift `--with-actions` moved with the bars
  (they are that repair's label);
- gaps, stale feeds and dividends nobody stated a label for.

### When a label applies, and how it was judged

Every label carries:

| Field | What |
|---|---|
| `decided_at` | when the decision was made: the override's `created_at`, the flag's acceptance or resolution, or the stated label's `decided_at` |
| `applies_until` | for a repair (anything from `ops.operator_override`; `split_loaded`, whose split the vendor has since put on file), when the data changed -- after it, dorq reads the corrected data. Null for a judgement that changed no data: it always applies |
| `verified` | `true` for a flag closed `--per-flag` and a stated label marked verified; `false` for one closed `--by-rule` (the 23,903 bulk acceptances of 2026-09-10/11, marked by migration 0028) or a stated label that is not; absent when nobody said |

`dq compare` applies a label to a night only when the night's run started before
`applies_until`. `--verified-only` keeps the verified labels, on `export-labels`
and `compare` alike.

### Labels a person states: `ops.dq_label`

```bash
fafnir dq label add --security-id 601133 --first 2026-10-05 --last 2026-10-13 \
    --kind feed_gap --verified -m "trades daily on stockanalysis; FMP has no bar"
fafnir dq label add --cohort --members 3560,5286,19195 --first 2026-10-06 \
    --kind cohort_fact --verified -m "each checked: three real moves"
fafnir dq label list --since 2026-10-01
fafnir dq label revoke 17 -m "it was the vendor after all"
fafnir dq label import hand-20261015.jsonl --verified --dry-run
fafnir dq accept 893223 --per-flag --label data_error --kind feed_gap -m "..."
```

| Kind | Class | Codes |
|---|---|---|
| `feed_gap` | data_error | expect DQ304 (DQ301 for a run of missing sessions) |
| `odd_lots_only` | market_fact | DQ304 |
| `distribution` | market_fact | DQ705 and DQ2: two labels |
| `dividend_units` | data_error | expect DQ705 |
| `wrong_instrument` | data_error | expect DQ202\|DQ205 |
| `bad_print` | data_error | expect DQ201 |
| `cohort_fact` | market_fact | DQ601, on `*` with `members` |
| `unit_error` | data_error | expect DQ912 (statements) |
| `sign_error` | data_error | expect DQ913 (statements) |
| `misdated_filing` | data_error | expect DQ931 (statements) |
| `structural_gap` | market_fact | DQ903 (statements): an identity's gap that is the company's structure |
| `fiscal_year_change` | market_fact | DQ941 (statements) |
| `real_zero` | market_fact | DQ915 (statements): the filing has the zero |

A label about statements names its period by `--fiscal-date` (or `--first` and
`--last`, fiscal dates), and `--statement`, `--period-type`, `--version-no` and
`--item` as far as the fault has them. Each one left out covers every value, as in
dorq's label format:

```bash
fafnir dq label add --security-id 752016 --fiscal-date 2024-06-30 \
    --statement income --period-type quarter --item revenue \
    --kind unit_error --verified -m "10-Q p.4: 412.3M; SF1 had 412,300M"
```

A statement kind takes them, and a bars kind refuses them. `dq label list` adds a
`SCOPE` column when a label has one, and `dq label import` reads the four fields.
`dq accept|resolve --label` on a statement flag states its label on the flag's
statement, period, version and item.

Another kind is free text and needs `--class`. `dq accept|resolve --label CLASS
[--kind K] [--expect X] [--codes X]` states one per closed flag, on its security and
date (a corporate-action flag's ex-date, such as `dividend_no_drop`'s), in the same
transaction as the closure; a dorq flag's own code is the default.
`dq reopen` revokes it. `import` reads dorq's JSONL; its dry run counts by class and
kind, and a series that is not a security refuses the file. In the export a stated
label wins over a derived one on the same security, overlapping dates and class. An
agent may add, revoke or import after showing the dry run and getting a yes, as for
`dq accept`.

What makes a good label: checked on the bars or an outside source, and the note
says which; one decision, never a bulk class; a repair's label expires at the
repair; a scope removal is not an error.

### Statements

The warehouse never edits a statement value, so its statement labels come from what
does change one, and from how a statement flag was closed (DR-0913):

| From | Label |
|---|---|
| SF1 corrected a value by a power of ten | `data_error`, DQ912 (`corrected_unit`) |
| by a sign | `data_error`, DQ913 (`corrected_sign`) |
| from a zero | `data_error`, DQ915 (`corrected_zero`) |
| beyond tolerance otherwise | `data_error`, any of DQ902, DQ903, DQ904, DQ911 to DQ916, DQ921, DQ922, DQ932 (`corrected_value`) |
| SF1 corrected a filing date | `data_error`, DQ931 (`corrected_filing_date`) |
| a statement flag accepted, SQL or `dorq_*` | `market_fact` on its successor's code (`<check>_accepted`): the filing shows it |
| an accepted `fundamentals_ytd_suspect` or `dorq_cumulative_quarters` | `data_error`, DQ916 (`<check>_accepted`): quarters stored year to date are SF1's error, so accepting one keeps the error on record and does not make it a filing fact (`ACCEPTED_AS_VENDOR_ERROR`) |
| a statement flag resolved after SF1 corrected its period | `data_error` on its code: added to the correction's label, or `<check>_vendor_fixed` where the correction moved nothing beyond tolerance |
| a row of `ops.dq_label` with a statement scope | as stated |

- **What a correction is.** SF1 corrects a first-reported row, and the loader
  supersedes it and loads the corrected one, with the same version
  (`fundamentals_vendor_correction`). Per version, the row as first loaded is
  compared with the row now current. A move beyond the SQL checks' tolerance
  (0.5% of the larger value, and 1M of the currency) is a label. So is a move by a
  power of ten, a sign or from a zero, at any size. Each kind of move is one label:
  on its item when it moved alone, and on the row when several items moved alike (a
  row stored in thousands). A cent's correction is no label.
- **The scope.** Every statement label names its statement, period type, version
  and item where it has one, with `first` and `last` its fiscal dates (dorq's
  doc/labels.md, *Labels about statements*). An SQL flag's label takes its
  successor's code (the table in [The statements shadow
  period](#the-statements-shadow-period)) and the period, fiscal year or span its
  key names.
- **When it applies.** A correction's label applies until the correction loaded:
  from then on dorq reads the corrected row. An acceptance always applies.
  `verified` follows the closure (`--per-flag` or `--by-rule`), and a correction is
  not marked: nobody checked it, though the vendor stated it. `--verified-only` and
  `dq compare`'s time scoping read them as they read bar labels.
- **Rows as they stood.** `--restore-statements FILE` writes the superseded rows the
  labels describe, in the shape of the statements export (its columns, `close`
  included, in its order). Each replaces the current row of its version. dorq 0.13's
  `--restore` restores bars only; a statements restore is dorq's DR-0911.
- **Kept apart from bars.** A label is about statements when it names a statement
  scope or a DQ9xx code. It judges statement reports only (`dq compare
  --statements`), and a stated statements label never replaces a derived bars label
  on the same dates.

```bash
fafnir dq export-labels --out labels.jsonl --restore-statements statements-before.csv
dorq-eval --labels labels.jsonl --results night.jsonl   # a statements night, as jsonl
```

## Calibrate

dorq fits its priors to the labels, and from 0.29.0 (DE-32) each class of series'
volatility and jumps, and each profile's priors, where they do better on the series
it holds out. It scores the moves it fits on exactly as `dorq check` would (dorq's
doc/calibration.md), so it needs the context `dq run` gives `dorq check`: the venue
calendar, the corporate actions, the security metadata and the market. Without
`--actions`, the splits on file cannot explain the jumps they cause, and the price
model would be fitted on different evidence from what production judges with.
`fafnir dq export-calibration` writes all of it with `dq run`'s own code, and prints
the `dorq calibrate` command that reads it. It writes nothing to the warehouse:

```bash
fafnir dq export-calibration --out-dir /var/lib/fafnir/dorq-fit
# then the command it prints:
#   /opt/dorq/bin/dorq calibrate .../bars.csv --labels ... --holdout 0.3 \
#       --out /var/lib/fafnir/dorq-fit/dorq-calibration.toml
# and, once its held-out figures are better, not worse:
sudo install -m 644 /var/lib/fafnir/dorq-fit/dorq-calibration.toml /etc/fafnir/
# in /etc/fafnir/dorq.toml:
#   include = ["/opt/dorq/share/dorq/priors/fafnir.toml", "dorq-calibration.toml"]
```

**The bars** are the whole history of every security with a label the fit reads, and
of every other only the nightly's window (`[dq] dorq_lookback_sessions`). `dorq
calibrate` holds every bar it is given in memory, where `dorq check` streams them,
and the whole of `core.daily_price` does not fit the host. An unlabelled security
teaches the priors nothing; it teaches its class's volatility, and the window is what
the nightly judges by.

**The labels** are those on one security's bars that are marked `verified: true`. dorq
0.16.0 and later leave the others out of a fit (`[calibration] unverified`,
`"exclude"` by default; dorq's DE-02), and that means a label with no `verified` as
well as one marked `false`: a flag closed `--by-rule` is a rule's decision, not a
check (DE-15), and a repair's own label says nothing either way. So a repair teaches
the fit once it is also stated and verified, as the audit does (`fafnir dq label add
--verified`). The command says how many labels it left out. A left-out label's repair
is not put back (`--restore`): it would be a fault that no label says is one.

Do not pass `--clean-unlabelled`. It counts every scored move that no label
matches as a market fact, and dorq's doc keeps it for data where every fault is
labelled, as with dorq-synth. The warehouse's labels are not that complete.

The `--holdout` figures are the ones to quote in the go/no-go. The fit changes
`detail.dorq.config_hash`, so every flag records which calibration wrote it.

## Working dorq flags

The `dorq_*` entries in the fafnir-dba skill's `dq-playbooks.md` say how to read a
flag's evidence and which repair each code maps to. `sweep-policy.md` places them
in tiers. Three are never auto-resolved:
- `dorq_scale_shift`;
- `dorq_split_without_jump`;
- `dorq_split_double_applied`.

`fafnir dq recheck` re-runs dorq over the full history of the securities with open
dorq flags, and closes each one dorq no longer emits. It skips the never-resolve
three and the cross-sectional `dorq_cohort_gap` and `dorq_cohort_move`. When the
binary has changed since a flag was written, the resolution note says so. A flag on
a statement table is re-run on the statements ([Recheck](#recheck)).

## Statements

dorq 0.13 reads financial statements as a third kind of input, beside bars. Its
DQ9xx checks judge identities, values over time, share counts, the knowledge
timeline, coverage and freshness (dorq's `doc/statements.md`). fafnir runs it on
`core.income_statement`, `core.balance_sheet` and `core.cash_flow_statement` in a
run of its own, after the bars. **The bars run is the same with it or without it:**
the same export, window, history pass, shadow file and run record.

It succeeds thirteen of the fourteen SQL fundamentals checks (the dorq fundamentals
plan, §3). Until the statements' own shadow period has met its cutover criteria (the
plan's §6; DR-0914), its rows go to a shadow directory of their own, and the SQL
checks keep the queue.

### Configure

```toml
[dq]
engine = "both"
dorq_statements = true            # off by default
dorq_statements_config = "/etc/fafnir/dorq-statements.toml"
dorq_statements_shadow = true     # <dorq_shadow_dir>/statements/, not the queue
dorq_statements_info = false      # the nightly at warn and above (DE-15)
```

```toml
# /etc/fafnir/dorq-statements.toml
include = ["/opt/dorq/share/dorq/priors/fafnir-statements.toml"]
```

`fafnir-statements.toml` ships with dorq. It holds SF1's identities, the SQL checks'
tolerances (an identity within 0.5% or 1M, the change in cash within 2%, or 10% from
2018), the items that are never negative or never absent, and `[fafnir] table_name`.
With `dorq_statements_config` empty, dorq runs `--isolated`, on its defaults: no
identities, so DQ903 judges none.

### What a run does

```bash
fafnir dq run --engine both               # SQL, dorq on the bars, then the statements
fafnir dq run --statements-only           # dorq on the statements alone
fafnir dq run --statements-only --rerun   # judge the night again, after a repair
fafnir dq run --statements-only --rerun --statements-info   # with info, on demand
fafnir dq run --no-statements             # this run without them
```

1. **Export.** One `COPY` streams every current version (`superseded_at IS NULL`) of
   the three tables into dorq's stdin. It is ordered by security, statement, period
   type, fiscal date and version. Each row carries every line item, empty for another
   statement's, so the three tables share one header. Each row also carries `close`,
   the raw close on or before its `known_from`, for the share-terms checks (DQ921).
   That close is looked up once per security and `known_from`, since the three
   statements of a version share one. It reaches back 92 days at most: a security
   that has not traded for a quarter has no price to sharpen DQ921 with, and the
   reach keeps each lookup to one or two of `core.daily_price`'s yearly partitions,
   not every one before the date. Beside the stream go three files:
   - `ref.statement_line_item` (`--items`), as it is;
   - the splits SF1's share counts were stored by (`--actions`; DE-15). The SF1
     loader stores each version's counts divided by Sharadar's splits after its
     `known_from`, from the ledger's current ACTIONS file (ADR 0018 §4), and dorq
     puts the counts back into one share terms with the splits it is sent. So it
     is sent those: the current ACTIONS file's splits for each Sharadar link's key
     (open or closed), one per ex-date, none after the run's as-of date. They undo
     the loader's division exactly, so a step dorq finds (DQ921, DQ922) is SF1's
     own. `core.corporate_action` is not that list: its spin-offs are split rows
     carrying a price factor (spin-as-split, #283), and SF1 was adjusted by none of
     its FMP or operator rows. With no current ACTIONS file on disk, the run sends
     the ACTIONS rows `core.corporate_action` holds (`source = 'sharadar'`), its
     nearest record of them. Before DE-15 it sent `core.corporate_action` whole,
     as the bars run does;
   - the security master (`--meta`):

     | Field | From |
     |---|---|
     | `currency` | `core.security.currency`: DQ944 compares the reporting currency with it |
     | `first_trade_date`, `last_trade_date` | the first and last bar in `core.daily_price` |
     | `active`, `delisted_date` | `is_actively_trading`, `delisted_date` |
     | `sector`, `industry` | `core.v_security_classification`, as readers see it; dorq's profiles can match on `sector` |
     | `statements_expected` | the open Sharadar link names a fundamentals master row with a `first_quarter`, the rule `fundamentals_coverage` uses |
2. **Window.** The whole history, every night, as of the market's latest session
   (`--as-of`). DQ942 judges staleness against that date. There is no `--since`: the
   night's file is dorq's standing view of the statements, as the SQL checks' open
   flags are theirs. **A night is judged once**, as for bars. A second run for a
   session a statements run already judged says which run judged it and does
   nothing; `--rerun` judges it again and replaces its file.
3. **Run.** `dorq check --kind statements --format fafnir --exit-zero`, at warn and
   above (DE-15). With `--show-info` a night held about 283k info reports, 87k of
   them DQ919's (a change that is probably real), that nothing at warn and above
   reads: the standing count, new flags per night, precision and recall, the
   sample and the audit all count warn and above. `[dq] dorq_statements_info =
   true`, or `dq run --statements-info` for one run, adds them, for the overlap
   with the SQL checks' info flags (a gap, a currency, a coverage hole), which the
   compare otherwise counts only at warn and above. `dq recheck`'s re-run always
   reports info, so a flag whose condition dorq still reports at info is not closed.
4. **Write.** The rows stream from dorq's output file, one at a time, to where
   they go. The night is never held in memory (see [Memory](#memory-on-the-host)).
   In shadow mode the rows go to `<dorq_shadow_dir>/statements/<as-of>.jsonl`.
   That is a directory of its own, because `dq compare` takes the last `*.jsonl` in
   the shadow directory's top level as the newest night of bars. Otherwise the bars'
   ingest writes them, with the same open and accepted guards. Each row's
   `table_name` is its statement's table.

   **An accepted SQL flag carries to its successor.** The guards know only dorq's
   own `check_name` and `record_key`, so a condition the queue accepted under one
   of the thirteen SQL checks' names would be written again under dorq's. About
   164k such flags were accepted by rule (SF1 as published: the ties, the
   identity, the TTM and negative checks, the pre-SF1 gaps). On the 2026-11-11
   night 175,748 reports were on them. So before the guards, the ingest withholds
   a report that a flag of a check it succeeds, accepted at any time, covers. The
   rule is the overlap's (the table under [the statements shadow
   period](#the-statements-shadow-period)), with one more condition for the two
   checks whose flag names several items of its period, `fundamentals_suspicious_zero`
   and `fundamentals_negative_impossible`: it covers a report on one of those items,
   or any report when it names none. A report on another item, or on the whole row,
   is written. A carry withholds a write, so it is held to the SQL check's own
   condition where the overlap's rule is looser: a flag keyed on a `version_no`
   carries only that version (a restated version that still fails is a new
   condition; a dorq 0.18.0 report that folds several versions is carried only
   when the flag's is its only one), a `balance_sheet_identity` or `cash_flow_tie`
   flag only a report on its identity alone (one on several identities a wrong
   field breaks is written: the acceptance is no verdict on the others), a
   `fundamentals_stale` flag only a report on its
   `latest_fiscal_date` (a later filing is a new occurrence), and a
   `fundamentals_ttm_incomplete` flag only an income statement report. A shadow
   night withholds nothing: its file is dorq's whole view, and
   `dq compare --statements` counts what the queue would take. A finding on no one statement goes under
   `core.income_statement`, as the SQL checks file theirs: DQ943 (statements missing),
   DQ951's cohorts, and DQ952 (many series missing one quarter, from dorq 0.25.0), whose
   condition is its quarter whatever its members. A date can hold two DQ951 cohorts: the series revised that
   day, and those carrying one finding in rows loaded that day. dorq keys both on the
   date, so fafnir's condition key adds which it is (`cohort`: `revisions` or
   `findings`).

   **A condition the queue holds under an earlier dorq's key is not written
   again.** dorq 0.18.0 re-keyed four checks
   ([below](#one-condition-one-report-dorq-0180)), and the guards match keys
   exactly. So the ingest also withholds a report whose own key the queue does not
   hold, but every one of whose conditions an open or accepted flag of those checks
   holds, under the key an earlier dorq gave it. A report with a condition no flag
   holds (a third version, another identity) is written, as it was before the fold.
5. **Record.** `ops.ingestion_run`, `source = 'dorq'`, endpoint `dq-statements-shadow`
   (or `dq-statements` into the queue), with its own watermark. The bars run's
   window, history pass and `dq compare` never read these rows. `params` holds:
   - `kind: statements`, `full: true`, `dorq_version`, `dorq_config_hash`;
   - `show_info`: whether the night reported info;
   - `split_basis` (`sharadar_actions`, with the ACTIONS file's `file_id`, or
     `core.corporate_action`) and `splits`, the splits sent;
   - `reports`;
   - `withheld` (into the queue only): the reports an accepted SQL flag carries,
     not written;
   - `withheld_rekeyed` (into the queue only): the reports the queue holds under
     an earlier dorq's key, not written;
   - `bytes` and `bytes_out`: the statements sent and dorq's output;
   - `dorq_max_rss_mb`: dorq's peak resident memory, as the kernel accounts for
     the child;
   - `fafnir_max_rss_mb`: this process's peak so far.

   A failed run leaves `status = 'failed'` and the watermark where it was.
   A run the kernel killed leaves `status = 'started'` and no `finished_at`. Every
   reader of these rows takes only a `success`, so it is harmless.

`fafnir status` prints a `statements` line under the `dorq` line once the run is on
or has run: on or off, shadow or queue, and the newest run's as-of date, reports and
time.

**Runtime.** The plan's target is the whole statements history in 2 minutes or less
on the host, end to end (F4). On a 4-core test machine, with dorq's 6M-row
benchmark (20,000 securities, twenty years) loaded into the three tables:

| Step | Time |
|---|---|
| The `COPY` alone, 2.3 GB of CSV | 50 s |
| dorq alone, from a file, four threads | 44 s at 1.4 GB |
| `fafnir dq run --statements-only`, end to end | 70 s |

Postgres's sort of the wide rows dominates the `COPY`. dorq checks while the rows
stream in, so the two overlap. The benchmark's line items are drawn independently,
so its identities and cash ties fail on nearly every row. dorq's figure is from a
run on its defaults, and the end-to-end one ignores DQ904. Measure it on the host with
`fafnir dq run --statements-only --rerun`. It prints the time and dorq's peak memory:
`(as of <date>, <seconds> s, dorq peak <MB> MB)`. Or read `finished_at - started_at`
and `params.dorq_max_rss_mb` on the run's row. If it is over 2 minutes, the plan's
fallback is to judge only the securities with a row loaded since the previous run.
It is not built: DQ942 has to judge every trading security each night, because a
filing becomes overdue with time, not with a row.

#### Memory on the host

The first statements night on the host (2026-11-07, run 787) was killed by the
kernel's OOM killer 12 minutes in (#219). The `fafnir-dq` unit peaked at 3.1 GB on
a 3.8 GB host where Postgres holds 2 GB of shared buffers. The run then held
dorq's reports three times over:
- in dorq, which holds its results until every series is in while DQ951 or DQ952 is on (as
  a bars run does for DQ303): about 1.7 KB a report, and with `--show-info` the info
  reports too;
- in dorq's output file, in the unit's private `/tmp`, a tmpfs, so in memory;
- in fafnir, which read that file whole into a list: about 6.5 times its size.

Since #219's fix, only dorq's copy remains:
- the output file is on disk, in [`dorq_work_dir`](#configure);
- the night streams from it to the shadow file or the queue's `COPY`, at a few
  hundred KB whatever the night's size;
- the run row and the CLI line record dorq's own peak, which is the figure to
  watch.

The readers of the shadow file stream it too. `dq compare --statements` read the
night whole until 2026-11-10, when the first night that reached a file (run 809:
505,793 reports, 693 MB) killed the compare itself on the host. It now makes one
pass over the file a report at a time, and over the previous night's for the new
conditions; what it holds is the condition keys as hashed integers, the open SQL
flags a report covers by id, the counters, and the severe reports on the
securities the confirmed errors name. `dq sample` reads the file the same way and
holds one record per distinct condition at warn and above. On a night of 20,000
reports the compare peaks at 0.41 times its file's size in Python memory, where
the whole-file read peaked at 9.2 times it; a test holds it under the file's size.

dorq's figure grows with the reports a night holds. What makes it small is the
reports themselves: a statements history that judges clean.

**Cap the unit,** so a run that outgrows the host is killed inside its own cgroup,
never Postgres. A drop-in, with a limit that leaves Postgres its shared buffers
and the night's load its share:

```bash
sudo systemctl edit fafnir-dq.service
# [Service]
# MemoryMax=1200M
```

`systemctl show fafnir-dq.service -p MemoryPeak -p Result` says what the last night
used, and whether it was killed (`Result=oom-kill`). A night killed at the cap fails
the `dq run`, not the load. It leaves the statements' watermark where it was, so
the next night judges again. Turn `[dq] dorq_statements` off until dorq's peak
fits.

### The statements shadow period

```bash
fafnir dq compare --statements                    # the newest statements night
fafnir dq compare --statements --labels-from-db   # with precision
fafnir dq compare --statements /var/lib/fafnir/dorq-shadow/statements/2026-11-0{2,3}.jsonl
fafnir dq compare --statements --json
```

- **Overlap.** These are the SQL flags open when the night's run started, for each
  of the thirteen checks dorq succeeds. For each, the comparison counts how many a
  successor report also covers. A report covers a flag when it is on the same
  security and of a successor code, and agrees with whatever the flag's key names,
  as below:

  | SQL check | dorq | Agrees on |
  |---|---|---|
  | `fundamentals_version_chain` | DQ901 | statement, period |
  | `fundamentals_negative_impossible` | DQ902 | statement, period |
  | `balance_sheet_identity` | DQ903 | the balance sheet, period, identity `balance_sheet` |
  | `cash_flow_tie` | DQ903 | the cash flow, period, identity `cash_flow` |
  | `cash_balance_tie` | DQ904 | period, tie `cash` |
  | `fundamentals_suspicious_zero` | DQ915 | statement, period |
  | `fundamentals_ytd_suspect` | DQ916 | statement, fiscal year |
  | `fundamentals_implausible_filing_lag` | DQ931 | period |
  | `fundamentals_gap` | DQ941 | a fiscal date in the gap's span |
  | `fundamentals_ttm_incomplete` | DQ941 | that fiscal year or the one before |
  | `fundamentals_stale` | DQ942 | the security |
  | `fundamentals_coverage` | DQ943 | the security |
  | `fundamentals_currency_mismatch` | DQ944 | the reporting currency |

  A period is the period type and fiscal date. A dorq 0.18.0 report on several
  identities covers a flag of any of them. Per dorq code: its reports, those at
  warn and above, those an open SQL flag covers, and those no SQL check made. Then
  the reports on an SQL flag accepted before the run, and how many of them the
  queue's ingest would withhold (an itemized flag carries only its items; see
  **Write** under [What a run does](#what-a-run-does-1)).
- **Standing.** dorq's conditions at warn and above against the SQL checks' open
  flags at warn and above. The bar is 30% or less.
- **New per night.** The conditions in this night's file absent from the previous
  statements night's, against the SQL flags of the thirteen written between the two
  runs' starts. The bar is 70% fewer. A condition is absent when none of its atoms
  is in the previous night's, so a night on dorq 0.18.0 compares like with like
  with one on an earlier release ([below](#one-condition-one-report-dorq-0180)).
- **As written to the queue.** Standing and new per night again, on the conditions
  the ingest would write: less those an SQL flag accepted before the run carries.
  The file's figures count conditions the queue has judged already, under the SQL
  check's name. The queue's figures are what the cutover would put in front of a
  person. Both are printed, and in `--json` the queue's are `standing.written`
  and `new_per_night.written`. A night whose conditions are open in the queue
  under dorq's own names (none while the run is in shadow) would be smaller again,
  by the open guard.
- **Precision.** With labels, it is reported at warn and above, at error, and per
  code. Matching is dorq-eval's for a statements label: the same security, the
  statement, period type, version and item agreeing where both name one, and the
  fiscal dates overlapping within the slack (`--slack`, three days). Only labels about
  statements judge statement reports, and they judge no bars report. A label is
  about statements when it names a statement scope or a DQ9xx code.
  `--labels-from-db` reads the warehouse's own (DR-0913).
- **Recall, both engines'.** With labels, the confirmed errors are the `data_error`
  statements labels on one security that apply at the night: the EDGAR sample's
  confirmations of dorq's reports, and the corrections and closures of the SQL
  checks' flags. They pool both engines' confirmations, so neither one's recall is
  1 by construction. On each, the comparison asks:
  - **dorq:** is a report at warn and above on it, matched as precision matches?
  - **The SQL checks:** is a flag of the thirteen at warn and above on it, open or
    closed, detected by the night's start? A flag is placed as `dq export-labels`
    places it: its successor's code, and the period, fiscal year or span its key
    names.

  `found` needs a code the label expects (an SQL flag's is its successor's); `any`
  takes any code. The bar is dorq's recall at least the SQL checks'. A table by the
  label's kind shows where the confirmations came from. A correction's label stops
  applying once the correction loaded, so read recall on an early statements night
  against the labels since: its confirmed errors are the conditions it read.

### The statements cutover

dorq's statement checks take over from the thirteen SQL checks only on evidence, as
ADR 0013 requires for bars (DR-0914, fafnir#221). SF1's nightly delta is about 1,100
rows, too few to judge by, so the judgement is made on a full-history run: every
statements night is one. The operator's steps:

1. **Shadow 20 nights** with `[dq] dorq_statements = true`. A dorq release restarts
   the count only if it changes a statement check's output.
2. **Draw the sample** from one night, and verify each row on EDGAR:

   ```bash
   fafnir dq sample --out sample.csv                 # the newest statements night
   fafnir dq sample <dorq_shadow_dir>/statements/2026-11-20.jsonl --seed 7 --out s.csv
   ```

   The sample is the night's distinct conditions at warn and above, one security
   each: at least `--per-code` of every code (10, or all a code has), then the rest
   of `--size` (200) in an order the seed fixes. The same night and seed give the
   same sample, and a larger `--size` keeps a smaller one's rows. A DQ951 cohort row
   is left out: a cohort is verified as a load, not on a filing. Each row has the
   report's scope and message, the company's 10-K and 10-Q list on EDGAR (from
   `core.security.cik`), and two commands: `confirm` states the report right (a
   `data_error` expecting its code) and `refute` states it wrong (a `market_fact`
   on its code). Both carry `--verified`; finish the note with what the filing
   shows, and add `--yes`.
3. **Judge** against dorq plan §6 and post the aggregates on fafnir#221:
   - `dq compare --statements --labels-from-db --verified-only`: precision on the
     sample, the standing count, new flags per night;
   - `dq compare --statements --labels-from-db` on the first shadow night: precision
     on every correction label, and both engines' recall on the confirmed errors;
   - dorq-eval on the exported labels: the calibration error;
   - `fafnir status`: the night's run time.
4. **Go:** set `[dq] dorq_statements_shadow = false`.
5. **The cutover release** retires the thirteen from `FUNDAMENTALS_CHECKS`, keeping
   `run_all`'s keys at 0 for a release, and closes their open flags by `dq recheck`:
   every one of the thirteen has a recheck rule (`fundamentals_coverage` its own, the
   rest their check's query), so a flag closes only when its condition is gone.

### Recheck

`fafnir dq recheck` re-runs each open `dorq_*` flag by the run that wrote it. A flag
on a statement table is re-run on the whole statements history of its securities,
as of the market's latest session; any other flag is re-run on the bars. A bars
re-run never closes a statement flag, and a statements re-run never closes a bars
flag. A statements re-run sends the metadata of those securities alone, so it does
not take every other security for one with no statements (DQ943). It skips
`dorq_statement_key` (DQ901), which is never auto-resolved: as with
`fundamentals_version_chain`, the repair is made on the host. It also skips
`dorq_revision_cohort` (DQ951) and `dorq_period_gap_cohort` (DQ952), cohorts that a
subset of securities cannot reproduce.

A flag an earlier dorq wrote for one of the checks dorq 0.18.0 re-keyed is judged
by its conditions, not its key alone ([below](#one-condition-one-report-dorq-0180)).
When the re-run reports its condition under another key, the flag is not stale. It
stays open while the queue has no flag under the new key: the statements ingest
withholds the report, the queue holding its condition already. Once the new key's
flag is open, `dq recheck` closes the earlier one as re-keyed: it prints
`re-keyed by a dorq release`, and the note says the re-run still reports the
condition, under another record_key, and names the release.

### One condition, one report (dorq 0.18.0)

dorq 0.18.0 reports one condition once (dorq's DE-12; fafnir DE-16). Four
statement checks' record keys change with it:

| Check | Folds | Key |
|---|---|---|
| `dorq_impossible_value` (DQ902) | a period's versions that carry the same value | the first version's |
| `dorq_identity_break` (DQ903) | the identities one wrong field breaks (`detail.identities`), and a period's versions that carry the same gap | `item`, the field, and no `identity`, where it folds identities; the first version's |
| `dorq_share_count_mismatch` (DQ922) | a period's basic and diluted counts (`detail.items`) | no `item` |
| `dorq_restatement_implausible` (DQ932) | a series' restatements of one day, wrong the same way (`detail.restated`) | adds `known_from`, the day |

A report that folds versions lists them in `detail.version_nos`. dorq's
`doc/output.md`, "Record keys in 0.18.0", maps every earlier key to its report.

fafnir judges these checks' conditions by **atoms**
(`fafnir.dq.dorq.condition_atoms`): each condition a report stands for, keyed as
dorq before 0.18.0 keyed one. A report folding several has one atom for each
version, identity or restated period it names; DQ903's and DQ922's atoms carry no
`item`, and DQ932's no `known_from`. Any other check's report is one atom, its own
condition key. So an earlier key and the report that now holds it reduce to the
same atoms, and:

- **`dq compare --statements` and the audit** count a condition new against the
  previous night only when none of its atoms was there. A night on 0.18.0 after one
  on 0.17.0 compares like with like, as two nights on one release do. On dorq's
  synthetic statements universes, the first night on 0.18.0 is 20 to 145
  conditions new and 35 to 278 closed by exact keys, and none either way by atoms.
- **An accepted SQL flag** carries a folded report only where it covers all of it:
  every identity, and its only version.
- **The ingest** withholds a report the queue holds under its earlier keys.
- **`dq recheck`** keeps an earlier flag open while its condition is reported under
  a key the queue does not have, and closes it as re-keyed once it does.

fafnir reads both releases' keys, so `DORQ_MIN_VERSION` stays where it is, and the
host moves to 0.18.0 when the efficacy plan's next cycle installs it.

## Indicators

From fafnir 3.30.0 dorq also judges the economic indicators
([ADR 0035](adr/0035-indicator-loading-dq-and-operations.md) §4; EI-5, #340), **in
shadow only**. The gate on indicator data is the SQL checks' (`indicator_*`,
[operations](operations.md#indicator-data-quality)); dorq's findings are written to
a file the nightly report sets beside them, and they gate nothing, raise no flag
and are never queued. dorq itself is unchanged: fafnir sends it point series and a
profile.

### What it judges

The **latest vintage** of every observation of each fetched series (not a derived
one) active on the run's date and holding a value, as point series (`kind =
"point"`): a withdrawn value is left out, so it reads as the gap it is. dorq has no
notion of a vintage, so the revision chain (`indicator_vintage_chain`,
`indicator_revision_outlier`) is the SQL checks' alone. The checks are the four ADR
0035 names, and no others:

| dorq | Flag name in the shadow file | What |
|---|---|---|
| DQ108 | `dorq_out_of_bounds` | a value outside the registry's `bound_low`..`bound_high` |
| DQ201 | `dorq_bad_print` | a print that does not fit the series, on the log or the difference scale |
| DQ202 | `dorq_scale_shift` | the series at a different scale from a date |
| DQ305 | `dorq_frequency_gap` | a missing period, monthly and quarterly series only |

### The profile

The committed base is `etc/dorq/indicators/dorq.toml`, reviewed in a pull request
like any code. It selects the four checks, maps the columns, names the table, and
holds two profiles:

- `difference`: the series judged on the difference scale (rates, spreads,
  diffusion and activity indexes that cross or sit near zero). Every other series
  is dorq's `auto`: log where every value is positive.
- `labels`: `USREC` and `USRECM`, 0/1 recession labels, left out of DQ201 and DQ202
  (a turn is a jump by construction). They are ignored as `DQ201` and `DQ202`, not
  `DQ2`: dorq applies the most specific of `select` and `ignore`, and `DQ2` would
  lose to the `DQ201` the base selects.

Each run writes the rest beside its input: one profile per series with its
frequency (`coverage.frequency`) and its bounds (`integrity.bounds`) **read from
the registry when the run is made**, so the bounds have one home, and a weekly or
daily series ignores DQ305. The run's config includes the base by its absolute
path. `[dq] dorq_indicators_config` names another base (empty: the committed one,
found from the checkout fafnir runs from). `dorq config show --config
etc/dorq/indicators/dorq.toml` prints the base as dorq reads it.

### Configure and run

```toml
[dq]
engine = "both"
dorq_indicators = true            # off by default
dorq_indicators_config = ""       # empty: etc/dorq/indicators/dorq.toml
```

```bash
fafnir dq run --engine both               # SQL (with indicator_*), bars, then indicators
fafnir dq run --indicators-only           # dorq on the indicators alone, in shadow
```

The run is the last of `dq run`'s, after the bars and the statements; with the SQL
engine alone it says it was not run. `--indicators-only` takes no
`--statements-only`, `--statements`, `--full`, `--rerun` or `--no-indicators`.
**`--no-shadow` does not apply to it**: the run prints "(always in shadow:
--no-shadow is for the bars)" and writes its file as ever. There is no key that
queues its findings.

How shadow is enforced: `fafnir.dq.dorq_indicators` has no write path to the
warehouse at all. It writes no `ops.data_quality_flag` row, no `ops.ingestion_run`
row and no watermark; `dq run` rolls back the read-only transaction it opened. A
test holds the module to that (`test/fafnir/test_dq_indicators_dorq.py`), and
another runs it against the warehouse tables' counts.

### Output

`<dorq_shadow_dir>/indicators/<as-of>.jsonl`, dorq's `--format fafnir` rows as it
emitted them (`security_id` is the series code), and `<as-of>.meta.json` beside it:
dorq's version and config hash, fafnir's version, the series judged, the rows sent,
the findings by check, and `"shadow": true`. Both are written whole or not at all.
A run with no series to judge writes an empty file and says so in its meta, so the
report can tell "nothing judged" from "not run". The directory is its own, so `dq
compare` (the bars' comparison) never reads it. The date is the US Eastern date of
the run.

`fafnir indicators report` reads the newest file and sets it beside the SQL checks
([nightly report](nightly_report.md)): the findings by check, and dorq's DQ108
findings against the open `indicator_out_of_range` flags on the latest vintages of
the series it judged (both, dorq only, SQL only).

### What is not known yet

UNVERIFIED: how dorq's DQ201, DQ202 and DQ305 behave on the real indicators. Its
priors are a price model's; the shadow period exists to measure that, and nothing
here claims a calibration. MEASURED: the committed profile parses and runs on dorq
0.18.0-dev (built from dorq's main) against SYNTHETIC monthly, quarterly and weekly
series, where DQ108 reports a value past a bound and DQ305 a missing month and no
missing week (`test_the_profile_runs_on_the_real_dorq`, with `FAFNIR_TEST_DORQ`
naming the binary). CI has no dorq binary, so that test is skipped there.
