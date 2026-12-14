"""Load norn's run artifacts into the forecast store and tables (ADR 0039 §3).

``fafnir forecast load`` is four steps, and a failure in any of the first three
changes nothing a reader can see:

1. **Validate.** :func:`fafnir.forecast.artifact.open_artifact` holds the directory
   to the contract (schema, checksums, rows, columns, encodings, origins, run ids,
   no stray files); then the registry and the calendar: the model version exists
   with the manifest's hash and family, and its status admits the run (``draft``
   and ``superseded`` versions take only a ``research`` run); every series a file
   names is one of the model's (for the realized set, a registered realized
   series); every security is in ``core.security``; every origin is a session.
2. **Stage.** The security-level files are copied into the store's staging
   directory and verified there (:mod:`fafnir.forecast.store`).
3. **Check.** The structural checks (:mod:`fafnir.forecast.checks`) run on the
   staged data. An error refuses the load (exit 4).
4. **Promote.** Under an advisory lock, one transaction records the run with the
   provenance the loader assigns from its own promotion time (ADR 0040 §3),
   registers its files and designates it origin by origin (ADR 0040 §4;
   :func:`fafnir.db.repository.promote_forecast_run`). After the commit the files
   are renamed into place.

Loading is idempotent by ``run_id`` (ADR 0039 §4): the same artifact again does
nothing (it only finishes renames a crash left), and the same ``run_id`` with a
different manifest is refused. Exit codes are the factor loader's and norn's: 0
loaded or already loaded, 1 unexpected (the store or the filesystem included), 2
usage, 3 the artifact failed validation, 4 a structural check failed.

:func:`verify_store` compares the store with its register and finishes an
interrupted rename. ``promote``, ``purge``, retention and the backup mirror are
VM-A7's second part (fafnir#362).

The module copies :mod:`fafnir.ingest.factors` and imports nothing of the factor
platform but ``sha256_file`` (ADR 0039 §6; RV14).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.forecast import checks as fchecks
from fafnir.forecast.artifact import (
    KEY_COLUMNS,
    MODEL_DATASETS,
    Artifact,
    ArtifactInvalid,
    open_artifact,
    sha256_file,
)
from fafnir.forecast.store import (
    StagedFile,
    Store,
    StoreError,
    model_path,
    realized_path,
)
from fafnir.ingest.runlog import RunLog
from fafnir.logging_config import get_logger

logger = get_logger("ingest.forecasts")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_INVALID = 3
EXIT_CHECK = 4

#: The calendar a run's origins are sessions of (fafnir's NYSE calendar).
CALENDAR = "NYSE"
#: A live row must be promoted before this time on the session after its origin
#: (ADR 0040 §3): the open, in New York.
NEW_YORK = ZoneInfo("America/New_York")
OPEN = time(9, 30)
#: How far past a run's last origin the calendar is read for the next session.
NEXT_SESSION_DAYS = 14
#: The advisory lock every promotion takes (ADR 0039 §3).
LOCK = "fafnir.forecast.load"

#: A security_state file's columns that belong to no series.
STATE_FIXED = ("security_id", "origin_date", "input_dq", "run_id")
#: A series' columns in a security_state file: ``<series>__<suffix>``.
STATE_COLUMN = re.compile(
    r"^(?P<series>[a-z][a-z0-9_]*)__"
    r"(?P<suffix>var_h[0-9]+|refit|fallback|fallback_reason|flags)$"
)
#: A security_realized file's columns that are not a realized series.
REALIZED_FIXED = ("security_id", "origin_date", "flags", "run_id")


class ChecksFailed(RuntimeError):
    """An ``error`` structural condition on the staged data (exit 4)."""

    def __init__(self, conditions: list[fchecks.Condition]):
        errors = [c for c in conditions if c.severity == "error"]
        super().__init__(
            f"{len(errors)} structural error(s), first {errors[0].check} "
            f"{errors[0].key}"
        )
        self.conditions = conditions


@dataclass
class LoadResult:
    """What one load did. ``exit_code`` is the command's."""

    status: str  # loaded | already_loaded | dry_run | invalid | check_failed | error
    exit_code: int
    run_id: Optional[str] = None
    model: Optional[str] = None
    run_type: Optional[str] = None
    message: str = ""
    provenance: Optional[str] = None
    origins: dict = field(default_factory=dict)
    downgraded: list = field(default_factory=list)
    conditions: list[dict] = field(default_factory=list)
    not_checked: dict = field(default_factory=dict)
    counts: dict = field(default_factory=dict)
    designation: dict = field(default_factory=dict)
    superseded: list[str] = field(default_factory=list)
    published: int = 0
    ingestion_run_id: Optional[int] = None

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "exit_code": self.exit_code,
            "run_id": self.run_id,
            "model": self.model,
            "run_type": self.run_type,
            "message": self.message,
            "provenance": self.provenance,
            "origins": self.origins,
            "downgraded": [str(d) for d in self.downgraded],
            "conditions": self.conditions,
            "not_checked": self.not_checked,
            "counts": self.counts,
            "designation": self.designation,
            "superseded": self.superseded,
            "published": self.published,
            "ingestion_run_id": self.ingestion_run_id,
        }


# ---------------------------------------------------------------------------
# Validation against the registry and the calendar
# ---------------------------------------------------------------------------
@dataclass
class _Context:
    """What the registry says about the run's model, resolved once."""

    model_id: Optional[int]
    label: Optional[str]
    series: list[str]
    ewma_series: list[str]
    ewma_lambda: Optional[float]


def _distinct(path: Path, column: str) -> set:
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    col = pq.read_table(path, columns=[column]).column(column)
    return {v for v in pc.unique(col).to_pylist() if v is not None}


def _validate_registry(db: Database, art: Artifact) -> _Context:
    """ADR 0039 §3 step 1, the part that needs the database. Raises
    :class:`ArtifactInvalid`."""
    m = art.manifest
    sessions = set(repo.forecast_sessions(db, art.date_from, art.date_to, CALENDAR))
    stray = sorted(set(art.origins) - sessions)
    if stray:
        raise ArtifactInvalid(
            f"origins: {len(stray)} date(s) that are not {CALENDAR} sessions, "
            f"first {stray[0]}"
        )

    model = m["model"]
    if model is None:
        known = repo.forecast_realized_series(db)
        for out in art.files("security_realized"):
            for name in out.column_names:
                if name not in REALIZED_FIXED and name not in known:
                    raise ArtifactInvalid(
                        f"{out.path}: column {name!r} is not a registered realized "
                        "series (norn registry export, fafnir forecast registry sync)"
                    )
        ctx = _Context(None, None, [], [], None)
    else:
        label = art.label
        row = repo.forecast_model_by_label(db, model["name"], model["version"])
        if row is None:
            raise ArtifactInvalid(
                f"model {model['name']}@{model['version']} is not in the registry "
                "(norn registry export, fafnir forecast registry sync)"
            )
        if row["config_hash"] != model["config_hash"]:
            raise ArtifactInvalid(
                f"model {label}: the manifest's config_hash {model['config_hash']} is "
                f"not the registered {row['config_hash']}"
            )
        if row["model_family"] != model["model_family"]:
            raise ArtifactInvalid(
                f"model {label}: family {model['model_family']} is not the "
                f"registered {row['model_family']}"
            )
        if row["status"] in ("draft", "superseded") and art.run_type != "research":
            raise ArtifactInvalid(
                f"model {label} is {row['status']}: only a research run of it loads"
                + (
                    "; publish it (registry status published) before a daily or "
                    "backfill run"
                    if row["status"] == "draft"
                    else ""
                )
            )
        series = repo.forecast_model_series(db, row["model_id"])
        codes = [s["code"] for s in series]
        _validate_series_columns(art, set(codes), label)
        ctx = _Context(
            row["model_id"],
            label,
            codes,
            [s["code"] for s in series if s["method"] == "ewma"],
            fchecks.ewma_lambda(row["config"]),
        )

    securities: set[int] = set()
    for out in art.outputs:
        securities |= _distinct(out.abspath, "security_id")
    unknown = sorted(securities - repo.existing_security_ids(db, sorted(securities)))
    if unknown:
        raise ArtifactInvalid(
            f"{len(unknown)} security_id(s) that are not in core.security, "
            f"first {unknown[0]}"
        )
    return ctx


def _validate_series_columns(art: Artifact, codes: set[str], label: str) -> None:
    """Every series a model's file names is one of the model's: a security_state
    column group ``<series>__…``, a ``series_code`` value elsewhere."""
    for out in art.files("security_state"):
        for name in out.column_names:
            if name in STATE_FIXED:
                continue
            found = STATE_COLUMN.match(name)
            if found is None:
                raise ArtifactInvalid(
                    f"{out.path}: column {name!r} is neither a key nor "
                    "<series>__var_h<N>|refit|fallback|fallback_reason|flags"
                )
            if found.group("series") not in codes:
                raise ArtifactInvalid(
                    f"{out.path}: series {found.group('series')!r} is not one of "
                    f"model {label}'s"
                )
    for dataset in ("security_monthend", "security_param"):
        for out in art.files(dataset):
            named = sorted(_distinct(out.abspath, "series_code") - codes)
            if named:
                raise ArtifactInvalid(
                    f"{out.path}: series {named[0]!r} is not one of model {label}'s"
                )


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------
def _frame(table):
    """A file as pandas, dates as datetime64 so that a missing date compares
    False rather than raising."""
    return table.to_pandas(date_as_object=False)


def run_checks(
    art: Artifact, ctx: _Context
) -> tuple[list[fchecks.Condition], fchecks.Tally]:
    """Every structural check on the run's files, a year at a time: a file is read
    whole, the run never is. A state file's refits are judged against the
    parameter files of its year and the year before (a fallback is never older
    than that), and the EWMA floor carries each security's last value across a
    year boundary."""
    import pandas as pd
    import pyarrow.parquet as pq

    primary = "security_realized" if ctx.model_id is None else "security_state"
    tally = fchecks.Tally()
    out: list[fchecks.Condition] = []

    refits: dict[int, Any] = {}
    for o in art.files("security_param"):
        table = pq.read_table(o.abspath)
        out += fchecks.check_finite(
            table, path=o.path, key_columns=KEY_COLUMNS[o.dataset]
        )
        frame = _frame(table)
        out += fchecks.check_params(frame, path=o.path)
        tally.add(o.dataset, frame, primary=primary)
        refits[o.year] = fchecks.refit_index(frame)

    for o in art.files("security_monthend"):
        table = pq.read_table(o.abspath)
        out += fchecks.check_finite(
            table, path=o.path, key_columns=KEY_COLUMNS[o.dataset]
        )
        frame = _frame(table)
        out += fchecks.check_variance_positive(frame, path=o.path)
        out += fchecks.check_term_structure_monthend(frame, path=o.path)
        tally.add(o.dataset, frame, primary=primary)

    carry: dict = {}
    for o in art.files("security_state"):
        table = pq.read_table(o.abspath)
        out += fchecks.check_finite(
            table, path=o.path, key_columns=KEY_COLUMNS[o.dataset]
        )
        frame = _frame(table)
        out += fchecks.check_variance_positive(frame, path=o.path)
        out += fchecks.check_term_structure_state(frame, path=o.path)
        near = [refits[y] for y in (o.year - 1, o.year) if y in refits]
        index = pd.concat(near) if near else None
        found, unknown = fchecks.check_training_end(
            frame, path=o.path, series=ctx.series, refits=index
        )
        out += found
        tally.refits_outside_run += unknown
        if ctx.ewma_lambda is not None and ctx.ewma_series:
            found, carry = fchecks.check_ewma_floor(
                frame,
                path=o.path,
                series=ctx.ewma_series,
                lam=ctx.ewma_lambda,
                origins=art.origins,
                carry=carry,
            )
            out += found
        tally.add(o.dataset, frame, primary=primary, series=ctx.series)

    for o in art.files("security_realized"):
        table = pq.read_table(o.abspath)
        out += fchecks.check_finite(
            table, path=o.path, key_columns=KEY_COLUMNS[o.dataset]
        )
        tally.add(o.dataset, _frame(table), primary=primary)

    out += fchecks.check_manifest_rows(art.manifest, tally, primary=primary)
    return out, tally


def _not_checked(art: Artifact, ctx: _Context) -> dict:
    notes = dict(fchecks.NOT_CHECKED)
    if ctx.model_id is not None and ctx.ewma_series and ctx.ewma_lambda is None:
        notes["forecast_ewma_floor"] = (
            f"model {ctx.label}'s configuration names no single ewma_lambda"
        )
    return notes


# ---------------------------------------------------------------------------
# Provenance (ADR 0040 §3)
# ---------------------------------------------------------------------------
def next_open(session: date) -> datetime:
    """09:30 in New York on ``session``, as an aware time."""
    return datetime.combine(session, OPEN, tzinfo=NEW_YORK)


def assign_provenance(
    origins: list[date],
    *,
    run_type: str,
    claimed: str,
    promoted_at: datetime,
    sessions: list[date],
) -> tuple[list[tuple[date, str]], list[date]]:
    """Each origin's provenance by ADR 0040 §3, and the origins whose live claim
    failed.

    A row is live when its run is daily, claims live, and is promoted before the
    open of the session after its origin; every other row is backfilled. An origin
    whose next session the calendar does not hold yet cannot be shown to be in time,
    so it is backfilled too. A backfilled claim is never upgraded.
    """
    ordered = sorted(sessions)
    out, downgraded = [], []
    for origin in origins:
        if run_type != "daily" or claimed != "live":
            out.append((origin, "backfilled"))
            continue
        nxt = next((s for s in ordered if s > origin), None)
        if nxt is not None and promoted_at < next_open(nxt):
            out.append((origin, "live"))
        else:
            out.append((origin, "backfilled"))
            downgraded.append(origin)
    return out, downgraded


def run_provenance(per_origin: list[tuple[date, str]]) -> str:
    """The run's provenance: live or backfilled when every origin is, else mixed."""
    kinds = {p for _, p in per_origin}
    return kinds.pop() if len(kinds) == 1 else "mixed"


def _provenance(db, art: Artifact, promoted_at: datetime):
    sessions = repo.forecast_sessions(
        db, art.date_from, art.date_to + timedelta(days=NEXT_SESSION_DAYS), CALENDAR
    )
    return assign_provenance(
        art.origins,
        run_type=art.run_type,
        claimed=art.manifest["provenance"],
        promoted_at=promoted_at,
        sessions=sessions,
    )


# ---------------------------------------------------------------------------
# Promotion
# ---------------------------------------------------------------------------
def _store_files(art: Artifact, ctx: _Context) -> list[tuple[Any, str]]:
    out = []
    for o in art.outputs:
        if o.dataset in MODEL_DATASETS:
            out.append((o, model_path(o.dataset, ctx.model_id, o.year, o.basename)))
        else:
            out.append((o, realized_path(o.dataset, o.year, o.basename)))
    return out


def _ts(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _promote(
    db,
    art: Artifact,
    ctx: _Context,
    files,
    tally: fchecks.Tally,
    ingestion_run_id: int,
    now: Optional[datetime],
) -> dict:
    db.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (LOCK,))
    # The promotion time is read once the lock is held: a load that waited for
    # another is promoted when it gets the lock, not when it asked for it.
    promoted_at = now or db.fetchval("SELECT clock_timestamp()")
    per_origin, downgraded = _provenance(db, art, promoted_at)
    m = art.manifest
    run = {
        "run_id": art.run_id,
        "run_type": art.run_type,
        "claimed_provenance": m["provenance"],
        "provenance": run_provenance(per_origin),
        "date_from": art.date_from,
        "date_to": art.date_to,
        "norn_version": m["code"]["norn_version"],
        "norn_git_sha": m["code"]["norn_git_sha"],
        "arch_version": m["code"]["arch_version"],
        "config_hash": None if m["model"] is None else m["model"]["config_hash"],
        "inputs": m["inputs"],
        "manifest": m,
        "artifact_sha256": art.manifest_sha256,
        "row_counts": {
            "outputs": {o.path: o.row_count for o in art.outputs},
            "files": tally.as_counts(),
            "refused": m["counts"]["refused"],
            "pending": m["counts"]["pending"],
        },
        "host": m["host"],
        "started_at": _ts(m["started_at"]),
        "finished_at": _ts(m["finished_at"]),
        "loaded_at": promoted_at,
        "ingestion_run_id": ingestion_run_id,
    }
    partitions = [
        {
            "dataset": o.dataset,
            "model_id": ctx.model_id if o.dataset in MODEL_DATASETS else None,
            "year": o.year,
            "path": rel,
            "sha256": o.sha256,
            "row_count": o.row_count,
            "date_from": o.date_from,
            "date_to": o.date_to,
            "columns": [{"name": n, "type": t, "encoding": e} for n, t, e in o.columns],
        }
        for o, rel in files
    ]
    promoted = repo.promote_forecast_run(
        db,
        run=run,
        model_id=ctx.model_id,
        origins=per_origin,
        partitions=partitions,
    )
    promoted["provenance"] = run["provenance"]
    promoted["per_origin"] = per_origin
    promoted["downgraded"] = downgraded
    return promoted


def _origin_counts(per_origin: list[tuple[date, str]]) -> dict:
    out = {"live": 0, "backfilled": 0}
    for _, p in per_origin:
        out[p] += 1
    return out


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
def _finish_renames(db, store: Store, run_id: str) -> int:
    """Publish whatever of an already promoted run is still in staging."""
    done = 0
    for p in repo.forecast_partitions(db):
        if p["run_id"] != run_id or p["removed_at"] is not None:
            continue
        if store.publish(run_id, p["path"], p["sha256"]) == "published":
            done += 1
    store.finish(run_id)
    return done


def _downgrade_note(downgraded: list[date]) -> str:
    if not downgraded:
        return ""
    return (
        f"; norn claimed live, but {len(downgraded)} origin(s) were promoted after "
        f"the next open and are stored backfilled (first {downgraded[0]})"
    )


def load_artifact(
    dsn: str,
    store: Store,
    directory: Path | str,
    *,
    dry_run: bool = False,
    now: Optional[datetime] = None,
) -> LoadResult:
    """``fafnir forecast load``: validate, stage, check and promote one artifact.

    ``now`` fixes the promotion time the live rule reads (tests); by default it is
    the database's clock once the load's lock is held.
    """
    try:
        art = open_artifact(directory)
    except ArtifactInvalid as exc:
        return LoadResult("invalid", EXIT_INVALID, message=str(exc))
    result = LoadResult(
        "error",
        EXIT_ERROR,
        run_id=art.run_id,
        model=art.label or "realized",
        run_type=art.run_type,
    )

    with Database(dsn) as db:
        existing = repo.forecast_run(db, art.run_id)
        if existing is not None:
            if existing["artifact_sha256"] != art.manifest_sha256:
                result.status, result.exit_code = "invalid", EXIT_INVALID
                result.message = (
                    f"run {art.run_id} is already loaded from a different manifest "
                    f"(sha256 {existing['artifact_sha256']}); a run is immutable, and "
                    "a different result is a different run"
                )
                return result
            result.status, result.exit_code = "already_loaded", EXIT_OK
            result.provenance = existing["provenance"]
            if not dry_run:
                result.published = _finish_renames(db, store, art.run_id)
            result.message = f"run {art.run_id} is already loaded" + (
                f"; finished {result.published} rename(s)" if result.published else ""
            )
            return result
        try:
            ctx = _validate_registry(db, art)
        except ArtifactInvalid as exc:
            result.status, result.exit_code = "invalid", EXIT_INVALID
            result.message = str(exc)
            return result

        conditions, tally = run_checks(art, ctx)
        result.conditions = [c.as_dict() for c in conditions]
        result.not_checked = _not_checked(art, ctx)
        errors = [c for c in conditions if c.severity == "error"]
        if dry_run:
            at = now or db.fetchval("SELECT clock_timestamp()")
            per_origin, downgraded = _provenance(db, art, at)
            result.status = "dry_run"
            result.exit_code = EXIT_CHECK if errors else EXIT_OK
            result.provenance = run_provenance(per_origin)
            result.origins = _origin_counts(per_origin)
            result.downgraded = downgraded
            result.counts = tally.as_counts()
            result.message = (
                f"would refuse run {art.run_id}: {len(errors)} structural error(s)"
                if errors
                else f"would load run {art.run_id} as {result.provenance} if "
                "promoted now" + _downgrade_note(downgraded)
            )
            db.rollback()
            return result

        params = {
            "run_id": art.run_id,
            "model": result.model,
            "run_type": art.run_type,
            "artifact": str(art.root),
        }
        try:
            with RunLog(
                db,
                source="norn",
                endpoint="forecast_load",
                params=params,
                window_from=art.date_from,
                window_to=art.date_to,
            ) as log:
                result.ingestion_run_id = log.run_id
                if errors:
                    params["conditions"] = result.conditions[:50]
                    raise ChecksFailed(conditions)
                files = _store_files(art, ctx)
                store.stage(
                    art.run_id,
                    [StagedFile(o.abspath, rel, o.sha256) for o, rel in files],
                )
                try:
                    promoted = _promote(db, art, ctx, files, tally, log.run_id, now)
                    db.commit()
                except BaseException:
                    db.rollback()
                    store.discard_staging(art.run_id)
                    raise
                result.provenance = promoted["provenance"]
                result.origins = _origin_counts(promoted["per_origin"])
                result.downgraded = promoted["downgraded"]
                result.counts = {
                    **promoted["counts"],
                    "rows": sum(o.row_count for o in art.outputs),
                }
                result.designation = {
                    "reasons": promoted["reasons"],
                    "kept_live": len(promoted["kept_live"]),
                    "replaced": promoted["replaced"],
                }
                result.superseded = promoted["superseded"]
                for o, rel in files:
                    if store.publish(art.run_id, rel, o.sha256) == "published":
                        result.published += 1
                store.finish(art.run_id)
                log.rows_inserted = result.counts["rows"]
                params.update(
                    provenance=result.provenance,
                    origins=result.origins,
                    downgraded=[str(d) for d in result.downgraded],
                    designation=result.designation,
                    superseded=result.superseded,
                )
        except ChecksFailed:
            result.status, result.exit_code = "check_failed", EXIT_CHECK
            result.message = (
                f"run {art.run_id} refused: {len(errors)} structural error(s) on "
                "the staged data; nothing was promoted"
            )
            return result
        except StoreError as exc:
            result.status, result.exit_code = "error", EXIT_ERROR
            result.message = (
                f"{exc}. If the run was committed, `fafnir forecast verify --repair` "
                "finishes its renames."
            )
            return result
        db.commit()
    result.status, result.exit_code = "loaded", EXIT_OK
    designated = result.counts.get("designated", 0)
    result.message = (
        f"loaded run {art.run_id} ({result.model}, {art.run_type}): "
        f"{result.published} file(s) published; provenance {result.provenance}; "
        + (
            "a research run is designated for no origin"
            if art.run_type == "research"
            else f"designated for {designated} of {len(art.origins)} origin(s)"
        )
        + (
            f", {result.designation['kept_live']} kept by an earlier live run"
            if result.designation.get("kept_live")
            else ""
        )
        + (f"; superseded {', '.join(result.superseded)}" if result.superseded else "")
        + _downgrade_note(result.downgraded)
    )
    return result


# ---------------------------------------------------------------------------
# The store against its register
# ---------------------------------------------------------------------------
@dataclass
class VerifyReport:
    problems: list[dict] = field(default_factory=list)
    repaired: list[dict] = field(default_factory=list)
    checked: int = 0

    @property
    def exit_code(self) -> int:
        return EXIT_CHECK if self.problems else EXIT_OK

    def as_dict(self) -> dict:
        return {
            "checked": self.checked,
            "problems": self.problems,
            "repaired": self.repaired,
            "exit_code": self.exit_code,
        }


def verify_store(
    db: Database, store: Store, *, repair: bool = False, deep: bool = True
) -> VerifyReport:
    """``fafnir forecast verify``: every registered file still in the store is
    published with its rows and checksum; a file the register says was removed is
    gone; nothing under the datasets is unregistered; no staging is left over.
    ``repair`` finishes an unfinished rename and removes the staging of runs the
    database never recorded (or whose files are all published); it never deletes a
    published file. The caller commits."""
    import pyarrow.parquet as pq

    report = VerifyReport()
    rows = repo.forecast_partitions(db)
    registered = {r["path"] for r in rows if r["removed_at"] is None}
    by_run: dict[str, list[dict]] = {}
    for r in rows:
        by_run.setdefault(r["run_id"], []).append(r)

    finished: set[str] = set()  # runs whose renames this repair completed
    for r in rows:
        report.checked += 1
        published = store.published(r["path"])
        if r["removed_at"] is not None:
            if published.exists():
                report.problems.append(
                    {
                        "problem": "removed_but_present",
                        "path": r["path"],
                        "run_id": r["run_id"],
                    }
                )
            continue
        if not published.exists():
            staged = store.staged(r["run_id"], r["path"])
            if staged.exists():
                problem = {
                    "problem": "unfinished_rename",
                    "path": r["path"],
                    "run_id": r["run_id"],
                }
                if repair:
                    store.publish(r["run_id"], r["path"], r["sha256"])
                    report.repaired.append(problem)
                    finished.add(r["run_id"])
                else:
                    report.problems.append(problem)
            else:
                report.problems.append(
                    {"problem": "missing", "path": r["path"], "run_id": r["run_id"]}
                )
            continue
        rows_on_disk = pq.ParquetFile(published).metadata.num_rows
        if rows_on_disk != r["row_count"]:
            report.problems.append(
                {
                    "problem": "row_count",
                    "path": r["path"],
                    "registered": r["row_count"],
                    "on_disk": rows_on_disk,
                }
            )
        elif deep and sha256_file(published) != r["sha256"]:
            report.problems.append({"problem": "checksum", "path": r["path"]})

    removed = {r["path"] for r in rows if r["removed_at"] is not None}
    for rel in sorted(store.published_files() - registered - removed):
        report.problems.append({"problem": "unregistered", "path": rel})

    staging = store.staging_runs()
    known = repo.forecast_known_run_ids(db, staging)
    for run_id in staging:
        if run_id in finished:
            store.finish(run_id)  # its renames were just completed above
            continue
        if run_id in known:
            pending = [
                r
                for r in by_run.get(run_id, [])
                if r["removed_at"] is None and not store.published(r["path"]).exists()
            ]
            if pending:
                continue  # an unfinished rename, reported above
        problem = {"problem": "staging_leftover", "run_id": run_id}
        if repair:
            store.discard_staging(run_id)
            report.repaired.append(problem)
        else:
            report.problems.append(problem)
    return report
