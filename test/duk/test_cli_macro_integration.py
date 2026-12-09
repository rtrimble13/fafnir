"""`duk macro` and the indicator MCP tools against fafnir (EI-6; needs FAFNIR_TEST_DSN).

The command is a print of duk.datasource.macro's reads (tested in
test_db_indicators_integration); what is tested here is what the print adds or
could drop: the values exactly as the library returns them, never a float; a
bare call reading latest and saying so; the --for-series lag, checked against
dates worked by hand; the registry and calendar commands; and the licence gate
(ADR 0034 §4) as the library, the CLI and MCP apply it. Every row is SYNTHETIC
(test/fafnir/indicator_reads_fixture).
"""

from __future__ import annotations

import csv
import io
import json
from test.fafnir.indicator_reads_fixture import Rows

import pytest
from click.testing import CliRunner

from duk.cli import main as duk_main
from duk.datasource import macro
from duk.datasource.base import DataSourceError

pytestmark = pytest.mark.integration


@pytest.fixture()
def loaded(indicator_db):
    rows = Rows(indicator_db)
    rows.series("SYNA")
    rows.series("SYNB", panel="coincident")
    # SYNA: January first published 2024-02-02 and revised 2024-03-08, when
    # February was first published.
    rows.vintage("SYNA", "2024-01-01", "2024-02-02", "100.0")
    rows.vintage("SYNA", "2024-01-01", "2024-03-08", "101.25")
    rows.vintage("SYNA", "2024-02-01", "2024-03-08", "102.5")
    rows.vintage("SYNB", "2024-01-01", "2024-02-02", "0.1")
    # SYNB is under a vendor's licence: the owner's alone (ADR 0034 §4).
    indicator_db.execute(
        "UPDATE core.indicator_series SET licence = 'third_party', "
        "licence_note = 'synthetic terms' WHERE code = 'SYNB'"
    )
    release = indicator_db.fetchval(
        "INSERT INTO core.indicator_release (source, source_release_id, name, "
        "press_release) VALUES ('fred', '9001', 'Synthetic Release', true) "
        "RETURNING release_id"
    )
    indicator_db.execute(
        "UPDATE core.indicator_series SET release_id = %s WHERE code = 'SYNA'",
        (release,),
    )
    for day, kind in (("2024-02-02", None), ("2024-03-08", "annual")):
        indicator_db.execute(
            "INSERT INTO core.indicator_release_date (release_id, release_date, "
            "kind, kind_source) VALUES (%s, %s, %s, %s)",
            (release, day, kind, kind and "synthetic review"),
        )
    return rows


def _duk(dsn, *args):
    return CliRunner().invoke(duk_main, ["macro", *args], env={"FAFNIR_DSN": dsn})


def _no_floats(text):
    def refuse(token):
        raise AssertionError(f"a JSON float: {token}")

    return json.loads(text, parse_float=refuse)


# ---------------------------------------------------------------------------
# Values: exact, and as the library has them
# ---------------------------------------------------------------------------
def test_json_is_the_librarys_values_as_decimal_text(loaded, indicator_db):
    result = _duk(indicator_db.dsn, "obs", "SYNA", "--as-of", "2024-03-15", "--json")
    assert result.exit_code == 0, result.output
    answer = _no_floats(result.stdout)
    table, lineage = macro.panel_indicators(
        dsn=indicator_db.dsn, as_of="2024-03-15", codes=["SYNA"]
    )
    assert [(r["obs_date"], r["value"]) for r in answer["rows"]] == [
        (r["obs_date"].isoformat(), r["value_exact"]) for r in table.to_pylist()
    ]
    assert [r["value"] for r in answer["rows"]] == ["101.25", "102.5"]
    assert answer["lineage"]["as_of"] == "2024-03-15"
    assert answer["lineage"]["requested"] == "2024-03-15"
    assert answer["lineage"]["inputs"] == jsonable(lineage["inputs"])


def jsonable(value):
    return json.loads(json.dumps(value, default=str))


def test_an_as_of_read_is_what_was_known_then(loaded, indicator_db):
    """As of 2024-03-08 the revision of that day is not yet usable (ADR 0032 §3)."""
    result = _duk(indicator_db.dsn, "obs", "SYNA", "--as-of", "2024-03-08", "--json")
    rows = _no_floats(result.stdout)["rows"]
    assert [(r["obs_date"], r["value"]) for r in rows] == [("2024-01-01", "100.0")]


def test_a_bare_call_reads_latest_and_says_so(loaded, indicator_db):
    result = _duk(indicator_db.dsn, "obs", "SYNA", "--json")
    assert result.exit_code == 0, result.output
    assert "latest" in result.stderr and "--as-of" in result.stderr
    lineage = _no_floats(result.stdout)["lineage"]
    assert lineage["requested"] == "none (latest by default)"
    assert lineage["read_basis"] == "latest (revised)"
    table = _duk(indicator_db.dsn, "obs", "SYNA", "--table")
    assert "by default: give --as-of or --latest" in table.stdout


def test_vintages_are_the_revision_history(loaded, indicator_db):
    result = _duk(indicator_db.dsn, "vintages", "SYNA", "--latest", "--json")
    assert result.exit_code == 0, result.output
    rows = _no_floats(result.stdout)["rows"]
    assert [(r["obs_date"], r["value"]) for r in rows] == [
        ("2024-01-01", "100.0"),
        ("2024-01-01", "101.25"),
        ("2024-02-01", "102.5"),
    ]


def test_a_panel_reads_its_members(loaded, indicator_db):
    result = _duk(indicator_db.dsn, "panel", "leading", "--latest", "--csv", "--wide")
    assert result.exit_code == 0, result.output
    rows = list(csv.DictReader(io.StringIO(result.stdout)))
    assert rows == [
        {"date": "2024-01-01", "SYNA": "101.25"},
        {"date": "2024-02-01", "SYNA": "102.5"},
    ]
    assert result.stderr.startswith("# latest (revised)")


def test_the_composites_are_refused_naming_their_milestone(loaded, indicator_db):
    result = _duk(indicator_db.dsn, "panel", "composites", "--latest")
    assert result.exit_code == 1
    assert "EI-13" in result.stderr


# ---------------------------------------------------------------------------
# --for-series --lag 1
# ---------------------------------------------------------------------------
def test_for_series_lags_each_date_one_session(loaded, indicator_db, tmp_path):
    """Worked by hand from the NYSE calendar and the rows above.

    2024-03-11 (Mon): the session before is Fri 2024-03-08. Known on 3-08 is
      what was available before it: January's first print, 100.0. February,
      available on 3-08, is not usable until the next session.
    2024-03-12 (Tue): the session before is 2024-03-11, on which the 3-08
      vintages are usable: February, 102.5.
    2024-03-10 (Sun): the last session before it, 2024-03-08: 100.0.
    """
    dates = tmp_path / "dates.csv"
    dates.write_text("date,ret\n2024-03-11,x\n2024-03-12,y\n2024-03-10,z\n")
    result = _duk(
        indicator_db.dsn,
        "panel",
        "leading",
        "--as-of",
        "2024-03-15",
        "--for-series",
        str(dates),
        "--lag",
        "1",
        "--csv",
    )
    assert result.exit_code == 0, result.output
    rows = list(csv.DictReader(io.StringIO(result.stdout)))
    assert rows == [
        {"date": "2024-03-11", "session_date": "2024-03-08", "SYNA": "100.0"},
        {"date": "2024-03-12", "session_date": "2024-03-11", "SYNA": "102.5"},
        {"date": "2024-03-10", "session_date": "2024-03-08", "SYNA": "100.0"},
    ]
    assert "# as of 2024-03-15 (strict)" in result.stderr


def test_for_series_needs_a_lag_and_a_lag_needs_for_series(
    loaded, indicator_db, tmp_path
):
    dates = tmp_path / "dates.csv"
    dates.write_text("date\n2024-03-11\n")
    no_lag = _duk(indicator_db.dsn, "panel", "leading", "--for-series", str(dates))
    assert no_lag.exit_code == 2 and "--lag" in no_lag.output
    no_file = _duk(indicator_db.dsn, "panel", "leading", "--lag", "1")
    assert no_file.exit_code == 2 and "--for-series" in no_file.output


# ---------------------------------------------------------------------------
# The registry and the calendar
# ---------------------------------------------------------------------------
def test_series_lists_the_registry_with_its_licence(loaded, indicator_db):
    result = _duk(indicator_db.dsn, "series", "--json")
    assert result.exit_code == 0, result.output
    answer = _no_floats(result.stdout)
    got = {r["code"]: r for r in answer["rows"]}
    assert set(got) == {"SYNA", "SYNB"}
    assert got["SYNB"]["licence"] == "third_party"
    assert got["SYNB"]["served_as"] == "third_party"
    assert got["SYNA"]["panel"] == "leading" and got["SYNA"]["state"] == "active"
    assert {r["code"] for r in answer["classification"]} == {"SYNA", "SYNB"}
    assert {r["code"] for r in answer["lifecycle"]} == {"SYNA", "SYNB"}
    unknown = _duk(indicator_db.dsn, "series", "NOPE")
    assert unknown.exit_code == 1 and "NOPE" in unknown.stderr


def test_the_calendar_reads_an_explicit_range(loaded, indicator_db):
    result = _duk(
        indicator_db.dsn,
        "calendar",
        "-s",
        "2024-03-01",
        "-e",
        "2024-03-31",
        "--json",
    )
    assert result.exit_code == 0, result.output
    rows = _no_floats(result.stdout)["rows"]
    assert [
        (r["release_date"], r["release_name"], r["kind"], r["codes"]) for r in rows
    ] == [("2024-03-08", "Synthetic Release", "annual", ["SYNA"])]
    none = _duk(
        indicator_db.dsn,
        "calendar",
        "-s",
        "2024-01-01",
        "-e",
        "2024-12-31",
        "--codes",
        "SYNB",
        "--json",
    )
    assert _no_floats(none.stdout)["rows"] == []


# ---------------------------------------------------------------------------
# The licence gate (ADR 0034 §4)
# ---------------------------------------------------------------------------
def test_a_withholding_read_drops_and_names_third_party_series(loaded, indicator_db):
    table, lineage = macro.panel_indicators(
        dsn=indicator_db.dsn,
        latest=True,
        codes=["SYNA", "SYNB"],
        withhold_third_party=True,
    )
    assert set(table.column("code").to_pylist()) == {"SYNA"}
    assert lineage["third_party"] == "withheld"
    assert lineage["withheld"] == [
        {"code": "SYNB", "licence": "third_party", "third_party_inputs": []}
    ]
    assert "mart.v_indicator_licence" in lineage["relations"]


def test_a_withholding_read_of_a_panel_drops_the_member(loaded, indicator_db):
    table, lineage = macro.panel_indicators(
        dsn=indicator_db.dsn, latest=True, panel="coincident", codes=["SYNA"],
        withhold_third_party=True,
    )  # fmt: skip
    assert set(table.column("code").to_pylist()) == {"SYNA"}
    assert [w["code"] for w in lineage["withheld"]] == ["SYNB"]


def test_a_withholding_read_of_only_third_party_series_is_refused(loaded, indicator_db):
    with pytest.raises(DataSourceError, match="withheld SYNB"):
        macro.panel_indicator_vintages(
            dsn=indicator_db.dsn, latest=True, codes=["SYNB"], withhold_third_party=True
        )


def test_a_direct_connection_is_the_owners_and_is_served(loaded, indicator_db):
    """A DSN is the host's own connection: the CLI serves everything, and says it
    did, in the lineage."""
    result = _duk(indicator_db.dsn, "obs", "SYNB", "--latest", "--json")
    assert result.exit_code == 0, result.output
    answer = _no_floats(result.stdout)
    assert [r["value"] for r in answer["rows"]] == ["0.1"]
    assert answer["lineage"]["third_party"] == "served"
    assert answer["lineage"]["withheld"] == []


# ---------------------------------------------------------------------------
# MCP: the same reads, withheld unless the server says otherwise
# ---------------------------------------------------------------------------
def test_mcp_panel_withholds_and_says_so(loaded, indicator_db):
    from fafnir_mcp import tools as T

    answer = T.macro_panel(
        dsn=indicator_db.dsn, codes=["SYNA", "SYNB"], as_of="2024-03-15"
    )
    assert {r["code"] for r in answer["rows"]} == {"SYNA"}
    assert [w["code"] for w in answer["lineage"]["withheld"]] == ["SYNB"]
    assert all(isinstance(r["value"], str) for r in answer["rows"])
    served = T.macro_panel(
        dsn=indicator_db.dsn,
        codes=["SYNA", "SYNB"],
        as_of="2024-03-15",
        withhold_third_party=False,
    )
    assert {r["code"] for r in served["rows"]} == {"SYNA", "SYNB"}


def test_mcp_series_vintages_and_catalogue(loaded, indicator_db):
    from fafnir_mcp import tools as T

    history = T.macro_series(
        dsn=indicator_db.dsn, code="SYNA", latest=True, vintages=True
    )
    assert [r["value"] for r in history["rows"]] == ["100.0", "101.25", "102.5"]
    known = T.macro_series(dsn=indicator_db.dsn, code="SYNA", as_of="2024-03-08")
    assert [r["value"] for r in known["rows"]] == ["100.0"]
    catalogue = T.macro_catalogue(dsn=indicator_db.dsn, details=True)
    assert {r["code"] for r in catalogue["rows"]} == {"SYNA", "SYNB"}
    assert catalogue["classification"]
    calendar = T.macro_calendar(
        dsn=indicator_db.dsn, start_date="2024-01-01", end_date="2024-12-31"
    )
    assert [r["release_date"] for r in calendar["rows"]] == [
        "2024-02-02",
        "2024-03-08",
    ]


def test_mcp_ops_tools_read_the_indicators_record(loaded, indicator_db):
    from fafnir_mcp import tools as T

    status = T.macro_registry_status(dsn=indicator_db.dsn, code="SYNA")
    assert [r["code"] for r in status["rows"]] == ["SYNA"]
    assert status["rows"][0]["vintages"] == 3
    assert status["rows"][0]["served_as"] == "public"
    runs = T.macro_ingestion_runs(dsn=indicator_db.dsn)
    assert [r["ingestion_run_id"] for r in runs["rows"]] == [loaded.run_id]
    for check in ("indicator_metadata_drift", "gap"):
        indicator_db.execute(
            "INSERT INTO ops.data_quality_flag (table_name, record_key, check_name, "
            "severity) VALUES ('core.indicator_series', %s::jsonb, %s, 'warn')",
            (json.dumps({"series_code": "SYNA", "field": "title"}), check),
        )
    flags = T.macro_dq(dsn=indicator_db.dsn)
    assert [f["check_name"] for f in flags["rows"]] == ["indicator_metadata_drift"]
