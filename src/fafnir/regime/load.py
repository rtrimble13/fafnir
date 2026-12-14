"""``fafnir regime load``: one fu regime run artifact into ``core.regime_*`` (ADR 0036 §3).

Four steps, and nothing a reader can see changes before the last:

1. **Validate.** :func:`fafnir.regime.artifact.open_regime_artifact` holds the
   directory to the contract (schema, the model hash recomputed, a converged run,
   exactly its two files, the probability rows the reference month's alone). Then the
   registry: a model version already registered has the manifest's hash, a hash
   already registered is under the manifest's label, and a daily or backfill run of
   the model for the same as-of date is not already loaded.
2. **Repeat the input read.** The run's first lineage block is the composite read
   fu made through duk. The loader makes the same read as of the run's date
   (``duk.datasource.macro.panel_indicators``, as fafnir serves it) and requires the
   same rows: the digest of ``[obs_date, value_exact]``, the months, the latest
   ``realtime_start``, the rows dated by rule and the derivation version. A
   difference is ``regime_input_mismatch`` (``error``): the run was computed from
   data fafnir would not serve as of that date, and does not load.
3. **Check.** ``regime_probability_invalid`` (``error``): a probability outside
   [0, 1], or the states' not summing to 1 within :data:`SUM_TOLERANCE`.
4. **Promote.** One transaction registers the model version if it is new, records
   the run and its probabilities, and closes the model's open
   ``regime_run_missing`` flags the run answers (a composite vintage available
   before its as-of date).

Loading is idempotent by ``run_id``: the same artifact again does nothing, and the
same ``run_id`` with a different manifest is refused. The exit codes are the factor
loader's (fu's table): 0 loaded or already loaded, 1 unexpected, 2 usage, 3 the
artifact failed validation, 4 a DQ check refused it.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Optional

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.ingest.runlog import RunLog
from fafnir.logging_config import get_logger
from fafnir.regime.artifact import (
    LABEL,
    RegimeArtifact,
    RegimeArtifactInvalid,
    input_digest,
    open_regime_artifact,
)

logger = get_logger("regime.load")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_INVALID = 3
EXIT_DQ = 4

#: The states' probabilities sum to 1 within this (fu writes them from one
#: normalized filter step, so a larger gap is a defect, not rounding).
SUM_TOLERANCE = 1e-9
#: The checks the loader writes (not ``dq run``).
LOADER_CHECKS = ("regime_input_mismatch", "regime_probability_invalid")
#: Where the loader's flags point.
TABLE = "core.regime_run"

#: A function that makes the input read: the manifest's lineage block arguments in,
#: the rows (``obs_date``, ``value_exact``, ``realtime_start``, ``dated_by_rule``,
#: ``strict_gap``, ``derivation_version``) out, as a list of dicts.
InputRead = Callable[[str, dict], list[dict]]


class DQRefused(RuntimeError):
    """A loader DQ check refused the run (exit 4)."""

    def __init__(self, check: str, detail: dict):
        super().__init__(f"{check}: {json.dumps(detail, default=str)}")
        self.check = check
        self.detail = detail


@dataclass
class LoadResult:
    """What one load did. ``exit_code`` is the command's."""

    status: str  # loaded | already_loaded | dry_run | invalid | dq_failed | error
    exit_code: int
    run_id: Optional[str] = None
    model: Optional[str] = None
    as_of: Optional[str] = None
    reference_month: Optional[str] = None
    message: str = ""
    conditions: list[dict] = field(default_factory=list)
    registered_model: bool = False
    closed_flags: int = 0
    ingestion_run_id: Optional[int] = None

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "exit_code": self.exit_code,
            "run_id": self.run_id,
            "model": self.model,
            "as_of": self.as_of,
            "reference_month": self.reference_month,
            "message": self.message,
            "conditions": self.conditions,
            "registered_model": self.registered_model,
            "closed_flags": self.closed_flags,
            "ingestion_run_id": self.ingestion_run_id,
            "label": LABEL,
        }


# ---------------------------------------------------------------------------
# The input read, repeated
# ---------------------------------------------------------------------------
def _date(value: Any) -> Optional[date]:
    if value is None or isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def duk_input_read(dsn: str, args: dict) -> list[dict]:
    """The composite read as fafnir serves it, through duk's own function: the same
    rows fu read, if the warehouse still holds what it held then."""
    from duk.datasource.macro import panel_indicators

    table, _lineage = panel_indicators(
        dsn=dsn,
        as_of=args["as_of"],
        codes=args["codes"],
        real_time=args["real_time"],
        grid=args["grid"],
        transform=args["transform"],
        start_date=args.get("start_date"),
        end_date=args.get("end_date"),
    )
    return table.select(
        [
            "obs_date",
            "value_exact",
            "realtime_start",
            "dated_by_rule",
            "strict_gap",
            "derivation_version",
        ]
    ).to_pylist()


def _read_args(art: RegimeArtifact) -> dict:
    """The input read's arguments, from the manifest's first lineage block, checked
    against its input record. Raises :class:`RegimeArtifactInvalid`."""
    block = art.manifest["inputs"][0]
    args = dict(block.get("args") or {})
    want = art.input
    expected = {
        "as_of": art.as_of.isoformat(),
        "codes": [want["code"]],
        "panel": None,
        "real_time": want["real_time"],
        "grid": want["grid"],
        "transform": want["transform"],
    }
    for key, value in expected.items():
        if args.get(key) != value:
            raise RegimeArtifactInvalid(
                f"inputs[0].args.{key} is {args.get(key)!r}; the run's input record "
                f"says {value!r}"
            )
    return args


def _summarize(rows: list[dict]) -> dict:
    """What fu's input record says about a read, computed from its rows as fu does
    (fu.regime.run.read_input): the window is the first to the last month with a
    value, and the digest covers every row returned."""
    rows = sorted(rows, key=lambda r: _date(r["obs_date"]))
    valued = [i for i, r in enumerate(rows) if r["value_exact"] is not None]
    window = rows[valued[0] : valued[-1] + 1] if valued else []
    starts = [_date(r["realtime_start"]) for r in rows if r["realtime_start"]]
    return {
        "first_month": _date(window[0]["obs_date"]).isoformat() if window else None,
        "last_month": _date(window[-1]["obs_date"]).isoformat() if window else None,
        "months": len(window),
        "last_realtime_start": max(starts).isoformat() if starts else None,
        "dated_by_rule": sum(1 for r in rows if r["dated_by_rule"]),
        "strict_gaps": sum(1 for r in rows if r.get("strict_gap")),
        "derivation_versions": sorted(
            {r["derivation_version"] for r in rows}, key=lambda v: (v is None, v)
        ),
        "values_sha256": input_digest(
            [(_date(r["obs_date"]), r["value_exact"]) for r in rows]
        ),
    }


def compare_input(art: RegimeArtifact, rows: list[dict]) -> dict:
    """The differences between the run's input record and the read repeated; empty
    when they agree."""
    got = _summarize(rows)
    want = art.input
    diffs: dict[str, Any] = {}
    for key in (
        "first_month",
        "last_month",
        "months",
        "last_realtime_start",
        "dated_by_rule",
        "values_sha256",
    ):
        if got[key] != want[key]:
            diffs[key] = {"manifest": want[key], "fafnir": got[key]}
    if got["derivation_versions"] != [want["derivation_version"]]:
        diffs["derivation_version"] = {
            "manifest": want["derivation_version"],
            "fafnir": got["derivation_versions"],
        }
    if want["real_time"] == "strict" and got["strict_gaps"]:
        diffs["strict_gaps"] = {"manifest": 0, "fafnir": got["strict_gaps"]}
    return diffs


# ---------------------------------------------------------------------------
# The probabilities
# ---------------------------------------------------------------------------
def probability_conditions(art: RegimeArtifact) -> list[dict]:
    """``regime_probability_invalid``: a probability outside [0, 1] or not finite,
    or the states' not summing to 1 within :data:`SUM_TOLERANCE`."""
    out = []
    values = {p.state: p.probability for p in art.probabilities}
    bad = {
        s: v
        for s, v in values.items()
        if v is None or not math.isfinite(v) or v < 0 or v > 1
    }
    if bad:
        out.append({"reason": "outside [0, 1]", "probabilities": values})
    elif abs(sum(values.values()) - 1.0) > SUM_TOLERANCE:
        out.append(
            {
                "reason": "the states do not sum to 1",
                "probabilities": values,
                "sum": sum(values.values()),
                "tolerance": SUM_TOLERANCE,
            }
        )
    return out


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------
def _model_row(db: Database, art: RegimeArtifact) -> Optional[dict]:
    """The registered model version, or None if it is new. Raises
    :class:`RegimeArtifactInvalid` on a conflict with the registry."""
    m = art.model
    by_label = db.fetchone(
        "SELECT model_id, config_hash FROM core.regime_model "
        "WHERE name = %s AND version = %s",
        (m["name"], m["version"]),
    )
    if by_label is not None and by_label["config_hash"] != m["config_hash"]:
        raise RegimeArtifactInvalid(
            f"model {art.label} is registered with config_hash "
            f"{by_label['config_hash']}, not the manifest's {m['config_hash']}: a "
            "model version is immutable, and a changed document is a new version"
        )
    by_hash = db.fetchone(
        "SELECT name, version FROM core.regime_model WHERE config_hash = %s",
        (m["config_hash"],),
    )
    if by_hash is not None and (by_hash["name"], by_hash["version"]) != (
        m["name"],
        m["version"],
    ):
        raise RegimeArtifactInvalid(
            f"config_hash {m['config_hash']} is registered as "
            f"{by_hash['name']}@{by_hash['version']}, not {art.label}: one document "
            "is one model version"
        )
    if by_label is None:
        return None
    if art.run_type != "research":
        taken = db.fetchone(
            "SELECT run_id FROM core.regime_run WHERE model_id = %s AND as_of = %s "
            "AND run_type = %s",
            (by_label["model_id"], art.as_of, art.run_type),
        )
        if taken is not None:
            raise RegimeArtifactInvalid(
                f"a {art.run_type} run of {art.label} as of {art.as_of} is already "
                f"loaded (run {taken['run_id']}); the real-time path has one per date"
            )
    return by_label


def _register_model(db: Database, art: RegimeArtifact, ingestion_run_id) -> int:
    m = art.model
    return int(
        db.fetchval(
            "INSERT INTO core.regime_model (name, version, config_hash, document, "
            "input_code, ingestion_run_id) VALUES (%s, %s, %s, %s::jsonb, %s, %s) "
            "RETURNING model_id",
            (
                m["name"],
                m["version"],
                m["config_hash"],
                json.dumps(m["document"]),
                m["document"]["input"]["code"],
                ingestion_run_id,
            ),
        )
    )


def _promote(db: Database, art: RegimeArtifact, model_id: int, ingestion_run_id) -> int:
    """Record the run and its probabilities; close the ``regime_run_missing`` flags
    it answers. Returns the number of flags closed."""
    m = art.manifest
    db.execute(
        """
        INSERT INTO core.regime_run (
            run_id, model_id, run_type, as_of, reference_month, reference_age_months,
            real_time, dated_by_rule, input, estimation_window, convergence,
            parameters, fu_version, fu_git_sha, inputs, manifest, artifact_sha256,
            host, ingestion_run_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb,
                %s::jsonb, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s)
        """,
        (
            art.run_id,
            model_id,
            art.run_type,
            art.as_of,
            art.reference_month,
            m["reference_age_months"],
            art.input["real_time"],
            art.input["dated_by_rule"],
            json.dumps(art.input),
            json.dumps(m["window"]),
            json.dumps(m["convergence"]),
            json.dumps(art.parameters_record()),
            m["code"]["fu_version"],
            m["code"]["fu_git_sha"],
            json.dumps(m["inputs"]),
            json.dumps(m),
            art.manifest_sha256,
            m.get("host"),
            ingestion_run_id,
        ),
    )
    db.executemany(
        "INSERT INTO core.regime_probability (run_id, state, probability) "
        "VALUES (%s, %s, %s)",
        [(art.run_id, p.state, p.probability) for p in art.probabilities],
    )
    if art.run_type == "research":
        return 0
    rows = db.fetchall(
        """
        UPDATE ops.data_quality_flag
           SET resolved_at = now(), resolved_by = 'fafnir regime load',
               resolution_note = %s
         WHERE check_name = 'regime_run_missing' AND resolved_at IS NULL
           AND record_key ->> 'model' = %s
           AND (record_key ->> 'available_on')::date < %s
        RETURNING dq_flag_id
        """,
        (f"run {art.run_id} as of {art.as_of} loaded", art.label, art.as_of),
    )
    return len(rows)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
def _flag(db: Database, art: RegimeArtifact, check: str, detail: dict, run) -> None:
    repo.add_dq_flag_once(
        db,
        check_name=check,
        severity="error",
        table_name=TABLE,
        record_key={"run_id": art.run_id, "model": art.label},
        detail={"as_of": art.as_of.isoformat(), **detail},
        ingestion_run_id=run,
    )


def load_regime_artifact(
    dsn: str,
    directory: Path | str,
    *,
    dry_run: bool = False,
    read: Optional[InputRead] = None,
) -> LoadResult:
    """``fafnir regime load``: validate, repeat the input read, check and promote one
    regime run artifact. ``read`` replaces the duk read (tests)."""
    try:
        art = open_regime_artifact(directory)
    except RegimeArtifactInvalid as exc:
        return LoadResult("invalid", EXIT_INVALID, message=str(exc))
    result = LoadResult(
        "error",
        EXIT_ERROR,
        run_id=art.run_id,
        model=art.label,
        as_of=art.as_of.isoformat(),
        reference_month=art.reference_month.isoformat(),
    )
    reader = read or duk_input_read

    with Database(dsn) as db:
        existing = db.fetchone(
            "SELECT artifact_sha256 FROM core.regime_run WHERE run_id = %s",
            (art.run_id,),
        )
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
            result.message = f"run {art.run_id} is already loaded"
            return result
        try:
            model = _model_row(db, art)
            args = _read_args(art)
        except RegimeArtifactInvalid as exc:
            result.status, result.exit_code = "invalid", EXIT_INVALID
            result.message = str(exc)
            return result

        conditions: list[dict] = []
        try:
            rows = reader(dsn, args)
            diffs = compare_input(art, rows)
        except Exception as exc:  # noqa: BLE001 -- a refused read is a mismatch
            from duk.datasource.base import DataSourceError

            if read is None and not isinstance(exc, DataSourceError):
                raise
            diffs = {"read": f"{type(exc).__name__}: {exc}"}
        if diffs:
            conditions.append({"check": "regime_input_mismatch", "detail": diffs})
        for detail in probability_conditions(art):
            conditions.append({"check": "regime_probability_invalid", "detail": detail})
        result.conditions = conditions

        if dry_run:
            result.status = "dry_run"
            result.exit_code = EXIT_DQ if conditions else EXIT_OK
            result.message = (
                f"would refuse run {art.run_id}: "
                + ", ".join(c["check"] for c in conditions)
                if conditions
                else f"would load run {art.run_id} ({art.label} as of {art.as_of})"
                + ("" if model else f"; would register {art.label}")
            )
            db.rollback()
            return result

        params = {
            "run_id": art.run_id,
            "model": art.label,
            "as_of": art.as_of.isoformat(),
            "artifact": str(art.root),
        }
        try:
            with RunLog(
                db,
                source="fu",
                endpoint="regime_load",
                params=params,
                window_from=art.as_of,
                window_to=art.as_of,
            ) as log:
                result.ingestion_run_id = log.run_id
                if conditions:
                    for c in conditions:
                        _flag(db, art, c["check"], c["detail"], log.run_id)
                    db.commit()
                    params["conditions"] = conditions
                    raise DQRefused(conditions[0]["check"], conditions[0]["detail"])
                db.execute(
                    "SELECT pg_advisory_xact_lock(hashtext('fafnir.regime.load'))"
                )
                try:
                    if model is None:
                        # Re-read under the lock: another load may have registered it.
                        model = _model_row(db, art)
                    if model is None:
                        model_id = _register_model(db, art, log.run_id)
                        result.registered_model = True
                    else:
                        model_id = int(model["model_id"])
                    result.closed_flags = _promote(db, art, model_id, log.run_id)
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
                log.rows_inserted = 1 + len(art.probabilities)
                params["registered_model"] = result.registered_model
                params["closed_flags"] = result.closed_flags
        except DQRefused:
            result.status, result.exit_code = "dq_failed", EXIT_DQ
            result.message = (
                f"run {art.run_id} refused: "
                + ", ".join(c["check"] for c in conditions)
                + "; nothing was loaded"
            )
            return result
        except RegimeArtifactInvalid as exc:
            result.status, result.exit_code = "invalid", EXIT_INVALID
            result.message = str(exc)
            return result
        db.commit()
    result.status, result.exit_code = "loaded", EXIT_OK
    result.message = (
        f"loaded run {art.run_id} ({art.label}, {art.run_type}) as of {art.as_of}: "
        f"{LABEL} of {art.reference_month:%Y-%m}"
        + (f"; registered {art.label}" if result.registered_model else "")
        + (
            f"; closed {result.closed_flags} regime_run_missing flag(s)"
            if result.closed_flags
            else ""
        )
    )
    return result
