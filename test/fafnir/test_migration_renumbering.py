"""0056_indicators became 0057: every database converges (needs FAFNIR_TEST_DSN).

A database can be in one of three states after main carried two 0056 files:

1. migrated from the 3.23.0 release: 0056 recorded as panel_bars. Nothing moves.
2. migrated from main after #379, in one run: 0056 recorded as indicators, and
   panel_bars applied in the same run but not recorded. The row moves to 0057 and
   panel_bars is recorded, not applied again over its own function.
3. as 2, but the run stopped at ``--target 0056`` before panel_bars: the row moves
   to 0057 and panel_bars is applied.

Each test rebuilds its state from the fully migrated database and puts it back.
"""

from __future__ import annotations

import pytest

from fafnir.db import migrate as m
from fafnir.db.connection import Database

pytestmark = pytest.mark.integration

(RENUMBERING,) = m.RENUMBERED
OLD_CHECKSUM = next(iter(RENUMBERING.old_checksums))


def _rows(dsn: str) -> dict[str, tuple[str, str]]:
    with Database(dsn, autocommit=True) as db:
        rows = db.fetchall(
            "SELECT version, name, checksum FROM meta.schema_migration "
            "WHERE version IN ('0056', '0057')"
        )
    return {r["version"]: (r["name"], r["checksum"]) for r in rows}


def _bars_panel_exists(dsn: str) -> bool:
    with Database(dsn, autocommit=True) as db:
        return bool(
            db.fetchval(
                "SELECT to_regprocedure('mart.fn_bars_panel(date, date, bigint[])')"
                " IS NOT NULL"
            )
        )


def _checksums() -> dict[str, str]:
    return {mig.version: mig.checksum for mig in m.discover_migrations()}


def _record_indicators_as_0056(dsn: str, *, panel_bars_applied: bool) -> None:
    """Put the bookkeeping (and panel_bars' function) where main left it."""
    panel_bars = {mig.version: mig for mig in m.discover_migrations()}["0056"]
    with Database(dsn, autocommit=True) as db:
        db.execute(
            "DELETE FROM meta.schema_migration WHERE version IN ('0056', '0057')"
        )
        db.execute(
            "INSERT INTO meta.schema_migration (version, name, checksum) "
            "VALUES ('0056', 'indicators', %s)",
            (OLD_CHECKSUM,),
        )
        if not panel_bars_applied:
            assert panel_bars.down_path is not None
            db.execute_script(panel_bars.down_path.read_text())


@pytest.fixture()
def restore(migrated_dsn):
    yield migrated_dsn
    m.migrate(migrated_dsn)
    sums = _checksums()
    assert _rows(migrated_dsn) == {
        "0056": ("panel_bars", sums["0056"]),
        "0057": ("indicators", sums["0057"]),
    }
    assert _bars_panel_exists(migrated_dsn)


def test_a_database_from_the_release_is_left_alone(restore):
    dsn = restore
    before = _rows(dsn)
    assert m.migrate(dsn) == []
    assert _rows(dsn) == before


def test_indicators_recorded_as_0056_moves_and_panel_bars_is_recorded(restore):
    dsn = restore
    _record_indicators_as_0056(dsn, panel_bars_applied=True)

    # status() reads it as converged and changes nothing.
    states = {v: (n, s) for v, n, s in m.status(dsn)}
    assert states["0056"] == ("panel_bars", "applied")
    assert states["0057"] == ("indicators", "applied")
    assert _rows(dsn) == {"0056": ("indicators", OLD_CHECKSUM)}

    # migrate() moves the row and records panel_bars without applying it again
    # (its CREATE FUNCTION would fail on the function already there).
    assert m.migrate(dsn) == []
    sums = _checksums()
    assert _rows(dsn) == {
        "0056": ("panel_bars", sums["0056"]),
        "0057": ("indicators", sums["0057"]),
    }
    assert m.migrate(dsn) == []


def test_indicators_recorded_as_0056_without_panel_bars_applies_it(restore):
    dsn = restore
    _record_indicators_as_0056(dsn, panel_bars_applied=False)
    assert not _bars_panel_exists(dsn)

    states = {v: (n, s) for v, n, s in m.status(dsn)}
    assert states["0056"] == ("panel_bars", "pending")
    assert states["0057"] == ("indicators", "applied")

    assert m.migrate(dsn) == ["0056"]
    assert _bars_panel_exists(dsn)


def test_another_checksum_under_0056_is_drift_not_moved(restore):
    dsn = restore
    with Database(dsn, autocommit=True) as db:
        db.execute(
            "UPDATE meta.schema_migration SET name = 'indicators', checksum = 'x' "
            "WHERE version = '0056'"
        )
    with pytest.raises(RuntimeError, match="0056 .* has drifted"):
        m.migrate(dsn)
    assert _rows(dsn)["0056"] == ("indicators", "x")
    # Put 0056 back for the fixture's check.
    with Database(dsn, autocommit=True) as db:
        db.execute(
            "UPDATE meta.schema_migration SET name = 'panel_bars', checksum = %s "
            "WHERE version = '0056'",
            (_checksums()["0056"],),
        )


def test_both_numbers_recorded_is_refused_not_guessed(restore):
    dsn = restore
    with Database(dsn, autocommit=True) as db:
        db.execute(
            "UPDATE meta.schema_migration SET name = 'indicators', checksum = %s "
            "WHERE version = '0056'",
            (OLD_CHECKSUM,),
        )
    with pytest.raises(RuntimeError, match="cannot be moved"):
        m.migrate(dsn)
    with Database(dsn, autocommit=True) as db:
        db.execute(
            "UPDATE meta.schema_migration SET name = 'panel_bars', checksum = %s "
            "WHERE version = '0056'",
            (_checksums()["0056"],),
        )
