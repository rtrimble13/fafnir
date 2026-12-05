"""`duk factor` and the factor MCP tools (roadmap M7; needs FAFNIR_TEST_DSN).

The command is a thin print of the reads tested in test_db_factor_api_integration;
what is tested here is what the print adds or could drop: the provenance in every
format (JSON's envelope field, CSV's stderr lines and file sidecar, the table's
head), the securities named by ticker or sid:, and that an agent asking through
MCP gets the rows a person gets.
"""

from __future__ import annotations

import csv
import io
import json
from test.duk import factor_support as fs

import pytest
from click.testing import CliRunner

from duk.cli import main as duk_main
from duk.datasource import db as ds_db

pytestmark = pytest.mark.integration


def _duk(factor_loaded, *args):
    result = CliRunner().invoke(
        duk_main, ["factor", *args], env={"FAFNIR_DSN": factor_loaded["dsn"]}
    )
    return result


def test_json_carries_the_provenance_beside_the_rows(factor_loaded):
    result = _duk(factor_loaded, "exposures", "--date", "2020-06-10", "--json")
    assert result.exit_code == 0, result.output
    answer = json.loads(result.stdout)
    assert set(answer) == {"provenance", "rows"}
    prov = answer["provenance"]
    assert prov["model"]["name"] == "us_equity_v1"
    assert prov["model"]["status"] == "production" and prov["production"] is True
    assert prov["run_ids"] == [fs.RUN2B]
    assert "no --exact" in prov["estimates"]
    row = answer["rows"][0]
    assert row["date"] == "2020-06-10" and row["run_id"] == fs.RUN2B
    assert {"size", "size__transformed", "size__imputed"} <= set(row)


def test_csv_writes_rows_to_stdout_and_the_provenance_to_stderr(
    factor_loaded, tmp_path
):
    result = CliRunner().invoke(
        duk_main,
        [
            "factor",
            "returns",
            "-s",
            "2020-06-08",
            "-e",
            "2020-06-16",
            "--csv",
            "--factor",
            "size,beta",
        ],
        env={"FAFNIR_DSN": factor_loaded["dsn"]},
    )
    assert result.exit_code == 0, result.output
    rows = list(csv.DictReader(io.StringIO(result.stdout)))
    assert {r["factor_code"] for r in rows} == {"size", "beta"}
    assert {r["run_id"] for r in rows} == {fs.RUN2B}
    assert result.stderr.startswith("# model us_equity_v1@1 (production)")
    assert f"# runs: {fs.RUN2B}" in result.stderr
    out = tmp_path / "returns.csv"
    again = _duk(
        factor_loaded,
        "returns",
        "-s",
        "2020-06-08",
        "-e",
        "2020-06-16",
        "--csv",
        "-q",
        "-o",
        str(out),
    )
    assert again.exit_code == 0, again.output
    side = json.loads((tmp_path / "returns.provenance.json").read_text())
    assert side["read"] == "factor_returns" and side["run_ids"] == [fs.RUN2B]


def test_a_table_is_headed_by_the_model_and_its_notes(factor_loaded):
    factor_loaded["db"].execute("UPDATE factor.model_def SET status = 'published'")
    result = _duk(
        factor_loaded,
        "returns",
        "--model",
        "us_equity_v1@1",
        "-s",
        "2020-06-08",
        "-e",
        "2020-06-09",
        "--table",
    )
    assert result.exit_code == 0, result.output
    assert "us_equity_v1@1 (published)" in result.stdout
    assert "is published, not a production version" in result.stdout


def test_securities_are_named_by_ticker_or_sid(factor_loaded):
    fs.security_named(factor_loaded["db"], "ZZFA", 1003)
    result = _duk(
        factor_loaded,
        "exposures",
        "ZZFA",
        "-s",
        "2020-06-01",
        "-e",
        "2020-06-12",
        "--json",
    )
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)["rows"]
    assert rows and {r["security_id"] for r in rows} == {1003}
    assert {r["symbol"] for r in rows} == {"ZZFA"}
    by_sid = _duk(
        factor_loaded,
        "specific",
        "sid:1003",
        "-s",
        "2020-06-08",
        "-e",
        "2020-06-12",
        "--json",
    )
    assert by_sid.exit_code == 0, by_sid.output
    assert {r["security_id"] for r in json.loads(by_sid.stdout)["rows"]} == {1003}


def test_specific_reads_its_securities_from_a_file(factor_loaded, tmp_path):
    """A portfolio's securities, one or more per line, as `duk factor exposures`
    takes them; the file and the arguments together."""
    fs.security_named(factor_loaded["db"], "ZZFA", 1003)
    listing = tmp_path / "ids.txt"
    listing.write_text("sid:1003\n", encoding="utf-8")
    args = ("-s", "2020-06-08", "-e", "2020-06-12", "--json")
    from_file = _duk(factor_loaded, "specific", "--symbols-file", str(listing), *args)
    assert from_file.exit_code == 0, from_file.output
    named = _duk(factor_loaded, "specific", "ZZFA", *args)
    assert named.exit_code == 0, named.output
    rows = json.loads(from_file.stdout)["rows"]
    assert rows and {r["security_id"] for r in rows} == {1003}
    strip = [{k: v for k, v in r.items() if k != "symbol"} for r in rows]
    assert strip == [
        {k: v for k, v in r.items() if k != "symbol"}
        for r in json.loads(named.stdout)["rows"]
    ]
    both = _duk(
        factor_loaded, "specific", "ZZFA", "--symbols-file", str(listing), *args
    )
    assert both.exit_code == 0, both.output
    assert len(json.loads(both.stdout)["rows"]) == len(rows)  # named twice, read once
    none = _duk(factor_loaded, "specific", *args)
    assert none.exit_code == 2 and "--symbols-file" in none.output


def test_a_refused_read_exits_1_with_its_message(factor_loaded):
    result = _duk(
        factor_loaded, "covariance", "--date", "2020-06-10", "--model", "nope"
    )
    assert result.exit_code == 1
    assert "unknown model 'nope'" in result.output
    usage = _duk(factor_loaded, "exposures", "-s", "2020-06-01", "-e", "2020-06-05")
    assert usage.exit_code == 2  # a range needs securities


def test_every_command_answers_from_the_fixture(factor_loaded):
    for args in (
        ["models"],
        ["exposures", "--date", "2020-06-10", "--raw"],
        ["covariance", "--date", "2020-06-16", "--correlation"],
        ["indices", "-s", "2020-05-15", "-e", "2020-06-16"],
        ["runs"],
        ["diagnostics", "--date", "2020-06-10", "--breached"],
    ):
        result = _duk(factor_loaded, *args, "--json")
        assert result.exit_code == 0, (args, result.output)
        answer = json.loads(result.stdout)
        assert set(answer) == {"provenance", "rows"}, args


# -- MCP ----------------------------------------------------------------------------
def test_the_mcp_tools_return_the_rows_duk_reads(factor_loaded):
    pytest.importorskip("mcp", reason="the mcp SDK is an optional dependency")
    from fafnir_mcp import tools as T

    dsn = factor_loaded["dsn"]
    fs.security_named(factor_loaded["db"], "ZZFA", 1003)
    got = T.factor_exposures(
        dsn=dsn, symbols=["ZZFA"], start_date="2020-06-01", end_date="2020-06-12"
    )
    read, _ = ds_db.factor_exposures(
        dsn=dsn, security_ids=[1003], start_date="2020-06-01", end_date="2020-06-12"
    )
    assert got["row_count"] == read.num_rows > 0
    assert {r["symbol"] for r in got["rows"]} == {"ZZFA"}
    assert got["provenance"]["model"]["name"] == "us_equity_v1"
    returns = T.factor_returns(
        dsn=dsn, start_date="2020-06-08", end_date="2020-06-16", factors=["size"]
    )
    assert {r["run_id"] for r in returns["rows"]} == {fs.RUN2B}
    cov = T.factor_covariance(dsn=dsn, date="2020-06-16")
    assert len(cov["rows"]) == 17 and cov["rows"][0]["factor"] == "market"
    models = T.factor_models(dsn=dsn)
    assert models["row_count"] == 17
