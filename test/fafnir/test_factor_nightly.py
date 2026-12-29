"""The nightly factor step's decisions (ADR 0029 §3, M10).

What could go silently wrong: computing a session whose price load did not finish;
computing a model other than the production version; a step that failed but
reported success, or a breach that undid a load; a re-run of a loaded night that
did the work again. The plan's rules are tested as pure functions, the run's
exit-code handling with a stub ``fu`` and a stub load, and the plan and the status
against the warehouse (those need FAFNIR_TEST_DSN).
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from decimal import Decimal
from test.duk.factor_support import factor_calendar, factor_loaded  # noqa: F401
from types import SimpleNamespace

import pytest

from fafnir.config import FafnirConfig
from fafnir.factor import nightly
from fafnir.ingest.factors import LoadResult

D = dt.date
MODEL = {
    "model_id": 1,
    "name": "us_equity_v1",
    "version": "1",
    "config_hash": "a" * 64,
    "start_date": D(1999, 1, 4),
}


def _weekdays(end: dt.date, n: int) -> list[dt.date]:
    """``n`` weekdays ending on ``end``, newest first."""
    out, day = [], end
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day -= dt.timedelta(days=1)
    return out


def _after(sessions: list[dt.date]):
    return lambda a, b: sorted(d for d in sessions if a < d <= b)


# -- which session's load is complete -----------------------------------------------
def test_a_session_with_a_partial_price_load_is_never_computed():
    recent = _weekdays(D(2026, 12, 2), 8)
    bars = {d: 11_000 for d in recent}
    # 2026-12-02's night was killed inside the price load: a fraction of the bars.
    bars[D(2026, 12, 2)] = 5_200
    day, notes = nightly.complete_session(recent, bars, 0.95)
    assert day == D(2026, 12, 1)
    assert "2026-12-02: price load incomplete" in notes[0]


def test_a_complete_session_is_judged_against_the_median_of_the_five_before():
    recent = _weekdays(D(2026, 12, 2), 8)
    bars = {d: 10_000 for d in recent}
    bars[D(2026, 12, 2)] = 9_600  # 96% of the median: complete
    assert nightly.complete_session(recent, bars, 0.95)[0] == D(2026, 12, 2)


def test_a_session_with_nothing_before_it_cannot_be_vouched_for():
    day, notes = nightly.complete_session([D(2026, 12, 2)], {D(2026, 12, 2): 10}, 0.95)
    assert day is None and "no earlier session" in notes[0]


# -- the plan -----------------------------------------------------------------------
def _decide(last, bars_last=11_000, *, max_sessions=10, model=MODEL):
    recent = _weekdays(D(2026, 12, 2), 15)
    bars = {d: 11_000 for d in recent}
    bars[recent[0]] = bars_last
    return nightly.decide(
        model,
        last,
        recent,
        bars,
        _after(recent),
        min_share=0.95,
        max_sessions=max_sessions,
    )


def test_the_night_computes_the_sessions_after_the_last_promoted_one():
    plan = _decide(D(2026, 11, 27))
    assert plan.status == "ready"
    assert plan.sessions == [D(2026, 11, 30), D(2026, 12, 1), D(2026, 12, 2)]


def test_an_incomplete_load_tonight_stops_the_range_at_the_session_before():
    plan = _decide(D(2026, 11, 27), bars_last=40)
    assert plan.status == "ready"
    assert plan.date_to == D(2026, 12, 1)
    assert any("price load incomplete" in n for n in plan.notes)


def test_a_loaded_night_has_nothing_to_do():
    assert _decide(D(2026, 12, 2)).status == "nothing_to_do"
    # Tonight's load incomplete and yesterday already promoted: nothing either.
    assert _decide(D(2026, 12, 1), bars_last=40).status == "nothing_to_do"


def test_a_long_gap_is_a_backfill_not_a_night():
    plan = _decide(D(2026, 11, 13), max_sessions=5)
    assert plan.status == "gap_too_large"
    assert nightly.PLAN_EXIT[plan.status] == 1


def test_no_production_model_and_no_history_are_told_apart():
    assert _decide(None, model=None).status == "no_production_model"
    plan = _decide(None)
    assert plan.status == "not_backfilled"
    assert nightly.PLAN_EXIT["no_production_model"] == 0
    assert nightly.PLAN_EXIT["not_backfilled"] == 1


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
        fu_sic_map="sic.csv",
        fu_industry_map="industry.csv",
        fu_config="",
        fu_model_file="",
        fu_diagnostics="",
        fu_state_dir=str(tmp_path / "state"),
        factor_artifact_dir=str(tmp_path / "artifacts"),
        factor_store_dir=str(tmp_path / "store"),
        factor_nightly_model="us_equity_v1",
        factor_nightly_max_sessions=10,
        factor_nightly_min_bar_share=0.95,
    )
    values.update(over)
    return SimpleNamespace(**values)


class _Fu:
    """A stub ``fu``: an exit code and a JSON document per command."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    def __call__(self, args):
        cmd = args[3] if args[3] != "registry" else "registry"
        self.calls.append(cmd)
        rc, doc = self.answers[cmd]
        return subprocess.CompletedProcess(args, rc, stdout=json.dumps(doc), stderr="")


EXPORT = (
    0,
    {"fu_version": "0.5.0", "model": "us_equity_v1.1", "config_hash": "a" * 64},
)
COMPUTED = (0, {"run_id": "r-1", "artifact": "/art/r-1", "new": True, "sessions": 3})


@pytest.fixture()
def ready(monkeypatch):
    plan = nightly.Plan(
        "ready",
        model=MODEL,
        last_promoted=D(2026, 11, 27),
        latest_session=D(2026, 12, 2),
        price_session=D(2026, 12, 2),
        sessions=[D(2026, 11, 30), D(2026, 12, 1), D(2026, 12, 2)],
    )
    monkeypatch.setattr(nightly, "plan", lambda db, cfg, today: plan)
    monkeypatch.setattr("fafnir.db.connection.Database", lambda dsn: _FakeDb())
    return plan


def _loaded(code=0, status="loaded"):
    loads = []

    def load(path):
        loads.append(path)
        return LoadResult(status, code, run_id="r-1", message=status)

    return load, loads


def test_a_clean_night_loads_and_reports(tmp_path, ready):
    fu = _Fu(registry=EXPORT, compute=COMPUTED, diagnose=(0, {"breach_count": 0}))
    load, loads = _loaded()
    s = nightly.run(_cfg(tmp_path), D(2026, 12, 2), runner=fu, load=load)
    assert (s["status"], s["exit_code"]) == ("loaded", 0)
    assert fu.calls == ["registry", "compute", "diagnose"] and loads == ["/art/r-1"]


def test_a_breach_is_reported_and_the_load_is_kept(tmp_path, ready):
    breach = {"scope": "exposure", "name": "max_vif", "value": 12.0}
    fu = _Fu(
        registry=EXPORT,
        compute=COMPUTED,
        diagnose=(5, {"error": {"breach_count": 1, "breaches": [breach]}}),
    )
    load, loads = _loaded()
    s = nightly.run(_cfg(tmp_path), D(2026, 12, 2), runner=fu, load=load)
    assert (s["status"], s["exit_code"]) == ("loaded_with_breaches", 0)
    assert s["diagnose"]["breach_count"] == 1 and s["diagnose"]["breaches"] == [breach]
    assert loads == ["/art/r-1"]


@pytest.mark.parametrize("rc, code", [(1, 1), (3, 3), (4, 4), (6, 1)])
def test_a_failed_compute_stops_the_step_with_its_code(tmp_path, ready, rc, code):
    fu = _Fu(registry=EXPORT, compute=(rc, {"error": {"message": "no"}}))
    load, loads = _loaded()
    s = nightly.run(_cfg(tmp_path), D(2026, 12, 2), runner=fu, load=load)
    assert (s["status"], s["exit_code"]) == ("compute_failed", code)
    assert loads == [] and s["alerts"]


@pytest.mark.parametrize("code", [1, 3, 4])
def test_a_failed_load_stops_the_step_before_diagnose(tmp_path, ready, code):
    fu = _Fu(registry=EXPORT, compute=COMPUTED)
    load, _ = _loaded(code, "dq_failed")
    s = nightly.run(_cfg(tmp_path), D(2026, 12, 2), runner=fu, load=load)
    assert (s["status"], s["exit_code"]) == ("load_failed", code)
    assert fu.calls == ["registry", "compute"]


def test_a_failed_diagnose_is_an_alert_and_keeps_the_load(tmp_path, ready):
    fu = _Fu(
        registry=EXPORT, compute=COMPUTED, diagnose=(1, {"error": {"message": "x"}})
    )
    load, loads = _loaded()
    s = nightly.run(_cfg(tmp_path), D(2026, 12, 2), runner=fu, load=load)
    assert (s["status"], s["exit_code"]) == ("diagnose_failed", 1)
    assert loads == ["/art/r-1"]


def test_a_deployed_fu_for_another_model_computes_nothing(tmp_path, ready):
    other = (0, {"model": "us_equity_v1.1", "config_hash": "b" * 64})
    fu = _Fu(registry=other)
    load, loads = _loaded()
    s = nightly.run(_cfg(tmp_path), D(2026, 12, 2), runner=fu, load=load)
    assert (s["status"], s["exit_code"]) == ("fu_config_mismatch", 3)
    assert fu.calls == ["registry"] and loads == []


def test_a_step_that_is_not_configured_says_what_is_missing(tmp_path, ready):
    fu = _Fu()
    s = nightly.run(_cfg(tmp_path, fu_dsn="", fu_sic_map=""), D(2026, 12, 2), runner=fu)
    assert (s["status"], s["exit_code"]) == ("misconfigured", 2)
    assert "fu_dsn" in s["alerts"][0] and "fu_sic_map" in s["alerts"][0]
    assert fu.calls == []


def test_the_model_file_reaches_the_export_and_the_compute(tmp_path, ready):
    model = tmp_path / "m.json"
    model.write_text("{}")
    seen = []
    fu = _Fu(registry=EXPORT, compute=COMPUTED, diagnose=(0, {"breach_count": 0}))

    def runner(args):
        seen.append(args)
        return fu(args)

    load, _ = _loaded()
    cfg = _cfg(tmp_path, fu_model_file=str(model))
    s = nightly.run(cfg, D(2026, 12, 2), runner=runner, load=load)
    assert s["status"] == "loaded"
    for args in seen[:2]:  # registry export, compute; diagnose reads the artifact
        assert args[args.index("--model-file") + 1] == str(model)


def test_a_model_file_that_is_not_there_is_a_missing_setting(tmp_path, ready):
    fu = _Fu()
    cfg = _cfg(tmp_path, fu_model_file=str(tmp_path / "gone.json"))
    s = nightly.run(cfg, D(2026, 12, 2), runner=fu)
    assert (s["status"], s["exit_code"]) == ("misconfigured", 2)
    assert "fu_model_file" in s["alerts"][0] and fu.calls == []


def test_a_dry_run_checks_the_settings_and_the_model_and_computes_nothing(
    tmp_path, ready
):
    day = D(2026, 12, 2)
    s = nightly.run(_cfg(tmp_path, fu_sic_map=""), day, dry_run=True, runner=_Fu())
    assert (s["status"], s["exit_code"]) == ("misconfigured", 2)

    other = _Fu(registry=(0, {"model": "us_equity_v1.1", "config_hash": "b" * 64}))
    s = nightly.run(_cfg(tmp_path), day, dry_run=True, runner=other)
    assert (s["status"], s["exit_code"]) == ("fu_config_mismatch", 3)

    fu = _Fu(registry=EXPORT)
    s = nightly.run(_cfg(tmp_path), day, dry_run=True, runner=fu)
    assert (s["status"], s["exit_code"]) == ("planned", 0)
    assert fu.calls == ["registry"]


@pytest.mark.parametrize(
    "status, code",
    [("nothing_to_do", 0), ("no_production_model", 0), ("gap_too_large", 1)],
)
def test_a_night_that_is_not_ready_runs_nothing(tmp_path, monkeypatch, status, code):
    monkeypatch.setattr(
        nightly, "plan", lambda db, cfg, today: nightly.Plan(status, notes=["why"])
    )
    monkeypatch.setattr("fafnir.db.connection.Database", lambda dsn: _FakeDb())
    fu = _Fu()
    s = nightly.run(_cfg(tmp_path), D(2026, 12, 2), runner=fu)
    assert (s["status"], s["exit_code"]) == (status, code)
    assert fu.calls == []
    assert bool(s["alerts"]) == bool(code)


def test_the_summary_is_the_latest_and_a_line_of_history(tmp_path):
    log = tmp_path / "log"
    nightly.write_summary(
        {"status": "loaded", "exit_code": 0, "today": D(2026, 12, 1)}, log
    )
    nightly.write_summary(
        {"status": "loaded", "exit_code": 0, "today": D(2026, 12, 2)}, log
    )
    assert nightly.read_summary(str(log))["today"] == "2026-12-02"
    lines = (log / nightly.HISTORY_NAME).read_text().splitlines()
    assert [json.loads(x)["today"] for x in lines] == ["2026-12-01", "2026-12-02"]


# -- against the warehouse ------------------------------------------------------------
def _rc(tmp_path, **factor) -> FafnirConfig:
    lines = ["[factor]"] + [f"{k} = {json.dumps(v)}" for k, v in factor.items()]
    rc = tmp_path / "fafnirrc"
    rc.write_text("\n".join(lines) + "\n")
    return FafnirConfig(str(rc))


def _bars(db, sids, days, *, only=None):
    from fafnir.db import repository as repo

    rows = []
    for day in days:
        for sid in sids if only is None or day != only[0] else sids[: only[1]]:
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
    repo.upsert_daily_prices(db, rows)


@pytest.fixture()
def warehouse(request):
    """fu's three fixture runs loaded (the production model's last session is
    2020-06-16), ten securities with bars from 2020-06-03 to 2020-06-26, and the
    last session's load cut short: 2 of the 10."""
    from fafnir.db import repository as repo

    loaded = request.getfixturevalue("factor_loaded")
    db = loaded["db"]
    repo.ensure_exchange(db, "NASDAQ", "NASDAQ", "US")
    sids = [
        repo.upsert_security(
            db,
            primary_symbol=f"N{i}",
            company_name=f"N{i} Inc",
            exchange_code="NASDAQ",
            source="sharadar",
        )
        for i in range(10)
    ]
    days = [D(2020, 6, 3) + dt.timedelta(days=i) for i in range(24)]
    days = [d for d in days if d.weekday() < 5]
    _bars(db, sids, days, only=(D(2020, 6, 26), 2))
    return loaded


@pytest.mark.integration
def test_the_plan_reads_the_warehouse(warehouse, tmp_path):
    from fafnir.db.connection import Database

    cfg = _rc(tmp_path, nightly_max_sessions=10)
    with Database(warehouse["dsn"]) as db:
        plan = nightly.plan(db, cfg, D(2020, 6, 26))
    assert plan.status == "ready"
    assert plan.last_promoted == D(2020, 6, 16)
    assert plan.latest_session == D(2020, 6, 26)
    assert plan.price_session == D(2020, 6, 25)  # the 26th holds 2 bars of 10
    assert plan.sessions == [D(2020, 6, d) for d in (17, 18, 19, 22, 23, 24, 25)]

    cfg = _rc(tmp_path, nightly_max_sessions=5)
    with Database(warehouse["dsn"]) as db:
        assert nightly.plan(db, cfg, D(2020, 6, 26)).status == "gap_too_large"


@pytest.mark.integration
def test_the_dry_run_prints_the_plan_and_writes_no_summary(
    warehouse, tmp_path, monkeypatch
):
    from click.testing import CliRunner

    from fafnir import cli
    from fafnir.db.connection import Database

    rc = tmp_path / "fafnirrc"
    log = tmp_path / "log"
    fu = tmp_path / "fu"
    fu.write_text("#!/bin/sh\n")
    fu.chmod(0o755)
    with Database(warehouse["dsn"]) as db:
        model = nightly.plan(db, _rc(tmp_path), D(2020, 6, 26)).model
    rc.write_text(
        f'[general]\nlog_dir = "{log}"\n[factor]\nfu_bin = "{fu}"\n'
        'fu_dsn = "dbname=x"\nfu_sic_map = "s"\nfu_industry_map = "i"\n'
    )
    label = f"{model['name']}.{model['version']}"
    export = _Fu(registry=(0, {"model": label, "config_hash": model["config_hash"]}))
    monkeypatch.setattr(
        nightly.run, "__kwdefaults__", {**nightly.run.__kwdefaults__, "runner": export}
    )
    out = CliRunner().invoke(
        cli.main,
        [
            "--config",
            str(rc),
            "factor",
            "nightly",
            "--dry-run",
            "--today",
            "2020-06-26",
            "--json",
        ],
        env={"FAFNIR_DSN": warehouse["dsn"]},
    )
    assert out.exit_code == 0, out.output
    summary = json.loads(out.output)
    assert summary["status"] == "planned"
    assert summary["plan"]["date_from"] == "2020-06-17"
    assert not (log / nightly.SUMMARY_NAME).exists()


@pytest.mark.integration
def test_the_status_reports_a_model_behind_its_prices(warehouse, tmp_path):
    from fafnir.db.connection import Database

    cfg = _rc(tmp_path, store_dir=str(tmp_path / "store"))
    with Database(warehouse["dsn"]) as db:
        report = nightly.status(db, cfg, D(2020, 6, 26))
    assert report["price_session"] == D(2020, 6, 25)
    (model,) = report["models"]
    assert model["last_session"] == D(2020, 6, 16)
    assert any("behind the last loaded price session" in p for p in report["problems"])
