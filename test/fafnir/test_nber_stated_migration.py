"""Migration 0060 (NBER's turns before 1980, known from a stated date; the owner's
decision of 2026-12-07, ADR 0033 §6 amendment; #383).

What could silently go wrong:

* adding ``basis`` rewrites or updates the loaded turns, which the append-only
  trigger of 0058 exists to forbid, or leaves them anything but ``announced``;
* a default survives, so an insert that forgets the basis passes as an
  announcement;
* the down loses the fact that a turn's date is only stated, or does not put back
  0058's view and label function as they were (definition, comment, grants).

The reads that use ``basis`` are in test_indicator_reads.py and the leakage test;
the Treasury reads' bytes across 0060 in test_indicators_treasury_regression.py.
Every row is SYNTHETIC.
"""

from __future__ import annotations

import psycopg
import pytest

from fafnir.db import migrate as m

pytestmark = pytest.mark.integration

VIEW = "mart.v_nber_turn_announcement"
FUNCTION = "mart.fn_indicator_label_value(text, mart.indicator_value, date, boolean)"
TABLE = "core.nber_turn_announcement"


def _version(name: str) -> str:
    found = [mig.version for mig in m.discover_migrations() if mig.name == name]
    assert len(found) == 1, (name, found)
    return found[0]


def _since(version: str) -> list[str]:
    return [mig.version for mig in m.discover_migrations() if mig.version >= version]


def _catalogue(db) -> dict:
    """What 0060 changes and its down must restore exactly."""
    return {
        "view": db.fetchval("SELECT pg_get_viewdef(%s::regclass)", (VIEW,)),
        "view comment": db.fetchval(
            "SELECT obj_description(%s::regclass, 'pg_class')", (VIEW,)
        ),
        "view acl": db.fetchval(
            "SELECT relacl::text FROM pg_class WHERE oid = %s::regclass", (VIEW,)
        ),
        "view owner": db.fetchval(
            "SELECT relowner::regrole::text FROM pg_class WHERE oid = %s::regclass",
            (VIEW,),
        ),
        "function": db.fetchval(
            "SELECT pg_get_functiondef(%s::regprocedure)", (FUNCTION,)
        ),
        "function comment": db.fetchval(
            "SELECT obj_description(%s::regprocedure, 'pg_proc')", (FUNCTION,)
        ),
        "function acl": db.fetchval(
            "SELECT proacl::text FROM pg_proc WHERE oid = %s::regprocedure",
            (FUNCTION,),
        ),
        "columns": [
            (r["attname"], r["comment"])
            for r in db.fetchall(
                "SELECT attname, col_description(attrelid, attnum) AS comment "
                "FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 "
                "AND NOT attisdropped ORDER BY attnum",
                (TABLE,),
            )
        ],
        "constraints": sorted(
            r["conname"]
            for r in db.fetchall(
                "SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass",
                (TABLE,),
            )
        ),
    }


def _insert(db, month: str, kind: str, announced: str, basis: str | None) -> None:
    columns = "turn_month, turn_type, announced_on, source_ref, source_commit"
    values = [month, kind, announced, "https://www.nber.org/synthetic", "d" * 40]
    if basis is not None:
        columns += ", basis"
        values.append(basis)
    db.execute(
        f"INSERT INTO {TABLE} ({columns}) VALUES "
        f"({', '.join(['%s'] * len(values))})",
        values,
    )


def test_0060_runs_up_down_and_up_and_restores_0058_exactly(indicator_db):
    db = indicator_db
    stated = _version("nber_stated_turns")
    since = _since(stated)
    assert m.rollback(db.dsn, steps=len(since)) == since[::-1]
    before = _catalogue(db)
    assert "basis" not in [c for c, _ in before["columns"]]
    # Turns loaded before 0060, as 0058 loads them (no basis).
    _insert(db, "2030-02-01", "peak", "2030-09-10", None)
    _insert(db, "2031-06-01", "trough", "2032-01-05", None)

    # The append-only trigger would refuse any UPDATE: the migration applies, so
    # adding the column wrote no row.
    assert m.migrate(db.dsn, target=stated)[-1] == stated
    assert db.fetchall(f"SELECT DISTINCT basis FROM {TABLE}") == [
        {"basis": "announced"}
    ]
    assert (
        db.fetchval(
            "SELECT column_default FROM information_schema.columns WHERE "
            "table_schema = 'core' AND table_name = 'nber_turn_announcement' AND "
            "column_name = 'basis'"
        )
        is None
    )
    after = _catalogue(db)
    assert after["view acl"] == before["view acl"]
    assert after["function acl"] == before["function acl"]
    assert db.fetchall(f"SELECT turn_month::text, basis FROM {VIEW} ORDER BY 1") == [
        {"turn_month": "2030-02-01", "basis": "announced"},
        {"turn_month": "2031-06-01", "basis": "announced"},
    ]

    # Down with announced rows only: nothing is lost, and 0058's objects are back
    # exactly as they were. Only 0060 is applied of the migrations since it: the
    # migrate above stopped there.
    assert m.rollback(db.dsn, steps=1) == [stated]
    assert _catalogue(db) == before
    assert db.fetchval(f"SELECT count(*) FROM {TABLE}") == 2
    assert m.migrate(db.dsn) == _since(stated)
    assert _catalogue(db) == after


def test_every_insert_states_its_basis(indicator_db):
    db = indicator_db
    with pytest.raises(psycopg.errors.NotNullViolation, match="basis"):
        _insert(db, "2030-02-01", "peak", "2030-09-10", None)
    with pytest.raises(psycopg.errors.CheckViolation, match="ck_nber_turn_basis"):
        _insert(db, "2030-02-01", "peak", "2030-09-10", "remembered")
    _insert(db, "1975-03-01", "trough", "1980-06-03", "stated")
    _insert(db, "1980-01-01", "peak", "1980-06-03", "announced")
    assert db.fetchval(f"SELECT count(*) FROM {TABLE}") == 2


def test_the_down_refuses_while_a_stated_turn_is_loaded(indicator_db):
    db = indicator_db
    stated = _version("nber_stated_turns")
    _insert(db, "1975-03-01", "trough", "1980-06-03", "stated")
    try:
        with pytest.raises(Exception, match="0060 cannot be rolled back"):
            m.rollback(db.dsn, steps=len(_since(stated)))
        states = dict((v, s) for v, _, s in m.status(db.dsn))
        assert states[stated] == "applied"
        assert db.fetchval(f"SELECT basis FROM {TABLE}") == "stated"
    finally:
        # A later migration may have rolled back before 0060 refused.
        m.migrate(db.dsn)
