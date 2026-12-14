"""The nightly regime step (ADR 0036 §4, EI-14).

What could go silently wrong: a night that computes a date before its vintage was
usable (look-ahead), or skips one (a hole in the real-time path); a draft or an
edited model file run as if it were the published version; a step that failed but
reported success; a re-run of a loaded night that did the work again. The plan's
rules are tested as pure functions, the run's exit-code handling with a stub ``fu``
and a stub load, and the plan and a whole night against the warehouse with the
real loader (those need FAFNIR_TEST_DSN). Every value and date is invented.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from pathlib import Path
from test.fafnir import test_regime_load as rlt
from test.fafnir.test_regime_load import built  # noqa: F401
from types import SimpleNamespace

import pytest

from fafnir.regime import nightly
from fafnir.regime.artifact import regime_config_hash
from fafnir.regime.load import LoadResult

D = dt.date
DOCUMENT = {
    "kind": "regime",
    "name": "us_cycle_v1",
    "input": {
        "code": "EI_COINCIDENT",
        "derivation_version": 1,
        "transform": "log_diff",
    },
}
HASH = regime_config_hash(DOCUMENT)
MODEL = {
    "name": "us_cycle_v1",
    "version": "1",
    "config_hash": HASH,
    "input_code": "EI_COINCIDENT",
    "derivation_version": 1,
}


def _model_file(tmp_path: Path, **over) -> Path:
    data = {
        "name": "us_cycle_v1",
        "version": "1",
        "status": "published",
        "config_hash": HASH,
        "predecessor": None,
        "document": DOCUMENT,
    }
    data.update(over)
    path = tmp_path / "us_cycle_v1-1.json"
    path.write_text(json.dumps(data))
    return path


# -- the model file -------------------------------------------------------------------
def test_a_published_file_names_the_nights_model(tmp_path):
    assert nightly.read_model_file(str(_model_file(tmp_path))) == MODEL


@pytest.mark.parametrize(
    "over, code, says",
    [
        ({"status": "draft"}, 3, "a draft runs only as research"),
        ({"config_hash": "f" * 64}, 3, "the file was edited"),
        (
            {"document": {**DOCUMENT, "input": {"code": "EI_COINCIDENT"}}},
            3,
            "derivation",
        ),
    ],
)
def test_a_draft_or_an_edited_file_is_never_the_nights_model(
    tmp_path, over, code, says
):
    if "document" in over:
        over["config_hash"] = regime_config_hash(over["document"])
    with pytest.raises(nightly.ModelFileError) as exc:
        nightly.read_model_file(str(_model_file(tmp_path, **over)))
    assert exc.value.exit_code == code and says in str(exc.value)


def test_a_missing_or_garbled_file_is_a_configuration_error(tmp_path):
    with pytest.raises(nightly.ModelFileError) as exc:
        nightly.read_model_file(str(tmp_path / "absent.json"))
    assert exc.value.exit_code == 2
    bad = tmp_path / "bad.json"
    bad.write_text("{")
    with pytest.raises(nightly.ModelFileError) as exc:
        nightly.read_model_file(str(bad))
    assert exc.value.exit_code == 2


# -- the plan -----------------------------------------------------------------------
REGISTERED = {"model_id": 7, "config_hash": HASH}


def _decide(last=D(2026, 11, 2), available=(), today=D(2026, 12, 14), **kw):
    kw.setdefault("max_runs", 10)
    return nightly.decide(
        MODEL, kw.pop("registered", REGISTERED), last, list(available), today, **kw
    )


def test_each_date_a_vintage_became_usable_after_the_last_run_is_computed():
    # Usable the day after it became known (ADR 0032 §3): a vintage known on
    # 2026-12-02 is first used as of 2026-12-03, never as of 2026-12-02.
    plan = _decide(
        available=[D(2026, 11, 1), D(2026, 11, 5), D(2026, 12, 2), D(2026, 12, 2)]
    )
    assert plan.status == "ready"
    assert plan.as_of_dates == [D(2026, 11, 6), D(2026, 12, 3)]
    assert plan.latest_available_on == D(2026, 12, 2)


def test_a_vintage_known_today_waits_for_tomorrows_night():
    plan = _decide(available=[D(2026, 12, 14)])
    assert plan.status == "nothing_to_do" and plan.as_of_dates == []
    plan = _decide(available=[D(2026, 12, 13)])
    assert plan.as_of_dates == [D(2026, 12, 14)]


def test_a_date_already_run_is_not_run_again():
    plan = _decide(last=D(2026, 12, 3), available=[D(2026, 12, 2)])
    assert plan.status == "nothing_to_do"


def test_a_long_gap_is_a_backfill_not_a_night():
    days = [D(2026, 11, 3) + dt.timedelta(days=i) for i in range(5)]
    plan = _decide(available=days, max_runs=4)
    assert plan.status == "gap_too_large" and "backfill" in plan.notes[0]
    assert len(plan.as_of_dates) == 5


def test_no_history_and_another_document_are_told_apart():
    assert _decide(registered=None, last=None).status == "not_backfilled"
    assert _decide(last=None).status == "not_backfilled"
    other = {"model_id": 7, "config_hash": "e" * 64}
    plan = _decide(registered=other)
    assert plan.status == "model_mismatch" and "e" * 64 in plan.notes[0]


# -- the run: what each step's exit code does -----------------------------------------
class _FakeDb:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _cfg(tmp_path, **over):
    fu = tmp_path / "fu"
    fu.write_text("#!/bin/sh\n")
    fu.chmod(0o755)
    values = dict(
        dsn="dbname=x",
        log_dir=str(tmp_path / "log"),
        fu_bin=str(fu),
        fu_dsn="dbname=x user=fu",
        regime_artifact_dir=str(tmp_path / "artifacts"),
        regime_nightly_max_runs=10,
    )
    values.update(over)
    if "regime_model_file" not in values:
        values["regime_model_file"] = str(_model_file(tmp_path))
    return SimpleNamespace(**values)


class _Fu:
    """A stub ``fu regime compute``: an exit code per as-of date."""

    def __init__(self, codes=None):
        self.codes = codes or {}
        self.calls = []

    def __call__(self, args):
        as_of = args[args.index("--as-of") + 1]
        self.calls.append(args)
        rc = self.codes.get(as_of, 0)
        doc = (
            {"run_id": f"r-{as_of}", "artifact": f"/art/r-{as_of}", "new": True}
            if rc == 0
            else {"error": {"message": "refused"}}
        )
        return subprocess.CompletedProcess(args, rc, stdout=json.dumps(doc), stderr="")


DATES = [D(2026, 12, 3), D(2026, 12, 10)]


@pytest.fixture()
def ready(monkeypatch):
    plan = nightly.Plan(
        "ready", model=MODEL, last_as_of=D(2026, 11, 2), as_of_dates=DATES
    )
    monkeypatch.setattr(nightly, "plan", lambda db, model, today, max_runs: plan)
    monkeypatch.setattr("fafnir.db.connection.Database", lambda dsn: _FakeDb())
    return plan


def _loads(codes=None):
    loads = []

    def load(path):
        loads.append(path)
        code = (codes or {}).get(path, 0)
        status = "loaded" if code == 0 else "dq_failed"
        return LoadResult(status, code, run_id=path.rsplit("/", 1)[1], message=status)

    return load, loads


def test_a_night_computes_and_loads_each_date_oldest_first(tmp_path, ready):
    fu = _Fu()
    load, loads = _loads()
    cfg = _cfg(tmp_path)
    s = nightly.run(cfg, D(2026, 12, 14), runner=fu, load=load)
    assert (s["status"], s["exit_code"]) == ("loaded", 0)
    assert loads == ["/art/r-2026-12-03", "/art/r-2026-12-10"]
    first = fu.calls[0]
    assert first[1:5] == ["--format", "json", "regime", "compute"]
    for flag, value in (
        ("--as-of", "2026-12-03"),
        ("--run-type", "daily"),
        ("--model-file", cfg.regime_model_file),
        ("--dsn", cfg.fu_dsn),
        ("--out", cfg.regime_artifact_dir),
    ):
        assert first[first.index(flag) + 1] == value
    assert [r["run_id"] for r in s["runs"]] == ["r-2026-12-03", "r-2026-12-10"]
    assert s["label"] == "filtered probability; not a forecast"


@pytest.mark.parametrize("rc, code", [(3, 3), (4, 4), (6, 1)])
def test_a_refused_compute_stops_the_night_and_keeps_what_loaded(
    tmp_path, ready, rc, code
):
    fu = _Fu({"2026-12-10": rc})
    load, loads = _loads()
    s = nightly.run(_cfg(tmp_path), D(2026, 12, 14), runner=fu, load=load)
    assert (s["status"], s["exit_code"]) == ("compute_failed", code)
    assert loads == ["/art/r-2026-12-03"]
    assert "--as-of 2026-12-10" in s["alerts"][0] and "refused" in s["alerts"][0]


@pytest.mark.parametrize("code", [1, 3, 4])
def test_a_refused_load_stops_the_night_before_the_next_date(tmp_path, ready, code):
    fu = _Fu()
    load, loads = _loads({"/art/r-2026-12-03": code})
    s = nightly.run(_cfg(tmp_path), D(2026, 12, 14), runner=fu, load=load)
    assert (s["status"], s["exit_code"]) == ("load_failed", code)
    assert len(fu.calls) == 1 and loads == ["/art/r-2026-12-03"]


def test_an_unset_model_file_is_a_quiet_no_op(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "fafnir.db.connection.Database",
        lambda dsn: pytest.fail("an unset model file reads nothing"),
    )
    fu = _Fu()
    s = nightly.run(_cfg(tmp_path, regime_model_file=""), D(2026, 12, 14), runner=fu)
    assert (s["status"], s["exit_code"]) == ("not_configured", 0)
    assert fu.calls == [] and s["alerts"] == []


def test_a_draft_model_file_runs_nothing(tmp_path, ready):
    cfg = _cfg(tmp_path, regime_model_file=str(_model_file(tmp_path, status="draft")))
    fu = _Fu()
    s = nightly.run(cfg, D(2026, 12, 14), runner=fu)
    assert (s["status"], s["exit_code"]) == ("model_file_invalid", 3)
    assert fu.calls == []


def test_a_step_that_is_not_configured_says_what_is_missing(tmp_path, ready):
    fu = _Fu()
    s = nightly.run(_cfg(tmp_path, fu_dsn=""), D(2026, 12, 14), runner=fu)
    assert (s["status"], s["exit_code"]) == ("misconfigured", 2)
    assert "fu_dsn" in s["alerts"][0] and fu.calls == []


@pytest.mark.parametrize(
    "status, code",
    [
        ("nothing_to_do", 0),
        ("not_backfilled", 1),
        ("gap_too_large", 1),
        ("model_mismatch", 3),
    ],
)
def test_a_night_that_is_not_ready_runs_nothing(tmp_path, monkeypatch, status, code):
    monkeypatch.setattr(
        nightly,
        "plan",
        lambda db, model, today, max_runs: nightly.Plan(status, notes=["why"]),
    )
    monkeypatch.setattr("fafnir.db.connection.Database", lambda dsn: _FakeDb())
    fu = _Fu()
    s = nightly.run(_cfg(tmp_path), D(2026, 12, 14), runner=fu)
    assert (s["status"], s["exit_code"]) == (status, code)
    assert fu.calls == [] and bool(s["alerts"]) == bool(code)


def test_the_dry_run_plans_and_runs_nothing(tmp_path, ready):
    fu = _Fu()
    s = nightly.run(_cfg(tmp_path), D(2026, 12, 14), dry_run=True, runner=fu)
    assert (s["status"], s["exit_code"]) == ("planned", 0)
    assert s["plan"]["as_of_dates"] == DATES and fu.calls == []


def test_the_summary_is_the_latest_and_a_line_of_history(tmp_path):
    log = tmp_path / "log"
    for day in (D(2026, 12, 1), D(2026, 12, 2)):
        nightly.write_summary(
            {"status": "loaded", "exit_code": 0, "today": day}, str(log)
        )
    assert nightly.read_summary(str(log))["today"] == "2026-12-02"
    lines = (log / nightly.HISTORY_NAME).read_text().splitlines()
    assert [json.loads(x)["today"] for x in lines] == ["2026-12-01", "2026-12-02"]


# -- against the warehouse ------------------------------------------------------------
@pytest.mark.integration
def test_a_night_on_the_warehouse_loads_each_new_date_then_has_nothing_to_do(
    request, tmp_path
):
    """A backfill run as of T1 starts the path. The night computes the day after
    each composite vintage known since, up to today, through a stub ``fu`` whose
    artifacts carry the input fafnir serves as of each date, loads them with the
    real loader, and a second night finds nothing to do."""
    from fafnir.db.connection import Database
    from fafnir.regime import load as rl

    db = request.getfixturevalue("built").db
    first = rl.load_regime_artifact(
        db.dsn,
        rlt._artifact(tmp_path, db, as_of=rlt.T1, name="b1", run_type="backfill"),
    )
    assert first.exit_code == 0, first.message
    manifest = json.loads((tmp_path / "b1" / "manifest.json").read_text())
    path = tmp_path / "us_cycle_v1-1.json"
    path.write_text(
        json.dumps(
            {
                "name": "us_cycle_v1",
                "version": "1",
                "status": "published",
                "config_hash": manifest["model"]["config_hash"],
                "predecessor": None,
                "document": manifest["model"]["document"],
            }
        )
    )
    known = [
        r["available_on"]
        for r in db.fetchall(
            "SELECT DISTINCT v.available_on FROM core.indicator_vintage v "
            "JOIN core.indicator_series s USING (indicator_id) "
            "WHERE s.code = %s AND v.derivation_version = 1 ORDER BY 1",
            (rlt.CODE,),
        )
    ]
    usable = [d + dt.timedelta(days=1) for d in known]
    usable = [d for d in usable if d > dt.date.fromisoformat(rlt.T1)]
    assert len(usable) >= 3, usable
    today = usable[1]

    model = nightly.read_model_file(str(path))
    with Database(db.dsn) as conn:
        plan = nightly.plan(conn, model, today, max_runs=10)
        assert plan.status == "ready"
        assert plan.last_as_of == dt.date.fromisoformat(rlt.T1)
        assert plan.as_of_dates == usable[:2]
        assert nightly.plan(conn, model, today, max_runs=1).status == "gap_too_large"

    def fu(args):
        as_of = args[args.index("--as-of") + 1]
        art = rlt._artifact(tmp_path, db, as_of=as_of, name=f"d{as_of}")
        run_id = json.loads((art / "manifest.json").read_text())["run_id"]
        doc = {"run_id": run_id, "artifact": str(art), "new": True}
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(doc), stderr="")

    cfg = _cfg(tmp_path, dsn=db.dsn, fu_dsn=db.dsn, regime_model_file=str(path))
    night = nightly.run(cfg, today, runner=fu)
    assert (night["status"], night["exit_code"]) == ("loaded", 0), night["alerts"]
    rows = db.fetchall(
        "SELECT DISTINCT as_of, run_type FROM mart.v_regime_realtime ORDER BY as_of"
    )
    assert [(r["as_of"], r["run_type"]) for r in rows] == [
        (dt.date.fromisoformat(rlt.T1), "backfill"),
        (usable[0], "daily"),
        (usable[1], "daily"),
    ]

    def no_fu(args):
        pytest.fail("a loaded night computes nothing again")

    again = nightly.run(cfg, today, runner=no_fu)
    assert (again["status"], again["exit_code"]) == ("nothing_to_do", 0)

    with Database(db.dsn) as conn:
        report = nightly.status(conn, cfg, today)
    (m,) = report["models"]
    assert m["latest"]["as_of"] == usable[1]
    assert m["latest"]["label"] == "filtered probability; not a forecast"
    assert set(m["latest"]["filtered_probability"]) == {"contraction", "expansion"}
