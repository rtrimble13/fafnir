"""Lag rules and hard bounds, proposed from ALFRED's vintages (ADR 0032 §2;
``fafnir indicators measure-lags``, milestone EI-3).

An active series needs a lag rule and hard bounds (ADR 0031), and neither may be
defaulted. This module measures them from a series' whole vintage history (a
``dismal.fred.vintages`` document read with ``--vintages all``) and proposes the
inventory lines a person then reviews in a pull request. It writes nothing:
not the inventory, not the registry, not the database. It never invents a
value: a series whose history gives nothing to measure gets no proposal, and
says why.

**First-release lag.** For each observation, the first vintage in which it has
a value (not FRED's ``.``), less its period's end, in days. Two kinds of
observation are left out, because their first vintage says when history was
filled in, not when the value was released:

- those whose first value is in ALFRED's **first vintage**, which republished
  the back history;
- **history added later**: an observation whose first value came after a later
  observation's did. A release extends the series at its newest end; a value
  that appears behind that end was added to the history (FRED extending PAYEMS
  back to 1939 in 1961, NFCI back to 1971 in 2017, the recession indicator back
  to 1854). Several observations first valued in the same vintage (a release
  that catches up after a delay) are all releases.

Before 3.36.0 only the first kind was left out, and the added history made lag
rules of decades (PAYEMS 8,323 days, USREC 57,295) while hiding itself from the
review mark, since it raised the 90th percentile too. The count left out as
history is reported beside the count measured.

**The lag rule** (ADR 0032 §2): the longest first-release lag, plus seven days,
rounded up to a whole week; never less than seven days (the registry requires a
positive multiple of 7). The proposal also reports the median and the 90th
percentile, and the five longest lags with their observation and vintage. When
the longest lag is more than twice the 90th percentile, it is marked for review:
a delayed release (a government shutdown) or an observation added years later
by a redefinition can make it, and only a person can say which. The proposal is
still the rule's: nothing is trimmed silently.

**Bounds** (fafnir's rule; ADR 0035 §4 asks for hard bounds set from the
history and does not say how): every value in every vintage, minimum to
maximum, widened by half that range on each side, then rounded outward to the
power of ten just below the half-range. A series whose every value is zero or
more keeps zero as its floor rather than going negative. A series whose values
never change gets no proposal: the range gives no scale.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Optional, Sequence

from fafnir.indicators import vintages as vt
from fafnir.sources.fred import ReleaseRow, SeriesInfo, Vintages, current_release

#: How many of the longest lags are listed.
TOP = 5
#: The longest lag is marked for review beyond this multiple of the 90th percentile.
REVIEW_RATIO = 2


@dataclass(frozen=True)
class FirstRelease:
    obs_date: date
    period_end: date
    first_vintage: date
    lag_days: int

    def as_dict(self) -> dict:
        return {
            "obs_date": self.obs_date.isoformat(),
            "period_end": self.period_end.isoformat(),
            "first_vintage": self.first_vintage.isoformat(),
            "lag_days": self.lag_days,
        }


@dataclass
class Measurement:
    code: str
    frequency: str
    alfred_from: Optional[date] = None
    vintage_dates: int = 0
    rows: int = 0
    measured: int = 0
    history_added: int = 0
    max_lag: Optional[int] = None
    median_lag: Optional[float] = None
    p90_lag: Optional[int] = None
    longest: list[FirstRelease] = field(default_factory=list)
    lag_rule_days: Optional[int] = None
    bounds: Optional[tuple[Decimal, Decimal]] = None
    value_range: Optional[tuple[Decimal, Decimal]] = None
    units: Optional[str] = None
    seasonal_adjustment: Optional[str] = None
    release_id: Optional[int] = None
    release_name: Optional[str] = None
    review: list[str] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "frequency": self.frequency,
            "alfred_from": self.alfred_from.isoformat() if self.alfred_from else None,
            "vintage_dates": self.vintage_dates,
            "rows": self.rows,
            "first_releases_measured": self.measured,
            "history_added_left_out": self.history_added,
            "max_lag_days": self.max_lag,
            "median_lag_days": self.median_lag,
            "p90_lag_days": self.p90_lag,
            "longest": [f.as_dict() for f in self.longest],
            "proposed": {
                "lag_rule_days": self.lag_rule_days,
                "bounds": (
                    None if self.bounds is None else [str(b) for b in self.bounds]
                ),
                "units": self.units,
                "seasonal_adjustment": self.seasonal_adjustment,
                "release_id": self.release_id,
            },
            "value_range": (
                None if self.value_range is None else [str(v) for v in self.value_range]
            ),
            "release_name": self.release_name,
            "review": list(self.review),
            "refusals": list(self.refusals),
        }


def first_releases(
    vintages: Vintages, frequency: str
) -> tuple[Optional[date], list[FirstRelease]]:
    """ALFRED's first vintage date, and each observation's first release after it
    (history added later left out: see the module's doc)."""
    alfred_from, out, _ = _first_releases(vintages, frequency)
    return alfred_from, out


def _first_releases(
    vintages: Vintages, frequency: str
) -> tuple[Optional[date], list[FirstRelease], int]:
    """As :func:`first_releases`, with the count of observations left out as
    history added after ALFRED's first vintage."""
    if not vintages.rows:
        return None, [], 0
    alfred_from = min(r.realtime_start for r in vintages.rows)
    first: dict[date, date] = {}
    for row in vintages.rows:
        if row.value_text in vt.MISSING_MARKERS["fred"]:
            continue
        seen = first.get(row.obs_date)
        if seen is None or row.realtime_start < seen:
            first[row.obs_date] = row.realtime_start
    out: list[FirstRelease] = []
    added = 0
    # newest observation first: the earliest first vintage of every later one
    later_first: Optional[date] = None
    for obs, start in sorted(first.items(), reverse=True):
        behind = later_first is not None and later_first < start
        later_first = start if later_first is None else min(later_first, start)
        if start == alfred_from:
            continue
        if behind:
            added += 1
            continue
        end = vt.period_end(obs, frequency)
        out.append(FirstRelease(obs, end, start, (start - end).days))
    out.reverse()
    return alfred_from, out, added


def lag_rule(max_lag: int) -> int:
    """ADR 0032 §2: the longest lag plus seven days, rounded up to a week; at
    least a week."""
    days = max_lag + 7
    weeks = -(-days // 7)
    return max(7, weeks * 7)


def propose_bounds(values: Sequence[Decimal]) -> Optional[tuple[Decimal, Decimal]]:
    """The module's bounds rule; None when the values have no range."""
    if not values:
        return None
    lo, hi = min(values), max(values)
    if lo == hi:
        return None
    half = (hi - lo) / 2
    step = Decimal(1).scaleb(half.adjusted())
    low, high = lo - half, hi + half
    if lo >= 0 and low < 0:
        low = Decimal(0)
    low = (low / step).to_integral_value(rounding=ROUND_FLOOR) * step
    high = (high / step).to_integral_value(rounding=ROUND_CEILING) * step
    return _plain(low), _plain(high)


def _plain(value: Decimal) -> Decimal:
    """``value`` written without an exponent (100, not 1.0E+2), and 0 unsigned."""
    if value == 0:
        return Decimal(0)
    return Decimal(format(value, "f"))


def _percentile(sorted_values: list[int], q: float) -> int:
    """Nearest rank."""
    rank = max(1, -(-int(q * 100) * len(sorted_values) // 100))
    return sorted_values[rank - 1]


def measure(
    code: str,
    frequency: str,
    vintages: Vintages,
    *,
    info: Optional[SeriesInfo] = None,
    releases: Optional[list[ReleaseRow]] = None,
) -> Measurement:
    """Measure one series' document (and, where given, FRED's description of
    it and its releases) into a :class:`Measurement`."""
    m = Measurement(code=code, frequency=frequency)
    m.rows = len(vintages.rows)
    m.vintage_dates = len(vintages.vintage_dates)
    if not vintages.is_full:
        m.refusals.append(
            f"the document's window starts {vintages.request_start}: a lag is measured "
            "only over every vintage (dismal fred data --vintages all)"
        )
        return m
    m.alfred_from, lags, m.history_added = _first_releases(vintages, frequency)
    m.measured = len(lags)
    if lags:
        ordered = sorted(f.lag_days for f in lags)
        m.max_lag = ordered[-1]
        mid = len(ordered) // 2
        m.median_lag = (
            float(ordered[mid])
            if len(ordered) % 2
            else (ordered[mid - 1] + ordered[mid]) / 2
        )
        m.p90_lag = _percentile(ordered, 0.9)
        m.longest = sorted(lags, key=lambda f: (-f.lag_days, f.obs_date))[:TOP]
        m.lag_rule_days = lag_rule(m.max_lag)
        if m.p90_lag > 0 and m.max_lag > REVIEW_RATIO * m.p90_lag:
            m.review.append(
                f"the longest lag ({m.max_lag} days, {m.longest[0].obs_date}) is more "
                f"than {REVIEW_RATIO} times the 90th percentile ({m.p90_lag} days): a "
                "delayed release or a late addition to the history? The rule is "
                "proposed as measured"
            )
    else:
        m.refusals.append(
            "no observation had its first value after ALFRED's first vintage, other "
            "than history added later: no lag to measure"
        )
    values = []
    for row in vintages.rows:
        value = vt.parse_value("fred", row.value_text)
        if value is not None:
            values.append(value)
    if values:
        m.value_range = (min(values), max(values))
    m.bounds = propose_bounds(values)
    if m.bounds is None:
        m.refusals.append(
            "no bounds: the values never change, or there are none, so the history "
            "gives no scale"
        )
    if info is not None:
        stated = vt.fred_frequency_code(info.frequency)
        if stated != frequency:
            m.refusals.append(
                f"FRED gives the frequency as {info.frequency!r}; the inventory says "
                f"{frequency}"
            )
        m.units = info.units.strip() or None
        m.seasonal_adjustment = info.seasonal_adjustment.strip() or None
    if releases is not None:
        now = current_release(releases)
        if now is None:
            m.refusals.append(
                f"FRED lists {len(releases)} releases and not exactly one current: "
                "choose release_id by hand"
            )
        else:
            m.release_id, m.release_name = now.release_id, now.name
    return m


def _toml(value: object) -> str:
    if isinstance(value, str):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return str(value)


def inventory_edit(m: Measurement) -> str:
    """The lines to add to the series' ``[[series]]`` entry, each with its
    evidence as a comment. Only what was measured or stated by FRED appears."""
    lines = [f"# {m.code}: measure-lags proposal (review before merging)"]
    if m.lag_rule_days is not None:
        top = m.longest[0]
        lines.append(
            f"lag_rule_days = {m.lag_rule_days}  # longest first-release lag "
            f"{m.max_lag} d ({top.obs_date}, first valued {top.first_vintage}) + 7, "
            f"rounded up to a week; n = {m.measured} since ALFRED's first vintage "
            f"{m.alfred_from}; median {m.median_lag:g} d, p90 {m.p90_lag} d"
            + (
                f"; {m.history_added} added to the history later, left out"
                if m.history_added
                else ""
            )
        )
    if m.bounds is not None and m.value_range is not None:
        lines.append(
            f'bounds = ["{m.bounds[0]}", "{m.bounds[1]}"]  # every vintage\'s values '
            f"{m.value_range[0]} .. {m.value_range[1]}, widened by half the range"
        )
    if m.release_id is not None:
        lines.append(f"release_id = {m.release_id}  # {m.release_name} (FRED)")
    if m.units is not None:
        lines.append(f"units = {_toml(m.units)}  # as FRED states them")
    if m.seasonal_adjustment is not None:
        lines.append(
            f"seasonal_adjustment = {_toml(m.seasonal_adjustment)}  # as FRED states it"
        )
    for note in m.review:
        lines.append(f"# REVIEW: {note}")
    for refusal in m.refusals:
        lines.append(f"# NOT PROPOSED: {refusal}")
    return "\n".join(lines)
