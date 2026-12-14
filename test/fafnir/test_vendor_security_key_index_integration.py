"""``core.vendor_security`` found by (vendor, vendor_key) (migration 0064, fafnir#428).

The readers join the vendor master on (vendor, vendor_key) from
core.security_vendor_xref without naming the table. Through the primary key,
(vendor, vendor_table, vendor_key), that walked every one of the vendor's rows per
lookup. The way this could regress silently is a view or a query whose lookup no
longer reaches the index: the rows would be the same, only slow again. So the plans
are asked which index they use. Every row is synthetic.
"""

from __future__ import annotations

import json
import os

import pytest

from fafnir.db import repository as repo

pytestmark = pytest.mark.integration

DSN = os.environ.get("FAFNIR_TEST_DSN", "")

TABLES = ("stocks", "funds", "fundamentals", "insiders")


@pytest.fixture()
def linked(db):
    """Three hundred permatickers with a row in each of the four tables, as TICKERS
    has them, and one security linked to one of them."""
    repo.ensure_exchange(db, "NYSE", "NYSE", "US")
    for k in range(300):
        for table in TABLES:
            db.execute(
                "INSERT INTO core.vendor_security (vendor, vendor_table, vendor_key, "
                "ticker, name, category, exchange, is_delisted, cik) VALUES "
                "('sharadar', %s, %s, %s, 'X', 'Domestic Common Stock', 'NYSE', "
                "false, %s)",
                (table, f"9{k:05d}", f"ZK{k}", f"{700000 + k}"),
            )
    sid = repo.upsert_security(
        db,
        primary_symbol="ZK150",
        company_name="ZK150 Corp",
        asset_type="equity",
        exchange_code="NYSE",
    )
    db.execute(
        "INSERT INTO core.security_vendor_xref (security_id, vendor, vendor_key, "
        "valid_from, match_method, created_by) VALUES (%s, 'sharadar', '900150', "
        "'1990-01-01', 'manual', 'test')",
        (sid,),
    )
    db.execute("ANALYZE core.vendor_security")
    db.execute("ANALYZE core.security_vendor_xref")
    return sid


def _indexes_on_vendor_security(db, sql: str, params=()) -> list[str]:
    """The index each scan of core.vendor_security in ``sql``'s plan reads, with
    sequential scans priced out ("Seq Scan" where one is still chosen)."""
    db.execute("SET enable_seqscan = off")
    try:
        plan = db.fetchone("EXPLAIN (FORMAT JSON, COSTS OFF) " + sql, params)[
            "QUERY PLAN"
        ]
    finally:
        db.execute("RESET enable_seqscan")
    found: list[str] = []

    def walk(node: dict) -> None:
        if node.get("Relation Name") == "vendor_security":
            found.append(node.get("Index Name") or node["Node Type"])
        for child in node.get("Plans", []):
            walk(child)

    walk((plan if isinstance(plan, list) else json.loads(plan))[0]["Plan"])
    return found


def test_the_index_is_on_vendor_and_key_and_not_unique(db) -> None:
    row = db.fetchone(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = 'core' "
        "AND indexname = 'ix_vendor_security_key'"
    )
    assert row is not None
    assert row["indexdef"].endswith("USING btree (vendor, vendor_key)")
    assert "UNIQUE" not in row["indexdef"]  # one permaticker has a row per table


def test_the_universe_view_finds_the_category_by_key(db, linked) -> None:
    used = _indexes_on_vendor_security(
        db,
        "SELECT vendor_category_current FROM mart.v_security_universe "
        "WHERE security_id = %s",
        (linked,),
    )
    assert used and set(used) == {"ix_vendor_security_key"}


def test_the_cik_view_finds_the_vendors_cik_by_key(db, linked) -> None:
    used = _indexes_on_vendor_security(
        db, "SELECT cik FROM mart.v_security_cik WHERE security_id = %s", (linked,)
    )
    assert used and set(used) == {"ix_vendor_security_key"}


def test_the_rows_are_the_vendors_whatever_the_plan(db, linked) -> None:
    row = db.fetchone(
        "SELECT vendor_category_current, vendor_exchange_current "
        "FROM mart.v_security_universe WHERE security_id = %s",
        (linked,),
    )
    assert row == {
        "vendor_category_current": "Domestic Common Stock",
        "vendor_exchange_current": "NYSE",
    }
    assert db.fetchone(
        "SELECT cik FROM mart.v_security_cik WHERE security_id = %s", (linked,)
    ) == {"cik": "0000700150"}
