"""``panel_bars``: the bulk read of adjusted open, high, low and close (ADR 0041,
migration 0056) against a real warehouse.

Each test is a way this read could hand a range-based volatility estimator a
plausible wrong number: an open, high or low left unadjusted across a split or a
dividend while the close is adjusted (a false overnight jump); a previous bar that
is not the one ``panel_prices`` uses, so the two reads disagree on a return; a NAV
bar with no range passed off as an ordinary bar (zero volatility); a ratio that a
later action moves; a lineage block naming a load the rows did not come from; an
over-size request answered with part of a table.

Every row is synthetic. Dates are in 2023 and 2024, inside the seeded NYSE
calendar.
"""

from __future__ import annotations

import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from test.duk.test_db_fundamentals import _security

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from duk.cli import main as duk_main
from duk.datasource import db as ds_db
from duk.datasource import panels
from duk.datasource.base import ApiAddress, DataSourceError
from fafnir.db import repository as repo
from fafnir.ingest import adjustments

pytestmark = pytest.mark.integration

DSN = os.environ.get("FAFNIR_TEST_DSN", "")
D = date
SCHEMA = Path(__file__).parents[2] / "doc" / "schemas" / "factor-manifest.schema.json"


def _run(db) -> int:
    return db.fetchone(
        "INSERT INTO ops.ingestion_run (endpoint, status) VALUES ('test', 'success') "
        "RETURNING ingestion_run_id"
    )["ingestion_run_id"]


def _ohlc(db, sid, bars, run=None):
    """Bars as (day, open, high, low, close); a bare (day, close) is a NAV bar."""
    rows = []
    for bar in bars:
        day, *prices = bar
        o, h, lo, c = prices if len(prices) == 4 else prices * 4
        rows.append(
            {
                "security_id": sid,
                "trade_date": day,
                "open": Decimal(o),
                "high": Decimal(h),
                "low": Decimal(lo),
                "close": Decimal(c),
                "volume": 1000,
            }
        )
    repo.upsert_daily_prices(db, rows, ingestion_run_id=run, source="sharadar")


def _bars(sid=None, **kwargs) -> dict:
    """panel_bars' rows keyed by (security_id, trade_date)."""
    if sid is not None:
        kwargs["security_ids"] = [sid]
    table, _ = ds_db.panel_bars(dsn=DSN, **kwargs)
    return {(r["security_id"], r["trade_date"]): r for r in table.to_pylist()}


def _by_day(rows: dict) -> dict:
    return {day: r for (_, day), r in rows.items()}


def _valid_lineage(lineage):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA.read_text())
    block = {**schema["$defs"]["lineage_block"], "$defs": schema["$defs"]}
    jsonschema.Draft202012Validator(block).validate(lineage)


# ---------------------------------------------------------------------------
# Adjusted open, high, low and close, by hand
# ---------------------------------------------------------------------------
# A 2-for-1 split on 2024-03-04 and a 1.00 dividend on 2024-03-05, valued on the
# prior raw close of 52: factor 51/52 before 03-05, and a further 1/2 before 03-04.
SPLIT_DIVIDEND_BARS = [
    (D(2024, 3, 1), "98", "101", "97", "100"),
    (D(2024, 3, 4), "50.5", "52.5", "49.5", "52"),
    (D(2024, 3, 5), "51", "52", "50.75", "51.48"),
    (D(2024, 3, 6), "51.5", "51.6", "51.2", "51.5"),
]
FACTOR = {
    D(2024, 3, 1): 0.5 * 51 / 52,
    D(2024, 3, 4): 51 / 52,
    D(2024, 3, 5): 1.0,
    D(2024, 3, 6): 1.0,
}


@pytest.fixture()
def actions(db):
    sid = _security(db, "ZZBAR")
    _ohlc(db, sid, SPLIT_DIVIDEND_BARS)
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
    adjustments.compute_for_security(db, sid)
    return sid


def test_open_high_low_and_close_carry_a_split_and_a_dividend(actions):
    got = _by_day(_bars(actions, start_date="2024-03-01", end_date="2024-03-31"))
    assert sorted(got) == [b[0] for b in SPLIT_DIVIDEND_BARS]
    for day, o, h, lo, c in SPLIT_DIVIDEND_BARS:
        row, f = got[day], FACTOR[day]
        assert row["price_factor"] == pytest.approx(f, rel=1e-12)
        assert row["open_adj"] == pytest.approx(float(o) * f, rel=1e-12)
        assert row["high_adj"] == pytest.approx(float(h) * f, rel=1e-12)
        assert row["low_adj"] == pytest.approx(float(lo) * f, rel=1e-12)
        assert row["close_adj"] == pytest.approx(float(c) * f, rel=1e-12)
        assert row["close_raw"] == float(c)
        assert row["volume"] == 1000  # raw shares, not adjusted
        assert row["ohlc_degenerate"] is False
    # The previous bar's adjusted close under today's factors: Yang-Zhang's
    # overnight term. Across the split: 50.5 against 100 / 2, both x 51/52.
    split = got[D(2024, 3, 4)]
    assert split["prev_trade_date"] == D(2024, 3, 1)
    assert split["prev_close_adj"] == pytest.approx(100 * 0.5 * 51 / 52, rel=1e-12)
    assert split["open_adj"] / split["prev_close_adj"] == pytest.approx(
        50.5 / 50, rel=1e-12
    )
    # Across the dividend: 51 against 52 less the 1.00 paid.
    ex = got[D(2024, 3, 5)]
    assert ex["prev_close_adj"] == pytest.approx(52 * 51 / 52, rel=1e-12)
    assert ex["open_adj"] / ex["prev_close_adj"] == pytest.approx(51 / 51, rel=1e-12)
    first = got[D(2024, 3, 1)]
    assert first["prev_trade_date"] is None
    assert first["prev_close_adj"] is None
    assert first["sessions_spanned"] is None


def test_a_later_action_moves_the_levels_and_none_of_the_ratios(db, actions):
    before = _by_day(_bars(actions, start_date="2024-03-01", end_date="2024-03-06"))
    _ohlc(db, actions, [(D(2024, 6, 3), "10", "11", "9", "10")])
    repo.upsert_corporate_action(
        db,
        security_id=actions,
        action_type="split",
        ex_date=D(2024, 6, 3),
        split_numerator=4,
        split_denominator=1,
    )
    adjustments.compute_for_security(db, actions)
    after = _by_day(_bars(actions, start_date="2024-03-01", end_date="2024-03-06"))
    for day, row in before.items():
        new = after[day]
        # Levels restate (ADR 0041, the adjustment caveat) ...
        for column in ("open_adj", "high_adj", "low_adj", "close_adj"):
            assert new[column] == pytest.approx(row[column] / 4, rel=1e-12)
        # ... and every ratio a range estimator uses does not.
        assert new["high_adj"] / new["low_adj"] == pytest.approx(
            row["high_adj"] / row["low_adj"], rel=1e-12
        )
        assert new["close_adj"] / new["open_adj"] == pytest.approx(
            row["close_adj"] / row["open_adj"], rel=1e-12
        )
        if row["prev_close_adj"] is not None:
            assert new["open_adj"] / new["prev_close_adj"] == pytest.approx(
                row["open_adj"] / row["prev_close_adj"], rel=1e-12
            )


# ---------------------------------------------------------------------------
# A bar with no range
# ---------------------------------------------------------------------------
def test_a_nav_bar_is_flagged_and_keeps_its_flag_under_a_factor(db, actions):
    fund = _security(db, "ZZNAV")
    # A fund's NAV: open = high = low = close, and a dividend whose factor (1 - 0.37
    # / 25.13) has no short decimal: the flag must survive the multiplication.
    _ohlc(db, fund, [(D(2024, 3, 1), "25.13"), (D(2024, 3, 4), "24.80")])
    repo.upsert_corporate_action(
        db,
        security_id=fund,
        action_type="dividend",
        ex_date=D(2024, 3, 4),
        dividend_amount=Decimal("0.37"),
    )
    adjustments.compute_for_security(db, fund)
    # One trade at the open and one at the close: a range, so not degenerate.
    lopsided = _security(db, "ZZONE")
    _ohlc(db, lopsided, [(D(2024, 3, 1), "10", "10.01", "10", "10.01")])
    got = _bars(start_date="2024-03-01", end_date="2024-03-31")
    nav = {day: r for (sid, day), r in got.items() if sid == fund}
    assert [r["ohlc_degenerate"] for r in nav.values()] == [True, True]
    assert nav[D(2024, 3, 1)]["price_factor"] < 1
    # The flag decides nothing: the bar is returned whole, never as a zero range in
    # place of the caller's refusal.
    assert nav[D(2024, 3, 1)]["close_adj"] == pytest.approx(
        25.13 * (1 - 0.37 / 25.13), rel=1e-12
    )
    assert got[(lopsided, D(2024, 3, 1))]["ohlc_degenerate"] is False
    assert not any(
        r["ohlc_degenerate"] for (sid, _), r in got.items() if sid == actions
    )


# ---------------------------------------------------------------------------
# The same previous bar as panel_prices
# ---------------------------------------------------------------------------
@pytest.fixture()
def history(db, actions):
    """Securities whose previous bars test each branch of the rule: a gap inside
    the range, a bar before the range, one more than 400 days before it, a first
    bar, a history across a year end, and a NAV series."""
    gap = _security(db, "ZZGAP")
    _ohlc(
        db,
        gap,
        [
            (D(2024, 3, 7), "42", "43", "41", "42"),
            (D(2024, 3, 12), "43", "44", "42", "43"),  # three sessions on
            (D(2024, 7, 1), "40", "41", "39", "40"),  # months on
        ],
    )
    early = _security(db, "ZZOLD")
    _ohlc(
        db,
        early,
        [
            (D(2023, 1, 3), "9", "9.5", "8.5", "9"),  # over 400 days before 2024-03
            (D(2023, 11, 30), "10", "10.5", "9.5", "10"),
            (D(2023, 12, 29), "11", "11.5", "10.5", "11"),
            (D(2024, 1, 2), "12", "12.5", "11.5", "12"),
            (D(2024, 3, 1), "13", "13.5", "12.5", "13"),
        ],
    )
    stale = _security(db, "ZZSTL")
    _ohlc(
        db,
        stale,
        [
            (D(2023, 1, 3), "5", "5.5", "4.5", "5"),
            (D(2024, 3, 5), "6", "6.5", "5.5", "6"),  # 427 days after
        ],
    )
    fund = _security(db, "ZZFND")
    _ohlc(db, fund, [(D(2023, 12, 29), "20"), (D(2024, 1, 2), "20.1")])
    return [actions, gap, early, stale, fund]


@pytest.mark.parametrize(
    "start, end",
    [
        ("2024-03-01", "2024-03-31"),  # the actions, the gap, a bar before
        ("2024-03-05", "2024-03-12"),  # starts mid-history
        ("2024-03-02", "2024-12-31"),  # the previous bar over 400 days back
        ("2023-01-01", "2024-12-31"),  # across a year end: read a year a call
        ("2023-12-29", "2024-01-02"),  # a year end inside a short range
    ],
)
def test_close_adj_prev_trade_date_and_sessions_equal_panel_prices(history, start, end):
    prices, _ = ds_db.panel_prices(dsn=DSN, start_date=start, end_date=end)
    bars, _ = ds_db.panel_bars(dsn=DSN, start_date=start, end_date=end)
    want = {(r["security_id"], r["trade_date"]): r for r in prices.to_pylist()}
    got = {(r["security_id"], r["trade_date"]): r for r in bars.to_pylist()}
    assert got, "the seed must leave the range something to compare"
    assert set(got) == set(want)
    for key, row in got.items():
        other = want[key]
        for column in (
            "close_adj",
            "close_raw",
            "price_factor",
            "volume",
            "prev_trade_date",
            "sessions_spanned",
        ):
            assert row[column] == other[column], (key, column)
        # prev_close_adj is the base of panel_prices' total return.
        if other["total_return"] is None:
            assert row["prev_close_adj"] is None
        else:
            assert row["close_adj"] / row["prev_close_adj"] - 1 == pytest.approx(
                other["total_return"], abs=1e-12
            )
    # The table's rows come in the order panel_prices' do.
    assert [k for k in got] == [k for k in want]


@pytest.mark.parametrize(
    "start, end",
    [
        ("2024-03-01", "2024-03-31"),  # the actions, the gap, a bar before
        ("2024-03-02", "2024-12-31"),  # the previous bar over 400 days back
        ("2023-01-01", "2024-12-31"),  # across a year end: read a year a call
    ],
)
def test_panel_prices_without_the_market_cap_is_the_same_read(history, start, end):
    """``market_cap=False`` runs fn_bars_panel in place of fn_total_return_panel: a
    return that differed in the last bit would move every estimate built on it, so the
    columns are compared exactly, order and NULLs included."""
    whole, _ = ds_db.panel_prices(dsn=DSN, start_date=start, end_date=end)
    table, lineage = ds_db.panel_prices(
        dsn=DSN, start_date=start, end_date=end, market_cap=False
    )
    assert table.num_rows > 0
    assert table.column_names == [
        "security_id",
        "trade_date",
        "close_raw",
        "close_adj",
        "price_factor",
        "volume",
        "total_return",
        "prev_trade_date",
        "sessions_spanned",
    ]
    assert table.equals(whole.select(table.column_names))
    assert whole["total_return"].null_count > 0  # first bars are among those compared
    # The block says which read this was, and names no table it did not read.
    assert lineage["read"] == "panel_prices"
    assert lineage["args"]["market_cap"] is False
    assert [s["relation"] for s in lineage["sources"]] == [
        "core.daily_price",
        "core.adjustment_factor",
        "core.corporate_action",
    ]
    assert not any(
        "market_cap" in r or "total_return" in r for r in lineage["relations"]
    )
    _valid_lineage(lineage)


def test_the_branches_of_the_previous_bar_rule(history):
    actions, gap, early, stale, fund = history
    got = _bars(start_date="2024-01-02", end_date="2024-12-31")
    assert got[(gap, D(2024, 3, 12))]["prev_trade_date"] == D(2024, 3, 7)
    assert got[(gap, D(2024, 3, 12))]["sessions_spanned"] == 3
    # The range's first bar reads the bar before the range, across the year end.
    assert got[(early, D(2024, 1, 2))]["prev_trade_date"] == D(2023, 12, 29)
    assert got[(early, D(2024, 1, 2))]["prev_close_adj"] == 11.0
    assert got[(early, D(2024, 1, 2))]["sessions_spanned"] == 1
    # The 400 days are counted back from the read's first day, not from the bar:
    # 2023-01-03 is within 400 days of 2024-01-02, though 427 before 2024-03-05.
    # panel_prices' rule, kept so the two reads agree on every previous bar.
    assert got[(stale, D(2024, 3, 5))]["prev_trade_date"] == D(2023, 1, 3)
    # From a first day more than 400 days after it, nothing is reached for.
    later = _bars(stale, start_date="2024-03-01", end_date="2024-12-31")
    (row,) = later.values()
    assert row["prev_trade_date"] is None
    assert row["prev_close_adj"] is None
    assert row["sessions_spanned"] is None


# ---------------------------------------------------------------------------
# Lineage, the command and the API's size limit
# ---------------------------------------------------------------------------
def test_the_lineage_names_the_relations_and_the_highest_run_returned(db):
    sid = _security(db, "ZZRUN")
    early, late, outside = _run(db), _run(db), _run(db)
    _ohlc(db, sid, [(D(2024, 5, 1), "10", "11", "9", "10")], run=early)
    _ohlc(db, sid, [(D(2024, 5, 2), "11", "12", "10", "11")], run=late)
    _ohlc(db, sid, [(D(2024, 7, 1), "12", "13", "11", "12")], run=outside)
    table, lineage = ds_db.panel_bars(
        dsn=DSN, start_date="2024-05-01", end_date="2024-05-31", security_ids=[sid]
    )
    assert table.num_rows == 2
    assert lineage["read"] == "panel_bars"
    assert lineage["relations"] == [
        "mart.fn_bars_panel",
        "mart.v_daily_price_lineage",
        "mart.v_daily_price_adjusted",
        "ref.trading_calendar",
        "mart.v_panel_input_state",
    ]
    (bars,) = [s for s in lineage["sources"] if s["relation"] == "core.daily_price"]
    assert bars["max_ingestion_run_id"] == late  # not the run outside the range
    assert bars["rows"] == 2
    assert {s["relation"] for s in lineage["sources"]} == {
        "core.daily_price",
        "core.adjustment_factor",
        "core.corporate_action",
    }
    assert lineage["args"] == {
        "start_date": "2024-05-01",
        "end_date": "2024-05-31",
        "security_ids": [sid],
    }
    # The lineage columns are the block's, not the table's.
    assert table.column_names == [name for name, _ in panels._bar_columns()]
    _valid_lineage(lineage)


def test_the_table_is_float64_and_its_columns_are_the_adrs(actions):
    table, _ = ds_db.panel_bars(
        dsn=DSN, start_date="2024-03-01", end_date="2024-03-31", security_ids=[actions]
    )
    assert table.column_names == [
        "security_id",
        "trade_date",
        "open_adj",
        "high_adj",
        "low_adj",
        "close_adj",
        "close_raw",
        "price_factor",
        "volume",
        "prev_trade_date",
        "prev_close_adj",
        "sessions_spanned",
        "ohlc_degenerate",
    ]
    prices = ("open_adj", "high_adj", "low_adj", "close_adj", "close_raw")
    for name in (*prices, "price_factor", "prev_close_adj"):
        assert str(table.schema.field(name).type) == "double", name
    assert str(table.schema.field("ohlc_degenerate").type) == "bool"


def test_duk_panel_bars_writes_parquet_and_its_lineage(actions, tmp_path):
    result = CliRunner().invoke(
        duk_main,
        ["panel", "bars", "-s", "2024-03-01", "-e", "2024-03-31", "-o", str(tmp_path)],
        env={"FAFNIR_DSN": DSN},
    )
    assert result.exit_code == 0, result.output
    table = pq.read_table(tmp_path / "bars.parquet")
    assert table.num_rows == len(SPLIT_DIVIDEND_BARS)
    assert "ohlc_degenerate" in table.column_names
    lineage = json.loads((tmp_path / "bars.lineage.json").read_text())
    assert lineage["read"] == "panel_bars"
    _valid_lineage(lineage)


def test_an_oversize_request_over_the_api_is_refused_before_it_is_sent():
    address = ApiAddress("https://fafnir.example.invalid", "ffn_not_a_key")
    # Every security for a year: about 6,000 x 252 rows, over the API's 250,000.
    with pytest.raises(DataSourceError, match="panel_bars.*database connection"):
        ds_db.panel_bars(dsn=address, start_date="2024-01-01", end_date="2024-12-31")
    # The host refuses it too: the served registry holds the guarded read.
    with pytest.raises(DataSourceError, match="panel_bars.*database connection"):
        ds_db.SERVED_READS["panel_bars"](
            dsn=DSN, start_date="2024-01-01", end_date="2024-12-31"
        )
    # A small request passes the guard (it fails here only on the address).
    panels._guard_bars(
        {"start_date": "2024-01-01", "end_date": "2024-12-31", "security_ids": [1]}
    )
