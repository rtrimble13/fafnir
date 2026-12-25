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

:func:`verify_store` compares the store with its register, finishes an
interrupted rename and applies retention (ADR 0038 §5); :func:`mirror_backup` keeps
the backup copy by the register (ADR 0038 §6); :func:`promote_model_version` and
:func:`purge_model_version` are the operator's version commands.

The module copies :mod:`fafnir.ingest.factors` and imports nothing of the factor
platform but ``sha256_file`` (ADR 0039 §6; RV14).
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.forecast import checks as fchecks
from fafnir.forecast.artifact import (
    COMPUTE_SMALL_DATASETS,
    KEY_COLUMNS,
    MODEL_DATASETS,
    OTHER_COLUMNS,
    SMALL_DATASETS,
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
    purpose: Optional[str] = None
    scoring: dict = field(default_factory=dict)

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
            "purpose": self.purpose,
            "scoring": self.scoring,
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
    #: Series codes a small table may name, with their ids: the model's, or for
    #: the realized set the registered realized series.
    series_ids: dict[str, int] = field(default_factory=dict)
    #: ``(level, entity_code) -> entity_id`` for the codes the small tables name.
    entities: dict[tuple[str, str], int] = field(default_factory=dict)
    #: The small tables, read once (a few thousand rows a run).
    small: dict[str, Any] = field(default_factory=dict)
    #: Each of the model's series' registered method, by code.
    series_methods: dict[str, str] = field(default_factory=dict)
    #: The covariance gathered into one row per series and origin (the checks
    #: make it; the promotion loads it).
    covariance: Any = None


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
        ctx = _Context(
            None,
            None,
            [],
            [],
            None,
            series_ids={c: r["series_id"] for c, r in known.items()},
        )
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
            series_ids={s["code"]: s["series_id"] for s in series},
            series_methods={s["code"]: s["method"] for s in series},
        )
        _validate_scored_runs(db, art)

    securities: set[int] = set()
    for out in art.outputs:
        if "security_id" in out.column_names:
            securities |= _distinct(out.abspath, "security_id")
    unknown = sorted(securities - repo.existing_security_ids(db, sorted(securities)))
    if unknown:
        raise ArtifactInvalid(
            f"{len(unknown)} security_id(s) that are not in core.security, "
            f"first {unknown[0]}"
        )
    _validate_small_tables(db, art, ctx)
    return ctx


def _validate_scored_runs(db: Database, art: Artifact) -> None:
    """Each run the artifact names (``norn_run``) is loaded, from the manifest it
    names, and stored under the provenance it was read as, unless the loaded run is
    mixed (contract 1's amendment of 2026-12-16; norn invariant 6). A score run's are
    runs of its own model, whose forecasts it scored. A compute run's are the runs its
    forecasts were made from, of other models: a return model reads a volatility
    run's variance and a CMA run's equity premium (the amendment of 2026-12-25)."""
    named = [i for i in art.manifest["inputs"] if i.get("read") == "norn_run"]
    loaded = repo.forecast_scored_runs(db, [r["run_id"] for r in named])
    model = art.manifest["model"]
    mine = (model["name"], model["version"], model["config_hash"])
    scores = art.purpose is not None
    for r in named:
        where = f"inputs: norn_run {r['run_id']}"
        row = loaded.get(r["run_id"])
        if row is None:
            raise ArtifactInvalid(
                f"{where} is not loaded: load the runs this run "
                f"{'scored' if scores else 'read'} before it"
            )
        if row["artifact_sha256"] != r["manifest_sha256"]:
            raise ArtifactInvalid(
                f"{where}: manifest sha256 {r['manifest_sha256']} is not the loaded "
                f"run's {row['artifact_sha256']}"
            )
        theirs = (r["model"]["name"], r["model"]["version"], r["model"]["config_hash"])
        if theirs != (row["name"], row["version"], row["config_hash"]):
            raise ArtifactInvalid(
                f"{where}: model {theirs[0]}@{theirs[1]} ({theirs[2][:12]}) is not "
                f"the loaded run's {row['name']}@{row['version']}"
            )
        if scores and theirs != mine:
            raise ArtifactInvalid(
                f"{where}: a run of {theirs[0]}@{theirs[1]}, not of this run's model "
                f"{mine[0]}@{mine[1]}"
            )
        if row["provenance"] != "mixed" and row["provenance"] != r["provenance"]:
            raise ArtifactInvalid(
                f"{where}: read as {r['provenance']}, but the run is stored "
                f"{row['provenance']}"
            )


#: The levels a small table's row may name an entity of, and those it may not yet.
ENTITY_LEVELS = ("security", "aggregate", "asset_class")


def _validate_small_tables(db: Database, art: Artifact, ctx: _Context) -> None:
    """Read the small tables once; every series code they name is one of the
    model's (or a registered realized series), and every entity code an
    aggregate, asset class or security fafnir holds. A factor-level row waits on
    Phase B (VM-B1)."""
    import pyarrow.parquet as pq

    for o in art.outputs:
        if o.dataset in SMALL_DATASETS:
            ctx.small[o.dataset] = pq.read_table(o.abspath)
    whose = ctx.label or "the realized set"
    compute = sorted(set(ctx.small) & set(COMPUTE_SMALL_DATASETS))
    if compute and ctx.model_id is None:
        raise ArtifactInvalid(
            f"{compute[0]}.parquet: a model's output, and the run names no model"
        )
    wanted: dict[str, set[str]] = {}
    for dataset in (
        "aggregate_target",
        "accuracy",
        "diagnostic",
        *COMPUTE_SMALL_DATASETS,
    ):
        table = ctx.small.get(dataset)
        if table is None:
            continue
        if "series_code" in table.column_names:
            codes = {c for c in table.column("series_code").to_pylist() if c}
            unknown = sorted(codes - set(ctx.series_ids))
            if unknown:
                raise ArtifactInvalid(
                    f"{dataset}.parquet: series {unknown[0]!r} is not one of "
                    f"{whose}'s"
                )
        if "level" not in table.column_names:
            # A CMA table names asset classes alone, by their codes.
            for column in ("asset_class_code", "row_class_code", "col_class_code"):
                if column in table.column_names:
                    wanted.setdefault("asset_class", set()).update(
                        c for c in table.column(column).to_pylist() if c is not None
                    )
            continue
        levels = table.column("level").to_pylist()
        entities = table.column("entity_code").to_pylist()
        allowed = (
            ("aggregate", "asset_class")
            if dataset in ("aggregate_target", "aggregate_forecast")
            else (ENTITY_LEVELS)
        )
        for level, code in zip(levels, entities):
            if level is not None and level not in allowed:
                raise ArtifactInvalid(
                    f"{dataset}.parquet: level {level!r} is not one this fafnir "
                    f"loads ({', '.join(allowed)}); factor-level rows wait on VM-B1"
                )
            if code is None:
                continue
            if level is None:
                raise ArtifactInvalid(
                    f"{dataset}.parquet: entity {code!r} names no level"
                )
            wanted.setdefault(level, set()).add(code)
    ctx.entities = repo.forecast_entity_ids(db, wanted)
    missing = sorted(
        (lvl, c)
        for lvl, codes in wanted.items()
        for c in codes
        if (lvl, c) not in ctx.entities
    )
    if missing:
        level, code = missing[0]
        raise ArtifactInvalid(
            f"{len(missing)} entity code(s) fafnir does not hold, first {level} "
            f"{code!r} (an aggregate or asset class comes from norn registry export "
            "and fafnir forecast registry sync)"
        )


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

    primary = _primary(art, ctx)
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

    pending_keys = []
    for o in art.files("security_target"):
        table = pq.read_table(o.abspath)
        out += fchecks.check_finite(
            table, path=o.path, key_columns=KEY_COLUMNS[o.dataset]
        )
        frame = _frame(table)
        out += fchecks.check_targets(frame, path=o.path)
        out += _check_unique(frame, o.dataset, o.path)
        tally.add(o.dataset, frame, primary=primary)
        on = frame["pending"].fillna(False).astype(bool)
        pending_keys.append(frame.loc[on, list(PENDING_KEY)])

    for dataset, table in sorted(ctx.small.items()):
        path = f"{dataset}.parquet"
        out += fchecks.check_finite(table, path=path, key_columns=KEY_COLUMNS[dataset])
        frame = _frame(table)
        out += _check_unique(frame, dataset, path)
        if dataset == "aggregate_target":
            out += fchecks.check_targets(frame, path=path)
            tally.add(dataset, frame, primary=primary)
        elif dataset == "accuracy":
            out += fchecks.check_accuracy(frame, path=path)
        elif dataset == "aggregate_forecast":
            out += fchecks.check_variance_positive(frame, path=path)
            out += fchecks.check_term_structure_monthend(
                frame, path=path, entity=("level", "entity_code")
            )
            tally.add(dataset, frame, primary=primary)
        elif dataset == "cma":
            out += fchecks.check_cma(frame, path=path)
        elif dataset == "cma_implied":
            out += fchecks.check_cma_implied(frame, path=path)
        elif dataset == "asset_class_covariance":
            ctx.covariance, found = fchecks.gather_covariance(
                frame, ctx.series_methods, path=path
            )
            out += found
            out += fchecks.check_covariance_psd(ctx.covariance, path=path)
    if pending_keys or "pending_target" in ctx.small:
        targets = (
            pd.concat(pending_keys)
            if pending_keys
            else pd.DataFrame(columns=list(PENDING_KEY))
        )
        register = (
            _frame(ctx.small["pending_target"])
            if "pending_target" in ctx.small
            else pd.DataFrame(columns=list(PENDING_KEY))
        )
        out += fchecks.check_pending_register(
            targets, register, path="pending_target.parquet"
        )

    out += fchecks.check_manifest_rows(art.manifest, tally, primary=primary)
    return out, tally


#: A security target's key, and the pending register's.
PENDING_KEY = ("security_id", "origin_date", "horizon_sessions")

#: The key a scoring output's rows are unique on (norn's datasets.py), the
#: register's and the tables' keys.
UNIQUE_KEY = {
    "security_target": PENDING_KEY,
    "pending_target": PENDING_KEY,
    "aggregate_target": ("level", "entity_code", "origin_date", "horizon_sessions"),
    "accuracy": (
        "series_code",
        "horizon_sessions",
        "level",
        "entity_code",
        "slice",
        "origin_month",
        "measure",
        "provenance",
    ),
    "diagnostic": (
        "series_code",
        "origin_date",
        "scope",
        "name",
        "level",
        "entity_code",
    ),
    "aggregate_forecast": (
        "series_code",
        "level",
        "entity_code",
        "origin_date",
        "horizon_sessions",
    ),
    "cma": (
        "series_code",
        "asset_class_code",
        "origin_date",
        "horizon_sessions",
        "statistic",
    ),
    "cma_implied": ("series_code", "asset_class_code", "origin_date"),
    "asset_class_covariance": ("series_code", "origin_date", "position"),
}


def _primary(art: Artifact, ctx: _Context) -> Optional[str]:
    """The dataset whose rows per origin the manifest's universe counts: the
    state (a model's compute run), the realized set, or a score run's targets. A
    model's score run has none."""
    if art.purpose is not None:
        return None if ctx.model_id is not None else "security_target"
    if ctx.model_id is not None and not art.files("security_state"):
        # A CMA model's run: its universe is the classes present, which the files
        # cannot show (NOT_CHECKED).
        return None
    return "security_realized" if ctx.model_id is None else "security_state"


def _check_unique(frame, dataset: str, path: str) -> list[fchecks.Condition]:
    """Rows unique on the dataset's key, nulls equal: a table's natural key, and
    a duplicate would make the load's replacement ambiguous."""
    key = list(UNIQUE_KEY.get(dataset, ()))
    if not key:
        return []
    dup = frame[frame.duplicated(subset=key, keep=False)]
    if not len(dup):
        return []
    return [
        fchecks.Condition(
            (
                "forecast_accuracy"
                if dataset in ("accuracy", "diagnostic")
                else (
                    "forecast_manifest_rows"
                    if dataset in COMPUTE_SMALL_DATASETS
                    else "forecast_targets"
                )
            ),
            "error",
            {"path": path, "rule": f"rows are unique on {', '.join(key)}"},
            {"rows": len(dup), "examples": fchecks._examples(dup, key)},
        )
    ]


def _not_checked(art: Artifact, ctx: _Context) -> dict:
    notes = dict(fchecks.NOT_CHECKED)
    if art.purpose is not None:
        notes.update(fchecks.NOT_CHECKED_SCORE)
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
    """The security-level files and their store paths; a small table is loaded
    into its table, not stored."""
    out = []
    for o in art.outputs:
        if o.dataset in SMALL_DATASETS:
            continue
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
    if art.purpose is not None:
        promoted = repo.promote_forecast_score_run(
            db,
            run=run,
            model_id=ctx.model_id,
            purpose=art.purpose,
            partitions=partitions,
            **_score_rows(db, art, ctx),
        )
    else:
        promoted = repo.promote_forecast_run(
            db,
            run=run,
            model_id=ctx.model_id,
            origins=per_origin,
            partitions=partitions,
            diagnostics=_diagnostic_rows(ctx),
            small=_compute_small_rows(ctx),
        )
    promoted["provenance"] = run["provenance"]
    promoted["per_origin"] = per_origin
    promoted["downgraded"] = downgraded
    return promoted


def _rows(table, columns: tuple[str, ...]) -> list[dict]:
    present = [c for c in columns if c in table.column_names]
    rows = table.select(present).to_pylist()
    for r in rows:
        for c in columns:
            r.setdefault(c, None)
    return rows


def _null(value: Any) -> Any:
    """A figure pandas holds as NaN where it has none (EWMA's shrinkage) as the
    null the table states it with."""
    return None if isinstance(value, float) and value != value else value


def _compute_small_rows(ctx: _Context) -> dict[str, list[tuple]]:
    """A compute run's small tables as ``forecast.<table>`` rows, codes resolved
    to ids, in :data:`repo.FORECAST_SMALL_COLUMNS`' order. The promotion keeps
    the designated origins' rows."""
    series = ctx.series_ids

    def cls(code: str) -> int:
        return ctx.entities[("asset_class", code)]

    out: dict[str, list[tuple]] = {}
    table = ctx.small.get("aggregate_forecast")
    if table is not None:
        out["aggregate_forecast"] = [
            (
                series[r["series_code"]],
                r["level"],
                ctx.entities[(r["level"], r["entity_code"])],
                r["origin_date"],
                r["horizon_sessions"],
                r["variance"],
                r["long_run_variance"],
                r["blend_weight"],
                r["input_dq"],
                r["flags"],
            )
            for r in _rows(
                table,
                KEY_COLUMNS["aggregate_forecast"] + OTHER_COLUMNS["aggregate_forecast"],
            )
        ]
    table = ctx.small.get("cma")
    if table is not None:
        out["cma"] = [
            (
                series[r["series_code"]],
                cls(r["asset_class_code"]),
                r["origin_date"],
                r["horizon_sessions"],
                r["statistic"],
                r["value"],
                r["assumptions"],
            )
            for r in _rows(table, KEY_COLUMNS["cma"])
        ]
    table = ctx.small.get("cma_implied")
    if table is not None:
        out["cma_implied"] = [
            (
                series[r["series_code"]],
                cls(r["asset_class_code"]),
                r["origin_date"],
                r["reference_weight"],
                r["in_matrix"],
                r["weight"],
                r["implied_excess"],
                r["delta"],
            )
            for r in _rows(
                table, KEY_COLUMNS["cma_implied"] + OTHER_COLUMNS["cma_implied"]
            )
        ]
    if ctx.covariance is not None:
        out["asset_class_covariance"] = [
            (
                series[r["series_code"]],
                r["method"],
                r["origin_date"],
                r["n_classes"],
                [cls(c) for c in r["classes"]],
                r["packed_upper"],
                r["n_months"],
                _null(r["shrinkage"]),
                r["psd_min_eig"],
            )
            for r in ctx.covariance.to_dict("records")
        ]
    return out


def _resolved(db, art: Artifact) -> list[tuple]:
    """The registered pending keys this run's targets score: a non-pending
    security target of a key the register holds open (ADR 0040 §8). Only the
    securities with an open key are read from the files."""
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    files = art.files("security_target")
    if not files:
        return []
    securities: set[int] = set()
    lo, hi = min(o.date_from for o in files), max(o.date_to for o in files)
    for o in files:
        securities |= _distinct(o.abspath, "security_id")
    open_keys = repo.forecast_open_pending(db, sorted(securities), lo, hi)
    if not open_keys:
        return []
    wanted = pa.array(sorted({k[0] for k in open_keys}), pa.int64())
    out = []
    for o in files:
        table = pq.read_table(o.abspath, columns=list(PENDING_KEY) + ["pending"])
        table = table.filter(
            pc.and_(
                pc.is_in(table.column("security_id"), value_set=wanted),
                pc.invert(table.column("pending")),
            )
        )
        for r in table.select(list(PENDING_KEY)).to_pylist():
            key = (r["security_id"], r["origin_date"], r["horizon_sessions"])
            if key in open_keys:
                out.append(key)
    return sorted(out)


def _score_rows(db, art: Artifact, ctx: _Context) -> dict:
    """A score run's small tables as the rows
    :func:`fafnir.db.repository.promote_forecast_score_run` takes, codes turned
    into ids, and the pending keys its targets resolve."""
    small = ctx.small

    def entity(level, code):
        return None if code is None else ctx.entities[(level, code)]

    def series(code):
        return None if code is None else ctx.series_ids[code]

    pending = [
        (
            r["security_id"],
            r["origin_date"],
            r["horizon_sessions"],
            r["delisting_date"],
            r["reason"],
        )
        for r in (
            _rows(small["pending_target"], KEY_COLUMNS["pending_target"])
            if "pending_target" in small
            else []
        )
    ]
    aggregates = [
        (
            r["level"],
            entity(r["level"], r["entity_code"]),
            r["origin_date"],
            r["horizon_sessions"],
            r["matured_on"],
            r["realized_log_return"],
            r["realized_variance"],
            r["pending"],
            r["pending_reason"],
            r["n_members"],
            r["n_members_pending"],
        )
        for r in (
            _rows(
                small["aggregate_target"],
                KEY_COLUMNS["aggregate_target"] + OTHER_COLUMNS["aggregate_target"],
            )
            if "aggregate_target" in small
            else []
        )
    ]
    accuracy = [
        (
            series(r["series_code"]),
            r["horizon_sessions"],
            r["level"],
            entity(r["level"], r["entity_code"]),
            r["slice"],
            r["origin_month"],
            r["measure"],
            r["provenance"],
            r["value"],
            r["n"],
            r["n_pending"],
            r["n_refused"],
            r["n_flagged_input"],
            r["complete_through"],
        )
        for r in (
            _rows(
                small["accuracy"], KEY_COLUMNS["accuracy"] + OTHER_COLUMNS["accuracy"]
            )
            if "accuracy" in small
            else []
        )
    ]
    return {
        "pending": pending,
        "resolved": _resolved(db, art),
        "aggregate_targets": aggregates,
        "accuracy": accuracy,
        "diagnostics": _diagnostic_rows(ctx),
    }


def _diagnostic_rows(ctx: _Context) -> list[tuple]:
    """A run's diagnostics as ``forecast.diagnostic`` rows (series_id, origin_date,
    scope, name, level, entity_id, value, threshold, breached)."""
    if "diagnostic" not in ctx.small:
        return []
    columns = KEY_COLUMNS["diagnostic"] + OTHER_COLUMNS["diagnostic"]
    return [
        (
            None if r["series_code"] is None else ctx.series_ids[r["series_code"]],
            r["origin_date"],
            r["scope"],
            r["name"],
            r["level"],
            (
                None
                if r["entity_code"] is None
                else ctx.entities[(r["level"], r["entity_code"])]
            ),
            r["value"],
            r["threshold"],
            r["breached"],
        )
        for r in _rows(ctx.small["diagnostic"], columns)
    ]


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


def _score_message(art: Artifact, result: LoadResult) -> str:
    sc = result.scoring
    acc = sc["accuracy"]
    parts = [
        f"loaded {art.purpose} run {art.run_id} ({result.model}, {art.run_type}): "
        "a score run is designated for no origin"
    ]
    if art.model is None:
        parts.append(
            f"{result.published} target file(s) published; "
            f"{sc['pending_registered']} pending target(s) registered, "
            f"{sc['pending_resolved']} resolved"
        )
        if sc["aggregate_target"]:
            parts.append(f"{sc['aggregate_target']} aggregate target(s) stored")
        if sc["retired"]:
            parts.append(f"{len(sc['retired'])} earlier target file(s) retired")
    else:
        parts.append(
            f"accuracy {acc['inserted']} new, {acc['replaced']} replaced"
            + (f", {acc['kept']} kept (computed later)" if acc["kept"] else "")
        )
    if sc["diagnostic"]:
        parts.append(f"{sc['diagnostic']} diagnostic(s), {sc['breached']} breached")
    if result.superseded:
        parts.append(f"superseded {', '.join(result.superseded)}")
    return "; ".join(parts)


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
        purpose=art.purpose,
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
                if art.purpose is not None:
                    result.scoring = {
                        k: promoted["counts"][k]
                        for k in (
                            "pending_registered",
                            "pending_resolved",
                            "aggregate_target",
                            "accuracy",
                            "diagnostic",
                            "breached",
                        )
                    }
                    result.scoring["retired"] = promoted["retired"]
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
    if art.purpose is not None:
        result.message = _score_message(art, result)
        return result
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
# The pending register (ADR 0040 §8)
# ---------------------------------------------------------------------------
@dataclass
class PendingStatus:
    """The pending register as ``fafnir forecast status`` reports it.

    ``resolvable`` counts the open pending targets whose delisting return ``duk
    factor specific`` now serves: a ``return_imputed`` row with a return, dated
    after the target's ``delisting_date`` (the last bar), as norn's scoring reads
    it (norn ``universe.pending_inputs``). None when the read could not be made
    (no production factor model, no factor store), with the reason in ``note``:
    never a zero in place of a count.
    """

    pending: int
    resolved: int
    resolvable: Optional[int]
    by_reason: dict
    oldest_delisting: Optional[date]
    fu_run_ids: list[str] = field(default_factory=list)
    note: str = ""

    def as_dict(self) -> dict:
        return {
            "pending": self.pending,
            "resolved": self.resolved,
            "resolvable": self.resolvable,
            "by_reason": self.by_reason,
            "oldest_delisting": (
                None if self.oldest_delisting is None else str(self.oldest_delisting)
            ),
            "fu_run_ids": self.fu_run_ids,
            "note": self.note,
        }


def resolvable_targets(
    dsn: str, *, today: Optional[date] = None, rows: Optional[list[dict]] = None
) -> tuple[Optional[list[dict]], list[str], str]:
    """The open pending targets whose delisting return ``duk factor specific`` now
    serves: a ``return_imputed`` row with a return, dated after the target's
    ``delisting_date`` (the last bar), as norn's scoring reads it (norn
    ``universe.pending_inputs``). Returns them, the fu runs read, and a note; None
    in place of the list when the read could not be made, never an empty list."""
    from duk.datasource.base import DataSourceError
    from duk.datasource.factors import factor_specific

    if rows is None or today is None:
        with Database(dsn) as db:
            rows = repo.forecast_pending_targets(db) if rows is None else rows
            today = today or db.fetchval("SELECT current_date")
    if not rows:
        return [], [], ""
    start = min(r["delisting_date"] for r in rows) + timedelta(days=1)
    try:
        table, block = factor_specific(
            dsn=dsn,
            security_ids=sorted({r["security_id"] for r in rows}),
            start_date=start,
            end_date=max(today, start),
            delisted_only=True,
        )
    except DataSourceError as exc:
        return None, [], f"resolvable not known: {exc}"
    imputed: dict[int, list[date]] = {}
    for r in table.select(["security_id", "date", "total_return"]).to_pylist():
        if r["total_return"] is not None:
            imputed.setdefault(int(r["security_id"]), []).append(r["date"])
    found = [
        r
        for r in rows
        if any(d > r["delisting_date"] for d in imputed.get(r["security_id"], ()))
    ]
    return found, list(block.get("run_ids", [])), ""


def pending_status(dsn: str, *, today: Optional[date] = None) -> PendingStatus:
    """The open pending targets, the resolved ones, and how many of the open ones
    a rescoring run (``norn score --rescore-pending``) would now resolve."""
    with Database(dsn) as db:
        rows = repo.forecast_pending_targets(db)
        resolved = repo.forecast_pending_resolved_count(db)
        today = today or db.fetchval("SELECT current_date")
    by_reason: dict[str, int] = {}
    for r in rows:
        by_reason[r["reason"]] = by_reason.get(r["reason"], 0) + 1
    status = PendingStatus(
        pending=len(rows),
        resolved=resolved,
        resolvable=0 if not rows else None,
        by_reason=dict(sorted(by_reason.items())),
        oldest_delisting=min((r["delisting_date"] for r in rows), default=None),
    )
    if not rows:
        return status
    found, runs, note = resolvable_targets(dsn, today=today, rows=rows)
    if found is None:
        status.note = note
        return status
    status.resolvable = len(found)
    status.fu_run_ids = runs
    return status


# ---------------------------------------------------------------------------
# The store against its register, and retention (ADR 0038 §5)
# ---------------------------------------------------------------------------
#: Days a superseded run's security-level files, and a loaded run's artifact
#: directory, are kept when the configuration does not say (ADR 0038 §5).
SUPERSEDED_RETENTION_DAYS = 30
#: Days after its last origin a model run's artifact is kept for ``norn score``,
#: which reads forecasts from artifacts (ADR 0038 §5, amended): the 63 sessions of
#: the longest horizon scored (about 91 days), the month scored whole (31), and the
#: refits the month's first origins use under the fallback rule's three months of a
#: fit's age (:data:`SCORE_LOOKBACK_DAYS`), with room for missed nights.
SCORE_KEEP_DAYS = 270
#: How far before the first origin of a month scored the runs holding its refits
#: can lie: the fallback rule's three months (``fallback_max_age_months``) plus one.
SCORE_LOOKBACK_DAYS = 124

#: A run artifact directory's name: the run id (ADR 0039 §1).
_RUN_DIR = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@dataclass
class VerifyReport:
    problems: list[dict] = field(default_factory=list)
    repaired: list[dict] = field(default_factory=list)
    pruned: list[dict] = field(default_factory=list)
    checked: int = 0
    backup: Optional["BackupReport"] = None

    @property
    def exit_code(self) -> int:
        failed = self.problems or (self.backup is not None and self.backup.problems)
        return EXIT_CHECK if failed else EXIT_OK

    def as_dict(self) -> dict:
        out = {
            "checked": self.checked,
            "problems": self.problems,
            "repaired": self.repaired,
            "pruned": self.pruned,
            "exit_code": self.exit_code,
        }
        if self.backup is not None:
            out["backup"] = self.backup.as_dict()
        return out


def _now(db: Database, now: Optional[datetime]) -> datetime:
    return now or db.fetchval("SELECT clock_timestamp()")


def verify_store(
    db: Database,
    store: Store,
    *,
    repair: bool = False,
    deep: bool = True,
    prune_superseded: bool = False,
    retention_days: int = SUPERSEDED_RETENTION_DAYS,
    artifact_dir: Optional[Path] = None,
    artifact_retention_days: Optional[int] = None,
    score_keep_days: int = SCORE_KEEP_DAYS,
    now: Optional[datetime] = None,
) -> VerifyReport:
    """``fafnir forecast verify``: every registered file still in the store is
    published with its rows and checksum; a file the register says was removed is
    gone; nothing under the datasets is unregistered; no staging is left over.

    ``repair`` finishes an unfinished rename, finishes a removal a crash left (a
    file whose row already says it was removed) and removes the staging of runs the
    database never recorded (or whose files are all published); it never deletes a
    file the register still names.

    ``prune_superseded`` applies ADR 0038 §5: the files of runs superseded more than
    ``retention_days`` ago are removed from the store and their rows get
    ``removed_at`` (the rows, and the runs, stay); with an ``artifact_dir``, run
    artifact directories loaded more than ``artifact_retention_days`` ago are
    deleted. A prune commits its rows before it deletes any file, so a crash leaves
    a removal ``--repair`` finishes, never a registered file that is gone. The
    caller commits the rest.
    """
    import pyarrow.parquet as pq

    report = VerifyReport()
    if prune_superseded:
        report.pruned.extend(
            _prune_superseded(db, store, retention_days, _now(db, now))
        )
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
                problem = {
                    "problem": "removed_but_present",
                    "path": r["path"],
                    "run_id": r["run_id"],
                }
                if repair:
                    store.remove(r["path"])
                    report.repaired.append(problem)
                else:
                    report.problems.append(problem)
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

    if (
        prune_superseded
        and artifact_dir is not None
        and artifact_retention_days is not None
    ):
        report.pruned.extend(
            _prune_artifacts(
                db,
                Path(artifact_dir),
                artifact_retention_days,
                _now(db, now),
                score_keep_days=score_keep_days,
            )
        )
    return report


def _prune_superseded(
    db: Database, store: Store, days: int, now: datetime
) -> list[dict]:
    """Remove the files of runs superseded more than ``days`` before ``now``
    (ADR 0038 §5): mark the rows removed and commit, then delete the files."""
    cutoff = now - timedelta(days=days)
    db.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (LOCK,))
    due = [
        r
        for r in repo.forecast_partitions(db)
        if r["removed_at"] is None
        and r["run_status"] == "superseded"
        and r["superseded_at"] is not None
        and r["superseded_at"] < cutoff
    ]
    if not due:
        return []
    repo.forecast_mark_removed(db, [r["partition_id"] for r in due], now)
    db.commit()
    for r in due:
        store.remove(r["path"])
    return [
        {"path": r["path"], "run_id": r["run_id"], "superseded_at": r["superseded_at"]}
        for r in due
    ]


def _prune_artifacts(
    db,
    artifact_dir: Path,
    days: int,
    now: datetime,
    *,
    score_keep_days: int = SCORE_KEEP_DAYS,
) -> list[dict]:
    """Delete run artifact directories whose run was loaded more than ``days``
    before ``now`` (ADR 0038 §5) and that ``norn score`` will not read again (its
    amendment of 2026-12-17): a model run whose last origin is within
    ``score_keep_days`` of ``now``, or whose origins reach the months an open
    pending target's rescoring scores, is kept. Only a directory named for a run the
    database holds, with a manifest, is a candidate: one fafnir never loaded is left
    for the operator, whatever its age."""
    if not artifact_dir.is_dir():
        return []
    candidates = [
        p
        for p in artifact_dir.iterdir()
        if p.is_dir() and _RUN_DIR.match(p.name) and (p / "manifest.json").is_file()
    ]
    loaded = repo.forecast_runs_loaded_at(db, [p.name for p in candidates])
    cutoff = now - timedelta(days=days)
    scored = repo.forecast_runs_still_scored(
        db,
        [p.name for p in candidates],
        (now - timedelta(days=score_keep_days)).date(),
        SCORE_LOOKBACK_DAYS,
    )
    out = []
    for p in sorted(candidates):
        at = loaded.get(p.name)
        if at is not None and at < cutoff and p.name not in scored:
            shutil.rmtree(p)
            out.append({"artifact": str(p), "run_id": p.name, "loaded_at": at})
    return out


# ---------------------------------------------------------------------------
# The backup mirror (ADR 0038 §6)
# ---------------------------------------------------------------------------
#: Days a file the store removed stays in the backup copy: the dumps' retention,
#: so every dump still kept can be restored with its files.
BACKUP_RETAIN_DAYS = 14

#: The backup copy's log of what it deleted, one JSON file a day.
BACKUP_REMOVED_DIR = "removed"


@dataclass
class BackupReport:
    root: str
    copied: list[str] = field(default_factory=list)
    checked: int = 0
    deleted: list[dict] = field(default_factory=list)
    kept_removed: int = 0
    repaired: list[dict] = field(default_factory=list)
    problems: list[dict] = field(default_factory=list)
    manifest: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "root": self.root,
            "copied": self.copied,
            "checked": self.checked,
            "deleted": self.deleted,
            "kept_removed": self.kept_removed,
            "repaired": self.repaired,
            "problems": self.problems,
            "manifest": self.manifest,
        }


def _copy_verified(src: Path, dest: Path, sha256: str) -> bool:
    """Copy ``src`` to ``dest`` through a hidden partial file, and rename it into
    place only if its checksum is the register's."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.partial"
    shutil.copyfile(src, tmp)
    if sha256_file(tmp) != sha256:
        tmp.unlink()
        return False
    os.replace(tmp, dest)
    return True


def _removal_reason(row: dict, retention_days: int) -> str:
    """Why the store removed a file: ``retention`` when its run had been superseded
    for the retention period by then, ``purge`` otherwise."""
    if (
        row["run_status"] == "superseded"
        and row["superseded_at"] is not None
        and row["superseded_at"] + timedelta(days=retention_days) <= row["removed_at"]
    ):
        return "retention"
    return "purge"


def mirror_backup(
    db: Database,
    store: Store,
    backup_dir: Path,
    *,
    prune: bool = False,
    retain_days: int = BACKUP_RETAIN_DAYS,
    retention_days: int = SUPERSEDED_RETENTION_DAYS,
    deep: bool = True,
    now: Optional[datetime] = None,
) -> BackupReport:
    """Mirror the forecast store into ``backup_dir`` by the register (ADR 0038 §6).

    - A registered file absent from the copy is copied from the store and kept only
      if its sha256 is the register's; present, it is checked by size (against the
      store's file) and, when ``deep``, by sha256 against the register. A copy that
      fails is replaced from the store when the store's file is good, and reported
      otherwise.
    - A registered file missing from the store is reported; its copy, if any, is
      never deleted: the copy exists to bring it back.
    - With ``prune``, a copy of a file the store removed more than ``retain_days``
      ago is deleted, and the deletion written to ``removed/YYYY-MM-DD.json``
      (path, sha256, run, model version, why, when the store removed it). A
      younger one is kept, so every dump still on hand restores with its files.
    - A copy the register has never named is reported, never deleted.

    Staging is never copied. Nothing here writes to the database.
    """
    backup = Store(backup_dir)
    report = BackupReport(root=str(backup_dir))
    now = _now(db, now)
    rows = repo.forecast_partitions(db)
    named = {r["path"] for r in rows}

    for r in rows:
        if r["removed_at"] is not None:
            continue
        report.checked += 1
        src = store.published(r["path"])
        dest = backup.published(r["path"])
        if not src.exists():
            report.problems.append(
                {
                    "problem": "missing_from_store",
                    "path": r["path"],
                    "run_id": r["run_id"],
                    "in_backup": dest.exists(),
                }
            )
            continue
        if not dest.exists():
            if _copy_verified(src, dest, r["sha256"]):
                report.copied.append(r["path"])
            else:
                report.problems.append({"problem": "store_checksum", "path": r["path"]})
            continue
        bad = None
        if dest.stat().st_size != src.stat().st_size:
            bad = "backup_size"
        elif deep and sha256_file(dest) != r["sha256"]:
            bad = "backup_checksum"
        if bad is None:
            continue
        problem = {"problem": bad, "path": r["path"]}
        if _copy_verified(src, dest, r["sha256"]):
            report.repaired.append(problem)
        else:
            report.problems.append({**problem, "store": "checksum"})

    cutoff = now - timedelta(days=retain_days)
    logged = []
    for r in rows:
        if r["removed_at"] is None or not backup.published(r["path"]).exists():
            continue
        if not (prune and r["removed_at"] < cutoff):
            report.kept_removed += 1
            continue
        backup.remove(r["path"])
        entry = {
            "path": r["path"],
            "sha256": r["sha256"],
            "run_id": r["run_id"],
            "model": (
                f"{r['model_name']}@{r['model_version']}"
                if r["model_name"] is not None
                else None
            ),
            "why": _removal_reason(r, retention_days),
            "removed_from_store_at": r["removed_at"],
            "deleted_from_backup_at": now,
        }
        logged.append(entry)
        report.deleted.append(entry)
    if logged:
        report.manifest = str(_log_deletions(Path(backup_dir), logged, now))

    for rel in sorted(backup.published_files() - named):
        if Path(rel).name.startswith("."):
            continue  # a partial copy this mirror left; the next copy replaces it
        report.problems.append({"problem": "unregistered_copy", "path": rel})
    return report


def _log_deletions(backup_dir: Path, entries: list[dict], now: datetime) -> Path:
    """Append ``entries`` to the day's ``removed/YYYY-MM-DD.json``."""
    import json

    folder = backup_dir / BACKUP_REMOVED_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{now.date().isoformat()}.json"
    existing = json.loads(path.read_text()) if path.exists() else []
    tmp = folder / f".{path.name}.partial"
    tmp.write_text(json.dumps(existing + entries, indent=2, default=str) + "\n")
    os.replace(tmp, path)
    return path


# ---------------------------------------------------------------------------
# Model versions: production and purge (ADR 0038 §5, ADR 0039 §7)
# ---------------------------------------------------------------------------
class VersionRefused(ValueError):
    """A purge or promotion the retention rule or the registry does not allow."""


def _version(db: Database, name: str, version: str) -> dict:
    row = repo.forecast_model_by_label(db, name, version)
    if row is None:
        raise VersionRefused(f"model {name}@{version} is not in the registry")
    return row


def _prior_version(versions: list[dict]) -> Optional[dict]:
    """The version production replaced last: the superseded one promoted most
    recently. ``versions`` is :func:`repo.forecast_model_versions`' order."""
    return next(
        (
            v
            for v in versions
            if v["status"] == "superseded" and v["promoted_at"] is not None
        ),
        None,
    )


def purge_model_version(
    db: Database,
    store: Store,
    name: str,
    version: str,
    *,
    dry_run: bool,
    now: Optional[datetime] = None,
) -> dict:
    """``fafnir forecast purge``: remove a model version's security-level files.

    Refused for the production version and for the one before it, which the
    retention rule keeps (ADR 0038 §5). The files' rows get ``removed_at`` and stay;
    run rows, the designation and every Postgres result stay. The result names the
    live origins the files held: a backfill cannot recreate a live row (ADR 0040
    §3). Not a dry run, the rows are committed before any file is deleted, so a
    crash leaves a removal ``verify --repair`` finishes.
    """
    row = _version(db, name, version)
    label = f"{name}@{version}"
    if row["status"] == "production":
        raise VersionRefused(f"{label} is production; its files are kept")
    prior = _prior_version(repo.forecast_model_versions(db, name))
    if prior is not None and prior["model_id"] == row["model_id"]:
        raise VersionRefused(
            f"{label} is the version before production; the retention rule keeps "
            "its files (ADR 0038 §5)"
        )
    if not dry_run:
        db.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (LOCK,))
    parts = [
        p
        for p in repo.forecast_partitions(db, row["model_id"])
        if p["removed_at"] is None
    ]
    live = repo.forecast_live_origins(db, row["model_id"])
    out = {
        "model": label,
        "status": row["status"],
        "files": [p["path"] for p in parts],
        "rows": sum(p["row_count"] for p in parts),
        "live_origins": len(live),
        "live_from": live[0] if live else None,
        "live_to": live[-1] if live else None,
        "dry_run": dry_run,
    }
    if dry_run or not parts:
        return out
    repo.forecast_mark_removed(db, [p["partition_id"] for p in parts], _now(db, now))
    db.commit()
    for p in parts:
        store.remove(p["path"])
    return out


def promote_model_version(
    db: Database,
    name: str,
    version: str,
    *,
    evaluations: Optional[dict[str, str]] = None,
    owner_review: Optional[str] = None,
    dry_run: bool,
    now: Optional[datetime] = None,
) -> dict:
    """``fafnir forecast promote``: make a published version production.

    The version must have left draft and have a promoted daily or backfill run.
    Every challenger series needs the run id of its evaluation report (norn ADR
    0003 §6), given as ``evaluations[series_code]``: a run whose accuracy rows for
    that series of this version are stored. A CMA version needs, instead, the
    owner's recorded review (``owner_review``). The name's previous production
    version becomes superseded, and the evidence is recorded in
    ``ops.ingestion_run`` (endpoint ``forecast_promote``). The caller commits.
    """
    evaluations = dict(evaluations or {})
    row = _version(db, name, version)
    label = f"{name}@{version}"
    if row["status"] == "draft":
        raise VersionRefused(f"{label} is a draft; publish it first")
    if row["status"] == "production":
        return {"model": label, "changed": False, "demoted": [], "dry_run": dry_run}
    if repo.forecast_promoted_run_count(db, row["model_id"]) == 0:
        raise VersionRefused(
            f"{label} has no loaded daily or backfill run; load its backfill and "
            "review its evaluation before it becomes production"
        )

    evidence: dict[str, Any] = {}
    if row["model_family"] == "cma":
        if not (owner_review or "").strip():
            raise VersionRefused(
                f"{label} is a CMA model: its promotion needs the owner's recorded "
                "review (--owner-review)"
            )
        evidence["owner_review"] = owner_review.strip()
    challengers = repo.forecast_challengers(db, row["model_id"])
    codes = {c["code"] for c in challengers}
    unknown = sorted(set(evaluations) - codes)
    if unknown:
        raise VersionRefused(
            f"{label} has no challenger series {', '.join(unknown)}; its challengers "
            f"are {', '.join(sorted(codes)) or 'none'}"
        )
    if row["model_family"] != "cma":
        missing = [c["code"] for c in challengers if c["code"] not in evaluations]
        if missing:
            raise VersionRefused(
                f"{label} needs an evaluation report run id for every challenger "
                f"series (norn ADR 0003 §6); missing: {', '.join(missing)}"
            )
    for c in challengers:
        run_id = evaluations.get(c["code"])
        if run_id is None:
            continue
        if not _RUN_DIR.match(run_id):
            raise VersionRefused(f"evaluation run id {run_id!r} is not a run id")
        if (
            repo.forecast_accuracy_rows(db, run_id, row["model_id"], c["series_id"])
            == 0
        ):
            raise VersionRefused(
                f"run {run_id} stored no accuracy for {c['code']} of {label}; it is "
                "not that series' evaluation report"
            )
    if evaluations:
        evidence["evaluations"] = evaluations

    current = [
        v["version"]
        for v in repo.forecast_model_versions(db, name)
        if v["status"] == "production"
    ]
    out = {
        "model": label,
        "changed": True,
        "demoted": current,
        "evidence": evidence,
        "dry_run": dry_run,
    }
    if dry_run:
        return out
    db.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (LOCK,))
    at = _now(db, now)
    out["demoted"] = repo.set_forecast_model_production(db, row["model_id"], name, at)
    out["promoted_at"] = at
    out["ingestion_run_id"] = repo.record_forecast_promotion(
        db,
        {
            "model": label,
            "model_id": row["model_id"],
            "superseded": out["demoted"],
            **evidence,
        },
    )
    return out
