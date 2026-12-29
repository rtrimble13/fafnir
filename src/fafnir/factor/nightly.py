"""The nightly factor step: plan, compute, load, diagnose (ADR 0029 §3, M10).

``scripts/factor_update.sh`` runs ``fafnir factor nightly`` after the night's load
(the ``fafnir-factors`` unit, ordered after ``fafnir-daily`` and before
``fafnir-dq``). One night:

1. **Plan** (:func:`plan`, read-only). The production version of
   ``[factor] nightly_model``; its last session with a current run; the latest
   session whose price load is complete. The sessions after the first, up to the
   second, are the night's work. A session counts as loaded only when it holds at
   least ``nightly_min_bar_share`` of the median bar count of the five sessions
   before it: a night killed inside the price load (2026-12-02) leaves a session
   that looks loaded and is not, and factors computed on it would be wrong without
   any error.
2. **Identity**: ``fu registry export`` must name the production version and its
   ``config_hash``. A deployed ``fu`` that computes another model is refused
   before anything runs; its load would be refused anyway, after an hour's work.
3. **Compute**: ``fu compute --run-type daily`` for the planned range.
4. **Load**: :func:`fafnir.ingest.factors.load_artifact`, in this process.
5. **Diagnose**: ``fu diagnose`` on the new artifact.

Exit codes are ``fu``'s and the loader's one table (ADR 0029 §3): ``1``-``4``
from the compute or the load stop the step and are an alert; ``fu diagnose``'s
``5`` (a threshold breached) is reported and keeps the load, and the step exits
``0``. Nothing to do, and no production model yet, are ``0`` too: the first
because a re-run of a loaded night is a no-op, the second because the platform is
not live until a model is promoted. A gap longer than ``nightly_max_sessions``,
or a production model with no history, is ``1``: those are a backfill, run by
hand from its runbook.

Every run writes a JSON summary (:func:`write_summary`) that ``fafnir factor
status``, ``scripts/monitor.sh`` and the morning report read.
"""

from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

CALENDAR = "NYSE"
#: Sessions before a candidate whose bar counts make its baseline.
BASELINE_SESSIONS = 5
#: How far back the plan looks for a session whose load is complete.
LOOKBACK_SESSIONS = 15

SUMMARY_NAME = "factor-nightly.json"
HISTORY_NAME = "factor-nightly.jsonl"

#: Statuses and the step's exit code for each that ends before ``fu`` runs.
PLAN_EXIT = {
    "no_production_model": 0,
    "nothing_to_do": 0,
    "not_backfilled": 1,
    "gap_too_large": 1,
    "no_complete_session": 1,
}


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------
@dataclass
class Plan:
    """What tonight should compute, and why."""

    status: str  # ready | one of PLAN_EXIT
    model: Optional[dict] = None
    last_promoted: Optional[date] = None
    latest_session: Optional[date] = None
    price_session: Optional[date] = None
    sessions: list[date] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def date_from(self) -> Optional[date]:
        return self.sessions[0] if self.sessions else None

    @property
    def date_to(self) -> Optional[date]:
        return self.sessions[-1] if self.sessions else None

    def as_dict(self) -> dict:
        d = asdict(self)
        d["date_from"] = self.date_from
        d["date_to"] = self.date_to
        return d


def complete_session(
    recent: list[date], bars: dict, min_share: float
) -> tuple[Optional[date], list[str]]:
    """The newest of ``recent`` (newest first) whose price load is complete.

    A session is complete when its bar count is at least ``min_share`` of the
    median count of the :data:`BASELINE_SESSIONS` sessions before it that hold any
    bars. A session with no earlier sessions to compare is not judged complete:
    the plan must not compute a session it cannot vouch for. Returns the session
    and a note for each newer one passed over."""
    notes = []
    for i, day in enumerate(recent):
        before = [bars.get(d, 0) for d in recent[i + 1 : i + 1 + BASELINE_SESSIONS]]
        before = [b for b in before if b > 0]
        if not before:
            notes.append(f"{day}: no earlier session with bars to judge its load by")
            continue
        median = statistics.median(before)
        held = bars.get(day, 0)
        if held >= min_share * median:
            return day, notes
        notes.append(
            f"{day}: price load incomplete ({held} bars, "
            f"{held / median:.1%} of the median {median:g} of the sessions before)"
        )
    return None, notes


def decide(
    model: Optional[dict],
    last_promoted: Optional[date],
    recent: list[date],
    bars: dict,
    sessions_after: Callable[[date, date], list[date]],
    *,
    min_share: float,
    max_sessions: int,
) -> Plan:
    """The plan from what the warehouse holds: pure, so it is tested without one.

    ``recent`` is the calendar's latest open sessions on or before today, newest
    first; ``bars`` their raw bar counts; ``sessions_after(a, b)`` the open
    sessions after ``a`` up to and including ``b``."""
    if model is None:
        return Plan("no_production_model")
    plan = Plan("ready", model=model, last_promoted=last_promoted)
    plan.latest_session = recent[0] if recent else None
    plan.price_session, plan.notes = complete_session(recent, bars, min_share)
    if last_promoted is None:
        plan.status = "not_backfilled"
        plan.notes.append(
            f"{model['name']}.{model['version']} is production with no promoted "
            "session: load its history by the backfill runbook first"
        )
        return plan
    if plan.price_session is None:
        plan.status = "no_complete_session"
        plan.notes.append(
            f"none of the last {len(recent)} sessions has a complete price load"
        )
        return plan
    if plan.price_session <= last_promoted:
        plan.status = "nothing_to_do"
        return plan
    plan.sessions = sessions_after(last_promoted, plan.price_session)
    if not plan.sessions:
        plan.status = "nothing_to_do"
    elif len(plan.sessions) > max_sessions:
        plan.status = "gap_too_large"
        plan.notes.append(
            f"{len(plan.sessions)} sessions since {last_promoted} "
            f"(the nightly computes at most {max_sessions}): a backfill, by its runbook"
        )
    return plan


def plan(db, cfg, today: date) -> Plan:
    """Read what :func:`decide` needs and decide. Read-only."""
    from fafnir.db import repository as repo

    model = repo.factor_production_model(db, cfg.factor_nightly_model)
    if model is None:
        return decide(None, None, [], {}, lambda a, b: [], min_share=1, max_sessions=1)
    last = repo.factor_last_current_session(db, model["model_id"])
    recent = repo.recent_open_sessions(db, today, LOOKBACK_SESSIONS, CALENDAR)
    bars = repo.daily_bar_counts(db, recent)
    return decide(
        model,
        last,
        recent,
        bars,
        lambda a, b: [d for d in repo.factor_sessions(db, a, b, CALENDAR) if d > a],
        min_share=cfg.factor_nightly_min_bar_share,
        max_sessions=cfg.factor_nightly_max_sessions,
    )


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------
Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def _run_fu(args: list[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(args, capture_output=True, text=True, check=False)


def _json(stdout: str) -> dict:
    try:
        doc = json.loads(stdout)
    except (TypeError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _error_text(proc, doc: dict) -> str:
    err = doc.get("error") or {}
    if isinstance(err, dict) and err.get("message"):
        return str(err["message"])
    text = (proc.stderr or proc.stdout or "").strip()
    return text[-500:] if text else f"exit {proc.returncode}"


def _step_code(rc: int) -> int:
    """A failing step's exit code: its own when it is one of the table's 1-4,
    else 1 (anything else is unexpected)."""
    return rc if rc in (1, 2, 3, 4) else 1


def _missing_settings(cfg) -> list[str]:
    missing = []
    if not cfg.fu_dsn:
        missing.append("[factor] fu_dsn (or FAFNIR_FU_DSN)")
    if not cfg.fu_sic_map:
        missing.append("[factor] fu_sic_map")
    if not cfg.fu_industry_map:
        missing.append("[factor] fu_industry_map")
    if cfg.fu_model_file and not Path(cfg.fu_model_file).is_file():
        missing.append(f"[factor] fu_model_file ({cfg.fu_model_file} not found)")
    if not shutil.which(cfg.fu_bin) and not Path(cfg.fu_bin).is_file():
        missing.append(f"[factor] fu_bin ({cfg.fu_bin} not found)")
    return missing


def _model_args(cfg) -> list[str]:
    args = ["--sic-map", cfg.fu_sic_map, "--industry-map", cfg.fu_industry_map]
    if cfg.fu_config:
        args += ["--config", cfg.fu_config]
    if cfg.fu_model_file:
        args += ["--model-file", cfg.fu_model_file]
    return args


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
        "alerts": [],
    }

    def finish(status: str, code: int, alert: Optional[str] = None) -> dict:
        summary["status"] = status
        summary["exit_code"] = code
        if alert:
            summary["alerts"].append(alert)
        summary["finished_at"] = now().isoformat(timespec="seconds")
        return summary

    with Database(cfg.dsn) as db:
        p = plan(db, cfg, today)
    summary["plan"] = p.as_dict()
    if p.model is not None:
        summary["model"] = {
            "name": p.model["name"],
            "version": p.model["version"],
            "config_hash": p.model["config_hash"],
        }
    if p.status != "ready":
        code = PLAN_EXIT[p.status]
        alert = "; ".join(p.notes) if code else None
        return finish(p.status, code, alert)

    # A dry run makes the same two checks: a plan that says "planned" while the
    # night would stop at a setting or at the model's identity is no plan
    # (2026-12-29). Neither writes: fu registry export prints the model it computes.
    missing = _missing_settings(cfg)
    if missing:
        return finish(
            "misconfigured", 2, "the nightly factor step needs " + ", ".join(missing)
        )

    fu = [cfg.fu_bin, "--format", "json"]
    # 2. The deployed fu must compute the production version, exactly.
    proc = runner(fu + ["registry", "export"] + _model_args(cfg))
    doc = _json(proc.stdout)
    summary["fu"] = {"version": doc.get("fu_version"), "bin": cfg.fu_bin}
    if proc.returncode != 0:
        return finish(
            "fu_failed",
            _step_code(proc.returncode),
            f"fu registry export exited {proc.returncode}: {_error_text(proc, doc)}",
        )
    label = f"{p.model['name']}.{p.model['version']}"
    if doc.get("model") != label or doc.get("config_hash") != p.model["config_hash"]:
        return finish(
            "fu_config_mismatch",
            3,
            f"the deployed fu computes {doc.get('model')} with hash "
            f"{doc.get('config_hash')}, not the production {label} "
            f"({p.model['config_hash']}): deploy the fu release and configuration "
            "the production version was published with",
        )
    if dry_run:
        return finish("planned", 0)

    # 3. Compute.
    compute = (
        fu
        + [
            "compute",
            "--from",
            str(p.date_from),
            "--to",
            str(p.date_to),
            "--run-type",
            "daily",
            "--dsn",
            cfg.fu_dsn,
            "--state-dir",
            cfg.fu_state_dir,
            "--out",
            cfg.factor_artifact_dir,
        ]
        + _model_args(cfg)
    )
    if cfg.fu_diagnostics:
        compute += ["--diagnostics", cfg.fu_diagnostics]
    proc = runner(compute)
    doc = _json(proc.stdout)
    summary["compute"] = {
        "exit_code": proc.returncode,
        "run_id": doc.get("run_id"),
        "artifact": doc.get("artifact"),
        "new": doc.get("new"),
        "sessions": doc.get("sessions"),
    }
    if proc.returncode != 0 or not doc.get("artifact"):
        return finish(
            "compute_failed",
            _step_code(proc.returncode or 1),
            f"fu compute {p.date_from}..{p.date_to} exited {proc.returncode}: "
            f"{_error_text(proc, doc)}",
        )
    summary["run_id"] = doc["run_id"]
    artifact = doc["artifact"]

    # 4. Load.
    if load is None:
        from fafnir.factor.store import Store
        from fafnir.ingest import factors as loader

        def load(path: str):
            return loader.load_artifact(
                cfg.dsn, Store(cfg.factor_store_dir), path, dry_run=False
            )

    result = load(artifact)
    summary["load"] = {
        "status": result.status,
        "exit_code": result.exit_code,
        "message": result.message,
        "conditions": len(result.conditions),
        "counts": result.counts,
        "superseded": result.superseded,
    }
    if result.exit_code != 0:
        return finish(
            "load_failed",
            _step_code(result.exit_code),
            f"fafnir factor load {artifact} ended {result.status} "
            f"(exit {result.exit_code}): {result.message}",
        )

    # 5. Diagnose. A breach is reported and the load stays.
    diagnose = fu + ["diagnose", artifact]
    if cfg.fu_diagnostics:
        diagnose += ["--diagnostics", cfg.fu_diagnostics]
    proc = runner(diagnose)
    doc = _json(proc.stdout)
    detail = doc.get("error") if proc.returncode else doc
    detail = detail if isinstance(detail, dict) else {}
    breaches = detail.get("breaches") or []
    summary["diagnose"] = {
        "exit_code": proc.returncode,
        "breach_count": detail.get("breach_count", len(breaches)),
        "breaches": breaches[:20],
    }
    if proc.returncode == 5:
        return finish("loaded_with_breaches", 0)
    if proc.returncode != 0:
        return finish(
            "diagnose_failed",
            1,
            f"fu diagnose {artifact} exited {proc.returncode} (the load is kept): "
            f"{_error_text(proc, doc)}",
        )
    return finish("loaded", 0)


def _default(o: Any) -> Any:
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    return str(o)


def write_summary(summary: dict, log_dir: str) -> Path:
    """The night's summary: ``factor-nightly.json`` (the latest, replaced whole)
    and a line of ``factor-nightly.jsonl`` (the history)."""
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
    path = Path(log_dir) / SUMMARY_NAME
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Status, for the monitor and the morning report (ADR 0029 §4)
# ---------------------------------------------------------------------------
def _store_usage(store_dir: str) -> dict:
    root = Path(store_dir)
    if not root.is_dir():
        return {"store_dir": store_dir, "exists": False}
    size = 0
    files = 0
    for path in root.rglob("*"):
        if path.is_file():
            files += 1
            size += path.stat().st_size
    usage = shutil.disk_usage(root)
    return {
        "store_dir": store_dir,
        "exists": True,
        "files": files,
        "bytes": size,
        "filesystem_used_pct": round(100 * usage.used / usage.total, 1),
        "filesystem_free_bytes": usage.free,
    }


def status(db, cfg, today: date, *, disk_warn_pct: float = 85) -> dict:
    """The factor platform's health in one object. ``problems`` is what the
    monitor reports; every other field is evidence."""
    from fafnir.db import repository as repo

    problems: list[str] = []
    recent = repo.recent_open_sessions(db, today, LOOKBACK_SESSIONS, CALENDAR)
    bars = repo.daily_bar_counts(db, recent)
    price_session, _ = complete_session(recent, bars, cfg.factor_nightly_min_bar_share)
    models = repo.factor_production_models(db)
    for m in models:
        label = f"{m['name']}.{m['version']}"
        m["breaches"] = repo.factor_latest_breaches(db, m["model_id"])
        if m["last_session"] is None:
            problems.append(f"{label} is production with no promoted session")
        elif price_session is not None and m["last_session"] < price_session:
            behind = (
                len(
                    [
                        d
                        for d in repo.factor_sessions(
                            db, m["last_session"], price_session
                        )
                    ]
                )
                - 1
            )
            problems.append(
                f"{label}'s latest session is {m['last_session']}, {behind} "
                f"session(s) behind the last loaded price session {price_session}"
            )
        if m["breaches"]:
            problems.append(
                f"{label}: {len(m['breaches'])} diagnostic threshold(s) breached in "
                f"its latest run ({m['breaches'][0]['run_id']})"
            )
    flags = repo.factor_open_flag_counts(db)
    errors = sum(f["flags"] for f in flags if f["severity"] == "error")
    if errors:
        problems.append(f"{errors} open error-severity factor flag(s) (fafnir dq list)")
    last = read_summary(cfg.log_dir)
    if last is not None and last.get("exit_code", 0) != 0:
        problems.append(
            f"the last nightly factor step ({last.get('finished_at')}) ended "
            f"{last.get('status')} (exit {last.get('exit_code')}): "
            + "; ".join(last.get("alerts") or [])
        )
    store = _store_usage(cfg.factor_store_dir)
    if store.get("exists") and store["filesystem_used_pct"] >= disk_warn_pct:
        problems.append(
            f"the factor store's filesystem is {store['filesystem_used_pct']}% used "
            f"(warn at {disk_warn_pct}%)"
        )
    return {
        "today": today,
        "price_session": price_session,
        "models": models,
        "open_factor_flags": flags,
        "last_nightly": last,
        "store": store,
        "problems": problems,
    }
