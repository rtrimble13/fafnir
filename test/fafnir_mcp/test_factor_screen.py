"""`factor_screen`: duk sc's read for an agent (doc/plans/duk-screen.md).

Unit tests replace ``cross_section`` (the envelope, the limit and its ceiling,
validation before any connection, errors as ToolError); the integration test runs
the tool against a warehouse and checks it returns what ``duk sc`` reads.
"""

from __future__ import annotations

import json
import os
from datetime import date, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from fafnir_mcp import tools as T
from fafnir_mcp.errors import ToolError
from fafnir_mcp.results import DEFAULT_MAX_ROWS

FUNNEL = [
    {
        "step": "universe",
        "kind": "universe",
        "remaining": 9,
        "removed": None,
        "removed_null": None,
    },
    {
        "step": "matched",
        "kind": "matched",
        "remaining": 9,
        "removed": None,
        "removed_null": None,
    },
    {
        "step": "returned",
        "kind": "returned",
        "remaining": 9,
        "removed": None,
        "removed_null": None,
    },
]


@pytest.fixture()
def seen(monkeypatch):
    import duk.datasource.db as ds_db

    calls = []

    def cross_section(**kw):
        calls.append(kw)
        n = min(kw["limit"], 9)
        frame = pd.DataFrame(
            {
                "security_id": list(range(1, n + 1)),
                "market_cap": [Decimal("1000.50")] * n,
                "roic": [0.1, float("nan"), *([0.2] * (n - 2))][:n],
                "as_of_date": [date(2015, 6, 30)] * n,
            }
        )
        return {
            "as_of_date": date(2015, 6, 30),
            "source": "mart.fundamental_panel",
            "lag_days": 0,
            "exact_date": False,
            "refreshed_as_of": date(2026, 10, 30),
            "funnel": FUNNEL,
            "matched": 9,
            "columns": list(frame.columns),
            "frame": frame,
        }

    monkeypatch.setattr(ds_db, "cross_section", cross_section)
    return calls


def test_the_default_limit_is_a_shortlist(seen):
    T.factor_screen(dsn="dbname=x")
    assert seen[0]["limit"] == T.SCREEN_DEFAULT_LIMIT + 1 == 51


def test_a_limit_is_clamped_and_truncation_is_flagged(seen):
    result = T.factor_screen(dsn="dbname=x", limit=10**9)
    assert seen[0]["limit"] == DEFAULT_MAX_ROWS + 1
    result = T.factor_screen(dsn="dbname=x", limit=5)
    assert result["truncated"] is True and result["row_count"] == 5
    assert result["matched"] == 9
    returned = [f for f in result["funnel"] if f["kind"] == "returned"]
    assert returned == [
        {
            "step": "returned (limit 5)",
            "kind": "returned",
            "remaining": 5,
            "removed": None,
            "removed_null": None,
        }
    ]
    with pytest.raises(ToolError, match="at least 1"):
        T.factor_screen(dsn="dbname=x", limit=0)


def test_the_envelope_carries_provenance_and_is_json(seen):
    result = T.factor_screen(dsn="dbname=x", as_of="2015-07-15")
    assert result["truncated"] is False and result["row_count"] == 9
    assert result["as_of_date"] == "2015-06-30"
    assert result["source"] == "mart.fundamental_panel"
    assert result["refreshed_as_of"] == "2026-10-30"
    assert result["lag_days"] == 0 and result["exact_date"] is False
    assert result["matched"] == 9 and result["funnel"] == FUNNEL
    assert "today's" in result["note"]
    # Money exact, NaN as null: strict JSON throughout.
    assert result["rows"][0]["market_cap"] == "1000.50"
    assert result["rows"][1]["roic"] is None
    json.dumps(result, allow_nan=False)


def test_arguments_pass_through_structured(seen):
    T.factor_screen(
        dsn="dbname=x",
        as_of="2015-06-30",
        sector=["Technology"],
        min_market_cap=2e9,
        exclude_estimated=True,
        exclude_dq=False,
        where=[{"column": "roic", "op": ">", "value": 0.12}],
        pct=["roic"],
        within="industry",
        sort=[{"column": "roic", "descending": True}],
    )
    kw = seen[0]
    assert kw["as_of"] == date(2015, 6, 30)
    # A month-end: the tool never asks for an exact-date or a lagged screen.
    assert "exact_date" not in kw and "lag_days" not in kw
    assert kw["universe"] == {
        "sector": ["Technology"],
        "min_mcap": 2e9,
        "exclude_estimated": True,
    }
    assert kw["where"] == [{"column": "roic", "op": ">", "value": 0.12}]
    assert kw["within"] == "industry"


def test_no_exact_date_or_lag_for_an_agent():
    # They compute the whole cross-section on read: a direct connection's only.
    import inspect

    from fafnir_mcp.server import build_server

    params = inspect.signature(T.factor_screen).parameters
    assert "exact_date" not in params and "lag_days" not in params
    with pytest.raises(TypeError):
        T.factor_screen(dsn="dbname=x", exact_date=True)
    import asyncio

    server = build_server(dsn="dbname=x", profile="read")
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    schema = tools["factor_screen"].input_schema["properties"]
    assert "exact_date" not in schema and "lag_days" not in schema
    assert "as_of" in schema and "where" in schema


def test_a_bad_request_is_refused_before_connecting(monkeypatch):
    import duk.datasource.db as ds_db

    monkeypatch.setattr(ds_db, "_connect", lambda dsn: pytest.fail("connected"))
    with pytest.raises(ToolError, match="Did you mean: roic"):
        T.factor_screen(
            dsn="dbname=x", where=[{"column": "rioc", "op": ">", "value": 1}]
        )
    with pytest.raises(ToolError, match="look-ahead"):
        T.factor_screen(
            dsn="dbname=x",
            as_of="2015-06-30",
            where=[{"column": "dq_open_flags", "op": "<", "value": 1}],
        )
    with pytest.raises(ToolError, match="as_of must be an ISO date"):
        T.factor_screen(dsn="dbname=x", as_of="June 2015")
    with pytest.raises(ToolError, match="where must be a list"):
        T.factor_screen(dsn="dbname=x", where={"column": "roic"})


# -- against a warehouse ------------------------------------------------------


@pytest.mark.integration
def test_the_tool_returns_what_duk_sc_reads(db):
    from test.duk.test_db_cross_section import _price, _security, _year

    from duk.datasource import db as ds_db
    from fafnir.db import maintenance

    dsn = os.environ["FAFNIR_TEST_DSN"]
    today = date.today()
    filed = today - timedelta(days=90)  # the year before it had ended, in January too
    for i, symbol in enumerate(("ZZMA", "ZZMB", "ZZMC")):
        sid = _security(db, symbol)
        _year(db, sid, filed.year - 1, filed, net_income=100 + i)
        _price(db, sid, today - timedelta(days=1), 10 + i)
    maintenance.refresh_marts(
        db, views=["mart.fundamental_panel", "mart.security_fundamentals_latest"]
    )
    result = T.factor_screen(dsn=dsn, sort=[{"column": "earnings_yield"}], limit=2)
    direct = ds_db.cross_section(dsn=dsn, sort=[{"column": "earnings_yield"}], limit=3)
    assert result["matched"] == direct["matched"] == 3
    assert result["truncated"] is True
    assert [r["symbol"] for r in result["rows"]] == list(direct["frame"]["symbol"][:2])
    assert result["source"] == "mart.security_fundamentals_latest"
    json.dumps(result, allow_nan=False)
