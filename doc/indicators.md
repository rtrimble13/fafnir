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

The reads are served three ways (EI-6, #341 and #342): `duk macro` on the command
line, the HTTP API (the same reads, over a key) and the MCP tools `macro_*`. A
series under a `third_party` licence is served only to the owner's own keys and
server, and withheld, by name, from everyone else ([below](#licences-who-is-served-what)).

The composites `EI_LEADING`, `EI_COINCIDENT` and `EI_LAGGING` (EI-13, #347) are
read like any series ([below](#composites)). The regime model's filtered
probabilities (EI-14) are read with `duk macro regime`, over the API, and with MCP's
`macro_regime` ([below](#regime-probabilities)).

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
the date, with `realtime_end` as it was known then. `value_exact` is the stored
decimal as text, beside `value_text`, the source's own text.

Both take `withhold_third_party=False`. A direct connection is the host's own, so
it is served everything; the API sets the argument from the key and refuses it
from a request ([licences](#licences-who-is-served-what)).

Two more reads describe the registry rather than values, and so take no as-of:
`indicator_series(*, dsn, codes=None)` (each series' title, units, frequency,
source, panel and lifecycle state now, what it holds, and its licence, with every
classification and lifecycle record in `extras`) and `indicator_calendar(*, dsn,
start_date, end_date, codes=None)` (release dates in an explicit range, each with
its release and the series it publishes).

The value reads return `(table, lineage)`. The lineage block carries `as_of` (an ISO date or
`latest`), `read_basis`, `real_time`, and `inputs`: the ingestion runs, landed
dismal documents (contract, version, sha256) and dismal versions behind the
values, each derivation and its version, the Treasury series a spread read and how
many rows, and the NBER turns that dated a label, each with its `basis`
(`announced` or `stated`) and counted by basis in `nber_turn_counts`. `flags`
counts the rows with `strict_gap`, `dated_by_rule` and `hindsight`, and the label
rows an announced turn decided (`nber_announced`) apart from those a stated turn
decided (`nber_stated`). `sources` and `state` describe
the tables as they are now, which a later load changes; `inputs` depends only on
what the rows read. `third_party` says whether this reader was `served` or
`withheld` third-party series, and `withheld` names each series withheld, with
its licence and the `third_party_inputs` that made a derived one restricted.

## From the command line: `duk macro`

```bash
duk macro series                         # the registry: what each series is
duk macro series PAYEMS --json           # one series, with its classification evidence
duk macro panel leading --as-of 2024-03-15 --grid month_end --transform yoy \
    -s 2022-01-01 -e 2024-02-29          # a panel, as known then
duk macro obs PAYEMS --as-of 2024-03-15  # one series, as known then
duk macro vintages PAYEMS -s 2024-01-01 -e 2024-02-01 --latest   # its revisions
duk macro calendar -s 2024-01-01 -e 2024-03-31                    # release dates
duk macro regime --as-of 2024-03-15 --path run                     # the regime, as known then
```

The flags are the library's arguments: `--as-of DATE` or `--latest`,
`--real-time strict|dated`, `--grid`, `--transform`, `-s/-e`, `--codes`. Unlike the
library, **a bare call reads latest**, and says so: a line on stderr, and
`requested: "none (latest by default)"` in the lineage block. A script that means
latest passes `--latest`; one that means a date passes `--as-of` and checks the
block's `as_of` against it.

`--json` writes `{"lineage": ..., "rows": [...]}` with every value as decimal
text exactly as stored, never a binary float, so a consumer with a no-float rule
parses it once. `--csv` writes the rows to stdout and the lineage block to stderr
as `#` lines (with `-o FILE`, beside the file as `FILE.lineage.json`). A table
rounds to four places for display only, and heads itself with the block. `--wide`
gives one row per date and one column per series.

**Regressors for one series.** `--for-series DATES.csv --lag 1` writes, for each
date in the file's `date` column (or its first), the panel's values on the NYSE
session `lag` sessions **strictly before** it, as known on that session (the
session grid). So the row for a Monday is Friday's session, and Friday's session
uses what was available before Friday (ADR 0032 §3): the regressor at t is known
by the close of t−1 with a session to spare. Each row carries `session_date`, the
session it was read on.

```bash
duk macro panel coincident --as-of 2024-06-28 --for-series returns.csv --lag 1 --csv
```

**Live from the vendor.** `duk -S fred|bls|bea macro …` runs the owner's `dismal`
command (`[dismal].path` in `~/.dukrc`, or `FAFNIR_DISMAL_PATH`; `dismal` on PATH
otherwise) through the same clients the loader uses, and **stores nothing**: no
landing row, no ingestion run, no connection to the warehouse at all. It is not
fafnir's data: it has no availability dates, session rule or DQ. Every answer says
so, on stderr and in its block (`stored: false`, `fafnir_lineage: null`, `basis`).
FRED answers `series CODE`, `obs CODE` (the current value of every observation),
`vintages CODE` (ALFRED's real-time periods, as ALFRED dates them) and `calendar
--release ID`; BLS and BEA answer `obs CODE -s … -e …` (BEA's code is
`DATASET/TABLE/KEY` and takes `--frequency M|Q`). An as-of read, a panel, a grid or
a transform is the warehouse's, and is refused live. The reference is
[duk.md](duk.md#macro--economic-indicators).

## Licences: who is served what

A series' licence is `public`, `third_party` or `derived` (ADR 0034 §4). A derived
series is served as its most restrictive input: a spread of a `third_party`
series, or a composite with one among its members, is `third_party` too
(`mart.v_indicator_licence`, migration 0061, computes `served_as` once for every
reader).

| Reader | `third_party` series |
|---|---|
| a direct connection (`FAFNIR_DSN`, on the host) | served |
| the HTTP API, a key issued with `fafnir api key create NAME --third-party` | served |
| the HTTP API, any other key (every key issued before 0061) | withheld |
| MCP, a server started with `fafnir-mcp --third-party` | served |
| MCP, any other server | withheld |

A withheld series is dropped from the rows and **named** in the lineage block's
`withheld` (and on `duk`'s stderr), never silently missing; a read of nothing but
withheld series is refused, naming them. Neither an API request nor an MCP tool
can choose: the key or the server decides, so an agent cannot ask its way past it.

## Over the API and MCP

The five reads are in `SERVED_READS`, so `duk macro` with `FAFNIR_API_URL` and
`FAFNIR_API_KEY` reads exactly as it does over a DSN (the comparison is
`test/fafnir_api/test_api_integration.py`). A value read of more than 250,000 rows
is refused over the API, naming what to narrow; over a DSN there is no cap.

MCP's read profile has `macro_catalogue` (the registry), `macro_panel`,
`macro_series` (one series, or with `vintages=true` its revision history),
`macro_calendar` and `macro_regime` (the regime probabilities, [below](#regime-probabilities));
the ops profile adds `macro_registry_status`,
`macro_ingestion_runs` and `macro_dq`. An MCP read has no default time: it gives
`as_of` or `latest=true`, or is refused. See [agent.md](agent.md#economic-indicators).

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

## Composites

`EI_LEADING`, `EI_COINCIDENT` and `EI_LAGGING` are fafnir's Conference Board
**style** composites (ADR 0033 §5, method `cb_style_v1`; never the Conference
Board's indexes). They are stored series: `fafnir indicators composite update`
computes each as of every date on which a member gained a vintage, from what was
available before that date, and stores the months that changed as `derived`
vintages ([operations.md](operations.md#the-composites-fafnir-indicators-composite)).
So they are read like any series, as of a date or latest:

```bash
duk macro obs EI_LEADING --as-of 2020-04-15 --real-time dated
duk macro panel composites --as-of 2020-04-15 --real-time dated --wide --csv
duk macro vintages EI_LEADING -s 2019-01-01 -e 2020-12-31
```

```python
from duk.datasource.macro import panel_indicators
panel_indicators(dsn=DSN, panel="composites", as_of=date(2020, 4, 15), real_time="dated")
```

**How a month is computed** (as of T, from the vintages available before T):

1. Each member on a monthly basis: a monthly member's value; a weekly or daily
   member's mean over the observations dated in the month, once it holds one
   dated after the month (no partial month), and none if any is withdrawn. A
   derived member (`T10YFF`, `TOTALSL_PI`) is the value the mart derives as of T.
   A member with `composite_basis = "yoy"` is its change from a year earlier.
2. Its change: `200 (x_t − x_{t−1}) / (x_t + x_{t−1})` (`sym_pct`) or
   `x_t − x_{t−1}` (`diff`), **negated** for a member whose sign is −1.
3. Over the standard deviation of the member's own changes from its first up to
   and including month m (sample, n − 1), once it has 24; a member with fewer is
   absent that month.
4. The composite's change: the mean of the standardised changes present (equal
   weights, normalised to sum to one). With fewer than half the members present
   (rounded up: 5 of 9, 2 of 4, 3 of 6) the month is `NULL` and its count is
   stored; a month never computed (UMCSENT's quarters before 1978, say) is
   absent, not filled.
5. Cumulated from 100 in the month before the first computed change:
   `L_m = L_{m−1} (200 + c) / (200 − c)`. A `NULL` month ends the chain: later
   months are `NULL` (`after_gap`) until a later method says otherwise. Rebased so
   that 2016's twelve months average 100 once all twelve are computed; before
   that, the first month is 100. Values are stored to four decimals.

Because each change is standardised, a member's units do not reach the
composite: TOTALSL restated in millions (its 2025-02-07 vintage) moves no value.

**Real-time mode.** A composite is stored in the `dated` mode: a computation may
read back history a lag rule dated. A `strict` read as of T is a gap
(`strict_gap`) where the computation that serves T read such a row still dated
on T; a `dated` read serves the value with `dated_by_rule`.

**Lineage.** `vintage_ids` names the composite's row. What its computation read
is in `mart.v_indicator_composite_read` (per input: vintages read, observations,
the highest vintage id, the latest availability, and the dated winners) and
`mart.v_indicator_composite_computation` (its date, the high-water vintage id
and Treasury load time that, with `available_on` before the date, name the set
exactly). `mart.v_indicator_composite_value` gives each row's members present and
null reason.

## Regime probabilities

The business-cycle regime model (ADR 0036; fu's ADR 0012) is a two-state
Markov-switching model on the coincident composite, estimated by fu as known at
each as-of date T on the expanding window ending at T. fafnir stores, per run, the
**filtered probability** of contraction and expansion for the reference month, the
last month the composite had as of T. A filtered probability is not a forecast:
nothing here projects the fitted transition probabilities forward (EI-R15), and no
earlier month is re-filtered with parameters fitted later.

`mart.v_regime_realtime` is the real-time path: one row per model version, as-of
date and state, from the daily run (or the backfill run where there is none). It is
free of look-ahead by construction, because every row is what its own run knew.
The nightly regime step adds a daily run as of each date the composite gained a
vintage, the day after its `available_on`
([operations.md](operations.md#the-nightly-regime-step)).
`mart.v_regime_run` has each run's window, convergence record and parameters.

```bash
duk macro regime --latest                          # the real-time path to date
duk macro regime --as-of 2024-03-15 -s 2020-01-01  # the path as known on a date
duk macro regime --as-of 2024-03-15 --path run     # the last run known then
```

```python
from duk.datasource.macro import regime_probabilities

table, lineage = regime_probabilities(dsn=DSN, as_of="2024-03-15")
assert lineage["probability"] == "filtered probability; not a forecast"
```

As of T the read serves the runs with `as_of <= T`: a run as of D read only values
available before D, so it is known on D. A read says when (`as_of` or `latest`) and
which model (`model="name@version"`; with none, the one version loaded, and more
than one is refused). The API serves it as any read; MCP's `macro_regime` carries a
note that the numbers are not a forecast. The load and its checks are in
[operations.md](operations.md#the-regime-runs-fafnir-regime-load).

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
a feature); the revision history of a derived series (a composite's is served: it
is stored).

## Worked examples

The commands are real; the series are in the inventory. No value is quoted here:
run them on the host.

### An as-of read

What a model run on 15 March 2024 could have known of payrolls:

```bash
duk macro obs PAYEMS --as-of 2024-03-15 -s 2023-01-01 -e 2024-02-01 --json
```

Each row is the vintage of its month with the latest `available_on` before 15
March. February's first print came out on 8 March, a Friday, so it is in the
answer; a print on 15 March itself would not be, because a value is used from the
session after it is available. The block's `as_of` is `2024-03-15` and
`read_basis` is `as of`; a script checks both before using the rows.

### A vintage history

How January 2024's payrolls were revised, and when each figure was known:

```bash
duk macro vintages PAYEMS -s 2024-01-01 -e 2024-01-01 --latest --csv
```

One row per vintage: `realtime_start` and `realtime_end` (ALFRED's period),
`available_on` (fafnir's: the session after which it is usable), `value` and
`value_text`. `--as-of 2024-04-15` instead shows the vintages known then, with
`realtime_end` as it was known then. `duk -S fred macro vintages PAYEMS` reads
ALFRED's periods live, to compare with what the warehouse holds.

### Real-time against revised

```bash
duk macro panel coincident --as-of 2024-03-15 -s 2023-01-01 -e 2024-02-01 --wide --csv > asof.csv
duk macro panel coincident --latest           -s 2023-01-01 -e 2024-02-01 --wide --csv > latest.csv
```

The two files differ wherever a value was revised after 15 March 2024. The first is
what could have been traded on; the second is today's knowledge of the same months,
and a backtest that uses it has looked ahead. `--grid month_end` on the as-of read
gives the real-time diagonal instead: each month's row as known on that month's
last session.

### The real-time Sahm rule

The Sahm rule signals a recession when the three-month average of the unemployment
rate is half a point or more above its lowest three-month average of the previous
twelve months. Computed on the revised history it is hindsight; computed in real
time, each month uses only the unemployment rates known on that month's decision
date. One as-of read per decision date does that, in `Decimal` throughout:

```python
import datetime as dt
from decimal import Decimal

from duk.datasource import macro


def sahm_as_of(dsn, decision: dt.date) -> Decimal | None:
    """The Sahm indicator from the unemployment rates known before `decision`."""
    start = dt.date(decision.year - 2, decision.month, 1)
    table, lineage = macro.panel_indicators(
        dsn=dsn, as_of=decision, codes=["UNRATE"], start_date=start
    )
    assert lineage["as_of"] == decision.isoformat()  # what was asked
    rates = [
        Decimal(r["value_exact"])
        for r in table.to_pylist()
        if r["value_exact"] is not None
    ]  # strict: a gap is a row with no value, never an older figure
    if len(rates) < 15:
        return None  # too little known then to compute it
    three = [sum(rates[i - 2 : i + 1]) / 3 for i in range(2, len(rates))]
    return three[-1] - min(three[-13:-1])


# One decision a month: the first session after each employment report would be
# exact; the first of the month is close enough to show the idea.
signals = {
    d: sahm_as_of(dsn, d)
    for d in (dt.date(y, m, 1) for y in (2023, 2024) for m in range(1, 13))
}
```

The same loop with `latest=True` in place of `as_of` is the revised Sahm rule; the
months where the two disagree are those where revisions moved the signal. Reading
one vintage set per decision date, never the session grid, matters here: the rule
averages several months, and each must be the figure known on the decision date,
not each month's first print.
