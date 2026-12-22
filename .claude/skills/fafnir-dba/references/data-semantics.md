# Data semantics: the traps that produce confidently wrong answers

Each of these has a specific plausible wrong answer attached. That is why it is
here — none of them announce themselves, and every one of them reads as a data
defect when it is actually a misreading.

## 1. Raw is not adjusted

`mart.v_daily_price_raw` is **as traded**. A 4:1 split is a real 75% drop in it,
because that is what the tape says (ADR 0001, ADR 0004 — fafnir ingests
unadjusted and derives adjustment on read).

> **Wrong answer:** "AAPL fell 75% in August 2020." That was a 4:1 split.

`mart.v_daily_price_adjusted` is split/dividend adjusted and point-in-time stable.
**Always say which one you read.** For returns, volatility, drawdown, or any
comparison across a split date, you want adjusted. For "what did it actually trade
at", you want raw.

The corollary, for triage: an `outlier` flag on a split date is *expected* in raw.
The diagnostic is whether the **adjusted** series also jumps.

## 2. `mart.security_latest` is materialized and refresh-lagged

It is a MATERIALIZED view, refreshed by `fafnir db refresh-marts` at the end of
the nightly job. Everything `screen_securities` returns comes from it.

> **Wrong answer:** a screen that silently predates last night's load, reported as
> current.

`mart.v_security_profile` is an ordinary view and is **live** — use it (via
`security_profile`) when currency matters. If a screen looks stale, check whether
`refresh-marts` ran: `ingestion_runs` and the journal will say.

## 3. `market_cap_usd` and `beta`: derived in the screener, a snapshot in the profile

Since #109 (migration 0039) there are two kinds, and neither is history (for that, see
the daily market cap below):

- **`mart.security_latest` (what `screen_securities` returns) derives them where it
  can.**
  - **Market cap:** the last raw close × SF1's `shares_outstanding` in force that day,
    put in that day's share terms, × SF1's share factor (ADR 0019 §5; the factor since
    0042), for USD-traded securities. A count of 0 or NULL is no count: the cap
    falls back to the latest earlier balance sheet within 730 days, else NULL
    (`mart.fn_daily_market_cap` reads `shares_outstanding > 0`).
  - **Share counts under a deep reverse split** (#491). SF1's counts are whole shares
    in today's terms, so an old period's recovered count is a multiple of the splits
    since (APVO's 16,410,240 of 2016 = SF1's 2 × 8,205,120), coarse, and after one
    more reverse split SF1 says 0. Since 3.80.0 the loader keeps the held count
    against such a 0 or any move within that multiple, and a first load stores NULL
    (not recoverable), never 0. Loads before it stored the 0s (54 securities, all with
    cumulative reverse factors of 1,000x or more, 2026-12-22): `ingest fundamentals
    --zero-shares` restores them from the row a correction replaced or the previous
    version, else sets NULL. A 0 still in a share column means SF1 gave 0 with no
    reverse split since. In the panel a NULL count gives NULL market cap, EPS and
    issuance; a 0 gave a market cap of 0.
  - **Beta:** the slope of a year of daily adjusted returns on SPY's, from at least
    120 of them.
  - **Where neither can be derived** (no SF1 shares: funds, ETFs, secondary classes,
    names Sharadar does not cover; or too few returns), it shows `core.security`'s
    vendor snapshot instead.
  - **Which applies to a value:** `mart.v_security_attributes` says, in
    `market_cap_source` / `market_cap_as_of` and `beta_source` / `beta_as_of` /
    `beta_returns`.
- **`mart.v_security_profile` (`security_profile`) keeps `core.security`'s snapshot.**
  That is FMP's last screener value, frozen since the cutover (2026-10-22) for every
  security Sharadar feeds, because FMP's screener runs only in FMP's night.

**Market cap over time** is `mart.fn_daily_market_cap(security_ids, start, end)`
(0042): every raw bar's cap, with the count, the share factor and the balance sheet
(`fiscal_date`, `known_from`) behind it. The MCP tool `market_cap_history` and `duk mc`
read it.

> **Wrong answer:** building the series by hand from `core.balance_sheet`. That forgets
> one of two things. The cover count is in the terms of its `known_from`, so it must be
> multiplied by the splits since. And SF1's share factor: an ADR's count is of ordinary
> shares, so TSM's cap without it is five times too high.

> **Wrong answer:** a panel row from a warehouse before migration 0043, for an ADR or
> a multi-class issuer. Before 0043 the panel omitted the share factor, and its market
> cap and value yields were off by it (TSM's five times). A row with a `share_factor`
> column carries it; after `fafnir db migrate`, it is there once `fafnir db
> refresh-marts` has run.

> **Wrong answer:** quoting the profile's market cap or beta for a Sharadar-fed
> security as current. Read the screener's, and say whether it was derived.

**Sector and industry** follow the same precedence (`core.v_security_classification`):
the feeding vendor's. For a security Sharadar feeds, that is Sharadar's names mapped
onto fafnir's, and `attributes_source` says so. Both views, the panel and the
industry aggregates read it. `core.security`'s columns are never overwritten.

## 4. Delisted securities are retained, deliberately

No survivorship bias is a design goal, not an oversight. The warehouse keeps
companies that stopped trading, with every bar.

> **Wrong answer:** a screen or a universe count that includes companies dead for
> years, described as "the current universe".

Filter `is_actively_trading` unless you specifically want the historical
universe. When you do include them, say so.

**Issuers that died before fafnir first ran** are minted from Sharadar
(`core.security.source = 'sharadar'`, #71) when they last traded on or after
1998-01-01. Until the Sharadar backfill (#75) loads them, those rows hold **no
bars**: a count of delisted securities is larger than the set with history. Before
1998 no vendor records delistings, so a cross-section is survivor-only there
(ADR 0016).

> **Wrong answer:** "the warehouse has no survivorship bias" for a pre-1998 date,
> or a delisted universe whose bars are assumed to exist because the row does.

## 5. One `security_id` survives a rename

FB → META keeps one `security_id` and one continuous price history. The ticker
lives in `core.symbol_xref` over time: `valid_to IS NULL` is the current ticker,
`valid_to IS NOT NULL` is one it used to trade under.

> **Wrong answer:** "META has no history before 2022."

The resolver ladder tries the live ticker, then the primary symbol, then a former
ticker — so `resolve_symbol('FB')` finds META and says it matched a former ticker.
An unapplied rename is the opposite problem: the company's identity is split
across two `security_id`s, and neither has the whole history. `fafnir status`
reports those under **Renames**.

A ticker's periods are also the answer to *who traded under it on a date*:
`resolve_security_id(db, symbol, as_of=…)`, `duk ph CC@2008-06-30`, and
`resolve_symbol(as_of=…)` on MCP (#80). Loaders never pass a date. See §24 for
why the bare ticker is not enough once a ticker has been reused.

## 6. `ttm_dividend_amount` is anchored to the security's own last ex-date

Not to `now()`. Deliberately: a view whose output changes with the clock cannot be
compared between two runs, and a delisted security would report a TTM of zero
rather than "nothing since it stopped trading".

> **Wrong answer:** a stale yield on a delisted name, presented as current. Always
> check `last_dividend_date` before turning TTM into a yield.

## 7. Money is `NUMERIC(20,6)`, and the cliff is 5e-7

Below roughly 5e-7 a price cannot be represented; between ~5e-7 and 1.5e-6 the bar
**stores with `open = high = low = close`** rather than being rejected, and that
is indistinguishable downstream from a genuine no-trade day.

> **Wrong answer:** volatility or returns computed across a run of flattened
> bars. They are fictional, not approximate.

`price_scale_collapse` flags exactly this. Its `detail` holds the source high/low
that `core.daily_price` no longer has.

Related: decimals arrive from the MCP tools as **strings**, not floats, so exact
NUMERIC money is not silently turned into binary floating point at the last step.
Convert deliberately if you need to compute.

## 8. `price_*` DQ flags repeat; every other check does not

`price_*` is one row per *detection* (by design — the count drives the watermark
hold logic). Everything else is one row per *open condition*.

> **Wrong answer:** "the DQ queue is exploding" when one stuck symbol is
> re-quarantining the same bar nightly.

`dq_totals` separates them: read `distinct_condition_flags` for the count of
problems. Two `price_*` checks are not quarantines and do not repeat:
`price_scale_collapse` and `price_restatement_conflict` (the bar was stored, or kept)
are one row per open condition. `price_split_scale_mismatch` is a quarantine and
repeats like the rest. **Sharadar's quarantines do not repeat:** since #98 its
price loader flags each bar once (`detail.source = 'sharadar'`). No Sharadar
watermark waits on the count, and its nightly deltas overlap, so the same bad bar
is read on several nights.

## 9. Open DQ is a count of problems, not of runs

A standing condition is flagged once and stays one row until someone sets
`resolved_at`, however many nights it goes unfixed. So a **rising** count means
new problems. Nothing closes flags automatically.

## 10. `mart.v_security_dq_open` shows open flags only, and never `detail`

The read profile's `dq_summary` reads that view. It deliberately withholds
`detail`, resolved rows, `resolved_by` and `resolution_note` (ADR 0009).

> **Wrong answer:** "this security is clean" when it has a resolved history full
> of caveats, or "there is no detail" when there is and you were looking at the
> wrong tier.

Use `dq_queue` (ops profile) for detail and resolution history.

## 11. `ops` is invisible to every read role

`ops` is granted to `fafnir_ingest` (write) and `fafnir_ops` (the agent read
tier). Neither `fafnir_app` nor `fafnir_read` can see it at all.

> **Wrong answer:** concluding lineage does not exist because a mart-only
> connection could not find it.

## 12. `vwap` is nullable and unconstrained

An unusable vwap is dropped rather than failing an otherwise good bar. A NULL vwap
is normal and is not a data-quality problem.

## 13. Volume on the adjusted series is back-adjusted

A deep forward-split history multiplies volume by the cumulative split ratio, and
it can exceed int64 — which is why the adjusted path falls back to exact Python
ints. Adjusted volume is not "shares that traded that day"; raw volume is.

## 14. One ticker's vendor history can span several issuers

FMP serves a ticker's whole history, whoever used it. A new ETF or SPAC minted with
a full backfill therefore arrives carrying the bars of every earlier instrument on
that ticker: CAPA (a 2026 ETF) held a 2003–08 stock and the 2020–21 HighCape SPAC;
BID (a 2026 SPAC) holds Sotheby's 2003–2019.

> **Wrong answer:** "Tribeca Strategic Acquisition has traded since 2003", or
> deleting the earlier bars as junk when they are the warehouse's only copy of a
> delisted company.

The first bar of the real listing is usually ~$25 for an ETF and ~$10 for a SPAC,
after a gap of months or years. Split the history at gaps before reading any
statistic across it.

## 15. The "unadjusted" feed is sometimes adjusted, and a split row can be invented

Some histories arrive already back-adjusted for later reverse splits — a leveraged
ETF opening at 6,229 on 46 shares (SMUP), or trading at 30,000–108,000 (WZRD). And
FMP has stored split rows that exactly match a history it holds at the wrong scale
(HUN's "10:1 split" in 2014; AKR's closes up to 149,613,176), so the adjusted series
is smooth and both series are wrong.

> **Wrong answer:** "the adjusted series is smooth, so the split is real." Check the
> price levels against what the instrument could have traded at.

## 16. MLK Day 1990–1997 is a session (migration 0041)

NYSE first closed for Martin Luther King Jr. Day in 1998. Until migration 0041 the
calendar closed it from 1990, so real bars on those eight Mondays (BXMT, ALNT, AIRT,
PRG, ASRV, ARWR, UEIC: 14,183 of them) read as non-session, and both price loaders
dropped them from any history loaded since the set-aside existed. Check
`meta.schema_migration` for 0041 before reasoning about those dates.

> **Wrong answer:** treating those bars as non-session prints to delete. And after
> 0041, a `gap` on one of those dates is usually a bar a loader dropped: re-fetch it
> (`ingest sharadar-prices --backfill` for a Sharadar-fed row), don't accept it.

## 17. Some ETFs' newest bar is provisional

For several thinly traded ETFs FMP serves a last bar that it restates the next night,
sometimes from or to the wrong scale (XNDX, MILK, MSEP, NODE; VDG's *restated* bar was
the bad one).

> **Wrong answer:** an outlier on the newest bar read as a market move, or deleted
> as a bad bar, on its first night. Recheck it after the next load.

## 18. Warrants, rights and units are not in the universe (ADR 0012)

From the release that carries ADR 0012, `ingest securities` skips them. The ones
minted before it stay until an operator runs `fafnir security descope`, once. Until
then the load no longer refreshes them, though their prices still load. Whether it
has run is an `ops.ingestion_run` row with endpoint `security-descope`. After it, a
warrant, right or unit that *is* present was kept on purpose. Either it was
declared (`fafnir track list`), which is for tickers that still list, or it was
named with `--keep` on that run (the audit row's `kept_by_option`), as Granite
REIT's delisted `GRP-UN` was. SPAC class A shares are still held either way.

**Never propose `track add` for a delisted ticker.** `ingest tracked` looks only for
a *listed* security under a declared ticker. It finds none, and mints a new, active
one that the price step backfills with a duplicate of the history. If FMP has no
profile for the ticker, it raises `tracked_symbol_unknown_to_source` every night
instead.

> **Wrong answer:** "fafnir has no data for ABCDW" read as a load failure, or a
> SPAC's unit or warrant history expected next to its class A shares. Equally, a
> warrant still held before the descope has run is not a filter failure.

## 19. A dividend can be stored twice across a ticker change

After a rename, FMP files a distribution again under the new ticker. When a split
takes effect on the record date, it also restates the amount on the new share
basis and dates it at the ticker change.

OPNW (VerifyMe → OpenWorld, 2026-09/10) carried two rows with the same record and
payment dates: $0.15 ex 09-29 under VRME, and $1.50 "ex 10-01" under OPNW. That was
one dividend counted twice, and it put the adjusted prices about 17% low.

When a split and a dividend share an ex-date, the stored dividend is in
**post-split** terms (since v3.4.0, #286). `fafnir adjust` puts the prior raw close
on the same basis before valuing the dividend: it multiplies by the split's den/num,
so a 1-for-2 reverse split doubles it. Before v3.4.0 the rule was the reverse, and
OPNW's operator row ($0.15 ex 2026-09-29 alongside its 1-for-10) was entered
pre-split. That row and any vendor row like it must now be restated: ×10 for OPNW.

The vendors do not agree on a basis. AVZO's Sharadar row ($27.80 ex 2026-11-23,
with a 1-for-2) is post-split. It was skipped as `dividend_exceeds_price` until
v3.4.0, and the adjusted series showed −86% on a day a holder made about 3%. Since
v3.4.0 it shows **+33%**: the dividend factor (P − D)/P gives an ex-date return of
C₁ / (P − D) − 1, which equals a holder's (C₁ + D) / P − 1 only when the price falls by
exactly D. A distribution worth 90% of the price magnifies the rest of the day's move.
Do not read a large distribution's adjusted ex-date return as the holder's. Several
FMP rows are pre-split. The tape decides it: a pre-split amount D on a split with
price factor s opens near (P − D)·s, a post-split one near P·s − D.
`dividend_split_basis_suspect` flags a row whose ex-day open fits the pre-split
amount, or no dividend at all, better than the post-split one.

> **Wrong answer:** two dividends with the same record and payment dates read as two
> distributions; or a pre-split amount left on a split's ex-date because "that was
> the rule". Restate it per post-split share (`actions delete`, then `actions add`).

## 20. A venue transfer can arrive as a delisting

FMP's delisted feed has reported a move between exchanges as a delisting. ET, SUN,
SUNC, USAC, DDS and DDT moved from the NYSE to the Texas Stock Exchange (**TXSE**;
TSX is Toronto) after the 2026-10-02 close and kept their tickers. The nightly
sweep stamped them delisted 2026-10-05, and they stopped receiving bars.

FMP's profile and screener are no better guide. A week after the move they still
named ET's venue as the NYSE and called it `isActivelyTrading: false`, while
quoting its price and that day's volume. FMP had no code for TXSE. **Its price feed
is the evidence:** a security that delisted has no bar after its delisting date.

Since ADR 0014:

- **Caught.** The delisting sweep declines a recent delisting the vendor has bars
  after, and flags `security_delisting_contradicted`. The nightly price universe
  keeps a listed security with a bar in the last 30 days even when FMP calls it
  inactive, and the universe load raises `security_inactive_but_trading` when it
  turns such a row inactive.
- **Decided** by an operator, or by you after a dry run and an explicit yes:
  `security venue-transfer` for a move between listed venues, `security delist`
  for a delisting, such as a move to OTC (`references/dq-playbooks.md`).
- **The venue is fafnir's own.** `exchange_code = 'TXSE'` with a non-null
  `venue_override` means the move was recorded by hand. The nightly load keeps it
  until FMP names a venue other than `venue_override_left`.

Before reporting a large, liquid name as delisted, check for bars after its
`delisted_date` and for these flags, then look for a public notice of a move.

> **Wrong answer:** "ET was delisted on 2026-10-05". It changed venue.

## 21. FMP restates bars, and the warehouse keeps the first print

FMP's first print of a bar is usually right; what it serves on a later read of the
same date often is not. From 2026-09-16 the nightly re-read of the last five
sessions stored another fund's prices over first prints (OUSL ~11 -> ~58, QCJL ~26
-> 0.07), prices at the scale of a split not yet gone ex (GCDT x6, ZBAO x50, volumes
unchanged), and a phantom split's scale (SKYD x2). An operator re-fetch once
returned prices right and volume x50.

Since v1.5.0 the nightly load keeps the stored bar when the re-read moves the close
by more than 1.25x or the volume by more than 3x, either way, and flags
`price_restatement_conflict` with both sides. Only an explicit `ingest prices --from`
overwrites, and it prints what it restated.

> **Wrong answer:** "the vendor corrected it, so the stored bar is stale." Read the
> conflict's `detail`: the first print is usually the right one, and when it is not
> (SKYD 10-02), a probe and a re-fetch put it right in one step.

> **Wrong answer:** "core.daily_price.loaded_at says the bar was loaded last night,
> so that is what dorq read." The 5-session re-read rewrites `loaded_at` and
> `ingestion_run_id` on every overlap; `dq compare` reads the run's own holding
> snapshot instead.

## 22. A row's `source` is who supplied it, not who feeds the security (ADR 0015)

Since Sharadar loaded (the backfill, then the 2026-10-22 cutover), one security's
history can hold rows from two vendors.
`core.daily_price.source` and `core.corporate_action.source` name the party that
wrote **that row**; `core.security.source` names the vendor that **minted** the
security. Neither says which vendor loads its next bar: that is the open link with
`is_feed = true` in `core.security_vendor_xref`. With no such link, FMP feeds what it
minted (`repo.fmp_fed`, #98), whichever vendor is primary.

> **Wrong answer:** "AAPL is an FMP security, so this 2019 bar came from FMP." Read
> the bar's own `source`. A Sharadar correction may have replaced it, and
> `ops.vendor_correction` holds the FMP row it replaced.

> **Wrong answer:** "the vendors disagree on this date, so one of them is broken."
> A divergence can be a convention. Volume is the one found: `vendor correct`
> replaces differing *prices* with Sharadar's, and keeps FMP's volume (#69's
> convention, `--volume keep`).

Precedence is `operator > sharadar > fmp` (`tiingo` keeps a dormant rank between
them: not adopted, 2026-10-30). FMP never overwrites a Sharadar
row, and no vendor overwrites an operator row. `mart` views do not expose `source`
(ADR 0009); answer provenance questions on the ops tier.

## 23. Sharadar-sourced raw history is derived; the split-ratio check guards it

A `core.daily_price` row with `source = 'sharadar'` was not observed raw. SEP serves
split-adjusted prices and a raw close (`closeunadj`); fafnir recovers the raw open,
high, low and volume with the product of the ACTIONS splits after the date (#75,
ADR 0004's amendment). The close is exact to SEP's 3 decimal places; the others are
off by up to 0.0005 × the cumulative split factor (#49). A recovered high that fell
below the close, or a low above it, within that rounding was set to the close
(counted `rounding_clamped` on the run); before that fix, run 403 quarantined such
bars as `price_cross_field_violation` instead.

> **Wrong answer:** treating a Sharadar bar's open/high/low on a split-heavy dead
> issuer as exact to the cent, or ignoring `sharadar_split_ratio_mismatch`.

Where the vendor's own `closeunadj / close` disagrees with ACTIONS, the bar was
recovered with the vendor's ratio and the security carries
`sharadar_split_ratio_mismatch`: a split is missing from ACTIONS or wrong there,
so the security's adjustment factors (built from ACTIONS, #73) are suspect too.

## 24. A ticker names several securities over time

Tickers are reused. Since the dead issuers were minted from Sharadar (#71), one
ticker can belong to several securities in `core.symbol_xref`: Circuit City
(Sharadar, a closed period ending 2009) and Chemours (FMP, an open period) are both
`CC`. The bare ticker resolves through the ladder to the security holding it now,
or last.

> **Wrong answer:** reading `CC` from 2005 to 2020 as one company's history. Before
> 2009 it is Circuit City's, after 2015 Chemours's, and the bare ticker reaches
> only one of them.

- **Name a date for history.** `CC@2008-06-30` is Circuit City, `CC@2020-06-30`
  Chemours. A period's `valid_to` is its last day. A date nobody traded under the
  ticker finds nothing, unless a security still carries another issuer's bars
  under it (§14).
- **A 1900 start is not a fact.** A period starting 1900-01-01 is the "first seen"
  fallback (`upsert_symbol_xref`): fafnir never learned when the ticker started.
  The dated lookup counts such a period only from its security's first bar. Read
  that date as "since before fafnir knew", never as a listing date.
- **Two answers.** `duk` prints the other securities a bare ticker has named
  (on stderr, db mode). On MCP, `resolve_symbol` returns one security: when the
  question is about a past date, pass `as_of`.
- **Keys are safer than tickers.** A `security_id`, a CIK/ISIN/CUSIP, or
  `mart.v_security_lifecycle` (`symbol` with `first_trade_date`/`last_trade_date`)
  names one security without the date.

## 25. A series can change vendor at the cutover date

From the cutover (#125), a security Sharadar feeds gets its new bars as `source =
'sharadar'`. Its bars before that date are FMP's, except those `vendor correct`
replaced. So one series has a seam on the day Sharadar became primary, and a
rollback adds a second. Both dates are in the plan's decision log.

> **Wrong answer:** "volume stepped on the cutover date, so trading changed." The
> volume convention changed. Before the seam, corrected bars kept FMP's volume.
> After it, the volume is Sharadar's: on bars whose closes agree, FMP's over
> Sharadar's has a median of 1.0, with 88.5% within 1% and 94.9% within 5% (#69).
> Prices are continuous across it: `vendor correct` made the two vendors agree
> before the switch.

How to see it:
- **The seam in one series:**

  ```sql
  SELECT source, min(trade_date), max(trade_date), count(*)
    FROM core.daily_price WHERE security_id = … GROUP BY 1 ORDER BY 2;
  ```

- **When the feed moved:** the `vendor feed` runs (`ops.ingestion_run`, `endpoint =
  'feed'`), with who made them in `params.by`.
- **Who feeds it now:** the open link with `is_feed` (§22).

What else changes across the seam:
- **Sharadar's raw bars are recovered** (§23), FMP's observed.
- **Revisions.** Sharadar revises its own bars after the fact. The nightly rewrites
  one only when the change is material (`revised` in the `prices:nightly` run's
  counts). `price_restatement_conflict` is FMP's check, so it stops for the
  securities Sharadar feeds.
- **Older bars are never re-vendored.** A bar FMP wrote before the seam stays FMP's
  (`kept:fmp`): the nightly never overwrites another vendor's row.

## 26. The factor panel is point in time, except its classification

`mart.fundamental_panel` (#100) holds, at each month-end from 1998, the factors from the
statements known then, against that day's raw close, with share counts in that day's
terms. It is materialized: refreshed by `fafnir db refresh-marts`, and refused until the
first refresh after the migration. `mart.fn_fundamental_snapshot(as_of)` and
`mart.fn_fundamental_panel(dates[], lag)` compute the same rows live.

> **Wrong answer:** a sector-neutral backtest built on `sector_name`. The panel's
> `sector_name`, `industry_name` and `exchange_code` are the security master's
> **current** values: a company that moved sector is in its new one in 1999 too.

> **Wrong answer:** "no row, so no data". A security has no row in a month when it did
> not trade that week, when its latest period known ended more than two years before,
> or when it has no statements at all (a secondary share class, an ETF). The statement
> tables say which.

How to check a row:
- **Its basis:** `basis`, `fiscal_date`, `known_from`, `knowledge_source`; the TTM it
  rests on is `mart.fn_fundamentals_ttm(as_of_date)` at `fiscal_date`.
- **The invariant:** `SELECT count(*) FROM mart.fundamental_panel WHERE known_from >
  as_of_date` is 0, always.
- **Its market cap** is `close_raw × shares_outstanding_as_of`, the count put in
  `as_of_date`'s terms with `mart.v_corporate_action`'s splits. A P/E that is 2, 7 or
  112 times off means a split is missing from the warehouse's list (ADR 0019).
- **Times its share factor** (0043): `market_cap` is `close_raw ×
  shares_outstanding_as_of × share_factor`, the same cap as `mart.fn_daily_market_cap`
  on the same day. EPS and issuance are per traded share. So a cap that is 5 times
  `close_raw × shares_outstanding_as_of` is an ADR's ratio, not an error.

## 27. A spin-off is a split row whose ratio is not a share count

The rule is spin-as-split: one split row on the ex-date whose ratio is the inverse of
the total-return factor, `parent_close_ex / (parent_close_ex + value received)`
([operations.md › A spin-off is a split
row](../../../../doc/operations.md#a-spin-off-is-a-split-row)). FMP files its
spin-offs this way (with a 1 − D/P factor); operator rows follow the formula (HON
2026-06-29, NVRI 2026-06-01, CTVA 2026-10-01, VHI 2007-03-27). Sharadar's `spinoff`
ACTIONS stay events, and nothing converts them.

> **Wrong answer:** "VHI did a 2.24-for-1 split in 2007", or deleting a split row
> because the raw close fell by something other than its ratio. Read an odd ratio
> (10000:4109, 224278:100000) as a spin-off first, and look for a distribution in the
> issuer's filings.

> **Wrong answer:** trusting the share count or market cap across an unmarked one.
> `core.corporate_action.split_kind` (v3.8.0, #283) says which split rows are spin
> factors: `spin_factor` rows adjust prices and nothing else, and the market cap, the
> screener, the factor panel and adjusted volume skip them. A row still `shares` is
> read as a share change, so the cap is overstated by the ratio from the ex-date until
> the next balance sheet is known (VHI 2007-03-27..05-07: 255.9M shares for 114.1M),
> and adjusted volume before the date is scaled by it. Check the kind
> (`mart.v_corporate_action.split_kind`, `actions list` shows `spin factor`); `fafnir
> actions mark-spins --dry-run --all` lists what is marked by evidence and what is
> left to classify with `actions kind` (operations.md, "Marking spin factors").
> A ratio below 1 on a spin-off's date is a reverse split, not a spin factor (#384);
> a reverse split and a spin-off on one date are two rows, a share split and a spin
> factor (0070, #392).

## 28. The adjusted ex-date return is fafnir's convention, not CRSP's

`fafnir adjust` multiplies every close before an ex-date by (P0 − D) / P0, P0 the raw
close before it (`ingest/adjustments.py`; on the post-split basis when a split shares
the date, §19). So the ex-date's adjusted return, `mart.fn_total_return_panel`'s
`total_return` and duk's `panel prices`, is **P1 / (P0 − D) − 1**. CRSP's, a holder's,
is **(P1 + D) / P0 − 1**. They differ by

    D · (P1 − (P0 − D)) / (P0 · (P0 − D))

which is zero when the price falls by exactly D. On correct data the two agree to
second order. They part when the price does not move as the dividend says, and then
fafnir's is the larger by about the yield. The owner kept fafnir's convention on
2026-12-22 (#490): switching would rewrite every stored adjusted price, and the gap
is a signal. A dividend whose ex-date close does not fall is almost always misdated
or spurious. QUIP's $7.00 special of 1999-05-11 reads +13.1% here and +8.4% under
CRSP's. The 1999 phantom distributions (JEF, NRT, APT, ONIT, SHEN) were found by
these returns.

`dividend_no_drop` (`dq run`) flags the dividends where the price did not fall by at
least half the dividend net of SPY's move that session, when the dividend is at least
3% of the price and six times the stock's own daily noise (operations.md, "A dividend
the close does not fall by"; the playbook says how to work one).

> **Wrong answer:** reading a large ex-date `total_return` as the holder's, or
> "fixing" it by switching to (P1 + D) / P0. A phantom gain of about the yield on an
> ex-date is a dividend to redate or delete, not a convention to change. When a
> distribution is real and large, the holder's return is (P1 + D) / P0 − 1: compute
> it from the raw closes and the dividend, and say so.
