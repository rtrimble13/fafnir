"""
FRED, read through the ``dismal`` command (ADR 0027, ADR 0034).

fafnir keeps no FRED client of its own: the owner's ``dismal`` tool
(rtrimble13/dismal, v0.2.1 pinned: :data:`fafnir.sources.dismal.DISMAL_RELEASE`)
already speaks to FRED, and this module runs it as a subprocess and reads its
JSON, the way ``portable`` runs ``duk``. The Treasury rate loader (ADR 0027) uses
one command::

    dismal fred data <CODE> --format json --raw [--start D] [--end D] [--meta]

``--raw`` is the API-shaped document, in which a value is the text FRED sent
(``"5.24"``, or ``"."`` for a day with no value), so a rate reaches the warehouse
as the decimal it was published as and never through a float.

What this cannot tell you: the day a value was first published. FRED's
observations endpoint answers with the values as they stand today; ``dismal``'s
``--as-of`` asks for the values as known on one date, not for every vintage. The
loader therefore dates a backfilled value by rule and a nightly one by the day it
saw it (``fafnir.ingest.rates``).

The FRED API key is ``dismal``'s business: it reads ``FRED_API_KEY`` from the
environment, and this module never sees it. Nothing here imports the warehouse
(ADR 0017).

THE INDICATOR MODES (dismal ADR 0022; milestone EI-3). The indicator loader
(``fafnir.ingest.indicators``) reads ALFRED's real-time periods instead, through
three contract documents, each refused unless its contract and version are ones
fafnir reads (:mod:`fafnir.sources.dismal`)::

    dismal fred data <CODE> --vintages all --format json          dismal.fred.vintages v1
    dismal fred data <CODE> --realtime-start D --format json      (the same, from D)
    dismal fred series release <CODE> --format json               dismal.fred.series_release v1
    dismal fred releases calendar <ID> --start D --end D --format json
                                                                  dismal.fred.release_calendar v1

Every value stays the text FRED sent: ``"."`` (FRED's missing marker) is kept as
``"."``, and nothing here turns a value into a number. Which of those values is
a number, and when each became known, is the loader's business. The metadata
check (units, frequency, seasonal adjustment) reads the ``--raw --meta`` shape
above through :meth:`FredClient.series_info`, because the vintages contract
carries none (dismal ADR 0022 §1: "the series metadata is ``series info``'s").
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from fafnir.logging_config import get_logger
from fafnir.sources import dismal
from fafnir.sources.base import SourceError
from fafnir.sources.dismal import (  # noqa: F401  (re-exported: the rates loader's names)
    EXIT_API,
    EXIT_CONFIG,
    EXIT_NETWORK,
    EXIT_QUOTA,
    EXIT_USAGE,
    ContractRefused,
    DismalCommand,
    Document,
    Runner,
    require,
)

logger = get_logger("sources.fred")

#: What FRED writes for a day with no value (a holiday inside a daily series).
MISSING = (".", "")

#: ``--vintages all`` is this real-time window (dismal ADR 0022 §1).
REALTIME_MIN = date(1776, 7, 4)
REALTIME_MAX = date(9999, 12, 31)


@dataclass(frozen=True)
class Observation:
    """One published value: the day it describes and the number, exactly."""

    obs_date: date
    value: Decimal


@dataclass(frozen=True)
class SeriesInfo:
    """What FRED says a series is (``--meta``)."""

    title: str
    units: str
    frequency: str
    observation_start: Optional[date]
    observation_end: Optional[date]
    #: As dismal gives it: FRED's short form (SA, NSA, SAAR) where FRED sends one.
    seasonal_adjustment: str = ""


@dataclass
class SeriesData:
    """One series' answer: its values, and what was left out and why."""

    series_code: str
    observations: list[Observation] = field(default_factory=list)
    info: Optional[SeriesInfo] = None
    #: Days FRED lists with no value (``"."``): not errors, and not stored.
    missing_dates: list[date] = field(default_factory=list)
    #: Rows that are neither a value nor a stated gap: ``(date text, value text)``.
    rejected: list[tuple[str, str]] = field(default_factory=list)


def _iso_date(text: Any) -> Optional[date]:
    if not text:
        return None
    try:
        return datetime.strptime(str(text)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_series(document: Any, series_code: str) -> SeriesData:
    """Read one series out of ``dismal fred data --raw``'s document.

    Raises :class:`SourceError` when the document is not that shape, or does not
    hold the series (FRED does not know the id; ``dismal`` says so in
    ``messages``).
    """
    if not isinstance(document, dict) or not isinstance(document.get("series"), list):
        raise SourceError(
            "dismal's answer is not the document `fred data --raw` writes "
            "(an object with a `series` list)"
        )
    wanted = [
        s
        for s in document["series"]
        if isinstance(s, dict) and s.get("series_id") == series_code
    ]
    if not wanted:
        said = "; ".join(str(m) for m in document.get("messages") or [])
        raise SourceError(
            f"dismal returned no series {series_code}" + (f": {said}" if said else "")
        )
    raw = wanted[0]
    data = SeriesData(series_code=series_code)
    info = raw.get("info")
    if isinstance(info, dict):
        data.info = SeriesInfo(
            title=str(info.get("title") or ""),
            units=str(info.get("units") or ""),
            frequency=str(info.get("frequency") or ""),
            observation_start=_iso_date(info.get("observation_start")),
            observation_end=_iso_date(info.get("observation_end")),
            seasonal_adjustment=str(info.get("seasonal_adjustment") or ""),
        )
    for row in raw.get("observations") or []:
        if not isinstance(row, dict):
            data.rejected.append(("", repr(row)))
            continue
        when = _iso_date(row.get("date"))
        text = "" if row.get("value") is None else str(row.get("value")).strip()
        if when is None:
            data.rejected.append((str(row.get("date")), text))
            continue
        if text in MISSING:
            data.missing_dates.append(when)
            continue
        try:
            value = Decimal(text)
        except InvalidOperation:
            data.rejected.append((when.isoformat(), text))
            continue
        if not value.is_finite():
            data.rejected.append((when.isoformat(), text))
            continue
        data.observations.append(Observation(when, value))
    data.observations.sort(key=lambda o: o.obs_date)
    return data


class FredClient(DismalCommand):
    """Runs ``dismal fred`` and returns what it read.

    ``dismal_path`` is the command (a name on PATH or an absolute path).
    ``runner`` is ``subprocess.run`` unless a test supplies a stand-in.
    """

    vendor = "FRED"
    key_env = "FRED_API_KEY"

    def fetch(
        self,
        series_code: str,
        *,
        start: Optional[date] = None,
        end: Optional[date] = None,
        meta: bool = False,
    ) -> SeriesData:
        """One series' observations from ``start`` to ``end`` (each inclusive;
        without them, its whole history). ``meta`` adds FRED's description of the
        series, at the cost of one more request to FRED."""
        args = ["fred", "data", series_code, "--format", "json", "--raw"]
        if start is not None:
            args += ["--start", start.isoformat()]
        if end is not None:
            args += ["--end", end.isoformat()]
        if meta:
            args.append("--meta")
        text = self._invoke(args)
        try:
            document = json.loads(text)
        except ValueError as exc:
            raise SourceError(
                f"dismal's answer for {series_code} is not JSON: {exc}"
            ) from exc
        data = parse_series(document, series_code)
        logger.info(
            "fred %s: %d observations, %d days without a value, %d rejected",
            series_code,
            len(data.observations),
            len(data.missing_dates),
            len(data.rejected),
        )
        return data

    # -- the indicator modes (dismal ADR 0022) -------------------------------
    def series_info(self, series_code: str) -> SeriesInfo:
        """FRED's description of a series (title, units, frequency, seasonal
        adjustment), from ``--raw --meta --latest``: one observation and the
        series record. The vintages contract carries no metadata."""
        args = ["fred", "data", series_code, "--format", "json", "--raw", "--meta"]
        text = self._invoke(args + ["--latest"])
        try:
            document = json.loads(text)
        except ValueError as exc:
            raise SourceError(
                f"dismal's answer for {series_code} is not JSON: {exc}"
            ) from exc
        info = parse_series(document, series_code).info
        if info is None:
            raise SourceError(f"dismal returned no description of {series_code}")
        return info

    def vintages(
        self, series_code: str, *, realtime_start: Optional[date] = None
    ) -> Document:
        """Every ALFRED real-time period of a series (``--vintages all``), or
        those current on or after ``realtime_start`` (FRED clips a period begun
        earlier to start on it: dismal ADR 0022 §4). The document is checked as
        ``dismal.fred.vintages`` and its rows by :func:`parse_vintages`."""
        args = ["fred", "data", series_code]
        if realtime_start is None:
            args += ["--vintages", "all"]
        else:
            args += ["--realtime-start", realtime_start.isoformat()]
        document = self.document(args + ["--format", "json"], dismal.FRED_VINTAGES)
        parse_vintages(document.payload, series_code)
        return document

    def series_release(self, series_code: str) -> Document:
        """The release(s) that publish a series, over FRED's whole real-time
        range (``dismal.fred.series_release``)."""
        document = self.document(
            ["fred", "series", "release", series_code, "--format", "json"],
            dismal.FRED_SERIES_RELEASE,
        )
        parse_series_release(document.payload, series_code)
        return document

    def release_calendar(self, release_id: int, start: date, end: date) -> Document:
        """A release's dates from ``start`` to ``end``, both required: nothing is
        counted from today's date (``dismal.fred.release_calendar``)."""
        if end < start:
            raise ValueError(f"end {end} precedes start {start}")
        document = self.document(
            [
                "fred",
                "releases",
                "calendar",
                str(release_id),
                "--start",
                start.isoformat(),
                "--end",
                end.isoformat(),
                "--format",
                "json",
            ],
            dismal.FRED_RELEASE_CALENDAR,
        )
        parse_release_calendar(document.payload, release_id)
        return document


# ---------------------------------------------------------------------------
# The contract documents' rows
# ---------------------------------------------------------------------------
#: FRED's value text in the vintages contract: a plain decimal, or "." (missing).
_FRED_VALUE = re.compile(r"^(\.|-?[0-9]+(\.[0-9]+)?)$")
_ISO = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def _date_field(value: Any, contract: str, where: str) -> date:
    require(
        isinstance(value, str) and bool(_ISO.match(value)),
        contract,
        f"{where}: not a date",
    )
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ContractRefused(f"{contract}: {where}: {value!r} is not a date") from exc


@dataclass(frozen=True)
class VintageRow:
    """One ALFRED real-time period: ``value_text`` was FRED's value for
    ``obs_date`` from ``realtime_start`` to ``realtime_end`` (9999-12-31: still
    current), as FRED's text."""

    obs_date: date
    realtime_start: date
    realtime_end: date
    value_text: str


@dataclass(frozen=True)
class Vintages:
    """A ``dismal.fred.vintages`` document's content."""

    series_id: str
    request_start: date
    request_end: date
    vintage_dates: tuple[date, ...]
    rows: tuple[VintageRow, ...]
    messages: tuple[str, ...]

    @property
    def is_full(self) -> bool:
        """Whether the window is FRED's whole real-time range (``--vintages
        all``): only then does the first row of an observation start where FRED
        says it did, rather than where the window clipped it."""
        return self.request_start <= REALTIME_MIN


def parse_vintages(payload: Any, series_code: Optional[str] = None) -> Vintages:
    """Read a ``dismal.fred.vintages`` v1 document's rows, refusing one that
    breaks its contract: a row with no date, a value that is neither a decimal
    nor ".", a period that ends before it starts or starts before the window,
    or two rows for one observation and start."""
    c = dismal.FRED_VINTAGES
    dismal.check_head(payload, c)
    sid = payload.get("series_id")
    require(isinstance(sid, str) and bool(sid), c, "no series_id")
    if series_code is not None:
        require(sid == series_code, c, f"the document is {sid}'s, not {series_code}'s")
    request = payload.get("request")
    require(isinstance(request, dict), c, "no request")
    require(request.get("output_type") == 1, c, "output_type is not 1")
    lo = _date_field(request.get("realtime_start"), c, "request.realtime_start")
    hi = _date_field(request.get("realtime_end"), c, "request.realtime_end")
    dates = payload.get("vintage_dates")
    require(isinstance(dates, list), c, "no vintage_dates list")
    vintage_dates = tuple(_date_field(d, c, "vintage_dates") for d in dates)
    observations = payload.get("observations")
    require(isinstance(observations, list), c, "no observations list")
    rows: list[VintageRow] = []
    seen: set[tuple[date, date]] = set()
    for i, raw in enumerate(observations):
        where = f"observations[{i}]"
        require(isinstance(raw, dict), c, f"{where}: not an object")
        value = raw.get("value")
        require(
            isinstance(value, str) and bool(_FRED_VALUE.match(value)),
            c,
            f"{where}: value {value!r} is neither a decimal nor '.'",
        )
        row = VintageRow(
            obs_date=_date_field(raw.get("date"), c, f"{where}.date"),
            realtime_start=_date_field(
                raw.get("realtime_start"), c, f"{where}.realtime_start"
            ),
            realtime_end=_date_field(
                raw.get("realtime_end"), c, f"{where}.realtime_end"
            ),
            value_text=value,
        )
        require(
            row.realtime_end >= row.realtime_start, c, f"{where}: ends before it starts"
        )
        require(row.realtime_start >= lo, c, f"{where}: starts before the window")
        key = (row.obs_date, row.realtime_start)
        require(key not in seen, c, f"{where}: a second row for {key[0]} from {key[1]}")
        seen.add(key)
        rows.append(row)
    messages = payload.get("messages") or []
    require(isinstance(messages, list), c, "messages is not a list")
    rows.sort(key=lambda r: (r.obs_date, r.realtime_start))
    return Vintages(
        series_id=sid,
        request_start=lo,
        request_end=hi,
        vintage_dates=vintage_dates,
        rows=tuple(rows),
        messages=tuple(str(m) for m in messages),
    )


@dataclass(frozen=True)
class ReleaseRow:
    """One row of ``dismal.fred.series_release``: a release that published the
    series from ``realtime_start`` to ``realtime_end``."""

    release_id: int
    name: str
    press_release: bool
    link: Optional[str]
    realtime_start: date
    realtime_end: date


def parse_series_release(
    payload: Any, series_code: Optional[str] = None
) -> list[ReleaseRow]:
    """Read a ``dismal.fred.series_release`` v1 document: every release row."""
    c = dismal.FRED_SERIES_RELEASE
    dismal.check_head(payload, c)
    if series_code is not None:
        require(payload.get("series_id") == series_code, c, f"not {series_code}'s")
    releases = payload.get("releases")
    require(isinstance(releases, list) and bool(releases), c, "no releases")
    out = []
    for i, raw in enumerate(releases):
        where = f"releases[{i}]"
        require(isinstance(raw, dict), c, f"{where}: not an object")
        rid = raw.get("id")
        require(
            isinstance(rid, int) and not isinstance(rid, bool) and rid > 0,
            c,
            f"{where}: id is not a positive integer",
        )
        require(
            isinstance(raw.get("name"), str) and raw["name"] != "",
            c,
            f"{where}: no name",
        )
        require(
            isinstance(raw.get("press_release"), bool), c, f"{where}: press_release"
        )
        link = raw.get("link")
        require(link is None or isinstance(link, str), c, f"{where}: link")
        out.append(
            ReleaseRow(
                release_id=rid,
                name=raw["name"],
                press_release=raw["press_release"],
                link=link,
                realtime_start=_date_field(raw.get("realtime_start"), c, where),
                realtime_end=_date_field(raw.get("realtime_end"), c, where),
            )
        )
    return out


def current_release(rows: list[ReleaseRow]) -> Optional[ReleaseRow]:
    """The release publishing the series now (``realtime_end`` 9999-12-31), or
    None when no row, or more than one, is current."""
    now = [r for r in rows if r.realtime_end == REALTIME_MAX]
    return now[0] if len(now) == 1 else None


@dataclass(frozen=True)
class ReleaseCalendar:
    release_id: int
    start: date
    end: date
    dates: tuple[date, ...]


def parse_release_calendar(
    payload: Any, release_id: Optional[int] = None
) -> ReleaseCalendar:
    """Read a ``dismal.fred.release_calendar`` v1 document's dates."""
    c = dismal.FRED_RELEASE_CALENDAR
    dismal.check_head(payload, c)
    rid = payload.get("release_id")
    require(
        isinstance(rid, int) and not isinstance(rid, bool) and rid > 0, c, "release_id"
    )
    if release_id is not None:
        require(
            rid == release_id, c, f"the calendar is release {rid}'s, not {release_id}'s"
        )
    request = payload.get("request")
    require(isinstance(request, dict), c, "no request")
    start = _date_field(request.get("realtime_start"), c, "request.realtime_start")
    end = _date_field(request.get("realtime_end"), c, "request.realtime_end")
    rows = payload.get("release_dates")
    require(isinstance(rows, list), c, "no release_dates list")
    dates = []
    for i, raw in enumerate(rows):
        require(isinstance(raw, dict), c, f"release_dates[{i}]: not an object")
        require(raw.get("release_id") == rid, c, f"release_dates[{i}]: another release")
        when = _date_field(raw.get("date"), c, f"release_dates[{i}].date")
        require(
            start <= when <= end, c, f"release_dates[{i}]: {when} is outside the window"
        )
        dates.append(when)
    return ReleaseCalendar(rid, start, end, tuple(sorted(set(dates))))
