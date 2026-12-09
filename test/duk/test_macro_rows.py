"""`duk macro`'s exact output and the --for-series lag (fafnir ADR 0033 §6; EI-6).

No database: the rows here are built by hand, and the sessions are a SYNTHETIC
calendar with a holiday in it.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import click
import pyarrow as pa
import pytest

from duk.macro_cli import lagged_sessions
from duk.macro_rows import FloatInExactOutput, exact_rows, plain, wide_rows

D = dt.date.fromisoformat


def test_the_exact_twin_takes_the_floats_place_and_name():
    table = pa.Table.from_pylist(
        [
            {
                "code": "A",
                "obs_date": D("2024-01-01"),
                "value": 0.1,
                "value_exact": "0.1000000000000000055511",
                "level_exact": "3",
                "base_exact": "2.9",
                "vintage_ids": [1, 2],
            }
        ]
    )
    assert exact_rows(table) == [
        {
            "code": "A",
            "obs_date": "2024-01-01",
            "value": "0.1000000000000000055511",
            "level": "3",
            "base_value": "2.9",
            "vintage_ids": [1, 2],
        }
    ]


def test_a_float_never_reaches_exact_output():
    table = pa.Table.from_pylist([{"code": "A", "value": 1.5}])
    with pytest.raises(FloatInExactOutput):
        exact_rows(table)
    with pytest.raises(FloatInExactOutput):
        plain([Decimal("1"), 2.0])


def test_plain_keeps_text_and_writes_dates_iso():
    assert plain(Decimal("1.10")) == "1.10"
    assert plain(D("2024-03-15")) == "2024-03-15"
    assert plain(["a", None], csv_cell=True) == "a;"
    assert plain(None) is None and plain(True) is True and plain(3) == 3


def test_wide_rows_are_one_per_date_with_a_null_where_a_series_has_none():
    rows = [
        {"code": "B", "grid_date": "2024-01-31", "value": "2"},
        {"code": "A", "grid_date": "2024-01-31", "value": "1"},
        {"code": "A", "grid_date": "2024-02-29", "value": None},
    ]
    assert wide_rows(rows) == [
        {"date": "2024-01-31", "A": "1", "B": "2"},
        {"date": "2024-02-29", "A": None, "B": None},
    ]


# Thursday 2024-03-28, then Good Friday (closed), the weekend, Monday 2024-04-01.
SESSIONS = [D("2024-03-26"), D("2024-03-27"), D("2024-03-28"), D("2024-04-01")]


@pytest.mark.parametrize(
    "day, lag, session",
    [
        # A date that is a session counts from the session before it.
        ("2024-04-01", 1, "2024-03-28"),
        ("2024-03-28", 1, "2024-03-27"),
        # A holiday or a weekend: the last session before it.
        ("2024-03-29", 1, "2024-03-28"),
        ("2024-03-31", 1, "2024-03-28"),
        ("2024-04-01", 2, "2024-03-27"),
        ("2024-04-02", 1, "2024-04-01"),
    ],
)
def test_the_lag_is_counted_in_sessions_strictly_before_the_date(day, lag, session):
    assert lagged_sessions([D(day)], SESSIONS, lag) == [D(session)]


def test_a_calendar_that_does_not_reach_back_is_refused():
    with pytest.raises(click.UsageError, match="no session 1 before 2024-03-26"):
        lagged_sessions([D("2024-03-26")], SESSIONS, 1)
