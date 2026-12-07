# Reading economic indicators

How to read fafnir's economic indicators as they were known on a date: the reads
migration 0058 built (EI-4, #339), the Python library over them, and the NBER turn
dates that make the recession labels honest (#383). The registry and its file are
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
  T, an NBER turn announced before T. A value published on T is used from the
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
many rows, and the NBER announcements that dated a label. `flags` counts the rows
with `strict_gap`, `dated_by_rule` and `hindsight`. `sources` and `state` describe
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
from 2014. So an as-of read decides a label month from the turns **NBER had
announced before T** (`core.nber_turn_announcement`): `label_basis =
'announcement'` and `nber_turns` names the turn. A vintage current at T is used as
it stands (`label_basis = 'vintage'`). Where no announced turn answers, the value is
the stored one with `hindsight = true` (under `strict`, a gap); a latest read of a
label is always hindsight.

The dates come from [`indicators/nber_turns.toml`](indicators/nber_turns.toml), a
reviewed file whose every date was read from NBER's announcement pages and cites
one. It lists the twelve turns the committee has announced, from the January 1980
peak. **Open, for the owner:** the turns before 1980 have no announcement date,
because the committee did not yet announce turns. The file's header lists them
and the two options: (a) a stated "known from" date, or (b) always `hindsight`.
Until the owner decides, the reads behave as (b).

`fafnir indicators nber-sync` loads the file
([operations.md](operations.md#nber-turn-announcement-dates)).

## Refusals

A read is refused, with the reason, for: no stated time or two; an unknown code;
a `real_time` mode on a latest read; a grid range past T or a missing range; a
year-on-year change of a series with no units; the `label` panel (a label is never
a feature); a composite (EI-13); the revision history of a derived series.
