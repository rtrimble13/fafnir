"""`cross_section`'s request, checked before any connection (doc/plans/duk-screen.md).

What is under test is the guard in front of the SQL: every column against the
allowlist, every operator and value parsed, and nothing that reads the future. A bad
request must be refused without touching the database, so ``_connect`` is replaced
with one that fails the test if it is reached. The statement itself is
test_db_cross_section.py's.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from duk.datasource import db as ds_db
from duk.datasource.base import DataSourceError


@pytest.fixture(autouse=True)
def _no_database(monkeypatch):
    def refuse(dsn):
        raise AssertionError("a refused request must not open a connection")

    monkeypatch.setattr(ds_db, "_connect", refuse)


def _refused(match, **kwargs):
    with pytest.raises(DataSourceError, match=match):
        ds_db.cross_section(dsn="dbname=x", **kwargs)


def _spec(**kwargs):
    base = dict(
        as_of=None,
        exact_date=False,
        lag_days=0,
        universe=None,
        where=None,
        pct=None,
        within="sector",
        columns=None,
        sort=None,
        limit=None,
    )
    base.update(kwargs)
    return ds_db._screen_request(**base)


# -- the allowlist ------------------------------------------------------------


def test_every_column_is_classified_once():
    assert set(ds_db.PANEL_COLUMNS).isdisjoint(ds_db.JOINED_COLUMNS)
    kinds = {ds_db.IDENTITY, ds_db.FILTERABLE, ds_db.CONTEXT}
    assert set(ds_db.SCREEN_COLUMNS.values()) <= kinds
    assert set(ds_db.SCREEN_ALWAYS) <= set(ds_db.SCREEN_COLUMNS)
    # Today's state is never a panel column: the panel is point in time.
    assert ds_db.CONTEXT not in ds_db.PANEL_COLUMNS.values()


def test_an_unknown_column_is_refused_with_the_nearest():
    _refused(
        r"'rioc' is not a column a screen can use\. Did you mean: roic\?",
        where=[{"column": "rioc", "op": ">", "value": "0.1"}],
    )
    _refused(
        "--sort: 'fcf_yeld'.*Did you mean: fcf_yield", sort=[{"column": "fcf_yeld"}]
    )
    _refused("--columns: 'nope'", columns=["nope"])
    _refused("--pct: 'sector_name'", pct=["sector_name"])


def test_identity_and_flags_are_never_compared():
    _refused(
        "'sector_name' is identity, not a factor",
        where=[{"column": "sector_name", "op": ">", "value": "1"}],
    )
    _refused(
        "'is_actively_trading' is a flag",
        where=[{"column": "is_actively_trading", "op": ">", "value": "0"}],
    )


def test_column_names_are_never_sql():
    # The allowlist is the only source of an interpolated name.
    _refused(
        "is not a column",
        where=[{"column": "roic; DROP TABLE x", "op": ">", "value": "0"}],
    )
    _refused("is not a column", sort=[{"column": "roic DESC, (SELECT 1)"}])


# -- operators and values -----------------------------------------------------


@pytest.mark.parametrize("op", ["=", "==", "!=", "<>", "LIKE", ""])
def test_only_the_four_orderings(op):
    _refused(
        "operator .* is not one of >, >=, <, <=",
        where=[{"column": "roic", "op": op, "value": "1"}],
    )


@pytest.mark.parametrize("value", ["abc", "", None, "NaN", "Infinity", True])
def test_a_value_is_a_finite_number(value):
    _refused(
        "expected a (finite )?number",
        where=[{"column": "roic", "op": ">", "value": value}],
    )


def test_values_parse_as_decimals_and_dates():
    spec = _spec(
        where=[
            {"column": "market_cap", "op": ">=", "value": "1e9"},
            {"column": "roic", "op": ">", "value": 0.12},
            {"column": "accruals", "op": "<", "value": "-0.2"},
            {"column": "feed_frozen_on", "op": "<", "value": "2026-01-01"},
        ]
    )
    values = [f["value"] for f in spec["where"]]
    assert values == [
        Decimal("1e9"),
        Decimal("0.12"),
        Decimal("-0.2"),
        date(2026, 1, 1),
    ]
    _refused(
        "feed_frozen_on is a date",
        where=[{"column": "feed_frozen_on", "op": "<", "value": "soon"}],
    )


# -- the as-of, the lag, the exact date ---------------------------------------


def test_the_as_of_must_be_in_the_panel():
    _refused("before the factor panel", as_of="1997-12-31")
    _refused("expected YYYY-MM-DD", as_of="30/06/2015")


def test_a_lag_or_an_exact_date_needs_an_as_of():
    _refused("--lag needs --as-of", lag_days=30)
    _refused("--exact-date needs --as-of", exact_date=True)
    _refused("a negative lag reads ahead", as_of="2015-06-30", lag_days=-1)
    _refused("whole number", as_of="2015-06-30", lag_days=1.5)


def test_within_and_limit():
    _refused("within must be one of sector, industry, universe", within="country")
    _refused("limit must be", limit=0)
    _refused("limit must be", limit="10")


# -- the look-ahead guard -----------------------------------------------------


@pytest.mark.parametrize("column", ["dq_open_flags", "delisted_date", "feed_frozen_on"])
def test_todays_state_is_refused_historically(column):
    value = "1" if column == "dq_open_flags" else "2020-01-01"
    _refused(
        f"`{column}` is today's state; filtering a screen as of 2015-06-30 on it is "
        "look-ahead",
        as_of="2015-06-30",
        where=[{"column": column, "op": "<", "value": value}],
    )
    # A sort with a limit selects as surely as a filter does.
    _refused(
        f"`{column}` is today's state; sorting",
        as_of="2015-06-30",
        sort=[{"column": column}],
    )


def test_todays_dq_queue_is_refused_historically():
    _refused(
        "--exclude-dq reads today's DQ queue",
        as_of="2015-06-30",
        universe={"exclude_dq": True},
    )


def test_todays_state_is_allowed_on_the_latest_snapshot():
    spec = _spec(
        universe={"exclude_dq": True},
        where=[{"column": "dq_open_flags", "op": "<", "value": "1"}],
        sort=[{"column": "feed_frozen_on"}],
    )
    assert spec["universe"] == {"exclude_dq": True}


# -- ranks --------------------------------------------------------------------


def test_a_rank_is_filterable_only_when_computed():
    _refused(
        "'roic_pct' is a rank; add --pct roic",
        where=[{"column": "roic_pct", "op": ">=", "value": "0.8"}],
    )
    spec = _spec(
        pct=["roic", "ROIC"], where=[{"column": "roic_pct", "op": ">=", "value": "0.8"}]
    )
    assert spec["pct"] == ["roic"]
    assert spec["columns"][-1] == "roic_pct"
    _refused("'roic_pct' is not", sort=[{"column": "roic_pct"}])


# -- universe -----------------------------------------------------------------


def test_universe_keys_are_an_allowlist_too():
    _refused("unknown universe filter 'country'", universe={"country": "US"})
    spec = _spec(
        universe={
            "sector": "Technology",
            "exchange": " nyse ",
            "currency": "usd",
            "min_mcap": "2e9",
            "exclude_estimated": True,
            "exclude_currency_mismatch": False,
        }
    )
    assert spec["universe"] == {
        "sector": ["Technology"],
        "exchange": "NYSE",
        "currency": "USD",
        "min_mcap": Decimal("2e9"),
        "exclude_estimated": True,
    }


# -- output columns -----------------------------------------------------------


def test_the_columns_are_identity_then_asked_then_used():
    spec = _spec(
        columns=["roe", "market_cap"],
        where=[{"column": "fcf_yield", "op": ">", "value": "0"}],
        sort=[{"column": "ev_to_ebit", "descending": True}],
        pct=["roic"],
    )
    cols = spec["columns"]
    assert cols[: len(ds_db.SCREEN_ALWAYS)] == list(ds_db.SCREEN_ALWAYS)
    assert cols[len(ds_db.SCREEN_ALWAYS) :] == [
        "roe",
        "fcf_yield",
        "ev_to_ebit",
        "roic_pct",
    ]
    assert spec["order"] == [("ev_to_ebit", True)]


def test_all_is_every_factor_and_the_default_sort_is_cap():
    spec = _spec(columns=["all"])
    filterable = [c for c, k in ds_db.PANEL_COLUMNS.items() if k == ds_db.FILTERABLE]
    assert set(filterable) <= set(spec["columns"])
    assert spec["order"] == [("market_cap", True)]


# -- the statement ------------------------------------------------------------


def test_names_come_from_the_allowlist_and_values_are_parameters():
    spec = _spec(
        universe={"sector": ["Technology"], "min_mcap": "2e9"},
        where=[{"column": "roic", "op": ">", "value": "0.12"}],
        pct=["fcf_yield"],
        limit=25,
    )
    spec["universe"]["sector"] = ["Technology"]
    sql, params, steps = ds_db._screen_sql(spec, "SELECT 1")
    assert "0.12" not in sql and "Technology" not in sql and "2e9" not in sql.lower()
    assert params["w1"] == Decimal("0.12")
    assert params["u_min_mcap"] == Decimal("2e9")
    assert params["u_sector"] == ["technology"]
    assert params["limit"] == 25
    assert [s["label"] for s in steps] == [
        "sector in (Technology)",
        "market_cap >= 2000000000",
        "roic > 0.12",
    ]
    assert "percent_rank() OVER (PARTITION BY f._in, f.sector_name" in sql
    assert "NULLS LAST, r.security_id ASC" in sql
