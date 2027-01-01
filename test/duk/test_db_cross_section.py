"""`duk sc`'s read against a warehouse (doc/plans/duk-screen.md; needs FAFNIR_TEST_DSN).

What only a database can answer: that a screen reads exactly the panel's rows as
known on the date -- the dead included, a late filer absent, nothing known after
the date -- that its three source paths agree where they should, that the funnel's
counts are the screen's, that ranks are taken over the universe before the factor
filters, that the order is deterministic, and that the ticker shown is the one the
security traded under then. Every row is synthetic.

The scenario, at June 2021's month-end (M) and September's (S), FY2020 filed
2021-02-15 unless said:

    sid  sector/industry          close  net income  earnings yield  note
    A    Technology/Software      20     120         0.06            FY2019 too
    B    Technology/Software      10     200         0.20
    C    Technology/Hardware      30     -60         -0.02
    F    Technology/Software      5      50          0.10            dies in July; ZZF
    D    Energy/Oil               40     80          0.02            an open DQ flag
    E    Energy/Oil               50     100         NULL            EUR statements
    U    (unclassified)           25     100         0.04
    G    Technology/Software      15     150         -               filed 2021-07-15

Shares are 100 throughout, so market cap is 100 x close.
"""

from __future__ import annotations

import hashlib
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from duk.datasource import db as ds_db
from duk.datasource.base import DataSourceError
from fafnir.db import maintenance
from fafnir.db import repository as repo
from fafnir.ingest import fundamentals_map as fm

pytestmark = pytest.mark.integration

DSN = os.environ.get("FAFNIR_TEST_DSN", "")
D = date
HASH = hashlib.sha256(b"synthetic").hexdigest()
T0 = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
M = D(2021, 6, 30)  # a Wednesday: June 2021's last weekday
S = D(2021, 9, 30)  # a Thursday: September's


def _security(db, symbol, *, primary=None):
    repo.ensure_exchange(db, "NASDAQ", "NASDAQ", "US")
    return repo.upsert_security(
        db,
        primary_symbol=primary or symbol,
        company_name=f"{symbol} Inc",
        exchange_code="NASDAQ",
        source="sharadar",
    )


def _ticker(db, sid, symbol, valid_from, valid_to=None):
    db.execute(
        "INSERT INTO core.symbol_xref (security_id, symbol, valid_from, valid_to) "
        "VALUES (%s, %s, %s, %s)",
        (sid, symbol, valid_from, valid_to),
    )


def _classify(db, sid, sector, industry):
    for table, column, name in (
        ("ref.sector", "sector_name", sector),
        ("ref.industry", "industry_name", industry),
    ):
        db.execute(
            f"INSERT INTO {table} ({column}) VALUES (%s) ON CONFLICT DO NOTHING",
            (name,),
        )
    db.execute(
        "UPDATE core.security SET"
        " sector_id = (SELECT sector_id FROM ref.sector WHERE sector_name = %s),"
        " industry_id = (SELECT industry_id FROM ref.industry WHERE industry_name = %s)"
        " WHERE security_id = %s",
        (sector, industry, sid),
    )


def _put(db, statement, sid, fiscal_date, label, known_from, currency, **items):
    year, period = label.split("-")
    row = {
        "security_id": sid,
        "vendor_key": "900200",
        "period_type": "annual",
        "fiscal_date": fiscal_date,
        "calendar_date": fiscal_date,
        "fiscal_year": int(year),
        "fiscal_period": period,
        "version_no": 1,
        "known_from": known_from,
        "knowledge_source": "filed",
        "filing_date": known_from,
        "loaded_at": T0,
        "reported_currency": currency,
        "content_hash": HASH,
        **items,
    }
    cols = list(row)
    db.execute(
        f"INSERT INTO {fm.TABLES[statement]} ({', '.join(cols)}) "
        f"VALUES ({', '.join(['%s'] * len(cols))})",
        [row[c] for c in cols],
    )


def _year(db, sid, year, filed, *, net_income=120, currency="USD"):
    """A fiscal year ending 31 December, all three statements, 100 shares."""
    end = D(year, 12, 31)
    items = {
        "income": {
            "revenue": 1000,
            "gross_profit": 400,
            "operating_income": 200,
            "ebit": 200,
            "income_tax_expense": 40,
            "interest_expense": 20,
            "net_income": net_income,
            "net_income_common": net_income,
            "weighted_average_shares": 100,
        },
        "balance_sheet": {
            "total_assets": 2000,
            "total_current_assets": 800,
            "total_current_liabilities": 400,
            "inventory": 100,
            "cash_and_equivalents": 300,
            "total_debt": 500,
            "debt_noncurrent": 400,
            "total_liabilities": 1000,
            "total_equity_parent": 1000,
            "retained_earnings": 600,
            "shares_outstanding": 100,
        },
        "cash_flow": {
            "net_cash_operating": 150,
            "capital_expenditure": -50,
            "depreciation_amortization": 30,
            "dividends_paid": -20,
            "net_equity_issuance": -10,
        },
    }
    for statement, values in items.items():
        _put(db, statement, sid, end, f"{year}-FY", filed, currency, **values)


def _price(db, sid, day, close):
    c = Decimal(str(close))
    repo.upsert_daily_prices(
        db,
        [
            {
                "security_id": sid,
                "trade_date": day,
                "open": c,
                "high": c,
                "low": c,
                "close": c,
                "volume": 1000,
            }
        ],
        source="sharadar",
    )


FILED = D(2021, 2, 15)


@pytest.fixture()
def universe(db):
    sid = {}
    plan = [
        # key, sector, industry, close, net income, currency
        ("A", "Technology", "Software", 20, 120, "USD"),
        ("B", "Technology", "Software", 10, 200, "USD"),
        ("C", "Technology", "Hardware", 30, -60, "USD"),
        ("F", "Technology", "Software", 5, 50, "USD"),
        ("D", "Energy", "Oil", 40, 80, "USD"),
        ("E", "Energy", "Oil", 50, 100, "EUR"),
        ("U", None, None, 25, 100, "USD"),
    ]
    for key, sector, industry, close, income, currency in plan:
        symbol = f"ZZ{key}"
        sid[key] = _security(db, symbol, primary="ZZFX" if key == "F" else None)
        if key == "F":
            # F traded as ZZF until it died; H has held the ticker since.
            _ticker(db, sid[key], "ZZF", D(2000, 1, 1), D(2021, 7, 31))
        else:
            _ticker(db, sid[key], symbol, D(2000, 1, 1))
        if sector:
            _classify(db, sid[key], sector, industry)
        _year(db, sid[key], 2020, FILED, net_income=income, currency=currency)
        _price(db, sid[key], M, close)
        if key != "F":
            _price(db, sid[key], S, close)
    _year(db, sid["A"], 2019, D(2020, 2, 15))
    repo.mark_delisted(db, security_id=sid["F"], delisted_date=D(2021, 7, 20))
    sid["H"] = _security(db, "ZZF")
    _ticker(db, sid["H"], "ZZF", D(2021, 8, 1))
    # G filed after M: absent at M, present at S.
    sid["G"] = _security(db, "ZZG")
    _ticker(db, sid["G"], "ZZG", D(2000, 1, 1))
    _classify(db, sid["G"], "Technology", "Software")
    _year(db, sid["G"], 2020, D(2021, 7, 15), net_income=150)
    _price(db, sid["G"], M, 15)
    _price(db, sid["G"], S, 15)
    db.execute(
        "INSERT INTO ops.data_quality_flag (security_id, check_name, severity) "
        "VALUES (%s, 'gap', 'warn')",
        (sid["D"],),
    )
    maintenance.refresh_marts(db, views=["mart.fundamental_panel"])
    return sid


def _ids(found):
    return list(found["frame"]["security_id"])


def _by_id(found):
    return {r["security_id"]: r for r in found["frame"].to_dict(orient="records")}


# -- the allowlist holds to the panel -----------------------------------------


def test_the_allowlist_covers_the_snapshot_exactly(db):
    import psycopg

    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM mart.fn_fundamental_snapshot('1990-01-01') LIMIT 0")
        catalog = [c.name for c in cur.description]
    # Both directions, in order: a new panel column is classified before it can
    # reach a screen, and a dropped one leaves the allowlist.
    assert catalog == list(ds_db.PANEL_COLUMNS)


# -- which rows ----------------------------------------------------------------


def test_a_month_end_reads_what_was_known_and_who_traded(universe):
    sid = universe
    at_m = ds_db.cross_section(dsn=DSN, as_of="2021-07-15")
    assert at_m["source"] == "mart.fundamental_panel"
    assert at_m["as_of_date"] == M
    # The month-end is factor_row's: one resolution rule.
    assert (
        ds_db.factor_row(dsn=DSN, security_id=sid["A"], as_of="2021-07-15")[
            "as_of_date"
        ]
        == M
    )
    rows = _by_id(at_m)
    # The dead issuer is in while it traded; the late filer is not yet.
    assert sid["F"] in rows and sid["G"] not in rows
    assert set(rows) == {sid[k] for k in "ABCFDEU"}
    at_s = ds_db.cross_section(dsn=DSN, as_of=S)
    assert sid["F"] not in _ids(at_s) and sid["G"] in _ids(at_s)
    for found in (at_m, at_s):
        frame = found["frame"]
        assert (frame["known_from"] <= frame["as_of_date"]).all()
        assert (frame["as_of_date"] == found["as_of_date"]).all()
    assert at_m["refreshed_as_of"] == at_s["refreshed_as_of"] >= S


def test_the_ticker_is_the_one_traded_under_on_the_date(universe):
    found = ds_db.cross_section(dsn=DSN, as_of=M, columns=["delisted_date"])
    f = _by_id(found)[universe["F"]]
    # ZZF is H's today; on M it was F's.
    assert (f["symbol"], f["primary_symbol"]) == ("ZZF", "ZZFX")
    assert f["company_name"] == "ZZF Inc"
    # Today's state, shown beside the point-in-time row.
    assert f["delisted_date"] == D(2021, 7, 20)


def test_the_exact_date_on_a_month_end_is_the_panel(universe):
    panel = ds_db.cross_section(dsn=DSN, as_of=M, columns=["all"])
    exact = ds_db.cross_section(dsn=DSN, as_of=M, exact_date=True, columns=["all"])
    assert exact["source"] == "mart.fn_fundamental_snapshot"
    assert (exact["as_of_date"], exact["refreshed_as_of"]) == (M, None)
    assert exact["frame"].equals(panel["frame"])
    # Any other date: computed for that date, whatever month-end precedes it.
    mid = ds_db.cross_section(dsn=DSN, as_of=D(2021, 7, 16), exact_date=True)
    assert mid["as_of_date"] == D(2021, 7, 16) and _ids(mid) == []


def test_a_lag_reads_statements_known_that_much_earlier(db, universe):
    found = ds_db.cross_section(
        dsn=DSN,
        as_of=M,
        lag_days=140,
        columns=["earnings_yield"],
        sort=[{"column": "security_id"}],
    )
    direct = db.fetchall(
        "SELECT security_id, known_from, earnings_yield FROM "
        "mart.fn_fundamental_panel(ARRAY[%s::date], 140) ORDER BY security_id",
        (M,),
    )
    assert found["source"] == "mart.fn_fundamental_panel"
    assert (found["as_of_date"], found["lag_days"]) == (M, 140)
    # 140 days before M is before FY2020 was filed: only A, on FY2019.
    assert _ids(found) == [r["security_id"] for r in direct] == [universe["A"]]
    row = found["frame"].iloc[0]
    assert row["fiscal_date"] == D(2019, 12, 31)
    assert row["known_from"] <= M - timedelta(days=140)
    assert row["earnings_yield"] == direct[0]["earnings_yield"]


def test_before_the_panels_first_month_end(universe):
    with pytest.raises(DataSourceError, match="before the panel's first month-end"):
        ds_db.cross_section(dsn=DSN, as_of="1998-01-02")


# -- the funnel ----------------------------------------------------------------


def test_the_funnel_counts_each_step_and_its_nulls(universe):
    found = ds_db.cross_section(
        dsn=DSN,
        as_of=M,
        universe={"sector": ["technology", "ENERGY"], "min_mcap": "1000"},
        where=[{"column": "earnings_yield", "op": ">", "value": "0.05"}],
    )
    steps = [
        (f["step"], f["remaining"], f["removed"], f["removed_null"])
        for f in found["funnel"]
    ]
    assert steps == [
        (f"universe (mart.fundamental_panel {M.isoformat()})", 7, None, None),
        ("sector in (Technology, Energy)", 6, 1, 1),  # U has no sector
        ("market_cap >= 1000", 5, 1, 0),  # F, at 500
        ("earnings_yield > 0.05", 2, 3, 1),  # E's is NULL: a currency mismatch
        ("matched", 2, None, None),
        ("returned", 2, None, None),
    ]
    assert found["matched"] == 2
    assert set(_ids(found)) == {universe["A"], universe["B"]}


def test_the_limit_cuts_after_matching(universe):
    found = ds_db.cross_section(dsn=DSN, as_of=M, limit=3)
    assert found["matched"] == 7 and len(found["frame"]) == 3
    assert found["funnel"][-1] == {
        "step": "returned (limit 3)",
        "kind": "returned",
        "remaining": 3,
        "removed": None,
        "removed_null": None,
    }


def test_an_empty_screen_still_answers_with_its_funnel(universe):
    found = ds_db.cross_section(
        dsn=DSN, as_of=M, where=[{"column": "earnings_yield", "op": ">", "value": 5}]
    )
    assert found["matched"] == 0 and found["frame"].empty
    assert list(found["frame"].columns) == found["columns"]
    assert found["funnel"][1]["removed"] == 7


def test_a_currency_mismatch_is_kept_and_counted(universe):
    e = _by_id(ds_db.cross_section(dsn=DSN, as_of=M, columns=["all"]))[universe["E"]]
    assert bool(e["currency_mismatch"]) is True
    assert e["earnings_yield"] != e["earnings_yield"]  # NaN: NULL in a float column
    assert e["enterprise_value"] is None
    assert e["market_cap"] == Decimal("5000")
    found = ds_db.cross_section(
        dsn=DSN, as_of=M, universe={"exclude_currency_mismatch": True}
    )
    assert found["funnel"][1]["step"] == "currency mismatch excluded"
    assert (found["funnel"][1]["remaining"], found["funnel"][1]["removed"]) == (6, 1)
    assert universe["E"] not in _ids(found)


def test_todays_dq_queue_screens_only_the_latest(db, universe):
    today = date.today()
    filed = today - timedelta(days=90)  # the year before it had ended, in January too
    for key in ("A", "D"):
        _year(db, universe[key], filed.year - 1, filed)
        _price(db, universe[key], today - timedelta(days=1), 10)
    maintenance.refresh_marts(db, views=["mart.security_fundamentals_latest"])
    found = ds_db.cross_section(dsn=DSN, universe={"exclude_dq": True})
    assert found["source"] == "mart.security_fundamentals_latest"
    assert found["as_of_date"] == found["refreshed_as_of"] == today
    assert _ids(found) == [universe["A"]]
    assert found["funnel"][1]["step"] == "open DQ flags excluded (today's queue)"
    latest = _by_id(ds_db.cross_section(dsn=DSN))
    assert latest[universe["D"]]["dq_open_flags"] == 1
    with pytest.raises(DataSourceError, match="look-ahead"):
        ds_db.cross_section(dsn=DSN, as_of=M, universe={"exclude_dq": True})


# -- ranks, sort ----------------------------------------------------------------


def test_ranks_are_within_the_group_over_the_universe_before_filters(universe):
    sid = universe
    found = ds_db.cross_section(dsn=DSN, as_of=M, pct=["earnings_yield"])
    pct = {k: _by_id(found)[sid[k]]["earnings_yield_pct"] for k in "ABCFDEU"}
    # Technology: C -0.02, A 0.06, F 0.10, B 0.20.
    assert (pct["C"], pct["A"], pct["F"], pct["B"]) == (0.0, 1 / 3, 2 / 3, 1.0)
    # Energy holds two securities, one NULL: no norm. U has no sector at all.
    for key in "DEU":
        assert pct[key] != pct[key]
    # A factor filter does not move a rank: A is still a third of Technology.
    kept = ds_db.cross_section(
        dsn=DSN,
        as_of=M,
        pct=["earnings_yield"],
        where=[
            {"column": "earnings_yield_pct", "op": ">=", "value": "0.3"},
            {"column": "market_cap", "op": ">", "value": "1500"},
        ],
    )
    assert _ids(kept) == [sid["A"]]
    assert kept["frame"]["earnings_yield_pct"].iloc[0] == 1 / 3
    # A universe filter does: Software alone is A, B, F.
    software = ds_db.cross_section(
        dsn=DSN,
        as_of=M,
        pct=["earnings_yield"],
        universe={"industry": ["software"]},
        within="universe",
    )
    ranks = {
        r["security_id"]: r["earnings_yield_pct"]
        for _, r in software["frame"].iterrows()
    }
    assert ranks == {sid["A"]: 0.0, sid["F"]: 0.5, sid["B"]: 1.0}


def test_the_order_is_deterministic_with_nulls_last(universe):
    sid = universe
    desc = ds_db.cross_section(
        dsn=DSN, as_of=M, sort=[{"column": "earnings_yield", "descending": True}]
    )
    asc = ds_db.cross_section(dsn=DSN, as_of=M, sort=[{"column": "earnings_yield"}])
    assert _ids(desc) == [sid[k] for k in "BFAUDCE"]
    assert _ids(asc) == [sid[k] for k in "CDUAFBE"]
    # A tie (every Software row shares an industry) breaks on security_id.
    tied = ds_db.cross_section(
        dsn=DSN,
        as_of=M,
        universe={"industry": ["Software"]},
        sort=[{"column": "industry_name"}],
    )
    assert _ids(tied) == sorted(sid[k] for k in "ABF")
    # The default: market cap, largest first.
    assert _ids(ds_db.cross_section(dsn=DSN, as_of=M)) == [sid[k] for k in "EDCUABF"]


# -- refusals that need the warehouse ------------------------------------------


def test_an_unknown_sector_is_refused_with_the_nearest(universe):
    with pytest.raises(DataSourceError, match="Did you mean: Technology"):
        ds_db.cross_section(dsn=DSN, universe={"sector": ["Tecnology"]})


def test_an_unrefreshed_source_says_how_to_fill_it(db, universe):
    db.execute(
        "REFRESH MATERIALIZED VIEW mart.security_fundamentals_latest WITH NO DATA"
    )
    try:
        with pytest.raises(DataSourceError, match="fafnir db refresh-marts"):
            ds_db.cross_section(dsn=DSN)
    finally:
        maintenance.refresh_marts(db, views=["mart.security_fundamentals_latest"])
