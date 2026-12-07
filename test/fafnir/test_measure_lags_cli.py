"""`fafnir indicators measure-lags` (#338): proposes, prints, writes nothing.

No database and no network: the inventory is the SYNTHETIC sample, the vintages
are SYNTHETIC dismal documents, and dismal is a stand-in.
"""

from __future__ import annotations

import hashlib
import json
import types
from test.fafnir import dismal_documents as docs
from test.fafnir import indicator_samples as samples

import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.sources.dismal import DismalCommand

END = "9999-12-31"
#: First vintage 2010-01-15 (back history); then two first releases, the longer
#: 36 days after its period's end.
ROWS = [
    ("2009-10-01", "2010-01-15", END, "100"),
    ("2009-12-01", "2010-02-05", END, "105"),
    ("2010-01-01", "2010-03-05", END, "110"),
]


@pytest.fixture()
def inventory(tmp_path):
    path = tmp_path / "inventory.toml"
    path.write_text(samples.SAMPLE, encoding="utf-8")
    return path


@pytest.fixture()
def fake(monkeypatch):
    f = docs.FakeDismal()
    real = DismalCommand.__init__

    def init(self, dismal_path="dismal", *, runner=None, timeout=600.0):
        real(self, dismal_path, runner=f, timeout=timeout)

    monkeypatch.setattr(DismalCommand, "__init__", init)
    return f


def _run(*args):
    return CliRunner().invoke(
        cli.indicators,
        ["measure-lags", *args],
        obj={"config": types.SimpleNamespace(dsn="unused", dismal_path="dismal")},
    )


def _digest(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_a_saved_document_is_measured_offline_and_nothing_is_written(
    inventory, tmp_path, fake
):
    saved = tmp_path / "testa.json"
    saved.write_text(json.dumps(docs.vintages("TESTA", ROWS)), encoding="utf-8")
    before = _digest(inventory)
    result = _run(
        "--series", "TESTA", "--inventory", str(inventory),
        "--document", f"TESTA={saved}", "--offline",
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert "lag_rule_days = 49" in result.output
    assert 'bounds = ["95", "115"]' in result.output
    assert "units =" not in result.output  # offline: FRED was not asked
    assert fake.commands == []
    assert _digest(inventory) == before


def test_online_it_proposes_what_fred_states_and_the_release(inventory, fake):
    fake.vintages["TESTA"] = ROWS
    fake.info["TESTA"] = {
        "units": "Index",
        "seasonal_adjustment": "Seasonally Adjusted",
    }
    fake.releases["TESTA"] = [(50, "Synthetic Release", "2000-01-01", END)]
    result = _run("--series", "TESTA", "--inventory", str(inventory), "--pause", "0",
                  "--format", "json")  # fmt: skip
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["writes"] == "nothing"
    [one] = body["series"]
    assert one["proposed"] == {
        "lag_rule_days": 49,
        "bounds": ["95", "115"],
        "units": "Index",
        "seasonal_adjustment": "Seasonally Adjusted",
        "release_id": 50,
    }
    assert 'units = "Index"' in one["edit"]
    assert fake.commands == [
        ["fred", "data", "TESTA", "--vintages", "all", "--format", "json"],
        ["fred", "data", "TESTA", "--format", "json", "--raw", "--meta", "--latest"],
        ["fred", "series", "release", "TESTA", "--format", "json"],
    ]


def test_a_series_with_nothing_to_measure_gets_no_proposal_and_exits_one(
    inventory, tmp_path, fake
):
    only_back = [("2009-10-01", "2010-01-15", END, "100")]
    saved = tmp_path / "testb.json"
    saved.write_text(json.dumps(docs.vintages("TESTB", only_back)), encoding="utf-8")
    result = _run("--series", "TESTB", "--inventory", str(inventory),
                  "--document", f"TESTB={saved}", "--offline")  # fmt: skip
    assert result.exit_code == 1
    assert "lag_rule_days =" not in result.output
    assert "NOT PROPOSED" in result.output


def test_a_document_of_an_unknown_contract_is_refused(inventory, tmp_path, fake):
    saved = tmp_path / "testa.json"
    saved.write_text(
        json.dumps({**docs.vintages("TESTA", ROWS), "contract_version": 2}),
        encoding="utf-8",
    )
    result = _run("--series", "TESTA", "--inventory", str(inventory),
                  "--document", f"TESTA={saved}", "--offline")  # fmt: skip
    assert result.exit_code == 1
    assert "not one this fafnir reads" in result.output


def test_derived_series_need_no_lag_rule_and_unknown_codes_are_refused(inventory, fake):
    result = _run("--series", "TESTD", "--inventory", str(inventory), "--offline")
    assert result.exit_code == 0, result.output
    assert "derived" in result.output and fake.commands == []
    result = _run("--series", "NOPE", "--inventory", str(inventory))
    assert result.exit_code == 1 and "NOPE" in result.output


def test_usage_errors(inventory, tmp_path, fake):
    assert _run("--inventory", str(inventory)).exit_code == 2
    result = _run("--series", "TESTA", "--inventory", str(inventory),
                  "--document", f"TESTB={tmp_path / 'x.json'}")  # fmt: skip
    assert result.exit_code == 2 and "not measured" in result.output
    result = _run("--series", "TESTA", "--inventory", str(inventory),
                  "--document", "TESTA")  # fmt: skip
    assert result.exit_code == 2


def test_an_outage_is_exit_75(inventory, fake):
    fake.fail["TESTA"] = (5, "synthetic: the network went away")
    result = _run("--series", "TESTA", "--inventory", str(inventory))
    assert result.exit_code == 75
