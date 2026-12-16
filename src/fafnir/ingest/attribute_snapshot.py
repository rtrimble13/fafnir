"""
The nightly attribute snapshot (ADR 0030, migration 0054).

fafnir holds a security's exchange, vendor category, trading currency and fund and
ETF flags only as of today, and fu's estimation universe reads them that way (its
ADR 0003). This step records them in ``core.security_attribute_snapshot`` as they
change, so their history accrues from the first snapshot on:

- the first snapshot writes a row for every security;
- a later one writes a row only for a security whose five attributes differ from
  its latest row (``IS DISTINCT FROM``: a NULL that becomes a value is a change);
- a second run the same day replaces that day's rows with the state it finds,
  and drops a row whose change was undone the same day.

A snapshot is dated by the run's day in US Eastern time, the clock the nightly's
other dated records use (ADR 0027). It is never written behind a later snapshot:
history is recorded, never back-filled. A dry run writes nothing, not even a run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.ingest.rates import eastern_today
from fafnir.ingest.runlog import RunLog
from fafnir.logging_config import get_logger

logger = get_logger("ingest.attribute_snapshot")

SOURCE = "fafnir"
ENDPOINT = "attribute-snapshot"


@dataclass
class SnapshotResult:
    snapshot_date: date
    dry_run: bool
    securities: int = 0
    first_rows: int = 0
    changed: int = 0
    rows_for_day: Optional[int] = None
    ingestion_run_id: Optional[int] = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "snapshot_date": self.snapshot_date.isoformat(),
            "dry_run": self.dry_run,
            "securities": self.securities,
            "first_rows": self.first_rows,
            "changed": self.changed,
            "rows_for_day": self.rows_for_day,
            "ingestion_run_id": self.ingestion_run_id,
            "notes": self.notes,
        }


def take_snapshot(
    db: Database, *, day: Optional[date] = None, dry_run: bool = False
) -> SnapshotResult:
    """Record ``day``'s attributes (default: today, US Eastern). Raises
    ``ValueError`` when a later snapshot already exists."""
    day = day or eastern_today()
    later = repo.attribute_snapshot_later_than(db, day)
    if later is not None:
        raise ValueError(
            f"a snapshot dated {later} is already recorded: a snapshot for {day} "
            "would write history behind it"
        )
    plan = repo.attribute_snapshot_plan(db, day)
    result = SnapshotResult(day, dry_run, **plan)
    if dry_run:
        db.rollback()
        return result
    with RunLog(db, SOURCE, ENDPOINT, params={"snapshot_date": day.isoformat()}) as run:
        result.ingestion_run_id = run.run_id
        result.rows_for_day = repo.write_attribute_snapshot(db, day, run.run_id)
        run.rows_inserted = result.rows_for_day
        run.params.update(
            securities=result.securities,
            first_rows=result.first_rows,
            changed=result.changed,
        )
    db.commit()
    logger.info(
        "attribute snapshot %s: %d securities, %d first rows, %d changed, "
        "%d rows for the day",
        day,
        result.securities,
        result.first_rows,
        result.changed,
        result.rows_for_day,
    )
    return result
