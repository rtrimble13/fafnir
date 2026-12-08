"""The nightly report's indicators section (ADR 0035 §3-§4; milestone EI-5, #340).

``fafnir indicators report`` reads what the night left behind and writes nothing.
One SYNTHETIC night, 2024-08-03, holds each thing the section reports: a load
with a series loaded, one failed and one skipped; three releases the calendar
expected that night (one brought a vintage, one did not though its lag never
varies, one did not but its lags vary); a quarantined value and metadata drift;
an out-of-range flag; and a dorq shadow file to set beside it.
"""

from __future__ import annotations

import datetime as dt
import json
from test.fafnir.indicator_dq_fixture import Book, months

import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.db import repository as repo
from fafnir.dq import checks
from fafnir.dq import dorq as dorq_engine
from fafnir.dq import dorq_indicators
from fafnir.indicators import report

D = dt.date.fromisoformat
NIGHT = D("2024-08-03")


def _first_releases(b, code, lags):
    """January to June, each first released ``lag`` days after its month ended."""
    for obs, lag in zip(months("2024-01-01", 6), lags):
        end = (obs.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        b.vintage(
            code,
            obs,
            end - dt.timedelta(days=1) + dt.timedelta(days=lag),
            "5",
            loaded_at="2024-07-01 03:00+00",
        )


def _night(db):
    b = Book(db)
    b.series("NEWX", release="60", bounds=("0", "10"))
    b.series("FLATX", release="60")
    b.series("VARX", release="50")
    _first_releases(b, "NEWX", [3] * 6)
    _first_releases(b, "FLATX", [3] * 6)
    _first_releases(b, "VARX", [2, 8, 5, 3, 7, 5])
    b.release_dates("60", [NIGHT])
    b.release_dates("50", [NIGHT])
    load = b.load_run(
        status="partial",
        started_at="2024-08-04 03:00+00",
        params={
            "seen_on": "2024-08-03",
            "series": ["BADX", "FLATX", "NEWX", "VARX"],
            "results": [
                {"code": "BADX", "error": "HTTP 500 (synthetic)", "skipped": None},
                {"code": "FLATX", "error": None, "skipped": None},
                {"code": "NEWX", "error": None, "skipped": None},
                {"code": "VARX", "error": None, "skipped": None},
                {"code": "OLDX", "error": None, "skipped": "retired"},
            ],
        },
    )
    # NEWX's July came on the night, past its upper bound.
    b.vintage("NEWX", "2024-07-01", NIGHT, "50", run_id=load)
    repo.add_dq_flag_once(
        db,
        check_name="indicator_rejected",
        severity="error",
        table_name="core.indicator_vintage",
        record_key={
            "series_code": "FLATX",
            "obs_date": "2024-03-01",
            "realtime_start": "2024-04-03",
        },
        detail={"reason": "synthetic"},
        ingestion_run_id=load,
    )
    repo.add_dq_flag_once(
        db,
        check_name="indicator_metadata_drift",
        severity="error",
        table_name="core.indicator_series",
        record_key={"series_code": "BADX", "field": "units"},
        detail={"registry": "Index", "source": "Percent", "refused": True},
        ingestion_run_id=load,
    )
    assert checks.check_indicator_out_of_range(db) == 1
    return b, load


def _shadow(tmp_path):
    """dorq's shadow run on the night: DQ108 on NEWX's July (the SQL check's flag
    too), DQ108 on VARX's March (dorq alone), and a bad print."""
    settings = dorq_engine.DorqSettings(shadow_dir=str(tmp_path / "sh"))
    path = dorq_indicators.shadow_path(settings, NIGHT)

    def row(code, day, check, dq):
        return {
            "security_id": code,
            "table_name": dorq_indicators.TABLE,
            "record_key": {"trade_date": day},
            "check_name": check,
            "severity": "error",
            "detail": {"series": code, "code": dq, "message": "synthetic"},
        }

    dorq_engine.write_shadow(
        [
            row("VARX", "2024-03-01", "dorq_out_of_bounds", "DQ108"),
            row("NEWX", "2024-07-01", "dorq_out_of_bounds", "DQ108"),
            row("FLATX", "2024-05-01", "dorq_bad_print", "DQ201"),
        ],
        path,
    )
    run = dorq_indicators.IndicatorRun(
        as_of=NIGHT, version="9.9.9-fake", series=["FLATX", "NEWX", "VARX"]
    )
    dorq_indicators._write_meta(run.meta(), dorq_indicators.meta_path(path))
    return settings, path


@pytest.mark.integration
def test_the_section_reports_the_night_and_names_its_problems(indicator_db, tmp_path):
    _, load = _night(indicator_db)
    _, shadow = _shadow(tmp_path)
    flags_before = indicator_db.fetchval("SELECT count(*) FROM ops.data_quality_flag")
    s = report.build(
        indicator_db,
        shadow_file=shadow,
        registry={"in_sync": False, "changes": 2},
    )
    assert (
        indicator_db.fetchval("SELECT count(*) FROM ops.data_quality_flag")
        == flags_before
    )
    assert s["night"] == NIGHT and s["registered"] == 3
    assert s["load"]["run_id"] == load and s["load"]["status"] == "partial"
    assert s["load"]["loaded"] == ["FLATX", "NEWX", "VARX"]
    assert s["load"]["failed"] == [{"code": "BADX", "error": "HTTP 500 (synthetic)"}]
    assert s["load"]["skipped"] == [{"code": "OLDX", "skipped": "retired"}]
    assert [(v["code"], v["rows"]) for v in s["new_vintages"]] == [("NEWX", 1)]
    assert [(e["code"], e["new_vintage"], e["lag_spread"]) for e in s["expected"]] == [
        ("FLATX", False, 0),
        ("NEWX", True, 0),
        ("VARX", False, 6),
    ]
    assert s["quarantined"] == [
        {
            "series_code": "FLATX",
            "obs_date": "2024-03-01",
            "realtime_start": "2024-04-03",
            "new": True,
        }
    ]
    assert s["metadata_drift"] == [
        {"series_code": "BADX", "field": "units", "refused": True}
    ]
    assert [(f["check_name"], f["severity"], f["open"]) for f in s["flags"]] == [
        ("indicator_metadata_drift", "error", 1),
        ("indicator_out_of_range", "error", 1),
        ("indicator_rejected", "error", 1),
    ]
    d = s["dorq"]
    assert d["by_check"] == {"dorq_bad_print": 1, "dorq_out_of_bounds": 2}
    assert d["bounds"] == {
        "both": [("NEWX", "2024-07-01")],
        "dorq_only": [("VARX", "2024-03-01")],
        "sql_only": [],
    }
    # Each problem once; VARX's late release is not one (its lags vary by 6
    # days), and the loader's own flags are reported by name, not as "open".
    assert s["problems"] == [
        f"the indicator load (run {load}) ended partial",
        "BADX did not load: HTTP 500 (synthetic)",
        "FLATX: release 60 of 2024-08-03 brought no new vintage",
        "1 value(s) quarantined tonight (indicator_rejected)",
        "BADX: the source's units differs from the registry's "
        "(indicator_metadata_drift), so it was not loaded",
        "the registry is not in sync with the inventory (2 change(s) "
        "`fafnir indicators sync` would make)",
        "1 open indicator_out_of_range flag(s) at error",
    ]
    lines = report.render(s)
    text = "\n".join(lines)
    assert (
        f"Last indicator load     : run {load} for 2024-08-03, partial; 3 of 4 "
        "series loaded" in text
    )
    assert "  failed                : BADX" in lines
    assert "  skipped               : OLDX (retired)" in lines
    assert (
        "Releases 2024-08-03  : FLATX (60) NO new vintage, NEWX (60) new vintage, "
        "VARX (50) none yet (its lags vary by 6 days)" in lines
    )
    assert "  bounds vs SQL         : both 1, dorq only 1, SQL only 0" in text
    assert sum(1 for line in lines if line.startswith("!! ")) == 7


@pytest.mark.integration
def test_an_empty_registry_reports_no_problem(indicator_db):
    s = report.build(indicator_db, registry={"in_sync": False, "changes": 30})
    assert s["problems"] == [] and s["load"] is None and s["dorq"] is None
    assert report.render(s) == [
        "Registry                : empty (no indicator series registered)",
        "Last indicator load     : none on record",
        "Quarantined (open)      : 0",
        "Registry drift          : no metadata drift open; 30 inventory change(s) "
        "to sync",
        "Open indicator flags    : none",
        "dorq shadow (indicators): no shadow run on file",
    ]


@pytest.mark.integration
def test_the_command_prints_json_and_writes_nothing(
    indicator_db, tmp_path, monkeypatch
):
    _, load = _night(indicator_db)
    settings, shadow = _shadow(tmp_path)
    rc = tmp_path / "fafnirrc"
    rc.write_text(
        f'[database]\ndsn = "{indicator_db.dsn}"\n'
        f'[dq]\ndorq_shadow_dir = "{settings.shadow_dir}"\n'
    )
    monkeypatch.delenv("FAFNIR_DSN", raising=False)
    before = indicator_db.fetchval("SELECT count(*) FROM ops.data_quality_flag")
    result = CliRunner().invoke(
        cli.main,
        [
            "--config",
            str(rc),
            "indicators",
            "report",
            "--night",
            "2024-08-03",
            "--inventory",
            str(tmp_path / "missing.toml"),
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "!! the inventory was not read" in result.stderr
    out = json.loads(result.stdout)
    assert out["night"] == "2024-08-03" and out["registry"] is None
    assert out["load"]["run_id"] == load
    assert out["dorq"]["file"] == str(shadow)
    assert out["dorq"]["bounds"]["both"] == [["NEWX", "2024-07-01"]]
    assert indicator_db.fetchval("SELECT count(*) FROM ops.data_quality_flag") == before

    # A night with no load on record still reports its releases.
    result = CliRunner().invoke(
        cli.main,
        ["--config", str(rc), "indicators", "report", "--night", "2024-08-02"],
    )
    assert result.exit_code == 0, result.output
    assert "Last indicator load     : none on record" in result.stdout
    assert "Releases 2024-08-02  : none expected" in result.stdout
