"""
FINRA's equity short interest files into ``landing.short_interest_file`` and
``landing.short_interest`` (factor library FL-0, migration 0076).

FINRA publishes one file per settlement date, twice a month, and drops old ones. The
loader keeps every file whole, as downloaded, and its rows typed beside it.

WHICH FILES. ``mart.fn_short_interest_schedule`` lists the settlement dates FINRA's
calendar expects. A nightly load asks for each one of the last ``CATCH_UP_DAYS`` that
the archive does not hold, and again for the files published in the last
``RECHECK_DAYS``, in case FINRA replaced one. An empty archive, or ``backfill``, asks
for every date from ``EARLIEST`` on. A date FINRA has no file for is reported as not
found: that is the normal answer until the file is published, and for one FINRA has
dropped. ``short_interest_missing`` (``dq run``) flags the ones that are late.

WHEN A FILE BECAME KNOWN. A position is public from its publication, the seventh
session after the settlement date, and a point-in-time read must cut on that day.
FINRA's site shows the figures that day; the file follows on a later Monday, up to a
week after (:mod:`fafnir.sources.finra`). So the day a load first saw the file is not
the day it was published:

``scheduled``
    The day on FINRA's schedule. The normal case, for the nightly and a backfill both.
``observed``
    The load's date, US Eastern: a file a nightly first saw more than ``FILE_LAG_DAYS``
    after its scheduled day (published late, as far as fafnir can tell), one there
    before its day, and a file that replaces one already held.

FROM A DIRECTORY. ``from_dir`` reads files saved earlier (``shrtYYYYMMDD.csv``, or
``.csv.gz``) instead of FINRA, for those FINRA may have dropped since. A
``manifest.csv`` beside them (``file_name,sha256,last_modified``) is checked when
there is one. It fills the settlement dates the archive does not hold and never adds a
second version of one it does: which of the two came first is not known.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterator, Optional

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.ingest.rates import eastern_today
from fafnir.ingest.runlog import RunLog
from fafnir.logging_config import get_logger
from fafnir.sources import finra
from fafnir.sources.base import SourceError, TransientSourceError

logger = get_logger("ingest.short_interest")

SOURCE = "finra"
ENDPOINT = "short-interest"

#: The first settlement date FINRA served a file for on 2026-12-31.
EARLIEST = date(2017, 12, 29)
#: How far back a nightly load looks for a settlement date it does not hold.
CATCH_UP_DAYS = 370
#: A file published within this many days is asked for again, for a replacement. The
#: file of 2025-03-14 was uploaded again 30 days after its publication.
RECHECK_DAYS = 45
#: How long after its scheduled day a file can appear and still be on time: seven days
#: at most from August 2023 to December 2026, and a margin for a holiday Monday.
FILE_LAG_DAYS = 10

_SAVED = re.compile(r"^shrt(\d{8})\.csv(\.gz)?$")


@dataclass
class FileResult:
    """What became of one settlement date."""

    settlement_date: date
    #: stored, replaced (a further version stored), unchanged, not_found, or failed
    outcome: str
    published_date: Optional[date] = None
    published_source: Optional[str] = None
    rows: int = 0
    rejected: int = 0
    bytes: int = 0
    error: Optional[str] = None
    transient: bool = False

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass
class ShortInterestResult:
    seen_on: date
    dry_run: bool
    files: list[FileResult] = field(default_factory=list)

    def of(self, *outcomes: str) -> list[FileResult]:
        return [f for f in self.files if f.outcome in outcomes]

    @property
    def failed(self) -> list[FileResult]:
        return self.of("failed")

    def as_dict(self) -> dict:
        return {
            "seen_on": self.seen_on.isoformat(),
            "dry_run": self.dry_run,
            "files": [f.as_dict() for f in self.files],
        }


def published(
    expected: date, seen_on: date, *, backfill: bool, replaces: bool
) -> tuple[date, str]:
    """The day a file became known, and how that is known (module docstring)."""
    overdue = seen_on > expected + timedelta(days=FILE_LAG_DAYS)
    # Never a day still to come: a file that is there has been published.
    if replaces or seen_on < expected or (overdue and not backfill):
        return seen_on, "observed"
    return expected, "scheduled"


def saved_files(directory: Path) -> dict[date, finra.Download]:
    """The files saved in ``directory``. Raises ``ValueError`` when it holds none, or
    when one does not match the manifest."""
    manifest = {}
    listed = directory / "manifest.csv"
    if listed.is_file():
        with listed.open(newline="") as fh:
            manifest = {r["file_name"]: r for r in csv.DictReader(fh)}
    out = {}
    for path in sorted(directory.iterdir()):
        match = _SAVED.match(path.name)
        if not match:
            continue
        content = path.read_bytes()
        if match.group(2):
            content = gzip.decompress(content)
        name = path.name.removesuffix(".gz")
        entry = manifest.get(name)
        if manifest and entry is None:
            raise ValueError(f"{path} is not in {listed}")
        if entry and hashlib.sha256(content).hexdigest() != entry["sha256"]:
            raise ValueError(f"{path} does not match its sha256 in {listed}")
        modified = (entry or {}).get("last_modified")
        out[datetime.strptime(match.group(1), "%Y%m%d").date()] = finra.Download(
            name, content, datetime.fromisoformat(modified) if modified else None
        )
    if not out:
        raise ValueError(f"no shrtYYYYMMDD.csv file in {directory}")
    absent = sorted(set(manifest) - {d.file_name for d in out.values()})
    if absent:
        raise ValueError(f"{listed} lists files not there: {', '.join(absent[:5])}")
    return out


def _wanted(
    schedule: dict[date, date],
    held: dict[date, list[repo.ShortInterestVersion]],
    seen_on: date,
    *,
    whole: bool,
) -> Iterator[date]:
    """The settlement dates to ask FINRA for, oldest first."""
    for settled, expected in sorted(schedule.items()):
        if settled in held:
            if expected and (seen_on - expected).days <= RECHECK_DAYS:
                yield settled
        elif whole or (seen_on - settled).days <= CATCH_UP_DAYS:
            yield settled


def _store(
    db: Database,
    got: finra.Download,
    settled: date,
    expected: date,
    *,
    seen_on: date,
    backfill: bool,
    replaces: bool,
    run_id: Optional[int],
    dry_run: bool,
) -> FileResult:
    parsed = finra.parse(got.content)
    if parsed.settlement_date != settled:
        raise finra.FinraFormatError(
            f"{got.file_name} describes {parsed.settlement_date}, not {settled}"
        )
    day, how = published(expected, seen_on, backfill=backfill, replaces=replaces)
    result = FileResult(
        settled,
        "replaced" if replaces else "stored",
        published_date=day,
        published_source=how,
        rows=len(parsed.rows),
        rejected=len(parsed.rejected),
        bytes=len(got.content),
    )
    if dry_run:
        return result
    with db.transaction():
        repo.write_short_interest_file(
            db,
            settlement_date=settled,
            published_date=day,
            published_source=how,
            file_name=got.file_name,
            sha256=hashlib.sha256(got.content).hexdigest(),
            nbytes=len(got.content),
            # mtime=0: the same file always makes the same bytes.
            content_gz=gzip.compress(got.content, mtime=0),
            rows=parsed.rows,
            rows_rejected=len(parsed.rejected),
            columns=parsed.columns,
            last_modified=got.last_modified,
            ingestion_run_id=run_id,
        )
        if parsed.rejected:
            repo.add_dq_flag_once(
                db,
                check_name="short_interest_rejected",
                severity="warn",
                table_name="landing.short_interest",
                record_key={"file_name": got.file_name},
                detail={
                    "rows": len(parsed.rejected),
                    "first": [
                        {"line": r.line_no, "reason": r.reason, "text": r.text}
                        for r in parsed.rejected[:5]
                    ],
                },
                ingestion_run_id=run_id,
            )
    return result


def load_short_interest(
    db: Database,
    client: Optional[finra.FinraClient] = None,
    *,
    backfill: bool = False,
    since: Optional[date] = None,
    from_dir: Optional[Path] = None,
    dry_run: bool = False,
    seen_on: Optional[date] = None,
) -> ShortInterestResult:
    """Load the files the archive does not hold (module docstring), from FINRA through
    ``client`` or from ``from_dir``, and return what became of each date.

    ``since`` starts a backfill at that settlement date. Each file is its own unit: one
    that fails is recorded and the others stand. A dry run downloads and reads the
    files, and writes nothing. Raises ``ValueError`` for a directory that cannot be
    used, or when the trading calendar holds no settlement date to ask for.
    """
    seen_on = seen_on or eastern_today()
    held = repo.short_interest_held(db)
    saved = saved_files(from_dir) if from_dir is not None else None
    whole = backfill or since is not None or not held or saved is not None
    start = since or (
        EARLIEST if whole else seen_on - timedelta(days=CATCH_UP_DAYS + 31)
    )
    if saved is not None and since is None:
        start = min(saved)
    schedule = repo.short_interest_schedule(db, start, seen_on - timedelta(days=1))
    if not schedule:
        raise ValueError(
            f"ref.trading_calendar gives no settlement date from {start}: "
            "run `fafnir db seed`"
        )
    if saved is not None:
        strays = sorted(set(saved) - set(schedule))
        if since is None and strays:
            raise ValueError(
                "not settlement dates by the trading calendar: "
                + ", ".join(str(d) for d in strays[:5])
            )
        wanted = [d for d in sorted(saved) if d in schedule]
    else:
        wanted = list(_wanted(schedule, held, seen_on, whole=whole))

    result = ShortInterestResult(seen_on, dry_run)
    params = {
        "backfill": backfill,
        "since": since,
        "from_dir": str(from_dir) if from_dir else None,
        "seen_on": seen_on,
    }
    log = None if dry_run else RunLog(db, SOURCE, ENDPOINT, params=params)
    if log is None:
        _load_all(db, client, saved, wanted, schedule, held, whole, None, result)
        return result
    with log as run:
        _load_all(db, client, saved, wanted, schedule, held, whole, run, result)
        have = repo.short_interest_held(db)
        if have:
            repo.set_watermark(db, SOURCE, ENDPOINT, max(have))
    return result


def _load_all(
    db, client, saved, wanted, schedule, held, whole, run, result: ShortInterestResult
) -> None:
    for settled in wanted:
        versions = held.get(settled, [])
        try:
            if schedule[settled] is None:
                raise SourceError(
                    f"{settled}: the trading calendar ends before its publication"
                )
            if saved is not None:
                # Never a second version from a directory (module docstring).
                got = None if versions else saved[settled]
            else:
                got = client.download(
                    settled,
                    unless=[v.sha256 for v in versions],
                    modified_since=versions[-1].last_modified if versions else None,
                )
            if got is None:
                one = FileResult(settled, "unchanged")
            else:
                one = _store(
                    db,
                    got,
                    settled,
                    schedule[settled],
                    seen_on=result.seen_on,
                    backfill=whole,
                    replaces=bool(versions),
                    run_id=run.run_id if run else None,
                    dry_run=result.dry_run,
                )
        except finra.FinraNotFound:
            one = FileResult(settled, "not_found")
        except SourceError as exc:
            one = FileResult(
                settled,
                "failed",
                error=str(exc),
                transient=isinstance(exc, TransientSourceError),
            )
            logger.error("short interest: %s failed: %s", settled, exc)
        result.files.append(one)
        if run is not None:
            run.symbols_requested += 1
            run.rows_inserted += one.rows
            run.rows_quarantined += one.rejected
            run.bytes_downloaded = getattr(client, "bytes_downloaded", 0)
            run.params["outcomes"] = {
                o: len(result.of(o))
                for o in ("stored", "replaced", "unchanged", "not_found", "failed")
            }
            run.params["failed"] = [
                {"settlement_date": f.settlement_date, "error": f.error}
                for f in result.failed
            ]
            run.checkpoint()
