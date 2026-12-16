"""Migration 0058 (the indicator reads and the NBER announcement audit; EI-4).

Up, down and up again: the down removes the reads and the audit table and leaves
0057's tables, the Treasury reads and every row; it refuses while the audit holds a
row, since that is history. The Treasury reads' bytes are compared across it in
test_indicators_treasury_regression.py.
"""

from __future__ import annotations

import pytest

from fafnir.db import migrate as m

pytestmark = pytest.mark.integration

FUNCTIONS = (
    "mart.fn_indicator_as_of",
    "mart.fn_indicator_vintages",
    "mart.fn_indicator_transform",
    "mart.fn_indicator_panel_members",
)
VIEWS = (
    "mart.v_indicator_series",
    "mart.v_indicator_vintage",
    "mart.v_indicator_classification",
    "mart.v_indicator_lifecycle",
    "mart.v_indicator_landing",
    "mart.v_indicator_state",
    "mart.v_indicator_latest",
    "mart.v_nber_turn_announcement",
)
KEPT = (
    "core.indicator_series",
    "core.indicator_vintage",
    "core.nber_turn_announcement",
    "core.economic_observation",
    "mart.v_treasury_rate",
    "mart.v_treasury_rate_vintage",
)


def _reads(db) -> dict:
    return {
        **{
            f: db.fetchval(
                "SELECT count(*) FROM pg_proc p JOIN pg_namespace n "
                "ON n.oid = p.pronamespace WHERE n.nspname || '.' || p.proname = %s",
                (f,),
            )
            for f in FUNCTIONS
        },
        **{
            v: db.fetchval("SELECT to_regclass(%s) IS NOT NULL", (v,))
            for v in (*VIEWS, "core.nber_turn_event")
        },
    }


def _rollback_to_before_0058(dsn) -> list[str]:
    since = [mig.version for mig in m.discover_migrations() if mig.version >= "0058"]
    assert m.rollback(dsn, steps=len(since)) == since[::-1]
    return since


def test_0058_runs_up_down_and_up(indicator_db):
    db = indicator_db
    db.execute(
        "INSERT INTO core.nber_turn_announcement (turn_month, turn_type, "
        "announced_on, basis, source_ref, source_commit) VALUES ('2030-02-01', "
        "'peak', '2030-09-10', 'announced', 'https://www.nber.org/synthetic', %s)",
        ("c" * 40,),
    )
    assert set(_reads(db).values()) == {1, True}
    since = _rollback_to_before_0058(db.dsn)
    assert set(_reads(db).values()) == {0, False}
    for relation in KEPT:
        assert db.fetchval("SELECT to_regclass(%s)", (relation,)), relation
    # The append-only trigger left with 0058; 0057's table and its row stayed.
    assert db.fetchval("SELECT count(*) FROM core.nber_turn_announcement") == 1
    assert m.migrate(db.dsn) == since
    assert set(_reads(db).values()) == {1, True}
    assert db.fetchval("SELECT count(*) FROM core.nber_turn_announcement") == 1


def test_the_down_refuses_while_the_audit_holds_a_row(indicator_db):
    db = indicator_db
    db.execute(
        "INSERT INTO core.nber_turn_event (actor, action, turn_month, turn_type, "
        "change, reason, source_commit) VALUES ('tester', 'add', '2030-02-01', "
        "'peak', '{}', 'synthetic', %s)",
        ("c" * 40,),
    )
    try:
        with pytest.raises(Exception, match="0058 cannot be rolled back"):
            _rollback_to_before_0058(db.dsn)
        states = dict((v, s) for v, _, s in m.status(db.dsn))
        assert states["0058"] == "applied"
        assert db.fetchval("SELECT count(*) FROM core.nber_turn_event") == 1
    finally:
        # A later migration may have rolled back before 0058 refused.
        m.migrate(db.dsn)
