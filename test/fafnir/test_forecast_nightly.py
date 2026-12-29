"""The nightly forecast step's decisions (ADR 0043, VM-A12, #373).

What could go silently wrong: computing an origin whose price load did not finish;
computing with a norn that is not the production version's; a directory on the
root filesystem filling the host's system disk; a step that failed but reported
success; one model's failure taking another's promoted run with it; a night caught
up stored as if it had been made live. The plan's rules are tested as a pure
function, the run with a fake ``norn`` and stub load, checks and retention, and
the plan, the status and a caught-up night's provenance against the warehouse
(those need FAFNIR_TEST_DSN).
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from decimal import Decimal
from pathlib import Path
from test.fafnir import forecast_artifact_fixture as F
from test.fafnir.test_forecast_load import (  # noqa: F401
    JAN_30,
    JAN_31,
    _sync,
    fdb,
    load,
    store,
)
from types import SimpleNamespace

import pytest

from fafnir.forecast import nightly
from fafnir.ingest.forecasts import LoadResult

D = dt.date
MODEL = {
    "model_id": 7,
    "name": "us_vol_v1",
    "version": "1",
    "model_family": "volatility",
    "config_hash": "a" * 64,
}
RET = {
    "model_id": 8,
    "name": "us_ret_v1",
    "version": "2",
    "model_family": "return",
    "config_hash": "b" * 64,
}
NAMES = ["us_vol_v1", "us_ret_v1", "us_cma_v1"]
#: A filesystem none of a test's directories is on, standing in for the root.
OTHER_FS = Path("/proc")


def _weekdays(end: dt.date, n: int) -> list[dt.date]:
    """``n`` weekdays ending on ``end``, newest first."""
    out, day = [], end
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day -= dt.timedelta(days=1)
    return out


SESSIONS = sorted(_weekdays(D(2027, 2, 5), 40))


def _decide(last, *, models=(MODEL,), today=D(2027, 1, 29), bars_today=11_000, **kw):
    recent = [d for d in reversed(SESSIONS) if d <= today][:15]
    bars = {d: 11_000 for d in recent}
    bars[recent[0]] = bars_today

    def after(a, b):
        return [d for d in SESSIONS if a < d <= b]

    def next_session(d):
        later = [s for s in SESSIONS if s > d]
        return later[0] if later else None

    return nightly.decide(
        list(models),
        NAMES,
        last,
        recent,
        bars,
        after,
        next_session,
        min_share=kw.get("min_share", 0.95),
        max_sessions=kw.get("max_sessions", 10),
    )


# -- the plan ---------------------------------------------------------------------------
def test_each_target_computes_the_origins_after_its_last_designated_one():
    plan = _decide({"realized": D(2027, 1, 28), "us_vol_v1@1": D(2027, 1, 26)})
    assert plan.status == "ready"
    assert plan.price_session == D(2027, 1, 29)
    origins = {t.key: t.origins for t in plan.targets}
    assert origins == {
        "realized": [D(2027, 1, 29)],
        "us_vol_v1@1": [D(2027, 1, 27), D(2027, 1, 28), D(2027, 1, 29)],
    }
    # The two caught up go in the same run as tonight's; the loader stores them
    # backfilled (ADR 0040 §3).
    models = plan.as_dict()["models"]
    assert models["us_vol_v1@1"]["catch_up_origins"] == [D(2027, 1, 27), D(2027, 1, 28)]
    assert models["realized"]["catch_up_origins"] == []


def test_a_name_with_no_production_version_is_skipped_and_said():
    plan = _decide({"realized": D(2027, 1, 28), "us_vol_v1@1": D(2027, 1, 28)})
    assert plan.skipped == ["us_ret_v1", "us_cma_v1"]
    assert "no production version of us_ret_v1, us_cma_v1" in plan.notes[0]
    assert [t.key for t in plan.targets] == ["realized", "us_vol_v1@1"]


def test_the_last_session_of_a_month_is_a_refit_night():
    last = {"realized": D(2027, 1, 28), "us_vol_v1@1": D(2027, 1, 28)}
    assert _decide(last, today=D(2027, 1, 29)).month_end is True
    last = {"realized": D(2027, 1, 27), "us_vol_v1@1": D(2027, 1, 27)}
    assert _decide(last, today=D(2027, 1, 28)).month_end is False


def test_a_partial_price_load_tonight_stops_the_origins_at_the_session_before():
    plan = _decide(
        {"realized": D(2027, 1, 27), "us_vol_v1@1": D(2027, 1, 27)}, bars_today=4_000
    )
    assert plan.status == "ready" and plan.latest_session == D(2027, 1, 29)
    assert plan.price_session == D(2027, 1, 28)
    assert all(t.origins == [D(2027, 1, 28)] for t in plan.targets)
    assert plan.month_end is False


def test_a_loaded_night_has_nothing_to_do():
    plan = _decide({"realized": D(2027, 1, 29), "us_vol_v1@1": D(2027, 1, 29)})
    assert plan.status == "nothing_to_do" and plan.work == []
    assert nightly.PLAN_EXIT["nothing_to_do"] == 0


def test_a_long_gap_is_a_backfill_not_a_night():
    plan = _decide(
        {"realized": D(2027, 1, 28), "us_vol_v1@1": D(2027, 1, 8)}, max_sessions=10
    )
    assert plan.status == "gap_too_large"
    assert "us_vol_v1@1: 15 origins since 2027-01-08" in plan.notes[-1]
    assert nightly.PLAN_EXIT["gap_too_large"] == 1


def test_no_production_model_and_no_history_are_told_apart():
    plan = _decide({}, models=())
    assert plan.status == "no_production_model"
    assert nightly.PLAN_EXIT["no_production_model"] == 0
    # A production version with nothing designated, or the realized set never
    # loaded: its history is a backfill, never the nightly's first night.
    plan = _decide({"realized": D(2027, 1, 28), "us_vol_v1@1": None})
    assert plan.status == "not_backfilled" and "us_vol_v1@1" in plan.notes[-1]
    plan = _decide({"realized": None, "us_vol_v1@1": D(2027, 1, 28)})
    assert plan.status == "not_backfilled" and "the realized set" in plan.notes[-1]
    assert nightly.PLAN_EXIT["not_backfilled"] == 1


def test_the_price_load_rule_is_the_factor_steps():
    """Copied, not imported (ADR 0039 §6): the two must judge a night alike."""
    from fafnir.factor import nightly as factor

    recent = _weekdays(D(2027, 1, 29), 8)
    for tonight in (11_000, 10_500, 10_400, 5_000, 0):
        bars = {d: 11_000 for d in recent}
        bars[recent[0]] = tonight
        assert nightly.complete_session(recent, bars, 0.95) == (
            factor.complete_session(recent, bars, 0.95)
        )


def test_no_session_with_a_complete_load_computes_nothing():
    # One session alone cannot be vouched for (nothing before it to compare).
    plan = nightly.decide(
        [MODEL],
        NAMES,
        {"realized": D(2027, 1, 28), "us_vol_v1@1": D(2027, 1, 28)},
        [D(2027, 1, 29)],
        {D(2027, 1, 29): 11_000},
        lambda a, b: [],
        lambda d: None,
        min_share=0.95,
        max_sessions=10,
    )
    assert plan.status == "no_complete_session" and nightly.PLAN_EXIT[plan.status] == 1


# -- the run: a fake norn ---------------------------------------------------------------
class _FakeDb:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _cfg(tmp_path, **over):
    norn = tmp_path / "norn"
    norn.write_text("#!/bin/sh\n")
    norn.chmod(0o755)
    values = dict(
        dsn="dbname=x",
        log_dir=str(tmp_path / "log"),
        norn_bin=str(norn),
        norn_dsn="dbname=x user=norn_app",
        norn_workers=2,
        norn_diagnostics="",
        forecast_store_dir=str(tmp_path / "store"),
        forecast_artifact_dir=str(tmp_path / "artifacts"),
        forecast_norn_state_dir=str(tmp_path / "state"),
        forecast_norn_work_dir=str(tmp_path / "work"),
        forecast_dq_output_dir=str(tmp_path / "dq"),
        forecast_nightly_models=NAMES,
        forecast_nightly_max_sessions=10,
        forecast_nightly_min_bar_share=0.95,
    )
    values.update(over)
    return SimpleNamespace(**values)


class _Norn:
    """A fake ``norn``: an exit code and a JSON document per (command, target);
    records each call's arguments and TMPDIR."""

    def __init__(self, answers):
        self.answers = answers
        self.calls: list[list[str]] = []
        self.tmpdirs: list[str] = []

    def __call__(self, args, env):
        self.calls.append(args)
        self.tmpdirs.append(env.get("TMPDIR"))
        cmd = args[3]
        rc, doc = self.answers[(cmd, self._target(args))]
        doc = {"command": cmd, "norn_version": "0.31.0", **doc}
        return subprocess.CompletedProcess(args, rc, stdout=json.dumps(doc), stderr="")

    @staticmethod
    def _target(args) -> str:
        if args[3] == "score":
            return "rescore_pending" if "--rescore-pending" in args else "score"
        if args[3] == "diagnose":
            return args[4]
        return "realized" if "--realized" in args else args[args.index("--model") + 1]

    def commands(self) -> list[tuple[str, str]]:
        return [(a[3], self._target(a)) for a in self.calls]

    def call(self, cmd: str, target: str) -> list[str]:
        (args,) = [a for a in self.calls if (a[3], self._target(a)) == (cmd, target)]
        return args


def _export(model, config_hash=None):
    key = f"{model['name']}@{model['version']}"
    return (0, {"model": key, "config_hash": config_hash or model["config_hash"]})


def _computed(run_id):
    return (0, {"run_id": run_id, "artifact": f"/art/{run_id}"})


ANSWERS = {
    ("registry", "us_vol_v1@1"): _export(MODEL),
    ("registry", "us_ret_v1@2"): _export(RET),
    ("compute", "realized"): _computed("r-real"),
    ("compute", "us_vol_v1@1"): _computed("r-vol"),
    ("compute", "us_ret_v1@2"): _computed("r-ret"),
}


def _plan(month_end=False, **origins):
    targets = [
        nightly.Target("realized", None, D(2027, 1, 28), [D(2027, 1, 29)]),
        nightly.Target(
            "us_vol_v1@1", MODEL, D(2027, 1, 27), [D(2027, 1, 28), D(2027, 1, 29)]
        ),
        nightly.Target("us_ret_v1@2", RET, D(2027, 1, 28), [D(2027, 1, 29)]),
    ]
    for t in targets:
        if t.key in origins:
            t.origins = origins[t.key]
    return nightly.Plan(
        "ready",
        price_session=D(2027, 1, 29),
        latest_session=D(2027, 1, 29),
        month_end=month_end,
        targets=targets,
        skipped=["us_cma_v1"],
    )


@pytest.fixture()
def ready(monkeypatch):
    holder = {"plan": _plan()}
    monkeypatch.setattr(nightly, "plan", lambda db, cfg, today: holder["plan"])
    monkeypatch.setattr("fafnir.db.connection.Database", lambda dsn: _FakeDb())
    return holder


def _loads(refuse=()):
    loads = []

    def fake(path):
        loads.append(path)
        run_id = path.rsplit("/", 1)[-1]
        if run_id in refuse:
            return LoadResult("invalid", 3, run_id=run_id, message="refused")
        return LoadResult(
            "loaded", 0, run_id=run_id, provenance="live", message="loaded"
        )

    return fake, loads


def _stubs():
    seen = {}

    def checks(run_ids, as_of):
        seen["checks"] = (list(run_ids), as_of)
        return {"status": "ok", "sql": [], "dorq": {"status": "skipped"}}

    def retain():
        seen["retain"] = True
        return {"pruned": 0, "files": [], "problems": []}

    return checks, retain, seen


def _no_scoring(p):
    return {"score": {"months": (D(2026, 10, 1), D(2027, 1, 1)), "runs": {}}}


def _run(tmp_path, norn, stub, **kw):
    checks, retain, seen = _stubs()
    kw.setdefault("checks", checks)
    kw.setdefault("retain", retain)
    kw.setdefault("score_inputs", _no_scoring)
    s = nightly.run(
        kw.pop("cfg", None) or _cfg(tmp_path),
        D(2027, 1, 29),
        runner=norn,
        load=stub,
        root=kw.pop("root", OTHER_FS),
        **kw,
    )
    return s, seen


def test_a_clean_night_computes_loads_checks_and_prunes(tmp_path, ready):
    norn = _Norn(ANSWERS)
    stub, loads = _loads()
    s, seen = _run(tmp_path, norn, stub)
    assert (s["status"], s["exit_code"]) == ("loaded", 0)
    # Identity first, for every model; then the realized set, then each model.
    assert norn.commands() == [
        ("registry", "us_vol_v1@1"),
        ("registry", "us_ret_v1@2"),
        ("compute", "realized"),
        ("compute", "us_vol_v1@1"),
        ("compute", "us_ret_v1@2"),
    ]
    assert loads == ["/art/r-real", "/art/r-vol", "/art/r-ret"]
    assert seen["checks"] == (["r-real", "r-vol", "r-ret"], D(2027, 1, 29))
    assert seen["retain"] and s["alerts"] == []
    assert s["score"] == {"ran": True, "as_of": D(2027, 1, 29)}  # nothing to read
    assert s["norn"]["version"] == "0.31.0"
    assert s["plan"]["skipped"] == ["us_cma_v1"]
    assert s["runs"]["us_vol_v1@1"]["load"]["status"] == "loaded"


def test_a_models_origins_go_in_one_daily_run_with_its_scratch_in_the_work_dir(
    tmp_path, ready
):
    norn = _Norn(ANSWERS)
    stub, _ = _loads()
    cfg = _cfg(tmp_path)
    s, _ = _run(tmp_path, norn, stub, cfg=cfg)
    vol = norn.calls[3]
    assert vol[:4] == [cfg.norn_bin, "--format", "json", "compute"]
    opt = {vol[i]: vol[i + 1] for i in range(4, len(vol) - 1, 2)}
    assert opt == {
        "--model": "us_vol_v1@1",
        "--from": "2027-01-28",
        "--to": "2027-01-29",
        "--dsn": "dbname=x user=norn_app",
        "--state-dir": cfg.forecast_norn_state_dir,
        "--out": cfg.forecast_artifact_dir,
        "--run-type": "daily",
        "--workers": "2",
    }
    # norn keeps state for a volatility model alone, and refuses the flag otherwise
    assert norn.calls[2][4] == "--realized"
    assert "--state-dir" not in norn.calls[2]
    assert "--state-dir" not in norn.call("compute", "us_ret_v1@2")
    assert set(norn.tmpdirs) == {cfg.forecast_norn_work_dir}
    assert s["runs"]["us_vol_v1@1"]["catch_up_origins"] == [D(2027, 1, 28)]


def test_a_month_end_night_says_it_refits(tmp_path, ready):
    ready["plan"] = _plan(month_end=True)
    stub, _ = _loads()
    s, _ = _run(tmp_path, _Norn(ANSWERS), stub)
    assert s["plan"]["month_end"] is True and s["plan"]["refit"] is True
    assert s["status"] == "loaded"


def test_a_deployed_norn_for_another_version_computes_nothing(tmp_path, ready):
    answers = dict(ANSWERS)
    answers[("registry", "us_ret_v1@2")] = _export(RET, config_hash="c" * 64)
    norn = _Norn(answers)
    stub, loads = _loads()
    s, seen = _run(tmp_path, norn, stub)
    assert (s["status"], s["exit_code"]) == ("norn_config_mismatch", 3)
    assert [c for c, _ in norn.commands()] == ["registry", "registry"]
    assert loads == [] and "checks" not in seen
    assert "not the production us_ret_v1@2" in s["alerts"][0]


def test_a_norn_that_cannot_export_the_version_computes_nothing(tmp_path, ready):
    answers = dict(ANSWERS)
    answers[("registry", "us_vol_v1@1")] = (3, {"error": {"message": "unknown model"}})
    norn = _Norn(answers)
    stub, loads = _loads()
    s, _ = _run(tmp_path, norn, stub)
    assert (s["status"], s["exit_code"]) == ("norn_config_mismatch", 3)
    assert "unknown model" in s["alerts"][0] and loads == []


@pytest.mark.parametrize("rc, code", [(1, 1), (3, 3), (4, 4), (6, 1)])
def test_a_failed_compute_keeps_the_other_models_loads(tmp_path, ready, rc, code):
    answers = dict(ANSWERS)
    answers[("compute", "us_vol_v1@1")] = (rc, {"error": {"message": "no"}})
    stub, loads = _loads()
    s, seen = _run(tmp_path, _Norn(answers), stub)
    assert (s["status"], s["exit_code"]) == ("compute_failed", code)
    assert loads == ["/art/r-real", "/art/r-ret"]
    assert seen["checks"][0] == ["r-real", "r-ret"]
    assert "norn compute us_vol_v1@1 2027-01-28..2027-01-29" in s["alerts"][0]


def test_a_refused_load_is_reported_and_the_others_stand(tmp_path, ready):
    stub, loads = _loads(refuse={"r-real"})
    s, seen = _run(tmp_path, _Norn(ANSWERS), stub)
    assert (s["status"], s["exit_code"]) == ("load_refused", 3)
    assert len(loads) == 3 and seen["checks"][0] == ["r-vol", "r-ret"]
    assert s["runs"]["realized"]["load"]["exit_code"] == 3


def test_a_failed_check_is_exit_4_and_the_loads_stand(tmp_path, ready):
    def checks(run_ids, as_of):
        raise RuntimeError("forecast_target_window broke")

    stub, loads = _loads()
    s, seen = _run(tmp_path, _Norn(ANSWERS), stub, checks=checks)
    assert (s["status"], s["exit_code"]) == ("check_failed", 4)
    assert len(loads) == 3 and seen["retain"]
    assert "forecast_target_window broke" in s["alerts"][0]


def test_a_dorq_warning_is_an_alert_not_a_failure(tmp_path, ready):
    def checks(run_ids, as_of):
        return {"status": "ok", "dorq": {"status": "failed", "warning": "boom"}}

    stub, _ = _loads()
    s, _ = _run(tmp_path, _Norn(ANSWERS), stub, checks=checks)
    assert (s["status"], s["exit_code"]) == ("loaded", 0)
    assert s["alerts"] == ["dorq: boom"]


def test_a_failed_sweep_is_said_and_does_not_stop_the_night(tmp_path, ready):
    stub, _ = _loads()
    s, _ = _run(tmp_path, _Norn(ANSWERS), stub, dq_sweep="failed")
    assert s["status"] == "loaded" and s["plan"]["dq_sweep"] == "failed"
    assert any("fafnir-dq failed tonight" in n for n in s["plan"]["notes"])


def test_a_dry_run_plans_and_runs_nothing(tmp_path, ready):
    norn = _Norn(ANSWERS)
    stub, loads = _loads()
    s, seen = _run(tmp_path, norn, stub, dry_run=True)
    assert (s["status"], s["exit_code"]) == ("planned", 0)
    assert norn.calls == [] and loads == [] and seen == {}


@pytest.mark.parametrize(
    "status, code",
    [
        ("no_production_model", 0),
        ("gap_too_large", 1),
        ("not_backfilled", 1),
        ("no_complete_session", 1),
    ],
)
def test_a_night_that_is_not_ready_runs_nothing(tmp_path, ready, status, code):
    ready["plan"] = nightly.Plan(status, notes=["why"])
    norn = _Norn(ANSWERS)
    s, seen = _run(tmp_path, norn, _loads()[0])
    assert (s["status"], s["exit_code"]) == (status, code)
    assert norn.calls == [] and seen == {}
    assert bool(s["alerts"]) == bool(code)


# -- scoring ---------------------------------------------------------------------------
def _scored_answers(diagnose_ret=(0, {"run_id": "s-ret", "breaches": []})):
    answers = dict(ANSWERS)
    answers[("score", "score")] = (
        0,
        {
            "as_of": "2027-01-29",
            "targets": {"run_id": "s-t", "artifact": "/art/s-t"},
            "models": [
                {"model": "us_ret_v1@2", "run_id": "s-ret", "artifact": "/art/s-ret"},
                {"model": "us_vol_v1@1", "run_id": "s-vol", "artifact": "/art/s-vol"},
            ],
            "not_matured": 12,
            "purpose": "score",
        },
    )
    answers[("diagnose", "/art/s-vol")] = (0, {"run_id": "s-vol", "breaches": []})
    answers[("diagnose", "/art/s-ret")] = diagnose_ret
    return answers


def _runs(**provenance):
    return [
        {"run_id": r, "provenance": v, "date_from": None, "date_to": None}
        for r, v in provenance.items()
    ]


def _inputs(cfg, *, missing=(), rescore=None):
    runs = {
        "us_vol_v1@1": _runs(**{"b-2026": "backfilled", "d-0128": "mixed"}),
        "us_ret_v1@2": _runs(**{"b-ret": "backfilled", "d-ret": "live"}),
    }
    for r in ("b-2026", "d-0128", "b-ret", "d-ret"):
        if r not in missing:
            (Path(cfg.forecast_artifact_dir) / r).mkdir(parents=True, exist_ok=True)

    def read(p):
        return {
            "score": {"months": (D(2026, 10, 1), D(2027, 1, 1)), "runs": runs},
            "rescore_pending": rescore,
        }

    return read


def test_a_night_scores_its_matured_months_loads_them_and_diagnoses(tmp_path, ready):
    cfg = _cfg(tmp_path)
    norn = _Norn(_scored_answers())
    stub, loads = _loads()
    s, seen = _run(tmp_path, norn, stub, cfg=cfg, score_inputs=_inputs(cfg))
    assert (s["status"], s["exit_code"]) == ("loaded", 0), s["alerts"]
    assert norn.commands()[-3:] == [
        ("score", "score"),
        ("diagnose", "/art/s-ret"),
        ("diagnose", "/art/s-vol"),
    ]
    args = norn.call("score", "score")
    opt = {}
    for i in range(4, len(args) - 1):
        if args[i].startswith("--") and args[i] != "--artifact":
            opt[args[i]] = args[i + 1]
    assert opt["--as-of"] == "2027-01-29" and opt["--run-type"] == "daily"
    assert (opt["--from"], opt["--to"]) == ("2026-10", "2027-01")
    assert opt["--out"] == cfg.forecast_artifact_dir
    arts = [args[i + 1] for i, a in enumerate(args) if a == "--artifact"]
    art = Path(cfg.forecast_artifact_dir)
    assert arts == [str(art / r) for r in ("b-2026", "b-ret", "d-0128", "d-ret")]
    # fafnir's provenance, a caught-up (mixed) run scored as backfilled.
    assert json.loads(Path(opt["--provenance"]).read_text()) == {
        "b-2026": "backfilled",
        "b-ret": "backfilled",
        "d-0128": "backfilled",
        "d-ret": "live",
    }
    # The targets first, then each model's accuracy; the checks see them all.
    assert loads[3:] == ["/art/s-t", "/art/s-ret", "/art/s-vol"]
    assert seen["checks"][0][3:] == ["s-t", "s-ret", "s-vol"]
    assert s["score"]["score"]["not_matured"] == 12
    assert s["diagnose"]["breach_count"] == 0


def test_a_breach_is_reported_and_every_load_kept(tmp_path, ready):
    cfg = _cfg(tmp_path)
    breach = {"series": "sec_vol_ewma", "name": "var_coverage_p", "value": 0.001}
    answers = _scored_answers(
        diagnose_ret=(5, {"error": {"run_id": "s-ret", "breaches": [breach]}})
    )
    stub, loads = _loads()
    s, _ = _run(tmp_path, _Norn(answers), stub, cfg=cfg, score_inputs=_inputs(cfg))
    assert (s["status"], s["exit_code"]) == ("loaded_with_breaches", 0)
    assert s["diagnose"]["breach_count"] == 1 and len(loads) == 6
    assert "1 diagnostic threshold(s) breached" in s["alerts"][0]


def test_a_failed_diagnose_is_exit_1_and_keeps_the_loads(tmp_path, ready):
    cfg = _cfg(tmp_path)
    answers = _scored_answers(diagnose_ret=(1, {"error": {"message": "x"}}))
    stub, loads = _loads()
    s, _ = _run(tmp_path, _Norn(answers), stub, cfg=cfg, score_inputs=_inputs(cfg))
    assert (s["status"], s["exit_code"]) == ("diagnose_failed", 1)
    assert len(loads) == 6


def test_a_pruned_artifact_stops_the_scoring_not_the_night(tmp_path, ready):
    cfg = _cfg(tmp_path)
    norn = _Norn(_scored_answers())
    stub, loads = _loads()
    s, seen = _run(
        tmp_path, norn, stub, cfg=cfg, score_inputs=_inputs(cfg, missing={"b-ret"})
    )
    assert (s["status"], s["exit_code"]) == ("score_failed", 3)
    assert ("score", "score") not in norn.commands()
    assert loads == ["/art/r-real", "/art/r-vol", "/art/r-ret"]
    assert "no longer in" in s["alerts"][0] and "b-ret" in s["alerts"][0]
    assert seen["checks"][0] == ["r-real", "r-vol", "r-ret"]


@pytest.mark.parametrize("rc, code", [(1, 1), (3, 3), (4, 4)])
def test_a_failed_score_keeps_the_forecasts(tmp_path, ready, rc, code):
    cfg = _cfg(tmp_path)
    answers = dict(ANSWERS)
    answers[("score", "score")] = (rc, {"error": {"message": "not whole"}})
    stub, loads = _loads()
    s, _ = _run(tmp_path, _Norn(answers), stub, cfg=cfg, score_inputs=_inputs(cfg))
    assert (s["status"], s["exit_code"]) == ("score_failed", code)
    assert loads == ["/art/r-real", "/art/r-vol", "/art/r-ret"]
    assert "not whole" in s["alerts"][0]


def test_resolved_pending_targets_are_rescored_and_loaded(tmp_path, ready):
    cfg = _cfg(tmp_path)
    answers = _scored_answers()
    answers[("score", "rescore_pending")] = (
        0,
        {
            "targets": {"run_id": "p-t", "artifact": "/art/p-t"},
            "models": [{"model": "us_vol_v1@1", "artifact": "/art/p-vol"}],
            "purpose": "rescore_pending",
        },
    )
    answers[("diagnose", "/art/p-vol")] = (0, {"run_id": "p-vol", "breaches": []})
    rescore = {
        "months": (D(2026, 6, 1), D(2026, 6, 1)),
        "targets": 2,
        "runs": {"us_vol_v1@1": _runs(**{"b-2026": "backfilled"})},
    }
    norn = _Norn(answers)
    stub, loads = _loads()
    s, _ = _run(
        tmp_path, norn, stub, cfg=cfg, score_inputs=_inputs(cfg, rescore=rescore)
    )
    assert (s["status"], s["exit_code"]) == ("loaded", 0), s["alerts"]
    args = norn.call("score", "rescore_pending")
    assert args[args.index("--from") + 1] == "2026-06"
    assert [args[i + 1] for i, a in enumerate(args) if a == "--artifact"] == [
        str(Path(cfg.forecast_artifact_dir) / "b-2026")
    ]
    assert loads[-2:] == ["/art/p-t", "/art/p-vol"]
    assert ("diagnose", "/art/p-vol") in norn.commands()


def test_a_pending_register_that_cannot_be_read_is_an_alert(tmp_path, ready):
    cfg = _cfg(tmp_path)
    note = {"note": "pending targets not rescored: no production factor model"}
    stub, _ = _loads()
    s, _ = _run(
        tmp_path,
        _Norn(_scored_answers()),
        stub,
        cfg=cfg,
        score_inputs=_inputs(cfg, rescore=note),
    )
    assert (s["status"], s["exit_code"]) == ("loaded", 0)
    assert s["alerts"] == [note["note"]]


def test_a_night_with_nothing_to_compute_still_scores(tmp_path, ready):
    cfg = _cfg(tmp_path)
    plan = _plan(**{k: [] for k in ("realized", "us_vol_v1@1", "us_ret_v1@2")})
    plan.status = "nothing_to_do"
    ready["plan"] = plan
    norn = _Norn(_scored_answers())
    stub, loads = _loads()
    s, _ = _run(tmp_path, norn, stub, cfg=cfg, score_inputs=_inputs(cfg))
    assert (s["status"], s["exit_code"]) == ("loaded", 0)
    assert [c for c, _ in norn.commands() if c == "compute"] == []
    assert loads == ["/art/s-t", "/art/s-ret", "/art/s-vol"]
    # With nothing to score either, the night is what the plan said.
    stub, loads = _loads()
    s, _ = _run(tmp_path, _Norn(ANSWERS), stub, cfg=cfg)
    assert (s["status"], s["exit_code"]) == ("nothing_to_do", 0) and loads == []


# -- the preflight ------------------------------------------------------------------------
def test_a_directory_on_the_root_filesystem_stops_the_night(tmp_path, ready):
    # Every directory of _cfg is under tmp_path: with tmp_path's filesystem as the
    # root, each one is refused, and nothing runs.
    norn = _Norn(ANSWERS)
    s, seen = _run(tmp_path, norn, _loads()[0], root=tmp_path)
    assert (s["status"], s["exit_code"]) == ("misconfigured", 2)
    for name in ("store_dir", "artifact_dir", "norn_state_dir", "norn_work_dir"):
        assert f"[forecast] {name} (" in s["alerts"][0]
    assert "dq_output_dir" in s["alerts"][0]
    assert norn.calls == [] and seen == {}
    assert not (tmp_path / "work").exists()


def test_a_missing_norn_or_dsn_stops_the_night(tmp_path, ready):
    cfg = _cfg(tmp_path, norn_bin=str(tmp_path / "absent"), norn_dsn="")
    s, _ = _run(tmp_path, _Norn(ANSWERS), _loads()[0], cfg=cfg)
    assert (s["status"], s["exit_code"]) == ("misconfigured", 2)
    assert "norn_bin" in s["alerts"][0] and "norn_dsn" in s["alerts"][0]


def test_the_summary_is_the_latest_and_a_line_of_history(tmp_path):
    log = tmp_path / "log"
    for day in (D(2027, 1, 28), D(2027, 1, 29)):
        nightly.write_summary({"status": "loaded", "exit_code": 0, "today": day}, log)
    assert nightly.read_summary(str(log))["today"] == "2027-01-29"
    lines = (log / nightly.HISTORY_NAME).read_text().splitlines()
    assert [json.loads(x)["today"] for x in lines] == ["2027-01-28", "2027-01-29"]
    assert nightly.read_summary(str(tmp_path / "none")) is None


# -- against the warehouse ----------------------------------------------------------------
@pytest.fixture()
def production(fdb, load, migrated_dsn):  # noqa: F811
    """golden_vol@1 production, its backfill and the realized set loaded (both end
    2025-01-31), and bars for norn's 50 securities from 2025-01-02 to 2025-02-07,
    the last session's load cut short (10 of 50)."""
    from fafnir.db import repository as repo

    _sync(fdb)
    assert load("golden_vol.1").status == "loaded"
    assert load("realized").status == "loaded"
    fdb.execute("ALTER TABLE forecast.model_def DISABLE TRIGGER USER")
    fdb.execute(
        "UPDATE forecast.model_def SET status = 'production', promoted_at = now()"
    )
    fdb.execute("ALTER TABLE forecast.model_def ENABLE TRIGGER USER")
    days = [
        d
        for d in (D(2025, 1, 2) + dt.timedelta(days=i) for i in range(37))
        if d.weekday() < 5 and d != D(2025, 1, 20)
    ]
    rows = []
    for day in days:
        for sid in range(1001, 1051 if day != D(2025, 2, 7) else 1011):
            rows.append(
                {
                    "security_id": sid,
                    "trade_date": day,
                    "open": Decimal("10"),
                    "high": Decimal("10"),
                    "low": Decimal("10"),
                    "close": Decimal("10"),
                    "volume": 1000,
                }
            )
    repo.upsert_daily_prices(fdb, rows)
    return {"db": fdb, "dsn": migrated_dsn}


def _rc(tmp_path, **forecast):
    from fafnir.config import FafnirConfig

    lines = ["[forecast]"] + [f"{k} = {json.dumps(v)}" for k, v in forecast.items()]
    rc = tmp_path / "fafnirrc"
    rc.write_text("\n".join(lines) + "\n")
    return FafnirConfig(str(rc))


@pytest.mark.integration
def test_the_plan_reads_the_warehouse(production, tmp_path):
    from fafnir.db.connection import Database

    cfg = _rc(tmp_path, nightly_models=["golden_vol", "us_ret_v1"])
    with Database(production["dsn"]) as db:
        plan = nightly.plan(db, cfg, D(2025, 2, 7))
    assert plan.status == "ready", plan.notes
    assert plan.latest_session == D(2025, 2, 7)
    assert plan.price_session == D(2025, 2, 6)  # the 7th holds 10 bars of 50
    assert plan.skipped == ["us_ret_v1"]
    feb = [D(2025, 2, d) for d in (3, 4, 5, 6)]
    assert {t.key: (t.last_promoted_origin, t.origins) for t in plan.targets} == {
        "realized": (D(2025, 1, 31), feb),
        "golden_vol@1": (D(2025, 1, 31), feb),
    }
    registry = json.loads((F.FIXTURES / "registry.json").read_text("utf-8"))
    assert plan.targets[1].model["config_hash"] == registry["models"][0]["config_hash"]
    assert plan.month_end is False

    cfg = _rc(tmp_path, nightly_models=["golden_vol"], nightly_max_sessions=3)
    with Database(production["dsn"]) as db:
        assert nightly.plan(db, cfg, D(2025, 2, 7)).status == "gap_too_large"


@pytest.mark.integration
def test_the_scoring_inputs_read_the_warehouse(production, tmp_path, monkeypatch):
    from fafnir.db.connection import Database

    monkeypatch.setenv("FAFNIR_DSN", production["dsn"])
    cfg = _rc(tmp_path, nightly_models=["golden_vol"])
    with Database(production["dsn"]) as db:
        plan = nightly.plan(db, cfg, D(2025, 2, 7))
    inputs = nightly._score_inputs(cfg)(plan)
    # 63 sessions back from 2025-02-06 is 2024-11-04: November to February scored;
    # the golden backfill holds every origin of them, and the refits before.
    assert inputs["score"]["months"] == (D(2024, 11, 1), D(2025, 2, 1))
    ((key, runs),) = inputs["score"]["runs"].items()
    assert key == "golden_vol@1"
    assert [(r["run_id"], r["provenance"]) for r in runs] == [
        (F.MODEL_RUN, "backfilled")
    ]
    assert inputs["rescore_pending"] is None  # no open pending target


@pytest.mark.integration
def test_a_caught_up_night_is_one_run_its_earlier_origin_backfilled(
    fdb, store, migrated_dsn, tmp_path, monkeypatch  # noqa: F811
):
    """A missed night: the 30th was never computed, so the 31st's night computes
    both in one daily run. Promoted on the evening of the 31st, the loader stores
    the 30th backfilled (its next open has passed) and the 31st live."""
    from fafnir.ingest import forecasts as loader

    _sync(fdb)
    art = F.variant(tmp_path / "out", run_type="daily", origins=[JAN_30, JAN_31])
    model = fdb.fetchone(
        "SELECT model_id, name, version, model_family, config_hash"
        " FROM forecast.model_def"
    )
    key = f"{model['name']}@{model['version']}"
    monkeypatch.setattr(
        nightly,
        "plan",
        lambda db, cfg, today: nightly.Plan(
            "ready",
            price_session=JAN_31,
            latest_session=JAN_31,
            month_end=True,
            targets=[
                nightly.Target("realized", None, JAN_31),
                nightly.Target(key, model, D(2025, 1, 29), [JAN_30, JAN_31]),
            ],
        ),
    )
    norn = _Norn(
        {
            ("registry", key): _export(model),
            ("compute", key): (0, {"run_id": art.name, "artifact": str(art)}),
        }
    )
    evening = dt.datetime(2025, 1, 31, 23, 20, tzinfo=loader.NEW_YORK)
    cfg = _cfg(tmp_path, dsn=migrated_dsn)
    s, _ = _run(
        tmp_path,
        norn,
        lambda path: loader.load_artifact(migrated_dsn, store, Path(path), now=evening),
        cfg=cfg,
    )
    assert (s["status"], s["exit_code"]) == ("loaded", 0), s["alerts"]
    assert norn.commands() == [("registry", key), ("compute", key)]
    run = s["runs"][key]
    assert run["catch_up_origins"] == [JAN_30]
    assert run["provenance"] == "mixed"
    designated = {
        r["origin_date"]: r["provenance"]
        for r in fdb.fetchall(
            "SELECT origin_date, provenance FROM forecast.designated_run "
            "WHERE run_id = %s",
            (art.name,),
        )
    }
    assert designated == {JAN_30: "backfilled", JAN_31: "live"}


@pytest.mark.integration
def test_the_status_reports_a_model_behind_its_prices(
    production, tmp_path, monkeypatch
):
    from fafnir.db.connection import Database

    log = tmp_path / "log"
    monkeypatch.setenv("FAFNIR_DSN", production["dsn"])
    monkeypatch.setenv("FAFNIR_LOG_DIR", str(log))
    cfg = _rc(tmp_path, store_dir=str(tmp_path / "store"))
    nightly.write_summary(
        {
            "status": "compute_failed",
            "exit_code": 1,
            "finished_at": "2025-02-07T04:20:00+00:00",
            "alerts": ["norn compute golden_vol@1 exited 1"],
        },
        str(log),
    )
    with Database(production["dsn"]) as db:
        report = nightly.status(db, cfg, D(2025, 2, 7))
    assert report["price_session"] == D(2025, 2, 6)
    (model,) = report["models"]
    assert model["last_origin"] == D(2025, 1, 31) and "config" not in model
    problems = "\n".join(report["problems"])
    assert "golden_vol@1's latest origin is 2025-01-31, 4 session(s) behind" in problems
    assert "the last nightly forecast step" in problems and "compute_failed" in problems
