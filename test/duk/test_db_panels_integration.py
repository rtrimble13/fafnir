"""The bulk panel reads (ADR 0025, migration 0053) against a real warehouse.

Each test is a way these reads could hand the factor model a plausible wrong
number: a total return that misses a split, a dividend or a spin factor; an earlier
return moved by a later action; a statement version that was not yet known; a
blanked item that leaves a stale value standing; a lineage block that names a load
the rows did not come from; an over-size request answered with part of a table.

Every row is synthetic. Dates are in 2024, inside the seeded NYSE calendar.
"""

from __future__ import annotations

import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from test.duk.test_db_fundamentals import _put, _security

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from duk.cli import main as duk_main
from duk.datasource import db as ds_db
from duk.datasource import panels
from duk.datasource.base import ApiAddress, DataSourceError, Panel
from fafnir.db import repository as repo
from fafnir.ingest import adjustments

pytestmark = pytest.mark.integration

DSN = os.environ.get("FAFNIR_TEST_DSN", "")
D = date
SCHEMA = Path(__file__).parents[2] / "doc" / "schemas" / "factor-manifest.schema.json"


def _run(db, endpoint="test") -> int:
    return db.fetchone(
        "INSERT INTO ops.ingestion_run (endpoint, status) VALUES (%s, 'success') "
        "RETURNING ingestion_run_id",
        (endpoint,),
    )["ingestion_run_id"]


def _bars(db, sid, bars, run=None):
    repo.upsert_daily_prices(
        db,
        [
            {
                "security_id": sid,
                "trade_date": day,
                "open": Decimal(c),
                "high": Decimal(c),
                "low": Decimal(c),
                "close": Decimal(c),
                "volume": 1000,
            }
            for day, c in bars
        ],
        ingestion_run_id=run,
        source="sharadar",
    )


def _rows(panel: Panel, sid=None) -> dict:
    """The table's rows by trade date (or the whole list without a date column)."""
    rows = panel.table.to_pylist()
    if sid is not None:
        rows = [r for r in rows if r["security_id"] == sid]
    return (
        {r["trade_date"]: r for r in rows}
        if "trade_date" in panel.table.column_names
        else rows
    )


# ---------------------------------------------------------------------------
# panel_prices
# ---------------------------------------------------------------------------
# Raw closes across a 2-for-1 split (2024-03-04), a 1.00 dividend (2024-03-05) and
# a spin factor of 0.8 stored as a 5-for-4 split (2024-03-06), then a gap.
ACTIONS_BARS = [
    (D(2024, 3, 1), "100"),
    (D(2024, 3, 4), "52"),
    (D(2024, 3, 5), "51.48"),
    (D(2024, 3, 6), "41.6"),
    (D(2024, 3, 7), "42"),
    (D(2024, 3, 12), "43"),  # 8, 9 (weekend), 11 missing: three sessions
]


@pytest.fixture()
def actions(db):
    sid = _security(db, "ZZACT")
    _bars(db, sid, ACTIONS_BARS)
    repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="split",
        ex_date=D(2024, 3, 4),
        split_numerator=2,
        split_denominator=1,
    )
    repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="dividend",
        ex_date=D(2024, 3, 5),
        dividend_amount=1,
    )
    repo.add_operator_action(
        db,
        security_id=sid,
        action_type="split",
        ex_date=D(2024, 3, 6),
        split_numerator=Decimal(5),
        split_denominator=Decimal(4),
        note="synthetic spin-off: price factor 0.8",
        created_by="tester",
        split_kind=repo.SPLIT_KIND_SPIN,
    )
    adjustments.compute_for_security(db, sid)
    return sid


def test_a_total_return_carries_a_split_a_dividend_and_a_spin_factor(actions):
    table, lineage = ds_db.panel_prices(
        dsn=DSN, start_date="2024-03-01", end_date="2024-03-31", security_ids=[actions]
    )
    got = _rows(Panel(table, lineage))
    assert got[D(2024, 3, 1)]["total_return"] is None  # the first bar
    # 2-for-1 on the ex-date: 52 against 100 / 2.
    assert got[D(2024, 3, 4)]["total_return"] == pytest.approx(52 / 50 - 1, abs=1e-12)
    # A 1.00 dividend valued on the prior raw close: factor 51/52.
    assert got[D(2024, 3, 5)]["total_return"] == pytest.approx(
        51.48 / (52 * 51 / 52) - 1, abs=1e-12
    )
    # A spin factor of 0.8: 41.6 against 51.48 x 0.8.
    assert got[D(2024, 3, 6)]["total_return"] == pytest.approx(
        41.6 / (51.48 * 0.8) - 1, abs=1e-12
    )
    assert got[D(2024, 3, 7)]["total_return"] == pytest.approx(42 / 41.6 - 1, abs=1e-12)
    for day in (D(2024, 3, 4), D(2024, 3, 5), D(2024, 3, 6), D(2024, 3, 7)):
        assert got[day]["sessions_spanned"] == 1
    # Across a gap the return is the previous bar's, and says how far it reaches.
    gap = got[D(2024, 3, 12)]
    assert gap["prev_trade_date"] == D(2024, 3, 7)
    assert gap["sessions_spanned"] == 3
    assert gap["total_return"] == pytest.approx(43 / 42 - 1, abs=1e-12)
    # A spin factor moves the price factor, not volume: no share count changed.
    assert got[D(2024, 3, 5)]["volume_factor"] == got[D(2024, 3, 6)]["volume_factor"]


def test_a_range_that_starts_mid_history_reads_the_bar_before_it(actions):
    table, _ = ds_db.panel_prices(
        dsn=DSN, start_date="2024-03-05", end_date="2024-03-05", security_ids=[actions]
    )
    (row,) = table.to_pylist()
    assert row["prev_trade_date"] == D(2024, 3, 4)
    assert row["total_return"] == pytest.approx(51.48 / 51 - 1, abs=1e-12)


def test_a_later_action_does_not_move_an_earlier_return(db, actions):
    before = _rows(
        ds_db.panel_prices(
            dsn=DSN,
            start_date="2024-03-01",
            end_date="2024-03-12",
            security_ids=[actions],
        )
    )
    _bars(db, actions, [(D(2024, 6, 3), "10")])
    repo.upsert_corporate_action(
        db,
        security_id=actions,
        action_type="split",
        ex_date=D(2024, 6, 3),
        split_numerator=4,
        split_denominator=1,
    )
    adjustments.compute_for_security(db, actions)
    after = _rows(
        ds_db.panel_prices(
            dsn=DSN,
            start_date="2024-03-01",
            end_date="2024-03-12",
            security_ids=[actions],
        )
    )
    for day, row in before.items():
        # The adjusted close restates; the return between two bars does not.
        assert after[day]["close_adj"] == pytest.approx(row["close_adj"] / 4, rel=1e-12)
        if row["total_return"] is None:
            assert after[day]["total_return"] is None
        else:
            assert after[day]["total_return"] == pytest.approx(
                row["total_return"], abs=1e-12
            )


def test_market_cap_is_the_daily_market_cap_functions(db):
    sid = _security(db, "ZZCAP")
    _bars(db, sid, [(D(2024, 4, 1), "20"), (D(2024, 4, 2), "21")])
    _put(
        db,
        "balance_sheet",
        sid,
        D(2023, 12, 31),
        "2023-FY",
        D(2024, 2, 15),
        total_assets=10,
        shares_outstanding=1000,
    )
    got = _rows(
        ds_db.panel_prices(
            dsn=DSN, start_date="2024-04-01", end_date="2024-04-02", security_ids=[sid]
        )
    )
    expected = {
        r["trade_date"]: r
        for r in db.fetchall(
            "SELECT * FROM mart.fn_daily_market_cap(%s::bigint[], %s, %s)",
            ([sid], D(2024, 4, 1), D(2024, 4, 2)),
        )
    }
    assert expected, "the seed must give the function a count in force"
    for day, row in expected.items():
        assert got[day]["market_cap"] == pytest.approx(float(row["market_cap"]))
        assert got[day]["mcap_fiscal_date"] == row["fiscal_date"]
        assert got[day]["mcap_known_from"] == row["known_from"]


def test_without_ids_every_security_with_a_bar_in_the_range_is_read(db, actions):
    other = _security(db, "ZZOTH")
    _bars(db, other, [(D(2024, 3, 7), "5")])
    idle = _security(db, "ZZIDL")
    _bars(db, idle, [(D(2024, 1, 2), "5")])
    table, _ = ds_db.panel_prices(
        dsn=DSN, start_date="2024-03-01", end_date="2024-03-31"
    )
    assert set(table.column("security_id").to_pylist()) == {actions, other}


def test_the_lineage_names_the_highest_run_among_the_bars_returned(db):
    sid = _security(db, "ZZRUN")
    early, late, outside = _run(db), _run(db), _run(db)
    _bars(db, sid, [(D(2024, 5, 1), "10")], run=early)
    _bars(db, sid, [(D(2024, 5, 2), "11")], run=late)
    _bars(db, sid, [(D(2024, 7, 1), "12")], run=outside)  # not in the range
    _, lineage = ds_db.panel_prices(
        dsn=DSN, start_date="2024-05-01", end_date="2024-05-31", security_ids=[sid]
    )
    (prices,) = [s for s in lineage["sources"] if s["relation"] == "core.daily_price"]
    assert prices["max_ingestion_run_id"] == late
    assert prices["rows"] == 2
    relations = {s["relation"] for s in lineage["sources"]}
    assert {"core.corporate_action", "core.adjustment_factor"} <= relations
    _valid_lineage(lineage)


def _valid_lineage(lineage):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA.read_text())
    block = {**schema["$defs"]["lineage_block"], "$defs": schema["$defs"]}
    jsonschema.Draft202012Validator(block).validate(lineage)


# ---------------------------------------------------------------------------
# panel_statements
# ---------------------------------------------------------------------------
@pytest.fixture()
def filings(db):
    """FY2023 filed 2024-02-15 (revenue 100, 1,000 shares), restated 2024-06-01
    with revenue blanked, and FY2024 filed 2025-02-14: known only after 2024."""
    sid = _security(db, "ZZFIL")
    run = _run(db)
    fy23 = D(2023, 12, 31)
    _put(
        db,
        "income",
        sid,
        fy23,
        "2023-FY",
        D(2024, 2, 15),
        known_to=D(2024, 6, 1),
        revenue=100,
        ingestion_run_id=run,
    )
    _put(
        db,
        "income",
        sid,
        fy23,
        "2023-FY",
        D(2024, 6, 1),
        version=2,
        revenue=None,
        ingestion_run_id=run,
    )
    _put(
        db,
        "balance_sheet",
        sid,
        fy23,
        "2023-FY",
        D(2024, 2, 15),
        shares_outstanding=1000,
        ingestion_run_id=run,
    )
    _put(
        db,
        "income",
        sid,
        D(2024, 12, 31),
        "2024-FY",
        D(2025, 2, 14),
        revenue=120,
        ingestion_run_id=_run(db),
    )
    repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="split",
        ex_date=D(2024, 8, 1),
        split_numerator=3,
        split_denominator=1,
    )
    return {"sid": sid, "run": run}


def test_a_version_known_only_after_the_range_is_absent(filings):
    panel = ds_db.panel_statements(
        dsn=DSN,
        items=["revenue", "shares_outstanding"],
        start_date="2024-01-01",
        end_date="2024-12-31",
        security_ids=[filings["sid"]],
    )
    rows = panel.table.to_pylist()
    assert {r["fiscal_date"] for r in rows} == {D(2023, 12, 31)}
    revenue = sorted(
        (r for r in rows if r["item"] == "revenue"), key=lambda r: r["version_no"]
    )
    # The blanked restatement is a row with no value: an as-of join takes it after
    # 2024-06-01, and the first version's 100 does not stand.
    assert [(r["value"], r["known_from"], r["known_to"]) for r in revenue] == [
        (100.0, D(2024, 2, 15), D(2024, 6, 1)),
        (None, D(2024, 6, 1), None),
    ]
    (shares,) = [r for r in rows if r["item"] == "shares_outstanding"]
    assert shares["item_class"] == "share_count"
    # The split that restates the count, in new shares per old.
    assert panel.extras["splits"].to_pylist() == [
        {"security_id": filings["sid"], "ex_date": D(2024, 8, 1), "split_ratio": 3.0}
    ]
    (income,) = [
        s for s in panel.lineage["sources"] if s["relation"] == "core.income_statement"
    ]
    assert income["max_ingestion_run_id"] == filings["run"]  # not FY2024's later run
    _valid_lineage(panel.lineage)


def test_an_unknown_item_is_refused(filings):
    with pytest.raises(DataSourceError, match="unknown statement item"):
        ds_db.panel_statements(
            dsn=DSN, items=["revenu"], start_date="2024-01-01", end_date="2024-12-31"
        )


# ---------------------------------------------------------------------------
# panel_universe
# ---------------------------------------------------------------------------
def test_universe_marks_todays_attributes_and_the_share_class(db, filings):
    _bars(db, filings["sid"], [(D(2024, 3, 1), "10")])
    secondary = _security(db, "ZZFIB")
    db.execute(
        "UPDATE core.security SET cik = '0000900108' WHERE security_id = %s",
        (filings["sid"],),
    )
    db.execute(
        "UPDATE core.security SET cik = '900108' WHERE security_id = %s", (secondary,)
    )
    _bars(db, secondary, [(D(2024, 3, 1), "9")])
    table, lineage = ds_db.panel_universe(
        dsn=DSN, start_date="2024-03-01", end_date="2024-03-31"
    )
    rows = {r["security_id"]: r for r in table.to_pylist()}
    assert set(rows) == {filings["sid"], secondary}
    assert rows[filings["sid"]]["share_class_role"] == "own"
    assert rows[secondary]["share_class_role"] == "secondary"
    assert rows[secondary]["statements_security_id"] == filings["sid"]
    assert rows[filings["sid"]]["first_trade_date"] == D(2024, 3, 1)
    history = {
        "security_id",
        "first_trade_date",
        "last_trade_date",
        "delisted_date",
        "delist_reason",
        "delist_event_date",
        "acquirer_security_id",
        "survivorship_complete_from",
        "share_class_role",
        "statements_security_id",
        "minted_by",
    }
    # Every other column is today's state, and says so.
    assert all(c.endswith("_current") for c in set(table.column_names) - history)
    _valid_lineage(lineage)


# ---------------------------------------------------------------------------
# The command, and the API's size limit
# ---------------------------------------------------------------------------
def test_duk_panel_writes_parquet_and_its_lineage(actions, tmp_path):
    result = CliRunner().invoke(
        duk_main,
        [
            "panel",
            "prices",
            "-s",
            "2024-03-01",
            "-e",
            "2024-03-31",
            "-o",
            str(tmp_path),
        ],
        env={"FAFNIR_DSN": DSN},
    )
    assert result.exit_code == 0, result.output
    table = pq.read_table(tmp_path / "prices.parquet")
    assert table.num_rows == len(ACTIONS_BARS)
    lineage = json.loads((tmp_path / "prices.lineage.json").read_text())
    assert lineage["read"] == "panel_prices"
    _valid_lineage(lineage)


def test_an_oversize_request_over_the_api_is_refused_before_it_is_sent():
    address = ApiAddress("https://fafnir.example.invalid", "ffn_not_a_key")
    with pytest.raises(DataSourceError, match="database connection"):
        ds_db.panel_prices(dsn=address, start_date="2000-01-01", end_date="2024-12-31")
    # The host refuses it too: the served registry holds the guarded read.
    with pytest.raises(DataSourceError, match="database connection"):
        ds_db.SERVED_READS["panel_prices"](
            dsn=DSN, start_date="2000-01-01", end_date="2024-12-31"
        )
    assert panels.API_PANEL_ROWS > 0
