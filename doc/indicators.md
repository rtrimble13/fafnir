# Reading economic indicators

How to read fafnir's economic indicators as they were known on a date: the reads
migration 0058 built (EI-4, #339), the Python library over them, and the NBER turn
dates that make the recession labels honest (#383; the turns before 1980,
migration 0060). The registry and its file are
in [the catalogue](indicators/catalogue.md); the decisions are
[ADR 0032](adr/0032-indicator-vintages-and-availability.md) (vintages and
availability) and [ADR 0033](adr/0033-indicator-panels-transforms-and-composites.md)
(panels, transforms, composites). Every object is described in
[the data dictionary](data_dictionary.md#economic-indicators-views-and-functions).

Not built yet: `duk macro`, the HTTP API and the MCP tools (EI-6, #341 and #342);
composites (EI-13, #347); the regime read (EI-14). Until EI-6 the reads are the
mart functions and `duk.datasource.macro`, in-process against a DSN; they are not
served, because a `third_party` series' licence is enforced at the API (ADR 0034).

## The one rule: say when

Every read is **as of a date T** or **latest**, and says which. A read with
neither, or both, is refused.

- **As of T** reads what fafnir could have known before T's session: a vintage
  whose `available_on` is before T, a Treasury rate whose `vintage_date` is before
  T, an NBER turn known before T (announced, or stated, for a turn before 1980). A
  value published on T is used from the
  next session (ADR 0032 §3). Nothing dated on or after T changes the answer:
  fafnir's leakage test (`test/fafnir/test_indicator_leakage.py`) changes and
  deletes all of it and requires every read as of T to be byte-identical.
- **Latest** reads the newest vintage of every observation: the revised history,
  labelled `latest (revised)`. It is today's knowledge and never a backtest's.

An as-of read also takes a **real-time mode** for back history whose first vintage
came later and was dated by the series' lag rule (`vintage_source = 'lag_rule'`):

- `strict` (the default) does not read such a row before its `realtime_start`.
  Where nothing else is known, the observation is a row with `strict_gap = true`
  and no value: a gap is shown, never filled with an older observation.
- `dated` reads it, flagged `dated_by_rule = true`.

## From Python

```python
from duk.datasource import macro

table, lineage = macro.panel_indicators(
    dsn=dsn, as_of="2024-03-15", panel="leading", grid="month_end",
    transform="yoy", start_date="2022-01-01", end_date="2024-02-29",
)
history, _ = macro.panel_indicator_vintages(dsn=dsn, codes=["PAYEMS"], as_of="2024-03-15")
```

`panel_indicators(*, dsn, as_of=None, latest=False, codes=None, panel=None,
real_time=None, grid="native", transform="level", start_date=None, end_date=None)`
reads the named `codes`, a panel's members as of the date (`leading`,
`coincident`, `lagging`, `none`), or both. A label (`USREC`, `USRECM`) is never a
panel member: it is read by naming it. `value` is a float for computing;
`value_exact`, `level_exact` and `base_exact` are the exact decimal text.

`panel_indicator_vintages(*, dsn, codes, as_of=None, latest=False, start_date=None,
end_date=None)` is the revision history of stored series: every vintage known as of
the date, with `realtime_end` as it was known then.

Both return `(table, lineage)`. The lineage block carries `as_of` (an ISO date or
`latest`), `read_basis`, `real_time`, and `inputs`: the ingestion runs, landed
dismal documents (contract, version, sha256) and dismal versions behind the
values, each derivation and its version, the Treasury series a spread read and how
many rows, and the NBER turns that dated a label, each with its `basis`
(`announced` or `stated`) and counted by basis in `nber_turn_counts`. `flags`
counts the rows with `strict_gap`, `dated_by_rule` and `hindsight`, and the label
rows an announced turn decided (`nber_announced`) apart from those a stated turn
decided (`nber_stated`). `sources` and `state` describe
the tables as they are now, which a later load changes; `inputs` depends only on
what the rows read.

## Grids and transforms

| Grid | One row per | Each row known as of |
|---|---|---|
| `native` | observation | T (one vintage set for the whole read) |
| `session` | NYSE session in the range | that session: the last observation known before it |
| `month_end` | calendar month-end in the range | the month's last session |

The session and month-end grids are the real-time diagonal: what a model run on
each date would have seen. They need a range, and an as-of read's range ends on or
before T. `age_days` is how stale each value was on its session.

Transforms are computed within one vintage set, never mixing a revised base with a
first release: `level`, `diff`, `pct` (percent), `log_diff`, and `yoy` (against the
same month or quarter a year earlier; 364 days for weekly; the nearest daily value
within a week). A series in percent takes its year-on-year change in points. A
row's `available_on` is the later of its value's and its base's.

## Derived spreads and ratios

A derived series (`T10Y3M`, `T10YFF`, `TOTALSL_PI`) is computed on
read from its legs as each was known on the same date, on the dates both observe;
it is available when its **later** leg is. Treasury legs come from fafnir's
Treasury curve through `mart.v_treasury_rate_vintage`, whose reads 0058 leaves
byte-identical. A zero divisor is refused, not returned as a number.

## Recession labels and NBER's dates

`USREC` and `USRECM` mark recession months by NBER's peaks and troughs, but NBER
dates a turn months after it happens, and ALFRED keeps these series' vintages only
from 2014. So an as-of read decides a label month from the turns **known before
T** (`core.nber_turn_announcement`, `announced_on < T`); `nber_turns` names the
turn. A vintage current at T is used as it stands (`label_basis = 'vintage'`).
Where no known turn answers, the value is the stored one with `hindsight = true`
(under `strict`, a gap); a latest read of a label is always hindsight.

A turn is known in one of two ways, its `basis`, and a label says which decided it:

| `basis` | Turns | Known from | `label_basis` |
|---|---|---|---|
| `announced` | the twelve the Business Cycle Dating Committee announced, from the January 1980 peak | the announcement's date | `announcement` |
| `stated` | the 57 of NBER's chronology before 1980, which the committee never announced | 1980-06-03, the committee's first announcement (the owner's decision of 2026-12-07) | `stated` |

So as of a date after 1980-06-03, a month before 1980 is decided by a stated turn
like any other; as of 1980-06-03 or earlier it is still `hindsight`. A strict read
keeps a `stated` value: it is known by the stated rule, and the lineage counts it
apart from announcements. Why that date, and the check that no turn before 1980 was
revised after it, are in
[ADR 0033's amendment](adr/0033-indicator-panels-transforms-and-composites.md#amendment-2026-12-07-the-turns-before-1980-are-known-from-1980-06-03-migration-0060).

The turns come from [`indicators/nber_turns.toml`](indicators/nber_turns.toml), a
reviewed file whose every date was read from NBER's pages and cites one: an
announced turn its announcement, a stated turn the chronology table. 69 turns in
all, which is NBER's chronology from the December 1854 trough.

`fafnir indicators nber-sync` loads the file
([operations.md](operations.md#nber-turn-announcement-dates)).

## Refusals

A read is refused, with the reason, for: no stated time or two; an unknown code;
a `real_time` mode on a latest read; a grid range past T or a missing range; a
year-on-year change of a series with no units; the `label` panel (a label is never
a feature); a composite (EI-13); the revision history of a derived series.
