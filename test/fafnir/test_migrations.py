"""Integration tests for the migration runner (needs FAFNIR_TEST_DSN)."""

from __future__ import annotations

import os

import pytest

from fafnir.db import migrate as m

pytestmark = pytest.mark.integration

DSN = os.environ.get("FAFNIR_TEST_DSN", "")


def test_all_migrations_apply(migrated_dsn):
    states = m.status(migrated_dsn)
    assert states, "no migrations discovered"
    assert all(state in ("applied",) for _, _, state in states), states
    versions = [v for v, _, _ in states]
    assert versions == sorted(versions)


def test_rollback_then_remigrate(migrated_dsn):
    # 0026's down refuses while any bar-transform record exists, which is the point of
    # it -- rolling back would strand an operator's bar with nothing protecting it. So
    # this test has to start from a database with none, or it is testing whatever the
    # test that ran before it happened to leave behind. The `db` fixture truncates at
    # setup rather than teardown, so a `prices rescale` test leaves its overrides
    # standing; today that is harmless only because this file is collected first.
    from fafnir.db.connection import Database

    with Database(migrated_dsn, autocommit=True) as db:
        db.execute("TRUNCATE ops.operator_override")
        # 0057's down refuses while the indicator registry holds anything, for the
        # same reason: rolling back would delete the revision history.
        from test.conftest import INDICATOR_TABLES

        db.execute(f"TRUNCATE {', '.join(INDICATOR_TABLES)} RESTART IDENTITY CASCADE")

    # Roll back the last migration and re-apply; should converge.
    rolled = m.rollback(migrated_dsn, steps=1)
    assert rolled, "nothing rolled back"
    after = dict((v, s) for v, _, s in m.status(migrated_dsn))
    assert after[rolled[0]] == "pending"
    applied = m.migrate(migrated_dsn)
    assert rolled[0] in applied
    final = dict((v, s) for v, _, s in m.status(migrated_dsn))
    assert final[rolled[0]] == "applied"


def _recorded_checksum(dsn: str, version: str) -> str:
    from fafnir.db.connection import Database

    with Database(dsn, autocommit=True) as db:
        return db.fetchval(
            "SELECT checksum FROM meta.schema_migration WHERE version = %s", (version,)
        )


def _set_checksum(dsn: str, version: str, checksum: str) -> None:
    from fafnir.db.connection import Database

    with Database(dsn, autocommit=True) as db:
        db.execute(
            "UPDATE meta.schema_migration SET checksum = %s WHERE version = %s",
            (checksum, version),
        )


def test_superseded_checksum_is_restamped_not_reported_as_drift(migrated_dsn):
    """A database applied from a listed earlier revision converges silently."""
    version = "0001"
    legacy = next(iter(m.SUPERSEDED_CHECKSUMS[version]))
    original = _recorded_checksum(migrated_dsn, version)
    _set_checksum(migrated_dsn, version, legacy)
    try:
        # status() must not cry drift ...
        states = dict((v, s) for v, _, s in m.status(migrated_dsn))
        assert states[version] == "applied"

        # ... and migrate() must re-stamp rather than raise.
        m.migrate(migrated_dsn)
        expected = {mig.version: mig.checksum for mig in m.discover_migrations()}
        assert _recorded_checksum(migrated_dsn, version) == expected[version]
    finally:
        _set_checksum(migrated_dsn, version, original)


def test_unknown_checksum_still_raises_drift(migrated_dsn):
    """The escape hatch must not weaken the guard for genuine edits."""
    version = "0002"
    original = _recorded_checksum(migrated_dsn, version)
    _set_checksum(migrated_dsn, version, "0" * 64)
    try:
        states = dict((v, s) for v, _, s in m.status(migrated_dsn))
        assert states[version] == "DRIFT"
        with pytest.raises(RuntimeError, match="drifted"):
            m.migrate(migrated_dsn)
    finally:
        _set_checksum(migrated_dsn, version, original)


def test_target_stops_even_when_target_is_already_applied(migrated_dsn):
    """
    `migrate --target N` must be a no-op once N is applied. It used to fall
    through and apply every later migration on the second run.
    """
    assert m.migrate(migrated_dsn, target="0003") == []


def test_0028_marks_the_closures_their_notes_call_by_rule(migrated_dsn):
    """The 23,903 acceptances of 2026-09-10/11 say in their note that nobody looked
    at each bar. 0028 records that as judgement_basis = by_rule; everything else
    stays unsaid."""
    from fafnir.db.connection import Database

    with Database(migrated_dsn, autocommit=True) as db:
        db.execute("TRUNCATE ops.operator_override, ops.data_quality_flag")
        for note, accepted in (
            ("Accepted at operator direction 2026-09-10: Classified by rule", True),
            ("bulk: not individually verified", True),
            ("closed without per-flag verification", False),
            ("checked the bars: earnings", True),
        ):
            db.execute(
                "INSERT INTO ops.data_quality_flag (check_name, record_key,"
                " resolved_at, resolved_by, resolution_note, accepted_at,"
                " accepted_by, accepted_note)"
                " VALUES ('outlier', '{}'::jsonb, now(), 't', %s,"
                " CASE WHEN %s THEN now() END, CASE WHEN %s THEN 't' END,"
                " CASE WHEN %s THEN %s END)",
                (note, accepted, accepted, accepted, note),
            )
    later = [v for v, _, state in m.status(migrated_dsn) if v >= "0028"]
    assert "0028" in m.rollback(migrated_dsn, steps=len(later))
    m.migrate(migrated_dsn)
    with Database(migrated_dsn, autocommit=True) as db:
        rows = db.fetchall(
            "SELECT resolution_note, judgement_basis FROM ops.data_quality_flag"
            " ORDER BY dq_flag_id"
        )
        db.execute("TRUNCATE ops.data_quality_flag")
    assert [r["judgement_basis"] for r in rows] == [
        "by_rule",
        "by_rule",
        "by_rule",
        None,
    ]
