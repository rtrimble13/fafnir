"""
Economic indicators from FRED, BLS and BEA into ``core.indicator_vintage``
(ADR 0032, ADR 0034, ADR 0035 §1–§2; milestone EI-3).

``fafnir ingest indicators`` (nightly) and ``fafnir indicators backfill`` (the
operator's first load) run this loader. For each series the registry holds
**active** on the load's date (ADR 0031: a retired series stops loading from its
retirement date), or each one named:

1. **Check what the source says the series is.** For a FRED series, its units,
   frequency and seasonal adjustment (``FredClient.series_info``) against the
   registry's. A difference refuses the series and raises
   ``indicator_metadata_drift``; a different title raises the flag and the
   series still loads (ADR 0035 §1 refuses on the other three only). A
   registry that has not recorded units or seasonal adjustment refuses it too:
   nothing is compared against a blank (``fafnir indicators measure-lags``
   prints what FRED states, for the inventory). For a BLS or BEA series, whose
   values documents carry no metadata, the check is the frequency of the
   periods sent.
2. **Fetch one document** through dismal: every ALFRED vintage on a series'
   first load, else the vintages current from its watermark (the latest
   ``realtime_start`` stored); for BLS or BEA, the current values over the
   series' whole history on a first load, else the last two years. The document
   must name a contract and version fafnir reads, and validate against dismal's
   schema for it, or it is refused before anything is written.
3. **Land it** in ``landing.economic_payload`` with its SHA-256, its dismal
   version and its contract version, then **parse the landed document** (never
   the live response): a re-parse needs no vendor call (:func:`replay_series`).
4. **Plan and write** the rows it adds (:mod:`fafnir.indicators.vintages`):
   change-only, append-only, each dated by ADR 0032 §2. A value FRED changed
   under a key already stored is quarantined as ``indicator_rejected``, and the
   stored row is left as it was.

Each series is one transaction: one that fails leaves the others' rows, and its
watermark does not move. The watermark is not stored apart from the data: it is
the series' latest ``realtime_start``, so it moves exactly when rows commit.

A **dry run** asks dismal, checks and plans everything, and writes nothing: not a
landed document, not a row, not a flag, not a run record (ADR 0035 §1).

Requests are paced (``pause`` seconds between dismal commands): dismal does not
pace itself (its ADR 0022 §11), and FRED documents 120 requests a minute.
"""

from __future__ import annotations

import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Optional, Sequence
from zoneinfo import ZoneInfo

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.indicators import contracts
from fafnir.indicators import vintages as vt
from fafnir.ingest.runlog import RunLog
from fafnir.logging_config import get_logger
from fafnir.sources import bea as bea_source
from fafnir.sources import bls as bls_source
from fafnir.sources import dismal
from fafnir.sources.base import SourceError, TransientSourceError
from fafnir.sources.bea import BeaClient
from fafnir.sources.bls import BlsClient
from fafnir.sources.fred import (
    FredClient,
    current_release,
    parse_release_calendar,
    parse_series_release,
    parse_vintages,
)

logger = get_logger("ingest.indicators")

RUN_SOURCE = "dismal"
ENDPOINT = "indicators"
BACKFILL_ENDPOINT = "indicators-backfill"
CALENDAR_ENDPOINT = "indicator-calendar"
FETCHED_SOURCES = ("fred", "bls", "bea")

#: A BLS or BEA series' first load asks from these (the earliest data each
#: agency's API serves: BLS's CPI from 1913, BEA's NIPA tables from 1929); later
#: loads ask from January two years before the load, which covers the revisions
#: of an ordinary release.
BLS_FIRST_MONTH = "1913-01"
BEA_FIRST_YEAR = 1929
AGENCY_LOOKBACK_YEARS = 2

#: Seconds between dismal commands: nightly, and in a backfill.
NIGHTLY_PAUSE = 0.5
BACKFILL_PAUSE = 1.0

#: A load is dated in US Eastern time: the night runs at 22:30 Eastern.
EASTERN = ZoneInfo("America/New_York")


def eastern_today() -> date:
    return datetime.now(EASTERN).date()


class MetadataDrift(SourceError):
    """The source describes the series differently from the registry."""

    def __init__(self, code: str, drifts: list[tuple[str, Any, Any]]):
        self.code = code
        self.drifts = drifts
        said = "; ".join(f"{f}: registry {r!r}, source {s!r}" for f, r, s in drifts)
        super().__init__(
            f"{code}: the source's metadata differs from the registry's ({said})"
        )


class NotRecorded(SourceError):
    """The registry has not recorded what the source must be compared with."""


@dataclass
class Sources:
    """The dismal-backed clients the loader runs."""

    fred: FredClient
    bls: BlsClient
    bea: BeaClient

    @classmethod
    def from_path(cls, dismal_path: str, runner=None) -> "Sources":
        return cls(
            FredClient(dismal_path, runner=runner),
            BlsClient(dismal_path, runner=runner),
            BeaClient(dismal_path, runner=runner),
        )


class Pacer:
    """Keeps ``pause`` seconds between dismal commands."""

    def __init__(
        self,
        pause: float,
        sleep: Callable[[float], None] = _time.sleep,
        clock: Callable[[], float] = _time.monotonic,
    ):
        self.pause, self.sleep, self.clock = pause, sleep, clock
        self.last: Optional[float] = None

    def __call__(self) -> None:
        if self.last is not None and self.pause > 0:
            wait = self.pause - (self.clock() - self.last)
            if wait > 0:
                self.sleep(wait)
        self.last = self.clock()


@dataclass
class SeriesResult:
    code: str
    source: str
    mode: Optional[str] = None
    request: Optional[str] = None
    landing_ids: list[int] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    unchanged: int = 0
    rejected: int = 0
    skipped_periods: dict[str, int] = field(default_factory=dict)
    stored_not_in_source: int = 0
    watermark_before: Optional[date] = None
    watermark_after: Optional[date] = None
    title_differs: Optional[str] = None
    release: Optional[str] = None
    skipped: Optional[str] = None
    error: Optional[str] = None
    refused: list[dict] = field(default_factory=list)
    transient: bool = False

    @property
    def new(self) -> int:
        return sum(self.counts.get(s, 0) for s in vt.VINTAGE_SOURCES)

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "source": self.source,
            "mode": self.mode,
            "request": self.request,
            "landing_ids": list(self.landing_ids),
            "new": self.new,
            "by_vintage_source": dict(self.counts),
            "unchanged": self.unchanged,
            "rejected": self.rejected,
            "skipped_periods": dict(self.skipped_periods),
            "stored_not_in_source": self.stored_not_in_source,
            "watermark_before": self.watermark_before,
            "watermark_after": self.watermark_after,
            "title_differs": self.title_differs,
            "release": self.release,
            "skipped": self.skipped,
            "error": self.error,
            "refused": list(self.refused),
        }


@dataclass
class IndicatorsResult:
    command: str
    seen_on: date
    dry_run: bool
    run_id: Optional[int] = None
    dismal_version: Optional[str] = None
    series: list[SeriesResult] = field(default_factory=list)

    @property
    def failed(self) -> list[SeriesResult]:
        return [s for s in self.series if s.error]

    def as_dict(self) -> dict:
        return {
            "command": self.command,
            "seen_on": self.seen_on,
            "dry_run": self.dry_run,
            "run_id": self.run_id,
            "dismal": self.dismal_version,
            "series": [s.as_dict() for s in self.series],
            "failed": [s.code for s in self.failed],
        }


# ---------------------------------------------------------------------------
# Which series
# ---------------------------------------------------------------------------
def select_series(
    db: Database,
    on: date,
    *,
    codes: Optional[Sequence[str]] = None,
    tier: Optional[str] = None,
) -> tuple[list[dict], list[SeriesResult]]:
    """The registered series to load on ``on``, and those named but not loaded
    (retired, or not active yet) with why. Raises ValueError for a code the
    registry does not hold or a derived series (computed, never fetched)."""
    rows = repo.indicator_load_targets(db, on)
    by_code = {r["code"]: r for r in rows}
    wanted = [c.strip().upper() for c in codes or [] if c.strip()]
    unknown = [c for c in wanted if c not in by_code]
    if unknown:
        raise ValueError(
            f"not registered: {', '.join(unknown)} (fafnir indicators status)"
        )
    derived = [c for c in wanted if by_code[c]["source"] not in FETCHED_SOURCES]
    if derived:
        raise ValueError(
            f"{', '.join(derived)} {'is' if len(derived) == 1 else 'are'} derived: computed "
            "by fafnir from other series (EI-4, EI-13), never fetched"
        )
    pool = [by_code[c] for c in wanted] if wanted else rows
    if tier:
        pool = [r for r in pool if r["tier"] == tier]
    load, passed = [], []
    for row in pool:
        if row["source"] not in FETCHED_SOURCES:
            continue
        if row["state"] == "active":
            load.append(row)
        elif wanted:
            why = (
                f"retired from {row['state_from']}"
                if row["state"] == "retired"
                else f"not active on {on}"
            )
            passed.append(SeriesResult(row["code"], row["source"], skipped=why))
    return load, passed


# ---------------------------------------------------------------------------
# One series
# ---------------------------------------------------------------------------
def _spec(row: dict) -> vt.SeriesSpec:
    if row["lag_rule_days"] is None:
        raise NotRecorded(
            f"{row['code']} has no lag rule; an active series needs one (ADR 0032 §2)"
        )
    return vt.SeriesSpec(
        code=row["code"],
        source=row["source"],
        frequency=row["frequency"],
        lag_rule_days=row["lag_rule_days"],
        release_time_et=row["release_time_et"],
    )


def _stored(db: Database, indicator_id: int) -> list[vt.StoredVintage]:
    return [
        vt.StoredVintage(
            r["obs_date"], r["realtime_start"], r["value_text"], r["vintage_id"]
        )
        for r in repo.indicator_stored_vintages(db, indicator_id)
    ]


def check_fred_metadata(
    row: dict, info: Any
) -> tuple[list[tuple[str, Any, Any]], list[str]]:
    """Compare FRED's description of a series with the registry's: the drifts
    (field, registry, source), and the fields the registry has not recorded."""
    drifts, missing = [], []
    stated = vt.fred_frequency_code(info.frequency)
    if stated != row["frequency"]:
        drifts.append(("frequency", row["frequency"], info.frequency))
    for name, said in (
        ("units", info.units.strip()),
        ("seasonal_adjustment", info.seasonal_adjustment.strip()),
    ):
        held = row[name]
        if held is None:
            missing.append(name)
        elif held.strip() != said:
            drifts.append((name, held, said))
    return drifts, missing


class _Load:
    """The state one command shares across its series."""

    def __init__(self, db, sources, run, *, seen_on, dry_run, backfill, pacer):
        self.db, self.sources, self.run = db, sources, run
        self.seen_on, self.dry_run, self.backfill, self.pacer = (
            seen_on,
            dry_run,
            backfill,
            pacer,
        )

    def fetch(self, call, *args, **kwargs):
        self.pacer()
        return call(*args, **kwargs)

    def land(self, document, *, source, subject, indicator_id=None, release_id=None):
        """Land a validated document and return (landing_id, the payload as
        landed). A dry run lands nothing and returns the live payload."""
        contracts.validate_document(document)
        if self.dry_run:
            return None, document.payload
        landing_id = repo.land_economic_payload(
            self.db,
            source=source,
            document=document,
            subject=subject,
            ingestion_run_id=self.run.run_id,
            indicator_id=indicator_id,
            release_id=release_id,
        )
        self.run.bytes_downloaded += document.nbytes
        return landing_id, repo.economic_payload(self.db, landing_id)

    def series(self, row: dict) -> SeriesResult:
        result = SeriesResult(row["code"], row["source"])
        spec = _spec(row)
        stored = _stored(self.db, row["indicator_id"])
        result.watermark_before = max((s.realtime_start for s in stored), default=None)
        result.mode = "first" if not stored else "incremental"
        calendar = repo.indicator_release_dates(self.db, row["release_id"])
        if row["source"] == "fred":
            plan, landing_id = self._fred(row, spec, stored, calendar, result)
        else:
            plan, landing_id = self._agency(row, spec, stored, calendar, result)
        result.counts = plan.counts()
        result.unchanged = plan.unchanged
        result.rejected = len(plan.conflicts)
        result.skipped_periods = dict(plan.skipped)
        result.stored_not_in_source = plan.stored_not_in_source
        result.watermark_after = max(
            [s.realtime_start for s in stored] + [n.realtime_start for n in plan.new],
            default=None,
        )
        if self.dry_run:
            return result
        repo.insert_indicator_vintages(
            self.db,
            row["indicator_id"],
            plan.new,
            landing_id=landing_id,
            ingestion_run_id=self.run.run_id,
            release_date_ids=calendar,
        )
        for conflict in plan.conflicts:
            repo.add_dq_flag_once(
                self.db,
                check_name="indicator_rejected",
                severity="error",
                table_name="core.indicator_vintage",
                record_key={
                    "series_code": row["code"],
                    "obs_date": conflict.obs_date.isoformat(),
                    "realtime_start": conflict.realtime_start.isoformat(),
                },
                detail={
                    "stored_value_text": conflict.stored_text,
                    "received_value_text": conflict.received_text,
                    "stored_vintage_id": conflict.stored_vintage_id,
                    "landing_id": landing_id,
                    "reason": conflict.why,
                },
                ingestion_run_id=self.run.run_id,
            )
        if result.title_differs is not None:
            # ADR 0035 §3 lists a changed title as metadata drift; §1 refuses only
            # units, frequency and seasonal adjustment. So it is flagged, and the
            # series loads: a retitled series is still the same numbers.
            repo.add_dq_flag_once(
                self.db,
                check_name="indicator_metadata_drift",
                severity="error",
                table_name="core.indicator_series",
                record_key={"series_code": row["code"], "field": "title"},
                detail={
                    "registry": row["title"],
                    "source": result.title_differs,
                    "refused": False,
                },
                ingestion_run_id=self.run.run_id,
            )
        self.run.rows_inserted += len(plan.new)
        self.run.rows_quarantined += len(plan.conflicts)
        return result

    def _fred(self, row, spec, stored, calendar, result):
        fred = self.sources.fred
        code = row["source_code"]
        info = self.fetch(fred.series_info, code)
        drifts, missing = check_fred_metadata(row, info)
        if drifts:
            raise MetadataDrift(row["code"], drifts)
        if missing:
            raise NotRecorded(
                f"{row['code']}: the registry has not recorded its "
                f"{' or '.join(missing)}, so FRED's cannot be checked against it. "
                "`fafnir indicators measure-lags` prints what FRED states; put it in "
                "the inventory and sync"
            )
        if info.title.strip() != (row["title"] or "").strip():
            result.title_differs = info.title
        if row["release_id"] is not None and (
            self.backfill or row["release_name"] is None
        ):
            self._release(row, result)
        start = result.watermark_before
        result.request = "all" if start is None else f"from {start}"
        document = self.fetch(fred.vintages, code, realtime_start=start)
        landing_id, payload = self.land(
            document, source="fred", subject=code, indicator_id=row["indicator_id"]
        )
        if landing_id is not None:
            result.landing_ids.append(landing_id)
        parsed = parse_vintages(payload, code)
        return vt.plan_alfred(spec, parsed, stored, calendar), landing_id

    def _release(self, row, result):
        """Read which release publishes the series, refuse a series FRED now
        publishes in another release than the registry's, and record the
        release's name and link."""
        code = row["source_code"]
        document = self.fetch(self.sources.fred.series_release, code)
        landing_id, payload = self.land(
            document, source="fred", subject=code, indicator_id=row["indicator_id"]
        )
        if landing_id is not None:
            result.landing_ids.append(landing_id)
        rows = parse_series_release(payload, code)
        now = current_release(rows)
        if now is None or str(now.release_id) != row["source_release_id"]:
            raise MetadataDrift(
                row["code"],
                [
                    (
                        "release",
                        row["source_release_id"],
                        None if now is None else str(now.release_id),
                    )
                ],
            )
        result.release = f"{now.release_id} {now.name}"
        if not self.dry_run:
            repo.update_indicator_release(
                self.db,
                row["release_id"],
                name=now.name,
                link=now.link,
                press_release=now.press_release,
            )

    def _agency(self, row, spec, stored, calendar, result):
        source = row["source"]
        first = result.watermark_before is None
        lookback = self.seen_on.year - AGENCY_LOOKBACK_YEARS
        if source == "bls":
            start = BLS_FIRST_MONTH if first else f"{lookback}-01"
            end = f"{self.seen_on:%Y-%m}"
            document = self.fetch(
                self.sources.bls.values, row["source_code"], start, end
            )
        else:
            dataset, table, _ = bea_source.split_source_code(row["source_code"])
            if row["frequency"] not in ("M", "Q"):
                raise NotRecorded(
                    f"{row['code']}: a BEA series is monthly or quarterly, not "
                    f"{row['frequency']}"
                )
            start = str(BEA_FIRST_YEAR if first else lookback)
            end = str(self.seen_on.year)
            document = self.fetch(
                self.sources.bea.values, dataset, table, row["frequency"], start, end
            )
        result.request = f"{start}..{end}"
        landing_id, payload = self.land(
            document,
            source=source,
            subject=row["source_code"],
            indicator_id=row["indicator_id"],
        )
        if landing_id is not None:
            result.landing_ids.append(landing_id)
        periods = _agency_rows(source, payload, row["source_code"])
        try:
            plan = vt.plan_observed(
                spec, periods, stored, seen_on=self.seen_on, release_dates=calendar
            )
        except vt.FrequencyDrift as exc:
            raise MetadataDrift(
                row["code"], [("frequency", row["frequency"], str(exc))]
            )
        return plan, landing_id


def _agency_rows(source: str, payload: dict, source_code: str):
    if source == "bls":
        return bls_source.parse_values(payload, source_code)
    return bea_source.parse_values(
        payload, bea_source.split_source_code(source_code)[2]
    )


# ---------------------------------------------------------------------------
# The commands
# ---------------------------------------------------------------------------
def load_indicators(
    db: Database,
    sources: Sources,
    *,
    series_codes: Optional[Sequence[str]] = None,
    tier: Optional[str] = None,
    backfill: bool = False,
    dry_run: bool = False,
    seen_on: Optional[date] = None,
    pause: Optional[float] = None,
    sleep: Callable[[float], None] = _time.sleep,
) -> IndicatorsResult:
    """Load every series active on ``seen_on`` (US Eastern today unless a test
    says otherwise), or those named or of ``tier``, one transaction each.

    ``backfill`` is ``fafnir indicators backfill``: the same loader, paced more
    slowly, reading each FRED series' release as well, and recorded as its own
    endpoint. It is restartable by series: a series already loaded continues
    from its watermark, so a backfill stopped midway and run again ends with the
    rows an uninterrupted one writes.

    One series' failure does not stop the others; it is on its result, and the
    caller decides what it means for the night.
    """
    seen_on = seen_on or eastern_today()
    command = "backfill" if backfill else "ingest"
    targets, passed = select_series(db, seen_on, codes=series_codes, tier=tier)
    result = IndicatorsResult(command=command, seen_on=seen_on, dry_run=dry_run)
    result.series.extend(passed)
    params: dict[str, Any] = {
        "series": [t["code"] for t in targets],
        "tier": tier,
        "backfill": backfill,
        "seen_on": seen_on.isoformat(),
    }
    pacer = Pacer(
        pause if pause is not None else (BACKFILL_PAUSE if backfill else NIGHTLY_PAUSE),
        sleep=sleep,
    )
    log = (
        _NoRun()
        if dry_run
        else RunLog(
            db,
            RUN_SOURCE,
            BACKFILL_ENDPOINT if backfill else ENDPOINT,
            params=params,
            window_to=seen_on,
        )
    )
    with log as run:
        result.run_id = run.run_id
        if targets:
            result.dismal_version = params["dismal"] = sources.fred.version()
        run.symbols_requested = len(targets)
        load = _Load(
            db,
            sources,
            run,
            seen_on=seen_on,
            dry_run=dry_run,
            backfill=backfill,
            pacer=pacer,
        )
        for row in targets:
            one = _one(db, load, row)
            result.series.append(one)
            params["results"] = [s.as_dict() for s in result.series]
            params["failed_series"] = [s.code for s in result.failed]
            run.checkpoint()
    return result


def _one(db: Database, load: _Load, row: dict) -> SeriesResult:
    try:
        if load.dry_run:
            one = load.series(row)
            db.rollback()
            return one
        with db.transaction():
            return load.series(row)
    except MetadataDrift as exc:
        if not load.dry_run:
            for name, held, said in exc.drifts:
                repo.add_dq_flag_once(
                    db,
                    check_name="indicator_metadata_drift",
                    severity="error",
                    table_name="core.indicator_series",
                    record_key={"series_code": row["code"], "field": name},
                    detail={"registry": held, "source": said, "refused": True},
                    ingestion_run_id=load.run.run_id,
                )
            db.commit()
        logger.error("indicators: %s refused: %s", row["code"], exc)
        return SeriesResult(
            row["code"],
            row["source"],
            error=str(exc),
            refused=[
                {"field": f, "registry": h, "source": s} for f, h, s in exc.drifts
            ],
        )
    except (SourceError, vt.UnreadableValue, ValueError) as exc:
        db.rollback()
        logger.error("indicators: %s failed: %s", row["code"], exc)
        return SeriesResult(
            row["code"],
            row["source"],
            error=str(exc),
            transient=isinstance(exc, TransientSourceError),
        )


# ---------------------------------------------------------------------------
# The release calendar
# ---------------------------------------------------------------------------
@dataclass
class ReleaseResult:
    release: str
    name: Optional[str] = None
    landing_id: Optional[int] = None
    dates: int = 0
    new: int = 0
    first: Optional[date] = None
    last: Optional[date] = None
    error: Optional[str] = None
    transient: bool = False

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class CalendarResult:
    start: date
    end: date
    dry_run: bool
    run_id: Optional[int] = None
    releases: list[ReleaseResult] = field(default_factory=list)

    @property
    def failed(self) -> list[ReleaseResult]:
        return [r for r in self.releases if r.error]

    def as_dict(self) -> dict:
        return {
            "command": "calendar",
            "start": self.start,
            "end": self.end,
            "dry_run": self.dry_run,
            "run_id": self.run_id,
            "releases": [r.as_dict() for r in self.releases],
            "failed": [r.release for r in self.failed],
        }


def load_release_calendar(
    db: Database,
    fred: FredClient,
    *,
    start: date,
    end: date,
    releases: Optional[Sequence[str]] = None,
    dry_run: bool = False,
    pause: float = NIGHTLY_PAUSE,
    sleep: Callable[[float], None] = _time.sleep,
) -> CalendarResult:
    """Load the dates of every FRED release the registry knows, or those named,
    from ``start`` to ``end`` (both required: nothing is counted from today).

    Each release is landed and its dates parsed from the landed document. A date
    already held is left as it is; nothing is ever deleted, so a date FRED stops
    listing stays (and is reported by nothing yet: EI-5's checks read the
    calendar). One transaction per release.
    """
    if end < start:
        raise ValueError(f"--end {end} precedes --start {start}")
    known = {r["source_release_id"]: r for r in repo.indicator_releases(db, "fred")}
    wanted = [str(r).strip() for r in releases or [] if str(r).strip()]
    unknown = [r for r in wanted if r not in known]
    if unknown:
        raise ValueError(
            f"not a FRED release the registry knows: {', '.join(unknown)} (a release "
            "enters the registry with a series' release_id)"
        )
    chosen = [known[r] for r in wanted] if wanted else list(known.values())
    result = CalendarResult(start=start, end=end, dry_run=dry_run)
    params = {
        "releases": [r["source_release_id"] for r in chosen],
        "start": start,
        "end": end,
    }
    pacer = Pacer(pause, sleep=sleep)
    log = (
        _NoRun()
        if dry_run
        else RunLog(
            db,
            RUN_SOURCE,
            CALENDAR_ENDPOINT,
            params=params,
            window_from=start,
            window_to=end,
        )
    )
    with log as run:
        result.run_id = run.run_id
        run.symbols_requested = len(chosen)
        for release in chosen:
            one = ReleaseResult(release["source_release_id"], name=release["name"])
            try:
                pacer()
                document = fred.release_calendar(
                    int(release["source_release_id"]), start, end
                )
                contracts.validate_document(document)
                if dry_run:
                    parsed = parse_release_calendar(document.payload)
                    held = repo.indicator_release_dates(db, release["release_id"])
                    one.new = sum(1 for d in parsed.dates if d not in held)
                    db.rollback()
                else:
                    with db.transaction():
                        one.landing_id = repo.land_economic_payload(
                            db,
                            source="fred",
                            document=document,
                            subject=release["source_release_id"],
                            ingestion_run_id=run.run_id,
                            release_id=release["release_id"],
                        )
                        parsed = parse_release_calendar(
                            repo.economic_payload(db, one.landing_id)
                        )
                        one.new = repo.insert_indicator_release_dates(
                            db,
                            release["release_id"],
                            parsed.dates,
                            landing_id=one.landing_id,
                            ingestion_run_id=run.run_id,
                        )
                    run.rows_inserted += one.new
                    run.bytes_downloaded += document.nbytes
                one.dates = len(parsed.dates)
                one.first = parsed.dates[0] if parsed.dates else None
                one.last = parsed.dates[-1] if parsed.dates else None
            except SourceError as exc:
                db.rollback()
                one.error = str(exc)
                one.transient = isinstance(exc, TransientSourceError)
            result.releases.append(one)
            params["results"] = [r.as_dict() for r in result.releases]
            run.checkpoint()
    return result


# ---------------------------------------------------------------------------
# Replay: the core rows again, from landing alone
# ---------------------------------------------------------------------------
@dataclass
class ReplayResult:
    code: str
    documents: int = 0
    stored: int = 0
    rebuilt: int = 0
    missing: list[dict] = field(default_factory=list)
    extra: list[dict] = field(default_factory=list)
    different: list[dict] = field(default_factory=list)
    error: Optional[str] = None

    @property
    def matches(self) -> bool:
        return not (self.error or self.missing or self.extra or self.different)

    def as_dict(self) -> dict:
        return {**self.__dict__, "matches": self.matches}


_COMPARED = (
    "period_end",
    "value_text",
    "value",
    "vintage_source",
    "available_on",
    "available_at",
    "release_date_id",
    "landing_id",
)


def replay_series(db: Database, code: str, *, limit: int = 20) -> ReplayResult:
    """Rebuild a fetched series' vintages from its landed documents alone, in the
    order they were landed, with the same planner and each run's load date and
    the calendar as each document found it; compare with what is stored. Writes
    nothing. A lag rule changed since a load makes its ``lag_rule`` rows differ:
    the replay uses today's registry."""
    out = ReplayResult(code)
    row = next(
        (r for r in repo.indicator_load_targets(db, date.max) if r["code"] == code),
        None,
    )
    if row is None:
        out.error = f"{code} is not registered"
        return out
    if row["source"] not in FETCHED_SOURCES:
        out.error = f"{code} is derived: nothing of it is landed"
        return out
    try:
        spec = _spec(row)
    except NotRecorded as exc:
        out.error = str(exc)
        return out
    contract = {
        "fred": dismal.FRED_VINTAGES,
        "bls": dismal.BLS_VALUES,
        "bea": dismal.BEA_VALUES,
    }[row["source"]]
    rebuilt: dict[tuple, dict] = {}
    held: list[vt.StoredVintage] = []
    for doc in repo.landed_indicator_documents(db, row["indicator_id"], contract):
        out.documents += 1
        calendar = repo.indicator_release_dates(
            db, row["release_id"], landed_before=doc["landing_id"]
        )
        payload = doc["payload"]
        dismal.check_head(payload, contract)
        if row["source"] == "fred":
            plan = vt.plan_alfred(spec, parse_vintages(payload), held, calendar)
        else:
            plan = vt.plan_observed(
                spec,
                _agency_rows(row["source"], payload, row["source_code"]),
                held,
                seen_on=date.fromisoformat(doc["seen_on"]),
                release_dates=calendar,
            )
        for new in plan.new:
            rebuilt[new.key()] = {
                "period_end": new.period_end,
                "value_text": new.value_text,
                "value": new.value,
                "vintage_source": new.vintage_source,
                "available_on": new.available_on,
                "available_at": new.available_at,
                "release_date_id": (
                    calendar.get(new.release_date) if new.release_date else None
                ),
                "landing_id": doc["landing_id"],
            }
            held.append(
                vt.StoredVintage(new.obs_date, new.realtime_start, new.value_text)
            )
    stored = {
        (r["obs_date"], r["realtime_start"]): r
        for r in db.fetchall(
            "SELECT obs_date, realtime_start, " + ", ".join(_COMPARED) + " "
            "FROM core.indicator_vintage WHERE indicator_id = %s "
            "AND derivation_version IS NULL",
            (row["indicator_id"],),
        )
    }
    db.rollback()
    out.stored, out.rebuilt = len(stored), len(rebuilt)

    def key_of(k):
        return {"obs_date": k[0].isoformat(), "realtime_start": k[1].isoformat()}

    for k in sorted(set(stored) - set(rebuilt))[:limit]:
        out.missing.append(key_of(k))
    for k in sorted(set(rebuilt) - set(stored))[:limit]:
        out.extra.append(key_of(k))
    for k in sorted(set(stored) & set(rebuilt)):
        diffs = {
            c: [str(stored[k][c]), str(rebuilt[k][c])]
            for c in _COMPARED
            if stored[k][c] != rebuilt[k][c]
        }
        if diffs and len(out.different) < limit:
            out.different.append({**key_of(k), "columns": diffs})
    return out


class _NoRun:
    """A dry run's stand-in for :class:`RunLog`: counts, and records nothing."""

    run_id = None

    def __init__(self) -> None:
        self.rows_inserted = 0
        self.rows_quarantined = 0
        self.symbols_requested = 0
        self.bytes_downloaded = 0

    def __enter__(self) -> "_NoRun":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def checkpoint(self) -> None:
        return None
