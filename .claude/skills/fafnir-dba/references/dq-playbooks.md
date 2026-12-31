# DQ playbooks

One entry per `check_name` the codebase actually writes. Read the entry before
resolving anything of that kind.

**Two facts that change how the queue is counted, before any playbook:**

- **`price_*` flags repeat by design** (FMP's; Sharadar's are flagged once, #98).
  FMP's price loader uses `add_dq_flag`, not `add_dq_flag_once`, because each
  detection is itself the signal —
  `count_price_quarantines` counts them to decide when a persistently bad bar has
  held the watermark long enough. Every other check is one row per open condition
  (`add_dq_flag_once`, migrations 0014/0016). Filter `price_*` out before treating
  a count as a count of problems.
- **A quarantined bar holds the watermark.** Up to `MAX_QUARANTINE_HOLDS = 5`
  runs, then the loader steps past it. So a symbol accumulating `price_*` flags is
  usually also a symbol that has **stopped advancing** — check `watermarks`. That
  is the more urgent half and it is invisible in the flag itself.

**The vendor checks** are about the two vendors disagreeing, not the market:

| Check | From | Playbook |
|---|---|---|
| `vendor_xref_unmatched`, `vendor_xref_ambiguous` | `vendor link` | below; operations.md › *Resolving vendor links* |
| `vendor_history_disagrees` | `vendor link` | below: `vendor correct` replaces the bars |
| `vendor_history_overlap` | `vendor overlap` | below |
| `sharadar_split_ratio_mismatch` | `ingest sharadar-prices`, the nightly included | below |
| `symbol_change_conflict`, `security_delisting_contradicted` with `detail.source = 'sharadar'` | `ingest sharadar-universe` (#93) | their own entries below |

What changed when Sharadar became primary (2026-10-22) is in [After the cutover](#after-the-cutover) at the end.

**The statement checks** (SF1, #90 and #102) are their own family: [The fundamentals
flags](#the-fundamentals-flags--statements-from-sf1), before the cutover notes.

---

## Durability: what happens to a flag after you close it

**Read this before choosing how to close anything.** Resolving is not the only
disposition, and for most checks it is the wrong one. Three commands close a flag
and they are not interchangeable:

- **`dq recheck`** re-evaluates a check against its own open flags and closes the
  ones whose condition is no longer true. It is the negation of the check, run by
  the same constants, so what it closes cannot come back. Only the SQL checks the
  table marks support it, plus the `dorq_*` checks by re-running dorq (below); a
  check that is not listed cannot be rechecked at all.
- **`dq accept`** is a terminal disposition for a condition that is real,
  understood, and has no repair. It sets `accepted_at`, and `add_dq_flag_once`
  skips a condition already accepted — so the writer stops re-detecting it. It
  does nothing for a check written through `add_dq_flag` (the `price_*`
  quarantines), which does not consult acceptance.
- **`dq resolve`** records a judgement and frees the condition's slot. **It does
  not stop the writer.** If the condition is still true when the writer next runs,
  the flag comes straight back. That is by design (standing rule 1), and it is why
  a resolve is only ever right where the writer will not re-detect.

| Check | Written by | Written through | A resolve is re-written by | `dq accept` suppresses? | `dq recheck`? |
|---|---|---|---|---|---|
| `gap`, `sparse_coverage`, `outlier`, `stale`, `security_duplicate_identity`, `security_missing_classification` | nightly `dq run` | `dq.checks` | the next `dq run`, if the condition still holds | yes | yes — except `security_duplicate_identity` |
| `balance_sheet_identity`, `cash_flow_tie`, `cash_balance_tie`, `fundamentals_gap`, `fundamentals_stale`, `fundamentals_currency_mismatch`, `fundamentals_coverage`, `fundamentals_ttm_incomplete`, `fundamentals_negative_impossible`, `fundamentals_suspicious_zero`, `fundamentals_implausible_filing_lag`, `fundamentals_ytd_suspect`, `fundamentals_version_chain` | nightly `dq run` | `dq.checks` | the next `dq run`, if the condition still holds | yes | yes: the check's own query, run again (a flag at another severity, or keyed per version, closes) |
| `rate_gap`, `rate_out_of_range`, `rate_stale` | nightly `dq run` | `dq.checks` | the next `dq run`, if the condition still holds | yes | yes |
| `tips_stale` | nightly `dq run` (migration 0078) | `dq.checks` | the next `dq run`, if the condition still holds | yes | yes |
| `tips_rejected` | `ingest tips`, `ingest tips-prices` | `add_dq_flag_once` | the next load, while the source still sends it | yes | no |
| `indicator_release_missed`, `indicator_stale`, `indicator_out_of_range`, `indicator_rebased`, `indicator_vintage_chain`, `indicator_revision_outlier` | nightly `dq run` (migration 0057; EI-5) | `dq.checks` | the next `dq run`, if the condition still holds | yes | yes (the first two on the US Eastern date) |
| `indicator_rejected`, `indicator_metadata_drift` | `ingest indicators`, `indicators backfill` (EI-3) | `add_dq_flag_once` | the next load of that series, while the source still sends it | yes | no |
| `short_interest_missing` | nightly `dq run` (0077) | `dq.checks` | the next `dq run`, while the file is still missing | yes | yes |
| `short_interest_rejected` | `ingest short-interest` | `add_dq_flag_once` | no re-write: a file held is not read again | yes | no |
| `rate_rejected` | `ingest rates` | `add_dq_flag_once` | the next load that reads that date, while FRED still sends the value | yes | no |
| `factor_coverage`, `factor_estu_size`, `factor_standardization`, `factor_industry_constraint`, `factor_index_consistency`, `factor_return_outlier`, `factor_imputation_rate` | nightly `dq run` (a model's stored series, for the models whose runs loaded in the last 7 days); `factor load` (a loaded run's warnings) | `repo.write_factor_flags` (the open/accepted guards) | the next `dq run` within the 7 days, if the condition still holds | yes | **no**: they read Parquet files, not a query; close with `dq resolve` once the corrected run is loaded |
| `factor_store_register`, `factor_run_gap` | nightly `dq run` | `repo.write_factor_flags` | every `dq run` while the condition holds | yes | no: `fafnir factor verify` is the re-check |
| `forecast_bounds`, `forecast_coverage`, `forecast_ewma_floor_boundary`, `forecast_store_register`, `forecast_stale_run`, `forecast_missing_session` | nightly `dq run` (whole); the forecast nightly (its runs' origins, VM-A12) | `repo.write_forecast_flags` | every run while the condition holds | yes | **no**: they read Parquet files; close with `dq resolve` once the corrected run is loaded (`forecast verify` for the register) |
| `forecast_run_gap`, `forecast_pending_age`, `forecast_pending_resolvable` | as above | `dq.checks` (`repo.write_forecast_flags` for the last) | every run while the condition holds | yes | yes |
| `forecast_dorq_*` (`forecast_dorq_bad_print`, `forecast_dorq_out_of_bounds`, `forecast_dorq_non_positive`, `forecast_dorq_scale_shift`, …) | the forecast nightly's `fafnir forecast dq` (dorq on the production models' daily volatility series; `[forecast] dorq_enabled`) | `dorq.ingest` (the open/accepted guards) | a later night that reports it again, from the watermark less five sessions | yes | **no**: `dq resolve` once the corrected run is loaded. Never drawn by the dorq efficacy study or the labels (ADR 0042 §5) |
| `dividend_no_prior_close`, `dividend_exceeds_price`, `dividend_split_basis_suspect`, `adjustment_factor_extreme`, `adjustment_failed` | `adjust` | `add_dq_flag_once` | the next `adjust` of that security | yes | `dividend_no_prior_close` only |
| `dividend_no_drop` | nightly `dq run` (#490) | `dq.checks` | the next `dq run`, if the dividend is still at that ex-date and the close still does not fall by it | yes | yes |
| `market_cap_jump` | nightly `dq run` (#515), the sessions of the last 10 days | `dq.checks` | **no**: a session older than the window is not judged again; a resolve closes it for good | yes | yes: the jump on its session, judged again as the inputs stand |
| `price_scale_collapse` | price loader | `add_dq_flag_once` | a re-read of that bar | yes | no |
| `price_restatement_conflict` | nightly price load (not `--from`) | `add_dq_flag_once` | a nightly re-read of that date while the vendor still restates it beyond the guard. An explicit `ingest prices --from` re-fetch of the date **resolves it itself** | yes | no |
| `price_split_scale_mismatch` | price loader | `add_dq_flag` (**no dedupe**: a quarantine) | every re-read of that bar | **no** | no |
| `split_duplicate_suspect` | `adjust` | `add_dq_flag_once` | the next `adjust` of that security, while both splits are on file | yes | no |
| `tracked_symbol_delisted` | `ingest tracked` | `add_dq_flag_once` | the next `ingest tracked`, while the declaration names a delisted identity | yes | no |
| `price_cross_field_violation`, `price_non_positive_price`, `price_subresolution_price`, `price_price_out_of_range`, `price_missing_or_nonnumeric_ohlc` | price loader | `add_dq_flag` (**no dedupe**) | *every* re-read of that bar — overlap window, watermark holds, backfills | **no** | no |
| `security_company_name_drift` | security master | `add_dq_flag_once` | not re-written: the upsert stores the new name | yes — **for the whole ticker** | no |
| `corporate_action_drift` | action reconciliation | `add_dq_flag_once` | the next reconciliation of that symbol, if the drift persists | yes — **for the whole symbol** | no |
| `symbol_change_conflict` | symbol-change sweep | `add_dq_flag_once` | no longer re-detected once the row is terminal; the sweep closes it itself when a retry applies the rename | yes | no |
| `split_invalid`, `dividend_invalid` | action loader | `add_dq_flag_once` | the next load of that action | yes | no |
| `tracked_symbol_unknown_to_source` | `ingest tracked` | `add_dq_flag_once` | the next `ingest tracked`, if the vendor still won't serve it | yes | no |
| `security_delisting_contradicted` | `ingest delisted` | `add_dq_flag_once` | the next sweep, while the vendor has bars after the date and the record is within 60 days. **Never a bare resolve**: `security venue-transfer` accepts it, `security delist` resolves it | yes — and an acceptance is how the sweep knows the record is a move | no |
| `security_inactive_but_trading` (info) | `ingest securities` | `add_dq_flag_once` | the next load that turns the row inactive again within 5 sessions of a bar | yes | no |
| `security_inactive_but_trading` (warn, `detail.source = 'sharadar'`) | `ingest sharadar-universe` step 4 | `add_dq_flag_once` | every nightly while the fed row stays inactive with the key live and bars arriving. **The step resolves it itself** once that stops; `security relist`, `venue-transfer` and `delist` resolve it | **no** — it is back tomorrow | no |
| `dorq_*` | `dq run --engine dorq\|both` with `--no-shadow` | `dq.dorq.ingest` (the same two guards as `dq.checks`) | the next dorq run whose window still reports it — nightly, only dates within its `--since`, plus any date of a security whose history was new or rewritten since the night before (the backfill); a `--full` run, any date | yes | yes, by re-running dorq — except the Never three and the cross-sectional `dorq_cohort_gap`, `dorq_cohort_move` |

**The two acceptance traps.** `corporate_action_drift` and
`security_company_name_drift` are both keyed on `record_key = {"symbol": …}`. An
acceptance is matched on that key, so accepting one hides **every future drift for
that symbol**, not the instance you looked at. Never accept either unless you mean
exactly that.

**The `price_*` trap.** Acceptance does not suppress them and recheck cannot reach
them, because each detection is the signal (`count_price_quarantines` reads them to
decide when a bar stops holding the watermark). The only thing that stops a
`price_*` flag is the bar no longer being re-read, or no longer being bad. Closing
them is bookkeeping; say so in the note.

Every playbook below carries a **Close with** line naming which of these applies.

---

## `gap` — a calendar session with no bar

Written by `fafnir dq run`. A trading day in `ref.trading_calendar` for which the
security has no row in `core.daily_price`.

Only for securities that trade densely enough for a missing day to mean something.
A security holding a bar for less than `GAP_MIN_SESSION_DENSITY` (0.80) of the
sessions in its own window gets one `sparse_coverage` flag instead — see below —
and no per-session `gap` flags at all. Windows shorter than
`GAP_MIN_SESSIONS_FOR_DENSITY` (60 sessions) are always treated as dense, so a
newly-listed symbol is still checked per session.

**A security already known to be sparse keeps that until 0.85**
(`GAP_SPARSE_EXIT_DENSITY`). Known means an open or accepted `sparse_coverage` flag.
Density is over the whole window, so a thin history that now trades daily climbs by
a hair a night. Without the band it crossed 0.80 on one ordinary bar and every
missing session of its thin years was flagged at once: Enveric (sid 10989) wrote
1,576 gap flags for 1997-2017 on 2026-12-15 at exactly 0.80000. A security with no
sparse flag still crosses at 0.80. Gap flags written by such a crossing are what
`dq recheck --check gap` closes ("no longer checked per session").

**A session within the security's delivery lag is no gap yet:** its bar is still
expected. `gap` waits until a missing session is more than the security's
allowance (below, under `stale`) old, and `dq recheck --check gap` closes a gap
flag the allowance now covers. A gap on a late-delivered security that keeps
reopening after the bar lands is what this stops (#285).

**Diagnose.** Count securities per gap date first (the query in SKILL.md). Then:

```sql
-- Is this date a gap for the whole venue, or just this security?
SELECT s.exchange_code, count(*) AS securities_with_gap
  FROM ops.data_quality_flag f JOIN core.security s USING (security_id)
 WHERE f.check_name = 'gap' AND f.resolved_at IS NULL
   AND f.record_key->>'trade_date' = '2026-07-14'
 GROUP BY 1;
```

**Resolve when** the date is a confirmed venue holiday or halt for that security
only, and peers on the same venue traded (so the calendar is wrong for this
security, not the load).

**Escalate / repair when** many securities share the date — that is a missed load,
not a market fact. Re-ingest the window first, from the vendor that feeds them
([Re-fetching a bar](#re-fetching-a-bar-what-each-feed-allows)). For FMP-fed
securities:
`sudo -u fafnir /opt/fafnir/.venv/bin/fafnir ingest prices --allow-secondary --symbols <SYM> --from <date> --to <date>`.
For Sharadar-fed ones, a missed night is read again by the next, and an older date
is filled by `ingest sharadar-prices --backfill --symbols <SYM>`, dry run first.
Then re-check. Resolving two hundred gap flags individually is the wrong answer to
one missed night.

**Close with `dq recheck --check gap`** after any repair: the bar now exists, so
the recheck closes it durably. Where the session is a market fact the security will
never have a bar for, **accept** — a resolve is re-written by the next `dq run`.
Never a bare resolve.

---

## `sparse_coverage` — the security does not trade every session

Written by `fafnir dq run` (the gap check), severity `info`. One flag per security,
not per session: `record_key` is empty on purpose, so the condition dedupes for the
life of the security while the numbers move underneath it. They live in `detail`:
`bars`, `sessions`, `density`, `from`, `to`, `exchange`.

**What it means.** The security holds bars for under 80% of the sessions in its own
window. For a name whose median daily volume is single digits, an absent bar is a
fact about liquidity, not about the load — the vendor has no bar to return. This
flag exists so that fact is stated once rather than 3,000 times, and so the
securities whose missing days *do* look like real holes stay visible.

**Diagnose.** Read `detail` first; it is the whole picture. Then confirm the
absence is the vendor's, not ours:

```sql
-- Do the bars we do hold look like a thin name, or like a truncated load?
SELECT count(*) AS bars, count(*) FILTER (WHERE volume = 0) AS zero_volume,
       percentile_disc(0.5) WITHIN GROUP (ORDER BY volume) AS median_volume
  FROM core.daily_price WHERE security_id = <id>;
```

A re-ingest of one thin window settles it. On an FMP-fed security, `ingest prices
--allow-secondary --symbols <SYM> --from <d> --to <d>` returning ~0 `rows_inserted`
means the bars are not there to fetch. On a Sharadar-fed one, `ingest
sharadar-prices --backfill --symbols <SYM> --dry-run` with 0 `bars to write` says
the same of the vendor's file
([Re-fetching a bar](#re-fetching-a-bar-what-each-feed-allows)).

**Do not** resolve it as "backfilled" and do not bulk re-ingest the cohort on the
strength of the flag alone. Nothing has been repaired: the condition is still true
the next night, and closing it only frees the slot for `dq run` to rewrite.

**Escalate when** the density is high (near the 0.80 line, or inside the 0.80-0.85
band for a security flagged sparse before) on a liquid name. That is not thinness,
and the per-session check was silenced for it. Read the three constants in
`src/fafnir/dq/checks.py` before arguing with the classification.

**Zero-volume share is not a liquidity measure.** FMP usually sends *no bar* on a
no-trade day rather than a zero-volume one, so the zero-volume count says almost
nothing. Use median volume with a date bound instead (`trade_date >= …`) — without
the bound the query walks every partition and times out.

**Close with:**

- **`accept`** — a thin name with scattered gaps, a fund's coverage gaps, or an old
  block of missing history. These are permanent and true; a resolve returns on the
  next `dq run`.
- **`accept`** — a dead Sharadar history (`source = 'sharadar'`, delisted): its bars
  are final, and FMP's re-ingest above does not apply (FMP never feeds it). In bulk,
  by rule: see `sweep-policy.md`, "Dead Sharadar histories".
- **Leave open** — an **active** security with a gap of more than 180 days ending
  in the last 18 months, *especially* when the price level jumps across the gap.
  That is two issuers sharing one row: the security master let a new listing take
  over a row whose old issuer was never marked delisted. The row needs splitting,
  which is an operator decision and has no command. 79 securities in this state as
  of 2026-09-10. Do not "fix" it with `prices delete` unless the earlier segment is
  junk: it is often the only copy of a delisted company (see the survivorship check
  in `outlier-classification.md`). When a new listing's pre-launch segment *is*
  junk, deleting it (bars before the first real bar create no `gap` flags) lets
  `dq recheck --check sparse_coverage` close this flag once the density reaches
  0.85, the band's exit (an open flag makes the security known-sparse) — CAPA, PBL
  and HBTC on 2026-09-15.
- **Leave open** — a heavily traded name near 0.80 by median volume since a recent
  date. Per the escalation above, the per-session check was silenced for a security
  that should have it.

## `outlier` — a close-to-close move of 50% or more

Written by `fafnir dq run` (`DEFAULT_OUTLIER_THRESHOLD = 0.5`).

**Diagnose.** The single most common cause is a **split**, and in the **raw**
series a split *is* a real jump (ADR 0001, ADR 0004) — so the flag is expected:

```sql
SELECT action_type, ex_date, split_numerator, split_denominator
  FROM core.corporate_action
 WHERE security_id = <id> AND ex_date BETWEEN <date> - 5 AND <date> + 5;
```

Then compare the two series over the date with `price_history`. **The decisive
test:** if the *raw* series jumps and the *adjusted* one does not, the action is
loaded and the factor is right. If **both** jump, the corporate action is missing.

**The check skips a split only on the flagged bar's exact date** (`ca.ex_date =
m.trade_date`). A split dated on a weekend, a holiday or a session with no stored
bar sits between two bars and is flagged every night while the adjusted series is
correct — so **accept** it, never resolve: a resolve is re-written by the next
`dq run`.

**Accept when** a real corporate event between the previous bar and this one
explains it, the adjusted series is smooth, **and the price levels are plausible**.
A vendor split row can be as fabricated as the history it matches: AKR's raw closes
reached 149,613,176 and HUN carried a "10:1 split" it never had, both with a smooth
adjusted series. Read `min_close`/`max_close` in `mart.v_security_price_coverage`
before accepting. `references/outlier-classification.md` has the full sort order.

**Repair when** both series jump: load the action from the vendor that feeds the
security (the query in [Re-fetching a bar](#re-fetching-a-bar-what-each-feed-allows)),
then re-adjust. On an **FMP-fed** security, FMP's loader pulls the security's whole
split and dividend history as the secondary vendor; it has no `--dry-run`:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir ingest actions --allow-secondary --symbols <SYM>
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir adjust --symbol <SYM>
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db refresh-marts
```

On a **Sharadar-fed** one, FMP's loader skips the security (`which FMP does not
feed; skipping actions`). Its actions come from Sharadar's ACTIONS file, which the
nightly downloads whole and loads every night (`ingest sharadar`, step 6), so an
action the file carries is normally on file already. The same load for the one
security re-reads it from the current file. It reads the file on disk, needs no
key, and a re-run writes nothing it already holds:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir ingest sharadar-actions --backfill --symbols <SYM> --dry-run
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir ingest sharadar-actions --backfill --symbols <SYM>
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db refresh-marts
```

The dry run's `to write` counts every action in scope, held ones included. The
run's `new or changed` is what it added, and it recomputes the factors of the
securities it changed.
When it adds nothing, Sharadar's file does not carry the action, or a rule set it
aside; the `skipped` lines name the rules: `near_existing` (another source holds
one of the same type within 7 days, often FMP's at another date: a misdate,
below), `outside_span` (on or before the link's `valid_from`, so it would adjust
only FMP's bars), `suppressed` (an operator deleted it), `future`, `invalid`.
When none of them accounts for it, Sharadar does not carry it: `actions add`, as
for a split the feed never reported (below).

A genuine 50%+ move with no action (a biotech readout, a takeover collapse) is a
market fact — **accept**, and say in the note that no action exists and none
should. A resolve on a market fact is re-written the next night.

**The shapes worth knowing before you classify them at scale.** The check reads the
raw series and skips only a split's exact ex-date, so a split is not a generic
explanation. The queries and thresholds for each are in
`references/outlier-classification.md`:

- **A near-miss split** — one jump of the split's ratio on a session 1–5 days off
  the ex-date, and the price holds — is a *misdated* split, not a market move.
  Correct the ex-date with `fafnir actions redate <id> --ex-date <d>`; do not accept.
  **Before redating, compare the bar you are dating from across every run's
  payload** in `landing.fmp_raw`, not only the latest. FMP restates a new ticker's
  first bars on the post-split scale (×k the price, ÷k the volume), and a restated
  bar looks exactly like an earlier ex-date. On 2026-10-04 OPNW was redated
  09-29 → 09-25 off such a bar and had to be undone, though the as-traded 09-25 bar
  was in the payloads of earlier runs.
  **Two** jumps of the split's size a few days apart are not a misdate: the pre-split
  history is mis-adjusted, and moving the date fixes neither.
- **A split the feed never reported** — a clean ×k or ÷k jump (within 3%) that holds
  for 40 sessions, never reverts, with volume moving the opposite way by 2× or more
  and no action within ±120 days — is added with
  `fafnir actions add --symbol <SYM> --ex-date <d> --split N:D`. A ratio near an
  integer is not evidence on its own. Flat identical prices on heavy volume before
  the jump (EQC 1997: 0.9475 for days on millions of shares) mean the vendor stored
  older bars at the wrong scale — a split row would disguise that, so leave it open.
- **A one-tick move on a sub-dime price** (1/16 → 3/16, 0.01 → 0.03) is a market fact
  whose percentage is large only because the price is. Accept.
- **A duplicate split** — the same ratio twice, days apart, one at a pre-announced
  date — is removed with `fafnir actions delete <id>`. A bare SQL `DELETE` is
  re-inserted by the next load while the feed still carries the row.
- **Spike-and-revert clusters** are corrupt vendor history: two instruments mixed
  under one ticker. Pair each outlier with the next one on the same security
  (`lead(close)`, `lead(prev_close)`) and treat it as a spike when the next flag's
  `prev_close` equals this `close` and the price returns within 25%. That found
  about 10,000 flags across 516 securities (PRG, BXMT, PLA, REA). The pairing rule
  misses edges, so a leftover open flag is often **the other half of a pair already
  accepted** — find the partner in any state before treating it as new, and look at
  the window: most are two or three scales alternating day by day, not a clean block.
- **An isolated bad bar** can be re-fetched only from the vendor that feeds the
  security: read which first
  ([Re-fetching a bar](#re-fetching-a-bar-what-each-feed-allows)). On an
  **FMP-fed** security, FMP's loader overwrites a bar on an explicit re-fetch.
  **Probe first** (`source probe-prices --symbol <SYM> --date <d>`, read the whole
  output): when FMP has corrected it, re-fetch with `ingest prices --allow-secondary
  --symbols <SYM> --from <d> --to <d>` and keep the session (GEVX, 251,705 → 20.57).
  On a **Sharadar-fed** one, an FMP bar from before the cutover is replaced by
  `vendor correct --symbols <SYM>` (the dry run yours, the run the operator's). A
  bar of Sharadar's own has no re-fetch: the nightly rewrites it only when the
  vendor revises it, and what Sharadar serves now is the operator's
  `duk -S sharadar ph` read.
  When the feeding vendor serves the same bad value, `fafnir prices delete --symbol
  <SYM> --date <d>` removes it and keeps it out; the session then reads as a gap, to
  accept. Scan the security's whole history for other bars far from their
  neighbours first, so one delete batch takes them all (RUSS: 11 zero-volume bars at
  ~5×, none after 2011).
- **A bar on a non-session day** (a weekend print of another instrument, a
  money-market fund's weekend NAV stored before the loader set these aside) is
  removed with `fafnir prices delete --symbol <SYM> --non-session`. Check the
  weekday distribution first: a history dated one day early (FVI, WLL — no Fridays,
  Sunday bars that are Monday sessions) would lose every Monday. On a warehouse
  without migration 0041, real bars on MLK Day 1990–1997 also look non-session
  (data-semantics.md §16).
- **The first bar of a new listing after years of silence** is usually a fund or SPAC
  that took a ticker whose earlier history FMP still serves under it. Earlier
  segments that are junk (sub-penny on zero volume, stray bars after delisting) can
  be deleted. **An earlier segment that is a real delisted company may be the only
  copy the warehouse has** (Sotheby's under BID, Thoratec under THOR): look for another
  row holding it by name and `core.symbol_xref` before deleting anything, and when
  there is none move the earlier history onto its own security with `security
  split-history` rather than deleting it — or, where the boundary is not clean enough
  for that, keep both histories and accept the boundary.
- **The newest bar of some ETFs** is provisional and FMP restates it the next night,
  sometimes from or to the wrong scale. Recheck the next day; never delete a newest
  bar on its first night.

Every one of these is `--dry-run` first, `--note` always, and recorded in
`ops.operator_override` (`fafnir override list`). A deleted bar survives only in its
override's `detail.row`: `override revoke` lifts the suppression but **does not write
the row back**. On an FMP-fed security the next load, or an explicit `ingest prices
--allow-secondary --from`, does. On a Sharadar-fed one the nightly reads only the
vendor's deltas, so nothing does until `ingest sharadar-prices --backfill --symbols
<SYM>` reads the date from the current full file. A bar *edited* by
`prices shift|rescale` is the exception: revoking any override of that edit removes
the operator's bars and writes the vendor's back exactly as they stood, because the
edit replaced them rather than judging them worthless. Deletes need migration 0025
on the host and bar edits need 0026 — check `schema_state` before planning with them.

**Corporate actions behave the same way.** Revoking an `actions delete` override,
or the pair of overrides `actions redate` leaves, lifts the suppression and removes
the operator's row. It **does not bring the vendor's row back**. That happens only
if a later actions load re-reads the date. On an FMP-fed security, FMP's calendar
sweep's overlap window is about a week, and the per-symbol rotation reaches each
security once a month; `ingest actions --allow-secondary --symbols <SYM>` re-reads
it now. On a Sharadar-fed one the nightly reads the whole ACTIONS file, so the next
night re-reads the date unless a rule above sets it aside; `ingest sharadar-actions
--backfill --symbols <SYM>`, dry run first, re-reads it now.

After a revoke, read `core.corporate_action` for the security. If the vendor's event
is missing and its date is confirmed, add it with `actions add`, as an operator
row that no feed overwrites. On 2026-10-06, undoing OPNW's redate left it with no
split at all.

**Close with:** `repair-then-recheck` for a missing or misdated action, a duplicate,
a re-fetchable or deleted bar (`dq recheck --check outlier` — a deleted bar, a
deleted previous bar, or a split on the flag's date closes it; run `db refresh-marts`
first and read the dry run's count against the flags you changed); `accept` for a
verified market fact, a split sitting between two stored bars, the unpaired half of
an accepted spike-and-revert, a two-issuer boundary whose earlier history must be
kept, or corrupt vendor history nobody will re-fetch. `prices shift|rescale` (then recheck) for real
prices stored at the wrong date or the wrong scale, including an off-scale era a
fabricated split makes look smooth — rescale the era and delete the split together.
**Leave open**, with the reason in the report, a scale you cannot prove, and
corruption that continues into the newest bars.

---

## `stale` — no recent bar for an actively-trading security

Written by `fafnir dq run` (freshness, against a venue's calendar).

**Diagnose.** Three causes, and they need opposite treatment:

```sql
SELECT s.primary_symbol, s.is_actively_trading, s.delisted_date, s.is_fund,
       s.feed_frozen_on, s.source,
       (SELECT max(trade_date) FROM core.daily_price p
         WHERE p.security_id = s.security_id) AS last_bar,
       (SELECT last_loaded_date FROM ops.load_watermark w
         WHERE w.security_id = s.security_id AND w.endpoint LIKE '%price%'
         LIMIT 1) AS watermark
  FROM core.security s WHERE s.security_id = <id>;
```

- **Delisted but unmarked** → `sudo -u fafnir /opt/fafnir/.venv/bin/fafnir ingest delisted`, then
  resolve. The security stopped trading; the flag was right and is now explained.
- **A tracked fund** → NAV publication lags, and the delisted sweep will not
  retire it: the feed's own rows for funds carry a venue the sweep does not read
  (its recorded `MUTF` pseudo-venue is not what keeps it out). If the fund
  has actually closed: `sudo -u fafnir /opt/fafnir/.venv/bin/fafnir track rm <SYM> --closed <date>` —
  not a `dq resolve`, because `track rm` alone leaves it active and it will be
  flagged stale again every night.
- **A name stamped delisted, or turned inactive, that kept trading** → a venue
  transfer (ADR 0014). Not a `stale` flag (the check reads active securities only),
  but the same question; see `security_delisting_contradicted` below.
- **A live, liquid name** → **never resolve.** The loader is failing for it. Look
  at `ingestion_runs` and the watermark; a watermark stuck behind a quarantined
  bar is the usual cause, and the fix is the `price_*` playbook below.
- **A name nothing feeds** (`core.security.feed_frozen_on` set, or FMP-minted with
  no feeding link while `fafnir config get fmp_secondary` is false) → it is
  **frozen, not stale** (ADR 0020). The check skips a marked security; a flag on
  one was written before the marker, and `dq recheck --check stale` closes it. An
  unmarked one means the night's `security freeze --unfed` has not run since the
  flag flipped: run `sudo -u fafnir /opt/fafnir/.venv/bin/fafnir security freeze
  --unfed --dry-run`, then with `--yes`, then the recheck. Never resolve or accept
  it: both record a fact about the feed as if it were one about the security.

**The threshold, and why one-session flags are not yours to close.** A security is
stale once it is missing `STALE_MIN_SESSIONS_BEHIND` (2) open sessions counting the
market's latest; a NAV-priced one gets `NAV_LAG_TRADING_DAYS` (1) more. FMP
publishes thin names' bars a day late often enough that a lower threshold turned
the vendor's lag into a queue. Anything that clears itself overnight is not a
defect: **recheck it the next day, do not accept it.**

**A security its vendor delivers late** (#285) gets its own **delivery lag**.
Some thin Sharadar ETFs (SFP) take their bars days late: on 2026-11-25 the 26
flagged stale had bars loaded a median of 5 days after the trade date, p90 11. A
late bar is not a missing one. The lag is measured from the security's own bars,
`delivery_lag_ctes` in `fafnir.dq.checks`:

- a bar's lag is the open sessions between its trade date and the day (UTC) it was
  loaded (`core.daily_price.loaded_at`): 0 or 1 for a bar delivered that night;
- over the security's last `DELIVERY_LAG_BARS` (20) bars from the last
  `DELIVERY_LAG_WINDOW_DAYS` (90) days, the lag's 90th percentile, less the one
  session of an on-time bar, is its **allowance**, at most
  `DELIVERY_LAG_MAX_ALLOWANCE` (8) sessions;
- only delivery counts: a bar loaded more than `DELIVERY_LAG_HORIZON` (20) sessions
  late was a backfill or a correction, and a day that loaded more than
  `DELIVERY_LAG_BULK_BARS` (5) of the security's window was a history load (a mint,
  a re-pull). Fewer than `DELIVERY_LAG_MIN_BARS` (5) such bars, or a 90th
  percentile under 2 sessions, and there is no allowance.

The flag's `detail.delivery_lag_sessions` carries the allowance where there is
one. To see a security's lags:

```sql
SELECT p.trade_date, (p.loaded_at AT TIME ZONE 'UTC')::date AS loaded,
       (SELECT count(*) FROM ref.trading_calendar c
         WHERE c.exchange_code = 'NASDAQ' AND c.is_open
           AND c.trade_date > p.trade_date
           AND c.trade_date <= (p.loaded_at AT TIME ZONE 'UTC')::date) AS lag_sessions
  FROM core.daily_price p
 WHERE p.security_id = <id> AND p.trade_date > current_date - 90
 ORDER BY p.trade_date DESC LIMIT 20;
```

`stale` adds the allowance to the threshold, at most `STALE_MAX_SESSIONS_BEHIND`
(10) sessions in all, so a feed that really stopped is still flagged within two
weeks. A stale flag on a security with an allowance is past it: the feed is later
than even its own vendor's habit. Before #285 these reopened every time a late bar
landed, and `prior_resolutions >= 2` stopped the sweep on them; a flag still open
from then is closed by `dq recheck --check stale` once its security's allowance
covers it.

**To test whether the screener still lists a name**, read `core.security.updated_at`
— the nightly security-master load stamps it. `landing.fmp_raw` does **not** keep
screener payloads, so there is nothing to join against there.

**Close with `dq recheck --check stale`.** The recheck is the exact negation of the
check and closes a flag whose security has taken a later bar, is no longer far
enough behind, or is no longer actively trading. Where the security really has
stopped (a closed fund) retire it properly first — `track rm <SYM> --closed <date>`
— and the recheck closes the flag on its own. **Accept** only a security that will
never take another bar and cannot be retired.

### A live name the vendor stopped serving

`fafnir source vendor-gaps` lists them: in the nightly universe, behind by two or
more sessions, the newest payload an open-ended request that returned nothing after
the last bar, 95% of the venue ahead, and not on the delisted feed. On 2026-10-14
that was ten names that traded every day (FPAS, XJUL, XAPR, XFEB, CMCI, VAIC, CHIP,
MYCP, VMSD, VAI). The nightly report has the section.

- **Report, don't close.** The security trades; the vendor does not serve it. Its
  `stale` flag is right and stays open. Never resolve or accept it, and never
  `track rm` or delist it on the strength of the vendor's silence.
- Confirm once with `source probe-prices --symbol <SYM> --date <latest>`: no bar in
  either feed is the vendor, not the load. A bar there is the loader's problem: see
  the watermark, above.
- The list is the evidence for an FMP ticket (an operator task). If the vendor
  catches up, the next load fills the bars and `dq recheck --check stale` closes the
  flags; if a label is wanted meanwhile, state it:
  `dq label add --security-id <id> --first <first missing> --kind feed_gap
  --verified -m "<the outside source that shows it trading>"`.

---

## The `price_*` family — what closing one actually does

**Read this before closing any `price_*` flag.** They behave unlike every other
check, in four ways:

- **Acceptance does not suppress them and recheck cannot reach them.** They are
  written through `add_dq_flag`, not `add_dq_flag_once`, because
  `count_price_quarantines` counts them to decide when a bar stops holding the
  watermark. Closing one is bookkeeping — say so in the note.
- **Re-flagging comes only from bars the loader re-reads**: the overlap window,
  a watermark hold, a backfill. A bar nothing re-reads never comes back.
- **Closing them does not release a watermark hold.** `count_price_quarantines`
  counts flags in *every* state, so a resolve does not shorten the hold.
- **Two recurring populations were loader defects, fixed in the 2026-09-10 DQ
  fixes.** Money-market funds' weekend zeros recurred every week until the loader
  learned to set aside bars dated on non-session days. Funds are stored
  `asset_type = 'equity'` with `is_fund`, so the NAV allowance keyed on
  `asset_type` alone never applied to any of them — 3,780 real NAV bars were
  rejected as cross-field violations. On a warehouse running code that predates
  those fixes, expect both to keep coming back.

### Quarantines from the Sharadar loader (#75)

`ingest sharadar-prices` quarantines through the same checks. Its flags carry
`detail.source = 'sharadar'` and the vendor's ticker in `record_key.symbol`. Three
things differ from FMP's:

- **A later run may have loaded the bar.** A quarantined date is not held, so every
  `sharadar-prices` run reads it again, and a fix to the loader can let it in. Run
  403 (2026-10-20) quarantined 146,710 bars as `price_cross_field_violation` that
  the rounding clamp (v1.8.1) loads, and their flags stayed open: nothing re-checks
  a `price_*` flag. The condition is gone when the security holds a bar on the
  date. Resolve those by rule, first: it is bookkeeping, and it is most of the
  queue. On the host, run 412 (v1.8.1) loaded every one of the 146,710, and they
  were resolved on 2026-10-21; none was left to work by #81.
- **Before #98, every re-run flagged the rest again.** The loader wrote through
  `add_dq_flag`, so a second `--backfill` run added a second open flag for each bar
  it still refused. Several open flags on one security, check and date are one
  condition: close all but the newest by rule. Since #98 it flags each bar once
  (`add_dq_flag_once`), the nightly included.
- **There is no other vendor to re-fetch from** on a dead history: FMP never feeds
  it. A bar Sharadar's own data fails validation on stays absent, and leaves a
  `gap` on its date that belongs to the quarantine. Decide it by its reason's
  entry below, and say in the note that a later backfill run flags it again.

Both cleanups take thousands of ids, past `dq resolve`'s command line, so they run
in batches, in operator-directed bulk mode (sweep-policy.md). Add the dry runs' totals
and compare them with the file's line count before the real run:

```bash
# Flags whose bar has since loaded.
psql "$FAFNIR_DSN" -Atc "SELECT f.dq_flag_id FROM ops.data_quality_flag f
 WHERE f.check_name LIKE 'price\_%' AND f.detail->>'source' = 'sharadar'
   AND f.resolved_at IS NULL AND f.accepted_at IS NULL
   AND EXISTS (SELECT 1 FROM core.daily_price p
                WHERE p.security_id = f.security_id
                  AND p.trade_date = (f.record_key->>'date')::date)" > /tmp/sharadar_loaded
# Older duplicates of one bar's flag.
psql "$FAFNIR_DSN" -Atc "SELECT dq_flag_id FROM (
  SELECT f.dq_flag_id, row_number() OVER (
           PARTITION BY f.security_id, f.check_name, f.record_key->>'date'
           ORDER BY f.dq_flag_id DESC) AS n
    FROM ops.data_quality_flag f
   WHERE f.check_name LIKE 'price\_%' AND f.detail->>'source' = 'sharadar'
     AND f.resolved_at IS NULL AND f.accepted_at IS NULL) d
 WHERE n > 1" > /tmp/sharadar_duplicates

wc -l < /tmp/sharadar_loaded                     # the prediction
xargs -a /tmp/sharadar_loaded -n 5000 fafnir dq resolve --by claude --by-rule \
  -m "Operator-directed <date>: the bar loaded on a later sharadar-prices run" \
  --dry-run | grep -o 'Dry run: [0-9,]*' | tr -d , | awk '{s += $3} END {print s}'
```

Then the same command without `--dry-run`. Run the loaded-bar cleanup before
building the duplicates file, since a flag can be in both.

---

## `price_missing_or_nonnumeric_ohlc` — OHLC absent or unparseable

Quarantined by the price loader; the bar is **not stored**.

**Diagnose.** Scope first, because the scope decides everything:

```sql
SELECT count(DISTINCT security_id) AS securities, count(*) AS flags
  FROM ops.data_quality_flag
 WHERE check_name = 'price_missing_or_nonnumeric_ohlc' AND resolved_at IS NULL;
```

**If every bar in a load quarantined**, FMP renamed the OHLC fields. The loader
accepts `open…close` and `adjOpen…adjClose`; a third spelling needs adding to
`_OHLC_ALIASES` in `src/fafnir/ingest/daily_price.py`. Confirm with
`landing_payload` — the payload shows the actual field names — then **write the
patch as a PR**, do not edit the deployed checkout (rule 7).

**Resolve when** it is a one-off vendor blank on a day the security genuinely did
not trade.

---

## `price_non_positive_price` — a zero or negative price

**Resolve when** a single halted session sent a zero, confirmed in
`landing_payload`. **Escalate** a run of them: a security quoted at zero for days
is either delisted (mark it) or the feed is broken for it.

---

## `price_price_out_of_range` — exceeds `NUMERIC(20,6)`

> The doubled prefix is real: `_reject_reason()` returns `price_out_of_range` and
> the caller prefixes `price_`. Match on the literal `price_price_out_of_range`.

**Never resolve routinely.** This is a real quote the column cannot hold. Report
it: the security cannot be represented at this scale, and excluding it is cheaper
than rewriting every `core.daily_price` partition.

---

## `price_subresolution_price` — below the quantize cliff

Money is `NUMERIC(20,6)` with `ROUND_HALF_UP`, so the cliff is **5e-7**. Same
verdict as above: **report, do not resolve.** The security is unrepresentable.

---

## `price_scale_collapse` — a real OHLC range flattened to one value

**Never resolve on a run of them.** The bar *stored*, so this is not a quarantine
— it is a measurement that the stored bar is wrong in a way nothing downstream can
detect: `open = high = low = close`, indistinguishable from a genuine no-trade
day. The flag's `detail` carries the source high/low that `core.daily_price` no
longer has.

A security quoted between roughly 5e-7 and 1.5e-6 produces these continuously.
**Returns and volatility computed over a run of them are fictional, not merely
wrong** — say that plainly when reporting. Resolving the flag does not fix the
bar; it deletes the only record of what was lost.

---

## `price_restatement_conflict` — the vendor restates a stored bar

Warn, **repair-first**. The nightly re-read of the last five sessions served a bar
that differs from the stored one by more than `[prices] restatement_max_ratio`
(close, 1.25) or `restatement_max_volume_ratio` (volume, 3), either way. The loader
kept the stored bar and wrote this, once per open `(symbol, date)`. It is not a
quarantine: it spends no watermark budget, and the watermark moved past the date.

`detail` has `stored` (OHLCV and the `ingestion_run_id` that stored it), `incoming`,
`close_ratio`, `volume_ratio`, `over` (which tripped) and `splits_near` (any split
on file within 30 days).

**Odd lots are no longer flagged** (G7, `[prices] restatement_min_volume`, 100). A
first print under 100 shares re-read as exactly 100 at the same OHLC was ~85 flags a
night until then; 353 were accepted by class on 2026-10-19 and 10-21. On a warehouse
running G7, any such flag predates it. A volume-only conflict that is still raised
has a side above 100: a real revision or a vendor error, judged like any other.

**Which side is right?** FMP's first print usually is. What it restated from
2026-09-16 to 10-14:
- **another instrument's level** (OUSL ~11 -> ~58, QCJL ~26 -> 0.07, KEO, MILK,
  XNDX): keep the stored bar. Probe; the series' outside history (issuer page)
  settles it;
- **a split's scale before the split** (GCDT x6, ZBAO x50, `splits_near` names it):
  keep the stored bar;
- **a correction of a wrong first print** (SKYD 10-02: a phantom 2:1 first print,
  correctly re-served at 9.5): the incoming side is right, and the guard blocked it.
  That is its documented cost.

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir source probe-prices --symbol <SYM> --date <d>
```

**Repair.** Stored side right: nothing to change; the vendor's wrong re-read is held
off every night. Incoming side right: re-fetch the date explicitly, which overwrites,
prints what it restated, and resolves this flag itself. Since the cutover the flag
comes only from FMP's secondary load, on an FMP-fed security, so the re-fetch takes
`--allow-secondary`:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir ingest prices --allow-secondary --symbols <SYM> --from <d> --to <d>
```

A flag from before the cutover on a security Sharadar now feeds has no FMP re-fetch:
the loader skips the security, and FMP no longer re-reads the date. The stored bar
is FMP's, and `vendor correct` compares it with Sharadar's
([Re-fetching a bar](#re-fetching-a-bar-what-each-feed-allows)). `vendor correct`
does not resolve this flag; since nothing re-reads the date, nothing writes it again
either.

Read the restated table it prints: ZBAO's re-fetch put the prices right and returned
volume x50 in the same breath. If neither side is right, `prices delete` the bar.

**Close with:** the explicit re-fetch (it resolves the conflict on every date it
wrote). Stored side right and the vendor still restates nightly: **accept**, with the
evidence (`--per-flag --label data_error --kind wrong_instrument` when it is another
instrument), so the nightly stops re-asking; the stored bar stays protected either
way. If the vendor has since gone back to serving the stored value (probe), resolve
with that in the note. Never resolve on the count.

---

## `price_split_scale_mismatch` — a new bar at a coming split's scale

Warn, a **quarantine** (repeats per re-read, holds the watermark). A bar with no
stored copy, dated within 30 days before a split on file, whose close is the last
stored close times the split's price factor (x50 for a 1:50) within 10%, on a
volume consistent with the vendor's adjusted bar. It was not stored. `detail` names
the split, the factor and which volume shape it matched.

**Repair-first.** Probe the date (`source probe-prices`): the split-adjusted feed
should equal the incoming bar. Then re-fetch (`ingest prices --allow-secondary
--symbols <SYM> --from <d> --to <d>`: only FMP's loader writes this flag, so the
security is FMP-fed) once the vendor serves the raw bar, or let the watermark budget
release it and fill the gap by hand-checked re-fetch. If the split on file is itself
wrong (misdated, a phantom), fix the action (`actions delete|redate`) and re-fetch.
A flag from before the cutover on a security Sharadar now feeds is a date that
security lacks, which FMP will not fill:
[Re-fetching a bar](#re-fetching-a-bar-what-each-feed-allows). **Close with:** the
re-fetch that stores the raw bar, then resolve with the evidence. Never accept: it
is a bar the warehouse does not hold.

---

## `split_duplicate_suspect` — one split on file twice

Warn, **repair-first**, written by `adjust`. Two split rows on one security with the
same ratio, no more than ten sessions apart (GLE 1:10 on 10-07 and 10-08; NXGL 1:20
on 10-09 and 10-12). The bars move once, and the adjusted series moves twice:
adjusted prices before the earlier date were x100 and x400. No SQL check saw them;
dorq's DQ701 did. `detail.splits` gives the close ratio across each ex-date against
the split factor, and `moves_on` the date the raw closes actually move.

**Repair.** Probe the split-adjusted feed on the bar before each ex-date: the
cumulative split it applies shows which one it knows.

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir source probe-prices --symbol <SYM> --date <bar before each ex-date>
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir actions list --symbol <SYM> --type split
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir actions delete <the other id> --dry-run \
    --by claude -m "duplicate of the <ratio> on <moves_on>: closes move once, on <d>; probe: ..."
```

**Close with:** the `actions delete` (factors recompute in the same transaction; the
next `adjust` writes no flag), then resolve with the delete's override id. Never
resolved by a run. The delete becomes a `split_deleted` label at the next export.

---

## `tracked_symbol_delisted` — a declared ticker over a delisted row

Warn. `ingest tracked` found a declaration whose vendor profile describes a
security fafnir holds as delisted (same CUSIP, or the same normalised name), and
minted nothing. Before v1.5.0 it minted a new row every night, which the delisting
sweep then stamped (BURU: 815532 on 10-13, 833074 on 10-14, beside 286436).
`detail.delisted_security_id` names the row.

**A repair either way:**
- **It relisted** (a real move back to a venue: the vendor's bars continue, an
  exchange notice says so) — `security venue-transfer <id>` reverses the delisting,
  after which the declaration finds a listed row and loads into it.
- **It is gone** (OTC, wound up, the declaration was a mistake) —
  `track rm <SYM>`.

**Close with:** the venue transfer or the `track rm`, then resolve with which and
why. `track add --allow-delisted` is not a fix: it declares a ticker that now
belongs to a different issuer, and `ingest tracked` still mints nothing over a
delisted row of the same identity.

---

## `split_invalid` / `dividend_invalid` — unusable action values

**Diagnose** against `landing_payload` for the actions endpoint. **Resolve** for
confirmed vendor junk on one action, with the payload quoted in the note.
**Escalate** if systematic — a whole load of invalid splits is a feed format
change.

---

## `dividend_exceeds_price` — dividend larger than the prior raw close

On a split's ex-date the prior close is first put on the post-split basis (×
den/num), and `detail` then carries `split_price_factor` and `post_split_close`.
A flag there with a pre-split-looking amount is `dividend_split_basis_suspect`'s
case: restate the amount (below).

**A mutual fund first:** if the closes before the ex-date carry six decimals, the
fund's history is FMP's distribution-adjusted NAV before a seam (#381), and the
distribution exceeds an *adjusted* close. `fafnir prices fund-seams --symbol <SYM>`
says so (verdict `seam`); repair with `prices unadjust-fund` (operations.md), then
resolve the flag.

**Resolve when** it is a genuine special or liquidating distribution (these exist,
and are large). Verify against the vendor payload and the price around the
ex-date. **Escalate otherwise**: a dividend an order of magnitude over the price
is usually a units error (cents reported as dollars), and loading it will poison
the adjustment factor chain for the whole history.

---

## `dividend_split_basis_suspect` — a dividend on a split's ex-date the tape says is not per post-split share

Warn, once per ex-date. Since v3.4.0 (#286), a dividend that shares its ex-date with
a split is read as an amount per **post-split** share, and valued against the prior
raw close × the split's den/num (data-semantics.md §19). `adjust` reads the first
open on or after the ex-date (within 10 days). It flags the dividend when that open
is nearer to a different reading's prediction:

| `fits` | Predicted open | Means |
|---|---|---|
| `post_split` (not flagged) | P·s − D | the amount is per post-split share |
| `pre_split` | (P − D)·s | the amount is per pre-split share: the factor undervalues it on a reverse split and overvalues it on a forward one |
| `no_dividend` | P·s | the shares did not go ex at all: a phantom row, often one distribution filed twice |

`detail` has `fits`, `dividend`, `prior_close` (raw), `split_price_factor` (s),
`ex_open` and the three `predicted_open`s. It is not flagged when the two bases
predict within 5% of each other: a small regular dividend cannot be read off an open.

**Diagnose.** Read the filing for the per-share amount and its basis. An open moves
on news as well as on the dividend, so `fits` is evidence, not proof, when the
predictions are close.

**Repair.**
- `pre_split`: restate the amount per post-split share. Run `actions delete <id>`,
  then `actions add` with D × s (s = den/num: ×10 for a 1-for-10, ×½ for a 2-for-1),
  on the same ex-date, citing the filing. Take D from the filing, because a vendor
  amount can be on neither basis (RIG 2007: FMP's 23.11 is $33.03 × 0.6996). An
  operator row is replaced with `override revoke` on its add, then `actions add`.
  The 2026-11-25 batch restated TMUS, JBIO, TRML, RIG, VXRT (Nabi) and OPNW.
- `pre_split` that the filing contradicts: **accept**, citing the filing (EFSH
  2022-08-03 was declared per post-split share). A resolve is written again by the
  next `adjust`, because the open has not changed.
- `no_dividend`: find where the distribution really went ex. A second row elsewhere
  is the real one: delete this one. A dividend that never happened: delete it.

`actions delete` recomputes the factors in the same transaction. Then resolve with
the evidence: once the row is gone or restated, nothing writes the flag again.
`ingest sharadar-actions --prune-outside-span` closes it with the dividend it
removes. **Accept** only a real distribution whose open is moved by something
else, named in the note.

---

## `market_cap_jump` — a market cap that moves with no matching return

Warn, once per session, keyed `{"trade_date": ...}` on `core.daily_price`. Written
by `dq run` (#515) for the sessions of the 10 days to the latest bar.
`mart.fn_daily_market_cap` is the raw close × the shares in force × SF1's share
factor. Flagged when a session's cap over the session before's, divided by the total
return (the adjusted close's ratio), is ×2 or more, or ÷2 or more, and the cap was $1bn
or more on one side. Only the securities on which another input changed in the
window are read: a balance sheet known, ended or gone stale, a share factor, a split.

`detail`: `prev_date`, `prev_market_cap`, `market_cap`, `unexplained` (the ratio),
`total_return`, `prev_close_raw` and `close_raw`, `prev_shares` and `shares` (in that
day's share terms), `prev_share_factor` and `share_factor`, and the `fiscal_date` and
`known_from` of the balance sheet now in force.

**Diagnose.** Compare the inputs either side (the detail holds them):

| What changed | Means | Disposition |
|---|---|---|
| `shares` far from the filings either side, `known_from` the day (Time Warner's 80,000,000,001, 2004-03-15) | a wrong count, often an SF1 correction (`fundamentals_vendor_correction` names it) | read the 10-K or 10-Q cover; restore or correct the count, then recheck |
| `shares` steps on a split ex-date that the raw close does not (Symantec's fabricated splits, ×600/11) | a fabricated or wrong split | the `prices rescale` and `actions delete` repair (#515), then recheck |
| A spin-off and a reverse split on one ex-date, the count not reduced (MSI 2011-01-04, ×4) | FMP folded both into one spin-factor row | operations.md, "A reverse split and a spin-off on one ex-date" |
| `share_factor` 1 or NULL where the security is an ADR | the share factor is missing (SF1 prints `0.0`) | not repairable from the CLI; accept with the reason |
| A real change the filing confirms: a merger paid in stock, a class collapse, an emergence from bankruptcy | a market fact | **accept**, citing the filing |

**Close with:** the repair, then `dq recheck --check market_cap_jump`, which closes the
flag once the session's cap moves with its return. `dq accept` with the filing for a
real change.

---

## `dividend_no_drop` — a cash dividend the ex-date close does not fall by

Warn, once per dividend, keyed `{"ex_date": ...}` on `core.corporate_action`. Written
by `dq run` (#490). The adjusted series values a dividend at (P0 − D)/P0, so a
dividend the close never went ex on shows as a gain of about the yield on its
ex-date: fafnir's P1/(P0 − D) − 1 against a holder's (P1 + D)/P0 − 1
(data-semantics.md §28). Flagged when the close fell by less than half the dividend
net of SPY's move, and the dividend is at least 3% of the price and at least six
times the stock's own daily noise. Funds and ETFs are never flagged: their
distributions are FMP's NAV question (#381, `source probe-fund`). The rule and its
tuning are in operations.md, "A dividend the close does not fall by".

`detail`: `corporate_action_id`, `dividend`, `currency`, `source`, `prior_date` and
`prior_close` (raw), `ex_close_date` and `ex_close`, `market_move` (NULL: no market
bar on one of the dates, read as 0), `expected_close` (P0·(1 + m) − D), `drop_share`
(1 = fell by the dividend, 0 = did not fall), `yield`, `noise` and `noise_returns`,
and `split_price_factor` when a split shares the date.

**Diagnose.** The 1999 classification (2026-12-21) is the worked set. Read the
closes around the ex-date (`price_history`, raw, about 20 sessions each side) and
the security's other dividends (`actions list --symbol <SYM> --type dividend`):

| What the tape and the action history show | Means | Disposition |
|---|---|---|
| The close falls by about D one or two sessions before or after (QUIP 1999-05-11, FAJ 06-28) | misdated | `actions redate <id> --ex-date <the drop's session>`, after the filing confirms the date |
| The same amount is on file at another date where the close falls (JEF: Sharadar's 12.00 on 05-12, FMP's on 05-24) | a duplicate | `actions delete <id>` (the one with no drop) |
| An amount out of line with the security's other dividends, no drop anywhere (NRT's 2.10 twice a year beside 0.25-0.42 quarterly; SHEN about 12×; an ADR's amount in the home currency) | spurious, or the wrong scale or currency | the filing first: `actions delete`, or a restated amount (`actions delete`, then `actions add`) |
| The prices are not on the traded scale (off the tick grid, several times below the company's real price; FMP history with a merger or spin folded in: ROK, ARGO) | a price defect: the dividend may be right | repair the prices first (`vendor correct`, `prices rescale`); the flag then goes or stays on its own |
| A real distribution the filing confirms, and the price did not fall (a partnership returning capital: AIJ, AIK) | a market fact | **accept**, citing the filing and the closes |
| A split row on the same date the check did not offset (a spin factor of the wrong size) | the split row | fix the split (`actions kind`, or restate it), then recheck |

A real special that did fall but closed up on news the same day is the false
positive to expect: the next sessions hold the lower level, and an 8-K or the
company's release explains the day. Accept it, naming both.

**Never** change the convention to make one go away (data-semantics.md §28).

**Close with:** `actions redate` or `actions delete` (each recomputes the factors in
its transaction), then `dq recheck --check dividend_no_drop`, which closes the flag
of a dividend no longer at that ex-date, or one whose close now falls by it. A
resolve without a repair is written again by the next `dq run`. `dq accept` with the
evidence is the only close for a real distribution. `ingest sharadar-actions
--prune-outside-span` closes the flag of a dividend it removes.

---

## `dividend_no_prior_close` — ex-date with no bar to value against

Dividend factors are valued against the prior raw close, so with no prior bar the
factor cannot be computed.

**The factor these flags describe changes no stored price.** A skipped dividend
factor can only scale prices *before* the ex-date, and by construction none are
stored. So the ordinary case is real, permanent and harmless.

**Close with `accept`** when the ex-date genuinely precedes the security's first
bar. A resolve is re-written by the next `adjust` of that security.

**One exception, and it is the one worth finding.** A first bar about five years
before the security was minted means the history was **truncated by a first load
with no `--from`** — FMP's default window, not the security's real start. Keep
those open, re-backfill with an explicit `--from`, re-`adjust`, then
`dq recheck --check dividend_no_prior_close`. (Fixed in the loader as of the
2026-09-10 DQ fixes: a first load now starts at `calendar_start_year`. Histories
truncated before that deploy still need the re-backfill.)

**Repair when** it is mid-history: the real defect is a **price gap**, not the
dividend. Fix the gap first, then `fafnir adjust --symbol <SYM>`, then
`dq recheck`.

**Sharadar's dividends outside its link's span close themselves.** A Sharadar
dividend dated on or before an FMP-minted security's link start (the first Sharadar
night wrote 2,211 of them, before the security's first bar) is removed by
`fafnir ingest sharadar-actions --prune-outside-span`. The prune closes its flag,
citing the run. Do not accept or resolve those by hand; run the prune's dry run
first.

**A security with no bars at all can never be closed by the recheck**, because its
rule is "a prior raw close now exists". The usual case is a stray dividend on an
empty echo row: the calendar sweep attaching a renamed company's distribution to
the shell its old ticker left (GBF → AGGM, 2026-10-06). Delete the stray row with
`actions delete <id>`; its override keeps it out. Then **resolve the flag by id**:
with no dividend left, `adjust` has nothing to re-detect. Confirm first that the
renamed company still holds its own copy of the distribution.

---

## `corporate_action_drift` — the calendar sweep disagreed with the per-symbol feed

**Never resolve silently.** The data is *already repaired* — the reconciliation
fixed it. The flag is telling you the **market-wide sweep cannot be trusted for
that asset type**, which is a different and more important fact.

```sql
SELECT s.asset_type, s.is_fund, count(*) AS drifts
  FROM ops.data_quality_flag f JOIN core.security s USING (security_id)
 WHERE f.check_name = 'corporate_action_drift' AND f.resolved_at IS NULL
 GROUP BY 1, 2;
```

**Resolve only** with a note naming the asset type and what the sweep missed.
**Escalate** if the queue is non-empty after a full 30-night cycle: that is the
evidence the operator needs for the `actions_mode` decision, because the
alternative is a sweep that silently drops dividends. Read the mode from the
latest `corporate-actions` run's `params.mode` — do not trust `automations.md`.

**Read `detail` before deciding: the four kinds need different answers.**

- **`missing_from_calendar` / `amended` only** → already repaired by the
  reconciliation, and it will not recur for that event. **Resolve**, with the note
  naming what the sweep missed.
- **`redated`** → the reconciliation found the two feeds had dated one distribution
  differently and deleted the duplicate copy. Already repaired. **Resolve.**
- **`withdrawn_by_source`** → the feed no longer carries an event the warehouse
  holds, and the loader deliberately kept it. First check whether the feed simply
  moved it: look for a feed row within ±5 days at about the same amount. If there
  is one, it is a duplicate to delete. If there is not, **the warehouse is usually
  right and the feed glitched** (TLT, JEPQ and SKOR all had a real distribution
  vanish from a payload). Leave it open and say so. Only FMP's own rows are
  compared: an `operator` or `sharadar` row is never reported here.

**Never `accept` this check unless you mean the whole symbol.** Acceptance is keyed
on `record_key = {"symbol": …}`, so it hides *every* future drift for that symbol —
including the next real one.

---

## `adjustment_failed` — factors could not be computed

The security keeps its **previous** factors — none on a first backfill, stale
afterwards. So its adjusted series is silently wrong until this is fixed.

`detail` carries a raw Python exception string (`"<ExcType>: <message>"`). This is
the one DQ field not derived from readable market data, which is why it is kept
off the mart seam — treat its contents as a diagnostic for you, not as something
to quote outward verbatim.

**Repair:** `sudo -u fafnir /opt/fafnir/.venv/bin/fafnir adjust --symbol <SYM>`. **Resolve when** that
succeeds. **Escalate** past ~1% of the universe: that is systemic, and `adjust`
already exits non-zero for it.

---

## `adjustment_factor_extreme` — an implausible cumulative factor

**Resolve when** a real, verified large split explains it (deep histories with
repeated splits reach genuinely large cumulative factors).

**Escalate otherwise:** a bad corporate action is poisoning the factor chain, and
every adjusted price for that security is wrong. Check the action list before
resolving; do not resolve on the factor alone.

---

## `security_company_name_drift` — a ticker's company name changed materially

Advisory. The security master keys a listed security on `(source, symbol)` (0012),
assuming one issuer per ticker; this is the safety net under that assumption.

`detail` has the old name, the incoming name and the similarity score.

**Resolve when** the price history continues sensibly across the change — a
rebrand (Google → Alphabet) or a vendor switching to an abbreviation
(International Business Machines → IBM). **Say which in the note.**

**Escalate when** two different issuers really share the ticker: the identity
assumption is wrong for this universe, and the second issuer has been silently
*updating* the first.

---

## `security_duplicate_identity` — one ticker, two or more security rows

**Never resolve with `fafnir dq resolve`.** The flag is a measurement of the
master's shape: while the extra rows exist the next `dq run` re-detects it, and
closing it only hides a forked company.

A ticker names one issuer at a time. Two rows under one symbol means the identity
has forked: the bars sit on one `security_id` and the ticker resolves to another,
because every mint closes the previous period in `core.symbol_xref` and the newest
open period wins. Nothing downstream complains — `duk ls` asks for one security and
gets one. It is simply the wrong one, with no history.

`detail` carries `row_count`, `rows_without_bars` and `distinct_company_names`.
Those three separate the two causes:

- **`distinct_company_names = 1`, most rows without bars → re-minting.** The vendor
  is still listing a name the warehouse retired, and each load minted another row.
  This is a repair, not a judgement. Confirm with:

```sql
SELECT security_id, primary_symbol, company_name, delisted_date, first_seen_at,
       (SELECT count(*) FROM core.daily_price p WHERE p.security_id = s.security_id)
         AS bars
  FROM core.security s
 WHERE primary_symbol = '<SYM>' ORDER BY security_id;
```

  Keep the row with bars, delete the shells, re-point the xref period. The
  loader-side cause is fixed by `is_retired_listing` in
  `fafnir/ingest/security_master.py`; a warehouse still accumulating these is
  running code that predates it. A ticker a *rename* moved away from is covered
  too, by `repo.renamed_away_securities`, which weighs the echo against the
  renamed security's former name (`core.symbol_change.detail.old_company_name`),
  its current name and the rename feed's name. A rename applied before that was
  recorded has no former name on file, and a vendor spelling variant ("Mattr
  Corp. (MAPP)") matches none of them, so those echoes still re-mint -- until a
  `security merge` folds one back in, which records its name on the rename
  (`detail.echo_names`) and stops the next one.

- **Names differ → genuine ticker reuse.** A new issuer took a dead ticker, and
  two rows is *correct* (0009). Nothing to repair. Say so and leave it open, or
  escalate to have the check taught about this pair — do not close it as though
  the data were wrong.

**Close with `security merge <victim_id> <survivor_id>`, by id.** It folds the
duplicate onto the row holding the history and closes the flag itself — but only
for a ticker that is single afterwards, which is the correct behaviour. Two rules
that decide whether the merge is right:

- **Keep the oldest row.** It holds the ticker history back to 1900 and the
  identifiers; the re-minted row holds neither.
- **Read the `Would record ...` line before merging into a live renamed
  security.** When the victim holds a ticker the survivor was renamed away from,
  the dry run says the merge will record the victim's name on that rename, and the
  next load then declines the vendor's entry. No such line, and the tickers
  differ, means no applied rename links them: `is_retired_listing` would only see
  **delisted rows by normalised name** for the victim's ticker, so unless one
  remains under the victim's name, the next load re-mints it. Keep one retired row
  per ticker in that case.
- **What else follows the history** (`repo.SECURITY_REFERENCES`, 3.80.1). The
  victim's SIC classification moves only for a scheme the survivor has none of (the
  survivor's run of intervals wins), and its attribute snapshots are dropped, like
  its company profile. A victim named by the forecast store (a pending target, or
  an asset class's proxy) is refused even with `--force`: a run is immutable (ADR
  0039), so repointing it is the forecast owner's decision, not a merge's.

Three shapes need more than the merge itself:

- **A SPAC merger the feed never sent as a ticker change** (COLA → SAIQ,
  2026-10-06). The old ticker is delisted, so `merge-rename` refuses ("not a listed
  security") and nothing retargets a delisted row. Merge the **old row into the live
  new one** (`security merge <old_id> <new_id>`; it takes security ids, victim
  first). Keeping the old row instead just gets the new ticker minted again.
  - The old row's ticker period and identifiers (the SPAC's CUSIP, ISIN and CIK)
    are deleted with it.
  - `--note` is stored only on the duplicate-identity flags the merge closes, and a
    two-ticker pair has none.
  - So write the lineage and identifiers into a note that persists, such as the
    overrides of the clearing step below.
- **The OHLC guard tripped by vendor restatement**: one-cent or sub-cent
  differences, with closes otherwise equal. Never `--force`. Instead:
  1. Confirm the survivor holds every one of those dates.
  2. Delete the disagreeing bars **on the victim** with `prices delete`.
  3. Re-run the dry run until it shows 0 disagreeing, then merge.
  4. `override revoke` the delete overrides the merge re-points onto the survivor.
     There they sit over the survivor's own stored bars, and would only stop the
     loader updating those sessions.
- **Victim flags whose twin on the survivor is already closed** move across
  **open**, because the merge drops a victim flag only against an *open* twin.
  Resolve each one by id afterwards, citing the twin's id and how it was closed
  (WKEY → WQEY, 2026-10-07: six copies of accepted outliers).

`security dedupe` cannot fold a ticker whose rows name two different companies,
which rules it out for most real cases; reach for `merge` by id instead.

**Escalate**, do not merge, when the names differ and it is genuine ticker reuse:
two rows is correct there and the merge would destroy an issuer.

---

## `security_missing_classification` — a listed security with no sector/industry

Informational, and repair-first. `sector` and `industry` ride in on the company
screener with every universe load, so a listed security without them means either
the vendor omitted the fields for that symbol or the write path dropped them.

**The count is the diagnostic.** One security is a vendor omission. The whole
active universe at once is a single write-path regression wearing thousands of
flags — in 2026-08 an `upsert_security` that assigned `sector_id` from `EXCLUDED`
without `COALESCE` blanked 26,393 rows over eight days, and every night reported
success. Resolving those individually would have been the worst possible response.

Since #109 the check reads the classification readers see,
`core.v_security_classification`. That is the feeding vendor's: for a security
Sharadar feeds, Sharadar's TICKERS names mapped onto fafnir's, else `core.security`'s
pair. Split the count by who supplies it:

```sql
SELECT c.attributes_source,
       count(*) FILTER (WHERE c.sector_id IS NULL OR c.industry_id IS NULL) AS unclassified,
       count(*) AS listed
  FROM core.security s JOIN core.v_security_classification c USING (security_id)
 WHERE s.is_actively_trading AND s.delisted_date IS NULL
 GROUP BY 1;
```

**Repair** depends on the source:
- **`sharadar` with no industry:** a Sharadar name fafnir's vocabulary lacks. Find it
  in `core.vendor_security` (`sector`, `industry` of the linked key). The fix is an
  alias in `sharadar_map.INDUSTRY_ALIASES` and in the view's list (a new migration
  re-defining `core.v_security_classification`, as 0040 did), which a test holds equal.
  That is a code change: propose it. Before 0040 (2026-10-28) Sharadar's Morningstar
  names (`Medical Devices`, `Oil & Gas E&P`, 67 more) had no alias, and 1,660 listed
  securities showed Sharadar's sector with no industry.
- **`fmp`, or Sharadar's sector did not map:** the pair is `core.security`'s. In FMP's
  night, run `fafnir ingest securities` on a build that carries the screener
  classification through `upsert_security`. In Sharadar's night that loader does not
  run, so the gap is Sharadar's (its sector is missing or unmapped).

Then `fafnir db refresh-marts`, so `mart.security_latest`, and therefore
`screen_securities`, agrees. `dq recheck` closes the flag once the classification is
there.

**Resolve when** the universe load has run since and the security is still
unclassified: that is the vendor's gap, not the warehouse's. Say which in the note.

---

## `symbol_change_conflict` — two live claims on one ticker

**Never resolve with `fafnir dq resolve`.** The nightly sweep re-detects the
conflict and re-flags it, so a resolve changes nothing. The terminal state lives
in `core.symbol_change` (0018), and two commands write it — both of which close
the flag for you.

**Read `detail.reason` first.** Two different refusals raise this flag:

- **"... a rename does not change what an instrument is"** or **"... plus the
  designator letter ..."**: the sweep's instrument guard (ADR 0012) refused a
  rename that would move a share onto its own warrant, right or unit ticker, or
  back (`ABCD -> ABCDU`, `ZKP -> ZKPU`). That is the vendor shuffling one SPAC's
  tickers, never a rename. It cannot clear itself, and `merge-rename` refuses it
  too. Close it with `fafnir security dismiss-rename <OLD> <NEW> -m "<why>"`.
- **"new ticker already belongs to another listed security ..."**: two live
  claims on one ticker. Diagnose below.

**Diagnose** — the two cases look identical in `fafnir status` and need opposite
treatment:

```sql
SELECT f.detail->>'reason' AS reason,
       f.record_key->>'old_symbol' AS old_sym, f.record_key->>'new_symbol' AS new_sym,
       o.cusip AS old_cusip, n.cusip AS new_cusip, o.cik AS old_cik, n.cik AS new_cik,
       (SELECT max(trade_date) FROM core.daily_price WHERE security_id = o.security_id)
         AS old_last_bar
  FROM ops.data_quality_flag f
  LEFT JOIN core.security o ON o.primary_symbol = f.record_key->>'old_symbol'
  LEFT JOIN core.security n ON n.primary_symbol = f.record_key->>'new_symbol'
 WHERE f.check_name = 'symbol_change_conflict' AND f.resolved_at IS NULL;
```

- **CUSIP/ISIN agree → one company, two rows.** A real rename that a
  security-master load beat the rename sweep to. Merge:
  `merge-rename <OLD> <NEW> --dry-run` **always first**, then without, then
  `fafnir db refresh-marts`. It refuses unless the identifiers and the overlapping
  OHLC agree — **read the blockers, never `--force`** (rule 4).
- **Identifiers differ, or both still trading → not a rename.** A pre-launch
  ticker shuffle, or the same change emitted both ways. Neither can ever clear
  itself. `fafnir security dismiss-rename <A> <B> -m "<why>"`. The `-m` is
  required: it is a judgement about the *feed*.

If neither fits, re-run `fafnir ingest symbol-changes`, which retries every
non-terminal row.

**From Sharadar** (`detail.source = 'sharadar'`, #93): `ingest sharadar-universe`
resolved the rename through the security's Sharadar link and raises the same flag,
with the same record_key, so the commands above apply.
- **`detail.reason = ticker_mismatch:<T>`**: Sharadar says the linked security
  moved from OLD to NEW, but fafnir has it on `<T>`. Either the link is wrong
  (`vendor link show <T> --evaluate`, then `vendor link reject`), or fafnir missed
  a rename: compare `core.symbol_change` for `<T>`.
- **Closed by** the next `sharadar-universe` run, once the security is on the new
  ticker, as the FMP sweep closes its own.

**The sweep now closes this flag itself** when a retry applies the rename — in the
same commit as the rename, matched on the `(old, new)` record_key — and clears
leftovers from before that existed the next time it sees the terminal row. So a
conflict flag on an *already-applied* rename needs `ingest symbol-changes`, not an
operator. Before that fix, MAPP→MATR sat open for nine days after its retry
succeeded and no command could reach it. Dismissed and ignored rows are untouched.

---

## `tracked_symbol_unknown_to_source` — a declared symbol the vendor won't return

**Resolve when** the fund closed — but retire it properly first:
`sudo -u fafnir /opt/fafnir/.venv/bin/fafnir track rm <SYM> --closed <date>`. **Escalate** a typo in
`track add`; the operator added a symbol that does not exist, and only they can
say what they meant.

---

## `security_delisting_contradicted` — the vendor has bars after a delisting

Warn. FMP's delisted feed reported a delisting, and its price feed has bars
**after** the date, so the sweep did not stamp it (ADR 0014). The security is still
listed and loading. `detail` holds:

- `feed_venue`, the venue the feed says it left;
- `bars_after`, `first_after` and `last_after`;
- `median_volume_before_20` and `median_volume_after`.

The record key is `{"symbol", "delisted_date"}`: one feed record.

**Diagnose.** The bars cannot tell a move between listed venues from a move to OTC:
GRP-UN kept printing after it left the NYSE for OTCQX. Volume will not tell them
apart either: USAC traded 18% of its median on its first TXSE day. Look for a public
notice: the issuer's investor relations or press releases, or the new exchange's
listing alerts.

**Decide**, after showing the dry run and getting an explicit yes (standing rules 2
and 6):

```bash
# It moved to another listed venue (ET: NYSE -> TXSE on 2026-10-05):
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir security venue-transfer <id> --venue TXSE \
    --date <first session on the new venue> -m "<from>->TXSE <date> (<source>)" \
    --by claude --dry-run
# It left for OTC, or stopped trading:
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir security delist <id> --date <date> \
    -m "<why> (<source>)" --by claude --dry-run
```

Then `fafnir db refresh-marts`.

- **`venue-transfer`** accepts this flag, which is how the sweep declines the
  record from then on (`known_transfer`). It also reverses a stamped delisting,
  and records the venue as an override the nightly load keeps.
- **`delist`** stamps the delisting and resolves this flag.
- **Refused because another security holds the ticker**: fold that duplicate in
  with `security merge` first.
- **Neither is clear**: leave it open. The sweep declines the record every night
  while the flag is open (`pending_decision`), so the security keeps loading.

**Never a bare `dq resolve`.** It frees the slot, the sweep asks the vendor again,
and once the record is past its 60 days it is stamped by default.

**From Sharadar** (`detail.source = 'sharadar'`, #93): `ingest sharadar-universe`
found a `delisted` event the security's own stored bars contradict (`detail.reason`:
`traded_after` or `precedes_first_bar`, with `first_bar`/`last_bar`). It declines the
record the same way while the flag is open or accepted, so the same decisions
apply. Check the link first: a wrong link puts another issuer's delisting on this
security (`vendor link show <SYM> --evaluate`).

**Close with:** `security venue-transfer` (accepts it) or `security delist`
(resolves it).

---

## `security_inactive_but_trading` — the vendor turned a still-trading row inactive

Info, from FMP's universe load (Sharadar's variant is below). The universe load copied the vendor's `isActivelyTrading: false` onto a row
whose last bar is within 5 sessions. FMP did this to ET, and five others, the week
they moved to TXSE, while quoting their prices. The security stays in the nightly
price universe while it has a bar in the last 30 days, so nothing is frozen. This
flag is the early warning, often before the delisted feed reports a move.

**Diagnose.** Bars after the flag's `last_bar` mean it is still trading: look for a
public notice of a move. No bars for weeks means a wind-down the vendor reported
promptly.

**Close with:**

- a move: `security venue-transfer`, which resolves it and holds the row active
  against the next load;
- a wind-down: `dq resolve` with the evidence once the bars have stopped. The
  security drops out of the price universe 30 days after its last bar.

### The Sharadar variant: a fed row held inactive (warn)

`detail.source = 'sharadar'`. `ingest sharadar-universe` step 4 raises it on a row
Sharadar feeds and lists live, with a traded bar (volume > 0) in the last 5
sessions, that fafnir holds inactive. Zero-volume rows do not count: Sharadar keeps
printing them for a halted listing. Most
are renames FMP's delisted feed called delistings (NLOK→GEN, LVHB→BUFF), fed by
permaticker since the cutover. `detail.next` names the decision:

| `next` | Meaning | Decide with |
|---|---|---|
| `relist` | nothing else holds the vendor's ticker (`vendor_ticker`; `rename` dates the move) | `security relist <id>`: dry run, then on an explicit yes |
| `venue_transfer` | same ticker, another venue (`vendor_exchange`, e.g. TXSE) | `security venue-transfer`, as above |
| `pending_decision` | a `security_delisting_contradicted` flag is open | that flag's decision first |
| `earlier_issuer` | the row holds bars and a delisting from before its link (`link_from`): a reused ticker | `security split-history`, then relist |
| `held` | `held_by`, another row with history, trades under the vendor's ticker | `security merge <held_by> <id> --across-vendors`: dry run, then on an explicit yes |

**Never `dq resolve` it**: the next nightly raises it again (the matrix above), and
the step closes it itself when its condition goes.

**`held` is one company held twice, usually.** `held_by` is FMP's re-mint after
the rename, with FMP's history; a plain `security merge` refuses the pair (half-cent
rounding, FMP's adjusted re-serve of older history, a new CUSIP), and `--force` is
never the answer (rule 4). `security merge <held_by> <id> --across-vendors` is: it
proves identity from the vendor (the fed key listed under the re-mint's ticker, a
matching CIK, today's closes within 1%), keeps the fed row's bars, and relists it.
Read its dry run for:
- **`BLOCKER: cik differs`**: another registrant. Report it; it is not a rename. A
  company that changed registrant (a redomicile, a holding-company reorganisation,
  a de-SPAC, a legal acquirer renamed: MTMT/MPU, HHC/HHH, NCAC/PBM, HTA/HR) does not
  block: the vendor's master gives the fed key the victim's CIK, and the dry run
  reports the difference instead. The blocker names the vendor's CIK when it has
  one.
- **Bars that do not join**: the re-mint's prefix on another scale. Do not pick
  `--unjoined drop` or `carry` yourself: the choice is the operator's, with the
  ratio and the span in front of them.
- **A victim split before the survivor's first bar**: run `vendor correct
  --split-bearing --dry-run` on the merged row afterwards.

Where `held_by` holds two issuers (BUFF held Blue Buffalo, then a copy of the
fund), separate them instead; the fund's row then reads `relist` (operations.md,
"A fed security held inactive").

---

## `vendor_xref_unmatched` — no Sharadar identity for an FMP security

Warn; `info` for a mutual fund. `fafnir vendor link` (#62) found no Sharadar
permaticker this security can be linked to. The record key is `{"vendor":
"sharadar"}`, one flag per security. `detail.reason` says why, and
`detail.candidates` lists what was considered:

| Reason | Meaning | `candidates` |
|---|---|---|
| `no_candidate` | No Sharadar stock or fund shares a ticker with it over an overlapping span | `taken_key` (another security's link holds it), `rejected_key` (a person said no), `no_overlap_key` (the ticker matched, the dates did not) |
| `no_bars` | The security has no bars, so no span to compare: usually a re-mint shell | as above |
| `price_disagrees` | A candidate had 4+ sampled bars and they did not agree | `vendor_key`, `ticker`, `agreed` of `of`, and the `samples` (date, `fmp`, `sharadar`) |
| `insufficient_overlap` | No candidate had 4 sampled bars to compare | as above |
| `not_covered_asset_type` | A mutual fund (`asset_type = 'fund'`, or `is_fund` and not an ETF with no candidate): Sharadar does not price them | as for `no_candidate` |

**Diagnose.** The link's evidence is in the database, never in a post.
- **`taken_key`:** another security already holds the permaticker, which usually
  means a duplicate identity. Look for `security_duplicate_identity` on the same
  ticker.
- **`price_disagrees`:** the candidate's `samples` hold both closes. A constant
  ratio between them (2, 1/10, …) is a split on one side only; noise is a different
  issuer. `duk -S db ph <SYM>` against `duk -S sharadar ph <SYM>` shows the whole
  overlap.
- **`no_bars`:** a shell with no history. `security dedupe` folds those.
- **`not_covered_asset_type`:** expected. Nothing to do.

**Decide.** A link a person makes is #63's (`match_method = manual`); the engine
never moves one. Until #63 ships there is no command for it: report, do not write
links by hand.

**Close with:** the next `fafnir vendor link` that links it, which resolves the flag
itself. A `not_covered_asset_type` flag may be accepted (`dq accept`) with a note.

---

## `vendor_xref_ambiguous` — more than one Sharadar identity fits

Warn. `fafnir vendor link` could not choose. `detail.reason`:

- **`several_agree`:** two or more candidates agreed on price, and no identifier
  (CIK, CUSIP) singled one out. That means share classes, or a vendor duplicate.
  `candidates` lists them with their agreement.
- **`duplicate_of_linked`:** one permaticker won for several FMP securities, and
  `candidates[0].linked_security` is the one linked to it (the claimant live on the
  vendor's current ticker). This row is another `security_id` for the same issuer,
  almost always a rename the loader missed: the old ticker's row and the new
  one's, each holding the history FMP serves under both. Fold it into the linked
  security, after a dry run and an explicit yes:
  - **FMP's row on a ticker the vendor renamed the key away from** (the usual
    shape: 909 of 929 on 2026-11-11; MICS into RIME) →
    `security merge <security_id> <linked_security> --across-vendors`. The guard
    reads the vendor's rename away from the victim's ticker, the CIK and the last
    shared prices; the survivor keeps its identifiers, and the victim's ticker
    period is recorded in its history up to the rename (operations.md, "An FMP row
    left on a former ticker"). A CUSIP that differs is reported, not a blocker; a
    delisted key is fine. A CIK that differs (a SPAC and the company it became)
    needs `--registrant-changed`, which is the operator's decision, not yours.
  - **Otherwise** → plain `security merge <security_id> <linked_security>`. It
    moves the link and the history the linked row lacks, and refuses when an
    identifier differs (a rename's new CUSIP) or the overlapping bars disagree,
    which it did for 306 of 319 in #64: propose `--force` only with the blockers
    read and the operator's yes, never as a batch.

  Both: read the dry run's victim-only bars and actions before the yes. On
  2026-11-11 the plain dry run of MICS showed FMP's 1995 11:10 split "already held"
  on RIME, so the operator's 6:5 replacement was not overwritten.
- **`key_claimed_twice`:** as above, but no claimant is live on the current ticker
  (a chain of delisted rows, usually), so none was linked. `candidates` names the
  key and `also_claimed_by`. Fold the rows, then the next `vendor link` links the
  survivor.

**Close with:** the fold (the next `vendor link` resolves this flag, or links the
survivor), or a manual link (#63).

---

## `vendor_history_disagrees` — a linked security's history to correct

Warn. `fafnir vendor link` linked the security, and some of its sampled raw
closes disagree with Sharadar's `closeunadj`. Sharadar is the reliable vendor
(plan decision of 2026-10-20), so the disagreeing bars are what to correct. The
record key is `{"vendor": "sharadar", "vendor_key": ...}`. `detail` has the link's
`basis`, `agreed` of `of`, and the disagreeing `samples` (date, `fmp`, `sharadar`).
Vendor data: never posted.

- **`basis = price_history`** (4 of 5 agree): one old bar off, usually a split or a
  bad print on one side.
- **`basis = latest_price`:** only the latest sample agrees. A constant ratio
  before some date is FMP history back-adjusted and stored as raw. Noise is
  another instrument's prices under the ticker.
- **`basis = identifier`:** no sample agrees, and a shared CIK or CUSIP made the
  link.

**Diagnose.** `fafnir vendor link show <SYM> --evaluate` prints the link, its
basis and the samples. Before you trust a `latest_price` or `identifier` link,
compare the names: the confidence is low on purpose.

**Decide.** A wrong link is a `vendor link reject` (it closes the link): propose
it, never run it. A right link with a wrong history is `fafnir vendor correct`
(#75), which replaces the disagreeing bars under ADR 0015 and keeps each replaced
bar in `ops.vendor_correction`. It is a bulk write: propose the operator's run,
with `--dry-run` first; do not run it yourself.

- **The flags still open hold a split** (all 681 on 2026-10-28). The first
  correction held them back because Sharadar is not always the right side of a
  split or an ADR ratio. Propose them one security at a time with `--symbols`,
  after reading the samples: a constant ratio is a scale to correct; noise is
  another instrument (a link question).
- **The row is fed.** Since the cutover every linked row is. The command reaches
  fed rows from the release after v3.0.3; up to v3.0.3 it finds `0 linked
  securities`, and `--split-bearing` reaches only rows holding Sharadar's splits.
- **A split FMP made up to match its wrong scale** (ADS: FMP's history sat at a
  constant multiple, and FMP lists a split with nothing behind it in Sharadar's
  as-traded closes) stays on file after the correction: propose its
  `actions delete` in the same repair. When FMP's volume moves with its wrong
  prices, propose `--volume sharadar`.

**Close with:** `vendor correct`, which resolves the flag itself once every sampled
date agrees; or the rejection. A sampled date it did not correct is an
operator-edited bar or a bar Sharadar's own data fails validation on: report it.

---

## `sharadar_split_ratio_mismatch` — Sharadar's ratio and its ACTIONS disagree

Warn, once per security. `fafnir ingest sharadar-prices` (#75) recovers raw bars with
the product of the ACTIONS splits after each date. On some bars SEP's own
`closeunadj / close` disagreed with that product beyond the two closes' 3-dp
rounding, so those bars were recovered with the vendor's ratio instead and still
loaded. Record key `{"vendor": "sharadar", "vendor_key": K}`; `detail` has the bar
count and the first and last such dates.

Only the bars a run *writes* are counted. A row it reads and does not write
(another vendor's bar kept on a fed security, a date set aside or quarantined, a
bar compared `--as-if-fed`) is counted `ratio_mismatch_unwritten` in the run's
`params.counts`, and not flagged. Before that fix, the revisions the nightly reads
for old dates flagged securities whose stored bars were all FMP's. So for a flag
raised before it, look first at the source of the stored bars on `first` and
`last`. If they are FMP's, nothing was recovered with the vendor's ratio, and a
`dq resolve` saying so stays closed.

The key is the security, not a bar: a flag back after a resolve may name other
dates. Compare `detail` with the closed flag's before calling it the same condition.

**Diagnose.** A constant ratio over a date range that ends at a date is a split
ACTIONS lacks (or records on another date): the stored raw bars are right, and the
adjustment factors, built from ACTIONS (#73), are missing that split. Compare
`duk -S db ph <SYM>` across the range's end with the security's actions
(`fafnir actions list`).

**Decide.** A missing split is an `actions add` (operator row), proposed with the
evidence, then `fafnir adjust` for the security. A ratio that varies bar to bar is
the vendor's own noise: `dq accept` with the note.

**Close with:** the action added and the factors recomputed, or `dq accept`.

---

## `vendor_history_overlap` — one FMP row holds another issuer's era

Warn. `fafnir vendor overlap` (#68) found history a reused ticker glued onto an FMP
security. FMP files every issuer of a ticker on the row that holds it today, so BID
held Sotheby's 2003–2019 as well as its current issuer. The flag is on the FMP
security. Its record key is `{"vendor": "sharadar", "vendor_key": K, "kind": ...}`,
and `detail` has the range (`from`, `to`), its `bars`, and the security's own
`linked_key`:

| `kind` | Meaning | Extra `detail` |
|---|---|---|
| `dead_issuer` | A dead Sharadar issuer that #71 would mint (ADR 0016 §3) shares a ticker with this security, which holds bars inside its price span. #71 will not mint `K` while this is open | `agreed` of `of`, and the `samples` (date, `fmp`, `sharadar`) |
| `earlier_history` | The security is linked to `K`, and its bars start over 30 days before `K`'s first price (where that is after Sharadar's December 1997 start) | none |

**Diagnose.** Vendor data stays on the host; post counts only.
- **`dead_issuer` with agreeing samples:** this row holds the dead issuer's bars.
  - If the row is itself delisted and unlinked, it *is* the dead issuer: propose
    `vendor link accept --vendor-key K` (rule 12: propose, never run).
  - Otherwise propose the vendor-assisted path in
    [operations.md](../../../../doc/operations.md#separating-two-issuers-held-on-one-security):
    `vendor mint-delisted --permaticker K --allow-overlap`, then `security
    split-history … --into-security-id <minted row>`, each with `--dry-run` first.
- **`dead_issuer` with disagreeing samples:** the bars are another issuer's. Minting
  `K` with `--allow-overlap` moves nothing.
  - First compute FMP/Sharadar per sample. A ratio scattered over 10% or more is
    another instrument: a preferred series or a note beside the common, another share
    class, or a later issuer of a reused ticker. One constant factor (×0.1, ×0.56) is
    the **same** issuer at FMP's wrong scale: repair the scale, and do not mint.
  - A ratio near 1 that misses the 1 bp tolerance is either a sibling trading at the
    same level (a $25 preferred series, a SPAC unit beside its $10 share) or the
    same bars slightly off. Look before choosing.
  - **Accepting a `dead_issuer` flag lets the next bulk `vendor mint-delisted` mint
    `K`.** The mint holds back only permatickers with an *open* flag. Accept only
    where minting is the repair.
- **A dead warrant, right or unit** (ADR 0012) is never minted. Sharadar files a
  SPAC's unit as a common stock's secondary class, and a dead one under a numbered
  ticker (`HCMAU1`). Where the deployed `vendor overlap` prints "dead issuers not
  evaluated, out of scope (ADR 0012)", it skips these and resolves their open flags
  with a note naming the kind. On an older build, leave them open: an accept would
  let the mint create them.
- **`earlier_history`:** compare the bars just before `to` with those after it
  (`duk -S db ph <SYM>`). A level jump where `K` begins is an earlier issuer: the
  same split, into a row minted for that issuer (if Sharadar knows it, it shows up
  as a `dead_issuer` flag too). A smooth history means FMP has more of this
  issuer than Sharadar does: `dq accept` with the evidence.

**Close with:** the repair, after which the next `vendor overlap` resolves the flag
(it resolves every open flag whose overlap is gone); or `dq accept` with a note.

---

## The `dorq_*` family — dorq's judgement of a bar

Written by `fafnir dq run --engine dorq` (or `both`) **only with `--no-shadow`**
(`[dq] dorq_shadow = false`). Until the shadow period meets the cutover criteria
(dorq plan §8), dorq writes to `<dorq_shadow_dir>/<as-of>.jsonl` instead
(`/var/lib/fafnir/dorq-shadow` on the host) and the queue carries none of these.
`doc/dorq.md` covers the engine.

**A shadow `--full` run replaces that night's file.** `dq run --engine dorq --full`
writes `<as-of>.jsonl` for the market's latest session, which is the file the night's
run already wrote. The next night's `dq compare` then measures "new per night" against
a whole-history file, so that night's figure is meaningless. Copy the night's file
aside before the run (the shadow directory is readable by `claude`), and say in the
report which night is affected. See [dorq.md](../../../../doc/dorq.md#what-a-run-does).

A `dorq_*` flag is not a threshold crossing. dorq weighed the explanations of a
bar — a bad print, a scale error, an unreported split, a feed outage, a real move —
and `detail.p_error` is the probability that the bar is a **data error**. Read
`detail` before anything else:

| Field | What it tells you |
|---|---|
| `code`, `check` | dorq's check (`DQ201` bad-print …); `dorq explain <code>` prints its page |
| `p_error` | P(data error). `error` severity is ≥ 0.9, `warn` ≥ 0.6 |
| `hypotheses` | each explanation's posterior: the runner-up says what else it could be |
| `evidence` | the terms behind it (jump size, reversion, volume ratio, tick grid, peers) |
| `suggested_action` | the repair dorq proposes: a `kind` (`delete_bars`, `add_split`, `rescale`, `redate_split`, `split_history` …) and its fields. The table below maps each to a fafnir command |
| `provisional` | the newest bars: no "after" yet. The next night judges them again |
| `dorq.version`, `dorq.config_hash` | which binary and settings wrote it |

**Diagnose with the evidence, not the price chart alone.** Compare `p_error` with
the runner-up hypothesis. A `dorq_bad_print` at 0.62 whose runner-up is
`market_move` at 0.38 is a coin with a bias, not a verdict. Read the bars around it
with `price_history`.

**The map to repairs.** Each code has the repair the outlier classification found
by hand (`references/outlier-classification.md`, sections in brackets):

| Check | Repair | Close with |
|---|---|---|
| `dorq_bad_print`, `dorq_ohlc_close_mismatch` | `prices delete` after probing the vendor (§2f, §3) | the repair, then `dq recheck` |
| `dorq_unreported_split`, `dorq_cohort_move` | `actions add --split N:D` (§2d) | the repair, then `dq recheck` |
| `dorq_scale_shift` | `prices rescale` over the era (§2i) | **Never** — see below |
| `dorq_date_shift` | `prices shift` (§2i) | the repair, then `dq recheck` |
| `dorq_history_segment` | `security split` (§2h). At a change of vendor (the message names both; dorq 0.19, DE-26) it is one vendor's history at another level: `vendor correct` the era from the right one, not a split | the repair, then `dq recheck` |
| `dorq_split_misdated` | `actions redate` (§2c) | the repair, then `dq recheck` |
| `dorq_split_without_jump`, `dorq_split_double_applied` | an action or bar repair | **Never** — see below |
| `dorq_split_ratio_mismatch`, `dorq_dividend_implausible` | correct the action on file | the repair, then `dq recheck` |
| `dorq_bad_context_row` | correct or delete the action on file (`actions delete`, then `actions add`). A skipped split can also surface as `dorq_unreported_split`: fix the row first | the repair, then `dq recheck` |
| `dorq_missing_run`, `dorq_cohort_gap` | `ingest prices --allow-secondary --symbols … --from … --to …` on an FMP-fed security; on a Sharadar-fed one, [the backfill](#re-fetching-a-bar-what-each-feed-allows) | the repair, then `dq recheck` |
| `dorq_load_cohort` (DQ306, dorq 0.19) | one load fault across `detail.members`, in the bars loaded on the record key's day (`loaded_on`, UTC): with `codes` `carry`, sessions filled as zero-volume copies of the close before. Re-fetch the members' bars that load wrote, once ([per feed](#re-fetching-a-bar-what-each-feed-allows)), not member by member | the repair; `dq recheck` never closes it (cross-sectional), so resolve it by hand once the members' bars are right |
| `dorq_frequency_gap` | a thin series dorq reads as weekly or monthly, missing whole periods: re-fetch them from the feeding vendor ([per feed](#re-fetching-a-bar-what-each-feed-allows)). If the vendor has no bar, the security did not trade | the repair, then `dq recheck`; **accept** a period with no trading |
| `dorq_stale_feed` | as `stale`. fafnir leaves out stale-feed reports on securities not actively trading, by `stale`'s own rule, so every one here is on a security still trading | as `stale`. `dq recheck` closes it once the security stops trading |
| `dorq_repeated_price` | as `stale` | as `stale` |
| `dorq_zero_range_with_volume` | re-fetch the bar ([per feed](#re-fetching-a-bar-what-each-feed-allows)). Check first for a cash takeover pinning the price (below) | the repair, then `dq recheck`; **accept** a deal-price pin |
| `dorq_move_on_zero_volume` | probe the vendor (§3), then re-fetch the bar ([per feed](#re-fetching-a-bar-what-each-feed-allows)); `prices delete` if it re-serves an indicative quote | the repair, then `dq recheck` |
| `dorq_volume_scale_shift` | `prices rescale --factor 1 --volume-factor V` over the era (§2i), or re-fetch it ([per feed](#re-fetching-a-bar-what-each-feed-allows)) | the repair, then `dq recheck` |
| `dorq_non_session_bar` | `prices delete --non-session`, after the weekday check under `outlier`: a history dated a day early wants `prices shift` (§2i) | the repair, then `dq recheck` |
| `dorq_precision_shift` | an era of computed, back-adjusted prices in the raw feed (WZRD, SMUP): `prices rescale` it to as-traded once an outside source confirms the scale (§2i) | the repair, then `dq recheck` |

NAV-priced funds never carry `dorq_zero_range_with_volume` or the volume checks:
the `nav_funds` profile in dorq's `priors/fafnir.toml` ignores them for those
series, because a fund strikes one price a day on no volume.

**Accept when** the evidence shows a real event dorq could not know about — a
halt, a tender at a fixed price — and say what it was. **Resolve** only a report
you judged wrong: the next run writes it again if its window still holds the bar,
and your note becomes a label for the next calibration (`dq export-labels`), so say
*why* it is not an error.

**Recheck** re-runs dorq over the full history of the securities with open flags
and closes each flag dorq no longer emits. When the binary has changed since the
flag was written, the note says so — a newer model, not a repair, may be what
closed it.

## `dorq_bad_print`, `dorq_unreported_split` — check for a cash dividend first

**On dorq ≤ 0.8.1** (`detail.dorq.version`), before any repair: is there a cash
dividend on file at the report's date (`fafnir actions list --symbol <SYM>`) that
explains the drop, `prev_close − dividend ≈ close`? dorq up to 0.8.1 ignores the
dividends on file, so a large distribution's ex-date drop reads as a bad print
(DQ201) or an unreported split (DQ203). That is about 140 a year, mostly December
fund distributions.

That is a known false positive. **Resolve** it, and put the dividend in the note:
`cash dividend 2.41 on file at the ex-date; prev_close 48.10 − 2.41 = close 45.69;
dorq ≤ 0.8.1 ignores dividends`. The note becomes a `market_fact` label for the
code (`dq export-labels`), which is what it is. Do not accept it: an accepted
`dorq_*` flag exports as a `data_error`. Do not delete the bar or add a split.
dorq's next release reads the dividend (doc/dorq.md, "Known false positives").

## `dorq_scale_shift` — an era stored at the wrong scale

**On dorq ≤ 0.8.1, check first for a split on file at that date whose ratio
matches the move**: `detail.hypotheses.explained_split` is present. dorq up to
0.8.1 reports such a split anyway when share volume does not shift with it,
about 100 a year. That is the known false positive, not an era at the wrong scale.
Report it with the split row (`fafnir actions list --symbol <SYM>`). **Don't
rescale**: the bars are right, and the split on file already explains them. It
stays Never-tier: the operator closes it.

Otherwise: never auto-resolve. A run of bars ×100, ×0.01 or ×1000 the level
either side, with no volume change to make it a split. The repair is `prices
rescale` over the **whole era** (outlier classification §2i). Resolving one flag
leaves every other bar of the era wrong, and the adjusted series built on it.
Report the era's bounds from `detail`, propose the rescale, and leave the flag to
`dq recheck` once the operator has run it.

## `dorq_split_without_jump` — a split on file the bars never show

Never auto-resolve. Either the split is not real (the vendor fabricated or
duplicated it; `actions delete`), or the bars already carry it (the history was
stored adjusted, and the factor applies it a second time). Both corrupt every
adjusted price before the ex-date, and telling them apart needs the pre-split
levels (§2b, the AKR/HUN pattern). Report both readings with the numbers; the
operator decides.

## `dorq_split_double_applied` — the bars apply one split twice

Never auto-resolve. The level moves by the split's ratio at the ex-date and again
a few sessions later. One of the two moves is a vendor restatement, and every
adjusted price before it is off by the ratio. The repair is a rescale of the bars
between the two moves, after probing the vendor's payloads for which one is the
restatement (§3). Report; do not close.

## `dorq_zero_range_with_volume` — a flat bar on ordinary volume

Open, high, low and close are one price, on at least the series' median traded
volume, among nearby bars that do have a range. dorq reads it as a lost range: a
close copied into the other three fields, or a price at a scale that rounds the
range away (`price_scale_collapse`'s pattern).

**Check for a cash takeover first.** In a security's final sessions, a flat bar
on heavy volume is usually the deal price pinning the stock, which is a market
fact. On the first shadow night (2026-10-09), 640 reports had ranged bars nearby.
27 of them fell within 7 days of the series' last bar, including 20 of the 117 on
securities trading 10,000 shares a day or more. The largest:

| Symbol | Session | Flat at | Volume | Delisted |
|---|---|---:|---:|---|
| HOLX (Hologic) | 2026-04-07 | 76.01 | 101,956,189 | 2026-04-08 |
| EXAS (Exact Sciences) | 2026-03-23 | 104.91 | 21,562,141 | 2026-03-24 |
| RNAM (Avidity) | 2026-02-26 | 71.34 | 16,835,884 | 2026-03-02 |

Check `delisted_date` and the last sessions' closes. A delisting within days of
the bar, with the closes before it at or near one price, is the pin. **Accept**
it, and name the deal in the note.

Otherwise re-fetch the bar: `ingest prices --allow-secondary --symbols <SYM> --from
<d> --to <d>` on an FMP-fed security, and on a Sharadar-fed one what
[Re-fetching a bar](#re-fetching-a-bar-what-each-feed-allows) allows.
If the vendor serves the same flat bar on a price small enough for its range to
round away, it is `price_scale_collapse`'s case: report it, and do not resolve.

**Under dorq 0.8.0, most of these reports are something else.** 15,632 of the
first night's 16,272 were thin ETFs printing one 100-share lot a day, where a
single trade makes a flat bar. That is a dorq defect, to be fixed in dorq. Do not
work those one by one, and do not filter them in fafnir.

---

## The fundamentals flags — statements from SF1

Two writers. **The loader** (`fafnir ingest fundamentals`, #90) writes what it sees
row by row: quarantines and the version events. **`fafnir dq run`** (#102) writes the
set-based checks over the three statement tables. Every one is once per open
condition. A statement condition's `record_key` names the period
(`period_type`, `fiscal_date`), plus the `version_no` where the check reads every
current version, and the `statement` where the check reads more than one table. So
a restated version that still fails is a new condition, and one that passes leaves
the old flag to be resolved. The identity and the cash-flow tie are one condition
per period since 2026-10-28: `detail.versions` lists the failing versions, and the
figures are the latest one's.

**`dq recheck` re-runs the check's own query** for the checks the table marks, and
closes a flag it no longer selects at its severity: a vendor's fix, a restated
version that balances, a period that filed, or a recalibration of the check.

| Check | From | Severity | Closes by |
|---|---|---|---|
| `fundamentals_restatement` | loader | `warn` nightly, `info` backfill | judgement: operations.md › *What a restatement flag means* |
| `fundamentals_vendor_correction` | loader | `info` | judgement |
| `fundamentals_share_correction_held` | loader (3.86.0) | `warn` | judgement: the filing decides |
| `fundamentals_estimated_knowledge_date` | loader | `info` | judgement |
| `fundamentals_unlinked`, `fundamentals_missing_period_label`, `fundamentals_filing_before_period`, `fundamentals_value_out_of_range`, `fundamentals_duplicate_period` | loader quarantine | as the loader sets | the row was not stored: fix the link or wait for the vendor. A `fundamentals_duplicate_period` on a first-reported (`AR*`) row from before the later-filing fix is not a vendor fault: see doc/backfill.md › *A backfill from before the later-filing fix* |
| `balance_sheet_identity` | `dq run` | `error`; `info` for temporary equity | **`dq recheck`**, else judgement: operations.md › *Investigating a balance-sheet-identity failure* |
| `cash_flow_tie`, `cash_balance_tie` | `dq run` | `warn` | **`dq recheck`**, else judgement |
| `fundamentals_gap` | `dq run` | `info` | **`dq recheck`** once the period loads, else judgement |
| `fundamentals_stale` | `dq run` | `warn` | **`dq recheck`** |
| `fundamentals_coverage` | `dq run` | `info` | **`dq recheck`** |
| `fundamentals_currency_mismatch` | `dq run` | `info` | **`dq recheck`**, else judgement |
| `fundamentals_unmapped_fields` | `dq run` | `info` | a map change and a migration |
| `fundamentals_ttm_incomplete` | `dq run` | `info` | **`dq recheck`**, else judgement |
| `fundamentals_negative_impossible` | `dq run` | `error`; `info` for a financial company's revenue | **`dq recheck`**, else judgement |
| `fundamentals_suspicious_zero` | `dq run` | `info` | **`dq recheck`**, else judgement |
| `fundamentals_implausible_filing_lag` | `dq run` | `warn` | **`dq recheck`**, else judgement |
| `fundamentals_ytd_suspect` | `dq run` | `warn` | **`dq recheck`**, else judgement |
| `fundamentals_version_chain` | `dq run` | `error` | a repair, then **`dq recheck`** |

**Read the versions before anything else.** Every statement question starts here:

```sql
SELECT version_no, known_from, known_to, knowledge_source, loaded_at, superseded_at,
       revenue, net_income
  FROM mart.v_income_statement_versions
 WHERE security_id = … AND period_type = 'quarter' AND fiscal_date = '…'
 ORDER BY loaded_at, version_no;
```

**The vendor is SF1, and the evidence is EDGAR.** The warehouse never edits a
statement value. A figure SF1 has wrong is fixed by SF1, and arrives as a correction
(the same version, a new row) or a restatement (a new version). So the outcomes are
two: **accept** a condition that is real in the filing (`dq accept`, saying what the
filing shows), or **resolve** one the vendor has since fixed, naming the run.

### `fundamentals_restatement` — a restated row differs from the version in force

The loader made a new knowledge version, known from the day it loaded it
(`observed`). One flag per security and run, listing the largest moves. A backfill
dates all of SF1's restated history to its own day, so those are `info`; from the
nightly, a restatement is news, so `warn`. What it means, and what to check, is in
operations.md › *What a restatement flag means*. Resolve once read: the version is
the record.

**A share count moving to 0** (`weighted_average_shares`, `..._diluted` or
`shares_outstanding` from non-zero to `0` in `detail.largest`, here or in a
correction) is not SF1's restatement but its rounding: under a deep reverse split
SF1's whole shares in today's terms round the old count away (#491). Since 3.80.0 the
loader never writes it, so a new flag of this kind is a bug: hold it and report. A flag
from before then: run `fafnir ingest fundamentals --zero-shares --symbols <SYM>
--dry-run`, then (an approved plan) without `--dry-run`, check the counts are back,
and resolve the flag naming the `fundamentals:shares` run. The flag lists only its
largest moves; the repair finds every zero.

### `fundamentals_vendor_correction` — SF1 changed a first-reported row

The filing did not change; Sharadar fixed its own record. The old row is
`superseded_at`, and the new one has the same `version_no` and knowledge dates. A read
with `load_as_of` before the run reproduces what fafnir held. Resolve once read. A
correction that moves `known_from` (a corrected filing date) moves what a backtest
could know, so say so in the note. A share count corrected to 0 is the case above
(*A share count moving to 0*), and the superseded row is what the repair restores.

An entry whose `moved` is `fiscal_date` is a **re-dated period**: SF1 moved the
period's end by days, the filing unchanged, and the loader moved its versions to the
new date (or, with `detail.redated` from a `fundamentals:redated` run, retired the
old date a load before the rule kept). Nothing a backtest could know moved. Resolve
once read.

**Read every share count in `moved`, not only the largest.** On 2026-12-06 a flag
listing Time Warner's FY1997 changes also held its FY2003 cover count corrected from
4,381,685,547 to 80,000,000,001; it was resolved on the FY1997 note, and the count
reached the market cap and the factor history (#515). A share count among the moves
is checked against the 10-K or 10-Q cover before the flag is resolved. A wrong one is
put back with `ingest fundamentals --restore-shares` (below). Since 3.86.0 the loader
holds a share correction of 5× or more itself.

### `fundamentals_share_correction_held` — SF1 corrected a share count 5× or more

Warn, once per open condition, keyed `{period_type, fiscal_date, version_no, column}`
on the statement table. Written by the loader (3.86.0, #515): a vendor correction of a
filed version moved a held share count by 5× or more either way. The held count stays,
and the row's other values were corrected. `detail`: `held`, `vendor`, `ratio`,
`known_from`, `vendor_key`, `mode`.

**Diagnose.** Read the filing's cover (`shares_outstanding`) or its income statement
(the weighted counts) on EDGAR, and the counts of the periods either side:

| The filing says | Means | Disposition |
|---|---|---|
| the held count (Time Warner's 4,381,685,546 against SF1's 80,000,000,001) | SF1's correction is the error | **accept**, citing the filing: the count stays held, and the loader writes no flag again while it is accepted |
| the vendor's count (a broken count SF1 fixed: a micro-cap's held count off by a reverse split) | SF1's fix | `ingest fundamentals --backfill --symbols <SYM> --allow-share-corrections --dry-run`, then the run (an approved plan); the dry run shows every other correction the full file carries, so read it first. Then resolve, naming the run |
| neither | both wrong | leave the count held; accept with the filing's figure in the note, and report it |

A correction loaded before 3.86.0 has no such flag: it was written, and listed in a
`fundamentals_vendor_correction` flag. Where the filing says the replaced count, run
`ingest fundamentals --restore-shares --symbols <SYM> --fiscal-date <period end>
--from-run <the run that loaded the replaced row> --column <the count> --note
"<the filing>" --dry-run`, then the run. Each count it prints is old → restored.

### `fundamentals_estimated_knowledge_date` — a restated period with no first report

SF1 holds only the restated row, so the period is known from the issuer's next
filing (plan §4.5, rule 3). It is `estimated` in every point-in-time read and in the
panel, where a researcher can exclude it. Resolve once counted. A count by decade is
in `scripts/fundamentals_report.sql`.

### `balance_sheet_identity` — assets ≠ liabilities + parent equity

Per period, over its current versions, beyond the larger of 0.5% of assets and 1M of
the reporting currency, once what SF1 leaves out of both liabilities and parent
equity is allowed for (`detail.reason`):

- **Not flagged:** assets over liabilities and equity where the period shows NCI
  income (SF1 has no balance for noncontrolling interest), or before SFAS 160 (periods
  ending before 2009-12-15) by up to 20% of assets: minority interest outside equity.
- **`info`, `temporary_equity`:** a parent deficit with a gap of 20% of assets or
  more, or a shell company. A SPAC's redeemable shares, a pre-IPO company's redeemable
  preferred: mezzanine equity, which SF1 also leaves out.
- **`error`:** `liabilities_and_equity_exceed_assets` (nothing SF1 omits explains
  it), or `unexplained`.

operations.md › *Investigating a balance-sheet-identity failure* has the steps.
Accept when the filing shows the line. The first run on production (2026-10-28)
wrote 144,841 per-version flags; recalibrated, about 34,000 periods remain (17,700
`error`).

### `cash_flow_tie`, `cash_balance_tie` — the cash flow does not add up

`cash_flow_tie`: operating + investing + financing + FX ≠ the net change in cash, per
current version, beyond 0.5% of the largest component or 1M. `cash_balance_tie`: the
change in `cash_and_equivalents` between consecutive balance sheets in force ≠ the
period's net change, beyond 2% of the balance or 1M, and 10% from 2018: restricted
cash, which SF1's balance leaves out and US GAAP's cash flow has included since then.
Discontinued operations make both fire. `cash_flow_tie` is one condition per period.

**Two gaps that cancel** are one balance sheet's cash out of line with the cash flows
either side: one `cash_balance_tie` on that balance sheet (`table_name`
`core.balance_sheet`, `record_key.item` = `cash_and_equivalents`), with `detail.cash`
against `detail.from_cash_flow`. A run of such gaps pairs from its start, so alternating
gaps flag every other balance sheet. A vendor value to check against the filing. Accept
a tie with the filing's reason. Both ties stay the largest fundamentals checks after the
2026-10-28 recalibration (about 75,000 and 34,000): a gap between two filings' figures
for the same cash is common, and SF1 carries no comparative column to tell a
reclassification from an error.

### `fundamentals_gap` — traded, with no statement for over 400 days

Between two periods in force, or before the first (counting from 1998). `info`: SF1's
coverage of the security has a hole. Compare the vendor master's `first_quarter` and
`last_quarter` (`core.vendor_security`, `vendor_table = 'fundamentals'`). A hole SF1
also has is accepted; one it does not is a load to re-run for that security. Once
the missing periods load, `dq recheck` closes it.

### `fundamentals_stale` — an active security's latest period is older than its cycle allows

On its own reporting cycle, the median spacing of its period ends in the three years
to its latest (`detail.allowed`): 200 days for a quarterly reporter, 300 for a
half-yearly one, 500 for an annual one such as a 20-F or 40-F filer. Keyed by the
latest `fiscal_date`, so a later stale period is a new condition.
**`fafnir dq recheck --check fundamentals_stale`** closes it once the security has filed
since, or stopped trading. Still open after a recheck: a delinquent filer (accept, if
so), a load that missed the security (`ingest fundamentals --symbols`), or a link
pointing at the wrong permaticker (`vendor link`).

### `fundamentals_coverage` — SF1 covers it, the warehouse has nothing

An active security linked to an SF1 entry with a `first_quarter`, and no statement in
force. **`dq recheck --check fundamentals_coverage`** closes it once statements load or
the security stops being one SF1 covers. Coverage by sector is in the `dq run` log.
Still open: the link is newer than the last load (re-run for the symbol), or the
loader quarantined its rows (`fundamentals_unlinked` for the same key).

### `fundamentals_currency_mismatch` — statements in another currency

One flag per security and reporting currency. Not an error: an ADR reports in its home
currency. The panel's price ratios are NULL for it, by design (ADR 0019). Accept.

### `fundamentals_unmapped_fields` — a column SF1 added that the map does not know

One flag per column name, for no security, counting rows and securities. **The
taxonomy's growth signal.** The values are kept in `extra.unmapped`. Deciding whether
it is a statement line item is a map change (`fundamentals_map.py`) and a migration
to type it; until then, accept, naming the decision.

### `fundamentals_ttm_incomplete` — a break in the quarterly series

Per security and fiscal year, the quarters in force whose trailing four are not
contiguous (labels consecutive, 8 to 18 weeks apart), past the series' first three. A
missing quarter, a mislabelled one, or a fiscal-year change. The panel falls back to
the fiscal year there. Accept a fiscal-year change; a missing quarter is a coverage
question for SF1. A year whose quarters are Q2 and Q4 alone is a half-yearly
reporter's, and not judged.

**Two quarters under one label, days apart, filed the same day** (GAP's 2013-01-29
and 2013-02-02) are one period SF1 re-dated that a load before the re-dating rule
kept twice, not a fiscal-year change. Never accept it: run
`fafnir ingest fundamentals --redated --dry-run`, then for real on a yes, and
`dq recheck --check fundamentals_ttm_incomplete` (and the cash ties, which the
duplicate also breaks) closes what it caused.

### `fundamentals_negative_impossible` — a negative revenue, total assets or share count

`error`, per current version and statement. Almost always a vendor sign or unit
error: check the filing, and report it to Sharadar; the fix arrives as a correction,
and `dq recheck` closes the flag. A financial company's negative revenue alone is
`info` (sector Financial Services, or a mortgage REIT): SF1's revenue there is net of
trading and investment losses.

### `fundamentals_suspicious_zero` — a zero between two reported values

Revenue, net income, weighted shares, total assets, liabilities, parent equity, cash,
shares outstanding or operating cash flow is 0 in force, and the periods either side
report it. SF1 writes 0 for an absent value (#83 item 6), so this is usually "not
reported in that filing" rather than zero. The panel reads 0 as a value. Check the
filing; accept a real zero, report a missing one. Once SF1 fills it in, `dq recheck`
closes it.

### `fundamentals_implausible_filing_lag` — known within 5 days of its period end

A filed version whose filing date is under five days after the period ended: likely
the period end itself recorded as the filing date, which would let a backtest know the
figures too early. Check EDGAR's filing date. A wrong one is reported to Sharadar and
arrives as a correction that moves `known_from`; `dq recheck` then closes the flag.

### `fundamentals_ytd_suspect` — four quarters sum to more than 1.5 years

Revenue, or operating cash flow, in the quarters in force against the fiscal year: the
quarters were stored year to date, not discretely, and every TTM over them is wrong.
SF1's quarters are discrete (#83), so this should be rare; report it. Once SF1
corrects the quarters, `dq recheck` closes it.

A fiscal year with two annual periods in force is not judged. A change of year end can
label the transition period with the year it shares, and the quarters cannot then be
assigned to either year by their label. Judged, the two annual rows were two flags on
one key: the open-condition index refused the insert, and with it the whole `dq run`,
price checks included (2026-10-27, 10 such keys on production).

### `fundamentals_version_chain` — a period's knowledge intervals do not chain

`error`: each `known_to` must equal the next version's `known_from`, and only the last
is open (ADR 0018). The loader keeps this, so a break means a write went around it: a
manual edit, or a failed transaction that committed half. Repair it on the host
(close or reopen the interval so it chains), then `dq recheck`: it closes the flag
once the versions chain, and only then. Never resolve without the repair:
point-in-time reads over the break see two versions, or none.

---

## The `rate_*` flags — Treasury rates from FRED

Flags on `core.economic_observation` (migration 0050, ADR 0027). They carry no
`security_id`: the series is in `record_key.series_code`. Three are conditions of
the stored series, written by `dq run` and closed by **`dq recheck`** once the
check's own query no longer selects them; the fourth is the loader's quarantine.
All are judged on the latest vintage of each observation. Read the rates through
`mart.v_treasury_rate` (latest) or `mart.fn_treasury_rate_as_of(date)`; the vintages
are in `core.economic_observation` (`vintage_date`, `vintage_source`).

| Check | From | Severity | Closes by |
|---|---|---|---|
| `rate_gap` | `dq run` | `warn` up to 5 sessions, `info` beyond | **`dq recheck`** if the days arrive; else `dq accept` with the reason |
| `rate_out_of_range` | `dq run` | `warn` | **`dq recheck`** once FRED revises it; else `dq accept` if the rate is real |
| `rate_stale` | `dq run` | `error` | repair the load, then **`dq recheck`** |
| `rate_rejected` | `ingest rates` | `warn` | judgement, after reading what FRED sent |

None of them is repaired by editing a row. A rate is what FRED published; if FRED
is wrong the fix is FRED's revision, which the nightly stores as a new vintage.

### `rate_gap` — sessions with no rate

A stretch of consecutive NYSE sessions, before a series' latest observation, on
which it has no value. One flag per stretch (`record_key.from`, `to`;
`detail.sessions`).

- **One session** (`warn`): the bond market was closed and the stock market was
  open. Columbus Day, Veterans Day and MLK Day before 1998 (when the NYSE still
  traded it) are known to the check (`checks.RATE_BOND_HOLIDAYS`) and never flagged;
  what reaches the queue is a closure no rule predicts. Confirm it was a bond-market
  closure (SIFMA's holiday schedule, or the same date missing across every series:
  `SELECT record_key->>'series_code' FROM ops.data_quality_flag WHERE check_name =
  'rate_gap' AND record_key->>'from' = '<date>'`), then `dq accept` with that
  evidence. `mart.fn_risk_free` carries the last rate over the day and marks
  `rate_carried`.
- **A few sessions, one series only** (`warn`): FRED has not published them, or a
  load failed part-way. Run `fafnir ingest rates --series <CODE> --since <from>
  --estimate-vintage`, then `dq recheck --check rate_gap`.
- **Hundreds of sessions** (`info`): the source did not publish that tenor for
  years (the Treasury has stopped and restarted issuing some maturities). Confirm
  on FRED's page for the series that the stretch is empty there too, then
  `dq accept`. Do not fill it from another tenor.

Sessions before the trading calendar's first day (1990) are not judged.

### `rate_out_of_range` — a rate outside the band, or a jump

`detail.reason` is `range` (below −1 or above 25 percent) or `change` (more than
1.5 points from the series' previous observation); `detail.value` and
`detail.prev_value` are the numbers. A jump produces two flags, the day in and the
day out.

Compare the neighbouring tenors on that date
(`SELECT yc_tenor, value FROM mart.v_treasury_rate WHERE obs_date = '<date>'`): a
real move shows across the curve, a bad print in one series only. A real one
(the short end in a crisis can move this much) is `dq accept` with the curve as
evidence. A bad print is FRED's to correct: leave the flag open, and `dq recheck`
closes it when the corrected value arrives as a new vintage. If the series is the
risk-free one, say so in the report: `mart.fn_risk_free` is reading that value.

### `rate_stale` — a series has stopped advancing

Its latest observation is more than five sessions old (`detail.last_obs_date`,
`detail.sessions_behind`). A series that holds nothing is not flagged: that is a
first load not run. Read the last run:

```sql
SELECT started_at, status, error_message,
       params->'failed_series' AS failed, params->>'dismal' AS dismal
  FROM ops.ingestion_run
 WHERE source = 'fred' AND endpoint = 'rates'
 ORDER BY started_at DESC LIMIT 5;
```

A missing key or a missing `dismal` fails every series (operations.md › *Treasury
rates*); one series failing alone is usually FRED having discontinued or renamed
it. Repair the load, run `fafnir ingest rates`, then `dq recheck --check
rate_stale`. Never resolve it while the series is still behind: for `DTB3` the
risk-free return is being computed from an old rate.

### `rate_rejected` — the loader refused a value

`detail.value` is the text FRED sent: not a number, outside −10 to 100 percent, or
dated after the load. It was not stored. One or two are a bad row at the source;
many at once mean `dismal`'s output changed shape, which is a code fix (a branch
and a PR, standing rule 7), not a queue to clear.

## The `tips_*` flags — Treasury inflation-protected securities

Neither carries a `security_id` (migration 0078, ADR 0046).

### `tips_stale` — TIPS data running out (`error`)

`table_name` says which. Closed by **`dq recheck`** once newer data is stored.

- **`core.tips_reference_cpi`** (`last_index_date`): under a week of reference CPI is
  left. Treasury publishes a month of it with each CPI release, about the 12th. Check
  whether the release was late (the Bureau of Labor Statistics' calendar), then the last
  `fiscaldata`/`tips` run and any open `tips_rejected`; run `fafnir ingest tips`.
- **`core.tips_price_estimate`** (`last_price_date`): the newest estimate is over a week
  old. Run `fafnir ingest tips-estimates` and read its note. It names the missing real
  yields (`ingest indicators` failed, or a `DFII` series is not synced), or the Fed has
  posted no curve for 30 days: its page says whether it is delayed.

### `tips_rejected` — the source sent something that was not stored (`error`)

`detail.reason` says why; `held` and `sent` give both sides. Closed by hand.

- **On `core.tips_reference_cpi`, "nothing from this day on was stored"**: a day is
  missing or disagrees with a published index ratio. The next night asks again. If it
  repeats, compare with Treasury's own page for the issue before anything else.
- **"another value than the one held"**: Treasury corrected a figure, which it had not
  done when this was built. Confirm it at the source. The held row stays until the owner
  decides; changing it is a repair on the host with its reason recorded.
- **On `core.tips_price`**: two saved files disagree about a day. Usually one was saved
  from the wrong day. Keep the file whose page states the date.

## The `classification_*` flags — SIC history from EDGAR

Flags on the classification history (migration 0052, ADR 0028). All six are
conditions of the history as it stands, written by `dq run` and closed by
**`dq recheck`** once the check's own query no longer selects them. Overlapping
intervals are not a flag: the table refuses them at commit. Read a security's
history with `fafnir classification show <SYM>` (or `sid:<id>`), and the headers it
was built from in `landing.edgar_filing_header` (`cik`, `accession_no`,
`filing_date`, `sic_code`, `header_layout`). Every interval names the filing behind
it (`source_ref`); the filing itself is
`https://www.sec.gov/Archives/edgar/data/<cik>/<accession_no>.txt`.

| Check | Severity | Closes by |
|---|---|---|
| `classification_missing` | `info` | **`dq recheck`** when the security has an interval; else `dq accept` (no CIK, never filed) |
| `classification_coverage_low` | `warn` | **`dq recheck`** when coverage is back at 90% |
| `classification_unmapped` | `warn` | **`dq recheck`** once a newer map version maps the code |
| `classification_flip` | `warn` | judgement on the two headers: `dq accept` with the evidence |
| `classification_stale` | `warn` | **`dq recheck`** when a recent header lands; `dq accept` for a company that stopped filing |
| `classification_disagrees` | `info` | **`dq recheck`** when they agree; else `dq accept`: disagreement is expected sometimes |
| `security_cik_conflict` | `info` | **`dq recheck`** when they agree (after `security set-cik` where the master's is wrong); else leave it open: it is the count of stale master CIKs (#319) |
| `attribute_snapshot_stale` (0054) | `warn` | **`dq recheck`** once the snapshot has run again; never `dq accept`: a stopped snapshot is a defect |

None is repaired by editing a row. A code is what the SEC's header gave; a wrong
interval is fixed by the building rules (a branch and a PR, standing rule 7) and
`fafnir ingest classification --rebuild`.

### `classification_missing` and `classification_coverage_low`

`missing` is one flag per security trading today, with statements (a Sharadar
`fundamentals` row), and no interval covering today. Their count is the coverage
statistic; `coverage_low` is the one flag that says it fell under 90%. Sort the
missing by cause: no CIK at all (`core.security.cik` and the Sharadar row both
empty): accept with that reason; a CIK with no landed header: the backfill or the
nightly has not reached it, so check the watermarks before anything else; headers
landed with `sic_code` NULL: read one on EDGAR. Many at once is a load not run, not
many problems.

### `classification_unmapped`

A code in the history that the latest `published` or `grouped` map version does not
map (`record_key.map_version`, `code`; `detail.securities`). Not judged while no
such version is loaded. The fix is a new map version (`fafnir classification map
load`); never edit `ref.industry_map`, whose versions are immutable.

### `classification_flip`

A code that changes and changes back within four quarters (`record_key.valid_from`
is the middle interval's start; `detail.around` the code either side,
`detail.filing` the middle one's filing). Usually one header written with another
company's code, or a reassignment the SEC undid. Read the middle filing's header
and its neighbours on EDGAR. A header error is accepted with the accession numbers
as evidence; the interval stays as the header said, which is the point-in-time
record.

### `classification_stale`

A live security whose CIK's latest landed header was filed over six quarters ago
(`record_key.cik`, `detail.last_filed`). Look the CIK up on EDGAR: a company that has
stopped filing (a foreign private issuer files once a year, a shell may not file) is
accepted; a company still filing is the nightly not reaching it, so read the
`daily-index` runs (`ops.ingestion_run`, `source = 'edgar'`).

### `attribute_snapshot_stale` (0054, ADR 0030)

`warn`, no security: the nightly attribute snapshot has recorded rows before and has
not succeeded for more than four days (`detail.last_success`, `first_snapshot`,
`last_change`). Read its runs (`ops.ingestion_run`, `endpoint =
'attribute-snapshot'`): a failed run carries its error; no run at all is the nightly
not reaching the step. Repair is running it
(`sudo -u fafnir /opt/fafnir/.venv/bin/fafnir ingest attribute-snapshot`), then
**`dq recheck`**. What it cannot repair: a change made while the snapshot was stopped
is dated the day it is finally recorded. Say so in the resolve note; there is no
back-filling it.

### `short_interest_missing` and `short_interest_rejected` (0077)

Both `warn`, no security. `missing`: FINRA's file for `record_key.settlement_date` is not
held more than ten days after its scheduled publication (`detail.expected_date`). Read the
last `short-interest` runs (`ops.ingestion_run`, `source = 'finra'`): `params.failed` names
a file that was there and could not be read (a layout change is a code fix);
`params.outcomes.not_found` means FINRA does not serve it. The nightly asks again for a
year; **`dq recheck`** closes the flag once it is loaded.

`rejected`: rows of `record_key.file_name` that could not be read, the first five in
`detail.first`. They stay in `landing.short_interest_file.content`. A few malformed rows:
`dq accept` with what they were. Many, or a pattern: the parser needs a fix
(`fafnir.sources.finra`).

### `security_cik_conflict`

The security's master CIK (`core.security.cik`, what an FMP mint left) differs from
the CIK on its Sharadar row (`record_key.master_cik`, `sharadar_cik`;
`detail.sharadar_name`). fafnir reads Sharadar's (ADR 0016): classification, the
audit worksheet (`cik`, with `cik_master` and `company_master` beside it) and the
statement sample all do, so a verifier is sent to Sharadar's registrant. The flag is
for any reader of `core.security.cik` itself (`duk ph cik:`, the MCP profile, a
query by hand). Nothing to repair: leave it open as the count, or confirm the
Sharadar row's registrant on EDGAR when it matters to a case.

Where the master's CIK is plainly another registrant's (a ticker reused after a
merger: old Healthcare Realty carried today's HR's), correct it with `fafnir security
set-cik --security-id N --cik C -m "<the filing that names C>" --dry-run`, then the
real run on a yes, then `dq recheck --check security_cik_conflict`. Confirm C on EDGAR
first (the filer of the row's own 10-Ks), not only from the Sharadar row. The change is
recorded in `ops.security_cik_change` and held against the security-master load.

### `classification_disagrees`

Today's filed code differs from the SIC code on the security's Sharadar row
(`record_key.edgar`, `sharadar`). Sharadar's is the vendor's reading, possibly older
or newer than the last header. One is information; a hundred on one night means one
source changed: compare the night's `edgar` runs and the Sharadar master load.

## The `factor_*` flags — the factor platform's outputs

Flags on `fu`'s runs as loaded (ADR 0029 §5; milestone M6). The record key names
the run (`run_id`, written when `fafnir factor load` loads a run with warnings) or,
from the nightly `dq run`, the model (`model`): the nightly judges a model's *stored* series over the dates of its recently loaded
runs, whichever runs the rows now belong to. The span judged is not in the key, so
an acceptance holds as the span moves. A coverage hole is named by its security and
`last_missing`, the last session missing: a later hole is a new flag, and an earlier
one that opens under an accepted key is not. Flags from before 3.90.1 have the span
in the key (`from`, `to`) and still answer for sessions inside it. `security_id` is NULL and `table_name`
is `factor.run` on every one.

An **error** on staged data never becomes a flag: it refuses the load (exit 4) and
is on that load's `ops.ingestion_run` row (`params.conditions`). So an error flag
means stored data broke the property *after* a load that passed: a later run made
the series inconsistent, or the store lost a file. Both are defects to explain, not
conditions to accept.

| Check | Severity | Closes by |
|---|---|---|
| `factor_coverage` | `error` (a session with no rows; counts not the manifest's), `warn` (a hole in one security's coverage) | a hole: `dq accept` with the reason (the security left the coverage universe and came back); an error: load a corrected run, then `dq resolve` |
| `factor_estu_size` | `warn` | judgement: a real change of universe (a new floor, a listing wave) is `dq accept` with the evidence; a broken read of the universe is a run to recompute |
| `factor_standardization` | `error` | never a resolve alone: the exposures are wrong; a corrected run, then `dq resolve` |
| `factor_industry_constraint` | `error` | as above |
| `factor_index_consistency` | `error` | as above; usually a recomputed range whose index levels did not continue from the stored ones |
| `factor_return_outlier` | `warn` | judgement on the market: `dq accept` with what moved (a real factor crash) or recompute |
| `factor_imputation_rate` | `warn` | expected early in a style's history (Growth before its statements reach three years): `dq accept` with the date range |
| `factor_store_register` | `error` | `fafnir factor verify`, then the fix below; the flag closes by `dq resolve` once `verify` is clean |
| `factor_run_gap` | `error` | load the missing range (`fu backfill`, then `fafnir factor load`), then `dq resolve` |

Read a run with `fafnir factor runs --model <name>` and its record in
`factor.run` (`manifest`, `inputs`, `row_counts`). Nothing here is repaired by
editing a `factor` row: the values are `fu`'s, and a different value is a different
run (ADR 0026 §4).

### `factor_store_register` — the store and its register disagree

`detail.problem` says which:

- `unfinished_rename`: a load committed and was killed before it renamed its files
  into place. `fafnir factor verify --repair` finishes it. Safe: the staged copy was
  verified against the registered checksum before the commit.
- `staging_leftover`: a load stopped before its commit. `--repair` removes it;
  nothing in it was ever registered.
- `missing`, `row_count`, `checksum`: a published file is gone or not the one
  registered. **Not** `--repair`'s to fix, and not yours: report it. The operator
  restores it from `<backup_dir>/factor-store/<path>` (compare the sha256 with
  `factor.partition.sha256` first), or recomputes the run from its manifest.
- `unregistered`: a file in the store no register row names. Nothing reads it.
  Report it; it is evidence of a write outside the loader.

### `factor_run_gap` — a production session with no current run

A session between the production model's first and last current session that no
run covers: a missed night (the nightly computes from the last promoted session, so
the next night normally fills it) or a range a purge or a manual delete took. Check
`fafnir factor runs` around the date before anything else.

## The `forecast_*` family — norn's forecasts as stored (VM-A10)

Checks on what readers get after promotion: every model version's designated rows
(ADR 0040 §4), across run boundaries, the store, and the pending register (ADR 0042
§3-§4). They flag and never block. `fafnir dq run` runs them whole; the forecast
nightly runs them scoped to its runs' origins. A flag over a series is one per check,
model version (`name.version`), series and origin, with how many securities broke it
and the first five in `detail.examples`; `security_id` is NULL on those. The pending
ones name the target's security.

The loader's structural checks (`forecast_finite`, `forecast_ewma_floor`, …) never
become flags: an error refuses the load (exit 4).

| Check | Severity | Closes by |
|---|---|---|
| `forecast_bounds` | `warn` | judgement: a real extreme (a distressed name at 300%) is `dq accept` with the evidence; a value out of scale is a run to recompute, then `dq resolve` |
| `forecast_coverage` | `warn` | compare `detail.refused` and `fallbacks` with the night's summary: a real change of universe is `dq accept`; a broken input read is a run to recompute |
| `forecast_ewma_floor_boundary` | `warn` | the previous origin's designated row is the suspect as much as this one: read both runs (`fafnir forecast runs`); a backfill designated over a live run's neighbour is the usual cause |
| `forecast_store_register` | `error` | `fafnir forecast verify` (with `--repair` for an unfinished rename or staging left over), then `dq resolve` once it is clean |
| `forecast_run_gap` | `warn` | load the missing origins (`norn backfill`, then `fafnir forecast load`); `dq recheck` closes it |
| `forecast_pending_resolvable` | `warn` | run `norn score --rescore-pending` and load it; `dq recheck` closes it once the target is resolved |
| `forecast_pending_age` | `info` | fu's delisting return is late: ask in fu; `dq recheck` closes it once a rescoring run resolves the target |
| `forecast_stale_run` (interim) | `warn` | a series that did not update: read the inputs at those origins (a stale price is norn's own fallback, `stale_input`); retired when dorq ships issue D1 ([dorq#71](https://github.com/rtrimble13/dorq/issues/71)) |
| `forecast_missing_session` (interim) | `warn` | a security norn did not write while it traded: read the run's refusals for it; retired when dorq ships issue D2 ([dorq#72](https://github.com/rtrimble13/dorq/issues/72)) |

### `forecast_dorq_*` — dorq's judgement of a forecast series

dorq is primary for the per-series anomalies (ADR 0042 §5): `fafnir forecast dq`, the
forecast nightly's step 6, sends it each production model version's daily series as
annualized volatility, √(252 σ²), one series per security, series and version, over
`[forecast] dorq_lookback_sessions`, with the profile `/etc/fafnir/dorq-forecast.toml`.
A flag names its security; `record_key` is `model`, `series`, `origin` (and any key
field of dorq's own); `detail` is dorq's record with `series_key`. The night's rows are
also in `[forecast] dq_output_dir/<as-of>.jsonl`, never under `dorq_shadow_dir`. They
never block a promotion and never enter the dorq efficacy study's sample or the labels.

| Check | What it usually is | Closes by |
|---|---|---|
| `forecast_dorq_out_of_bounds` (DQ108) | annualized volatility outside 0.01–3.0: one flag per value (dorq#75 asks for one per run), so a ×100 era is many | as `forecast_bounds`: a real extreme is `dq accept`; a scale error is a run to recompute, then `dq resolve` |
| `forecast_dorq_non_positive` | a zero or negative volatility; the loader refuses a variance ≤ 0, so this is a stored file changed after load | `fafnir forecast verify`, then the run recomputed |
| `forecast_dorq_bad_print` (DQ201) | a one-day spike that reverts; a real jump is told from it (S3) | read the input bars at the origin (`input_dq`, an open price flag): a bad input is fixed at the bar and the origin recomputed |
| `forecast_dorq_scale_shift` (DQ202) | an era on another scale; on an unpaired era dorq may propose rescaling the clean side (dorq#73) | compare the era's runs (`fafnir forecast runs`): one run on another scale is recomputed |

A failed dorq pass is a warning in the nightly's summary and leaves its status
unchanged: read the `forecast-dq` run's `error_message` (`ops.ingestion_run`).

## The `dorq_*` statements family — dorq's judgement of a statement

dorq 0.13 judges the three statement tables too (DQ9xx, dorq's
`doc/statements.md`). `fafnir dq run` runs it after the bars when
`[dq] dorq_statements = true`, over every current version, every night. It writes
the queue **only with `[dq] dorq_statements_shadow = false`**. Until the statements
cutover (DR-0914), the rows go to `<dorq_shadow_dir>/statements/<as-of>.jsonl`, and
`fafnir dq compare --statements` reads them. `fafnir dq sample` draws from a night the
stratified sample the cutover verifies on EDGAR, each row with its `dq label add
--verified` commands (doc/dorq.md › *The statements cutover*). A statement flag's
`table_name` is its
statement's table, and its `record_key` names the statement, period type, fiscal date
and version (and the item, identity or tie when the condition is per item). Read
`detail` as for bars: `p_error`, `hypotheses`, `evidence`, `suggested_action`.

| Check | Code | Succeeds | What to do | Close with |
|---|---|---|---|---|
| `dorq_statement_key` | DQ901 | `fundamentals_version_chain` | a repair on the host: the intervals must chain | **Never** — see below |
| `dorq_impossible_value` | DQ902 | `fundamentals_negative_impossible` | check the filing; the vendor's correction | `dq recheck` once SF1 corrects it |
| `dorq_identity_break` | DQ903 | `balance_sheet_identity`, `cash_flow_tie` | a structural gap (NCI, temporary equity) is info by itself; one period alone is the vendor's | `dq recheck`, or **accept** with the filing named |
| `dorq_period_tie` | DQ904 | `cash_balance_tie` | restricted cash, or four quarters against the year | as DQ903 |
| `dorq_bad_value`, `dorq_unit_error`, `dorq_sign_error` | DQ911–913 | | the filing's figure against the stored one | `dq recheck` once SF1 corrects it; **accept** a figure the filing states |
| `dorq_copied_period`, `dorq_absent_as_zero`, `dorq_cumulative_quarters` | DQ914–916 | `fundamentals_suspicious_zero`, `fundamentals_ytd_suspect` | as DQ911 | as DQ911 |
| `dorq_large_change` | DQ919 | | info: a change that is probably real (an acquisition, a write-down) | judgement |
| `dorq_share_terms_step`, `dorq_share_count_mismatch` | DQ921–922 | | a split missing from Sharadar's ACTIONS (the splits SF1's counts were stored by), or counts in the wrong terms | report it to Sharadar; `dq recheck` once SF1 restates; **accept** with the 8-K named |
| `dorq_filing_date_implausible` | DQ931 | `fundamentals_implausible_filing_lag` | the filing's date on EDGAR | `dq recheck`, else **accept** |
| `dorq_restatement_implausible` | DQ932 | judging `fundamentals_restatement` | which version is the error | `dq recheck` once SF1 corrects it |
| `dorq_period_gap` | DQ941 | `fundamentals_gap`, `fundamentals_ttm_incomplete` | is the period on EDGAR? a change of fiscal year is info | `dq recheck` once the period loads; **accept** a period never filed |
| `dorq_statements_stale` | DQ942 | `fundamentals_stale` | is the issuer delinquent (an NT filing), or the feed behind? | **`dq recheck`** once a newer period loads |
| `dorq_statements_missing` | DQ943 | `fundamentals_coverage` | SF1 lists statements the warehouse lacks | **`dq recheck`** once they load |
| `dorq_reporting_currency` | DQ944 | `fundamentals_currency_mismatch` | info: price ratios need the exchange rate | judgement |
| `dorq_revision_cohort` | DQ951 | | info or warn: a vendor batch or a load fault across many series; its members' DQ903 and DQ932 reports drop to info | judgement; `dq recheck` never closes it |
| `dorq_period_gap_cohort` | DQ952 | | many series with no row for one quarter (dorq 0.25.0): a hole in SF1, not the issuers' doing; its members' DQ941 reports drop to info | report it to Sharadar and reload the quarter; `dq recheck` never closes it |

`dq recheck` re-runs dorq over the statements history of the securities with open
statement flags, as of the market's latest session, and closes each one the run no
longer emits. It skips `dorq_statement_key` and the cross-sectional
`dorq_revision_cohort` and `dorq_period_gap_cohort`.

**dorq 0.18.0 reports one condition once.** A period's versions that carry one gap
or value are one report on the first (`detail.version_nos`); the identities one
wrong field breaks are one `dorq_identity_break` on the field (`item`, with
`detail.identities` and the `should_be` that repairs them); a period's basic and
diluted counts are one `dorq_share_count_mismatch`; and a series' restatements of
one day are one `dorq_restatement_implausible` (`known_from`, `detail.restated`).
Work the folded report as one condition: one filing, one verdict. A flag an
earlier dorq wrote for it stays open while the queue has no flag under the new key,
and `dq recheck` then closes it as `re-keyed by a dorq release`: that closure is no
repair, so do not read it as one (doc/dorq.md, *One condition, one report*).

**The warehouse never edits a statement value.** Every statement flag ends one of
three ways, and each is a label `dq export-labels` writes for dorq (doc/dorq.md,
*Labels*):

- **The filing shows it: accept.** `fafnir dq accept <id> --per-flag -m "<form,
  date, what it states>"`. An accepted statement flag is a filing fact (a
  `market_fact` on its code): dorq was wrong to report it. Name the filing in the
  note. An acceptance without one is a guess, and calibration will learn it.
- **SF1 corrected it: `dq recheck`.** Once the vendor's corrected row loads, the
  re-run no longer reports it and recheck closes it. The superseded row keeps the
  value as it stood, so the correction is itself a `data_error` label, with the
  flag's code added to it.
- **Neither yet: leave it open.** Report it to Sharadar, with the filing that
  contradicts the stored value. Never `dq resolve` a statement flag by hand: nothing
  fafnir can do changes the value, so the next run writes it again, and the
  closure would say nothing true.

Read every one with the versions query below (`mart.v_income_statement_versions`)
and the filing on EDGAR. `detail.p_error` and `detail.hypotheses` read as for bars.

### `dorq_impossible_value` (DQ902) — a negative where none can be, or a part above its total

`error`, deterministic. `detail.item` and `detail.value`; for a bound, `bound` and
`bound_value` (cash above total assets). A financial company's negative revenue
(net of trading losses) is real: **accept** with the filing. Anything else is the
vendor's: leave it open for SF1's correction. Succeeds
`fundamentals_negative_impossible`.

### `dorq_identity_break` (DQ903) — an identity fails beyond tolerance

`detail.identity` and `equation`, `gap` (left minus right) and the terms. Read
`hypotheses`. A **structural** gap (`structural`: the same gap, at a stable share,
period after period, such as temporary equity or redeemable NCI) is the company's
structure and arrives at info. Accept it, or state it with `dq label add --kind
structural_gap`. A gap in one period alone that equals one term, a term at a power
of ten or twice a term (`field_error`) is the vendor's. A gap in one version only
(`reclassification`) is a restatement. Succeeds `balance_sheet_identity` and
`cash_flow_tie`.

### `dorq_period_tie` (DQ904) — a tie across periods fails

`detail.tie`. `cash`: the change in cash against the cash flow's net change, with
`gap`, `tolerance` and `previous_fiscal_date`. From 2018 the cash flow includes
restricted cash, which SF1's balance leaves out, and dorq allows 10%. `year`: a
fiscal year's four quarters against its annual figure. Check the filing's cash flow
statement. Succeeds `cash_balance_tie`.

### `dorq_bad_value` (DQ911) — one value off an otherwise smooth series

`detail.value`, `expected` and the spread, with the later periods that revert it.
Compare the 10-Q or 10-K's figure. If it is the filing's, **accept** it (a real
one-off the next periods happened to revert). If not, it is the vendor's.

### `dorq_unit_error` (DQ912) — a value, a row or an era at a power of ten

`detail.value`, `expected`, `repaired` and `power` (stored = repaired × 10^power).
The key's `item` names one value. `scope: row` or `era` names a whole row or a run
of periods. The filing settles it in one look: thousands stored as units, or the
reverse. State a confirmed one with `--kind unit_error` if SF1 is slow to fix it.

### `dorq_sign_error` (DQ913) — a sign flipped against the item's convention

`detail.value` and the item's sign convention (`ref.statement_line_item`). The cash
flow signs cash as it moves: capex is negative. A sign SF1 flipped is the vendor's
(`--kind sign_error`). A real reversal (a gain booked as a negative expense) is
the filing's: accept it.

### `dorq_copied_period` (DQ914) — a period identical to the one before

`detail.items` (the repeats) and how many. Flows repeated exactly are the tell: a
company's revenue is never the same to the dollar twice. Vendor's.

### `dorq_absent_as_zero` (DQ915) — a zero where the company reports the item

`detail.expected`, and the periods either side that report it. SF1 writes 0 for an
item a filing does not carry. If the filing really has a zero (no R&D that
quarter), accept it or state `--kind real_zero`. Succeeds
`fundamentals_suspicious_zero`.

### `dorq_cumulative_quarters` (DQ916) — quarters stored year to date

The detail names the flows that fit a year to date (Q2 = H1, Q3 = 9M) or an annual
figure stored as a quarter. 10-Qs report cash flows year to date, and SF1 should
difference them. Vendor's. Succeeds `fundamentals_ytd_suspect`.

### `dorq_large_change` (DQ919) — a change that is probably real

`info`. An acquisition, a write-down, a spin-off: `detail.value` against the
series. It is kept for review, the successor of a threshold that would have
flagged it. Accept it when the filing explains the change.

### `dorq_share_terms_step` (DQ921) — share counts step by a split ratio

`detail.item`, the step's `ratio` and the hypotheses. The statements run sends dorq
the splits SF1's share counts were stored by, Sharadar's ACTIONS, not
`core.corporate_action` (DE-15; doc/dorq.md, *What a run does*). So
`missing_split` is a split missing from ACTIONS. Check it on the issuer's 8-K. If
it is real, `actions add --split N:D` (§2d) puts the prices right but not the
statements: SF1's counts are in the terms ACTIONS gave them, and only Sharadar's
restatement changes them. Report it to Sharadar, and accept the flag naming the
8-K (and the action added for the prices); `dq recheck` closes it once ACTIONS
lists the split and SF1 restates. A spin-off stored as a split row is no longer
read as a step in the counts. `wrong_terms` is counts recovered in the wrong share
terms, which is the loader's or the vendor's.

### `dorq_share_count_mismatch` (DQ922) — weighted-average and outstanding shares disagree

`detail.item`, `value`, `other`, `other_value` and `ratio`: a clean split ratio or
a power of ten. One of the two is in the wrong terms or units. Vendor's.

### `dorq_filing_date_implausible` (DQ931) — a filing date against the issuer's own lags

`detail.lag_days` against `usual_lag_days` (`usual_lag_sd`), and `form`. Too early
(the period's end recorded as its filing date) is a look-ahead: the version was not
knowable then. An amendment's date taken for the original's is too late. Check
EDGAR's filing index (`--kind misdated_filing` once confirmed). A late filer is real:
accept it with the NT 10-Q. Succeeds `fundamentals_implausible_filing_lag`.

### `dorq_restatement_implausible` (DQ932) — a restatement by a power of ten, a sign or a swap

`detail.pattern` (`power`, `sign`, `swap`, `total_only`, `offset`),
`items_changed`, `power` and `old_version`. The report is on the version dorq
judges to be the error: the new one, or the old one the restatement corrects. A
reclassification (`offset`) is real. Read both versions with the versions query.

### `dorq_period_gap` (DQ941) — a period missing while the security traded

`detail.hypothesis`. `missing_period` (warn) is a quarter or year not loaded. Look
for the 10-Q on EDGAR, and if it is there, SF1 lacks it. `mislabel` is a quarter
labelled as the next. `fiscal_year_change` (info) is the company's: accept it, or
state `--kind fiscal_year_change`. `not_yet_filed` (info) clears itself. From dorq
0.25.0, `annual_only` (info) is a quarter missing in a year the annual rows have, which
an issuer that filed only the year leaves too, and `issuer_cadence` (info) an issuer
that reports half years: neither is a flag to sweep. Succeeds `fundamentals_gap` and
`fundamentals_ttm_incomplete`.

### `dorq_statements_stale` (DQ942) — no newer period by its usual lag

`detail.latest_fiscal_date`, `next_period_end`, `due`, `as_of` and `days_overdue`.
An issuer delinquent on EDGAR (no 10-Q, or an NT filing) is a fact: accept it with
the filing. A filing on EDGAR that SF1 lacks is the vendor's. `dq recheck` closes
it once a newer period loads. Succeeds `fundamentals_stale`.

### `dorq_statements_missing` (DQ943) — expected statements, none loaded

`detail.from` and `to`, the span the security traded. SF1's master lists statements
for it (`first_quarter`). Check `ingest fundamentals` reached the key. If SF1 has
none and never will, accept it. Succeeds `fundamentals_coverage`.

### `dorq_reporting_currency` (DQ944) — statements in another currency

`info`. `detail.reported_currency` and `trading_currency`. An ADR or a foreign
filer: the figures are right in their own currency, and the panel's price ratios
are NULL for them. Accept it. Succeeds `fundamentals_currency_mismatch`.

### `dorq_revision_cohort` (DQ951) — many series revised, or one finding, on one date

`detail.members` (the series), and `codes` for a findings cohort. A cohort of
revisions (info) is a vendor batch. A cohort carrying one finding (warn) is a load
fault: one cause, not many events. Its members' DQ903 and DQ932 reports drop to info
and name the cohort's date (`cohort_date`). Fix the cause once (a bad load is
re-ingested), not each member. `dq recheck` never closes it, so judge it by hand.

### `dorq_period_gap_cohort` (DQ952) — many series missing the same quarter

`detail.members` (the series), `series_missing` of `series_expected`, and
`expected_missing`. From dorq 0.25.0. Many issuers do not skip one quarter together, so
it is one hole in SF1 or in a load. Check two or three members on EDGAR, then reload
the quarter for all of them or report it to Sharadar. Its members' DQ941 reports drop
to info and name the quarter (`cohort_date`). `dq recheck` never closes it, so resolve
it by hand once the quarter is in.

### `dorq_statement_key` — a period's versions do not chain

`error`, deterministic: two rows for one version, versions whose `known_to` is not the
next `known_from`, a `known_from` before the period ends, or a filed version known
from another day than its filing. As `fundamentals_version_chain`: the loader keeps
the chain, so a break means a write went around it. Repair it on the host, then
resolve. Never resolve without the repair.

---

## After the cutover

From the day Sharadar became primary (#125; operations.md › *Cutover to Sharadar as
primary*), the queue changes shape. Judge it by these, not by the FMP-era habits:

- **`price_restatement_conflict` stops for the securities Sharadar feeds.** It is
  FMP's check on FMP's re-reads. Sharadar's revisions are applied when material
  (`revised` in the `prices:nightly` run's `counts`) and leave no flag. A new one
  is on a security FMP still feeds as the secondary: a fund, or an unlinked name.
- **`stale` on a fed security means the nightly did not reach it.** Check the
  newest `prices:nightly` run first: its `unserved` count is the fed securities the
  vendor's master prices on the night's newest date that got no bar, named in the
  run's log. Then check `monitor.sh sharadar`. `fafnir source
  vendor-gaps` is FMP's view (`repo.fmp_fed`): a fed security is never in it.
- **`sharadar_split_ratio_mismatch` on the capture day** means the vendor's
  `closeunadj / close` is not 1 on the newest bar. Usually a split is in SEP before
  ACTIONS. The bar loads with the vendor's ratio. Wait one night: the nightly
  re-downloads ACTIONS, and the same security's next bars agree. Resolve it once
  they do and its factors are recomputed. A run of them across many securities is
  a rollback trigger.
- **`price_*` from the nightly** carry `detail.source = 'sharadar'` and are flagged
  once, though the deltas overlap. A large first night is the deltas reaching back
  over history (`kept:fmp` and `unchanged` in the counts). It is not a new problem
  unless `quarantined:*` grows night on night.
- **Universe flags come from Sharadar.** `symbol_change_conflict` and
  `security_delisting_contradicted` now come from `ingest sharadar-universe`, and
  FMP's sweeps no longer run. A rename conflict FMP's sweep raised has the same
  `(old_symbol, new_symbol)` record key, so Sharadar's step closes it when it
  applies that rename (#93). One whose rename Sharadar never files stays open:
  work it through its own entry.

### Re-fetching a bar: what each feed allows

The re-fetches in the entries above were written for FMP's night. In Sharadar mode
`ingest prices` is refused without `--allow-secondary`, and with it loads only what
FMP still feeds. Before any re-fetch, read who feeds the security and whose the bar
is (a null `bar_source` is a date the security lacks):

```sql
SELECT s.source AS minted_by, x.vendor AS feed, x.valid_from, p.source AS bar_source
  FROM core.security s
  LEFT JOIN core.security_vendor_xref x
    ON x.security_id = s.security_id AND x.is_feed AND x.valid_to IS NULL
  LEFT JOIN core.daily_price p
    ON p.security_id = s.security_id AND p.trade_date = '<d>'
 WHERE s.security_id = <id>;
```

**FMP-fed: `feed` null, `minted_by = 'fmp'`** (`repo.fmp_fed`: the funds and the
unlinked names). Probe, then re-fetch as the secondary vendor:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir source probe-prices --symbol <SYM> --date <d>
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir ingest prices --allow-secondary --symbols <SYM> --from <d> --to <d>
```

`--allow-secondary` is the mode the night itself runs FMP in, not a way round the
guard. The loader still writes only what FMP feeds, and with `--from` it does what
the entries above say: it overwrites, prints what it restated, and resolves
`price_restatement_conflict` on its dates; it has no `--dry-run`. On any other
security it writes nothing, so it never turns a refused step into a repair
(automations.md, "FMP as secondary").

**Sharadar-fed: `feed = 'sharadar'`.** FMP's loader skips it even with the flag
(`which FMP does not feed; not loading prices into it`), and a `--from` run then
fails with `FMP returned no bars`. What repairs a wrong bar depends on whose it is:

- **`bar_source = 'fmp'`**: FMP's history from before the link or the cutover, which
  the nightly keeps (`kept:fmp`). `vendor correct` replaces FMP's bars where
  Sharadar's current full file differs. It reads the file on disk, so the dry run
  is yours:

  ```bash
  sudo -u fafnir /opt/fafnir/.venv/bin/fafnir vendor correct --symbols <SYM> --dry-run
  ```

  `--symbols` takes today's holder of a ticker. For a delisted row whose ticker was
  reused, name it with `--security-id <ID>` instead, and check the dry run's
  `linked securities` count is the row you meant.

  It is not a one-bar re-fetch. It compares every FMP bar from `valid_from` on,
  replaces each that differs by more than max($0.01, 1 bp), and keeps FMP's volume
  unless `--volume sharadar`. Read `differ` against the bars you meant, then propose
  the operator's run, as under
  [`vendor_history_disagrees`](#vendor_history_disagrees--a-linked-securitys-history-to-correct).
  A bar before `valid_from`, or on a date Sharadar's file lacks or agrees with,
  stays as it is.
- **`bar_source = 'sharadar'`: nothing re-fetches one bar.** `ingest sharadar-prices
  --backfill` reads only the dates a security does not hold (`held_or_outside` in
  its counts), so a fresh full SEP or SFP file and a backfill write nothing over it.
  `vendor correct` compares FMP's bars only. The one writer is the nightly, on its
  own: it rewrites Sharadar's bar when a delta carries the vendor's revision of it
  (`revised` in the `prices:nightly` counts). A wrong Sharadar bar still stored is
  one the vendor still serves, or one it changed without restamping. What Sharadar
  serves now is the operator's read: its key is only in `/etc/fafnir/fafnir.env`,
  which your sudo rule does not load.

  ```bash
  sudo -u fafnir -H bash -c 'set -a; . /etc/fafnir/fafnir.env; set +a; duk -S sharadar ph <TICKER> -s <d> -e <d>'
  ```

  `<TICKER>` is the vendor's, from `core.vendor_security`. The same bar: the repair
  is the entry's own (`prices delete`, `prices shift|rescale|set`) or its accept.
  Another bar: report it and leave the flag open. Re-reading the date is the
  operator's call: `prices delete`, then `override revoke`, leaves it unheld, and
  `ingest sharadar-prices --backfill --symbols <SYM>` then reads it from the
  current full file. That file must postdate the vendor's fix (`sharadar_files`);
  a fresh one is the operator's `source sharadar-bulk --tables SEP --force` (`SFP`
  for a fund), and the backfill's bound below applies.

**A date a Sharadar-fed security lacks** is for a backfill to fill. A missed night
is read again by the next (automations.md, "No bars tonight"). The backfill reads
only the current full file:

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir ingest sharadar-prices --backfill --symbols <SYM> --dry-run
```

It reads the whole file, so run it in the background. `bars to write` counts every
date the file holds that the security lacks: over the whole history on a security
Sharadar minted, and from the link's `valid_from` on one FMP minted, as the nightly
reads it. Read the count against the dates you meant, then run it for real. A date
before `valid_from` on an FMP-minted row is not the vendor's to fill, since the row
can hold another issuer's era there (#68), and the backfill counts it
`held_or_outside`. That bound holds from the release after v3.1.6. Up to v3.1.6 the
backfill read a fed FMP-minted row's whole history, so on such a host do not run it
on one; report it. A `bar_source = 'sharadar'` before `valid_from` on an FMP-minted
row is one such a run wrote: report that too. `--gap-fill` reads only linked
securities Sharadar does not feed, which since the cutover is normally none.

**An operator-minted security** (`minted_by = 'operator'`, from `security
split-history`) has no feed, and nothing re-fetches it.

**When no re-fetch fixes it: `prices set`, not `prices delete`.** A session that
traded, with a stored bar whose values are wrong (a close carried flat, a volume of
0 on a day of trades, a price the sources do not show), is replaced from an outside
source. Deleting it leaves a gap on a session that traded, which `gap` then flags.
Propose the operator's run with the source and the values read in the note, dry run
first (operations.md, "One wrong bar on a real session"):

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir prices set --security-id <id> --date <d> \
    --open <O> --high <H> --low <L> --close <C> --volume <V> \
    -m "<source>: O .. H .. L .. C .. V .." --dry-run
```

Read two outside sources where you can, and put both in the note. A bar on a day
that was not a session is still `prices delete`.
