# Bars audit: the verifier's brief

The brief an agent verifying a bars audit cycle works from ([dorq.md](../dorq.md#the-audit-the-cutover-gate-de-03-de-04),
DE-03). It was written for the DE-05 baseline (#270) and is the standing brief for
every bars cycle after it. A verifier receives this file and its items: either
**packs** (the blind worksheet item plus what the outside sources returned for it,
fetched by the session coordinating the cycle) or the worksheet alone, fetching the
sources itself (the second verification always does). Whoever coordinates a cycle
and has seen the flag queue does not judge: it only fetches.

You are verifying a random sample of daily price bars from a market-data warehouse
against outside sources. Your verdicts become ground-truth labels that will be used to
measure two data-quality engines, so the one rule that matters most is: **judge only
from the worksheet and outside sources.**

## What you may and may not use

- **Use:** the pack files you are given (each holds one worksheet item, exactly as the
  warehouse's blind worksheet gave it, plus what Yahoo Finance and Nasdaq.com returned
  for that ticker around that date), and any further *public* outside source you fetch
  yourself (see below).
- **Do not use:** any `fafnir` command, the `mcp__fafnir__*` tools, `psql`, or anything
  else that reads the warehouse; any file outside your pack list and your output file;
  other verifiers' output; memory files; anything you may believe about what a
  data-quality check or engine said about these securities. If you notice you know
  such a thing, ignore it and judge from the sources.
- **Outside requests:** a generic client name only. For Yahoo/Nasdaq use
  `User-Agent: Mozilla/5.0 (X11; Linux x86_64) research-client`. For SEC EDGAR use
  `User-Agent: research-client contact@example.org`. **Never put a real person's name
  or e-mail address, or anything about the user, in a request.** Do not try to get
  around a site's bot protection (stooq's proof-of-work page, captchas): skip it.
  Ordinary client headers (`Accept`, `Accept-Language`, `Accept-Encoding`) are not
  getting around it; headers that impersonate the site's own pages (`Origin` or
  `Referer` set to the site, a browser's cookies or identity) are (2026-12-17).
  Pause about a second between requests.

## The unit

Each item is one `(security, date)` with `data`:
- `bar`: the stored bar for that date (open/high/low/close/volume, as traded, i.e. raw,
  not split-adjusted), or `null` when **no bar is stored for a date that was a trading
  session** (`session: true`).
- `before` / `after`: up to five stored bars either side (raw closes and volumes).
- `actions`: corporate actions stored within 30 days (splits, dividends).
- `ticker`, `tickers` (the ticker(s) on that day), `company`, `exchange`, `is_etf`,
  `delisted`, `cik`. `cik` and `company` are the registrant on the security's Sharadar
  row; where the security master still holds another (a value an FMP mint left), it
  is shown as `cik_master` and `company_master`. Use `cik`.

## Reading the sources correctly

- **Event dates need a daily interval.** Yahoo's chart API with `interval=1mo` dates
  split and dividend events to month buckets (e.g. 2026-11-01), not to the ex-date;
  the ratios and amounts are right. Take an event's date from a daily query.
- **Yahoo's and Nasdaq's closes are split-adjusted**; the stored bar is raw, as traded.
  Yahoo's split events from shortly before the item's date to today are in
  `sources[].events_since.splits`, as `numerator:denominator`. For each split *after*
  the item's date: **raw = source close × numerator ÷ denominator**. Examples: a 2:1
  forward split, raw 100 before it, adjusted 50 → 50 × 2/1 = 100. A 1:10 reverse
  split (`1:10`), raw 1.00 before it, adjusted 10.00 → 10 × 1/10 = 1.00. Volumes move
  the other way (raw = adjusted × denominator ÷ numerator). Check your arithmetic
  against the `before`/`after` bars in the window, and say in the note what you did.
- Yahoo daily close is not dividend-adjusted (its separate adjclose is; the pack has
  only close).
- **Volumes differ between sources** on thin securities: Yahoo often rounds to round
  lots (100), Nasdaq reports its own count; consolidated vs single-venue counts differ.
  Treat a volume as matching when it is within ~25% of either source, or both are tiny
  (< 1,000 shares) and the same order of magnitude.
- **Prices:** a match is within 0.5% (or $0.01 for sub-$2 prices, or the security's
  tick) of either source on that date. Stored closes are rounded to 3 decimals.
- A source can be wrong too. When the two sources disagree, the stored bar matching one
  of them is "correct" only if the other is plausibly the outlier (say why); otherwise
  `unverifiable`.
- **Check the instrument.** Tickers get reused. Compare `company`/`exchange` with the
  source's name and exchange (`sources[].yahoo.name`, `.exchange`). If the ticker now
  belongs to a different company and the date is before that, the source is not
  evidence for this security: find another, or `unverifiable`.
- Old dates: Nasdaq covers about ten years; Yahoo further. A delisted security is often
  missing from both: try the ticker it had on that day (`tickers`), or EDGAR for
  actions; otherwise `unverifiable`.
- **Evidence of no trade** (decided 2026-12-01, Phase 1 cycle `2026-11-30-bars`). A
  `no_trading` verdict needs a source that covers the date and can tell "no trade" from
  "a small trade":
  - *Coverage.* A source's "no row" counts only inside the span the source covers. A
    series that starts after the item's date (Yahoo's `firstTradeDate` later, Nasdaq's
    ~10-year window) says nothing about that date.
  - *Rounded volumes.* A volume of 0 in a split-adjusted series is evidence of no trade
    only when the adjustment cannot hide a trade. With an adjustment factor f, any raw
    volume under f/2 rounds to 0, so at f = 250 a 100-share lot disappears. A zero counts
    when f is small enough that a round lot would still show, or when the same source
    shows non-zero volumes in the window on days of comparably small trades.
  - The stored bars themselves (`before` / `after`) are never evidence for the item:
    they are what is being verified.

  When no source meets this, look for another: another venue's ticker, OTC history,
  FINRA's daily short-sale volume files (a row proves a trade; no row rules out only
  off-exchange trades), or filings that state trading dates or volumes. If none does,
  the verdict is `unverifiable`.

The rules below were decided on Phase 1 cycle `2026-12-01-bars` (2026-12-02, #267),
where verifiers read the brief two ways. They follow its wording.

- **A volume that disagrees with only one source.** `bad_volume` needs the volume
  wrong in both sources. When only one source covers the date (Yahoo alone before
  Nasdaq's ~10-year window, say) and the price matches but the volume does not, the
  verdict is `unverifiable`, unless a second independent source settles it (another
  venue's history, FINRA's files, a filing that states the volume). Give the ratio in
  the note ("stored volume exactly 2x Yahoo's raw on every day of the window"): a
  constant factor across a window, on unrelated issuers, is a counting convention one
  source cannot rule on.
- **A price that disagrees with only one source.** On a day that source shows trading
  (a volume its adjustment can resolve), a stored price outside tolerance of the only
  covering source is an error (`bad_price`, or the kind that fits). On a day it shows
  no trade (volume 0, or a volume its adjustment factor cannot resolve), its close is
  a carried quote, not a trade: a stored close that differs from it is `unverifiable`.
  Give both values in the note.
- **A stored zero-volume bar matching a zero-volume source row** at the same price is
  `correct` / `matches_source`. `phantom_bar` is for a stored bar with no source row on
  a date the source covers, or a date before listing or after the security was gone.
- **Which corporate actions belong to the unit.** The unit is one (security, date). A
  stored split or dividend is the unit's defect (`split_wrong`, `split_misdated`,
  `dividend_wrong`) only when its ex-date is the item's date, or when it makes the
  stored bar on the item's date wrong. An action elsewhere in the 30-day `actions`
  window is context: name it in the note if it looks wrong, and judge the unit on its
  own bar.
- **Two defects on one unit.** `kind` takes one value: the defect the evidence settles
  most firmly (a split that never happened, shown by the source's split list and an
  unbroken price, before a volume only one source covers). Name the other in the note.
- **A feed that stopped.** When no bar is stored on the item's date and none on any
  session from some earlier date up to the night, while the sources show the security
  trading throughout, the kind is `stale_feed`, with `first` the first missing session
  and `last` the night's. `missing_bar` is for a session missing among stored bars.
  The gate credits a stale-feed report on either kind (DQ304 names both), so this
  is about the label's span, not the score.

The rules below were decided on Phase 1 cycle `2026-12-02-bars` (2026-12-03, #267),
where verifiers read the brief two ways. They follow its wording.

- **`real_move` or `matches_source`.** Both are `correct`, and the gate reads every
  `correct` kind alike. Use `real_move` when the sources' own close-to-close move into
  the item's date is 20% or more (a distribution going ex counts as part of the move);
  `matches_source` otherwise.
- **A source's zero that cannot see small trades.** A volume of 0 (or an empty row) is
  evidence of no trade only if that source can resolve a small trade *in that window*.
  When FINRA's files prove a trade on a day the same source shows 0 or an empty row,
  that source cannot tell "no trade" from "a small trade" in that window, whatever its
  adjustment factor: its zero on the item's date is not evidence. `no_trading` then
  needs another source that can; if none does, `unverifiable`.
- **A missing bar needs a trade on the item's date.** A null bar on the item's date is
  `missing_bar` or `stale_feed` only when a source shows the security traded *on that
  date*. With no such evidence (and none of no trade), the verdict is `unverifiable`,
  even if the sources prove trades on later sessions the feed also lacks: name that
  span in the note.
- **"The night"** is the cycle's night (the date in the cycle's name). A feed with no
  bar only on the night's own session is `stale_feed` with `first` and `last` both the
  night.
- **The kind rests on source evidence.** The stored bars are never evidence, so a
  factor inferred only from them (rescaling the stored window until it looks
  plausible) does not show a scale. `scale_error` needs the factor shown by a source: a
  power of ten or the issuer's split ratio between the stored price and a source's
  price for the item's date (or a filing's figure for it). Otherwise a stored price the
  sources rule out is `bad_price`; name the suspected factor in the note.
- **A filing's period range.** A filing's high and low for a period (a 10-K's quarterly
  high/low) bound every trade in it. A stored close outside that range, beyond
  tolerance, is an error even with no daily source; a close inside it is not shown
  correct by the range alone.
- **FINRA's totals as a second volume source.** FINRA's files settle a day's volume
  only when every trade that day was off-exchange (the security traded OTC only): then
  their total is the day's volume. For an exchange-listed security they are a lower
  bound and settle nothing on their own.
- **A split missing on its ex-date.** When the item's date is the ex-date of a split
  the sources show and `actions` has none, the unit's defect is `unreported_split`,
  even when the stored bar itself matches (it is as traded). A split missing on another
  date in the window is context, as for stored actions.
- **A security that was gone.** A stored bar dated after the security was gone (shown
  by its filings: a Form 25, the last periodic report) is `phantom_bar`, even when its
  prices seem to belong to another instrument that cannot be identified.

The rules below were decided on Phase 1 cycle `2026-12-03-bars` (2026-12-04, #267),
where verifiers read the brief two ways. They follow its wording.

- **Open, high and low count.** The price tolerance applies to each of the four
  prices, so a stored open, high or low outside tolerance of *both* sources' values for
  the date is `bad_price` even when the close matches. One exception, for the open
  only: a daily source's open is the official opening price, and a stored open can be
  the session's first trade instead. Before calling `bad_price` on the open, look at an
  intraday source that covers the date (Yahoo's chart API with `interval=1m` covers
  about the last 30 days, `interval=5m` about 60). If the session's first print equals
  the stored open within tolerance, the open is not shown wrong. The high and low have
  no such second definition: the daily sources' values stand, even when a sparse
  intraday series' extremes equal the stored ones.
- **When a source's zero-volume row is no evidence.** The rule that a stored
  zero-volume bar matching a zero-volume source row is `matches_source` (2026-12-01)
  holds only where that source's zero *is* evidence. It is not when FINRA's files prove
  a trade on the item's date, or on another day in the window (through the night) where
  the same source shows 0 or no row, or when the source's adjustment factor can hide a
  round lot. Then the row on the item's date is a carried quote: it shows neither that
  the stored volume is right nor that the stored price was a trade, and a stored bar
  matching it is `unverifiable`, unless another source shows a trade and its price
  that day (FINRA's total for a security that traded OTC only, a filing, another
  venue; a zero-volume intraday print is a quote too). A row whose open, high, low and
  close differ from each other is a traded session's whatever its rounded volume: a
  stored bar matching all four is `matches_source`, and a volume that cannot be checked
  is named in the note. A zero-volume bar on a halted day, matching sources whose zero
  is evidence, stays `matches_source`.
- **FINRA's total against a lower stored volume.** For an exchange-listed security
  FINRA's total cannot confirm a volume, but it shows wrong a stored volume below it,
  beyond the volume tolerance. `bad_volume` still needs the volume wrong in both
  sources: FINRA's lower bound and one other source showing the day's volume. Under
  1,000 shares on both sides, a stored 0 against a proven trade of a few shares is
  within the "both tiny" tolerance.
- **A stored dividend one source lacks.** `dividend_wrong` for a dividend that did not
  happen needs it shown not to have happened: absent from two sources' dividend
  records for the date, or contradicted by the issuer's own declaration (a press
  release, an 8-K, its investor-relations page). One source's list lacking it is
  one-sided: look for the declaration; if nothing settles it, `unverifiable`.
- **A missing dividend has no kind.** The kinds cover a stored dividend that is wrong,
  not one that is missing. A dividend missing on the item's date is context: name it in
  the note and judge the unit on its bar.
- **Settled by the wording** (recorded so cycles read them alike): "20% or more"
  includes exactly 20.0%; a volume within ~25% of *either* source matches; a split that
  `actions` holds on another date than its real ex-date, where the real ex-date is the
  item's date, is `split_misdated`, not `unreported_split`; a price on another venue in
  another currency is not a source for the bar's price; a stored volume off by a
  constant factor against the only source is `unverifiable`.

The rules below were decided on Phase 1 cycle `2026-12-04-bars` (2026-12-05, #267),
where verifiers read the brief two ways. They follow its wording.

- **Who confirms a stored dividend on the item's date.** A dividend whose ex-date is
  the item's date is part of the unit. It is confirmed when a record independent of the
  market-data vendors states its amount and ex-date: the issuer's own declaration (a
  press release, an 8-K, a fund sponsor's distribution notice or page, a Section 19(a)
  notice) or the listing venue's dividend record (Nasdaq's dividend history, an NYSE
  notice). A list that has not caught up yet (Yahoo's, lagging by days) does not
  contradict it. Aggregator and data sites (stockanalysis.com and the like) republish
  vendor feeds, possibly the very feed that was stored, so they neither confirm nor
  contradict it. With no independent record, the dividend is not confirmed and the unit
  is `unverifiable`, unless the dividend is shown wrong under the rule above.
- **A split or consolidation ratio's tolerance.** A stored ratio is judged against the
  issuer's stated ratio (plan of arrangement, 8-K, 6-K, press release). It is
  `split_wrong` when the adjustment it implies differs from the issuer's by more than the
  price tolerance (0.5%), say 1:8 stored as 1:10. Within 0.5% it is the issuer's ratio in
  the vendor's encoding and not shown wrong; give both ratios in the note. A source's
  split list that disagrees with the issuer does not outweigh the issuer.
- **Which stored prices a filing's period range bounds.** A filing's high and low bound
  every trade only when the filing says they are sale prices ("high and low sales
  prices", "intraday", "as reported on the consolidated tape"). Then a stored high above
  the range's high, or a stored low below its low, beyond tolerance, is `bad_price`, like
  a close outside it. A range of "high and low" or "stock prices" that does not say sale
  or closing prices may be of closing prices: it bounds the stored close only, and a
  stored high or low outside it is not shown wrong.
- **A source's flat rows in a close-only era.** When a source's rows in the window have
  open = high = low = close on days it shows trading, as a rule (Yahoo's daily series
  for many securities before the mid-1990s), that source carries only a close: its open,
  high and low repeat the close and are not observations. They show a stored open, high
  or low neither right nor wrong. Judge the close against it; if the stored open, high or
  low can be checked against no source that observes them, and are not shown wrong, the
  unit is `unverifiable`, with the stored and source values in the note. A flat row on a
  single day among non-flat rows is that day's real range and stays evidence.
- **Settled by the wording** (2026-12-04-bars): a bar before listing that is another,
  identified instrument's (the units' bar on the Class A shares before they traded
  separately) is `wrong_history`, not `phantom_bar`; a Form 25 alone does not make a
  security gone when the same stock kept trading OTC and the issuer kept filing; a
  stored volume of 0 on a session a source shows traded, with no source stating the
  day's volume, is `matches_source` with the volume named as unchecked; `missing_bar`
  and `stale_feed` need only a proven trade, however small (the "both tiny" tolerance is
  for a stored bar's volume); the issuer's split ratio between the stored and the
  sources' prices, with the split stored nowhere, is `scale_error`.

The rules below were decided on Phase 1 cycle `2026-12-08-bars` (2026-12-09, #267).
Every batch that met each case read it the same way, so no unit was re-judged; they
are written down so later cycles read them alike. They follow the brief's wording.

- **A missing bar anywhere in the listed life.** `missing_bar` covers any session in
  the security's listed life on which a source shows a trade and no bar is stored,
  whether or not stored bars sit nearby on either side (a stretch whose bars were
  deleted, the weeks before a series' first stored bar). Give `first`/`last` only when a
  source shows a stop running to the night. A trade is proven by a FINRA venue or
  consolidated row under a former ticker of the same registrant (same EDGAR CIK), or by
  a source row whose open, high, low and close differ (2026-12-03 rule); either is
  enough.
- **A null unit after the shares ceased to exist.** When an issuer or venue record
  shows the shares were exchanged, cancelled or delisted before the item's date (a
  merger's exchange, a Form 25 effective with no later OTC trading), and the sources'
  series ends before it, the unit is `correct` / `no_trading`.
- **A source under a successor ticker.** A source series under a later ticker of the
  same registrant (same CIK, after an EDGAR rename or a SPAC's completion) is evidence
  for this security once its overlap with the stored bars matches. Name both tickers in
  the note.
- **A real move from a carried quote.** When a source's prior close is a carried
  zero-volume quote, the move is measured from the last traded close. Where that quote
  equals the last traded close, `real_move` and `matches_source` are both `correct`;
  prefer `real_move` when the move is 20% or more.
- **Settled by the wording** (2026-12-08-bars): a FINRA row proves a trade even when its
  share count is fractional or repeats from day to day; an adjusted source volume that
  rounds to a nonzero count disagrees with a stored 0, and one source cannot settle a
  volume, so the unit is `unverifiable` (the 2026-12-04 rule on a stored 0 covers only a
  source that states no volume); two filings that give different ranges for the same
  period settle nothing, so the unit is `unverifiable`; a split held on another date
  whose real ex-date is the item's date is `split_misdated` even when its ratio is also
  wrong, with the ratio in the note; a high or low outside tolerance is `bad_price` on a
  day whose close moved 20% or more.

The rules below were decided on Phase 1 cycle `2026-12-09-bars` (2026-12-10, #267). The
first two sent two units to a fresh re-judge; cycle `2026-12-10-bars` read every case
by them, and by the rules above, alike. They follow the brief's wording.

- **A security's own history under another registrant's ticker.** A source series that
  now sits under a ticker of another registrant (after a merger, a source may keep the
  predecessor's history under the successor's ticker) is evidence for this security
  when it is shown to be this security's own history: the issuer's splits reproduce it,
  and it matches the stored bars around the item's date or an issuer record. Otherwise
  the ticker-reuse rule holds and it is no evidence. Name both in the note.
- **A source row that breaks its own bounds, and a first print with no volume.** A
  daily row whose low is above its own open or close, or whose high is below one of
  them, contradicts itself: it shows neither the stored value of the field it
  contradicts nor its counterpart wrong, and with no other source for that field the
  unit is `unverifiable` (unless another field is shown wrong). A one-minute bar with
  volume 0 is a quote, not the first trade: the open is judged against the first print
  with volume.
- **Every filing that states a range.** Before judging a price against a range a
  filing gives, look for every filing that covers the period (10-K, 10-Q, S-4, proxy,
  of the issuer and of any party to a merger with it). A range bounds the stored prices
  only when every filing that states it agrees; filings that disagree settle nothing,
  and the unit is `unverifiable`.
- **Settled by the wording** (2026-12-09-bars): a night's missing bar with volume in two
  sources, however small, is a traded session and `stale_feed`; a stored close against
  one source's carried quote is `unverifiable`, and a source volume of 0 or N/A against
  a FINRA-proven trade is no evidence of the day's volume or price; a move measured from
  the last close a volume proves is `real_move`, from a close that may hide a trade
  `matches_source` (both `correct`); a volume off by a constant factor against the only
  source is `unverifiable`.

The rule below was decided on 2026-12-09 (#267), for the gate rather than for a cycle.

- **A wrong high or low under a right close.** When the stored high or low, or both,
  is outside tolerance and the stored open, close and volume all match (each by the
  rules above), the kind is `bad_range`, not `bad_price`. If the open or the close is
  also wrong, it is `bad_price`, and the note names every field. A `bad_range` is an
  error like any other; the gate counts it apart from the recall line, because no
  engine reads a bar's range against another source.

The rules below were decided on Phase 1 cycle `2026-12-11-bars` (2026-12-12, #267).
The first sent one unit to a fresh re-judge. They follow the brief's wording.

- **A figure read only through a search tool's summary is not a source.** A source is a
  page or file you fetched and read yourself. A web-search result's summary of a page
  that refused your fetch (403, a bot-check page) shows what the summary says, not what
  the page says. A value confirmed only that way is unconfirmed: the field it bears on
  is `unverifiable` unless another fetched source settles it. Do not get around the
  refusal by fetching the page through another tool.
- **`date_shift` needs the whole bar to be the neighbour's.** The kind reads "the
  stored bar is the source's bar for a neighbouring date". When the stored prices are a
  neighbouring date's but the volume is the item day's own, the bar is not the
  neighbour's bar: the prices are wrong for the day, so the kind is `bad_price` (or
  `bad_range` by the rule above when only the high or low is), and the note names the
  neighbouring date.

The rules below were decided on Phase 1 cycle `2026-12-15-bars` (2026-12-16, #267).
Every batch that met each case read it the same way except for the last two rules, which
sent one unit to a fresh re-judge twice. They follow the brief's wording.

- **An OTC stretch between two exchange listings is in the listed life.** A Form 25 alone
  does not make a security gone when the same stock kept trading OTC and the issuer kept
  filing (2026-12-04), so a session between a delisting and a later relisting is in the
  listed life, and `missing_bar` applies when a trade is proven. A FINRA row under the
  ticker the registrant's shares carried *on that day* (same EDGAR CIK, tied to it by the
  issuer's own filings) proves it, as a former ticker's row does (2026-12-08).
- **A successor ticker after a suspension.** An OTC ticker the same registrant's shares
  took after an exchange suspended them (same CIK, named in the issuer's 6-K or 8-K) is a
  successor ticker under the 2026-12-08 rule, as after an EDGAR rename or a SPAC's
  completion.
- **A recorded halt makes a zero evidence.** An issuer's or venue's notice that trading
  was halted from a date, with no FINRA row that day, makes a source's zero (or missing
  row) that day evidence: a stored zero-volume bar there is `matches_source` (a halted
  day) and a null unit is `correct` / `no_trading`.
- **An ex-date from a record date under T+1.** From 2024-05-28 a regular-way cash
  dividend's ex-date is its record date, so an issuer's declaration of the amount and the
  record date states the ex-date, unless the venue sets it otherwise (a distribution of
  25% or more of the price goes ex after the payable date). Two dividends declared for
  one date are confirmed by one stored row carrying their sum.
- **No daily row at all: intraday bars alone do not confirm a high, low or volume.** The
  daily sources' high and low stand over an intraday series' extremes (2026-12-03). Where
  no daily source has a row for the date, an intraday series can show the open (the first
  traded print) and the close (the last print), but not the high, low or volume. If one
  of those can be checked against no daily source and is not shown wrong, the unit is
  `unverifiable`.
- **Aggregator and data sites are no source for a bar either.** The 2026-12-04 rule's
  reason (they republish vendor feeds, possibly the very feed that was stored) holds for
  prices and volumes as for a dividend, whichever data provider the page credits. They
  neither confirm nor contradict a stored bar.
- **Settled by the wording** (2026-12-15-bars): a volume within ~25% is measured against
  the source's value; a match with the only source that covers a traded day is
  `correct`; a bar identified as another instrument's after a conversion into another
  CIK is `wrong_history`, not `phantom_bar`.

The rules below were decided on Phase 2 cycle `2026-12-17-bars` (2026-12-18, #267).
Three of them (successor ticker, last trading day, a source that returned nothing) sent
nine units to a fresh re-judge, and the first sent the second verification's three SVM
units to a fresh re-verification. They follow the brief's wording.

- **An issuer's own filings include its exhibits.** A document the registrant filed on
  EDGAR as an exhibit (a management information circular, an annual information form,
  a press release attached to its 6-K or 8-K) is the issuer's own filing, for "tied to
  it by the issuer's own filings" and "named in the issuer's 6-K or 8-K" (both
  2026-12-15). A FINRA row under an OTC ticker such an exhibit names for the
  registrant's shares proves a trade that day. EDGAR's full-text search finds them.
- **A successor OTC ticker must be named by the issuer.** The tie needs an issuer
  record naming the ticker: a filing or exhibit, its own press release, its
  investor-relations page. A data site's company name, a series starting on the
  suspension day and a FINRA total equal to the stored volume fall short, together or
  alone: the OTC series is then no evidence for this security, and the unit is
  `unverifiable`.
- **A last trading day the issuer names ends the listed life.** When an issuer's or
  venue's record names the last day the shares trade (before a liquidation, a merger's
  closing, a voluntary delisting) and no source shows trading after it (no FINRA row;
  the sources' trading rows end there), the security is gone from the next session,
  even before its Form 25 takes effect: a stored bar after that day is `phantom_bar`,
  a null unit `correct` / `no_trading`. A source's flat zero-volume rows after it are
  placeholder quotes. The 2026-12-15 halt rule is for a halt within the listed life.
- **A null unit before the shares existed.** When an issuer record shows the security
  did not yet exist on the item's date (a prospectus saying the fund has not commenced
  operations, a later inception or listing date), the unit is `correct` /
  `no_trading`, as for a null unit after the shares ceased to exist (2026-12-08).
- **A date before listing, against a zero-volume source row.** A stored bar dated
  before the security listed (the venue's certification, the issuer's notice) is
  `phantom_bar`, even when a source has a zero-volume row that day: that row is a
  placeholder quote, and the 2026-12-01 `matches_source` rule does not apply to it.
- **A row with no volume that repeats the prior close.** A source row with volume "N/A"
  (or none) whose price is the previous day's close is a carried quote: it neither
  confirms nor contradicts the stored price and does not make the sources disagree.
  Judge on the other source, where its zero is evidence under the 2026-12-03 rule (no
  FINRA row on its zero days within the item's window).
- **A source that returned nothing has not been read.** An empty reply, or "no rows"
  for a date inside the source's window (Nasdaq's ~10 years), is a failed fetch, not
  the source's coverage: fetch it yourself before applying the single-source rules.
  Nasdaq answers a narrow window on an older date with no rows but serves its whole
  ~10-year history in one request (`fromdate` ten years back, `limit=9999`): query that
  and filter it to the item's window. If it still returns nothing, apply the
  single-source rules to the sources read, and say so in the note.
- **A volume off from the source's raw volume.** Compare the stored volume with the
  source's converted to raw (raw = adjusted × denominator ÷ numerator); the ~25%
  tolerance is measured against that. Wrong beyond tolerance in two sources is
  `bad_volume` (FINRA's total counts as one only for a security that traded OTC only,
  2026-12-03). `scale_error` applies to a volume only at exactly a power of ten or the
  issuer's split ratio for the date, shown by a source.
- **Settled by the wording** (2026-12-17-bars): with a neighbour's prices and a volume
  matching the item day's in either source within tolerance, the volume is the item
  day's own, so `bad_price` (2026-12-11); with no stored bar, a split missing on the
  item's date does not displace `missing_bar` when a trade is proven (name the split
  in the note); a filing's period range is not a source's price for the date, so a
  stored price outside it on another scale is `bad_price` with the factor named;
  applying a source's split list includes a spin-off it encodes as a split (name it);
  an intraday first print with volume is another source for the open when a daily row
  contradicts itself; a bar after a conversion into another CIK that matches the
  successor's series is `wrong_history` (2026-12-15).

## Verdicts

One JSON object per item, one per line, written to your output file:

```json
{"item": 17, "verdict": "error", "kind": "missing_bar", "source": "https://query1.finance.yahoo.com/v8/finance/chart/ABCD", "value": "2026-11-19: close 4.12, volume 5,300", "note": "No bar stored; Yahoo and Nasdaq both show a full session."}
{"item": 18, "verdict": "correct", "kind": "matches_source", "source": "https://api.nasdaq.com/api/quote/XYZ/historical", "value": "2026-11-25: close 22.7572, volume 264", "note": "Stored 22.76 / 300 matches both sources."}
{"item": 19, "verdict": "unverifiable", "note": "Delisted 2009; neither source carries the ticker, and the ticker now names another company."}
```

- `verdict`: `error`, `correct` or `unverifiable`.
- `kind` for an **error** (exactly one):
  - `bad_price`: the stored OHLC (usually the close) disagrees with the sources beyond tolerance, not explained by a split or scale;
  - `bad_range`: only the stored high or low (or both) disagrees with the sources beyond tolerance, while the stored open, close and volume match (see "A wrong high or low under a right close" above);
  - `scale_error`: off by a power of ten or a split ratio, i.e. on another scale;
  - `wrong_history`: the bar or series belongs to another instrument;
  - `date_shift`: the stored bar is the source's bar for a neighbouring date;
  - `phantom_bar`: a bar is stored for a date the security did not trade (no source row, or the security was not yet listed / already gone);
  - `missing_bar`: no bar stored (`bar: null`) but the sources show the security traded that day (volume > 0);
  - `stale_feed`: the stored series stops moving (same close, zero volume, or no bars) while the sources show normal trading;
  - `bad_volume`: price fine, volume wrong beyond the tolerance above in both sources;
  - `unreported_split`: the price jumps by a split ratio, the sources show a split, and `actions` has none;
  - `split_misdated`: a stored split on the wrong date;
  - `split_wrong`: a stored split with the wrong ratio, or a split that did not happen;
  - `dividend_wrong`: a stored dividend with a wrong amount or date, or one that did not happen.
- `kind` for **correct** (exactly one): `matches_source` (the bar matches), `no_trading`
  (`bar` is null and a source that covers the date shows no trade that day: no row, or
  a volume 0 that can resolve a small trade; see "Evidence of no trade"), or
  `real_move` (a move of 20% or more the sources confirm).
- `source` and `value` are **required** for `error` and `correct`: the URL you read
  (the pack has the URLs) and what you read there (date, close, volume, split...).
- `first` / `last` (optional, ISO dates): the span of the condition, if it spans days;
  the span must contain the item's date.
- `note`: one or two sentences of reasoning. Mention any adjustment you made.

Judge every item in your list. Be decisive where the sources agree; use `unverifiable`
only when you genuinely have no usable source. Do not leave an item out.
