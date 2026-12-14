"""The regime read (`regime_probabilities`, `duk macro regime`, MCP `macro_regime`)
against fafnir (migration 0063; EI-14, #349; needs FAFNIR_TEST_DSN).

The runs are SYNTHETIC (test/fafnir/regime_artifacts.seed): a model version with
backfill, daily and research runs. What is tested is what a reader relies on: the
real-time path takes one run per as-of date (daily, else backfill; never research),
an as-of read sees only runs known then, a run read is the last of them, the
model is named or refused, and every answer says it is a filtered probability,
not a forecast, with no projected probability anywhere (EI-R15).
"""

from __future__ import annotations

import json
from test.fafnir import regime_artifacts as ra

import pytest
from click.testing import CliRunner

from duk.cli import main as duk_main
from duk.datasource import macro
from duk.datasource.base import DataSourceError

pytestmark = pytest.mark.integration

LABEL = "filtered probability; not a forecast"


@pytest.fixture()
def seeded(indicator_db):
    return ra.seed(indicator_db)


def _rows(panel):
    return [
        (r["as_of"].isoformat(), r["state"], r["probability"], r["run_type"])
        for r in panel.table.to_pylist()
    ]


def test_the_realtime_path_is_one_run_per_date_daily_before_backfill(
    indicator_db, seeded
):
    panel = macro.regime_probabilities(dsn=indicator_db.dsn, latest=True)
    assert _rows(panel) == [
        ("2024-02-05", "contraction", 0.25, "backfill"),
        ("2024-02-05", "expansion", 0.75, "backfill"),
        ("2024-03-11", "contraction", 0.5, "daily"),
        ("2024-03-11", "expansion", 0.5, "daily"),
        ("2024-04-08", "contraction", 0.625, "daily"),
        ("2024-04-08", "expansion", 0.375, "daily"),
    ]
    assert panel.table.column("probability_exact").to_pylist()[0] == "0.25"
    lin = panel.lineage
    assert lin["probability"] == LABEL
    assert lin["model"]["name"] == "us_cycle_v1" and lin["path"] == "realtime"
    assert lin["as_of"] == "latest" and lin["read_basis"] == "latest"
    assert lin["sources"][0]["relation"] == "core.regime_run"
    assert lin["sources"][0]["runs"] == 4  # daily and backfill
    # Nothing projected: the rows are the runs' own months, and no column holds a
    # transition or a predicted probability.
    assert set(panel.table.column_names) == {
        "model_name",
        "model_version",
        "as_of",
        "reference_month",
        "reference_age_months",
        "state",
        "probability",
        "probability_exact",
        "run_type",
        "run_id",
    }


def test_an_as_of_read_sees_only_the_runs_known_then(indicator_db, seeded):
    early = macro.regime_probabilities(dsn=indicator_db.dsn, as_of="2024-03-10")
    assert {r[0] for r in _rows(early)} == {"2024-02-05"}
    on = macro.regime_probabilities(dsn=indicator_db.dsn, as_of="2024-03-11")
    assert {r[0] for r in _rows(on)} == {"2024-02-05", "2024-03-11"}
    assert on.lineage["as_of"] == "2024-03-11"
    ranged = macro.regime_probabilities(
        dsn=indicator_db.dsn,
        latest=True,
        start_date="2024-03-01",
        end_date="2024-03-31",
    )
    assert {r[0] for r in _rows(ranged)} == {"2024-03-11"}
    before = macro.regime_probabilities(dsn=indicator_db.dsn, as_of="2024-01-01")
    assert before.table.num_rows == 0


def test_a_run_read_is_the_last_run_known(indicator_db, seeded):
    run = macro.regime_probabilities(
        dsn=indicator_db.dsn, as_of="2024-04-01", path="run"
    )
    assert _rows(run) == [
        ("2024-03-11", "contraction", 0.5, "daily"),
        ("2024-03-11", "expansion", 0.5, "daily"),
    ]
    assert run.table.column("run_id").to_pylist() == [seeded["2024-03-11/daily"]] * 2
    with pytest.raises(DataSourceError, match="no run of us_cycle_v1@1"):
        macro.regime_probabilities(dsn=indicator_db.dsn, as_of="2024-01-01", path="run")
    with pytest.raises(DataSourceError, match="bound the realtime path"):
        macro.regime_probabilities(
            dsn=indicator_db.dsn, latest=True, path="run", start_date="2024-01-01"
        )


def test_the_read_says_when_and_which_model(indicator_db, seeded):
    with pytest.raises(DataSourceError, match="as of a date or latest"):
        macro.regime_probabilities(dsn=indicator_db.dsn)
    with pytest.raises(DataSourceError, match="no regime model nope@1"):
        macro.regime_probabilities(dsn=indicator_db.dsn, latest=True, model="nope@1")
    ra.seed(indicator_db, version="2")
    with pytest.raises(DataSourceError, match="more than one regime model version"):
        macro.regime_probabilities(dsn=indicator_db.dsn, latest=True)
    named = macro.regime_probabilities(
        dsn=indicator_db.dsn, latest=True, model="us_cycle_v1@2"
    )
    assert named.lineage["model"]["version"] == "2"


def test_an_empty_warehouse_says_no_run_is_loaded(indicator_db):
    with pytest.raises(DataSourceError, match="holds no regime run"):
        macro.regime_probabilities(dsn=indicator_db.dsn, latest=True)


def _duk(dsn, *args):
    return CliRunner().invoke(duk_main, ["macro", *args], env={"FAFNIR_DSN": dsn})


def test_duk_macro_regime_prints_exact_values_and_the_label(indicator_db, seeded):
    result = _duk(
        indicator_db.dsn, "regime", "--as-of", "2024-04-30", "--path", "run", "--json"
    )
    assert result.exit_code == 0, result.output

    def refuse(token):
        raise AssertionError(f"a JSON float: {token}")

    body = json.loads(result.stdout, parse_float=refuse)
    assert [r["probability"] for r in body["rows"]] == ["0.625", "0.375"]
    assert body["lineage"]["probability"] == LABEL
    assert body["lineage"]["requested"] == "2024-04-30"
    table = _duk(indicator_db.dsn, "regime", "--latest")
    assert table.exit_code == 0, table.output
    assert f"us_cycle_v1@1, realtime path: {LABEL}" in table.output
    bare = _duk(indicator_db.dsn, "regime")
    assert "latest (revised)" in bare.stderr


def test_macro_regime_over_mcp_carries_the_note(indicator_db, seeded):
    from fafnir_mcp import tools as T

    out = T.macro_regime(dsn=indicator_db.dsn, latest=True, path="run")
    assert [r["probability"] for r in out["rows"]] == ["0.625", "0.375"]
    assert out["note"].startswith("Filtered probability; not a forecast.")
    assert out["lineage"]["probability"] == LABEL
