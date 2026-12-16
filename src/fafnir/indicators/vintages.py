"""How a source's rows become ``core.indicator_vintage`` rows (ADR 0032 §1–§2).

Pure functions: the loader (:mod:`fafnir.ingest.indicators`) reads the stored
rows and the release calendar, hands them here with the parsed document, and
writes what comes back. Nothing here touches the database, so every dating rule
is tested on its own.

Two planners, one per kind of source:

:func:`plan_alfred`
    FRED's ALFRED real-time periods (``dismal.fred.vintages``). A period starts
    where ALFRED says it did (``alfred``), except the back history in ALFRED's
    first vintage, which is dated by the series' lag rule where that is earlier
    (``lag_rule``).
:func:`plan_observed`
    A source with no vintages (BLS, BEA: ``dismal.bls.values``,
    ``dismal.bea.values``). A value is dated by the release calendar where a
    release since the last load could have published it (``calendar``), else by
    the day fafnir saw it (``observed``). History read on a series' first load
    is dated by the lag rule (``lag_rule``).

The rules both keep (ADR 0032 §1):

- **Change-only and append-only.** A row already stored with the same text is
  ``unchanged`` and nothing is written. A row whose key ``(obs_date,
  realtime_start)`` is stored with a different text is a :class:`Conflict`: the
  source rewrote history it already published. It is never written; the loader
  quarantines it (``indicator_rejected``).
- **A missing marker is a vintage.** FRED's ``.`` (and BLS's or BEA's markers)
  is a row with ``value`` ``None`` and its text kept.
- **Never early.** ``available_on`` is never after ``realtime_start``, and a
  value fafnir cannot date exactly is dated later, never earlier.
"""

from __future__ import annotations

import calendar as _calendar
import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Iterable, Optional, Sequence
from zoneinfo import ZoneInfo

from fafnir.sources.dismal import PeriodValue
from fafnir.sources.fred import Vintages

#: Release times are US Eastern (ADR 0032 §1, ``available_at``).
EASTERN = ZoneInfo("America/New_York")

#: The text each source sends for "no value", which is stored as a row with a NULL
#: value. FRED's "." is observed, not documented (dismal ADR 0022); BLS's "-" is
#: the marker dismal's values schema names; BEA's are its published notation
#: ((D) suppressed, (NA) not available, (NM) not meaningful, (L) less than the
#: unit shown, (S) suppressed for quality, (X) not applicable), UNVERIFIED on a
#: live response. Any other text that is not a number refuses the series.
MISSING_MARKERS: dict[str, frozenset[str]] = {
    "fred": frozenset({"."}),
    "bls": frozenset({"-"}),
    "bea": frozenset({"(D)", "(NA)", "(NM)", "(L)", "(S)", "(X)"}),
}

_DECIMAL = re.compile(r"^-?([0-9]+(\.[0-9]*)?|\.[0-9]+)$")
#: BEA writes thousands separators ("23,456.7").
_GROUPED = re.compile(r"^-?[0-9]{1,3}(,[0-9]{3})+(\.[0-9]+)?$")

VINTAGE_SOURCES = ("alfred", "observed", "calendar", "lag_rule")


class UnreadableValue(ValueError):
    """A value that is neither a number nor a missing marker its source uses."""


class FrequencyDrift(ValueError):
    """The source sent no period of the series' registered frequency."""


def parse_value(source: str, text: str) -> Optional[Decimal]:
    """The number ``text`` states, or None for the source's missing marker.
    Never a float, and never a zero for a missing value."""
    if text in MISSING_MARKERS.get(source, frozenset()):
        return None
    plain = text
    if source == "bea" and _GROUPED.match(text):
        plain = text.replace(",", "")
    if not _DECIMAL.match(plain):
        raise UnreadableValue(
            f"{text!r} is neither a number nor a missing marker {source} uses "
            f"({', '.join(sorted(MISSING_MARKERS.get(source, ())))})"
        )
    return Decimal(plain)


def period_end(obs_date: date, frequency: str) -> date:
    """The last day of the period ``obs_date`` names.

    FRED dates a monthly or quarterly period by its first day (ADR 0032), and a
    daily one by its day. **A weekly period is its own date**: FRED dates a week
    by the day it ends ("Weekly, Ending Saturday"; ICSA's first release comes
    five days after its date, ADR 0032's Context), so the week's last day is the
    date given. A monthly or quarterly date that is not a period's first day is
    refused: it would put the period's end in the wrong place.
    """
    if frequency in ("D", "W"):
        return obs_date
    if frequency == "M":
        if obs_date.day != 1:
            raise ValueError(f"{obs_date} is not the first day of a month")
        return obs_date.replace(
            day=_calendar.monthrange(obs_date.year, obs_date.month)[1]
        )
    if frequency == "Q":
        if obs_date.day != 1 or obs_date.month not in (1, 4, 7, 10):
            raise ValueError(f"{obs_date} is not the first day of a quarter")
        last = obs_date.month + 2
        return date(obs_date.year, last, _calendar.monthrange(obs_date.year, last)[1])
    raise ValueError(f"unknown frequency {frequency!r}")


def fred_frequency_code(text: str) -> Optional[str]:
    """FRED's frequency ("Monthly", "Weekly, Ending Saturday") as the registry's
    D, W, M or Q; None for any other (annual, semiannual, biweekly)."""
    head = text.strip().lower()
    for word, code in (
        ("daily", "D"),
        ("weekly", "W"),
        ("monthly", "M"),
        ("quarterly", "Q"),
    ):
        if head.startswith(word):
            return code
    return None


@dataclass(frozen=True)
class SeriesSpec:
    """What the planners need of a registered series."""

    code: str
    source: str
    frequency: str
    lag_rule_days: int
    release_time_et: Optional[time] = None


@dataclass(frozen=True)
class StoredVintage:
    obs_date: date
    realtime_start: date
    value_text: str
    vintage_id: Optional[int] = None


@dataclass(frozen=True)
class NewVintage:
    """A row to write."""

    obs_date: date
    period_end: date
    realtime_start: date
    value_text: str
    value: Optional[Decimal]
    vintage_source: str
    available_on: date
    available_at: Optional[datetime]
    #: The release-calendar date it matched, where one did.
    release_date: Optional[date] = None

    def key(self) -> tuple[date, date]:
        return (self.obs_date, self.realtime_start)


@dataclass(frozen=True)
class Conflict:
    """A value the source sent under a key fafnir already holds with another
    text: quarantined, never written."""

    obs_date: date
    realtime_start: date
    stored_text: str
    received_text: str
    stored_vintage_id: Optional[int] = None
    why: str = "the source sent another value under a stored key"


@dataclass
class Plan:
    new: list[NewVintage] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    unchanged: int = 0
    #: Rows of a frequency the series is not registered at (BLS's annual
    #: averages beside a monthly series), by frequency: not this series' periods.
    skipped: dict[str, int] = field(default_factory=dict)
    #: A full re-read of FRED that no longer lists rows fafnir holds.
    stored_not_in_source: int = 0

    def counts(self) -> dict[str, int]:
        out = {s: 0 for s in VINTAGE_SOURCES}
        for row in self.new:
            out[row.vintage_source] += 1
        out["withdrawn"] = sum(1 for row in self.new if row.value is None)
        return out


def _available_at(day: date, spec: SeriesSpec) -> Optional[datetime]:
    if spec.release_time_et is None:
        return None
    return datetime.combine(day, spec.release_time_et, tzinfo=EASTERN)


def _by_obs(stored: Iterable[StoredVintage]) -> dict[date, list[StoredVintage]]:
    out: dict[date, list[StoredVintage]] = defaultdict(list)
    for row in stored:
        out[row.obs_date].append(row)
    for rows in out.values():
        rows.sort(key=lambda r: r.realtime_start)
    return out


def _current(
    rows: list[StoredVintage], on: Optional[date] = None
) -> Optional[StoredVintage]:
    """The stored row current on ``on`` (the latest started on or before it), or
    the latest of all."""
    if not rows:
        return None
    if on is None:
        return rows[-1]
    starts = [r.realtime_start for r in rows]
    i = bisect_right(starts, on)
    return rows[i - 1] if i else None


# ---------------------------------------------------------------------------
# ALFRED
# ---------------------------------------------------------------------------
def plan_alfred(
    spec: SeriesSpec,
    vintages: Vintages,
    stored: Sequence[StoredVintage],
    release_dates: Iterable[date] = (),
) -> Plan:
    """Plan the rows a ``dismal.fred.vintages`` document adds (module docstring).

    ALFRED's first vintage date is the earliest ``realtime_start`` fafnir has for
    the series, held or in a whole-range document. A row starting on it, not
    already held, is back history republished in that first vintage: dated
    ``period_end + lag_rule_days`` where that is earlier (``lag_rule``), else on
    the date itself (``alfred``: the first vintage was its first release).

    A window that starts later than FRED's whole range (the nightly read from the
    series' watermark) reports a period begun earlier as starting on the window's
    first day (dismal ADR 0022 §4). Such a row is the same vintage as the one
    fafnir holds current on that day when the text is the same; when it is not,
    FRED has rewritten history fafnir already loaded, and it is a conflict.
    """
    plan = Plan()
    by_key = {(r.obs_date, r.realtime_start): r for r in stored}
    by_obs = _by_obs(stored)
    starts = [r.realtime_start for r in stored]
    if vintages.is_full:
        starts += [r.realtime_start for r in vintages.rows]
    elif not stored:
        raise ValueError(
            f"{spec.code}: a window from {vintages.request_start} cannot date a series "
            "fafnir holds nothing of; its first load reads every vintage"
        )
    first = min(starts) if starts else None
    calendar = set(release_dates)
    lag = timedelta(days=spec.lag_rule_days)
    window_start = vintages.request_start
    seen: set[tuple[date, date]] = set()
    for row in vintages.rows:
        key = (row.obs_date, row.realtime_start)
        seen.add(key)
        held = by_key.get(key)
        if held is not None:
            if held.value_text == row.value_text:
                plan.unchanged += 1
            else:
                plan.conflicts.append(
                    Conflict(
                        row.obs_date,
                        row.realtime_start,
                        held.value_text,
                        row.value_text,
                        held.vintage_id,
                    )
                )
            continue
        clipped = not vintages.is_full and row.realtime_start == window_start
        if clipped:
            current = _current(by_obs.get(row.obs_date, []), window_start)
            if current is not None:
                if current.value_text == row.value_text:
                    plan.unchanged += 1
                else:
                    plan.conflicts.append(
                        Conflict(
                            row.obs_date,
                            row.realtime_start,
                            current.value_text,
                            row.value_text,
                            current.vintage_id,
                            why=(
                                f"FRED's value current on {window_start} is not the one "
                                f"fafnir holds from {current.realtime_start}"
                            ),
                        )
                    )
                continue
        latest = _current(by_obs.get(row.obs_date, []))
        if latest is not None and latest.realtime_start > row.realtime_start:
            plan.conflicts.append(
                Conflict(
                    row.obs_date,
                    row.realtime_start,
                    latest.value_text,
                    row.value_text,
                    latest.vintage_id,
                    why=(
                        f"a period starting {row.realtime_start}, before the one fafnir "
                        f"holds from {latest.realtime_start}, was never in what FRED sent"
                    ),
                )
            )
            continue
        end = period_end(row.obs_date, spec.frequency)
        source, available = "alfred", row.realtime_start
        if row.realtime_start == first and end + lag < row.realtime_start:
            source, available = "lag_rule", end + lag
        plan.new.append(
            NewVintage(
                obs_date=row.obs_date,
                period_end=end,
                realtime_start=row.realtime_start,
                value_text=row.value_text,
                value=parse_value("fred", row.value_text),
                vintage_source=source,
                available_on=available,
                available_at=(
                    _available_at(available, spec) if source == "alfred" else None
                ),
                release_date=(
                    available if source == "alfred" and available in calendar else None
                ),
            )
        )
    if vintages.is_full:
        plan.stored_not_in_source = sum(1 for k in by_key if k not in seen)
    return plan


# ---------------------------------------------------------------------------
# BLS and BEA: no vintages
# ---------------------------------------------------------------------------
def plan_observed(
    spec: SeriesSpec,
    rows: Sequence[PeriodValue],
    stored: Sequence[StoredVintage],
    *,
    seen_on: date,
    release_dates: Iterable[date] = (),
) -> Plan:
    """Plan the rows an agency's current values add (module docstring).

    A value is new when fafnir holds nothing for its period, or holds another
    text as its latest. It is dated:

    - on the series' **first load** (fafnir holds none of it), by the lag rule
      where ``period_end + lag_rule_days`` is before ``seen_on`` (``lag_rule``:
      the value is today's revision of history, right in time and not in value);
    - otherwise by the **latest release date** of the series' release after the
      period's end, on or before ``seen_on`` and after the series' watermark
      (``calendar``): the release that could have published it since the last
      load. If two releases fell since then, the later is taken: late, never
      early;
    - otherwise by ``seen_on``, the day fafnir saw it (``observed``).

    A value dated on or before the latest row fafnir holds for its period would
    break the period's chain, and is a conflict.
    """
    plan = Plan()
    by_key = {(r.obs_date, r.realtime_start): r for r in stored}
    by_obs = _by_obs(stored)
    watermark = max((r.realtime_start for r in stored), default=None)
    first_load = not stored
    calendar = sorted(set(release_dates))
    lag = timedelta(days=spec.lag_rule_days)
    mine = [r for r in rows if r.frequency == spec.frequency]
    for other in rows:
        if other.frequency != spec.frequency:
            plan.skipped[other.frequency] = plan.skipped.get(other.frequency, 0) + 1
    if rows and not mine:
        raise FrequencyDrift(
            f"{spec.code}: the source sent {len(rows)} values and none is "
            f"{spec.frequency} (it sent {', '.join(sorted(plan.skipped))})"
        )
    for pv in mine:
        value = parse_value(spec.source, pv.value_text)
        latest = _current(by_obs.get(pv.obs_date, []))
        if latest is not None and latest.value_text == pv.value_text:
            plan.unchanged += 1
            continue
        end = period_end(pv.obs_date, spec.frequency)
        release = None
        if first_load and end + lag < seen_on:
            source, start, available = "lag_rule", seen_on, end + lag
        else:
            eligible = [
                d
                for d in calendar
                if end < d <= seen_on and (watermark is None or d > watermark)
            ]
            if eligible:
                source, start, available = "calendar", eligible[-1], eligible[-1]
                release = eligible[-1]
            else:
                source, start, available = "observed", seen_on, seen_on
        held = by_key.get((pv.obs_date, start))
        if held is not None or (latest is not None and latest.realtime_start >= start):
            against = held or latest
            plan.conflicts.append(
                Conflict(
                    pv.obs_date,
                    start,
                    against.value_text,
                    pv.value_text,
                    against.vintage_id,
                    why=(
                        f"a changed value dated {start}, not after the row fafnir holds "
                        f"from {against.realtime_start}"
                    ),
                )
            )
            continue
        plan.new.append(
            NewVintage(
                obs_date=pv.obs_date,
                period_end=end,
                realtime_start=start,
                value_text=pv.value_text,
                value=value,
                vintage_source=source,
                available_on=available,
                available_at=(
                    _available_at(available, spec) if source == "calendar" else None
                ),
                release_date=release,
            )
        )
    return plan
