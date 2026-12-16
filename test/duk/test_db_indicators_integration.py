"""The indicator panels against fafnir (duk.datasource.macro; migrations 0058, 0060).

What a reader gets: values as decimal text beside the float, a read's stated time
in its lineage block, and the block's ``inputs``, which name every ingestion run,
landed dismal document and version, derivation (with its version), Treasury series
and NBER turn behind the rows, each turn with its basis. A refusal in the warehouse reaches the
caller as its message. Every row is SYNTHETIC (test/fafnir/indicator_reads_fixture).
"""

from __future__ import annotations

from test.fafnir.indicator_reads_fixture import Rows

import pytest

from duk.datasource import macro
from duk.datasource.base import DataSourceError

pytestmark = pytest.mark.integration


@pytest.fixture()
def loaded(indicator_db):
    rows = Rows(indicator_db)
    rows.series("SYNA")
    rows.series("USREC", panel="label", units="+1 or 0")
    rows.series(
        "SPRD",
        frequency="D",
        units="pct_points",
        panel="none",
        derivation="DGS10 - DGS3MO",
        inputs=["treasury:DGS10", "treasury:DGS3MO"],
    )
    rows.vintage("SYNA", "2024-01-01", "2024-02-02", "100.0")
    rows.vintage("SYNA", "2024-01-01", "2024-03-08", "101.25")
    rows.vintage("SYNA", "2024-02-01", "2024-03-08", "102.5")
    # October precedes every turn: hindsight, dated by the lag rule.
    for month, value in (
        ("2023-10-01", "0"),
        ("2023-11-01", "0"),
        ("2023-12-01", "1"),
        ("2024-01-01", "1"),
    ):
        rows.vintage(
            "USREC",
            month,
            "2024-06-03",
            value,
            source="lag_rule",
            available_on="2024-02-15",
        )
    rows.turn("2023-11-01", "peak", "2024-02-20")
    for day in ("2024-03-04", "2024-03-05"):
        rows.treasury("DGS10", day, "2024-03-06", "4.20")
        rows.treasury("DGS3MO", day, "2024-03-07", "5.45")
    return rows


def test_values_are_exact_text_beside_the_float(loaded, indicator_db):
    table, _ = macro.panel_indicators(
        dsn=indicator_db.dsn, as_of="2024-03-15", codes=["SYNA", "SPRD"]
    )
    got = {(r["code"], r["obs_date"].isoformat()): r for r in table.to_pylist()}
    assert got[("SYNA", "2024-01-01")]["value_exact"] == "101.25"
    assert got[("SYNA", "2024-01-01")]["value"] == 101.25
    assert got[("SPRD", "2024-03-05")]["value_exact"] == "-1.25"
    assert got[("SPRD", "2024-03-05")]["available_on"].isoformat() == "2024-03-07"
    # The per-row lineage lists are folded into the block, not left in the table.
    assert not set(macro._LINEAGE_LISTS) & set(table.column_names)


def test_the_lineage_block_names_everything_the_rows_read(loaded, indicator_db):
    _, lineage = macro.panel_indicators(
        dsn=indicator_db.dsn,
        as_of="2024-03-15",
        codes=["SYNA", "SPRD", "USREC"],
        real_time="dated",
    )
    assert lineage["read"] == "panel_indicators"
    assert lineage["as_of"] == "2024-03-15" and lineage["read_basis"] == "as of"
    assert lineage["real_time"] == "dated"
    assert lineage["series"] == ["SPRD", "SYNA", "USREC"]
    inputs = lineage["inputs"]
    assert inputs["ingestion_runs"] == [loaded.run_id]
    assert [
        (p["code"], p["contract"], p["dismal_version"])
        for p in inputs["landing_payloads"]
    ] == [
        ("SYNA", "dismal.fred.vintages", "0.2.0"),
        ("USREC", "dismal.fred.vintages", "0.2.0"),
    ]
    assert all(len(p["payload_sha256"]) == 64 for p in inputs["landing_payloads"])
    assert inputs["dismal_versions"] == ["0.2.0"]
    assert inputs["derivations"] == [
        {
            "code": "SPRD",
            "derivation": "DGS10 - DGS3MO",
            "derivation_version": 1,
            "inputs": ["treasury:DGS10", "treasury:DGS3MO"],
        }
    ]
    assert inputs["treasury_series"] == ["DGS10", "DGS3MO"]
    assert inputs["treasury_rows_read"] == 4
    # The label's November to January are dated by the peak's announcement.
    assert [
        (t["turn_type"], t["turn_month"], t["announced_on"])
        for t in inputs["nber_turns"]
    ] == [("peak", "2023-11-01", "2024-02-20")]
    assert inputs["nber_turns"][0]["source_commit"] == "b" * 40
    assert inputs["nber_turns"][0]["basis"] == "announced"
    assert inputs["nber_turn_counts"] == {"announced": 1, "stated": 0}
    assert lineage["flags"] == {
        "strict_gaps": 0,
        "dated_by_rule": 1,
        "hindsight": 1,
        "nber_announced": 3,
        "nber_stated": 0,
    }
    assert {s["relation"] for s in lineage["sources"]} == {
        "core.indicator_vintage",
        "core.economic_observation",
        "core.nber_turn_announcement",
    }
    assert lineage["state"]["SPRD"]["relation"] == "derived on read"
    assert lineage["state"]["SYNA"]["vintages"] == 3


def test_the_lineage_block_counts_stated_turns_apart(loaded, indicator_db):
    """A turn before 1980 known from the stated date (migration 0060) dates the
    October the announced peak cannot; the block says it was a stated turn."""
    loaded.turn("2023-03-01", "trough", "2024-01-10", "stated")
    _, lineage = macro.panel_indicators(
        dsn=indicator_db.dsn, as_of="2024-03-15", codes=["USREC"], real_time="dated"
    )
    assert [(t["turn_month"], t["basis"]) for t in lineage["inputs"]["nber_turns"]] == [
        ("2023-03-01", "stated"),
        ("2023-11-01", "announced"),
    ]
    assert lineage["inputs"]["nber_turn_counts"] == {"announced": 1, "stated": 1}
    assert lineage["flags"] == {
        "strict_gaps": 0,
        "dated_by_rule": 0,
        "hindsight": 0,
        "nber_announced": 3,
        "nber_stated": 1,
    }


def test_a_latest_read_says_so(loaded, indicator_db):
    table, lineage = macro.panel_indicators(
        dsn=indicator_db.dsn, latest=True, codes=["SYNA"]
    )
    assert lineage["as_of"] == "latest"
    assert lineage["read_basis"] == "latest (revised)"
    assert lineage["real_time"] is None
    assert lineage["args"]["as_of"] == "latest"
    assert [r["value_exact"] for r in table.to_pylist()] == ["101.25", "102.5"]


def test_a_panel_is_read_by_its_members_and_a_label_never_is(loaded, indicator_db):
    _, lineage = macro.panel_indicators(
        dsn=indicator_db.dsn, as_of="2024-03-15", panel="leading"
    )
    assert lineage["series"] == ["SYNA"]
    with pytest.raises(DataSourceError, match="never a feature"):
        macro.panel_indicators(dsn=indicator_db.dsn, as_of="2024-03-15", panel="label")


def test_the_revision_history_and_its_lineage(loaded, indicator_db):
    table, lineage = macro.panel_indicator_vintages(
        dsn=indicator_db.dsn, codes=["SYNA"], as_of="2024-03-09"
    )
    rows = table.to_pylist()
    assert [(r["obs_date"].isoformat(), r["value_text"]) for r in rows] == [
        ("2024-01-01", "100.0"),
        ("2024-01-01", "101.25"),
        ("2024-02-01", "102.5"),
    ]
    assert rows[0]["realtime_end"].isoformat() == "2024-03-08"
    assert lineage["read"] == "panel_indicator_vintages"
    assert lineage["inputs"]["ingestion_runs"] == [loaded.run_id]
    assert lineage["inputs"]["dismal_versions"] == ["0.2.0"]


@pytest.mark.parametrize(
    "read, kwargs, message",
    [
        (macro.panel_indicators, dict(as_of="2024-03-15", codes=["NOPE"]), "NOPE"),
        (
            macro.panel_indicator_vintages,
            dict(as_of="2024-03-15", codes=["SPRD"]),
            "derived",
        ),
        (
            macro.panel_indicators,
            dict(
                as_of="2024-03-15",
                codes=["SYNA"],
                grid="session",
                start_date="2024-03-01",
                end_date="2024-03-20",
            ),
            "2024-03-15",
        ),
    ],
)
def test_a_warehouse_refusal_reaches_the_caller(
    loaded, indicator_db, read, kwargs, message
):
    with pytest.raises(DataSourceError, match=message):
        read(dsn=indicator_db.dsn, **kwargs)
