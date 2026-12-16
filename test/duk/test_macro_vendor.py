"""`duk -S fred|bls|bea macro`: live vendor reads through dismal that store nothing
(fafnir ADR 0033 §6, ADR 0034; EI-6).

Every vendor answer here comes from ``FakeDismal``, which stands in for the
``dismal`` process: no test reaches FRED, BLS or BEA, and every document is
SYNTHETIC. "Stores nothing" is held three ways: the vendor module imports none of
the warehouse's reads, a vendor read succeeds with every database connection made
impossible, and its lineage block and stderr say so.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from test.fafnir import dismal_documents as docs

import pytest
from click.testing import CliRunner

from duk.cli import main as duk_main
from duk.datasource import macro_vendor
from duk.datasource.base import DataSourceError

VENDOR_SOURCE = Path(macro_vendor.__file__)


@pytest.fixture()
def dismal(monkeypatch):
    fake = docs.FakeDismal()
    fake.vintages["SYNV"] = [
        ("2024-01-01", "2024-02-02", "2024-03-07", "100.5"),
        ("2024-01-01", "2024-03-08", "9999-12-31", "101.25"),
        ("2024-02-01", "2024-03-08", "9999-12-31", "."),
    ]
    fake.info["SYNV"] = {"title": "Synthetic vendor series"}
    fake.calendars[99] = ["2024-03-08", "2024-04-05"]
    fake.bls["SYNBLS01"] = [
        ("2024", "M01", "3.7"),
        ("2024", "M02", "3.9"),
    ]
    fake.bea[("NIPA", "T00001", "SYNKEY")] = [
        ("2024Q1", "1,234.5"),
        ("2024Q2", "(NA)"),
    ]
    monkeypatch.setattr(macro_vendor, "RUNNER", fake)

    # No warehouse: any attempt to connect is a failure of the test.
    import psycopg

    def refuse(*args, **kwargs):
        raise AssertionError("a vendor read connected to a database")

    monkeypatch.setattr(psycopg, "connect", refuse)
    return fake


def _duk(*args, env=None):
    return CliRunner().invoke(
        duk_main, list(args), env={"FAFNIR_DSN": "", **(env or {})}
    )


# ---------------------------------------------------------------------------
# Stores nothing
# ---------------------------------------------------------------------------
def test_the_vendor_module_imports_nothing_that_reaches_the_warehouse():
    """The modes cannot store: no warehouse read, no connection module, no
    loader, nothing that writes a landing row or an ingestion run."""
    tree = ast.parse(VENDOR_SOURCE.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported |= {f"{node.module}.{alias.name}" for alias in node.names}
    forbidden = (
        "duk.datasource.db",
        "duk.datasource.macro.",
        "fafnir.db",
        "fafnir.ingest",
        "fafnir.indicators",
        "psycopg",
    )
    assert not [m for m in imported if m.startswith(forbidden)], imported
    assert {m for m in imported if m.startswith("fafnir.sources")} >= {
        "fafnir.sources.fred"
    }


def test_a_vendor_answer_says_it_is_not_fafnirs_data(dismal):
    panel = macro_vendor.fred_latest(code="SYNV")
    lineage = panel.lineage
    assert lineage["stored"] is False
    assert lineage["fafnir_lineage"] is None
    assert lineage["basis"] == macro_vendor.BASIS
    assert lineage["contract"] == "dismal.fred.vintages"
    assert lineage["dismal_version"] == docs.DISMAL_VERSION
    assert lineage["read_basis"] == "latest (revised)"


def test_the_cli_says_so_on_stderr_and_in_the_lineage(dismal):
    result = _duk("-S", "fred", "macro", "obs", "SYNV", "--latest", "--json")
    assert result.exit_code == 0, result.output
    assert "nothing stored in fafnir" in result.stderr
    assert f"dismal {docs.DISMAL_VERSION}" in result.stderr
    answer = json.loads(result.stdout)
    assert answer["lineage"]["stored"] is False
    assert answer["lineage"]["fafnir_lineage"] is None
    assert answer["lineage"]["requested"] == "latest"


# ---------------------------------------------------------------------------
# What each vendor answers
# ---------------------------------------------------------------------------
def test_fred_latest_is_every_open_period_as_decimal_text(dismal):
    result = _duk("-S", "fred", "macro", "obs", "SYNV", "--latest", "--json")
    rows = json.loads(result.stdout)["rows"]
    assert rows == [
        {
            "code": "SYNV",
            "obs_date": "2024-01-01",
            "realtime_start": "2024-03-08",
            "value": "101.25",
            "value_text": "101.25",
        },
        {
            "code": "SYNV",
            "obs_date": "2024-02-01",
            "realtime_start": "2024-03-08",
            "value": None,
            "value_text": ".",
        },
    ]
    assert dismal.commands[0][:3] == ["fred", "data", "SYNV"]


def test_a_bare_vendor_read_is_latest_and_says_so(dismal):
    result = _duk("-S", "fred", "macro", "obs", "SYNV", "--json")
    assert result.exit_code == 0, result.output
    assert "latest" in result.stderr and "revised" in result.stderr
    assert json.loads(result.stdout)["lineage"]["requested"] == (
        "none (latest by default)"
    )


def test_fred_vintages_are_alfreds_periods(dismal):
    result = _duk("-S", "fred", "macro", "vintages", "SYNV", "--json")
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)["rows"]
    assert [(r["obs_date"], r["realtime_start"], r["realtime_end"]) for r in rows] == [
        ("2024-01-01", "2024-02-02", "2024-03-07"),
        ("2024-01-01", "2024-03-08", "9999-12-31"),
        ("2024-02-01", "2024-03-08", "9999-12-31"),
    ]
    assert [r["value"] for r in rows] == ["100.5", "101.25", None]


def test_fred_series_and_calendar(dismal):
    info = _duk("-S", "fred", "macro", "series", "SYNV", "--json")
    assert info.exit_code == 0, info.output
    assert json.loads(info.stdout)["rows"][0]["title"] == "Synthetic vendor series"
    cal = _duk(
        "-S",
        "fred",
        "macro",
        "calendar",
        "--release",
        "99",
        "-s",
        "2024-03-01",
        "-e",
        "2024-04-30",
        "--json",
    )
    assert cal.exit_code == 0, cal.output
    assert [r["release_date"] for r in json.loads(cal.stdout)["rows"]] == [
        "2024-03-08",
        "2024-04-05",
    ]


def test_bls_values_in_a_window(dismal):
    result = _duk(
        "-S",
        "bls",
        "macro",
        "obs",
        "SYNBLS01",
        "-s",
        "2024-01-01",
        "-e",
        "2024-02-29",
        "--json",
    )
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)["rows"]
    assert [(r["obs_date"], r["value"]) for r in rows] == [
        ("2024-01-01", "3.7"),
        ("2024-02-01", "3.9"),
    ]


def test_bea_separators_are_removed_and_markers_are_null(dismal):
    result = _duk(
        "-S",
        "bea",
        "macro",
        "obs",
        "NIPA/T00001/SYNKEY",
        "--frequency",
        "Q",
        "-s",
        "2024-01-01",
        "-e",
        "2024-12-31",
        "--json",
    )
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)["rows"]
    assert [(r["value"], r["value_text"]) for r in rows] == [
        ("1234.5", "1,234.5"),
        (None, "(NA)"),
    ]


@pytest.mark.parametrize(
    "text, value",
    [
        ("101.25", "101.25"),
        ("-0.4", "-0.4"),
        ("1,234,567.8", "1234567.8"),
        (".", None),
        ("(NA)", None),
        ("1,23.4", None),
        ("", None),
        ("1e3", None),
    ],
)
def test_a_vendor_value_is_decimal_text_or_null(text, value):
    assert macro_vendor._value(text) == value


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "args, said",
    [
        (["-S", "fred", "macro", "obs", "SYNV", "--as-of", "2024-03-01"], "as-of"),
        (["-S", "fred", "macro", "panel", "leading", "--latest"], "a panel"),
        (["-S", "fred", "macro", "obs", "SYNV", "--grid", "session"], "--grid"),
        (["-S", "fred", "macro", "obs", "SYNV", "--transform", "yoy"], "--grid"),
        (["-S", "bls", "macro", "vintages", "SYNBLS01"], "vintages"),
    ],
)
def test_what_only_the_warehouse_can_answer_is_refused(dismal, args, said):
    result = _duk(*args)
    assert result.exit_code != 0
    assert said in result.stderr
    assert dismal.commands == []


def test_bls_and_bea_need_an_explicit_window(dismal):
    result = _duk("-S", "bls", "macro", "obs", "SYNBLS01", "--json")
    assert result.exit_code != 0
    assert "explicit window" in result.stderr


def test_bea_needs_a_frequency(dismal):
    result = _duk("-S", "bea", "macro", "obs", "NIPA/T00001/SYNKEY", "-s", "2024-01-01")
    assert result.exit_code != 0
    assert "--frequency" in result.output


@pytest.mark.parametrize("vendor", macro_vendor.VENDORS)
def test_a_vendor_source_is_refused_outside_macro(vendor):
    result = _duk("-S", vendor, "ph", "AAPL")
    assert result.exit_code == 1
    assert "macro" in result.stderr


def test_a_dismal_failure_is_one_line(dismal):
    dismal.fail["SYNV"] = (2, "dismal: FRED says no")
    with pytest.raises(DataSourceError):
        macro_vendor.fred_latest(code="SYNV")
    result = _duk("-S", "fred", "macro", "obs", "SYNV", "--latest")
    assert result.exit_code == 1
    assert result.stderr.startswith("Error:")
