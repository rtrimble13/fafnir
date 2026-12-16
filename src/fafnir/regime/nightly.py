"""The nightly regime step: plan, ``fu regime compute``, load (ADR 0036 §4, EI-14).

``scripts/regime_update.sh`` runs ``fafnir regime nightly`` after the night's load
(the ``fafnir-regime`` unit, ordered after ``fafnir-daily`` and before
``fafnir-dq``). One night:

1. **The model.** ``[regime] model_file`` is the published regime model file fu
   wrote (``fu regime publish``). Unset, the step does nothing and exits 0: the
   operator sets it once the owner has published the version and its history is
   backfilled and loaded (ADR 0036 §4 and §7). The file must be published (a draft
   runs only as research, fu ADR 0012 decision 18) and its document must hash to
   the hash it records, the one fafnir registered for its label.
2. **Plan** (:func:`plan`, read-only). The model's last daily or backfill run in
   ``core.regime_run``, and the dates its input composite's vintages became
   usable: the day after each ``available_on`` (a value is usable as of the dates
   after it became known, ADR 0032 §3; ``fu regime backfill`` picks its dates by
   the same rule). The night's work is each such date after the last run, up to
   today. A composite that gained no vintage leaves nothing to do, so most nights
   compute nothing (ADR 0036 §4: 30 to 60 as-of dates a year).
3. **Compute and load**, one date at a time, oldest first:
   ``fu regime compute --as-of T --run-type daily``, then
   :func:`fafnir.regime.load.load_regime_artifact` in this process. The first
   failure stops the night; what loaded before it stays, and the next night starts
   from it.

Exit codes are fu's and the loader's one table, as the factor step's: ``1``-``4``
from the compute or the load stop the step and are an alert. Nothing to do and an
unset model file are ``0``. A model with no loaded history, or a gap longer than
``[regime] nightly_max_runs``, is ``1``: those are the operator's backfill.

Every run writes a JSON summary (:func:`write_summary`) that ``fafnir regime
status``, ``scripts/collect_facts.sh`` and the morning report read. Nothing here
computes or serves a probability of a later month (EI-R15): the step runs fu and
the loader, and reports what they did.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from fafnir.factor.nightly import (
    Runner,
    _default,
    _error_text,
    _json,
    _run_fu,
    _step_code,
)
from fafnir.regime.artifact import LABEL, regime_config_hash

SUMMARY_NAME = "regime-nightly.json"
HISTORY_NAME = "regime-nightly.jsonl"

#: Statuses and the step's exit code for each that ends before ``fu`` runs.
PLAN_EXIT = {
    "not_configured": 0,
    "nothing_to_do": 0,
    "not_backfilled": 1,
    "gap_too_large": 1,
    "model_mismatch": 3,
}


class ModelFileError(ValueError):
    """The configured model file cannot be the night's model (exit 2 or 3)."""

    def __init__(self, message: str, exit_code: int):
        super().__init__(message)
        self.exit_code = exit_code


def read_model_file(path: str) -> dict:
    """The regime model file fu wrote, checked for the night: it exists and parses
    (else exit 2, a configuration error), it is published and its document hashes
    to its recorded ``config_hash`` (else exit 3). Returns ``name``, ``version``,
    ``config_hash``, ``input_code`` and ``derivation_version``."""
    try:
        data = json.loads(Path(path).read_text("utf-8"))
    except OSError as exc:
        raise ModelFileError(f"[regime] model_file {path}: {exc.strerror}", 2)
    except ValueError as exc:
        raise ModelFileError(f"[regime] model_file {path} is not JSON: {exc}", 2)
    document = data.get("document") if isinstance(data, dict) else None
    if not isinstance(document, dict):
        raise ModelFileError(f"{path} holds no regime model document", 3)
    label = f"{data.get('name')}@{data.get('version')}"
    if data.get("status") != "published":
        raise ModelFileError(
            f"{label} ({path}) is {data.get('status')!r}, not published: a draft runs "
            "only as research (fu ADR 0012, decision 18); the nightly step runs the "
            "version the owner published",
            3,
        )
    digest = regime_config_hash(document)
    if digest != data.get("config_hash"):
        raise ModelFileError(
            f"{label} ({path}): its document hashes to {digest}, not the "
            f"{data.get('config_hash')} it records: the file was edited",
            3,
        )
    spec = document.get("input") or {}
    derivation = spec.get("derivation_version")
    if (
        document.get("name") != data.get("name")
        or not spec.get("code")
        or not isinstance(derivation, int)
    ):
        raise ModelFileError(
            f"{label} ({path}): the document names {document.get('name')!r}, input "
            f"{spec.get('code')!r} at derivation version {derivation!r}",
            3,
        )
    return {
        "name": str(data["name"]),
        "version": str(data["version"]),
        "config_hash": digest,
        "input_code": str(spec["code"]),
        "derivation_version": derivation,
    }


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------
@dataclass
class Plan:
    """What tonight should compute, and why."""

    status: str  # ready | one of PLAN_EXIT
    model: Optional[dict] = None
    last_as_of: Optional[date] = None
    latest_available_on: Optional[date] = None
    as_of_dates: list[date] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def usable_dates(available_on: list[date]) -> list[date]:
    """The as-of dates at which the input's usable vintage changed: the day after
    each date a vintage became known (fafnir ADR 0032 §3; fu's
    ``fu.regime.run.backfill_dates``)."""
    return sorted({d + timedelta(days=1) for d in available_on})


def decide(
    model: dict,
    registered: Optional[dict],
    last_as_of: Optional[date],
    available_on: list[date],
    today: date,
    *,
    max_runs: int,
) -> Plan:
    """The plan from what the warehouse holds: pure, so it is tested without one.

    ``model`` is the model file's identity (:func:`read_model_file`);
    ``registered`` the ``core.regime_model`` row of its label, or None;
    ``last_as_of`` its latest daily or backfill run; ``available_on`` the dates its
    input composite's vintages became known."""
    label = f"{model['name']}@{model['version']}"
    plan = Plan("ready", model=model, last_as_of=last_as_of)
    plan.latest_available_on = max(available_on) if available_on else None
    if registered is not None and registered["config_hash"] != model["config_hash"]:
        plan.status = "model_mismatch"
        plan.notes.append(
            f"{label} is registered with config_hash {registered['config_hash']}, "
            f"not the model file's {model['config_hash']}: the file is not the "
            "version fafnir loaded"
        )
        return plan
    if registered is None or last_as_of is None:
        plan.status = "not_backfilled"
        plan.notes.append(
            f"{label} has no daily or backfill run loaded: backfill its history and "
            'load it first (doc/operations.md, "The nightly regime step")'
        )
        return plan
    plan.as_of_dates = [
        d for d in usable_dates(available_on) if last_as_of < d <= today
    ]
    if not plan.as_of_dates:
        plan.status = "nothing_to_do"
    elif len(plan.as_of_dates) > max_runs:
        plan.status = "gap_too_large"
        plan.notes.append(
            f"{len(plan.as_of_dates)} as-of dates since {last_as_of} (the nightly "
            f"computes at most {max_runs}): a backfill, by its runbook"
        )
    return plan


def _available_on(db, model: dict) -> list[date]:
    rows = db.fetchall(
        """
        SELECT DISTINCT v.available_on
          FROM core.indicator_vintage v
          JOIN core.indicator_series s ON s.indicator_id = v.indicator_id
         WHERE s.code = %s
           AND v.derivation_version = %s
         ORDER BY 1
        """,
        (model["input_code"], model["derivation_version"]),
    )
    return [r["available_on"] for r in rows]


def plan(db, model: dict, today: date, *, max_runs: int) -> Plan:
    """Read what :func:`decide` needs and decide. Read-only."""
    registered = db.fetchone(
        "SELECT model_id, config_hash FROM core.regime_model "
        "WHERE name = %s AND version = %s",
        (model["name"], model["version"]),
    )
    last = None
    if registered is not None:
        last = db.fetchval(
            "SELECT max(as_of) FROM core.regime_run WHERE model_id = %s "
            "AND run_type IN ('daily', 'backfill')",
            (registered["model_id"],),
        )
    return decide(
        model, registered, last, _available_on(db, model), today, max_runs=max_runs
    )


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------
def _missing_settings(cfg) -> list[str]:
    missing = []
    if not cfg.fu_dsn:
        missing.append("[factor] fu_dsn (or FAFNIR_FU_DSN)")
    if not shutil.which(cfg.fu_bin) and not Path(cfg.fu_bin).is_file():
        missing.append(f"[factor] fu_bin ({cfg.fu_bin} not found)")
    return missing


def run(
    cfg,
    today: date,
    *,
    dry_run: bool = False,
    runner: Runner = _run_fu,
    load: Optional[Callable[[str], Any]] = None,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict:
    """One night. Returns the summary; its ``exit_code`` is the step's."""
    from fafnir.db.connection import Database

    summary: dict[str, Any] = {
        "started_at": now().isoformat(timespec="seconds"),
        "today": today,
        "dry_run": dry_run,
        "label": LABEL,
        "runs": [],
        "alerts": [],
    }

    def finish(status: str, code: int, alert: Optional[str] = None) -> dict:
        summary["status"] = status
        summary["exit_code"] = code
        if alert:
            summary["alerts"].append(alert)
        summary["finished_at"] = now().isoformat(timespec="seconds")
        return summary

    if not cfg.regime_model_file:
        summary["plan"] = Plan("not_configured").as_dict()
        return finish("not_configured", 0)
    try:
        model = read_model_file(cfg.regime_model_file)
    except ModelFileError as exc:
        status = "misconfigured" if exc.exit_code == 2 else "model_file_invalid"
        return finish(status, exc.exit_code, str(exc))
    summary["model"] = {
        "name": model["name"],
        "version": model["version"],
        "config_hash": model["config_hash"],
        "model_file": cfg.regime_model_file,
    }

    with Database(cfg.dsn) as db:
        p = plan(db, model, today, max_runs=cfg.regime_nightly_max_runs)
    summary["plan"] = p.as_dict()
    if p.status != "ready":
        code = PLAN_EXIT[p.status]
        return finish(p.status, code, "; ".join(p.notes) if code else None)
    if dry_run:
        return finish("planned", 0)

    missing = _missing_settings(cfg)
    if missing:
        return finish(
            "misconfigured", 2, "the nightly regime step needs " + ", ".join(missing)
        )

    if load is None:
        from fafnir.regime import load as loader

        def load(path: str):
            return loader.load_regime_artifact(cfg.dsn, path)

    fu = [cfg.fu_bin, "--format", "json"]
    for as_of in p.as_of_dates:
        entry: dict[str, Any] = {"as_of": as_of}
        summary["runs"].append(entry)
        proc = runner(
            fu
            + [
                "regime",
                "compute",
                "--as-of",
                as_of.isoformat(),
                "--model-file",
                cfg.regime_model_file,
                "--dsn",
                cfg.fu_dsn,
                "--run-type",
                "daily",
                "--out",
                cfg.regime_artifact_dir,
            ]
        )
        doc = _json(proc.stdout)
        entry["compute"] = {
            "exit_code": proc.returncode,
            "run_id": doc.get("run_id"),
            "artifact": doc.get("artifact"),
            "new": doc.get("new"),
            "reference_month": doc.get("reference_month"),
        }
        if proc.returncode != 0 or not doc.get("artifact"):
            return finish(
                "compute_failed",
                _step_code(proc.returncode or 1),
                f"fu regime compute --as-of {as_of} exited {proc.returncode}: "
                f"{_error_text(proc, doc)}",
            )
        result = load(doc["artifact"])
        entry["load"] = {
            "status": result.status,
            "exit_code": result.exit_code,
            "message": result.message,
            "conditions": len(result.conditions),
        }
        entry["run_id"] = result.run_id or doc.get("run_id")
        if result.exit_code != 0:
            return finish(
                "load_failed",
                _step_code(result.exit_code),
                f"fafnir regime load {doc['artifact']} ended {result.status} "
                f"(exit {result.exit_code}): {result.message}",
            )
    return finish("loaded", 0)


def write_summary(summary: dict, log_dir: str) -> Path:
    """The night's summary: ``regime-nightly.json`` (the latest, replaced whole)
    and a line of ``regime-nightly.jsonl`` (the history)."""
    directory = Path(log_dir)
    directory.mkdir(parents=True, exist_ok=True)
    latest = directory / SUMMARY_NAME
    tmp = latest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(summary, indent=2, default=_default) + "\n", "utf-8")
    os.replace(tmp, latest)
    with (directory / HISTORY_NAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(summary, default=_default) + "\n")
    return latest


def read_summary(log_dir: str) -> Optional[dict]:
    """The latest summary, or None when there is none (or it does not parse)."""
    try:
        return json.loads((Path(log_dir) / SUMMARY_NAME).read_text("utf-8"))
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Status, for the morning report
# ---------------------------------------------------------------------------
def status(db, cfg, today: date) -> dict:
    """The regime runs' health in one object. ``problems`` is what the report
    raises; every other field is evidence. Read-only."""
    problems: list[str] = []
    if db.fetchval("SELECT to_regclass('core.regime_run') IS NULL"):
        return {
            "today": today,
            "models": [],
            "open_regime_flags": [],
            "last_nightly": read_summary(cfg.log_dir),
            "model_file": cfg.regime_model_file or None,
            "problems": ["the regime tables are not migrated (0065)"],
        }
    models = db.fetchall("""
        SELECT m.model_id, m.name, m.version, m.config_hash, m.input_code,
               (SELECT max(as_of) FROM core.regime_run r
                 WHERE r.model_id = m.model_id
                   AND r.run_type IN ('daily', 'backfill')) AS last_as_of,
               (SELECT count(*) FROM core.regime_run r
                 WHERE r.model_id = m.model_id) AS runs
          FROM core.regime_model m
         ORDER BY m.name, m.version
        """)
    for m in models:
        rows = db.fetchall(
            """
            SELECT as_of, reference_month, reference_age_months, state,
                   probability::float8 AS probability, run_type, run_id
              FROM mart.v_regime_realtime
             WHERE model_name = %s AND model_version = %s
               AND as_of = (SELECT max(as_of) FROM mart.v_regime_realtime
                             WHERE model_name = %s AND model_version = %s)
             ORDER BY state
            """,
            (m["name"], m["version"], m["name"], m["version"]),
        )
        m["latest"] = (
            {
                "as_of": rows[0]["as_of"],
                "reference_month": rows[0]["reference_month"],
                "reference_age_months": rows[0]["reference_age_months"],
                "run_type": rows[0]["run_type"],
                "run_id": rows[0]["run_id"],
                "filtered_probability": {r["state"]: r["probability"] for r in rows},
                "label": LABEL,
            }
            if rows
            else None
        )
    flags = db.fetchall(r"""
        SELECT check_name, severity, count(*) AS flags
          FROM ops.data_quality_flag
         WHERE resolved_at IS NULL AND check_name LIKE 'regime\_%'
         GROUP BY check_name, severity
         ORDER BY check_name, severity
        """)
    for f in flags:
        if f["severity"] == "error" or f["check_name"] == "regime_run_missing":
            problems.append(
                f"{f['flags']} open {f['check_name']} flag(s) ({f['severity']}; "
                "fafnir dq list)"
            )
    last = read_summary(cfg.log_dir)
    if last is not None and last.get("exit_code", 0) != 0:
        problems.append(
            f"the last nightly regime step ({last.get('finished_at')}) ended "
            f"{last.get('status')} (exit {last.get('exit_code')}): "
            + "; ".join(last.get("alerts") or [])
        )
    return {
        "today": today,
        "model_file": cfg.regime_model_file or None,
        "models": models,
        "open_regime_flags": flags,
        "last_nightly": last,
        "problems": problems,
    }
