"""
Treasury rates from FRED into ``core.economic_observation`` (ADR 0027).

For each series in ``core.economic_series`` the loader asks ``dismal`` for the
observations from a little before the last one it holds, and stores what is new
as a *vintage*: a value with the day it became known. A value that changed is a
second vintage; the first is never rewritten. That is what lets a read say what
the rate was known to be on a date, and what keeps a backtest from reading a rate
before it was published.

WHEN A VALUE BECAME KNOWN. FRED's API gives today's value for a past date, not the
day that value was first published, so the loader dates each one by rule:

``observed``
    The value was first seen by a load within ``PROMPT_DAYS`` of the day it
    describes: the vintage is the load's date in US Eastern time. This is the
    nightly case. The Federal Reserve publishes a day's rates on the next business
    day, so a rate for Monday is seen by Tuesday night's load and dated Tuesday.
``estimated``
    The value is older than that when first seen (a backfill, or the catch-up
    after nights without a load): the vintage is the next weekday after the day it
    describes, which is when the release would have carried it. A holiday on that
    weekday is not modelled; the estimate is then a day early.

A revision is always ``observed`` on the day the load saw it.

WHAT IS NOT STORED. A day FRED lists with no value (``"."``: the bond market was
closed) is not a row. A value that is not a number, or lies outside
``HARD_RANGE``, is quarantined as a ``rate_rejected`` flag and not stored. A
series whose units at FRED are not percent is refused whole: the conventions in
``core.economic_series`` would not describe it.

The FRED API key belongs to ``dismal``, which reads ``FRED_API_KEY`` from the
environment. Nothing here sees it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional, Sequence
from zoneinfo import ZoneInfo

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.ingest.runlog import RunLog
from fafnir.logging_config import get_logger
from fafnir.sources.base import SourceError, TransientSourceError
from fafnir.sources.fred import FredClient, SeriesData

logger = get_logger("ingest.rates")

SOURCE = "fred"
ENDPOINT = "rates"

#: Days re-read behind a series' last stored observation, to catch a revision.
OVERLAP_DAYS = 10
#: A value first seen within this many calendar days of the day it describes was
#: seen when it was published (``observed``); an older one was not (``estimated``).
PROMPT_DAYS = 7
#: Percent per annum. Outside this a value is not a Treasury rate at all and is
#: quarantined; inside it and merely unusual, it is stored and the ``rate_*`` DQ
#: checks judge it.
HARD_RANGE = (Decimal("-10"), Decimal("100"))
#: The clock a vintage is dated by: the release is a US Eastern afternoon.
VINTAGE_ZONE = ZoneInfo("America/New_York")


def eastern_today() -> date:
    """Today's date in US Eastern time: the date a nightly load's vintage takes.
    The night runs at 22:30 Eastern, which is already tomorrow in UTC."""
    return datetime.now(VINTAGE_ZONE).date()


def next_weekday(day: date) -> date:
    """The first Monday-to-Friday date after ``day``: when the H.15 release would
    have carried ``day``'s rates, holidays aside."""
    nxt = day + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


def vintage_for(obs_date: date, seen_on: date, *, estimate: bool) -> tuple[date, str]:
    """The vintage of a value first seen on ``seen_on`` (module docstring)."""
    prompt = 0 <= (seen_on - obs_date).days <= PROMPT_DAYS
    if prompt and not estimate:
        return seen_on, "observed"
    return next_weekday(obs_date), "estimated"


@dataclass
class SeriesResult:
    series_code: str
    fetched: int = 0
    new: int = 0
    revised: int = 0
    unchanged: int = 0
    rejected: int = 0
    estimated: int = 0
    first_obs_date: Optional[date] = None
    last_obs_date: Optional[date] = None
    error: Optional[str] = None
    #: The failure was FRED being unreachable: trying again later may succeed.
    transient: bool = False


@dataclass
class RatesResult:
    seen_on: date
    dry_run: bool
    series: list[SeriesResult] = field(default_factory=list)

    @property
    def failed(self) -> list[SeriesResult]:
        return [s for s in self.series if s.error]

    def as_dict(self) -> dict:
        return {
            "seen_on": self.seen_on.isoformat(),
            "dry_run": self.dry_run,
            "series": [
                {
                    "series_code": s.series_code,
                    "fetched": s.fetched,
                    "new": s.new,
                    "revised": s.revised,
                    "unchanged": s.unchanged,
                    "rejected": s.rejected,
                    "estimated_vintages": s.estimated,
                    "first_obs_date": s.first_obs_date,
                    "last_obs_date": s.last_obs_date,
                    "error": s.error,
                }
                for s in self.series
            ],
        }


def _check_description(series: dict, data: SeriesData) -> None:
    """Refuse a series FRED does not describe as the daily percent series its row
    says it is. Only checked when the description was asked for (``--meta``)."""
    if data.info is None:
        return
    units = data.info.units.strip().lower()
    if not units.startswith("percent"):
        raise SourceError(
            f"{series['series_code']}: FRED gives its units as "
            f"{data.info.units!r}, not percent; it is not loaded"
        )
    frequency = data.info.frequency.strip().lower()
    if frequency and not frequency.startswith("daily"):
        raise SourceError(
            f"{series['series_code']}: FRED gives its frequency as "
            f"{data.info.frequency!r}, not daily; it is not loaded"
        )


def _load_series(
    db: Database,
    client: FredClient,
    run: "RunLog | _NoRun",
    series: dict,
    *,
    seen_on: date,
    since: Optional[date],
    backfill: bool,
    estimate: bool,
) -> SeriesResult:
    code = series["series_code"]
    result = SeriesResult(series_code=code)
    last = series["last_obs_date"]
    # A series that holds nothing is loaded whole, as a backfill does: its first
    # load must not date fifty years of rates as published today.
    first_load = last is None
    if backfill or (first_load and since is None):
        start = None
    elif since is not None:
        start = since
    else:
        start = last - timedelta(days=OVERLAP_DAYS)
    data = client.fetch(code, start=start, meta=backfill or first_load)
    _check_description(series, data)
    if data.info is not None and data.info.title:
        repo.set_economic_series_title(db, series["series_id"], data.info.title)
    result.fetched = len(data.observations)

    rows = []
    for obs in data.observations:
        if not HARD_RANGE[0] <= obs.value <= HARD_RANGE[1]:
            data.rejected.append((obs.obs_date.isoformat(), str(obs.value)))
            continue
        if obs.obs_date > seen_on:
            # A value dated after the load's own date cannot be a published rate.
            data.rejected.append((obs.obs_date.isoformat(), str(obs.value)))
            continue
        vintage, how = vintage_for(obs.obs_date, seen_on, estimate=estimate)
        result.estimated += how == "estimated"
        rows.append((obs.obs_date, obs.value, vintage, how))
    for when, text in data.rejected:
        repo.add_dq_flag_once(
            db,
            check_name="rate_rejected",
            severity="warn",
            table_name="core.economic_observation",
            record_key={"series_code": code, "obs_date": when},
            detail={"value": text, "reason": "not a rate in percent per annum"},
            ingestion_run_id=run.run_id,
        )
    result.rejected = len(data.rejected)
    run.rows_quarantined += result.rejected

    counts = repo.write_economic_observations(
        db,
        series["series_id"],
        SOURCE,
        rows,
        seen_on=seen_on,
        ingestion_run_id=run.run_id,
    )
    result.new, result.revised, result.unchanged = counts
    if rows:
        result.first_obs_date = rows[0][0]
        result.last_obs_date = rows[-1][0]
    run.rows_inserted += counts.new + counts.revised
    return result


def load_rates(
    db: Database,
    client: FredClient,
    *,
    series_codes: Optional[Sequence[str]] = None,
    since: Optional[date] = None,
    backfill: bool = False,
    estimate_vintage: bool = False,
    dry_run: bool = False,
    seen_on: Optional[date] = None,
) -> RatesResult:
    """Load the Treasury series, or those named, and return what each did.

    ``backfill`` reads each series from its first observation; ``since`` from that
    date; otherwise from ``OVERLAP_DAYS`` behind what is stored. ``estimate_vintage``
    dates every new value by the release rule even when it is recent (a backfill
    does so anyway). ``seen_on`` is the load's date, US Eastern today unless a test
    says otherwise.

    One series' failure does not stop the others: it is recorded on the result and
    the run, and the caller decides what an incomplete night means. A dry run asks FRED,
    judges every row, and writes nothing: not a rate, not a flag, not a run.

    Raises ``ValueError`` when ``series_codes`` names a series the warehouse does
    not hold, or it holds none at all (migration 0050 inserts the Treasury set).
    """
    seen_on = seen_on or eastern_today()
    wanted = [c.strip().upper() for c in series_codes or [] if c.strip()]
    series = repo.economic_series(db, SOURCE, wanted or None)
    if not series:
        raise ValueError(
            "core.economic_series holds no "
            + (f"series named {', '.join(wanted)}" if wanted else "FRED series")
            + ": migration 0050 inserts the Treasury set (`fafnir db migrate`)"
        )
    unknown = sorted(set(wanted) - {s["series_code"] for s in series})
    if unknown:
        raise ValueError(f"not a series in core.economic_series: {', '.join(unknown)}")

    result = RatesResult(seen_on=seen_on, dry_run=dry_run)
    params = {
        "series": [s["series_code"] for s in series],
        "since": since,
        "backfill": backfill,
        "estimate_vintage": estimate_vintage or backfill,
        "seen_on": seen_on,
    }
    # A dry run writes nothing, the run record included.
    log = (
        _NoRun()
        if dry_run
        else RunLog(db, SOURCE, ENDPOINT, params=params, window_to=seen_on)
    )
    with log as run:
        # No dismal, no load: this raises, and the run is recorded as failed.
        params["dismal"] = client.version()
        run.symbols_requested = len(series)
        for row in series:
            try:
                # Each series is its own unit: one that fails leaves the others'
                # rows in place.
                with db.transaction():
                    one = _load_series(
                        db,
                        client,
                        run,
                        row,
                        seen_on=seen_on,
                        since=since,
                        backfill=backfill,
                        estimate=estimate_vintage or backfill,
                    )
                    if dry_run:
                        raise _DryRun(one)
            except _DryRun as stop:
                one = stop.result
            except SourceError as exc:
                one = SeriesResult(
                    series_code=row["series_code"],
                    error=str(exc),
                    transient=isinstance(exc, TransientSourceError),
                )
                logger.error("rates: %s failed: %s", row["series_code"], exc)
            result.series.append(one)
            params["results"] = result.as_dict()["series"]
            params["failed_series"] = [s.series_code for s in result.failed]
            run.checkpoint()
        done = [s.last_obs_date for s in result.series if s.last_obs_date]
        if done and not dry_run and not result.failed:
            # The endpoint's watermark is the date every series has reached.
            repo.set_watermark(db, SOURCE, ENDPOINT, min(done))
    return result


class _NoRun:
    """A dry run's stand-in for :class:`RunLog`: counts, and records nothing."""

    run_id = None

    def __init__(self) -> None:
        self.rows_inserted = 0
        self.rows_quarantined = 0
        self.symbols_requested = 0

    def __enter__(self) -> "_NoRun":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def checkpoint(self) -> None:
        return None


class _DryRun(Exception):
    """Raised inside a series' transaction to roll its writes back."""

    def __init__(self, result: SeriesResult) -> None:
        super().__init__("dry run")
        self.result = result
