"""The nightly forecast step: preflight, plan, compute, load, checks, retention
(ADR 0043, VM-A12).

``scripts/forecast_update.sh`` runs ``fafnir forecast nightly`` at 23:10 New York
time (the ``fafnir-forecasts`` unit, after ``fafnir-dq``). One night:

0. **Preflight** (:func:`preflight`). Every directory the step writes, the store,
   the artifacts, norn's state and working files and the dorq output, resolves off
   the root filesystem (ADR 0043 §7); one on it stops the night before anything
   runs (``misconfigured``, exit 2), as do a missing ``norn`` or DSN.
1. **Plan** (:func:`plan`, read-only). The latest session whose price load is
   complete (the factor step's measured rule, under ``[forecast]
   nightly_min_bar_share``). For the realized set and each production version of
   ``[forecast] nightly_models``: the origins after its last designated one, up
   to that session. All of a model's go in one ``daily`` run; the loader decides
   provenance per origin (ADR 0040 §3), so tonight's origin is ``live`` and one
   caught up tonight ``backfilled``. More than ``nightly_max_sessions`` is a
   backfill, by hand (``gap_too_large``, exit 1). **Identity**: ``norn registry
   export`` must give each production version's name, version and
   ``config_hash``, or the night stops before computing (``norn_config_mismatch``,
   exit 3).
2. **Compute**: ``norn compute`` for the realized set, then each model, into
   ``[forecast] artifact_dir``, with ``TMPDIR`` in ``norn_work_dir``.
3. **Load and promote**: each artifact through
   :func:`fafnir.ingest.forecasts.load_artifact`, in this process. One model's
   failure leaves another's promoted run standing.
4. **Score and diagnose** (ADR 0043 §4 step 5). ``norn score`` as of the price
   session over the months of origin whose targets can have matured in the last
   :data:`MAX_SCORED_HORIZON` sessions, every production version's designated runs
   read from their artifacts (kept for it, ADR 0038 §5 as amended) with fafnir's
   provenance; then ``--rescore-pending`` over the months of the pending targets
   fu's delisting return now resolves (ADR 0040 §8). Each run is loaded, targets
   first, and each accuracy run diagnosed: a breach is ``loaded_with_breaches``
   (exit 0), the loads kept. A night with nothing to compute still scores.
5. **Checks**: the stored SQL checks scoped to the night's runs, then dorq when
   ``[forecast] dorq_enabled`` (``fafnir forecast dq``). They flag; they never undo
   a promotion. A dorq failure is a warning.
6. **Retention**: ``verify --prune-superseded``.
7. **Summary**: ``forecast-nightly.json`` and a line of ``forecast-nightly.jsonl``
   in ``log_dir`` (:func:`write_summary`), read by ``fafnir forecast status``.

Exit codes are the factor step's table (ADR 0043 §5): ``0`` loaded, loaded with a
breach, nothing to do or no production model; ``1`` unexpected, a gap, a model
never backfilled, no complete session, ``norn diagnose`` failing; ``2``
configuration; ``3`` an input refused (norn's identity, a load refused as invalid,
an artifact scoring needs no longer kept); ``4`` a check failed. A failure in
scoring leaves the night's forecasts loaded.
"""

from __future__ import annotations

import json
import os
import resource
import shutil
import statistics
import subprocess
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

CALENDAR = "NYSE"
#: The sessions before one whose median bar count judges its price load.
BASELINE_SESSIONS = 5
#: How far back the plan looks for a session whose load is complete.
LOOKBACK_SESSIONS = 15
#: The key of the realized set in the plan and the summary (it has no model).
REALIZED = "realized"
#: The longest horizon ``norn score`` scores (norn ``scoring.MAX_SCORED_HORIZON``):
#: a night scores the months of origin whose targets can have matured since, up to
#: this many sessions back. Raise it with norn's, and ``[forecast] score_keep_days``
#: with it.
MAX_SCORED_HORIZON = 63

SUMMARY_NAME = "forecast-nightly.json"
HISTORY_NAME = "forecast-nightly.jsonl"

#: Statuses that end the night at the plan, and their exit codes.
PLAN_EXIT = {
    "no_production_model": 0,
    "nothing_to_do": 0,
    "not_backfilled": 1,
    "gap_too_large": 1,
    "no_complete_session": 1,
}

#: The directories a night writes, by setting: none may be on the root
#: filesystem (ADR 0043 §7).
DATA_DIRS = (
    ("store_dir", "forecast_store_dir"),
    ("artifact_dir", "forecast_artifact_dir"),
    ("norn_state_dir", "forecast_norn_state_dir"),
    ("norn_work_dir", "forecast_norn_work_dir"),
    ("dq_output_dir", "forecast_dq_output_dir"),
)


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
def _device(path: Path) -> int:
    """The filesystem ``path`` is on, or would be: its nearest existing parent's."""
    p = path.resolve()
    while not p.exists():
        p = p.parent
    return p.stat().st_dev


def preflight(cfg, *, root: Path = Path("/")) -> list[str]:
    """What stops the night before anything runs: a data directory on the root
    filesystem, a missing ``norn``, no DSN for it."""
    problems = []
    root_dev = _device(root)
    for name, attr in DATA_DIRS:
        value = getattr(cfg, attr)
        if _device(Path(value)) == root_dev:
            problems.append(
                f"[forecast] {name} ({value}) is on the root filesystem: every "
                "forecast directory belongs on the data volume (ADR 0043 §7)"
            )
    if not shutil.which(cfg.norn_bin) and not Path(cfg.norn_bin).is_file():
        problems.append(f"[forecast] norn_bin ({cfg.norn_bin} not found)")
    if not cfg.norn_dsn:
        problems.append("[forecast] norn_dsn (or FAFNIR_NORN_DSN) is not set")
    return problems


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------
def complete_session(
    recent: list[date], bars: dict, min_share: float
) -> tuple[Optional[date], list[str]]:
    """The newest of ``recent`` (newest first) whose price load is complete.

    The factor step's measured rule (ADR 0029 amendment, item 2), copied rather
    than imported: the forecast platform imports nothing of the factor platform's
    but ``sha256_file`` (ADR 0039 §6). A session is complete when its bar count is
    at least ``min_share`` of the median count of the :data:`BASELINE_SESSIONS`
    sessions before it that hold any bars. A session with no earlier sessions to
    compare is not judged complete: the plan must not compute an origin it cannot
    vouch for. Returns the session and a note for each newer one passed over."""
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


@dataclass
class Target:
    """The realized set or one production model version, and its origins."""

    key: str  # "realized" or NAME@VERSION
    model: Optional[dict]
    last_promoted_origin: Optional[date]
    origins: list[date] = field(default_factory=list)

    @property
    def label(self) -> str:
        return "the realized set" if self.model is None else self.key

    def as_dict(self, tonight: Optional[date]) -> dict:
        return {
            "model": (
                None
                if self.model is None
                else {
                    "name": self.model["name"],
                    "version": self.model["version"],
                    "config_hash": self.model["config_hash"],
                }
            ),
            "last_promoted_origin": self.last_promoted_origin,
            "origins": self.origins,
            "catch_up_origins": [d for d in self.origins if tonight and d < tonight],
        }


@dataclass
class Plan:
    status: str  # ready | one of PLAN_EXIT
    price_session: Optional[date] = None
    latest_session: Optional[date] = None
    month_end: Optional[bool] = None
    targets: list[Target] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def work(self) -> list[Target]:
        return [t for t in self.targets if t.origins]

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "price_session": self.price_session,
            "latest_session": self.latest_session,
            "month_end": self.month_end,
            "refit": self.month_end,
            "models": {t.key: t.as_dict(self.price_session) for t in self.targets},
            "skipped": self.skipped,
            "notes": self.notes,
        }


def decide(
    models: list[dict],
    names: list[str],
    last: dict,
    recent: list[date],
    bars: dict,
    sessions_after: Callable[[date, date], list[date]],
    next_session: Callable[[date], Optional[date]],
    *,
    min_share: float,
    max_sessions: int,
) -> Plan:
    """The plan from what the warehouse holds: pure, so it is tested without one.

    ``models`` are the production versions of ``names``; ``last`` maps
    :data:`REALIZED` and each NAME@VERSION to its last designated origin (None:
    never loaded); ``recent`` the latest open sessions, newest first; ``bars``
    their raw bar counts; ``sessions_after(a, b)`` the open sessions after ``a`` up
    to ``b``; ``next_session(d)`` the open session after ``d``, if the calendar
    holds it."""
    found = {m["name"] for m in models}
    skipped = [n for n in names if n not in found]
    if not models:
        return Plan("no_production_model", skipped=skipped)
    plan = Plan("ready", skipped=skipped)
    if skipped:
        plan.notes.append(
            "no production version of " + ", ".join(skipped) + ": not computed"
        )
    plan.latest_session = recent[0] if recent else None
    plan.price_session, notes = complete_session(recent, bars, min_share)
    plan.notes.extend(notes)
    plan.targets = [Target(REALIZED, None, last.get(REALIZED))] + [
        Target(
            f"{m['name']}@{m['version']}", m, last.get(f"{m['name']}@{m['version']}")
        )
        for m in models
    ]
    never = [t.label for t in plan.targets if t.last_promoted_origin is None]
    if never:
        plan.status = "not_backfilled"
        plan.notes.append(
            f"{', '.join(never)} has no designated origin: load its history by the "
            "backfill runbook first"
        )
        return plan
    if plan.price_session is None:
        plan.status = "no_complete_session"
        plan.notes.append(
            f"none of the last {len(recent)} sessions has a complete price load"
        )
        return plan
    after = next_session(plan.price_session)
    plan.month_end = None if after is None else after.month != plan.price_session.month
    for t in plan.targets:
        if plan.price_session > t.last_promoted_origin:
            t.origins = sessions_after(t.last_promoted_origin, plan.price_session)
    long = [t for t in plan.targets if len(t.origins) > max_sessions]
    if long:
        plan.status = "gap_too_large"
        for t in long:
            plan.notes.append(
                f"{t.label}: {len(t.origins)} origins since {t.last_promoted_origin} "
                f"(the nightly computes at most {max_sessions}): a backfill, by its "
                "runbook"
            )
        return plan
    if not plan.work:
        plan.status = "nothing_to_do"
    return plan


def plan(db, cfg, today: date) -> Plan:
    """Read what :func:`decide` needs and decide. Read-only."""
    from fafnir.db import repository as repo

    names = cfg.forecast_nightly_models
    models = repo.forecast_production_models(db, names)
    last = {REALIZED: repo.forecast_last_designated(db, None)}
    for m in models:
        last[f"{m['name']}@{m['version']}"] = repo.forecast_last_designated(
            db, m["model_id"]
        )
    recent = repo.recent_open_sessions(db, today, LOOKBACK_SESSIONS, CALENDAR)
    bars = repo.daily_bar_counts(db, recent)

    def sessions_after(a: date, b: date) -> list[date]:
        return [d for d in repo.forecast_sessions(db, a, b, CALENDAR) if d > a]

    def next_session(d: date) -> Optional[date]:
        later = [
            s
            for s in repo.forecast_sessions(db, d, d + timedelta(days=10), CALENDAR)
            if s > d
        ]
        return later[0] if later else None

    return decide(
        models,
        names,
        last,
        recent,
        bars,
        sessions_after,
        next_session,
        min_share=cfg.forecast_nightly_min_bar_share,
        max_sessions=cfg.forecast_nightly_max_sessions,
    )


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------
Runner = Callable[[list[str], dict], "subprocess.CompletedProcess[str]"]


def _run_norn(args: list[str], env: dict) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(args, capture_output=True, text=True, check=False, env=env)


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


def _peak_rss_mb() -> float:
    """The largest resident set of any child so far (Linux reports KiB)."""
    return round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024, 1)


def _store_usage(store_dir: str) -> dict:
    root = Path(store_dir)
    if not root.is_dir():
        return {"store_dir": store_dir, "exists": False}
    size = files = 0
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
        "free_pct": round(100 * usage.free / usage.total, 1),
        "filesystem_used_pct": round(100 * usage.used / usage.total, 1),
    }


def run(
    cfg,
    today: date,
    *,
    dry_run: bool = False,
    dq_sweep: str = "not_run",
    runner: Runner = _run_norn,
    load: Optional[Callable[[str], Any]] = None,
    checks: Optional[Callable[[list[str], date], dict]] = None,
    retain: Optional[Callable[[], dict]] = None,
    score_inputs: Optional[Callable[[Plan], dict]] = None,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    root: Path = Path("/"),
) -> dict:
    """One night. Returns the summary; its ``exit_code`` is the step's."""
    from fafnir.db.connection import Database

    summary: dict[str, Any] = {
        "started_at": now().isoformat(timespec="seconds"),
        "today": today,
        "dry_run": dry_run,
        "alerts": [],
        "runs": {},
    }
    failure: list[tuple[str, int]] = []

    def finish(status: str, code: int, alert: Optional[str] = None) -> dict:
        summary["status"] = status
        summary["exit_code"] = code
        if alert:
            summary["alerts"].append(alert)
        summary["store"] = _store_usage(cfg.forecast_store_dir)
        summary["finished_at"] = now().isoformat(timespec="seconds")
        return summary

    def fail(status: str, code: int, alert: str) -> None:
        summary["alerts"].append(alert)
        failure.append((status, code))

    # 0. Preflight: nothing runs with a directory on the root filesystem.
    problems = preflight(cfg, root=root)
    if problems:
        return finish("misconfigured", 2, "; ".join(problems))

    # 1. The plan.
    with Database(cfg.dsn) as db:
        p = plan(db, cfg, today)
    if dq_sweep == "failed":
        p.notes.append(
            "fafnir-dq failed tonight: the inputs' DQ flags were read as they stood "
            "(ADR 0043, Consequences)"
        )
    summary["plan"] = p.as_dict()
    summary["plan"]["dq_sweep"] = dq_sweep
    # A night with nothing to compute still scores: targets mature every session,
    # and a re-run after a failed scoring step must reach it.
    if p.status not in ("ready", "nothing_to_do"):
        code = PLAN_EXIT[p.status]
        return finish(p.status, code, "; ".join(p.notes) if code else None)
    if dry_run:
        return finish("planned" if p.status == "ready" else p.status, 0)

    norn = [cfg.norn_bin, "--format", "json"]
    work = Path(cfg.forecast_norn_work_dir)
    work.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "TMPDIR": str(work)}

    # 1b. Identity: the deployed norn computes each production version, exactly.
    for t in p.targets:
        if t.model is None:
            continue
        out = work / f"registry-{t.key}.json"
        proc = runner(
            norn + ["registry", "export", "--model", t.key, "--out", str(out)], env
        )
        doc = _json(proc.stdout)
        summary["norn"] = {
            "version": doc.get("norn_version"),
            "bin": cfg.norn_bin,
        }
        if proc.returncode != 0:
            return finish(
                "norn_config_mismatch",
                3,
                f"norn registry export --model {t.key} exited {proc.returncode}: "
                f"{_error_text(proc, doc)}",
            )
        if (
            doc.get("model") != t.key
            or doc.get("config_hash") != t.model["config_hash"]
        ):
            return finish(
                "norn_config_mismatch",
                3,
                f"the deployed norn exports {doc.get('model')} with hash "
                f"{doc.get('config_hash')}, not the production {t.key} "
                f"({t.model['config_hash']}): deploy the norn release the production "
                "version was published with",
            )

    # 2-3. Compute and load: the realized set, then each model.
    if load is None:
        from fafnir.forecast.store import Store
        from fafnir.ingest import forecasts as loader

        def load(path: str):
            return loader.load_artifact(
                cfg.dsn, Store(cfg.forecast_store_dir), Path(path), dry_run=False
            )

    loaded: list[str] = []
    for t in p.work:
        entry: dict[str, Any] = t.as_dict(p.price_session)
        summary["runs"][t.key] = entry
        what = ["--realized"] if t.model is None else ["--model", t.key]
        args = norn + ["compute", *what]
        args += ["--from", str(t.origins[0]), "--to", str(t.origins[-1])]
        args += ["--dsn", cfg.norn_dsn]
        # Only a volatility model keeps state; norn refuses --state-dir for the rest.
        if t.model is not None and t.model["model_family"] == "volatility":
            args += ["--state-dir", cfg.forecast_norn_state_dir]
        args += ["--out", cfg.forecast_artifact_dir, "--run-type", "daily"]
        args += ["--workers", str(cfg.norn_workers)]
        started = time.monotonic()
        proc = runner(args, env)
        doc = _json(proc.stdout)
        entry["compute"] = {
            "exit_code": proc.returncode,
            "seconds": round(time.monotonic() - started, 1),
            "peak_rss_mb": _peak_rss_mb(),
            "artifact": doc.get("artifact"),
        }
        entry["run_id"] = doc.get("run_id")
        summary.setdefault(
            "norn", {"version": doc.get("norn_version"), "bin": cfg.norn_bin}
        )
        if proc.returncode != 0 or not doc.get("artifact"):
            fail(
                "compute_failed",
                _step_code(proc.returncode or 1),
                f"norn compute {t.label} {t.origins[0]}..{t.origins[-1]} exited "
                f"{proc.returncode}: {_error_text(proc, doc)}",
            )
            continue
        result = load(doc["artifact"])
        entry["provenance"] = result.provenance
        entry["load"] = {
            "status": result.status,
            "exit_code": result.exit_code,
            "rows": result.counts,
            "checks": len(result.conditions),
            "message": result.message,
        }
        if result.exit_code != 0:
            fail(
                "load_refused",
                _step_code(result.exit_code),
                f"fafnir forecast load {doc['artifact']} ended {result.status} "
                f"(exit {result.exit_code}): {result.message}",
            )
            continue
        loaded.append(result.run_id)

    # 4. Score, rescore what fu's delisting returns resolved, and diagnose. A
    # scoring failure leaves the forecasts loaded (ADR 0043 §5).
    breaches: list[dict] = []
    models = [t for t in p.targets if t.model is not None]
    summary["score"] = {"ran": False}
    summary["diagnose"] = {"ran": False, "runs": []}
    if not models:
        summary["score"]["reason"] = "no production model"
    else:
        try:
            inputs = (score_inputs or _score_inputs(cfg))(p)
        except Exception as exc:  # noqa: BLE001 - reported, the loads stand
            inputs = None
            fail("score_failed", 1, f"the scoring inputs could not be read: {exc}")
        if inputs is not None:
            summary["score"] = {"ran": True, "as_of": p.price_session}
            for purpose, part in (
                ("score", inputs["score"]),
                (
                    "rescore_pending",
                    inputs.get("rescore_pending"),
                ),
            ):
                if part is None:
                    continue
                if part.get("note"):
                    summary["alerts"].append(part["note"])
                if not part.get("runs"):
                    continue
                out = _score(cfg, p, part, purpose, norn, env, work, runner, load, fail)
                summary["score"][purpose] = out
                loaded.extend(out.get("loaded", []))
                for artifact in out.get("accuracy", []):
                    d = _diagnose(cfg, norn, env, runner, artifact)
                    summary["diagnose"]["ran"] = True
                    summary["diagnose"]["runs"].append(d)
                    breaches.extend(d.get("breaches") or [])
                    if d["exit_code"] not in (0, 5):
                        fail(
                            "diagnose_failed",
                            1,
                            f"norn diagnose {artifact} exited {d['exit_code']}: "
                            f"{d.get('error')}",
                        )
    summary["diagnose"]["breach_count"] = len(breaches)
    if breaches:
        summary["alerts"].append(
            f"{len(breaches)} diagnostic threshold(s) breached (the loads stand; "
            "duk forecast diagnostics --breached)"
        )

    # 5. Checks: they flag; they never undo a promotion.
    if loaded:
        try:
            summary["checks"] = (checks or _checks(cfg))(loaded, p.price_session)
        except Exception as exc:  # noqa: BLE001 - reported, the loads stand
            summary["checks"] = {"status": "failed", "error": str(exc)}
            fail("check_failed", 4, f"the forecast checks failed: {exc}")
        dorq = (summary.get("checks") or {}).get("dorq") or {}
        if dorq.get("warning"):
            summary["alerts"].append(f"dorq: {dorq['warning']}")

    # 6. Retention.
    try:
        summary["retention"] = (retain or _retain(cfg))()
    except Exception as exc:  # noqa: BLE001 - reported, the loads stand
        summary["retention"] = {"error": str(exc)}
        summary["alerts"].append(f"retention failed: {exc}")
    if summary["retention"].get("problems"):
        summary["alerts"].append(
            f"{len(summary['retention']['problems'])} store problem(s): run "
            "`fafnir forecast verify` on the host"
        )

    if failure:
        status, code = failure[0]
        return finish(status, code)
    if not loaded:
        return finish(p.status, 0)
    return finish("loaded_with_breaches" if breaches else "loaded", 0)


# ---------------------------------------------------------------------------
# Scoring (ADR 0043 §4 step 5)
# ---------------------------------------------------------------------------
def _month(d: date) -> date:
    return d.replace(day=1)


def _score_inputs(cfg) -> Callable[["Plan"], dict]:
    """What tonight's ``norn score`` reads, from the warehouse: the months of origin
    whose targets can have matured since the last :data:`MAX_SCORED_HORIZON`
    sessions, each production version's runs designated for them (and for the
    refits before them), and the same for the open pending targets fu's delisting
    return now resolves (ADR 0040 §8)."""

    def read(p: "Plan") -> dict:
        from fafnir.db import repository as repo
        from fafnir.db.connection import Database
        from fafnir.ingest import forecasts as loader

        lookback = timedelta(days=loader.SCORE_LOOKBACK_DAYS)
        models = [t for t in p.targets if t.model is not None]
        with Database(cfg.dsn) as db:
            window = repo.recent_open_sessions(
                db, p.price_session, MAX_SCORED_HORIZON + 1, CALENDAR
            )
            first, last = window[-1], window[1]
            score = {
                "months": (_month(first), _month(last)),
                "runs": {
                    t.key: repo.forecast_score_runs(
                        db, t.model["model_id"], _month(first) - lookback, last
                    )
                    for t in models
                },
            }
        found, _, note = loader.resolvable_targets(cfg.dsn, today=p.price_session)
        rescore: Optional[dict] = None
        if found is None:
            rescore = {"note": f"pending targets not rescored: {note}"}
        elif found:
            origins = sorted({r["origin_date"] for r in found})
            lo, hi = _month(origins[0]), _month(origins[-1])
            end = (hi + timedelta(days=32)).replace(day=1) - timedelta(days=1)
            with Database(cfg.dsn) as db:
                rescore = {
                    "months": (lo, hi),
                    "targets": len(found),
                    "runs": {
                        t.key: repo.forecast_score_runs(
                            db, t.model["model_id"], lo - lookback, end
                        )
                        for t in models
                    },
                }
        return {"score": score, "rescore_pending": rescore}

    return read


def _score(cfg, p, part, purpose, norn, env, work, runner, load, fail) -> dict:
    """One ``norn score`` over ``part``'s months and runs, and the load of what it
    wrote: its targets, then each model's accuracy. Returns what the summary keeps,
    with the run ids loaded and the accuracy artifacts to diagnose."""
    runs = {r["run_id"]: r for rs in part["runs"].values() for r in rs}
    first, last = part["months"]
    out: dict[str, Any] = {
        "months": [first.isoformat()[:7], last.isoformat()[:7]],
        "runs_read": len(runs),
        "loaded": [],
        "accuracy": [],
    }
    artifact_dir = Path(cfg.forecast_artifact_dir)
    missing = sorted(r for r in runs if not (artifact_dir / r).is_dir())
    if missing:
        fail(
            "score_failed",
            3,
            f"norn {purpose} needs {len(missing)} run artifact(s) no longer in "
            f"{artifact_dir} (first {missing[0]}): restore them from the backfill's "
            "output, or score those months by hand",
        )
        return out
    # fafnir's provenance, not each manifest's claim: a run the loader stored
    # mixed (a caught-up night) is scored as backfilled, so a backfilled origin is
    # never pooled with live ones (norn invariant 8).
    provenance = work / f"provenance-{purpose}-{p.price_session}.json"
    provenance.write_text(
        json.dumps(
            {
                r: ("live" if v["provenance"] == "live" else "backfilled")
                for r, v in sorted(runs.items())
            },
            indent=1,
        )
        + "\n",
        "utf-8",
    )
    args = norn + ["score", "--as-of", str(p.price_session), "--dsn", cfg.norn_dsn]
    args += ["--out", str(artifact_dir), "--run-type", "daily"]
    args += ["--from", out["months"][0], "--to", out["months"][1]]
    args += ["--provenance", str(provenance)]
    if cfg.norn_diagnostics:
        args += ["--diagnostics", cfg.norn_diagnostics]
    if purpose == "rescore_pending":
        args.append("--rescore-pending")
    for r in sorted(runs):
        args += ["--artifact", str(artifact_dir / r)]
    started = time.monotonic()
    proc = runner(args, env)
    doc = _json(proc.stdout)
    out["exit_code"] = proc.returncode
    out["seconds"] = round(time.monotonic() - started, 1)
    out["not_matured"] = doc.get("not_matured")
    if proc.returncode != 0 or not (doc.get("targets") or {}).get("artifact"):
        fail(
            "score_failed",
            _step_code(proc.returncode or 1),
            f"norn score ({purpose}) as of {p.price_session} over "
            f"{out['months'][0]}..{out['months'][1]} exited {proc.returncode}: "
            f"{_error_text(proc, doc)}",
        )
        return out
    written = [("targets", doc["targets"])] + [
        (m.get("model"), m) for m in doc.get("models") or []
    ]
    out["runs"] = {}
    for what, entry in written:
        result = load(entry["artifact"])
        out["runs"][what] = {
            "run_id": result.run_id,
            "status": result.status,
            "exit_code": result.exit_code,
            "rows": result.counts,
        }
        if result.exit_code != 0:
            fail(
                "load_refused",
                _step_code(result.exit_code),
                f"fafnir forecast load {entry['artifact']} ({purpose}) ended "
                f"{result.status} (exit {result.exit_code}): {result.message}",
            )
            continue
        out["loaded"].append(result.run_id)
        if what != "targets":
            out["accuracy"].append(entry["artifact"])
    return out


def _diagnose(cfg, norn, env, runner, artifact: str) -> dict:
    """``norn diagnose`` on an accuracy run: exit 5 is a breach, reported, the load
    kept; anything else non-zero is the step failing."""
    args = norn + ["diagnose", artifact]
    if cfg.norn_diagnostics:
        args += ["--diagnostics", cfg.norn_diagnostics]
    proc = runner(args, env)
    doc = _json(proc.stdout)
    body = doc.get("error") if proc.returncode else doc
    body = body if isinstance(body, dict) else {}
    out = {
        "artifact": artifact,
        "run_id": body.get("run_id"),
        "exit_code": proc.returncode,
        "breaches": body.get("breaches") or [],
    }
    if proc.returncode not in (0, 5):
        out["error"] = _error_text(proc, doc)
    return out


def _checks(cfg) -> Callable[[list[str], date], dict]:
    def run_checks(run_ids: list[str], as_of: date) -> dict:
        from fafnir.db.connection import Database
        from fafnir.dq import checks as dq_checks
        from fafnir.dq import dorq as dorq_engine
        from fafnir.dq import dorq_forecasts
        from fafnir.forecast.store import Store

        with Database(cfg.dsn) as db:
            sql = dq_checks.run_forecast_checks(
                db, cfg.forecast_store_dir, run_ids=run_ids
            )
            db.commit()
            dorq = dorq_forecasts.run(
                db,
                Store(cfg.forecast_store_dir),
                dorq_engine.settings_from(cfg),
                dorq_forecasts.settings_from(cfg),
                as_of,
            )
        return {"status": "ok", "sql": sql, "dorq": dorq.as_dict()}

    return run_checks


def _retain(cfg) -> Callable[[], dict]:
    def prune() -> dict:
        from fafnir.db.connection import Database
        from fafnir.forecast.store import Store
        from fafnir.ingest import forecasts as loader

        with Database(cfg.dsn) as db:
            report = loader.verify_store(
                db,
                Store(cfg.forecast_store_dir),
                deep=False,
                prune_superseded=True,
                retention_days=cfg.forecast_artifact_retention_days,
                artifact_dir=Path(cfg.forecast_artifact_dir),
                artifact_retention_days=cfg.forecast_artifact_retention_days,
                score_keep_days=cfg.forecast_score_keep_days,
            )
            db.commit()
        return {
            "pruned": len(report.pruned),
            "files": [r.get("path") or r.get("artifact") for r in report.pruned],
            "problems": report.problems,
        }

    return prune


def _default(o: Any) -> Any:
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    return str(o)


def write_summary(summary: dict, log_dir: str) -> Path:
    """The night's summary: ``forecast-nightly.json`` (the latest, replaced whole)
    and a line of ``forecast-nightly.jsonl`` (the history)."""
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
# Status, for the monitor and the morning report (ADR 0043 §5)
# ---------------------------------------------------------------------------
def status(db, cfg, today: date, *, disk_warn_pct: float = 85) -> dict:
    """The forecast platform's health in one object. ``problems`` is what the
    monitor reports; every other field is evidence."""
    from fafnir.db import repository as repo

    problems: list[str] = []
    recent = repo.recent_open_sessions(db, today, LOOKBACK_SESSIONS, CALENDAR)
    bars = repo.daily_bar_counts(db, recent)
    price_session, _ = complete_session(
        recent, bars, cfg.forecast_nightly_min_bar_share
    )
    models = repo.forecast_production_models(db, None)
    for m in models:
        label = f"{m['name']}@{m['version']}"
        m["last_origin"] = repo.forecast_last_designated(db, m["model_id"])
        m["breaches"] = repo.forecast_latest_breaches(db, m["model_id"])
        if m["last_origin"] is None:
            problems.append(f"{label} is production with no designated origin")
        elif price_session is not None and m["last_origin"] < price_session:
            behind = len(
                [
                    d
                    for d in repo.forecast_sessions(
                        db, m["last_origin"], price_session, CALENDAR
                    )
                    if d > m["last_origin"]
                ]
            )
            problems.append(
                f"{label}'s latest origin is {m['last_origin']}, {behind} session(s) "
                f"behind the last complete price session {price_session}"
            )
        if m["breaches"]:
            problems.append(
                f"{label}: {len(m['breaches'])} diagnostic threshold(s) breached in "
                "its promoted runs (duk forecast diagnostics --breached)"
            )
        m.pop("config", None)
    flags = repo.forecast_open_flag_counts(db)
    errors = sum(f["flags"] for f in flags if f["severity"] == "error")
    if errors:
        problems.append(
            f"{errors} open error-severity forecast flag(s) (fafnir dq list)"
        )
    from fafnir.ingest import forecasts as loader

    pending = loader.pending_status(cfg.dsn).as_dict()
    if pending.get("resolvable"):
        problems.append(
            f"{pending['resolvable']} pending target(s) can be scored: norn score "
            "--rescore-pending, and load its runs"
        )
    last = read_summary(cfg.log_dir)
    if last is not None and last.get("exit_code", 0) != 0:
        problems.append(
            f"the last nightly forecast step ({last.get('finished_at')}) ended "
            f"{last.get('status')} (exit {last.get('exit_code')}): "
            + "; ".join(last.get("alerts") or [])
        )
    store = _store_usage(cfg.forecast_store_dir)
    if store.get("exists") and store["filesystem_used_pct"] >= disk_warn_pct:
        problems.append(
            f"the forecast store's filesystem is {store['filesystem_used_pct']}% used "
            f"(warn at {disk_warn_pct}%)"
        )
    return {
        "today": today,
        "price_session": price_session,
        "models": models,
        "open_forecast_flags": flags,
        "pending": pending,
        "last_nightly": last,
        "store": store,
        "problems": problems,
    }
