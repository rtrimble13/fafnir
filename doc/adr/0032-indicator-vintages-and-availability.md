# ADR 0032: Indicator vintages are ALFRED's realtime periods, and a value is usable from the session after it was available

- Status: Accepted (2026-12-06, at the owner's Gate B approval of the planning set for
  Operation Fafnir: Economic Indicators; rtrimble13/fafnir#330)
- Date: 2026-12-06
- Implemented by: milestones EI-2 (tables), EI-3 (loader) and EI-4 (reads) of the
  [indicators roadmap](../plans/indicators-roadmap.md) (not started)
- Related:
  - [ADR 0027](0027-treasury-rates-from-fred.md) §3: `fn_risk_free`'s rule that a value
    is used from the session after it is published. This ADR adopts that rule.
  - [ADR 0018](0018-bitemporal-fundamentals.md): bitemporal fundamentals, the knowledge
    date.
  - [ADR 0025](0025-bulk-point-in-time-panel-reads.md): bulk reads and their lineage
    block.
  - [ADR 0031](0031-indicator-registry-lifecycle-and-classification.md): the registry.
- R-IDs: EI-R2, EI-R3, EI-R4
- Gate A: Q3, Q5, Q8 ([decision brief](../plans/indicators-decision-brief.md#gate-a-decisions))

## Context

An indicator is revised after it is first published, sometimes for years. A model
tested on the revised values has seen the future (EI-R3). Every vintage must be kept
and never overwritten (EI-R2).

Measured in Phase 0 ([current-state survey](../plans/indicators-current-state.md#measurements)):

- **FRED dates a period by its first day.** PAYEMS for November is dated 2026-11-01. Its
  first publication came a median of 35 days after that date. For GDPC1 the median is
  120 days after the quarter's first day, and for ICSA it is 5 days after the week's
  date. ADR 0027's estimated vintage, "the next weekday after `obs_date`", would put
  November's payrolls on 2 November.
- **ALFRED's realtime periods are a change-only record.** Rows per observation: PAYEMS
  13.0, GDPC1 13.1, ICSA 2.5, T10Y3M 1.0. Full snapshots are 40 to 2,700 times larger;
  one daily spread would need 30.6 million rows.
- **ALFRED's coverage starts late for many core series** (ICSA 2009, CMRMTSPL 2013, the
  spreads 2014). Its first vintage carries the whole back history as revised by then.
- **ALFRED dates a daily spread on its own day.** T10Y3M's realtime start equals the
  observation date. A same-day read would therefore use a close that had not happened
  when the session's decisions were made. The next-session rule is required, not just
  cautious.

## Decision

### 1. A vintage is a realtime period, stored append-only

`core.indicator_vintage` has one row per `(indicator_id, obs_date, realtime_start)`:

| Column | Meaning |
|---|---|
| `obs_date` | the period as the source dates it (FRED's first day of the period) |
| `period_end` | the period's last day, from the frequency. Availability is checked against it |
| `realtime_start` | the date the source says this value became current. For ALFRED, its `realtime_start` |
| `value_text` | the source's value as text, exactly as sent. FRED's `.` is kept |
| `value` | `NUMERIC`, parsed from `value_text`; `NULL` where the source sent a missing marker. Never a float, and never a zero standing in for a missing value |
| `vintage_source` | `alfred`, `observed`, `calendar`, `lag_rule`, `derived` (and `rtdsm`, if EI-L2 is adopted) |
| `available_on` | the date fafnir treats the value as known (§3) |
| `available_at` | `available_on` plus the release time in ET, where the release time is known; otherwise `NULL` |
| `release_date_id` | the release-calendar row it belongs to, where one matches |
| `landing_id`, `ingestion_run_id` | the response it came from and the run that loaded it (EI-R4) |

- **No `realtime_end` is stored.** A period ends where the next one for the same
  observation begins, so the reads derive it. Storing it would mean updating the
  previous row whenever a revision arrives, and the table is append-only.
- **Append-only by trigger.** `UPDATE` and `DELETE` are rejected. The only exception is
  the operator's purge function (ADR 0031 §3).
- **Idempotent.** A re-pull that returns a stored row inserts nothing. A row that
  differs from a stored one under the same key is not written. It is quarantined as
  `indicator_rejected`, because the source has rewritten history it already published,
  and a person decides what happens next.
- **A missing marker is a vintage.** When the source changes a value to `.` (withdrawn),
  that is a row with `value` `NULL`, and as-of reads return the gap.

The landing table (`landing.economic_payload`: one row per dismal response, with the
JSONB payload, its SHA-256, the dismal version and its contract version) and the
release-calendar tables (`core.indicator_release`, `core.indicator_release_date`) are in
the same migration. A release date may carry a `kind` (`regular`, `annual`,
`benchmark`) from a reviewed file. It is `NULL` where nobody has said, and FRED does not
supply it (DOCUMENTED in dismal's release calls; UNVERIFIED on the live API).

### 2. Where each vintage date comes from

| `vintage_source` | When | `realtime_start` | `available_on` |
|---|---|---|---|
| `alfred` | FRED serves the realtime period | ALFRED's | ALFRED's realtime start |
| `observed` | a source with no vintages (BLS or BEA direct), loaded nightly | the date fafnir first saw the value | the same, or the release date if the calendar has an earlier one for that period |
| `calendar` | a value matched to a release date earlier than its observation | the release date | the release date |
| `lag_rule` | the back history in ALFRED's first vintage, and BLS- or BEA-only history loaded in a backfill | ALFRED's first vintage date (or the load date) | `period_end` plus the series' lag rule, if that is earlier than `realtime_start` |
| `derived` | composites and other stored derived series ([ADR 0033](0033-indicator-panels-transforms-and-composites.md)) | the as-of date it was computed for | the latest `available_on` among its inputs |

**The lag rule** is a number of days after `period_end`. It is set per series in the
inventory as the series' longest first-release lag measured over ALFRED's coverage, plus
seven days, rounded up to a week. That makes it conservative: it never dates a value
earlier than the slowest release on record. A series without a lag rule cannot be
active (ADR 0031). Every row the rule dates is flagged `lag_rule`.

A `lag_rule` row is right in **time** but wrong in **value**, and only for a while.
Read as of a date after its `available_on` and on or before its `realtime_start`, it
shows the revised value from ALFRED's first vintage, dated as if it were the first
release. That is look-ahead in value. Read as of a date after `realtime_start` (the
next-session rule, §3), it is exactly what was published by then, a genuine vintage
like any `alfred` row. Strict reads therefore
exclude a `lag_rule` row only in the first window (§4), not for good. Excluding it for
good would also drop back history that is genuinely known today. The Philadelphia Fed's Real-Time
Data Set (EI-L2, later) would replace them with first releases for the variables it
covers.

### 3. The trading rule: from the next session

A value with `available_on` d is used for NYSE sessions after d, never on d. That is
`fn_risk_free`'s rule (`vintage_date < trade_date`). It covers releases at 08:30 ET
before the open and releases during the session alike, and it is the only rule that is
right for ALFRED's same-day spreads.

A same-session option is a later item. It would be an explicit parameter
(`same_session_before=09:30`) that uses `available_at` where the release time is known,
and it is never a default.

### 4. Reads: as of a date, or latest, never by default

- **As of T.** For each observation, the vintage with the latest `available_on` before T
  (by the session rule, for the session grid). That is the value a person could have
  used on T.
- **Latest.** For each observation, the latest vintage. It is labelled "latest
  (revised)" everywhere it appears.
- **Library and bulk reads require one of the two**: `as_of=` or `latest=True`, with no
  default, because they feed models. The CLI defaults to latest and says so on stderr
  and in the lineage block ([ADR 0033](0033-indicator-panels-transforms-and-composites.md)).
- **`real_time=strict`**, the default for as-of reads, excludes a `lag_rule` row when
  the as-of date is on or before its `realtime_start`, and reports the gap. As of a
  date **after** its `realtime_start`, the row is ordinary and read like any vintage:
  the first vintage that published it is usable from the next session (§3), as every
  vintage is. `real_time=dated` includes the row in that window too. Every value then
  carries a per-read flag, `dated_by_rule`, which is true when the value is served as
  of a date on or before its `realtime_start`. A read never mixes such values in
  silently.
- **Every read returns `vintage_source` and `available_on`** for each value, and its
  lineage block names the landing payloads and ingestion runs behind it (EI-R4).

### 5. The leakage test

A test changes every vintage dated after T and requires every as-of-T read to be byte
identical before and after. It covers the panel reads, the transforms, the composites
and the regime read. It is fafnir's counterpart to fu's leakage test, and a new read
path is added to it in the same commit (EI-R3).

## Consequences

- Before 2009 to 2014, the real-time history of many core series rests on lag rules.
  With `real_time=strict` it is a gap. The owner sees this in the catalogue's coverage
  column before relying on a long real-time backtest.
- Change-only storage keeps the vintage table to about 0.3 million rows for the core
  inventory ([sizing report](../plans/indicators-sizing.md)).
- Availability is a date, so an as-of read is reproducible. A load at the end of the
  night records `observed` dates no earlier than the day the value was published, so
  the error is always late, never early.
- `realtime_end` is computed on read, so a read of a long history includes a window
  function. Every read is per series and is indexed on the key.

## Alternatives considered

- **Snapshots of every vintage.** Simple to read, and 40 to 2,700 times larger. Rejected
  on the measurement.
- **ADR 0027's estimated vintage (next weekday after `obs_date`).** Right for H.15
  only. For a monthly series it is about five weeks early, which is look-ahead.
- **Truncate the real-time history at ALFRED's first vintage.** Honest, but it loses the
  timing of fifty years of releases that the lag rule dates conservatively. The flag
  and the strict default give the same honesty and keep the history for those who want
  it.
- **Store `realtime_end`.** Convenient to read, but it forces an update of the previous
  row on every revision and breaks the append-only rule.
- **Same-session use by default.** Wrong for every series ALFRED dates on its own day,
  and so a look-ahead by construction.

## Amendment 2026-12-07: what EI-4 built (migration 0058)

The reads are `mart.fn_indicator_as_of`, `fn_indicator_vintages`,
`fn_indicator_transform` and `fn_indicator_panel_members`
([data dictionary](../data_dictionary.md#economic-indicators-views-and-functions)).
Where §3–§4 left a choice, the reads make it as follows; each is the owner's to
revisit.

- **The `lag_rule` boundary.** §4 said a `lag_rule` row is read like any vintage
  "from its `realtime_start` on". The reads apply the next-session rule (§3) to it
  as to every vintage: the row is ordinary as of a date **after** its
  `realtime_start`. As of `realtime_start` itself, `strict` still excludes it and
  `dated` still flags it, because the first vintage that published it is not yet
  usable on that session. This is one session stricter than §4's first wording,
  never looser.

  *Accepted by the owner on 2026-12-07.* §2 and §4 now say a `lag_rule` row is
  ordinary as of a date after its `realtime_start`, so the text and the reads
  agree.
- **A gap is a row.** Under `strict`, an observation whose only known vintage is
  excluded is returned with `strict_gap = true` and a NULL value. An older
  observation is never put in its place, and a withdrawn value (`.`) is a NULL,
  never the vintage before it.
- **The boundaries.** As of T: `available_on < T` for a vintage,
  `vintage_date < T` for a Treasury leg (`mart.fn_risk_free`'s rule), `announced_on
  < T` for an NBER turn, and `effective_from <= T` for a lifecycle or
  classification record (a record dated T is in force on T: ADR 0031 §3–§4).
- **A derived value's `available_at` is NULL**: a spread has no release time of its
  own.
- **The leakage test** (§5) is `test/fafnir/test_indicator_leakage.py`. It builds
  the past alone and the past with two different futures (revisions, new
  observations, withdrawals, `lag_rule` back history, Treasury revisions and new
  rates, NBER turns, each landing on T as well as after it), and compares every
  read as of T byte for byte: both real-time modes, all three grids and five
  transforms, the derived spreads and a ratio, the labels, the revision history,
  the panel members, and duk's table and lineage `inputs`. Composites and the
  regime read join it when they are built.

## Amendment 2026-12-11: history added later is not a release (3.36.0)

§2 measures the lag rule "over ALFRED's coverage". Run on the core tier on
2026-12-11, `measure-lags` proposed rules of decades: PAYEMS 8,323 days, GDPC1 16,716,
NFCI 17,052, BUSLOANS 20,055, USREC 57,295. FRED had extended these series' history
backwards after ALFRED's first vintage (PAYEMS to 1939 in 1961, GDPC1 to 1947 in
1992, NFCI to 1971 in 2017). The first vintage of those old observations dates the
extension, not a release.

A first-release lag is now measured only for an observation that extended the series
at its newest end. An observation first valued after a newer one was is history
added later, and is left out and counted. Several observations first valued in the
same vintage are all releases, as when a release catches up after a delay. With
this, the same documents give PAYEMS 63 days, GDPC1 91, NFCI 28 and BUSLOANS 28.

The fall 2025 shutdown's delayed releases remain the longest lag of most monthly
series, as §2 intends: the rule is the slowest release on record. USREC and USRECM
keep about 870 and 930 days. FRED extended them in 2017 for the first time since
2014, so that gap is at the series' newest end and counts as a release. The two
labels' rules are the owner's call when they are added; they are not in the pilot.

