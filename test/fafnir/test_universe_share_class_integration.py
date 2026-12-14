"""mart.v_security_universe's share class by index probe (migration 0067, fafnir#428).

0053 found each security's share class from a CTE of every security holding
statements, built in full on every read. 0067 finds it per security: an EXISTS for
its own statements, and the other classes of its CIK through 0023's
ix_security_cik_normalised. The rows must not change, so the rules are tested
case by case and the whole view against 0053's definition, which the down
migration carries. And the way it could regress silently, a lookup no longer
reaching the index, is asked of the plan. Every row is synthetic.
"""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path
from test.duk.test_db_fundamentals import _put, _security

import pytest

pytestmark = pytest.mark.integration

DSN = os.environ.get("FAFNIR_TEST_DSN", "")

DOWN = (
    Path(__file__).parents[2]
    / "sql"
    / "migrations"
    / "0067_universe_share_class_probes.down.sql"
)

FY = date(2023, 12, 31)


def _holder(db, symbol, cik, currency="USD"):
    sid = _security(db, symbol, cik=cik)
    _put(db, "income", sid, FY, "2023-FY", date(2024, 2, 15), revenue=1)
    if currency != "USD":
        db.execute(
            "UPDATE core.income_statement SET reported_currency = %s "
            "WHERE security_id = %s",
            (currency, sid),
        )
    return sid


@pytest.fixture()
def classes(db):
    """Every shape the share class takes, by the CIK each security carries."""
    s = {}
    # One holder, one other class written another way: secondary.
    s["own"] = _holder(db, "ZSOWN", "0000900101", currency="EUR")
    s["secondary"] = _security(db, "ZSSEC", cik=" 900101 ")
    # Two holders of one CIK: a third class cannot say whose statements are its.
    s["own_a"] = _holder(db, "ZSOWA", "900102")
    s["own_b"] = _holder(db, "ZSOWB", "0900102")
    s["ambiguous"] = _security(db, "ZSAMB", cik="900102")
    # A class whose CIK no holder carries.
    s["alone"] = _security(db, "ZSALN", cik="900103")
    # No CIK, and CIKs that are blank or all zeros next to one holder whose CIK is
    # all zeros: they normalise alike, and an empty CIK names no issuer.
    s["no_cik"] = _security(db, "ZSNOC")
    s["zero_holder"] = _holder(db, "ZSZRH", "0000")
    s["zero"] = _security(db, "ZSZRO", cik="0")
    s["blank"] = _security(db, "ZSBLK", cik="  ")
    db.execute("ANALYZE core.security")
    db.execute("ANALYZE core.income_statement")
    return s


def _rows(db, view="mart.v_security_universe"):
    return {
        r["security_id"]: r
        for r in db.fetchall(
            f"SELECT security_id, share_class_role, statements_security_id, "
            f"reported_currency_current FROM {view}"
        )
    }


def test_each_class_takes_the_role_0053_gave_it(db, classes) -> None:
    rows = _rows(db)
    expected = {
        "own": ("own", classes["own"], "EUR"),
        "secondary": ("secondary", classes["own"], "EUR"),
        "own_a": ("own", classes["own_a"], "USD"),
        "own_b": ("own", classes["own_b"], "USD"),
        "ambiguous": ("none", None, None),
        "alone": ("none", None, None),
        "no_cik": ("none", None, None),
        "zero_holder": ("own", classes["zero_holder"], "USD"),
        "zero": ("none", None, None),
        "blank": ("none", None, None),
    }
    got = {
        name: (
            rows[sid]["share_class_role"],
            rows[sid]["statements_security_id"],
            rows[sid]["reported_currency_current"],
        )
        for name, sid in classes.items()
    }
    assert got == expected


def test_every_row_and_column_is_0053s(db, classes) -> None:
    text = DOWN.read_text()
    start = text.index("CREATE OR REPLACE VIEW mart.v_security_universe AS")
    body = text[start : text.index(") rc ON TRUE;", start) + len(") rc ON TRUE")]
    db.execute(
        body.replace(
            "CREATE OR REPLACE VIEW mart.v_security_universe AS",
            "CREATE TEMP VIEW universe_0053 AS",
        )
    )
    try:
        for a, b in (
            ("mart.v_security_universe", "universe_0053"),
            ("universe_0053", "mart.v_security_universe"),
        ):
            assert db.fetchall(f"SELECT * FROM {a} EXCEPT ALL SELECT * FROM {b}") == []
        assert db.fetchone("SELECT count(*) AS n FROM mart.v_security_universe")[
            "n"
        ] == len(classes)
    finally:
        db.execute("DROP VIEW universe_0053")


def _indexes_on_security(db, sql: str, params=()) -> tuple[list[str], list[str]]:
    """The index each scan of core.security in ``sql``'s plan reads ("Seq Scan"
    where one is still chosen, sequential scans priced out), and every CTE scanned."""
    db.execute("SET enable_seqscan = off")
    try:
        plan = db.fetchone("EXPLAIN (FORMAT JSON, COSTS OFF) " + sql, params)[
            "QUERY PLAN"
        ]
    finally:
        db.execute("RESET enable_seqscan")
    scans: list[str] = []
    ctes: list[str] = []

    def walk(node: dict) -> None:
        if node.get("Relation Name") == "security":
            scans.append(node.get("Index Name") or node["Node Type"])
        if node["Node Type"] == "CTE Scan":
            ctes.append(node.get("CTE Name"))
        for child in node.get("Plans", []):
            walk(child)

    walk((plan if isinstance(plan, list) else json.loads(plan))[0]["Plan"])
    return scans, ctes


def test_the_other_classes_are_found_through_the_cik_index(db, classes) -> None:
    scans, ctes = _indexes_on_security(
        db,
        "SELECT share_class_role FROM mart.v_security_universe WHERE security_id = %s",
        (classes["secondary"],),
    )
    assert "ix_security_cik_normalised" in scans
    assert "Seq Scan" not in scans
    assert ctes == []  # no table of every holder is built first


def test_the_columns_are_0053s(db) -> None:
    columns = db.fetchall(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'mart' AND table_name = 'v_security_universe' "
        "ORDER BY ordinal_position"
    )
    assert [c["column_name"] for c in columns] == [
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
        "symbol_current",
        "company_name_current",
        "exchange_code_current",
        "asset_type_current",
        "is_etf_current",
        "is_fund_current",
        "is_actively_trading_current",
        "country_current",
        "trading_currency_current",
        "reported_currency_current",
        "vendor_category_current",
        "vendor_exchange_current",
        "cik_current",
    ]
    types = {c["column_name"]: c["data_type"] for c in columns}
    assert types["share_class_role"] == "text"
    assert types["statements_security_id"] == "bigint"
