"""dorq in shadow on the economic indicators (ADR 0035 §4; milestone EI-5, #340).

The run is shadow only: it writes its file and nothing to the warehouse, whatever
it is told. Most tests run a *fake* dorq (a script that records what it was given
and prints canned rows), so the export, the profile fafnir writes and the shadow
file are tested without the binary. The test marked ``real_dorq`` runs the binary
``FAFNIR_TEST_DORQ`` names on SYNTHETIC monthly and quarterly series, to show the
committed profile executes; it is skipped without one. dorq's verdicts are not
tested: their calibration on indicators is what the shadow period measures (the
indicators test strategy, "DQ").
"""

from __future__ import annotations

import ast
import datetime as dt
import inspect
import json
import os
import stat
import sys
import tomllib
from decimal import Decimal
from pathlib import Path
from test.fafnir.indicator_dq_fixture import Book, months

import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.dq import dorq, dorq_indicators

REPO = Path(__file__).resolve().parents[2]
BASE = REPO / "etc" / "dorq" / "indicators" / "dorq.toml"
REAL_DORQ = os.environ.get("FAFNIR_TEST_DORQ", "")
real_dorq = pytest.mark.skipif(
    not REAL_DORQ, reason="set FAFNIR_TEST_DORQ to a dorq binary to run"
)

# A fake dorq: `--version` prints a version; `check` saves its arguments, its
# stdin and the config it was given beside itself, and prints FAKE_DORQ_ROWS.
_FAKE = """#!{python}
import os, sys, pathlib
here = pathlib.Path(__file__).parent
if "--version" in sys.argv:
    print("9.9.9-fake")
    sys.exit(0)
(here / "stdin.csv").write_bytes(sys.stdin.buffer.read())
(here / "args.txt").write_text("\\n".join(sys.argv[1:]))
config = sys.argv[sys.argv.index("--config") + 1]
(here / "config.toml").write_bytes(pathlib.Path(config).read_bytes())
rows = os.environ.get("FAKE_DORQ_ROWS")
if rows:
    sys.stdout.write(pathlib.Path(rows).read_text())
"""


@pytest.fixture()
def fake_dorq(tmp_path, monkeypatch):
    path = tmp_path / "bin" / "dorq"
    path.parent.mkdir()
    path.write_text(_FAKE.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    rows = tmp_path / "rows.jsonl"
    rows.write_text("")
    monkeypatch.setenv("FAKE_DORQ_ROWS", str(rows))
    return path


def _row(code, day, check="dorq_out_of_bounds", code_dq="DQ108"):
    return {
        "security_id": code,
        "table_name": "core.indicator_vintage",
        "record_key": {"trade_date": day},
        "check_name": check,
        "severity": "error",
        "detail": {
            "series": code,
            "code": code_dq,
            "message": "synthetic",
            "dorq": {"version": "9.9.9-fake", "config_hash": "abc"},
        },
    }


# ---------------------------------------------------------------------------
# The committed profile
# ---------------------------------------------------------------------------


def _inventory_codes() -> set[str]:
    with (REPO / "doc" / "indicators" / "inventory.toml").open("rb") as fh:
        inventory = tomllib.load(fh)
    return {s["code"] for s in inventory["series"]}


def test_the_profile_selects_the_four_checks_adr_0035_names_and_no_others():
    with BASE.open("rb") as fh:
        base = tomllib.load(fh)
    assert base["select"] == list(dorq_indicators.SELECTED_CHECKS)
    assert dorq_indicators.SELECTED_CHECKS == ("DQ108", "DQ201", "DQ202", "DQ305")
    assert base["kind"] == "point"
    assert base["columns"] == {
        "date": "obs_date",
        "series": "series_code",
        "value": "value",
    }
    assert base["fafnir"]["table_name"] == dorq_indicators.TABLE
    # No profile selects more, and none sends anything anywhere but the shadow.
    for name, profile in base["profiles"].items():
        assert "select" not in profile and "extend_select" not in profile, name


def test_every_series_the_profile_names_is_in_the_inventory():
    codes = _inventory_codes()
    with BASE.open("rb") as fh:
        base = tomllib.load(fh)
    for name, profile in base["profiles"].items():
        named = set(profile["match"]["series"])
        assert named <= codes, (name, sorted(named - codes))
    # The labels are left out of the price checks, as specifically as they are
    # selected (dorq's most-specific-entry rule: "DQ2" would lose to "DQ201").
    assert base["profiles"]["labels"]["ignore"] == ["DQ201", "DQ202"]


def test_the_run_profile_includes_the_base_and_sets_each_series_from_the_registry(
    tmp_path,
):
    text = dorq_indicators.series_profiles(
        BASE,
        [
            {
                "code": "PAYX",
                "frequency": "M",
                "bound_low": Decimal("0"),
                "bound_high": Decimal("1E+6"),
            },
            {
                "code": "WEEKX",
                "frequency": "W",
                "bound_low": Decimal("-12.5"),
                "bound_high": Decimal("40"),
            },
            {"code": "QTRX", "frequency": "Q", "bound_low": None, "bound_high": None},
        ],
    )
    run = tomllib.loads(text)
    assert run["include"] == [str(BASE.resolve())]
    profiles = run["profiles"]
    assert profiles["series_payx"] == {
        "match": {"series": ["PAYX"]},
        "coverage": {"frequency": "monthly"},
        "integrity": {"bounds": [0, 1000000]},
    }
    # Weekly and daily series are not judged for gaps: DQ305 is for monthly and
    # quarterly series (ADR 0035 §4).
    assert profiles["series_weekx"]["ignore"] == ["DQ305"]
    assert profiles["series_weekx"]["integrity"] == {"bounds": [-12.5, 40]}
    assert profiles["series_qtrx"] == {
        "match": {"series": ["QTRX"]},
        "coverage": {"frequency": "quarterly"},
    }
    # A bound is written as plain digits, never an exponent.
    assert "E+" not in text and "e+" not in text


def test_the_module_cannot_write_to_the_warehouse():
    """Shadow only, by construction: no statement that writes, and no call into
    the writers the bars run uses to reach the queue, the run log or the
    watermark."""
    source = inspect.getsource(dorq_indicators)
    tree = ast.parse(source)
    strings = " ".join(
        n.value.upper()
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    )
    for verb in ("INSERT ", "UPDATE ", "DELETE ", "TRUNCATE "):
        assert verb not in strings, verb
    for writer in (
        "write_watermark(",
        "finish_run(",
        "start_run(",
        "ingest(",
        "_write_flags(",
        ".commit(",
    ):
        assert writer not in source, writer


# ---------------------------------------------------------------------------
# A run, with a fake dorq
# ---------------------------------------------------------------------------


def _book(db):
    b = Book(db)
    b.series("PAYX", bounds=("0", "1000"))
    b.series("QTRX", frequency="Q", bounds=None)
    b.series("GONEX", retired_from="2020-01-01")
    for obs in months("2024-01-01", 4):
        b.vintage("PAYX", obs, obs + dt.timedelta(days=40), "100")
    # A revision: only the latest vintage of an observation is sent.
    b.vintage("PAYX", "2024-01-01", "2024-06-01", "101")
    # A withdrawal: the observation is left out, so dorq sees the gap.
    b.vintage("PAYX", "2024-04-01", "2024-06-01", ".")
    b.vintage("QTRX", "2024-01-01", "2024-05-01", "-2.5")
    b.vintage("GONEX", "2024-01-01", "2024-02-02", "7")
    return b


def _ops_counts(db):
    return {
        t: db.fetchval(f"SELECT count(*) FROM {t}")
        for t in (
            "ops.data_quality_flag",
            "ops.ingestion_run",
            "ops.load_watermark",
            "core.indicator_vintage",
        )
    }


@pytest.mark.integration
def test_a_run_writes_its_shadow_file_and_nothing_to_the_warehouse(
    indicator_db, fake_dorq, tmp_path
):
    _book(indicator_db)
    (tmp_path / "rows.jsonl").write_text(json.dumps(_row("PAYX", "2024-02-01")) + "\n")
    settings = dorq.DorqSettings(
        path=str(fake_dorq), shadow_dir=str(tmp_path / "shadow")
    )
    before = _ops_counts(indicator_db)
    out = dorq_indicators.run(indicator_db, settings, dt.date(2024, 7, 1))
    assert _ops_counts(indicator_db) == before
    assert out.shadow_file == tmp_path / "shadow" / "indicators" / "2024-07-01.jsonl"
    assert list(dorq.read_records(out.shadow_file)) == [_row("PAYX", "2024-02-01")]
    assert out.series == ["PAYX", "QTRX"]  # active, fetched, holding a value
    assert out.detected == {"dorq_out_of_bounds": 1}
    meta = dorq_indicators.read_meta(out.shadow_file)
    assert meta["shadow"] is True and meta["series"] == ["PAYX", "QTRX"]
    assert meta["dorq_config_hash"] == "abc" and meta["rows_sent"] == 4
    # The latest vintage of each observation, the withdrawn one left out.
    here = fake_dorq.parent
    assert (here / "stdin.csv").read_text().splitlines() == [
        "series_code,obs_date,value",
        "PAYX,2024-01-01,101",
        "PAYX,2024-02-01,100",
        "PAYX,2024-03-01,100",
        "QTRX,2024-01-01,-2.5",
    ]
    args = (here / "args.txt").read_text().splitlines()
    assert args[:2] == ["check", "--config"]
    assert args[3:] == ["-", "--format", "fafnir", "--exit-zero"]
    config = tomllib.loads((here / "config.toml").read_text())
    assert config["include"] == [str(BASE.resolve())]
    assert set(config["profiles"]) == {"series_payx", "series_qtrx"}
    # The newest file is what the report reads.
    assert dorq_indicators.newest_shadow(settings) == out.shadow_file


@pytest.mark.integration
def test_a_run_with_nothing_to_judge_says_so_in_an_empty_file(
    indicator_db, fake_dorq, tmp_path
):
    settings = dorq.DorqSettings(path=str(fake_dorq), shadow_dir=str(tmp_path / "sh"))
    out = dorq_indicators.run(indicator_db, settings, dt.date(2024, 7, 1))
    assert out.series == [] and list(dorq.read_records(out.shadow_file)) == []
    assert dorq_indicators.read_meta(out.shadow_file)["series"] == []
    assert not (fake_dorq.parent / "args.txt").exists()  # dorq was not asked


@pytest.mark.integration
def test_dq_run_keeps_the_indicators_in_shadow_even_with_no_shadow(
    indicator_db, fake_dorq, tmp_path, monkeypatch
):
    _book(indicator_db)
    (tmp_path / "rows.jsonl").write_text(json.dumps(_row("PAYX", "2024-02-01")) + "\n")
    rc = tmp_path / "fafnirrc"
    rc.write_text(
        f'[database]\ndsn = "{indicator_db.dsn}"\n'
        f'[dq]\ndorq_path = "{fake_dorq}"\ndorq_shadow_dir = "{tmp_path / "sh"}"\n'
    )
    monkeypatch.delenv("FAFNIR_DSN", raising=False)
    monkeypatch.delenv("FAFNIR_DORQ_PATH", raising=False)
    before = _ops_counts(indicator_db)
    runner = CliRunner()
    result = runner.invoke(
        cli.main,
        ["--config", str(rc), "dq", "run", "--indicators-only", "--no-shadow"],
    )
    assert result.exit_code == 0, result.output
    assert "dorq indicators 9.9.9-fake" in result.output
    assert "always in shadow" in result.output
    assert "DQ flags written" not in result.output  # no SQL checks, no bars
    assert _ops_counts(indicator_db) == before
    files = sorted((tmp_path / "sh" / "indicators").glob("*.jsonl"))
    assert len(files) == 1 and len(list(dorq.read_records(files[0]))) == 1

    # Off by default with the sql engine; asked for with it, it says why not.
    result = runner.invoke(
        cli.main,
        ["--config", str(rc), "dq", "run", "--engine", "sql", "--indicators"],
    )
    assert result.exit_code == 0, result.output
    assert "dorq indicators: not run, the engine is sql" in result.output

    for bad in (
        ["--indicators-only", "--statements-only"],
        ["--indicators-only", "--full"],
        ["--indicators-only", "--no-indicators"],
    ):
        result = runner.invoke(cli.main, ["--config", str(rc), "dq", "run", *bad])
        assert result.exit_code == 2, (bad, result.output)


# ---------------------------------------------------------------------------
# The real binary
# ---------------------------------------------------------------------------


@real_dorq
@pytest.mark.integration
def test_the_profile_runs_on_the_real_dorq(indicator_db, tmp_path):
    """SYNTHETIC monthly and quarterly series, and a weekly one, through the
    committed profile and the real binary: it runs, judges only the selected
    checks, and its deterministic checks report what they must (DQ108 past a
    bound, DQ305 for a missing month and none for a missing week)."""
    b = Book(indicator_db)
    b.series("SYNM", bounds=("0", "500"))
    b.series("SYNQ", frequency="Q", bounds=("-50", "50"))
    b.series("SYNW", frequency="W", bounds=("0", "1000"))
    b.series("USREC", bounds=("0", "1"))
    for i, obs in enumerate(months("2010-01-01", 120)):
        if obs == dt.date(2015, 4, 1):
            continue  # a missing month
        value = "900" if obs == dt.date(2018, 6, 1) else f"{100 + 0.3 * i:.1f}"
        b.vintage("SYNM", obs, obs + dt.timedelta(days=40), value)
        recession = "1" if obs in (dt.date(2012, 3, 1), dt.date(2012, 4, 1)) else "0"
        b.vintage("USREC", obs, obs + dt.timedelta(days=40), recession)
    for i, obs in enumerate(months("2000-01-01", 240)[::3]):
        b.vintage("SYNQ", obs, obs + dt.timedelta(days=100), f"{(i % 7) - 3:.1f}")
    day = dt.date(2015, 1, 3)
    for i in range(200):
        if i != 50:  # a missing week
            b.vintage("SYNW", day, day + dt.timedelta(days=5), f"{200 + (i % 9)}")
        day += dt.timedelta(days=7)
    settings = dorq.DorqSettings(path=REAL_DORQ, shadow_dir=str(tmp_path / "sh"))
    out = dorq_indicators.run(indicator_db, settings, dt.date(2026, 1, 2))
    records = list(dorq.read_records(out.shadow_file))
    codes = {r["detail"]["code"] for r in records}
    assert codes <= set(dorq_indicators.SELECTED_CHECKS)
    found = {(r["security_id"], r["detail"]["code"]) for r in records}
    assert ("SYNM", "DQ108") in found
    assert any(
        r["security_id"] == "SYNM"
        and r["detail"]["code"] == "DQ305"
        and r["record_key"]["trade_date"] == "2015-04-01"
        for r in records
    )
    assert ("SYNW", "DQ305") not in found
    assert not any(s == "USREC" and c in ("DQ201", "DQ202") for s, c in found)
    assert all(r["table_name"] == "core.indicator_vintage" for r in records)
    assert out.config_hash and out.version
