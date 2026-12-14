"""``mart.v_panel_input_state`` answered from indexes (migration 0063, fu#32).

Every bulk read's lineage block reports a fact table's state from this view: its
highest ingestion run, its latest load and its row count. The ways it could go wrong
after 0063 rewrote it for speed: a row that is no longer the table's true state (a
maximum read from an index that misses NULLs or a later row, a count that misses
rows), a relation the read did not name scanned anyway, or a maximum that still
needs a scan of a statement table's heap, which carries every SF1 field.

Every row is synthetic.
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from test.duk.test_db_fundamentals import _put, _security

import pytest

from fafnir.db import repository as repo
from fafnir.ingest import fundamentals_map as fm

pytestmark = pytest.mark.integration

DSN = os.environ.get("FAFNIR_TEST_DSN", "")
D = date

#: The relations 0063 gave indexes, and the columns their maxima read.
INDEXED = {
    "core.income_statement": ("ingestion_run_id", "loaded_at"),
    "core.balance_sheet": ("ingestion_run_id", "loaded_at"),
    "core.cash_flow_statement": ("ingestion_run_id", "loaded_at"),
    "core.corporate_action": ("ingestion_run_id", "loaded_at"),
    "core.adjustment_factor": ("computed_at",),
}

#: Per relation the view reports: the columns of its run and its load (None where
#: the table records no run).
STATE_OF = {
    "core.corporate_action": ("ingestion_run_id", "loaded_at"),
    "core.adjustment_factor": (None, "computed_at"),
    "core.income_statement": ("ingestion_run_id", "loaded_at"),
    "core.balance_sheet": ("ingestion_run_id", "loaded_at"),
    "core.cash_flow_statement": ("ingestion_run_id", "loaded_at"),
    "core.security": (None, "updated_at"),
    "core.security_vendor_xref": (None, "created_at"),
    "core.vendor_security": ("ingestion_run_id", "loaded_at"),
    "core.vendor_security_event": ("ingestion_run_id", "loaded_at"),
}


def _run(db) -> int:
    return db.fetchone(
        "INSERT INTO ops.ingestion_run (endpoint, status) VALUES ('test', 'success') "
        "RETURNING ingestion_run_id"
    )["ingestion_run_id"]


def _state(db, relations=None) -> dict:
    rows = db.fetchall(
        "SELECT relation, max_ingestion_run_id, latest_loaded_at, row_count "
        "FROM mart.v_panel_input_state "
        "WHERE %(r)s::text[] IS NULL OR relation = ANY(%(r)s::text[])",
        {"r": relations},
    )
    return {
        r["relation"]: (
            r["max_ingestion_run_id"],
            r["latest_loaded_at"],
            r["row_count"],
        )
        for r in rows
    }


def _direct(db) -> dict:
    """Each table's state by a plain scan: what 0053's view computed."""
    out = {}
    for rel, (run, load) in STATE_OF.items():
        run_sql = f"max({run})" if run else "NULL::bigint"
        r = db.fetchone(
            f"SELECT {run_sql} AS run, max({load}) AS load, count(*) AS n FROM {rel}"
        )
        out[rel] = (r["run"], r["load"], r["n"])
    return out


@pytest.fixture()
def loaded(db):
    """Rows in the statement tables and corporate actions over three runs, with
    NULL runs (a manual load) after the highest one, and loads out of run order."""
    first, second, third = _run(db), _run(db), _run(db)
    sid = _security(db, "ZZSTATE")
    other = _security(db, "ZZSTATF")
    late = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    early = datetime(2025, 1, 1, 9, 0, tzinfo=timezone.utc)
    for statement, run, at, item in (
        ("income", third, early, {"revenue": 1}),
        ("balance_sheet", first, late, {"total_assets": 1}),
    ):
        _put(
            db,
            statement,
            sid,
            D(2023, 12, 31),
            "2023-FY",
            D(2024, 2, 1),
            loaded_at=at,
            **item,
        )
        db.execute(
            f"UPDATE {fm.TABLES[statement]} SET ingestion_run_id = %s WHERE security_id = %s",
            (run, sid),
        )
    # A row with no run, loaded last: the maximum run must skip it, the load must not.
    _put(
        db,
        "income",
        other,
        D(2023, 12, 31),
        "2023-FY",
        D(2024, 2, 1),
        revenue=2,
        loaded_at=datetime(2026, 12, 10, tzinfo=timezone.utc),
    )
    _put(
        db,
        "cash_flow",
        other,
        D(2023, 12, 31),
        "2023-FY",
        D(2024, 2, 1),
        loaded_at=early,
    )
    repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="split",
        ex_date=D(2024, 3, 4),
        split_numerator=2,
        split_denominator=1,
    )
    db.execute("UPDATE core.corporate_action SET ingestion_run_id = %s", (second,))
    repo.upsert_corporate_action(
        db,
        security_id=other,
        action_type="dividend",
        ex_date=D(2024, 5, 1),
        dividend_amount=0.25,
    )
    return {"runs": (first, second, third), "sid": sid}


def test_every_row_is_the_tables_state_as_a_scan_finds_it(db, loaded) -> None:
    got, want = _state(db), _direct(db)
    assert set(got) == set(STATE_OF)
    assert got == want
    first, second, third = loaded["runs"]
    assert got["core.income_statement"][0] == third  # past the row with no run
    assert got["core.income_statement"][1] == datetime(
        2026, 12, 10, tzinfo=timezone.utc
    )
    assert got["core.income_statement"][2] == 2
    assert got["core.balance_sheet"][0] == first
    assert got["core.corporate_action"][:1] == (second,)
    assert got["core.cash_flow_statement"][0] is None  # its only row has no run


def test_an_empty_table_reports_no_run_no_load_and_no_rows(db) -> None:
    state = _state(db)
    for rel in STATE_OF:
        assert state[rel] == (None, None, 0), rel


def test_a_read_reads_only_the_tables_it_names(db, loaded) -> None:
    plan = db.fetchone(
        "EXPLAIN (ANALYZE, FORMAT JSON, TIMING OFF) "
        "SELECT * FROM mart.v_panel_input_state "
        "WHERE relation = ANY('{core.corporate_action}'::text[])"
    )["QUERY PLAN"]
    scanned: set[str] = set()

    def walk(node: dict) -> None:
        if "Relation Name" in node and node.get("Actual Loops", 0) > 0:
            scanned.add(node["Relation Name"])
        for child in node.get("Plans", []):
            walk(child)

    walk((plan if isinstance(plan, list) else json.loads(plan))[0]["Plan"])
    assert scanned == {"corporate_action"}


def test_the_large_tables_are_never_scanned_whole_for_a_maximum(db, loaded) -> None:
    """With sequential scans priced out, nothing in the plan for the five large tables
    reads their heap: each maximum is an index probe, each count an index-only scan."""
    db.execute("SET enable_seqscan = off")
    try:
        plan = db.fetchone(
            "EXPLAIN (FORMAT JSON, COSTS OFF) SELECT * FROM mart.v_panel_input_state "
            "WHERE relation = ANY(%s::text[])",
            (list(INDEXED),),
        )["QUERY PLAN"]
    finally:
        db.execute("RESET enable_seqscan")
    seq: list[str] = []
    probes: list[tuple[str, str]] = []

    def walk(node: dict) -> None:
        if node.get("Node Type") == "Seq Scan":
            seq.append(node["Relation Name"])
        if (
            node.get("Node Type") in ("Index Only Scan", "Index Scan")
            and node.get("Scan Direction") == "Backward"
        ):
            probes.append((node["Relation Name"], node["Index Name"]))
        for child in node.get("Plans", []):
            walk(child)

    walk((plan if isinstance(plan, list) else json.loads(plan))[0]["Plan"])
    # (The plan lists every branch's subqueries; the small tables' run only when named.)
    assert [t for t in seq if f"core.{t}" in INDEXED] == []
    for rel, columns in INDEXED.items():
        table = rel.split(".")[1]
        used = {index for name, index in probes if name == table}
        assert len(used) == len(columns), (rel, used)


def test_the_bulk_reads_lineage_still_reports_it(db, loaded) -> None:
    from duk.datasource import db as ds_db

    with ds_db._connect(DSN) as conn, conn.cursor() as cur:
        sources = ds_db._input_state(
            cur, ["core.corporate_action", "core.income_statement"]
        )
    want = _direct(db)
    assert [s["relation"] for s in sources] == [
        "core.corporate_action",
        "core.income_statement",
    ]
    for s in sources:
        run, load, n = want[s["relation"]]
        assert s["max_ingestion_run_id"] == run
        assert s["latest_loaded_at"] == load.isoformat()
        assert s["rows"] == n
