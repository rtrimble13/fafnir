# Ingestion

How data reaches the warehouse, and the guarantees that make it research-grade.
**Sharadar has been the primary vendor since the cutover of 2026-10-22**
([ADR 0015](adr/0015-multi-vendor-provenance-and-precedence.md),
[ADR 0016](adr/0016-sharadar-identity-and-survivorship-floor.md)): its files feed the
universe, the nightly prices and actions, and the fundamentals. FMP, which built the
warehouse, is the secondary vendor. It feeds only what Sharadar does not, the funds and
the securities with no Sharadar link, and its loaders are described under
[Legacy / secondary vendor: FMP](#legacy--secondary-vendor-fmp).

## Principles

- **Land raw, then transform.** Every FMP response is persisted to `landing.fmp_raw`
  (payload + hash) before transformation. Every Sharadar file stays on disk under
  `[sharadar] bulk_dir`, recorded by hash in `landing.sharadar_file`, until the prune
  retires a file nothing reads any more. So the original is recoverable.
- **Validate at the boundary.** Each row is typed and sanity-checked (cross-field,
  ranges, nulls). Failures are **quarantined** into `ops.data_quality_flag`, never
  silently dropped.
- **A bar dated on a day the venue was shut is not this security's bar.** Before
  validation, `daily_price._drop_non_session` sets aside any bar whose date falls
  inside the venue calendar's span and is not an open session there. Set aside, not
  quarantined: a quarantine claims a real session's bar was bad, and there was no
  session. The raw payload still lands in full, and the count appears in the run
  stats as `non_session`. FMP returns weekend and holiday bars for some symbols —
  money-market funds strike a NAV seven days a week, and a ticker shared with
  another instrument can carry that instrument's weekend prints. The calendar is
  the security's own `exchange_code`, falling back to `CALENDAR_FALLBACK_EXCHANGE`
  when the venue has none, and is read once per symbol. Dates *outside* the
  calendar's span are unknown rather than closed — the seed writes open days only —
  so those bars are kept.
- **Idempotent.** Loads upsert on the natural key (`ON CONFLICT ... DO UPDATE`).
  Re-pulling a window converges to the same state. An upsert revises only the rows
  its own vendor supplied; a key another party holds is left exactly as it is (see
  [Who may write a row](#who-may-write-a-row-precedence-adr-0015)).
- **Incremental & resumable.** Per-symbol watermarks (`ops.load_watermark`) bound
  each pull to the new tail, with a configurable overlap (`overlap_days`, default 5)
  to absorb late corrections. A load that dies mid-universe resumes from its
  watermarks, not from scratch.
- **Lineage.** Every load opens an `ops.ingestion_run` row (params, window, counts,
  bytes, status).

## Sharadar: the primary vendor

Sharadar's tables arrive as files: a whole table (`source sharadar-bulk`), or the rows
changed since a date (`source sharadar-delta`). Each stays on disk under
`[sharadar] bulk_dir` and is recorded in `landing.sharadar_file`; no Sharadar row is
copied into a landing table. The loaders read the files straight into `core`. One
command runs the night, `fafnir ingest sharadar`
([its steps](#sharadar-as-primary-prices-and-actions-98)), and
[operations.md](operations.md#fmp-mode-and-sharadar-mode) says where it sits in
`daily_update.sh`.

### Command → table map

| Command | Sharadar request | Target | Natural key |
|---|---|---|---|
| `source sharadar-bulk` | `GET /v1.0/data/<table>?years=full` → 302 → pre-signed `<table>.csv.zip` | the file under `[sharadar] bulk_dir`; `landing.sharadar_file` | sha256 (one row per content) |
| `source sharadar-delta` | `GET /v1.0/data/<table>` for SEP, SFP and SF1, by `lastupdated`, read by date and never by offset | the delta file, `<sha256>.csv`, under `[sharadar] bulk_dir`; `landing.sharadar_file` | sha256 |
| `ingest sharadar-master` | none: reads the ledger's current `tickers` and `actions` files | `core.vendor_security`, `core.vendor_security_event` | `(vendor, vendor_table, vendor_key)`; the event grain |
| `ingest sharadar-universe` | none: reads the vendor master's events | `core.security`, `core.symbol_xref` (renames, delistings, new listings) | security_id |
| `ingest sharadar-prices` | none: reads the current `stocks` and `funds` files (and `actions` for the splits); with `--nightly`, the deltas since the last nightly | `core.daily_price` (`source = 'sharadar'`), raw recovered | (security_id, trade_date) |
| `ingest sharadar-actions` | none: reads the current `actions` file | `core.corporate_action` (`source = 'sharadar'`) | (security_id, action_type, ex_date) |
| `ingest fundamentals` | none: reads the current `fundamentals` (SF1) file with `--backfill`, else its deltas since the last nightly (and `actions` for the splits) | `core.income_statement`, `core.balance_sheet`, `core.cash_flow_statement` | (security_id, period_type, fiscal_date, version_no, loaded_at) |
| `ingest sharadar` | the night: the commands above, in seven steps ([below](#sharadar-as-primary-prices-and-actions-98)) | as its steps | — |
| `source sharadar-prune` | none | deletes files nothing reads any more; marks their `landing.sharadar_file` rows `deleted` | — |
| `source ping`, `source probe-sharadar` | slices of `tickers`, `SEP`, `actions`, `SF1` | nothing (read-only) | — |

### Sharadar as primary: universe maintenance (#93)

At the cutover (#125) Sharadar's events replace the three FMP sweeps that keep the
universe current: `ingest symbol-changes`, `securities` and `delisted`. Those
resolve a feed row by `(source, ticker)`, which would find none of the FMP-minted
securities under `source = 'sharadar'`. `fafnir ingest sharadar-universe` resolves
each event by its permaticker's open link in `core.security_vendor_xref`
([ADR 0016](adr/0016-sharadar-identity-and-survivorship-floor.md) §1):

```bash
fafnir ingest sharadar-master                   # the night's TICKERS + ACTIONS first
fafnir ingest sharadar-universe --dry-run       # what it would do; writes nothing
fafnir ingest sharadar-universe                 # after the cutover only
```

**Which events.** Those dated in a window that opens 30 days before the last real
run (or before today, the first time), because ACTIONS records some events days
late. `--since` sets it. Every step is safe to re-run over the same window.

1. **Renames.** `tickerchangefrom` names the old ticker and `tickerchangeto` the new
   one, both filed under the issuer's current ticker, so a chain resolves step by
   step. A linked security still trading as the old ticker moves to the new one by
   the FMP sweep's own rules: `repository.apply_rename`, the half of
   `apply_symbol_change` after resolution.
   - Every rename is recorded in `core.symbol_change` with `source = 'sharadar'`.
   - A security already on the new ticker is `already`: FMP's sweep got there
     first.
   - One on a third ticker is a `conflict` (`ticker_mismatch`), flagged
     `symbol_change_conflict` like the FMP sweep's, and retried on the next run.
2. **Delistings.** A `delisted` event marks the linked security delisted on that
   date. It is declined when:
   - TICKERS no longer lists the key as delisted (`vendor_lists_it`);
   - a later `listed` event relisted it (`relisted`);
   - its own bars contradict the date: the FMP sweep's
     `delisting_contradicted` guard, flagged `security_delisting_contradicted`;
   - an operator has already decided, or not yet decided, that flag.

   The vendor's reason (`acquisitionby`, `mergerto`, …) is reported beside it;
   `mart.v_security_lifecycle` reads it.
3. **New listings.** A live key first priced in the window with no link is minted:
   `source = 'sharadar'`, active, an open ticker period from its first price, and a
   `minted` feeding link. What it must be:
   - **a category ADR 0016 keeps:** stock, preferred or ADR, or exchange-traded,
     not a NAV fund;
   - **on NYSE, NASDAQ, AMEX, BATS or TXSE.** The Texas Stock Exchange is listed by
     Sharadar, and FMP's screener cannot be asked for it;
   - **not a warrant, right or unit** by ADR 0012's ticker-and-name rule, as the FMP
     load applies it: `[general] exclude_instruments`, with a declared symbol
     (`fafnir track add`) exempt. Skipped as `out_of_scope:warrant` and so on.
     Sharadar's categories carry no warrant or right today; this keeps one out if
     it ever files one as a stock.

   **Link before mint:** a key whose ticker a fafnir security already trades under
   is `held`, never minted, so one issuer cannot become two rows. `fafnir vendor
   link` decides it.
4. **Fed but inactive.** Whatever the window, and without changing a security: a
   row Sharadar feeds that fafnir holds inactive, while TICKERS lists its key live
   and it still trades (a bar with volume within 5 sessions of the vendor's newest
   price date: Sharadar keeps printing zero-volume rows for a halted listing), is
   flagged `security_inactive_but_trading` (warn, `detail.source =
   'sharadar'`). FMP called many renames delistings (NLOK when it became GEN), and
   the cutover fed those rows by permaticker: the stale check skips them and the
   marts leave them out of the active universe. `detail` says what the vendor
   says and what decides it (`next`):
   - `relist`: `fafnir security relist` lists it trading again, on the vendor's
     ticker when that differs ([operations.md](operations.md#a-fed-security-held-inactive));
   - `venue_transfer`: same ticker, another venue (TXSE): `security venue-transfer`;
   - `pending_decision`: a `security_delisting_contradicted` flag waits;
   - `earlier_issuer`: the row also holds bars, and a delisting, from before its
     link starts: a reused ticker on one row, for `security split-history`;
   - `held`: another row with history trades under the vendor's ticker, usually
     the same company FMP minted again after the rename (`held_by`):
     `security merge <held_by> <id> --across-vendors` folds it into the fed row and
     relists that ([operations.md](operations.md#a-fed-security-held-inactive)).

   A flag this step raised is resolved by the run that no longer finds its
   condition. One FMP's universe load raised (no `detail.source`) is left alone.

**Before the cutover** the command refuses a real run (`[general]
primary_price_vendor` must be `"sharadar"`), and the dry run is the comparison with
the FMP sweeps that #122's criterion asks for. `already` is a change FMP's sweep
also made; a change listed without it is one FMP's did not make. The dry run applies
every step and rolls it back, so it reports exactly what a real run would do that
night.

**What stays FMP's.** Securities with no Sharadar link keep their FMP identity
(ADR 0016 §1). After the cutover no sweep maintains them; the FMP sweeps stay in the
code for rollback.

### Sharadar as primary: prices and actions (#98)

From the cutover (#125) the night's prices and actions come from Sharadar for the
securities it feeds ([`vendor feed`](#which-vendor-feeds-a-security-adr-0015)), and
the universe from its events (#93). One command runs the night in order:

```bash
fafnir ingest sharadar --dry-run   # before the cutover: set against FMP's night
fafnir ingest sharadar             # after it ([general] primary_price_vendor = "sharadar")
```

| Step | Command it runs | What it does |
|---|---|---|
| 1 | `source sharadar-bulk --tables tickers,actions --force` | Downloads TICKERS and ACTIONS whole: together under 0.1 GB. |
| 2 | `source sharadar-delta` | Fetches SEP, SFP and SF1 rows by `lastupdated` (below). |
| 3 | `ingest sharadar-master` | Refreshes `core.vendor_security` and `core.vendor_security_event`. |
| 4 | `ingest sharadar-universe` | Renames, delistings and new listings (#93); flags fed rows held inactive. |
| 5 | `ingest sharadar-prices --nightly` | Writes the deltas' bars (below). |
| 6 | `ingest sharadar-actions --backfill --gap-fill` | Splits and dividends from the fresh ACTIONS file. |
| 7 | `source sharadar-prune` | Deletes the files nothing reads any more, keeping a week of them (below). |

A step that fails stops the night with a non-zero exit, except SF1's delta in step 2:
it feeds the fundamentals, not the night's prices, so a failed one is a warning and a
failed run on record, and the next night's delta starts from the same date (#106).
When every failure that stopped step 1 or 2 is Sharadar's availability
(`TransientSourceError`), the exit status is 75 (`EX_TEMPFAIL`) and `daily_update.sh`
tries the night again later. That covers retries run out on 429s or 5xx answers,
timeouts, dropped connections and a download that broke off
([operations.md](operations.md#fmp-mode-and-sharadar-mode)). Anything else exits 1.
Every step is safe to run again, so the next run picks up where the last one stopped. A real run refuses
until `primary_price_vendor = "sharadar"`. From then on, `daily_update.sh` runs it
in place of FMP's universe, price and action steps, and FMP's loaders refuse to
write without `--allow-secondary`
([operations.md](operations.md#fmp-mode-and-sharadar-mode)).

**The deltas.** `fafnir source sharadar-delta [--tables SEP,SFP,SF1] [--since D]` asks
the table API for the rows stamped `lastupdated` on or after a date. SF1's (#106) is
read the same way; its `date` is the filing date. It is small: 1,105 rows over four
days when the probe measured it.
- **The date** defaults to the day the table's newest file, full or delta, was
  fetched, less three days. A bar is stamped no earlier than its own date, so a
  delta holds every bar dated from its start on, and the vendor's revisions of
  older ones.
- **Revisions reach far back.** The vendor restamps a security's history when it
  adjusts it, for a split or a dividend (the probe's item 9). One day of SFP
  (measured 2026-10-22) was 33,022 rows on four pages, dated across a year.
- **The reads** go in date order, never by offset. The API orders one date's rows
  differently on each request, so offset paging lost the rows of any date a page
  boundary split, and repeated as many others: on the first night, 2,569 of SEP's
  and 3,261 of SFP's rows dated 10-19 and 10-21. Each request now asks for the rows
  from a date on, `sort=date`. It keeps every date before the last one a full page
  reaches, and the next request starts at that last date, so one request reads each
  date whole. The order and the window are checked in the rows that come back. A
  single date of 10,000 rows or more cannot be read this way and fails the table.
- **The file** is written as a plain CSV in the bulk file's column order, named
  `<sha256>.csv` under `[sharadar] bulk_dir`. It is recorded in
  `landing.sharadar_file` with `kind = 'delta'` and `filters = {"lastupdated.gte":
  …}`.
- **Edge cases.** A row stamped before the date means the filter was not applied,
  and the table fails. So does a row that comes back twice: reads that overlapped,
  and as many rows missing. For a price table that is a (ticker, date); for SF1 it is
  the whole row, since SF1 can hold one period in two rows (a filing and its
  amendment), which the fundamentals loader resolves. A delta with no rows is not recorded, and
  the same content twice is one file. Each table is one run (`endpoint =
  delta:<table>`).

**The nightly price load.** `fafnir ingest sharadar-prices --nightly` reads the
delta files recorded since the last successful nightly. Its run (`endpoint =
prices:nightly`) names the last file applied per table in `params.through`. Before
the first nightly, it reads the files recorded since the current full file, which
the backfill read. A night that failed is read again the next night. A run with
`--symbols` applies the files to those securities and leaves `through` where it was.
Where two files hold a bar, the one stamped later wins, and on the same stamp the
later file's. The files are read through the same on-disk sort as the backfill:
the rows wanted go to 256 bucket files (`.sharadar-sort-*` in `bulk_dir`), each a
range of tickers, and one bucket at a time is merged and applied, so memory holds
about 1/256 of the night's rows whatever the deltas' size. (Until 2026-12-03 the
night merged every row in memory. Since 2026-11-20 a night's delta can hold a
million rows of re-stamped history, about 1.3 KB a row held as Python, and the
nights of 12-03 were OOM-killed.) The run's progress counts the tickers read
(`tickers_done`) against those in scope (`tickers`); only tickers with rows are read.
For each security Sharadar feeds:
- **A date it does not hold** is written (`new`).
- **A bar of Sharadar's own** is rewritten when the vendor revised it (`revised`):
  a price beyond `vendor correct`'s test, max($0.01, 1 bp) or the recovery's rounding,
  or the volume by more than 1%. Otherwise it is left (`unchanged`). The tolerance is
  needed because a restamped history, recovered again at a new split factor, moves
  by rounding alone.
- **Another party's bar is left alone** (`kept:<source>`). A security `vendor feed`
  gave to Sharadar keeps the FMP history it had; replacing those bars is `vendor
  correct`'s job.

Once the night is written, `unserved` counts the fed securities that the vendor's
master (TICKERS' `lastpricedate`) says it priced on the newest date the files hold
but that have no bar on it. The run's log names them. TICKERS can be ahead of the
price tables: on 2026-10-23 it named 49 funds and a stock whose 10-22 rows SFP and
SEP did not yet hold. So it is a count to watch from night to night, not a flag. A
security that stays in it for several nights has stopped being served.

The bars pass the backfill's gates. Raw prices are recovered from ACTIONS: on the
capture day the vendor's ratio must be 1, or the security is flagged
`sharadar_split_ratio_mismatch` (for a bar the night writes; another vendor's bar it
keeps is counted `ratio_mismatch_unwritten`). Non-session and operator-edited dates are set
aside, and the validator quarantines bad bars. A bar the overlapping deltas bring
back is flagged once, in both bulk and nightly modes, because no Sharadar watermark
waits on the count. The watermark `(sharadar, SEP|SFP,
security_id)` advances, and factors are recomputed for the securities that changed
and hold actions.

A security with no bars yet, such as a listing step 4 minted tonight, reads every
delta still on disk, whichever full file they follow, so the days before it existed
are not lost. The prune keeps the universe step's window of them, and step 4 mints
only listings first priced inside it. Any older history is `--backfill`'s:
`fafnir ingest sharadar-prices --backfill --symbols X`.

Every bar the nightly reads is taken from the link's `valid_from` on, whether the
security is fed or not. A minted security's link starts at its first price, so an
earlier row under its ticker is another issuer's (a reused ticker in an old delta).
For a linked FMP security, the earlier dates are another era (#68).

**The files on disk.** Without a prune, `[sharadar] bulk_dir` grows every night:
TICKERS and ACTIONS are downloaded whole, and the superseded copy stays. The
deltas also accumulate. `fafnir source sharadar-prune [--dry-run] [--keep-days N]`,
step 7, decides from the ledger what each file is still for:

| File | Kept |
|---|---|
| The current full file of each table | always: every loader reads it |
| A delta its nightly has not applied (after its `through`, or after the current full before the first nightly): SEP's and SFP's by the price nightly, SF1's by the fundamentals nightly, which also counts the deltas before a whole backfill's file (#106) | always |
| An applied delta | from 3 days before the universe step's window opens (30 days before its last successful run): a new listing reads it. About 33 days on an ordinary night; each night that failed before the step ran adds one. SF1's are kept as long, for triage |
| A superseded full file | for `[sharadar] keep_days` (7), and the newest of each table whatever its age |
| The TICKERS file a kept SEP, SFP or SF1 full file was fetched with (`filters.tickers_file_id`, #238) | as long as that full file: its readers map tickers through it |
| `.*.part`, `.sharadar-sort-*` (a killed download or sort) | 24 hours |
| A `<sha256>.<ext>` file the ledger never recorded (a header that failed the check) | 14 days, for inspection |
| Anything else | never touched; reported |

- **Deleting a recorded file.** Its row is marked `status = 'deleted'` and kept,
  as the lineage of the loads that read it. Only then is the file unlinked: one
  that will not unlink is found again next time.
- **When it refuses.** It refuses to run when a current full file is missing from
  `bulk_dir`. That means a misconfigured directory, in which everything would look
  deletable.
- **In the night.** Step 7 runs only after steps 1 to 6 succeed, the dry-run
  nights included. If it cannot run, it warns without failing the night. The
  `fafnir-daily` unit runs it again after every run (`ExecStopPost`), a failed or
  OOM-killed one included, so a run of failed nights cannot fill `bulk_dir`; after a
  good night it finds nothing left to do.
- **Deltas are gzipped** (`<sha256>.csv.gz`, since 2026-12-03): since 2026-11-20 a
  night's SEP or SFP delta can hold a million rows of re-stamped history, about
  80 MB as plain CSV. The gzip is reproducible, so the same rows make the same file.
  Every reader opens it as it does a plain CSV; older plain deltas age out as before.
- **The record.** One run (`endpoint = prune`) records the counts, the bytes freed
  and what was kept.

The directory then stays about the size of one full set (1.9 GB), plus a week of
TICKERS/ACTIONS versions and about 33 days of gzipped deltas. `monitor.sh sharadar` warns past
`FAFNIR_SHARADAR_WARN_GB` (8 GB), and on a killed run's leftovers.

**The nightly actions.** Both modes run over the ACTIONS file step 1 downloaded. The
near-duplicate guard now holds for fed securities too. An action within 7 days of
one of the same type another source holds is `near_existing`, because a security
taken over from FMP keeps FMP's history (*Splits and dividends from Sharadar*).

**The acceptance: five dry-run nights.** Run `fafnir ingest sharadar --dry-run`
after FMP's night.
- **What a dry run still does.** It downloads and records the files and refreshes
  the vendor tables, which are Sharadar's view, not fafnir's. Steps 4 to 6 write
  nothing.
- **The comparison.** Step 5 runs with `--as-if-fed`: the FMP securities linked to
  Sharadar are read as if Sharadar fed them, each from its link's `valid_from`, and
  set against FMP's bars. The counts per trade date are:
  - `fmp_agrees` and `fmp_differs`, by `vendor correct`'s test;
  - `new`, a bar FMP lacks;
  - `fmp_only`, a bar FMP holds and Sharadar did not serve, on a date the files hold
    in whole.
- **Reading it.** The night's own trade date is the row to read; the differences are
  what the issue asks to have explained. Before the cutover no real nightly advances
  `through`, so each dry run covers every delta since the full file, and the earlier
  dates repeat. A standalone check is `fafnir ingest sharadar-prices --nightly --dry-run
  --as-if-fed`.

**Rollback.** `fafnir vendor feed --vendor fmp --all-linked` gives FMP back the
securities it minted. Set `primary_price_vendor` back to `"fmp"` and the real night
refuses again. Sharadar's rows stay under precedence, and FMP's loaders resume from
their watermarks.

### Statements from SF1 (#90)

`fafnir ingest fundamentals` loads SF1's statement indicators into the three
statement tables, as [plans/fundamentals-sf1.md](plans/fundamentals-sf1.md) §4 and
§6 and [ADR 0018](adr/0018-bitemporal-fundamentals.md) set out.

```bash
fafnir ingest fundamentals --backfill --dry-run    # counts only
fafnir ingest fundamentals --backfill              # the ledger's current SF1 file
fafnir ingest fundamentals                         # the SF1 deltas since the last nightly
```

- **What it reads.** First-reported rows (ARQ, ARY) and restated rows (MRQ, MRY), for
  every security with a Sharadar link, dead issuers included. SF1's trailing rows
  (ART, MRT) are not read. `--backfill` groups the full file by ticker on disk
  first, so allow about four times the zip's size free under `bulk_dir`. It reads a
  key by the ticker the file files it under, as the price backfill does
  ([Which ticker a key is read by](#bars-from-sharadar-and-why-raw-is-recovered-75),
  #238): an SF1 file fetched before #238 skips the keys renamed since, counted
  `ticker_changed_since_file`, until `sharadar-bulk --tables SF1 --force` fetches a
  paired one. Without it,
  the run reads the SF1 delta files recorded since the last nightly run
  (`sharadar/fundamentals:nightly`). Its `params.through` names the last file
  applied, so a failed night is read again the next. Step 2 of `ingest sharadar`
  fetches them, and `daily_update.sh` runs the nightly after it (#106).
- **A run that quarantined rows has finished.** It ends `partial`, and wrote every row
  it did not quarantine. A partial backfill counts as a backfill, and a partial
  nightly's `through` as applied: reading its files again would only quarantine the
  same rows, which are flagged.
- **The nightly waits for a backfill.** Until a backfill has finished and the
  statements hold rows, the nightly says so, reads nothing and records no run, so
  its deltas stay pending. Without the wait, a night before the backfill would load
  a security's latest filings alone. A reset (`reset_data.sh --scope fundamentals`)
  empties the tables, so it waits again.
- **A whole backfill takes over.** A backfill of every key and period records
  `params.whole = true`. The nightly then counts the deltas recorded before its file
  as applied, since the file holds them: applying them after a re-run from a newer
  file would put older values back. A backfill with `--symbols`, `--limit` or
  `--period` leaves the deltas pending. `scripts/backfill_fundamentals.sh` runs a
  re-run from a fresh file ([operations.md](operations.md#fundamentals-in-the-night)).
- **Identity.** A row's ticker resolves to its permaticker through `core.vendor_security`
  (`fundamentals`). The permaticker resolves to the security whose link covers the
  row's `reportperiod`, else to its open link; a period another key's link covers is
  that key's. A key fafnir does not link is not read. A row of a linked key that no
  link reaches is counted and flagged `fundamentals_unlinked` (`info`), once per key.
- **Versions.**
  - **First reported.** A first-reported row is version 1, known from its filing
    date (`filed`). Where SF1 changed one, the row is replaced on the load timeline
    and keeps its knowledge interval: a vendor correction.
  - **Restated.** A restated row that differs from the version in force is a new
    version, known from the load day (`observed`). It is compared in the version's
    share terms and without `shares_outstanding`.
  - **No first-reported row.** Such a period is known from the issuer's first filing
    for a period ending on or after it (`estimated`), or with none from the load day.
- **Share terms.** Share counts are divided by Sharadar's splits after the version's
  `known_from`, so a later split writes nothing.
- **No-ops.** A re-run writes nothing: equal hash, or equal values, with share counts
  equal within a recovery's rounding (1,000 shares, or a millionth).
- **Coarse counts under a deep reverse split** (#491). SF1's counts are whole shares in
  today's terms, so where reverse splits outweigh forward ones since a period, one of
  SF1's shares stands for many of the period's (the *resolution*, the inverse of the
  divisor), and a recovered count is a multiple of it: APVO's 16,410,240 shares of
  2016 is SF1's 2 × 8,205,120. One more reverse split and SF1's count is 0. Where the
  resolution exceeds 1:
  - a count that moved by no more than the resolution is unchanged: the held count
    stands, and no version or correction is written for it;
  - SF1's 0 is never written over a held count, and a first load (nothing held for the
    period) stores it as NULL, not recoverable, not 0;
  - a count where 0 or NULL was held is written, as is any move beyond the resolution.

  A count kept stays the held one when another column is corrected or restated (in a
  restated version, carried into its terms to 4 decimals: a 2016 count of APVO's is
  0.2222 of today's shares; NULL, never 0, if even that rounds away). The run counts
  them, `<statement>:shares_kept` and `shares_unrecoverable`.
- **Zeros stored before 3.80.0.** `fafnir ingest fundamentals --zero-shares
  [--symbols ...] [--dry-run] [--yes]` repairs a current row's share count stored as 0
  under such a split, reading only the ledger's ACTIONS file for Sharadar's splits.
  Each count takes, in order: the count of the row a vendor correction replaced (same
  version and `known_from`, the latest superseded row that held one,
  `earlier_load`); else version n−1's count, as repaired, carried into the version's
  terms (`previous_version`: a restatement, and the cover count it carried); else NULL
  (`not_recoverable`: a 0 written on a period's first load has no earlier value
  anywhere). A 0 with no reverse split since is left, and counted. The dry run prints
  every count; the run asks unless `--yes`. Each row repaired is superseded and a copy
  inserted with the counts set and its hash recomputed, under one
  `sharadar/fundamentals:shares` run whose params count the repairs by source and
  table. No flag: the zeros were the loader's, not the vendor's.
- **A share correction held** (3.86.0, #515). A vendor correction of a filed version
  that moves a held share count (neither 0 nor NULL) by 5× or more either way, in
  the same terms, keeps the held count; the row's other values are corrected. It is
  counted (`<statement>:shares_held`) and flagged once per open condition,
  `fundamentals_share_correction_held` (`warn`), keyed by period, version and column,
  with `detail.held` and `detail.vendor`. SF1's nightly of 2026-12-04 corrected Time
  Warner's FY2003 cover count from 4,381,685,547 (the 10-K's) to 80,000,000,001,
  which made its market cap 18× too large for seven weeks of 2004. Where SF1's count
  is the right one, `--allow-share-corrections` with `--symbols` writes it (the run's
  params list the securities). Restatements are not held: a restated version is new,
  and carries its predecessor's cover count.
- **A replaced count restored.** `fafnir ingest fundamentals --restore-shares
  --symbols ... --fiscal-date YYYY-MM-DD --from-run N [--column ...] --note "..."
  [--dry-run] [--yes]` puts back the share counts that a correction written before
  the hold replaced. For each current row of those periods whose superseded
  predecessor (same version and `known_from`, so the same terms) was loaded by run
  `N`, each share count that differs beyond rounding takes the predecessor's
  (`--column`: only those). The run is named, never guessed: the restore leaves the
  vendor's row superseded behind it, so "the latest superseded row" would be the
  wrong one. The dry run prints every count; the run asks unless `--yes`, under one
  `sharadar/fundamentals:restore-shares` run whose params hold the note. A second
  run finds nothing, and the loader then holds the vendor's count if it is sent
  again.
- **Quarantine.** These rows are set aside, the rest load, and each is flagged once
  with its `fundamentals_*` check (`warn`):
  - a malformed period label;
  - a value its column cannot hold;
  - a filing before its period ended;
  - two rows for one period in one file that cannot be told apart: a restated period
    listed twice, or two different first reports filed on one day.
- **Later filings.** SF1 lists a first-reported period once per filing that reported
  it: a 10-K and its 10-K/A, a quarter filed again. The earliest filing is the first
  report and loads as version 1, known from its date. The later ones are counted
  (`later_filing`) and not loaded: what they change reaches the period through its
  restated row, as a restatement. Rows that differ only in `lastupdated` are one row.
- **Re-dated periods.** SF1 sometimes corrects a period's `reportperiod`, the filing
  unchanged: a 52/53-week year end moved by a few days (GAP's FY2012 from 2013-01-29 to
  2013-02-02). A period is keyed by its `reportperiod`, so before planning, an incoming
  period is matched to a held one of the same key, period type and fiscal label, at
  most 14 days apart, with the same first filing (or neither filed), that the rows do
  not also carry, and that was last loaded no later than their file was fetched. With
  nothing held under the new date, the held period's versions move to it: copied with
  their values and knowledge intervals, the originals superseded, so a `load_as_of`
  read before the run still finds them. When the same file also corrects or restates
  the moved period, the copy it corrects is discarded, not superseded (it was written
  in that load's transaction and seen by no one), and the corrected version takes its
  place: before 3.33.2 the two collided on the statement table's key and failed the
  night's load (BKE's 1996 Q1, 2026-12-11). With the new date already held, the old one
  is superseded. Both are corrections in `fundamentals_vendor_correction`, moving
  `fiscal_date`. Distinct periods SF1 files under one label (a fiscal-year change, a
  transition year) differ in filing or lie further apart, and none matched on
  production. A file older than the load that moved a period does not bring the old
  date back: its rows for that period are counted `stale_date` and not read.
  `fafnir ingest fundamentals --redated [--symbols ...] [--dry-run]` retires the pairs
  loads before this rule kept, from the database alone: of the two, the one first
  written after the other was last written is SF1's.
- **Flags.** Restatements are flagged `fundamentals_restatement` and corrections
  `fundamentals_vendor_correction`, once per security and run, with the largest moves.
  A restatement is `warn` from the nightly and `info` from a backfill, which observes
  the whole of SF1's restated history in one day. `fundamentals_estimated_knowledge_date`
  (`info`) stands once per security.
- **Unit of work.** A vendor key's writes are committed together. The run's
  `params` record the counts, the versions by decade and `knowledge_source` (§7),
  and any SF1 column with no mapping (kept in `extra` under `unmapped`).
- **Scope options.** `--symbols`, `--period annual|quarter` and `--limit` narrow the
  run. A nightly narrowed by any of them leaves the delta files pending for the rest.
  A security linked after the backfill gets its history from `--backfill --symbols`.
- **Merges.** `security merge` moves a victim's statements to the survivor. A period
  both hold keeps the survivor's versions, as bars do. A fold refuses a security that
  holds statements, and a descope deletes them with the security.

### Sharadar's fields, as measured

These are the facts the Sharadar loaders rest on, as
`fafnir source probe-sharadar` measured them on the paid key on 2026-10-19. The
verdict table, and how to re-run the probe, are in
[backfill.md](backfill.md#confirming-the-sharadar-feed).

**Prices (SEP; SFP the same).**
- **Raw close:** `closeunadj`, the close as traded.
- **Split-adjusted:** `open`, `high`, `low`, `close` and `volume`.
- **Split- and dividend-adjusted:** `closeadj`.

On the newest session the raw and split-adjusted closes are equal, as they must be.
`core.daily_price` stays raw (ADR 0004), so the loader recovers raw values with the
vendor's own identities:

```
raw open/high/low = field  × closeunadj / close
raw volume        = volume × close / closeunadj      (rounded to a whole share)
```

Two limits follow from the data:

- **Every price field carries at most 3 decimal places.** The raw close is exact to
  that. A recovered open/high/low carries up to 0.0005 × the cumulative split factor
  of error: about 5.6¢ on a 1998 AAPL bar (×112). Recovery is exact only for the
  close. #75 watches the cases where it matters.
- **Volume is split-adjusted, so not always whole:** 5.5% of bars in the sample. A
  recovered raw volume was whole on 71% of split-affected bars, so the loader rounds.

**Splits (ACTIONS, `action = split`).** `value` is new shares per old: a 4-for-1 is
4, and a 1-for-4 reverse split is 0.25. That is the direction
`core.corporate_action` reads (a 2-for-1 is 2 / 1), so `value` maps to
`split_numerator / split_denominator` unchanged, a reverse split as its rational (1 /
4). A rounded value is snapped to the nearest fraction with a denominator up to 1,000
(0.3333 -> 1/3) only when that is within the value's own rounding; a deep reverse
split is read as written (0.0002 -> 1/5000, 0.0008 -> 1/1250), where the snap made
0/1 and refused the load, or 1/1000 and stored the wrong split. Across the sample, `closeunadj /
close` matched the cumulative split product after each date on all 127,726
split-affected bars, within the 3-decimal rounding.

**Dividends (ACTIONS, `action = dividend`).** `value` is **split-adjusted**, not as
declared: AAPL's $0.77 of 2019-11-07 is 0.1925 (÷ 4). `core.corporate_action`
holds the amount as declared, against the raw prior close (ADR 0001), so the loader
multiplies by the product of the splits after the ex-date. A split missing from
ACTIONS would mis-state every earlier dividend as well as the recovered prices.
"After" is strict: a dividend on a split's own ex-date is left per post-split share,
which is the basis `fafnir adjust` values it on (#286; [operations.md › A dividend
on a split's ex-date is per post-split
share](operations.md#a-dividend-on-a-splits-ex-date-is-per-post-split-share)).

**Identity.**
- **History is keyed by the current ticker.** META's bars start in 2012, under
  META; `FB` returns nothing.
- **A dead issuer's reused ticker carries a numeric suffix** (`CLA1`): 20% of
  delisted tickers, a third of them on a root a live security trades under today.
- **`permaticker` is the stable key.** It is the same across a security's TICKERS
  rows (stocks, fundamentals, insiders), but SEP and SF1 rows carry only the ticker.
  So a loader resolves rows through TICKERS and keys on `permaticker` (#55), never on
  the ticker of the day.

**Updates.**
- **`lastupdated` moves on the whole history** whenever a split or dividend
  restates `closeadj`. A delta keyed on it re-reads entire histories after every
  dividend. The raw fields it reads do not change, so the loader compares before it
  writes.
- **Filters:** `lastupdated`, `lastupdated.gte`, `date` and `ticker` lists are all
  honoured. **An unknown parameter is ignored, not refused:** a misspelt filter
  returns everything it should have narrowed, so loaders assert their filters in the
  rows they get back.

**Fundamentals (SF1)**, as `fafnir source probe-fundamentals` measured them on
2026-10-24 (#83; the verdict table is in
[backfill.md](backfill.md#confirming-the-sf1-feed)). `ingest fundamentals` loads
them ([Statements from SF1](#statements-from-sf1-90)).
- **`date` is the SEC filing date on AR rows** (ARQ, ARY, ART: as first reported)
  and the period end on MR rows (with restatements). A restatement in SF1 carries
  no knowledge date of its own.
- **Share counts and per-share values are in today's share terms**, re-expressed at
  every later split. As reported is the value / the product of the splits after
  `date`.
- **An absent item is 0 and an inapplicable one NULL.** For 41 indicators, the
  vendor writes 0 when a filing does not carry the item.
- **No currency column.** The reporting currency is TICKERS' `currency`, and
  `fxusd` is foreign units per USD.
- **A `ticker` list on SF1 returns only about the last two years**, and nothing for
  a dead issuer. One ticker per request returns the whole history.

#### Sharadar field mapping

The boundary is `fafnir.ingest.sharadar_map` (#56): pure functions with no database
access, which every Sharadar loader calls. The vocabularies are the ones the first
full TICKERS file used (#52, 2026-10-19).

| Sharadar | fafnir | Rule |
|---|---|---|
| `exchange` `NYSE`, `NASDAQ`, `BATS`, `TXSE`, `OTC` | `exchange_code`, same code | `map_exchange` |
| `exchange` `NYSEMKT`, `NYSEARCA` | `AMEX` | FMP files NYSE Arca listings under AMEX (SPY is `AMEX` there), and a security keeps one venue whichever vendor described it. Confirm on the host before the first load: `SELECT exchange_code, count(*) FROM core.security WHERE is_etf GROUP BY 1` |
| `exchange` `INDEX` | none, silently | not a venue |
| any other `exchange` | none, with a warning | the caller decides; nothing invents a `ref.exchange` row |
| `category` common, preferred or ADR stock (Domestic, ADR, Canadian; Primary/Secondary Class) | `asset_type = equity` | `map_category` |
| `category` `ETF`, `ETN`, `ETD`, `ETMF` | `etf`, `is_etf` | each trades on the session like an ETF |
| `category` `CEF`, `CEF Preferred` | `equity`, `is_fund` | as FMP stores its funds today; `fund` is the declared NAV-priced mutual fund (ADR 0006). The price validator reads `equity` + `is_fund` as NAV-priced, so a CEF bar with only a close is accepted, as FMP's are (#75) |
| `category` `MF` | `fund`, `is_fund` | NAV-priced |
| `category` `UNIT`, `IDX` | none, silently | units are out of scope (ADR 0012); an index is not a security |
| `sector`, `industry` | a name already in `ref.sector` / `ref.industry` | `map_classification`: case, commas and spacing ignored; reviewed industry aliases for the 69 industries Sharadar spells otherwise than FMP's vocabulary (`Medical Devices` is `Medical - Devices`, `Oil & Gas E&P` is `Oil & Gas Exploration & Production`); anything else is none, and `missing_classification` flags the security |
| split `value` | `split_numerator / split_denominator` | `split_ratio`: the value's fraction, snapped to a denominator up to 1,000 only within its own rounding (4 → 4/1, 0.25 → 1/4, 0.3333 → 1/3, 0.0002 → 1/5000); non-positive refused |
| dividend `value` | `dividend_amount`, as declared | `as_declared_dividend(value, split_product_after(splits, ex_date))`, quantized to 6 dp half-up; non-positive refused |
| SEP/SFP `closeunadj` | raw `close` | `recover_raw` |
| SEP/SFP `open`, `high`, `low` | raw, × factor | factor = `closeunadj / close`, or the ACTIONS split product when the caller passes it (exact, where the ratio carries the close's 3-dp rounding; #75 chooses) |
| SEP/SFP `volume` | raw, ÷ factor | rounded half-up to a whole share |

Measured on the 2026-10-19 file: every exchange and category maps except the 29
`UNIT` and `IDX` rows. Sharadar's sectors are FMP's eleven verbatim. Its industries
follow the same Yahoo-style list, so all but the aliased legacy names match as they
stand.

Two departures from the issue as written, both forced by #49's measurements:

- **`as_declared_dividend` takes the split product, not `closeunadj / close`.**
  The value is split-adjusted, so the identity the issue anticipated does not
  apply. The product of the ACTIONS splits is exact; the price ratio is not.
- **`map_category` takes no table.** Each category names the same thing in stocks
  and funds.

Bulk TICKERS writes its `table` column in legacy codes (`SEP`, `SFP`, `SF1`, `SF2`,
`SF3B`), whereas the API returns the modern names that
`core.vendor_security.vendor_table` stores. The master loader (#58) maps them.

### Bars from Sharadar, and why raw is recovered (#75)

`fafnir ingest sharadar-prices` writes Sharadar's daily bars to `core.daily_price` as
`source = 'sharadar'`. Two modes, either or both:

| Mode | For | What it writes |
|---|---|---|
| `--backfill` | the securities Sharadar feeds: the dead issuers it minted (#71), and from the cutover those `vendor feed` gave it (#98, #125) | a dead issuer's whole history; for one another vendor minted, the dates it does not hold from the link's `valid_from` |
| `--gap-fill` | the FMP securities linked to Sharadar that it does not feed: since the cutover, normally only those a rollback (`vendor feed --vendor fmp`) gave back | fill-only: the dates the security does not hold, from the link's `valid_from` |
| `--nightly` | the securities Sharadar feeds | the delta files since the last nightly (*Sharadar as primary: prices and actions*) |

In the two bulk modes a date the security already holds, whoever supplied it, is
never read, so a re-run writes nothing new. A security another vendor minted is
read from its link's `valid_from`, fed or not: before it, its row may hold another
issuer's era (#68). Only a security Sharadar minted is read whole, and its link
starts at its first price. Up to v3.1.6 a fed row was not bounded, so since the
cutover a backfill of a linked FMP security wrote the vendor's bars on the dates
before the link that the row lacked.

**Which ticker a key is read by** (#238). SEP, SFP and SF1 rows carry no permaticker,
only the ticker of the day the file was fetched, and Sharadar files a security's history
under its current ticker. Once a key is renamed after the file was fetched, tonight's
TICKERS and the file disagree. The key's rows are under its old ticker, and its new
ticker can be another issuer's in the file. On 2026-11-03, key 124449 became `NORD`,
and the full SEP file's `NORD` rows were Nord Anglia's (key 166256, now `NORD1`). So
the bulk modes, `vendor correct` and the fundamentals backfill
([Statements from SF1](#statements-from-sf1-90)) read a key by the ticker its file
names it by:

| The full file | A key is read by | Counted |
|---|---|---|
| Names the TICKERS file fetched with it (`filters.tickers_file_id`: every full SEP, SFP and SF1 `sharadar-bulk` fetches since #238) | the ticker that TICKERS file gives it | `ticker_as_of_file`: those whose ticker differs from tonight's. `not_in_file`: the keys that TICKERS file lacks, which the file does not hold |
| Names none (fetched before #238, or its TICKERS file failed or is gone from disk) | tonight's ticker, unless a ticker change dated since the file's fetch, less 30 days, touches the key: its own, or another key's to or from its ticker | `ticker_changed_since_file`: skipped, with a warning naming the `sharadar-bulk --tables <table> --force` that pairs a new file |

Two keys on one ticker read neither (`ticker_shared`). The nightly reads deltas
fetched the same night as TICKERS, so it agrees, except for a security with no bars
yet, which reads every delta on disk: one a ticker change since the oldest touches
reads tonight's deltas alone, counted `ticker_changed_since_file`.

**Why raw is recovered.** No observed raw source exists for a dead issuer's history:
SEP's `open/high/low/close/volume` are split-adjusted, and only `closeunadj` is raw.
So the loader recovers the rest (`sharadar_map.recover_raw`), the exception ADR 0004's
amendment records:
- **The factor** is the product of the ACTIONS splits after the bar's date: exact,
  where `closeunadj / close` would carry the two closes' 3-dp rounding (up to 0.36%
  on an old low-priced bar, #49).
- **Where the two disagree** beyond that rounding, a split is missing from ACTIONS or
  one is wrong. The bar is recovered with the vendor's own ratio, which is how its
  other prices were scaled. It is still loaded, and the security is flagged
  `sharadar_split_ratio_mismatch` once, with the count and the first and last such
  dates. Only the bars the run writes count: a row read and not written (another
  vendor's bar kept on a fed security, a date set aside or quarantined, a bar
  compared `--as-if-fed`) changes nothing the warehouse holds, and is counted
  `ratio_mismatch_unwritten` in the run's counts instead.
- **Volume** is divided by the same factor, rounded to a whole share.
- **A high below the close, or a low above it,** by no more than the recovery's own
  rounding (0.0005 × (factor + 1)) is set to the close, and counted
  `rounding_clamped` in the run's `params.counts`. The close is `closeunadj`, exact,
  while the high is SEP's 3-dp adjusted high times the factor, so on a bar that
  closed at its high the two land a fraction of a cent apart either way. The
  validator used to quarantine about half of those bars as `cross_field_violation`,
  and run 403's 146,710 include them. A larger violation is the vendor's, and is
  still quarantined.

Each bar then passes the FMP loader's gates, unchanged: non-session and
operator-edited dates set aside, validation failures quarantined as `price_*`.
Rows are written under precedence, never as a correction: correcting FMP's bars is
`fafnir vendor correct` (#75). The watermark is `(sharadar, SEP|SFP, security_id)`
for the securities Sharadar feeds, and the factors of the securities that gained
bars and hold actions are recomputed.

**The files are grouped by ticker first** (`sharadar_files.select_by_ticker`). SEP
is largely date-major, one row per ticker per date, so batching rows in file order
made a batch, with its lookups and commit, of nearly every row. Run 403 got through
about a quarter of SEP in 13 hours. The loader now writes the rows it wants to 256
bucket files, each a range of tickers, then loads one security at a time.

- **Disk:** about four times the zip's size free under `[sharadar] bulk_dir`. For
  SEP that is about 4 GB. A dry run sorts too.
- **Memory:** one bucket, about 180k of SEP's rows.
- **Leftovers:** the bucket directory is removed at the end or on an error. A
  process killed outright leaves `.sharadar-sort-*` in `bulk_dir` to delete.
- **Progress:** every 60 seconds the counts so far and the ticker reached go to
  the open run (`params.progress`, `rows_inserted`, `rows_quarantined`). A killed
  run still shows how far it got, and the final counts replace it. Read it with:

```sql
SELECT ingestion_run_id, status, rows_inserted, rows_quarantined, params->'progress'
  FROM ops.ingestion_run
 WHERE source = 'sharadar' AND endpoint IN ('prices', 'correct')
 ORDER BY ingestion_run_id DESC LIMIT 1;
```

A re-run after a killed one resumes in effect: every date already held is skipped.
Run it where a closed terminal does not kill it (`tmux`, or `systemd-run`).

```bash
fafnir ingest sharadar-prices --backfill --gap-fill --dry-run   # counts per reason
fafnir ingest sharadar-prices --backfill --gap-fill
fafnir ingest sharadar-actions --backfill --gap-fill            # then the actions
```

### Splits and dividends from Sharadar (#73)

`fafnir ingest sharadar-actions` reads the ledger's current ACTIONS file and writes
its `split` and `dividend` rows to `core.corporate_action` as `source = 'sharadar'`.
Its other actions are lifecycle events, already in `core.vendor_security_event`
(#58). Two modes, either or both:

| Mode | For | What it writes |
|---|---|---|
| `--backfill` | the securities Sharadar feeds: the dead issuers it minted (#71), and from the cutover those `vendor feed` gave it (#98) | every split and dividend, never within 7 days of an action of the same type another source holds |
| `--gap-fill` | the FMP securities linked to Sharadar | fill-only: an action after the link's `valid_from` and up to the last bar, and never within 7 days of an action of the same type another source holds |

- **The conversions** are #56's: a split's value is new shares per old
  (`split_ratio`), and a dividend's is split-adjusted, so it is multiplied by the
  product of the splits after its ex-date (`as_declared_dividend`). Two dividends on
  one ex-date, a regular and a special, are summed; identical rows count once.
- **Precedence, never a correction.** A key another party holds is left alone, an
  operator's above all, and a key an operator deleted is set aside. An FMP dividend
  dated a few days from Sharadar's is the same event: both modes skip it
  (`near_existing`) rather than store it twice. Correcting it is #75's
  `vendor correct`.
- **Never a future ex-date** (ADR 0007), the same guard as `ingest actions`.
- **Only after the link's start, on a security another vendor minted.** Fed or not,
  an FMP-minted security takes only the actions dated after its link's
  `valid_from` (`outside_span` otherwise). The link starts where Sharadar's own
  prices do, and an action on or before that date adjusts only FMP's bars, which no
  Sharadar price confirms. COPR's 1:20 of 2025-12-15 is an example: Sharadar prices
  COPR from 2026-07-02. A security Sharadar minted holds only its bars and takes
  every action.
  - **Before this held** (up to v2.0.1), the gap-fill counted the link's first day as
    inside it. After the cutover fed every linked security, the backfill checked no
    span at all. The first Sharadar night wrote 466 splits and 2,256 dividends
    outside the span. 34 splits and 45 dividends reached a stored bar. The rest
    raised 2,211 `dividend_no_prior_close` flags.
  - **`--prune-outside-span` removes them.** Each goes through the override path
    with reason `cleanup`: kept in `ops.operator_override`, with no label, because
    nothing says the vendor's action was wrong. The dividend flags of a removed
    dividend are closed with it, and the factors are recomputed. Its run is
    `sharadar` / `actions:prune`.
- **A spin-off is adjusted as a split row (spin-as-split), and this loader does not
  write one.** ACTIONS' `spinoff` rows are kept as events in
  `core.vendor_security_event`, and nothing converts them. The adjustment is one
  split row on the ex-date whose ratio carries the total-return factor: an operator
  adds it with `fafnir actions add --spin-factor` (see [operations.md › A spin-off is
  a split row](operations.md#a-spin-off-is-a-split-row)). FMP files its spin-offs the
  same way, so its history already holds such rows, as `shares` until marked.
  `fafnir actions mark-spins` marks the FMP rows on the ex-date of one of these
  events (`split_kind = 'spin_factor'`, #283), so the share counts and adjusted volume
  do not read them as share changes. No loader writes the kind.
- **Factors.** It recomputes the factors of the securities it changed itself,
  because `adjust --changed` reads FMP's actions runs. A security with no bars yet
  (a dead issuer before #75 loads its prices) waits: `fafnir adjust` after the price
  backfill covers it. `--no-adjust` skips the step.

```bash
fafnir ingest sharadar-actions --backfill --gap-fill --dry-run   # counts per reason
fafnir ingest sharadar-actions --backfill --gap-fill
fafnir ingest sharadar-actions --prune-outside-span --dry-run    # once, after deploying
fafnir ingest sharadar-actions --prune-outside-span --by <you>
```

One `ops.ingestion_run` (`sharadar` / `actions`), a commit per 1,000 securities. A
re-run writes nothing new.

### Linking to a vendor's identity

`fafnir vendor link --vendor sharadar` (#62) links FMP-minted securities to their
Sharadar permaticker in `core.security_vendor_xref`. Nothing is fed from the link:
feed assignment is `fafnir vendor feed` (#98). The FMP screener never supplied a
CUSIP or CIK for most securities (ADR 0005), so a link rests on the ticker and the
dates, and the prices decide it.

**What the engine evaluates.** Every `source = 'fmp'` security, active or delisted,
with no open Sharadar link. A linked security is never evaluated again, and a link,
manual or the engine's, is never moved.

**How it decides one security:**

1. **Candidates.** The Sharadar stocks and funds that are known by any ticker
   `core.symbol_xref` has held for the security, and whose price history overlaps
   the security's own bars. "Known by" means the candidate's own ticker, a
   `related_tickers` entry, or the other side of a `tickerchangefrom`/`to` event.
   - A rename (FB → META) is found through the event.
   - A dead issuer's reused ticker is found through `related_tickers`: its history
     is filed under `CLA1`, and 3,304 of the 3,331 suffixed TICKERS rows list the
     root.
   - A permaticker another open link holds is tested like any other, but never
     won: when it is the one that agrees, the security is another row of the
     holder's issuer (`duplicate_of_linked`, naming the holder).
   - A permaticker a person rejected for the security (`vendor link reject`, #63) is
     never a candidate for it.
   - A ticker is compared with `.` read as `-`. Sharadar writes 505 share classes
     as `BRK.B`, where FMP writes `BRK-B`.
2. **The decisive test.** The overlap is cut into five equal windows, and the
   security's first stored bar in each is a sample. Its raw close is compared with
   Sharadar's `closeunadj` on that date, within max($0.01, 1 bp).
3. **Corroboration.** A shared CIK or CUSIP (an ISIN's CUSIP counts), and the
   similarity of the names.
4. **Decision.** Sharadar is the reliable vendor (plan decision of 2026-10-20).
   When FMP's history disagrees, its bars are corrected; the link is not
   withheld. The first basis with a winner decides, and is kept as the link's
   `evidence.basis`:
   - `price_history`: one candidate agrees on ≥ 4 of 5 samples.
   - `latest_price`: none does, and one candidate with ≥ 4 samples agrees on its
     latest. This is FMP history back-adjusted and stored as raw, or another
     instrument's, under a ticker whose close today is right. In run 398's
     samples it covered about 324 of the 807 securities with no monotonic
     candidate.
   - `identifier`: no sample decides, and exactly one candidate shares a CIK or
     CUSIP.

   Several winners on a price basis: the one sharing an identifier, if only one
   does; else `several_agree`. The confidence is the same formula on every basis,
   so a link on one agreeing sample scores about 0.2 and says so.

| Outcome | When | Written |
|---|---|---|
| linked | a basis above has one winner | a link: `match_method = ticker_span_price` (`identifier` on that basis), `valid_from` the overlap's start, confidence `0.9 × agreed/sampled + 0.1 × corroboration` (1 for an identifier, else the name similarity). A link with any disagreeing sample also gets `vendor_history_disagrees` (`warn`), listing those samples: the bars to correct |
| ambiguous | several agree with no identifier to choose (`several_agree`); one permaticker wins for several securities: the live one on the vendor's current ticker is linked and the others are `duplicate_of_linked` (a missed rename's rows, for `security merge` into the linked one; `--across-vendors` when FMP's row is left on a ticker the vendor renamed the key away from, operations.md), and with no such claimant none is linked (`key_claimed_twice`); the one that agrees is already held by another security's open link (`duplicate_of_linked`, so a later run reaches the same verdict as the run that linked the holder) | `vendor_xref_ambiguous` |
| unmatched | `no_candidate`; `no_bars` (no span to compare: a re-mint shell); `price_disagrees` (a candidate had 4+ samples, and no basis decided); `insufficient_overlap` (none did, and no identifier decided); `not_covered_asset_type` at `info` (a mutual fund: `asset_type = 'fund'`, or `is_fund` and not an ETF with no candidate) | `vendor_xref_unmatched` |

**Evidence.** The sampled dates and both prices are kept in the link's `evidence`
and in the flags' `detail`. They stay in the database: they are vendor data, and
are never posted.

**The first production run** (2026-10-19, dry run, 21,903 securities) linked 13,937.
What it could not link shaped three rules:
- **Mutual funds.** 4,577 of its 4,826 `no_candidate` were mutual funds. FMP files
  them on NASDAQ as `equity` with `is_fund`. They are `not_covered_asset_type` now.
- **Rename chains.** Every key claimed twice was claimed by rows with different
  tickers: missed renames. In 742 of the 905 keys exactly one claimant was live on
  the vendor's current ticker, and that claimant is now linked.
- **Shells.** About 125 securities had no bars. They are `no_bars` now.

**Idempotence.**
- A run evaluates only unlinked securities.
- Flags are written once per open condition.
- When a security's outcome changes, its open flag of the other kind, or of the
  same kind with another reason, is resolved (`resolved_by = fafnir vendor
  link`), and the new one written. A link resolves both kinds.
- When the outcome is the same, the open flag is kept (same id, same
  `detected_at`) and its `detail` is refreshed with this run's evidence and run
  id. That is how flags written before the samples were kept (the first production
  run's) come to hold them.

**Sharadar's closes.**
- **A full run** reads the ledger's current SEP and SFP files, one filtered pass
  each (`sharadar_files.select`, which parses only the wanted ticker-and-date rows).
  On the 2026-10-19 SEP file, 15,000 tickers × 5 dates took 84 s.
- **A small run** (`--new`, a few `--symbols`; at most 200 candidate tickers, with a
  key set) asks the API, one request per candidate.
- **`--prices bulk|api`** forces either.

**Modes:**

| Command | Evaluates |
|---|---|
| `fafnir vendor link --dry-run` | everything, and prints the counts by outcome and reason; writes nothing |
| `fafnir vendor link` | every unlinked security (endpoint `link`) |
| `fafnir vendor link --new` | the securities first seen since the last successful full run (`link:new`) |
| `fafnir vendor link --symbols A,B` | those |

**What a person decides.** The flags are resolved by hand with `fafnir vendor link
show|accept|reject`
([operations.md › Resolving vendor links](operations.md#resolving-vendor-links)). An
accepted link is `manual`, and like every link it is never moved by the engine. A
rejected pair is never proposed again.

**The nightly run.** In FMP mode, `daily_update.sh` runs `--new` after the price step, not
straight after the security master as #62 first had it. The decision compares the
security's own bars, and a security minted tonight has none until its history is
pulled. Before the first full run, `--new` says so and does nothing. Sharadar mode
does not run it.

### Dead issuers minted from Sharadar (#71)

The universe has a third half. Beside the screened securities and the declared
funds, `fafnir vendor mint-delisted` mints the issuers that died before fafnir
first ran, which no screener returns, from Sharadar's master
([ADR 0016](adr/0016-sharadar-identity-and-survivorship-floor.md) §3):

- **Which.** Priced in SEP/SFP, delisted on or after 1998-01-01, a stock, preferred,
  ETF/ETN/ETD/ETMF or CEF category, last listed on NYSE, NASDAQ, AMEX (Sharadar's
  NYSEMKT and NYSEARCA) or BATS, with no open link to its permaticker, and no open
  `vendor_history_overlap` flag for it (#68).
- **The row.** `source = 'sharadar'`, delisted, `is_actively_trading = false`, the
  vendor's ticker as `primary_symbol`, its name, kind and venue through
  `sharadar_map`, and its sector and industry where fafnir's vocabulary has them
  (else NULL: the classification check covers listed securities only).
  `delisted_date` is the `delisted` event (else the last price); `ipo_date` the
  `listed` event.
- **Tickers.** A closed `core.symbol_xref` period per ticker it traded under, cut at
  its ticker-change events. Closed periods never take a live security's ticker.
- **The link.** `match_method = 'minted'`, `is_feed`. Sharadar feeds it (#75), FMP
  never does, and `vendor link` never evaluates it.

The rows arrive empty; their prices come with the Sharadar backfill (#75). The order
on the host:

```bash
fafnir vendor overlap                     # after every master load
fafnir vendor mint-delisted --dry-run     # counts by category, venue, death year
fafnir vendor mint-delisted
```

The mint refuses to run until `vendor overlap` has run since the master was last
loaded. A re-run mints nothing new. `--permaticker K --allow-overlap` mints one
flagged issuer on purpose, for the split-history playbook
([operations.md](operations.md#separating-two-issuers-held-on-one-security)).

**Measuring DQ on them (#76).** `--sample N [--seed S]` mints N picked at random,
the same N for the same seed. (`--limit N` takes the first N by permaticker, the
oldest keys, which is not a fair sample.) It measures what the DQ checks make of
dead histories before the rest are minted. A sample minted and loaded before the
night's `fafnir-dq` is judged by that run
([dorq.md](dorq.md#what-a-run-does): its backfill pass takes the whole history of a
security minted since the previous night):

```bash
fafnir vendor mint-delisted --sample 200 --seed 1
fafnir ingest sharadar-prices --backfill     # the sample's bars: it is all Sharadar feeds
fafnir ingest sharadar-actions --backfill
```

Where the whole population is already minted, measure all of it. The SQL checks
judge every history each night. dorq's backfill pass takes at most
`dorq_backfill_max` securities a night, so once the backfill is complete, run
`fafnir dq run --engine dorq --full`. What to do with the flags is in the fafnir-dba
skill's sweep policy ("Dead Sharadar histories").

Measured on the whole population (11,927 dead issuers, 2026-10-22, #76):
- **SQL checks:** outliers dominate, 33,906 on 6,345 securities. `gap` and
  `sparse_coverage` are 0 once the histories are complete.
- **The 10-21 nightly** ran on a load that had stopped part-way (run 403). It wrote
  16,408 gap flags, 5,416 sparse flags, and 21% of the outliers, all false once the
  reload finished. Work the flags only after the last load.
- **dorq `--full`:** 6,849 reports on 2,674 of the dead issuers.

### Correcting FMP's bars from Sharadar (#75)

Sharadar is the more reliable vendor (plan decision of 2026-10-20), so an FMP bar
that disagrees with Sharadar's is corrected. `fafnir vendor correct` reads, for every
FMP-minted security linked to Sharadar, fed or not, the vendor's bars, recovers them
raw as above, and compares them with the bars FMP supplied on the dates both hold,
from the link's `valid_from`. The vendor's own bars on a fed row are the nightly's
to revise, and never compared. A security's bars are read by the ticker the full
file names it by, as the bulk modes read them
([Which ticker a key is read by](#bars-from-sharadar-and-why-raw-is-recovered-75)):
read by tonight's ticker, a renamed key's comparison was with another issuer's bars,
and it replaced FMP's good ones (#238).

**Fed or not.** Up to v3.0.3 a fed row was left out. The cutover (2026-10-22) fed
every linked security, so from then on the command found none: ADS, whose FMP history
sits a constant multiple off the as-traded price, gave `0 linked securities` on
2026-10-28. The securities still flagged `vendor_history_disagrees` are the ones the
first correction held back because they hold a split (all 681 on 2026-10-28; 652
hold only FMP's). On those, Sharadar is not always the right side, so correct them
one security at a time: read the flag's samples, name the security with `--symbols`,
and run the dry run first.

**A split FMP made up to match its wrong scale stays on file.** The command corrects
bars, not actions: delete such a split with `fafnir actions delete` as part of the
same repair, or the adjusted series applies it to bars that no longer need it. ADS
carries one with nothing behind it in the as-traded closes. When FMP's volume is
scaled with its prices, take the vendor's (`--volume sharadar`).

- **A bar differs** when its close is off by more than max($0.01, 1 bp), or its
  open, high or low by more than that and the recovery's own rounding
  (0.0005 × the split factor).
- **It is replaced through the correction path** (ADR 0015 §3): the FMP row goes to
  `ops.vendor_correction` first, `reason = reconcile_divergence`, and `fafnir vendor
  corrections revert` puts it back. An operator-edited bar is never corrected, and
  a recovered bar that fails validation is not offered.
- **Volume stays FMP's** by default (`--volume keep`). Whether the vendors count it
  the same way (consolidated against primary-exchange) is a convention, and the dry
  run measures it; `--volume sharadar` takes the vendor's once that is decided.
- **`vendor_history_disagrees`** flags resolve once every date they sample agrees.
  Only those sampled dates are remembered during the scan, so memory is one
  bucket of rows whatever the universe: the first full dry run on the host kept
  every agreeing date of 15,567 securities and was stopped at 1.6 GB.
- The factors of the corrected securities that hold actions are recomputed.

`--dry-run` writes nothing and is the comparison report that replaced #69: bars
compared and bars that differ, by asset type, exchange and decade, and the volume
ratio (FMP over Sharadar) on the bars whose prices agree (median, deciles, share
within 1% and 5%). Counts only: safe to post.

```bash
fafnir vendor correct --dry-run          # the report; post it on #75
fafnir vendor correct                    # after the volume decision
fafnir vendor correct --symbols ADS --volume sharadar --dry-run   # one held-back security
fafnir vendor correct --security-id 13189 --dry-run   # a row whose ticker was reused
fafnir vendor corrections list --limit 20
```

`--symbols` resolves each ticker to the security holding it today. A delisted row
whose ticker was later reused (old Healthcare Realty, 13189, after HTA took HR in
2022) is out of its reach; name it with `--security-id`, repeatable and added to
`--symbols`. An unknown id is refused, and a row named both ways is compared once.

**The ratio report** (`--report FILE`, `-` for stdout with the summary on stderr)
says what kind of difference the counts are. The counts above cannot tell FMP's
harmless cent rounding from an event FMP applied to a whole stretch of its history:
on 2026-12-21 the full dry run found 19.9% of the 1990s bars differing, IBM and WMT
within rounding, ROK at 0.364× Sharadar until 2003 and ARGO at about 0.15×. The
report gives, as JSON lines, written one security at a time:

- **`kind: year`**, per security and calendar year with a compared bar:
  `security_id`, `symbol`, `asset_type`, `exchange`, `pair` (`fmp/sharadar`),
  `year`, `compared`, `differ`, FMP's close over Sharadar's (`close_ratio_median`,
  `close_ratio_p05`, `close_ratio_p95`, `max_abs_log_ratio`), `first_differ` and
  `last_differ`, `volume_ratio_median`, and `shape`:
  - `agree`: no bar differs;
  - `rounding`: the median within 0.5% of 1 and no bar beyond 2%, which is FMP's
    split-adjusted close rounded to the cent and multiplied back;
  - `scale`: the median more than 0.5% from 1 and the 5th to 95th percentile within
    1% of each other, a constant multiple, which is an event in FMP's level;
  - `mixed`: anything else, usually a year with a step in it.
- **`kind: span`**, per run of at least 5 consecutive compared bars whose log ratio
  stays within 0.005 of the run's mean, the mean more than that from 1: `from`,
  `to`, `bars`, `close_ratio` (and its min and max). A span's end is the session
  a scale stops, to the day, which is where a repair's event row goes.

A year says which years of a history a scale reaches (what a factor backfill reads
by year); a span says where it starts and stops. The report covers the plain
comparison, not `--split-bearing`, and it writes nothing to the warehouse.

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir vendor correct --dry-run --report - \
    > ratios.jsonl 2> summary.txt        # ~75 minutes over every linked security
```

**The split-bearing securities** (`--split-bearing`) are what the first correction
left out: the FMP-minted securities linked to Sharadar, fed or not, that hold
Sharadar's splits. Those are the splits FMP never listed, which `sharadar-actions`
added. FMP's history before such a split is often already divided by it.

CELG's 2003–2013 bars are an example. They are exactly half Sharadar's as-traded
closes, and match after its 2014 2:1. The adjusted series then divides them twice.
Of 149 such splits checked on 2026-10-23, 93 showed it with that one split's factor:
Sharadar's own as-traded close jumps by the factor across the date, and FMP's price
before it sits exactly that factor below. About nine more sit the product of
several later splits below (GMCR's 1/13.5).

- **A bar is explained** when FMP's close times Π, the product of the stored
  Sharadar splits after it, meets Sharadar's recovered close within 0.5%, a cent,
  or FMP's 6-dp rounding at Π.
- **A stretch between two such splits** is corrected only when at least 90% of its
  compared bars are explained. A stretch below that is counted
  (`split_bearing:stretch_left`) and left. Its bars are split into `left_agree`
  (FMP was as traded, so the split on file is right) and `left_differ` (an ADR's
  ratio, another instrument: Sharadar is not always the right side of those). The
  dry run lists the securities with `left_differ` bars.
- **An explained stretch is corrected whole**, so it stays one series:
  - Every compared bar is replaced by Sharadar's, the few unexplained ones too
    (`bar_replaced_unexplained`). Left as they were, they would sit Π times off
    their neighbours.
  - FMP's bars on dates the vendor does not hold (before the link, in a gap, or a
    vendor bar that will not recover) are rescaled by Π, and their volume by 1/Π.
    This is one `prices rescale`-style edit per stretch (`uncovered_rescaled`),
    undone whole by `fafnir override revoke <edit>`.
  - If that edit would be refused, the stretch is left whole (`stretch_refused`). A
    refusal is a bar the loader would quarantine at the new scale.
- **The vendor's volume.** A corrected bar takes the vendor's recovered volume,
  not FMP's: the exception to the `keep` convention. FMP's volume is pre-adjusted
  with its prices. CELG's FMP median volume is 4.27M before the 2014 split and
  4.35M after, where an as-traded series halves before. `--volume keep` is refused.
- **Bars after the last such split** (`split_bearing:no_split_after`) are this
  mode's to skip. The first correction already compared them.

```bash
fafnir ingest sharadar-actions --prune-outside-span     # first: only in-span splits count
fafnir vendor correct --split-bearing --dry-run
fafnir vendor correct --split-bearing
```

## Rules every vendor follows

Which vendor loads a security, which row wins when two hold the same key, and which
instruments no loader mints.

### Which vendor feeds a security (ADR 0015)

Every FMP loader feeds the securities FMP minted (`core.security.source = 'fmp'`)
that no other vendor feeds, and nothing else. The predicate is `repo.fmp_fed()`, and
the per-symbol guard is `repo.is_fed_by(db, security_id, "fmp")`. Both apply to the
price universe (`ingest prices`, with or without `--include-inactive`), the
corporate-actions universes (first load, calendar sweep, reconciliation slice,
declared funds), the `source vendor-gaps` report and `security venue-transfer`. The
duplicate-identity check and `security dedupe` look among every row FMP minted
(`repo.FMP_MINTED_SECURITY`), fed or not: two rows FMP minted for one ticker are a
duplicate whoever feeds them now.

The reason is how FMP keys history. It serves a ticker's whole history whoever used
it, so a pull into any security FMP did not mint writes another issuer's bars into
it:

- **An operator-minted security** (`security split-history`) holds a history split
  off a ticker that FMP has since given to someone else.
- **A security another vendor minted** shares its ticker with whoever trades under it
  today. A Sharadar dead issuer is the case the Sharadar plan brings.

A per-symbol pull that resolves to such a security logs `which FMP does not feed`
and loads nothing. In `load_prices` stats it counts as `not_fmp_fed`.

Which vendor feeds a security is an explicit assignment, not a guess from `source`.
For any vendor but FMP it is an open link with `is_feed = true` in
`core.security_vendor_xref` (#55), and `is_fed_by(db, id, "sharadar")` reads exactly
that. The table allows one feeding link per security. FMP feeds what it minted
unless such a link gives the security to another vendor.

`fafnir vendor feed` moves the assignment (#98):

```bash
fafnir vendor feed --vendor sharadar --all-linked --dry-run   # what would move
fafnir vendor feed --vendor sharadar --all-linked             # the cutover's switch
fafnir vendor feed --vendor fmp --all-linked                  # the rollback
```

- **Sharadar** sets `is_feed` on each in-scope security's open link to that
  vendor, clearing any other vendor's first. A security FMP was feeding leaves FMP's
  universes at once. One with no open link to the vendor is reported `no_link`, never
  linked: that is `vendor link`'s decision. `--vendor tiingo` is accepted and moves
  nothing: Tiingo was not adopted (2026-10-30), and no command writes a Tiingo link.
- **FMP** clears the feeding links of the securities FMP minted, so FMP loads them
  again. A security another vendor minted (a Sharadar dead issuer) is reported
  `not_fmp_minted` and keeps its feed.
- **Scope:** `--all-linked` (every security linked to the vendor; for FMP, every one
  fed by another), `--funds` (those that are funds), or `--security-id N`
  (repeatable).
- **Nothing else moves.** No price or action row changes, whichever vendor wrote it,
  so a rollback leaves Sharadar's rows in place under precedence (ADR 0015 §3).
- **The record.** A switch asks for confirmation (`--yes` skips it) and is one
  `ops.ingestion_run` (`source` the vendor, `endpoint = feed`). Its `params` hold who
  made it (`--by`, default the OS user), the scope, the counts and the security ids
  it changed. `--dry-run` applies it and rolls back.

### Who may write a row: precedence (ADR 0015)

Every row of `core.daily_price` and `core.corporate_action` carries the party that
supplied it in `source`. The parties rank `operator > sharadar > tiingo > fmp`
(`repo.PRECEDENCE`; `tiingo` keeps its rank unused, since Tiingo was not adopted),
and both upserts (`upsert_daily_prices`, `upsert_corporate_action`) follow one rule:

- **A vendor revises its own rows.** FMP re-reading an FMP bar behaves as it always
  did, restatement guard included.
- **It never writes over a row another party holds.** The key is left exactly as it
  is, `source`, `ingestion_run_id` and `loaded_at` included, and counted as
  `skipped_foreign`: on the price upsert's result, in `load_prices` stats, and in
  the run's `params.skipped_foreign`. A date another vendor holds is not FMP's to
  restate either, so the restatement guard neither flags nor resolves anything on
  it. Whether FMP's read disagrees with that row is the reconcile's question.
- **It replaces a lower-ranked vendor's row only when the caller asks:**
  `correct=True` with a `reason` (`reconcile_divergence`; `gap_fill` and
  `restatement` are reserved). Each replaced row is first written to
  `ops.vendor_correction` as it stood, in the same transaction, and the key moves
  to the correcting vendor. An action whose values already agree is not a
  correction. A correction never writes a key an operator edited
  (`ops.operator_override`); that key is counted as `skipped_suppressed`.
- **No vendor writes an operator row**, with or without `correct`, and an operator
  cannot be passed as a correcting writer. Operator edits go through the operator
  commands.

So nothing a vendor already supplied changes until a correcting load runs, and a
correction can be reviewed and undone:

```bash
fafnir vendor corrections list [--symbol S | --security-id N] [--all] [--json]
fafnir vendor corrections revert ID... -m "why" [--dry-run] [--yes]
```

`revert` writes each replaced row back exactly (values, `source`, run and load
time) and recomputes the security's adjustment factors. It refuses a row that
changed after the correction, for example a later revision by the correcting
vendor, and refuses one already reverted. Several ids are reverted together or
not at all. Removing a vendor (ADR 0015 §5) is the same restore applied to every
correction it made.

### Instruments out of scope: warrants, rights and units (ADR 0012)

`ingest securities` does not mint warrants, rights or units. It classifies each
screener entry by ticker with `fafnir.instruments.instrument_kind`:

- Nasdaq's reserved fifth letters W, R and U decide on their own.
- So do the NYSE `-WT` / `-WS` / `-RT` / `-UN` suffixes.
- A three-letter base plus W/R/U, or a fifth-letter Z, counts only when the
  vendor's name names the same kind.

A matching entry is skipped before anything is written, and the run reports it:
`Skipped 12 out-of-scope instruments (warrant/right/unit)`. A few a night is normal
SPAC issuance.

- `[general] exclude_instruments` chooses the kinds. All three are excluded by
  default; `[]` admits everything.
- To keep a single ticker that still lists, declare it with `fafnir track add`.
  Never declare a delisted one: `ingest tracked` would mint it again as a new,
  active security. A delisted security of an excluded kind is kept by naming it
  with `security descope --keep`, as Granite REIT's `GRP-UN` is.
- Rows minted before the filter existed are not refreshed. Remove them with
  `fafnir security descope` (see [operations.md](operations.md#descoping-an-instrument-kind)).

**A rename never changes the instrument.** The vendor's rename feed shuffles one
SPAC's tickers among themselves before launch (`ABCD -> ABCDU`, and back). With the
unit never minted, nothing holds the target ticker, and the sweep would move the
class A share onto it. From there the screener load would skip it as out of scope,
the price step would feed it the unit's bars, and the next descope would delete it.
So `apply_symbol_change` refuses, before the fold and before the free-ticker path,
any rename `fafnir.instruments.rename_changes_instrument` objects to. That covers
a rename between kinds (`ABCD -> ABCDU`, `AAC -> AAC-WT`, `ABCDU -> ABCDW`), and one
ticker being the other plus a designator letter (`ZKP -> ZKPU`). The row is
recorded as a `conflict` with `detail.reason`, flagged once, and retried and
refused nightly until `fafnir security dismiss-rename` closes it.
`security merge-rename` refuses the same renames unless forced. A de-SPAC rename
keeps the kind (`ABCDW -> NEWCW`) and applies as before; funds and ETFs are never
refused.

## The adjustment step

`fafnir adjust` recomputes `core.adjustment_factor` from `core.corporate_action`:

- split num:den → price × (den/num), volume × (num/den) for prior dates;
- cash dividend D vs prior close P → price × ((P−D)/P) for prior dates.

`fafnir adjust --changed` recomputes only the securities the last corporate-actions
run actually changed — a few hundred on a normal night, against every security in the
warehouse that has ever had an action. That is what `daily_update.sh` runs; bare
`fafnir adjust` stays the backfill path and the way to rebuild after a change to the
factor logic itself.

Cumulative factors are built from latest ex-date backwards. The adjusted view picks,
for each `trade_date`, the factor at the smallest `effective_date` greater than that
date — i.e. the product of every action that happened after it. Prices on/after the
latest ex-date get factor 1.0. This is why adjusted prices are **point-in-time
stable**: they are a deterministic function of the actions known as of a date, not a
frozen snapshot. See [adr/0001](adr/0001-raw-prices-plus-adjustment-factors.md).

## Treasury rates from FRED

`fafnir ingest rates` loads the series in `core.economic_series` (the 3-month bill
rate `DTB3` and the constant-maturity yields `DGS1MO` to `DGS30`) into
`core.economic_observation` ([ADR 0027](adr/0027-treasury-rates-from-fred.md),
[data dictionary](data_dictionary.md#economic-series-migration-0050-adr-0027)). It
is neither vendor's step: every night runs it, after the bars and before the marts.

| | |
|---|---|
| Source | FRED, through the `dismal` command: `dismal fred data <CODE> --format json --raw [--start D] [--meta]`, one call per series (`fafnir.sources.fred`). The FRED API key is `dismal`'s: it reads `FRED_API_KEY` from the environment. |
| Target | `core.economic_observation`, grain `(series_id, obs_date, vintage_date)` |
| Window | From ten days behind the last observation stored for the series, to catch a revision. A series that holds nothing is read whole. `--backfill` reads every series whole; `--since D` from a date. |
| Idempotent | A date held at the same value writes nothing. A date held at another value is a new row (a later vintage); the earlier row stays. |
| Lineage | `ops.ingestion_run` (`source = 'fred'`, `endpoint = 'rates'`): `params` hold the series, `dismal`'s version, each series' counts and `failed_series`. `ops.load_watermark('fred', 'rates', 0)` is the date every series has reached. No payload is landed. |
| Validation | A value is the decimal text FRED sent, never a float. `"."` (a day with no value) is not stored. A value that is not a number, lies outside −10 to 100 percent, or is dated after the load is quarantined as a `rate_rejected` flag. On a first load or backfill the series' units at FRED must be percent and its frequency daily, or the series is refused whole. |

**Vintages.** Each value is stored with the day it became known:

- seen within seven days of the day it describes (the nightly case): `observed`, on
  the load's date in US Eastern time. The Federal Reserve publishes a day's rates on
  the next business day, so Monday's rate is seen by Tuesday night's load and dated
  Tuesday;
- older than that when first seen (a backfill, or a catch-up after missed nights):
  `estimated`, on the next weekday after the day it describes;
- a changed value: always `observed`, on the day the load saw the change.

`--estimate-vintage` dates every new value by the release rule, for a catch-up run
with `--since`. `--dry-run` asks FRED, reports the same counts, and writes nothing:
not a rate, not a flag, not a run row.

One series failing does not stop the others. The command exits 0 when every series
loaded, 1 when one failed, and 75 when every failure was FRED being unreachable. In
`daily_update.sh` it is an upkeep step: a failure is reported and the marts are
still refreshed. `rate_stale` flags a series that stops advancing.

## TIPS: terms, reference CPI and prices

Treasury inflation-protected securities, by three commands
([ADR 0046](adr/0046-tips-reference-data-and-prices.md), migration 0078). None needs a
key.

| Command | Reads | Writes | When |
|---|---|---|---|
| `fafnir ingest tips` | Treasury's Fiscal Data API: every TIPS auction, and the reference CPI from the day after the last one held | `core.tips_security`, `core.tips_auction`, `core.tips_reference_cpi` | nightly |
| `fafnir ingest tips-estimates` | the Federal Reserve Board's fitted real yield curve, and `DFII5`, `7`, `10`, `20`, `30` from `core.indicator_vintage` | `core.tips_real_curve`, `core.tips_price_estimate` | nightly, after `ingest indicators` |
| `fafnir ingest tips-prices FILE` | one day's Treasury prices, from a page or CSV you saved | `core.tips_price` | by hand |

Each takes `--dry-run`, which asks the source, runs every check and writes nothing, and
`--json`. The first two load everything into an empty table and only what is new after
that; `--backfill` compares or computes every day again.

**The reference CPI is checked before it is stored.** Treasury repeats a day's figure on
each outstanding issue's row, beside that issue's index ratio. Every ratio must be the
one fafnir computes. The first day that fails, or is missing, stops the series there.

**Nothing held is rewritten.** A source that later sends another value for a term, an
auction, a reference CPI or a price is flagged (`tips_rejected`) and the held value
stays. A curve or an estimate that changes is a new version under the day it was learnt.

`ingest tips` exits 1 when anything was rejected. Both nightly commands exit 75 when the
source could not be reached, and are upkeep steps in `daily_update.sh`: a failure is
reported and the marts are still refreshed. `tips_stale` flags data running out.

## Economic indicators from dismal

`fafnir ingest indicators` loads every series the [indicator
registry](operations.md#the-indicator-registry) holds **active** into
`core.indicator_vintage`, one row per vintage
([ADR 0032](adr/0032-indicator-vintages-and-availability.md),
[ADR 0035](adr/0035-indicator-loading-dq-and-operations.md) §1,
[data dictionary](data_dictionary.md#economic-indicators-migration-0057-adrs-00310032)).
`fafnir indicators backfill` is the same loader from the start of each series'
history ([backfill.md](backfill.md#economic-indicators-ei-3-ei-8)). Neither is in the
nightly yet: `daily_update.sh` gains the step in EI-9, after the pilot backfill
(EI-8). The Treasury rates above are a separate loader and unchanged.

| | |
|---|---|
| Source | dismal **v0.2.2**'s contract documents (`fafnir.sources.fred`, `.bls`, `.bea`, one `dismal` command each): FRED's ALFRED vintages, `dismal fred data ID --vintages all` on a series' first load and `--realtime-start W` (its watermark) after (`dismal.fred.vintages` v1); FRED's description of the series, `--raw --meta --latest`; its release, `dismal fred series release ID` (`dismal.fred.series_release` v1), on a backfill and while the release has no name; BLS's current values, `dismal bls data ID --document` (`dismal.bls.values` v1); BEA's, `dismal bea data DATASET --table T --frequency F --document` (`dismal.bea.values` v1, the inventory's `source_code` being `DATASET/TABLE/SERIES_KEY`). The API keys are dismal's: `FRED_API_KEY`, `BLS_API_KEY`, `BEA_API_KEY`. |
| Which series | Every series active in the registry on the load's date (US Eastern), or those named with `--series` (a backfill also takes `--tier`). A series retired from a date is not loaded from that date, and naming it reports why. A derived series is computed, never fetched: naming one is refused. |
| Window | FRED: every vintage on a first load, else the real-time periods current on or after the watermark. BLS: from 1913-01 on a first load, else from January two years back. BEA: from 1929, else two years back. |
| Target | `landing.economic_payload` (every document, before it is parsed), then `core.indicator_vintage`, grain `(indicator_id, obs_date, realtime_start)` |
| Idempotent | Change-only and append-only. A row held with the same text writes nothing, so a re-pull adds nothing. FRED clips a period begun before the window to start on it: that row is the vintage held current then when its text matches, and a conflict when it does not. |
| Watermark | Not a separate row: the series' latest `realtime_start` stored. It moves exactly when the series' rows commit. |
| Lineage | `ops.ingestion_run` (`source = 'dismal'`, `endpoint = 'indicators'`, `'indicators-backfill'`): `params` hold the series, the load date, dismal's version, each series' result and `failed_series`. Every vintage names its landed document (`landing_id`) and run. |
| Validation | Below. |

**Contracts.** Each document must name a contract and version fafnir reads, and
validate against dismal v0.2.2's JSON schema for it, vendored byte for byte in
`src/fafnir/indicators/schemas/` (a test holds their checksums). Anything else is
refused before anything is written: the series fails, nothing is landed. Fields
dismal adds within a version are read past. A value stays the source's text
(`value_text`); `value` is its decimal, or NULL for a missing marker.

**Dating** (ADR 0032 §2), every row carrying `available_on` no later than its
`realtime_start`:

- `alfred`: a FRED period, from the day ALFRED says it began; `available_at` is that
  day at the series' `release_time_et`, when the registry has one;
- `lag_rule`: back history republished in ALFRED's first vintage, dated
  `period_end + lag_rule_days` where that is earlier; on a BLS or BEA first load,
  every value whose `period_end + lag_rule_days` is before the load date
  (`realtime_start` is then the load date);
- `calendar`: a BLS or BEA value that the latest release date of its release, after
  the period's end, after the series' watermark and no later than today, could have
  published. If two releases fell since the last load, the later is taken: late,
  never early. Only FRED releases have dates so far (`fafnir indicators calendar`),
  so in practice BLS and BEA values are `observed` until a calendar exists for their
  release;
- `observed`: otherwise, on the day fafnir saw it.

A row whose `release_date` the calendar holds names it (`release_date_id`).

**Missing markers.** FRED's `.` is a withdrawal: a row with NULL `value` and its text
kept (DOCUMENTED in dismal's ADR 0022 as what FRED sends; FRED's own documentation does not say). BLS's `-` is the marker
dismal's schema names (DOCUMENTED there). BEA's `(D)`, `(NA)`, `(NM)`, `(L)`, `(S)`
and `(X)` are its published notation, UNVERIFIED on a live response. Other text that
is not a number refuses the series. BEA's thousands separators are read
(`1,234.5` is 1234.5) and kept in `value_text`.

**Quarantine.** A value the source sent under a key already stored, with another
text, is never written: it raises `indicator_rejected` (error) with both texts, the
stored `vintage_id` and the document's `landing_id`, and the stored row stays as it
was. So does a FRED period that starts before the latest one held for its
observation, and an agency value dated no later than the latest held.

**Refusals** (the series is not loaded; the others are):

- FRED's units, frequency or seasonal adjustment differ from the registry's:
  `indicator_metadata_drift` (error), one flag per field. A changed title raises the
  same flag (`refused` false in its detail) and the series still loads.
- the registry has not recorded units or seasonal adjustment: nothing is compared
  against a blank. `fafnir indicators measure-lags` prints what FRED states, for the
  inventory;
- FRED publishes the series in another release than the registry's, or in none or
  several at once: `indicator_metadata_drift` with `field` `release`;
- a BLS or BEA document holding none of the series' frequency (a series that
  changed frequency): `indicator_metadata_drift` with `field` `frequency`. Rows of
  other frequencies (BLS's annual averages, `M13`) are skipped and counted;
- no lag rule (an active series has one; ADR 0032 §2).

**One transaction per series**: its landed documents, rows and quarantine flags
commit together or not at all. One series failing does not stop the others, and its
watermark does not move. The command exits 0 when every series loaded, 1 when one
failed or was refused, and 75 when every failure was a source being unreachable.

**`--dry-run`** asks dismal, checks and plans everything, and writes nothing: not a
landed document, not a row, not a flag, not a run row.

**Pacing.** dismal does not pace itself (its ADR 0022 §11), and FRED documents 120
requests a minute (DOCUMENTED in dismal; UNVERIFIED live). The loader waits `--pause`
seconds between dismal commands: 0.5 for `ingest indicators`, 1.0 for a backfill. A
FRED series costs two or three commands (description, vintages, release).

**Replay.** `fafnir indicators replay [--series ...]` rebuilds each series' rows from
its landed documents alone, in landing order, with each load's date and the calendar
as that load found it, and compares them with the stored rows. It writes nothing and
needs no vendor call (EI-R4); it exits 1 on any difference. A lag rule changed since
a load makes that load's `lag_rule` rows differ, because the replay uses today's
registry: that is a finding to read, not a fault.

**The release calendar.** `fafnir indicators calendar --start D --end D [--release
ID,...]` reads each FRED release the registry knows (or those named) over the range,
`dismal fred releases calendar ID --start D --end D`
(`dismal.fred.release_calendar` v1), lands each document and adds the dates
`core.indicator_release_date` lacks. Both dates are required: nothing is counted
from today. A date held is never changed or deleted (its `kind` included). Run row
`('dismal', 'indicator-calendar')`; `--dry-run` writes nothing.

## Industry classification from SEC EDGAR

`fafnir ingest classification` reads the SIC code the SEC assigned each filer from
the headers of its filings on EDGAR, and builds each security's classification
history in `core.security_classification_history`
([ADR 0028](adr/0028-point-in-time-classification-from-edgar.md),
[data dictionary](data_dictionary.md#classification-history-migration-0052-adr-0028)).
It is neither vendor's step: every night runs `--nightly`, after the rates and before
the marts.

| | |
|---|---|
| Source | SEC EDGAR's public files (`fafnir.sources.edgar`): `full-index/YYYY/QTRn/form.gz` (every filing of a quarter), `daily-index/YYYY/QTRn/form.YYYYMMDD.idx` (one day's), else the `company` index of the same quarter or day (the same filings, sorted by company: since 2026-12-07 EDGAR publishes the daily `company` index alone), and the header of each chosen submission, `data/<cik>/<accession>.txt`, read by range request and cut at the header's end tag. |
| Which filings | Of CIKs fafnir knows: a security's (its Sharadar row's CIK, else `core.security.cik`) and every Sharadar common-stock or fundamentals row's. Per CIK and quarter, the first 10-K or 10-Q (or a variant: 10-K405, 10-KSB, 10-QSB, 10-KT, /A), else the first filing of any form public on its filing date: never SEC correspondence (`UPLOAD`, `CORRESP`) or a draft registration statement (`DRS`, `DRS/A`, `DRSLTR`), which are released later than their date (3.35.0; ADR 0028's amendment of 2026-12-11). The build passes over any of those landed before. The nightly reads a filing when its CIK has no header for the quarter yet, or it is a report and the quarter has none. |
| Target | `landing.edgar_filing_header` (one row per header read), then `core.security_classification_history` |
| Idempotent | A header already landed is not read again, so a stopped run resumes. A security's intervals are replaced only when they differ from what is built. `--rebuild` builds from the landed headers alone. |
| Lineage | `ops.ingestion_run` (`source = 'edgar'`, `endpoint = 'filing-headers'` for a backfill or rebuild, `'daily-index'` for the nightly); `params.result` holds the counts. `ops.load_watermark('edgar', 'filing-headers', 0)` is the last day of the last quarter read whole; `('edgar', 'daily-index', 0)` the last day whose index was read (a weekday with no index is passed only with a later day that has one). Every interval names the filing that established it (`source_ref`). |
| Validation | An index that does not parse is refused whole. A header is read at the block of the CIK the index listed the filing under, never the first block: a Form 144 names the issuer and an individual. A header with no code for that CIK (or `0000`) is landed with `sic_code` NULL and counted. A code whose `]` is on the next line (headers of mid-2000) reads as bracketed; one landed with no code before 3.35.0 is read from its `sic_description` by the build. |

**Fair access.** The SEC requires automated clients to declare who they are: set
`[edgar] user_agent` (or `FAFNIR_EDGAR_USER_AGENT`) to a name and a contact address;
the command refuses to start without one. It reads at most `[edgar] rate_per_sec`
requests a second (8; at most 10, the SEC's limit), and retries a 429 or a 5xx with
backoff, honouring Retry-After. It needs outbound HTTPS to `www.sec.gov`.

**How long.** A backfill from 1993 reads one quarterly index per quarter (about
135, 1 to 6 MB each compressed) and one header per known CIK per quarter in which it
filed: on the order of 20,000 to 25,000 CIKs over up to 135 quarters, which ADR 0028
puts at about a million headers. At 8 a second that is about 35 hours, so it is run
over several nights in `--from`/`--to` slices or with `--limit`; it resumes from what
is landed. The nightly reads a day's index and a few hundred headers. Its first run
(no `daily-index` watermark yet) starts at the first day of the current quarter, the
one the backfill leaves to it.

**A missing file is a 403.** EDGAR's archive answers for a file it does not hold (a
holiday's daily index, one not yet published, a withdrawn filing) with HTTP 403 and
its storage's `AccessDenied` XML document, not a 404; the client reads that as
absence. Any other 403 (the SEC's HTML page for a refused client) is an error. The
nightly runs around 03:30 UTC, the evening before in New York, so the index of the
day before may not be out yet: a day that recent with no index is waited for, and the
watermark stops before it.

**A day with no index.** A day's `form` index is read, else its `company` index:
from 2026-12-07 EDGAR publishes the daily `company` index alone (`form`, `master`
and `crawler` stop at 2026-12-04; the two list the same filings, and the `company`
index gives the form type at the column of its `Form Type` heading). A weekday with
neither is a holiday, most likely, but the watermark passes it only with a later day
that has an index, so an index EDGAR stops publishing is waited for rather than
passed over a night at a time (3.32.2 and earlier passed 2026-12-07 to 12-09 so).
More than three weekdays in a row with neither (EDGAR closes for two at most) fail
the nightly, after it has built what it read before them: `index_missing` in the
run's `params.result` lists them, and the watermark stays before the first.

**Points in time.** A code takes effect on the filing date at which it first
appears, and never earlier. Before a security's first matched filing the earliest
code is carried back to its first trade date and marked `carried_back`.

The command exits 0 when it finished, 1 on a refusal (a bad index, no user agent),
and 75 when EDGAR could not be reached. In `daily_update.sh` it is an upkeep step.

## Funds loaded by hand

`fafnir fund prices FILE` and `fafnir fund mix FILE` load what the operator supplies for a
fund ([ADR 0047](adr/0047-funds-loaded-by-hand.md),
[data dictionary](data_dictionary.md#funds-loaded-by-hand-migration-0079-adr-0047)). How
to use them, and the file formats, are in
[operations.md](operations.md#mutual-funds-loaded-by-hand). Neither is in the nightly, and
neither makes a request.

| | |
|---|---|
| Which funds | Prices: `ref.manual_fund` (`fafnir fund add`). Splits: any fund or ETF. |
| Writes | `core.daily_price` and `core.corporate_action` with `source = 'operator'`, `core.adjustment_factor`; `core.fund_mix` and its weights. One `operator` run in `ops.ingestion_run` a file (`fund-prices`, `fund-mix`), with its name, SHA-256 and what it did. |
| Checks | Everything before anything is written, and one transaction. A NAV must be positive, on a session of the fund's calendar, not in the future, given once and in cents. No split may add up to more than 101%. |
| Again | An unchanged row is passed over. A changed NAV or distribution is refused without `--revise`, and a vendor's is never changed. A changed split is a new version. A date an operator deleted stays deleted. |
| Freshness | Each price load moves `core.security.feed_frozen_on` to the last NAV, so the freshness check asks nothing of the fund (ADR 0020). |

## Fund holdings from Form N-PORT

`fafnir ingest holdings --quarter YYYYQn` loads what the followed funds held, from the
reports they file with the SEC ([ADR 0045](adr/0045-fund-holdings-from-nport.md),
[data dictionary](data_dictionary.md#fund-holdings-migration-0076-adr-0045)). It is
run by hand, one quarter of filings at a time; it is not in the nightly. How to run
the first quarter is in [operations.md](operations.md#fund-holdings).

| | |
|---|---|
| Source | EDGAR's public files, through the classification loader's client and its request limit: the quarter's form index, the header of every `NPORT-P` and `NPORT-P/A` filing of the followed funds' trusts, and `primary_doc.xml` of the followed funds' own. |
| Which funds | `ref.holdings_fund`: `fafnir holdings funds add\|remove\|list`. A fund that files no N-PORT is listed with the reason and never looked for. |
| Which quarter | The quarter the report was **filed** in. Each fund files one public report a quarter, for the last month of its own fiscal quarter, so one filing quarter holds one report per fund with different report dates. |
| Target | `landing.nport_filing`, then `core.fund_identity`, `core.fund_report`, `core.fund_holding` and `core.issuer_identifier` |
| Idempotent | A filing already landed or loaded is not read again. A run that stopped is finished by running the quarter again. `--rebuild` writes every report again from the landed documents and reads nothing from EDGAR. |
| Lineage | `ops.ingestion_run` (`source = 'edgar'`, `endpoint = 'nport'`), its counts in `params.result`. No watermark: a quarter is named. |
| Validation | A header with no acceptance time, or naming more than one fund, is refused; so is a report whose amounts do not read, that lists no position, or that names another fund than its header. A refused filing is counted (the run is `partial`), and its document is kept. |

**Which security, which issuer.** A position is matched to a security by CUSIP, then
ISIN, then the CUSIPs Sharadar lists, and kept unmatched otherwise. Its issuer is
the security's CIK, else its LEI's, else that of its CUSIP's first six characters. A
company's share classes and bonds therefore add up under one `issuer_key`.
Derivatives are matched to neither.

The command exits 0 when it finished, 1 on a refusal, and 75 when EDGAR could not be
reached. Filings EDGAR did not answer for are listed as `unanswered`.

## Short interest from FINRA

`fafnir ingest short-interest` archives FINRA's equity short interest: the shares held
short in each security, as its members report them twice a month (factor library
[FL-0](plans/factor-library-roadmap.md#fl-0-start-now-items), migration 0077,
[data dictionary](data_dictionary.md#short-interest-migration-0077)). It is neither
vendor's step: every night runs it.

| | |
|---|---|
| Source | `https://cdn.finra.org/equity/otcmarket/biweekly/shrtYYYYMMDD.csv`, one public file per settlement date (`fafnir.sources.finra`). No key. |
| Target | `landing.short_interest_file` (the file itself, gzipped) and `landing.short_interest` (its rows) |
| Window | The settlement dates `mart.fn_short_interest_schedule` gives. Nightly: those of the last 370 days not held, and again those published in the last 45, in case FINRA replaced one (a conditional request, so an unchanged file is not downloaded). An empty archive, or `--backfill`: every one from 2017-12-29, the first FINRA served on 2026-12-31. `--since D`: from a date. |
| Idempotent | A file held is not stored again. A file FINRA replaced is a second version; the first stays. |
| Lineage | `ops.ingestion_run` (`source = 'finra'`, `endpoint = 'short-interest'`): `params.outcomes` counts the dates stored, replaced, unchanged, not found and failed. `ops.load_watermark('finra', 'short-interest', 0)` is the latest settlement date held. |
| Validation | A file without FINRA's columns, with no readable row, or describing another date than its name is refused whole. A row that cannot be read is left out, with one `short_interest_rejected` flag per file; it stays in the stored file. |

**Published, not settled.** A position is dated by the day it became public:

- `scheduled`: the seventh session after the settlement date, FINRA's published
  schedule. The usual case. FINRA shows the figures that day and uploads the file up to
  a week after, on a Monday, so the day the file was first seen is not the day it was
  published;
- `observed`: the load's date (US Eastern), for a file a nightly first saw more than ten
  days after its scheduled day, and for one that replaces a file already held.

`--from-dir DIR` reads files saved earlier (`shrtYYYYMMDD.csv` or `.csv.gz`, checked
against a `manifest.csv` when there is one) for dates FINRA no longer serves. It never
adds a second version of a date already held. `--dry-run` downloads and reads the
files and writes nothing.

One file failing does not stop the others. The command exits 0 when none failed, 1 when
one did, and 75 when every failure was FINRA being unreachable. A date FINRA has no file
for is not a failure; `short_interest_missing` flags one more than ten days late. In
`daily_update.sh` it is an upkeep step.

## Order of operations (daily)

In Sharadar mode, production's since the cutover:

```
ensure-horizon → ingest sharadar → ingest fundamentals
  → [fmp_secondary] ingest tracked, prices, actions --allow-secondary → adjust --changed
  → ingest rates → ingest tips → ingest indicators → ingest tips-estimates
  → ingest classification --nightly → ingest short-interest → db refresh-marts → status
```

then, as its own job after the load, `dq run` (`fafnir-dq`). `ingest sharadar`
reconciles the universe (its steps 3 and 4) before it writes a bar (step 5), so
prices run against what is trading today, and the actions follow the bars. FMP mode,
a fresh install's default and the rollback, keeps FMP's own order:
[FMP's nightly order](#fmps-nightly-order).

## Watermarks and the endpoint string

`ops.load_watermark` is keyed on `(source, endpoint, security_id)`, so the endpoint
path is part of ingestion state, not just a URL. Changing it retires every existing
watermark and makes each symbol look new — which on an incremental run means an
unbounded request, and an unbounded request is capped at 5000 bars (~19.8 years).

`load_prices` therefore refuses to run incrementally when watermarks exist only
under the retired `historical-price-eod/full` endpoint, directing the operator to a
re-backfill instead. If you ever change a loader's endpoint again, plan the
watermark migration at the same time.

The `security_id` half of that key carries meaning too. It is `0` by default, and
migration 0004 comments that as "whole-endpoint (non per-symbol)" — a watermark for a
feed that is not fetched one security at a time. Corporate actions use both halves:

| Key | Means |
|---|---|
| `('fmp', 'corporate-actions', <id>)` | this security's full history has been pulled |
| `('fmp', 'corporate-actions-calendar', 0)` | the market-wide calendar has been read through this date |
| `('sharadar', 'SF1:<dimension>', <id>)` | the latest `reportperiod` of this SF1 dimension (ARQ, ARY, MRQ, MRY) applied to this security (#90) |
| `('edgar', 'filing-headers', 0)` | EDGAR's quarterly indexes and their headers have been read whole through this quarter's last day |
| `('edgar', 'daily-index', 0)` | EDGAR's daily indexes have been read through this date |
| `('finra', 'short-interest', 0)` | the latest settlement date whose short interest file is held |

The per-security row is a *presence* flag as much as a date — its absence is what puts
a newly minted security on the full-history path — so it is stamped with the run date
rather than the security's last ex-date.

## Legacy / secondary vendor: FMP

FMP built the warehouse, and its loaders still run in two cases:

- **As the secondary vendor**, in Sharadar mode while `[general] fmp_secondary` is
  true: `ingest tracked`, `prices` and `actions` with `--allow-secondary`, for what FMP
  alone still feeds (`repo.fmp_fed`: the funds and the securities with no Sharadar
  link). Its universe sweeps (`symbol-changes`, `securities`, `delisted`) do not run,
  and the CLI refuses every FMP loader in Sharadar mode without the flag. With the
  flag false, the night marks what FMP alone fed as frozen (`security freeze
  --unfed`, ADR 0020): no vendor reaches it, so it is not stale.
- **As the whole night**, in FMP mode. A fresh install starts there:
  `primary_price_vendor = "fmp"` is the default, and live securities are minted from
  FMP's screener ([install_hetzner.md](install_hetzner.md)). A rollback returns to it
  ([operations.md](operations.md#rollback-how)).

### Respecting FMP limits (Professional plan)

The source client (`fafnir/sources/fmp.py`) throttles **proactively** to
`request_rate_per_min` (default 280, under the ~300/min ceiling), backs off with
exponential delay + jitter on HTTP 429 and 5xx, retries transient failures, and
**meters bytes** so bandwidth can be tracked against the 50 GB/month budget
(`ops.ingestion_run.bytes_downloaded`). Prefer comma-separated batch pulls where
an endpoint supports them.

### Endpoint → table map

All endpoints are on the `stable/` base, matching what is already proven against
the Professional plan in the original `duk`.

| Loader | FMP endpoint | Target table(s) | Natural key |
|---|---|---|---|
| `ingest securities` | `company-screener` (`stock-list`, `etf-list` for the unfiltered universes) | `core.security`, `core.symbol_xref` | (source, primary_symbol, exchange) |
| `ingest securities --enrich` | `profile` | `core.security`, `core.company_profile` | security_id |
| `ingest tracked` | `profile` | `core.security`, `core.symbol_xref`, `core.company_profile` | (source, primary_symbol) |
| `ingest symbol-changes` | `symbol-change` | `core.security`, `core.symbol_xref`, `core.symbol_change` | (source, old_symbol, new_symbol, change_date) |
| `ingest delisted` | `delisted-companies` | `core.security`, `core.symbol_xref` | security_id |
| `ingest prices` | `historical-price-eod/non-split-adjusted` | `core.daily_price` | (security_id, trade_date) |
| `ingest actions` | `splits`, `dividends`; `splits-calendar`, `dividends-calendar` | `core.corporate_action` | (security_id, action_type, ex_date) |
| `adjust` | (derived) | `core.adjustment_factor` | (security_id, effective_date) |

> **Verify before the first production backfill:** the `symbol-change` payload
> field names (`date`, `oldSymbol`, `newSymbol`, `companyName`) and the
> `splits` / `dividends` stable field names (`numerator`/`denominator`, `dividend`/`adjDividend`) should
> be confirmed against a live response for a known symbol (e.g. AAPL). The loader
> already tolerates the common alternates; the endpoint paths are centralized as
> constants in `FMPClient` for a one-line correction.

### The declared universe (mutual funds)

`ingest securities` builds a **discovered** universe: it re-reads `company-screener`
per venue and keeps what carries a US exchange. An open-end mutual fund has no venue
— it is struck at NAV once a day rather than traded — so it is not in the screener at
all, and nothing the nightly job does will ever mint it.

`ref.tracked_symbol` is the **declared** universe: the operator's list of symbols the
security master must hold anyway. `ingest tracked` turns each declaration into a
`security_id` via one `profile` request, and from that point nothing downstream knows
the difference — prices, actions, factors, marts and `duk` all key off
`core.security`.

```bash
fafnir source probe-fund VFIAX          # FIRST: is the NAV series raw? (3 requests)
fafnir track add VFIAX --note "core US equity sleeve"
fafnir ingest tracked --allow-secondary                 # mints it; also runs nightly
fafnir ingest prices --symbols VFIAX --allow-secondary  # no watermark yet -> full history
fafnir ingest actions --symbols VFIAX --allow-secondary && fafnir adjust
duk ph VFIAX --adj -S db
```

Order in the nightly job is `securities → tracked → delisted`. Tracked runs *after*
the security master because both write through `repo.upsert_security` on the same
conflict key: going second is what makes the declared `asset_type` and venue the ones
that stand for a symbol that appears in both universes.

Three things follow from the fund grain, and each is handled where it arises:

- **NAV bars.** A fund payload carries a close and either no open/high/low or
  synthetic ones. On a **NAV strike** — a NAV-priced security's bar with no volume —
  `_validate_bar` builds `open = high = low = close` from the close and ignores the
  vendor's open/high/low even when they are present. FMP fills them with a
  distribution-adjusted NAV while the close carries the raw one, and reading them
  quarantined 3,773 of TDEAX's 4,712 bars as cross-field violations. The close itself
  is never synthesized and still faces every check, so a zero, sub-resolution or
  out-of-range close quarantines on any asset type; a fund bar *with* volume (a
  closed-end fund) is read as a session, keeping only the older allowance that an
  absent open/high/low stands in as the close.

  **Which securities are NAV-priced** is `_is_nav_priced`: `asset_type` in
  `NAV_ASSET_TYPES`, or `is_fund` on anything whose `asset_type` is not in
  `SESSION_TRADED_ASSET_TYPES` (`etf` — an ETF prints a session close however the
  vendor labels it). `asset_type` alone was not enough: the screener stores every
  fund as `equity` with `is_fund`, so a rule keyed on `asset_type` matched nothing.
- **Evening NAV.** Fund NAV is struck at 4pm ET and posted that evening, later than
  equity EOD, so a nightly run timed for equities finds funds a day behind.
  `check_freshness` calls a security stale once it is missing
  `STALE_MIN_SESSIONS_BEHIND` (2) open sessions counting the market's latest, and
  gives a NAV-priced one `NAV_LAG_TRADING_DAYS` (1) more — three in total, measured
  in sessions off the calendar so a Monday run does not count the weekend as
  lateness. Two is the base because one was met by FMP's own publishing lag on thin
  names: it wrote about 300 self-clearing flags a night. The check reads
  NAV-pricing the same way the loader does, through `NAV_PRICED_PREDICATE`, and a
  test pins the two constants together. `dq recheck` negates the same CTEs, so a
  flag written under an older threshold clears on the next recheck.
- **A security its vendor delivers late** (#285). Some thin Sharadar ETFs take
  their bars days late, so both fixed thresholds read a late bar as a missing one,
  and the flag reopened each time the next bar was late. Each security's own
  delivery lag, measured from its bars (`delivery_lag_ctes` in `fafnir.dq.checks`):
  a bar's lag is the open sessions from its trade date to the day it was loaded,
  and over its last 20 bars from the last 90 days the 90th percentile, less the
  on-time session, is its allowance, at most 8 sessions. Bars loaded more than 20
  sessions late (a backfill) or with more than 5 of the window on one day (a
  history load) do not count. `check_freshness` adds the allowance to the
  threshold, at most `STALE_MAX_SESSIONS_BEHIND` (10) sessions in all, and
  `check_gaps` waits until a missing session is older than it. Both flags carry it
  as `detail.delivery_lag_sessions`, and `dq recheck` reads the same CTEs.
- **Distributions.** Income dividends and capital-gain distributions both drop NAV by
  the distributed amount on the ex-date — arithmetically identical to a cash dividend
  — so they load as `action_type = 'dividend'`. No new action type, no change to the
  adjustment math, no change to the mart view.

**`fafnir source probe-fund <SYMBOL>` before declaring any fund.** ADR 0001 and 0004
rest on the price feed being genuinely unadjusted, and that is verified for equities,
not for funds. The probe measures NAV across the *largest* distribution on record
(biggest, not most recent — only a large one clears that day's market move):

| Verdict | Means | Do |
|---|---|---|
| `nav_raw_confirmed` | NAV fell by about the distribution | Declare the fund; the design works as written. |
| `nav_already_adjusted` | NAV did not fall at all | **Stop.** The feed has reinvested distributions; loading them as corporate actions would adjust every one twice. |
| `ratio_mismatch` | NAV moved, but by neither the distribution nor nothing | Investigate — the distribution record or the NAV series is not what it claims. |
| `no_price_history` | The endpoint serves no bars for this symbol | Widen `--window`; if still empty, this feed cannot price the fund. |
| `inconclusive` | No distribution, or none material enough to separate the two | Probe a fund with a December capital gain. |

The command exits non-zero on anything but a pass or `inconclusive`, so it can gate a
script. It costs 3 requests and writes nothing.

**Retiring a fund.** The delisted feed's rows for funds carry a venue the sweep
does not read, so it cannot reach them. (The recorded `MUTF` venue is not what keeps
them out: the sweep filters on the feed's venue, not the security's.) `fafnir track rm VFIAX` stops
the pulls; `fafnir track rm VFIAX --closed 2027-03-31` also retires the security the
ordinary way — `delisted_date` stamped, ticker period closed, every bar retained. Use
`--closed` when the fund actually closed or merged: an untracked-but-active security
is flagged stale by `dq run` every night.

### Why the *unadjusted* price endpoint

`core.daily_price` is defined as raw, and `core.adjustment_factor` is the only
adjustment fafnir applies. Most FMP price payloads are adjusted before they arrive,
so the endpoint choice is load-bearing:

| Endpoint / field | Adjusted for |
|---|---|
| `historical-price-eod/full` → `close` | splits |
| `historical-price-eod/full` → `adjClose` | splits **and** dividends |
| `historical-price-eod/dividend-adjusted` | splits and dividends |
| **`historical-price-eod/non-split-adjusted`** | **nothing — prices as traded** |

Loading a pre-adjusted series adjusts it twice. AAPL has split 112:1 cumulatively
since 1990, so its true 1990-01-02 close of ~$39.20 arrives from `.../full` as
~$0.35; storing that as raw and applying the 1/112 factor again yields ~$0.003. The
symptom only appears on symbols that have split, and only in deep history.

Two details follow from the endpoint choice:

- The unadjusted payload names its OHLC fields `adjOpen`/`adjHigh`/`adjLow`/
  `adjClose`. That prefix is FMP's naming convention on this family of endpoints,
  **not** a second adjustment. The loader accepts either spelling (preferring the
  unprefixed one) and lands the payload verbatim.
- Dividends are taken from the as-declared `dividend` field, not the restated
  `adjDividend`, so the dividend and the raw prior close it divides into are quoted
  in the same share terms.
- Volume is taken from `unadjustedVolume` where a payload offers it, else `volume`.
  Volume back-adjusts the *opposite* way to price — a split multiplies pre-split
  share counts — so an already-adjusted volume would be inflated by the split ratio
  squared rather than collapsed, with no vanish-to-zero tell and no DQ check to catch
  it. `fafnir source probe-prices` reports a separate volume verdict; see
  [backfill.md](backfill.md#volume-is-checked-separately) for the case the two feeds
  cannot decide on their own.

Full rationale and the migration consequences: [adr/0004](adr/0004-unadjusted-price-feed.md).

### What FMP restates, and the guard

The nightly price load re-reads the last `overlap_days` (5) sessions of every
symbol, to pick up late corrections. FMP's first print of a bar is usually right;
what it serves on a later read of the same date often is not. Between 2026-09-16 and
10-14, the re-read replaced first prints with:

- **another instrument's prices**: one fund's history became another's level from
  one night to the next (a ~11 first print re-served at ~58; a ~26 one at 0.07), every
  night, in both directions;
- **a split's scale, before the split**: four sessions re-served at x6 the day after
  a 1:6 reverse split went ex, and five at x50 the week before a 1:50 -- prices only,
  the volumes within 8% of the first prints;
- **a phantom split's scale**: two sessions at a 2:1 scale FMP took from a warrant
  dividend it had recorded as a split.

An operator re-fetch (`ingest prices --symbols S --from D --to D`) repaired those --
and one of them returned the prices right and the volume x50, at the same time.

So a **nightly** load (no `--from`) never overwrites a stored bar by more than
`[prices] restatement_max_ratio` (close, default 1.25) or
`restatement_max_volume_ratio` (volume, default 3), either direction. It keeps the
stored bar and writes `price_restatement_conflict` -- once per open `(symbol,
date)`, with the stored OHLCV and the run that stored it, the incoming OHLCV, both
ratios and any split on file within 30 days. The date still counts as loaded, so the
watermark moves past it. A zero volume on either side is no ratio and restates
nothing.

**A round lot is not a restatement** (G7). FMP re-reads an odd-lot-only day as 100
shares: on 2026-10-16, 87 of the guard's 103 conflicts were a first print of 3 to 33
shares re-read as exactly 100 at the same OHLC, and outside sources agree with the
first print. So a volume difference where both sides are at or below `[prices]
restatement_min_volume` (default 100) is never a conflict, on a nightly load or a
re-fetch. The re-read's prices are judged as usual, and the bar is written with the
stored volume; the run counts each in `params.restatement_odd_lot_kept`. A revision
where either side is above the floor (109 -> 21, 11 -> 331) is judged by the ratio as
before.

An **explicit** re-fetch (`--from`) overwrites FMP's own bars, as before, and:
- prints every bar it restated beyond the thresholds, close and volume, old -> new
  (the table that would have shown the x50 volume on the spot);
- records them in its run's `params.restated` (the first 500) and
  `params.restated_count`;
- resolves the open `price_restatement_conflict` on every date it wrote, with
  `operator re-fetch, run N` and the old and new values.

The guard's cost is deliberate. Sometimes the first print is the wrong one (the
phantom-scale bars above; a 0.07 first print later served as 25.52): the guard keeps
it and raises a conflict rather than accept the vendor's correction. A blocked
correction is visible and costs one re-fetch; a silently stored wrong-instrument
restatement cost weeks. There is no "consistent with the neighbours" tie-break: on a
series whose stored history is already the wrong instrument it would accept the
wrong re-read and refuse the right first print. The playbook probes the vendor and
re-fetches the side that is right.

**A new bar at a split's scale.** A bar with no stored copy has nothing to protect,
so the guard above cannot apply. When it is dated within 30 days before a split on
file, its close is the last stored close times the split's price factor (x50 for a
1:50, x0.5 for a 2:1) within 10%, and its volume is within 25% of the 20-session
median times the inverse factor or times one (FMP has served both shapes), it is
quarantined as `price_split_scale_mismatch`: not stored, and holding the watermark
like any quarantine. Splits nearer 1:1 than 3:2 are not judged: a 5:4 split's
factor is inside an ordinary day's range.

**One split on file twice.** `fafnir adjust` flags two splits of one ratio within ten
sessions as `split_duplicate_suspect`, naming the one the raw closes move across
(GLE's 1:10 sat on 10-07 and 10-08, and adjusted prices were x100 before the earlier
date; NXGL's 1:20 on 10-09 and 10-12). Delete the other with `actions delete`, after
`source probe-prices` on the bar before each ex-date shows which one the
split-adjusted feed applies.

**Symbols FMP stopped serving.** `fafnir source vendor-gaps` lists live securities
whose newest payload was an open-ended request that returned nothing after their
last bar, while 95% of their venue moved on and the delisted feed does not name
them. On 2026-10-14 that was ten securities that traded every day (last bars 09-29
to 10-08). The list is for an FMP ticket; their `stale` flags stay open. The
delisting sweep lands its payload (from v1.5.0) so the report can check it.

**A declared ticker over a delisted row.** `ingest tracked` mints nothing for a
declared ticker whose vendor profile names a delisted security (same CUSIP, or the
same normalised name): it flags `tracked_symbol_delisted` instead. BURU was declared
while its only row was delisted, and every night a new row was minted and stamped
delisted by the sweep. `track add` refuses such a ticker unless `--allow-delisted`.

### Corporate actions

`ingest actions` has three modes, set by `[general] actions_mode` and overridable per
run with `--mode`.

| Mode | Requests per night | What it does |
|---|---|---|
| `symbol` | ~2 × active universe | Full split + dividend history for every security. |
| `calendar` | ~4 + first-loads | One market-wide sweep since the watermark. |
| `auto` | ~4 + first-loads + funds | `calendar`, plus per-symbol for what it cannot cover. |

**Why a watermark alone was not the fix.** The price watermark works because
`historical-price-eod` takes `from`/`to`: the request count is one per symbol either
way, and the watermark shrinks the payload. Corporate actions invert that — the payload
is tiny and the request count is the cost, so narrowing 42,800 small payloads still
costs 42,800 requests. The natural grain of "what happened since I last looked?" is the
date, not the security, which is what the calendar endpoints are. See
[adr/0007](adr/0007-incremental-corporate-actions.md).

Four things follow, and each is handled where it arises:

- **A future ex-date is never stored.** Both the calendar and the per-symbol
  `dividends` endpoint return dividends that have been *declared* and have not gone ex.
  Storing one would give the security an `adjustment_factor` whose `effective_date` is
  in the future, and the adjusted view applies to a price at date *t* the factor at the
  smallest `effective_date` greater than *t* — so today's close would be back-adjusted
  for a dividend that has not happened. The window stops at today and the transform
  drops anything past it.
- **No watermark → full history, once.** A security minted last night has nothing for
  the sweep's window to add to, so it gets the per-symbol pull on the run that mints it
  — the same rule the price loader uses. The watermark is stamped with the run date,
  not the last ex-date, or a security that has never paid anything would never get one.
- **Funds stay per-symbol.** A declared fund has no listing venue (ADR 0006), so an
  exchange calendar is not assumed to carry its distributions. A few dozen requests a
  night is cheap next to a coverage gap.
- **Delisted securities are skipped**, as they are for prices: a security that stopped
  trading can never have another corporate action. `--include-inactive` for backfills.

**The calendars have two limits and only one is documented.** The documented one is
the 3-month span between `from` and `to`. The one that actually bites is a **4000-row
ceiling per response, which drops the oldest rows to fit** and says nothing about it —
a 30-day request measured on 2026-08-30 came back holding 8 days. `limit` does not
lift it; `page` walks backwards through the rows, so `_actions_calendar` pages each
slice until a short page. Density swings ~2.5× over the year (ex-dates cluster at
quarter-ends), which is why this is paged rather than chunked to some day count: a
count tuned for August loses data in June, silently. This is the same failure mode
`historical-price-eod` has — see ADR 0007's postscript, and the `eod_raw` warning that
`_actions_calendar` originally lacked.

**`fafnir source probe-actions` before switching to `auto`.** The sweep is only sound
if the calendar carries the same events the per-symbol feeds do, and if it does not the
failure is silent — a missing dividend is not an error, it is an adjusted series that is
quietly wrong. The probe pulls a sample both ways and diffs them:

| Verdict | Means | Do |
|---|---|---|
| `calendar_complete` | every event matched | Set `actions_mode = "auto"`. |
| `calendar_incomplete` | the calendar omits events | **Stop.** Keep `symbol` for that asset type. |
| `calendar_truncated` | every miss predates the earliest row returned | A client paging fault, not a vendor gap. Fix and re-probe; conclude nothing about coverage. |
| `field_mismatch` | same ex-dates, different values | Fix the transform, re-probe. |
| `no_events` | nothing went ex in the window | Widen `--days`, or probe a payer. |

Costs `2 + 2N` requests and writes nothing; exits non-zero on anything but a pass.

**The reconciliation is the safety net.** Each night `actions_reconcile_buckets`
(default 30) means 1/30th of the universe is re-pulled the old way and diffed against
what is stored — every security checked monthly, at ~1.3% of a full refresh. A
difference is repaired *and* raised as `corporate_action_drift`, so a vendor coverage
gap surfaces on a schedule rather than when someone eventually notices a wrong price.
Only ex-dates older than `actions_overlap_days` are judged: the two feeds do not update
in lockstep, and flagging inside that window would file a row for every security that
just went ex, every night.

The drift detail separates four kinds. `missing_from_calendar` is an event the sweep
never saw; `amended` is one whose values moved; `withdrawn_by_source` is a stored
event the feed no longer carries — **reported and kept**, because the feed drops real
events too, and a loader that deleted on every disagreement would be trusting the
vendor on its worst day. TLT's July distribution vanished from its per-symbol payload
while the warehouse held it correctly.

Only FMP's own rows are compared. A row another party wrote is left out of both
sides: an `operator` row exists because the feed has that event wrong or missing,
and a `sharadar` row because the feed never carried it (the gap-fill adds an action
only where no other source has one within 7 days). Comparing either would report it
as withdrawn on every rotation, in a check no sweep may close, and could pair a
Sharadar dividend with an FMP date and delete it as a re-dated copy.

`redated` is the one exception, and the only place the reconciliation deletes.
When the calendar sweep and the per-symbol feed date one distribution differently,
the upsert stores the feed's date and keeps the sweep's, so the dividend sits in
the factor chain twice and no actions mode would ever remove it: PRGMX carried
August 2026 on both 08-31 (0.023823) and 08-28 (0.0238). A settled stored dividend
the feed no longer carries is treated as a re-dated copy only when the feed carries
**exactly one** dividend within `REDATE_WINDOW_DAYS` (5) whose amount agrees within
`REDATE_AMOUNT_TOLERANCE` (1%). Exactly one, not the nearest of several: a fund
accruing daily has a matching neighbour on either side of any dividend the feed
happens to drop, and picking the nearest would delete a real distribution. Two
candidates decline, and the row stays withdrawn. A match is deleted through
`repository.delete_corporate_action` and the security's factors are recomputed
inline — a delete leaves no row stamped with the run, so `adjust --changed` cannot
see it.

### Keeping the universe in scope

The security master is **upkeep, not just build**. `scripts/daily_update.sh` runs
the three universe steps before any market data is pulled, and their order is the
whole design:

```
symbol-changes  →  securities  →  delisted  →  prices ...
   (renames)       (new listings)  (exits)
```

**New listings.** `ingest securities` re-reads the screener nightly, so an IPO, a
spin-off or a new ETF enters scope on its listing day. The upsert mints a
`security_id`; because that security has no `ops.load_watermark` row, the price step
in the same run starts its window at `backfill_start` and pulls the symbol's whole
history (§*Watermarks*). Nothing has to be scheduled per security. The loader
reports which tickers were new — `Loaded 21412 securities (3 new)` — so the nightly
log distinguishes a refresh from an arrival.

`backfill_start` is not decoration. Asking FMP with no start date is not "the whole
history": the vendor applies its own default window of about five years. Every
security that entered the universe after the initial backfill therefore got a
truncated first load — GBF, DDI and MRT hold bars only from 2021 — and each
dividend older than that raised a `dividend_no_prior_close` flag with no price
behind it. `fafnir ingest prices` passes `date(calendar_start_year, 1, 1)`, so the
first load asks for the window the operator configured. An explicit `--from` still
wins, and a security with a watermark still resumes from it less the overlap. This
does not repair a history already truncated; that needs an explicit re-backfill.

**Exchange test issues.** Venues keep synthetic securities trading in production so
member firms can exercise order routing, and the screener serves them like any
listing — ZXZZT ("SuperMontage TEST") sat here as an active security with 4,400
synthetic bars and 2,286 outlier flags. `is_exchange_test_issue` skips an entry
whose symbol matches Nasdaq's `^Z[A-Z]ZZT$` or whose name carries the word TEST
*together with* a venue's name (both words, so "Test Systems Inc." is a company).
Skipped entries are neither written nor flagged, and are counted in
`SecurityLoadResult.skipped_test_issues`. A row already minted for one stays until
an operator removes it.

A venue transfer (NYSE → NASDAQ) is *not* a new listing and does not fork the
security: the exchange is an attribute of the listing, not part of identity, so the
transfer updates the company that already holds the history (0012). Because that
keys a listed security on `(source, symbol)` alone, each security-master update is
checked for **company-name drift** — a name changing into something unrelated while
the ticker stays put is what a violated identity assumption would look like. It
raises an advisory `security_company_name_drift` flag and stores the row anyway;
see [operations.md](operations.md#monitoring).

**Renames.** A rename reaches the screener as nothing more than a new ticker, and
that is the trap: no active row matches `(fmp, 'META', 'NASDAQ')`, so the upsert
mints a *second* `security_id` and the company's bars, corporate actions and price
watermark stay stranded on the FB row — which no delisting sweep will ever close,
because a rename is not a delisting, and which is re-polled every night for bars
that will never come. `ingest symbol-changes` therefore runs **first**, and applies
the rename to the security that already exists:

- the old ticker's `core.symbol_xref` period is closed the day before the change;
- a new period opens for the new ticker against the **same** `security_id`;
- `core.security.primary_symbol` moves across.

One company stays one entity: joins, watermarks and backtests are unaffected, and
`duk ph FB` still resolves — the old ticker falls through to its closed xref period
once no live security claims it (see `resolve_security_id`).

Every observed rename fafnir tracks is recorded in `core.symbol_change`, which is
what makes the nightly sweep idempotent (the same tail is re-read every night) and
what turns a rename that *cannot* be applied into durable evidence:

| status | meaning |
|---|---|
| `applied` | carried onto an existing `security_id` (terminal) |
| `conflict` | the new ticker already belongs to another **listed** security that carries history — a human decides; retried every sweep |
| `ignored` | the old ticker belongs to a delisted issuer, so this is ticker *reuse*, not a rename (0009 already handles it) |

A `conflict` is retried on every sweep because the obstruction can clear itself: the
duplicate that blocked it is merged away, or the old ticker's holder is marked
delisted. When a retry succeeds, the `symbol_change_conflict` flag describing the
conflict stops being true, so the applied branch **closes it in the same unit of
work as the rename**, resolved as `fafnir`, matched on the `(old, new)` record_key
the flag was written with. Nothing else could: the sweep skips a terminal row for
good afterwards, `security merge-rename` refuses once the old ticker is retired,
`dismiss-rename` would record something false (the rename is real), and `dq recheck`
never touches a `NEVER_AUTO_RESOLVE` check. MAPP→MATR sat open for nine days after
its retry applied. The terminal-skip path closes leftovers from before this
existed — that skip is the only place the sweep sees such a row again — and
dismissed and ignored rows are left exactly as they are. The count is reported as
`conflicts_closed`.

A rename for a ticker fafnir does not track is counted and dropped, not recorded:
the feed is global across every venue, and the audit table is not a copy of it.

The vendor keeps listing the *old* ticker on the screener for weeks after a rename,
and nothing in `core.security` holds it any more: the security moved, and nothing
was delisted. So an applied rename also retires its old ticker for the
security-master load. `repo.renamed_away_securities` offers every name the echo is
known to carry: the security's name before the rename (`detail.old_company_name`,
recorded by the sweep and by `merge-rename`), any name a `security merge` recorded
from a re-minted echo (`detail.echo_names`), the security's current name and the
feed's. `is_retired_listing` weighs the screener entry against them with the same
strict normalised-name test it uses for delisted rows. A matching entry is skipped
and logged as `<OLD> (renamed <NEW>)`. A different issuer taking the freed ticker
still lists.

If the security master ran before the rename was known and minted the new ticker as
its own row, the sweep folds that duplicate back in — but only when it is still
empty (no bars, no actions, no factors). That fold is the one place a loader deletes
a security; retention exists so history is never lost, and a stub has none. (An
operator can too: `security merge` folds a duplicate by hand, and `security
descope` removes an instrument kind taken out of scope.) A
duplicate that *has* accumulated history is a `conflict` instead: merging two price
histories is not a decision a loader should make silently.

### FMP's nightly order

```
ensure-partitions → symbol-changes → securities → delisted →
prices → vendor link --new → actions → adjust --changed → refresh-marts
```

then, as its own job after the load, `dq run` (`fafnir-dq`).

The universe is reconciled before any data is pulled, so prices run against what is
actually trading today. `ingest delisted` keeps its place and its behaviour, with
one correction the rename step forces: it resolves a feed row through
`active_security_for_symbol`, not `resolve_security_id`. The read path deliberately
falls back to a ticker a company used to trade under, and a delisted feed reports
retired tickers -- so resolving that way would let a row for the retired `FB` stamp
a one-way delisting on the live `META` security.

Resolving to the security *currently* trading under a ticker is necessary and not
sufficient, because a ticker outlives its issuer: FMP's list still carries the 2018
delisting of an earlier CMDT, and applied by ticker it landed on the PIMCO fund
trading as CMDT today. That fund left the active universe, the next security-master
load minted it a second row, and the ticker forked — four of the six
`security_duplicate_identity` flags left open after the 2026-09-10 cleanup, none of
which any command could fold. `mark_delisted` is one-way, so before it runs the
loader reads the security's own bar span and **declines** a delisting that precedes
the first bar (it describes an earlier holder) or that the security kept printing
bars more than `TRADED_AFTER_GRACE_DAYS` (30) past. The grace covers the normal lag
between a delisting and the feed reporting it. A security with no bars contradicts
nothing and is marked as before.

That bar test cannot catch a **venue transfer**: once a security is marked, the
price step stops loading it, so the bars after the delisting never arrive. ET and
five others moved from the NYSE to the Texas Stock Exchange (TXSE) on 2026-10-05,
and the sweep stamped all six from FMP's delisted feed. FMP's profile was no help:
it went on calling ET inactive on the NYSE. Its price feed was, so the sweep now
asks it ([ADR 0014](adr/0014-venue-transfer-is-not-a-delisting.md)):

- **A recent delisting** is checked first: one within 60 days, with the last
  stored bar within 10 sessions of the date. The sweep fetches the security's bars
  from about 10 sessions before the date, one request. A bar strictly after the
  date declines the record and flags it `security_delisting_contradicted` for an
  operator to decide: `security venue-transfer` if it moved, `security delist` if
  it left scope (a move to OTC keeps printing bars too). A bar *on* the date is
  not enough, because FMP's `delistedDate` is often the last trading day.
- **A record that flag already names** is declined without asking. That covers an
  accepted flag (an operator recorded the move) and an open one (still undecided),
  so an undecided record is never stamped by default.

The run's `params` record `declined` per reason and `prices_requested`.
`rows_quarantined`, which marks the run `partial`, counts every decline that wants
a look, but not `known_transfer`, the expected echo of a move already recorded.

The same move froze these securities a second way: the nightly `ingest securities`
copies the vendor's `isActivelyTrading` onto every listed row, and FMP called them
inactive. So the nightly price and corporate-action universes are "listed, and
either actively trading or with a bar in the last 30 days", not
`is_actively_trading` alone. A venue recorded by `security venue-transfer` is an
override (migration 0027) that the upsert keeps, with the row's activity, until FMP
names a venue other than the one the security left.

Prices precede actions so dividend adjustment can value against fresh closes.
`scripts/daily_update.sh` encodes this order.

Within `ingest actions` the order matters for the same kind of reason: first-loads,
then the calendar sweep, then the reconciliation. First-loads go first because a
security with no history has nothing for the sweep's window to add to. The
reconciliation goes last so that anything the sweep was going to pick up tonight
already has been — otherwise every event it found would look like drift.
