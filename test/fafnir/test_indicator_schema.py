"""Migration 0057: the indicator registry's tables (ADR 0031, ADR 0032; #333).

What could silently go wrong, and so what is tested:

* history rewritten: a vintage, lifecycle or classification record updated or
  deleted, an audit event changed, or a record inserted between two others so
  that a read in that interval changes (the append-only and in-order triggers);
* a series' identity changed under its stored vintages (code, source, frequency);
* the purge reaching further than the one retired series it names, or leaving no
  record that it ran;
* a value dated as known after it became current, or a fetched value with no
  landed document behind it (the table's own checks);
* a migration writing a series row (EI-R7), or a column nobody explained.

The Treasury side, that 0057 changes nothing a rate read returns, is
test_indicators_treasury_regression.py. Every value here is SYNTHETIC.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from psycopg import errors

from fafnir.db import migrate as m

pytestmark = pytest.mark.integration

MIGRATIONS = Path(__file__).resolve().parents[2] / "sql" / "migrations"

TABLES = (
    "core.indicator_release",
    "core.indicator_series",
    "core.indicator_event",
    "core.indicator_lifecycle",
    "core.indicator_classification",
    "landing.economic_payload",
    "core.indicator_release_date",
    "core.indicator_vintage",
    "core.nber_turn_announcement",
)


class _RolledBack(Exception):
    """Raised to leave a transaction block by rolling it back."""


# ---------------------------------------------------------------------------
# Helpers: rows written the way the sync and the loader will write them
# ---------------------------------------------------------------------------
def _event(db, code, action="add", indicator_id=None):
    return db.fetchval(
        "INSERT INTO core.indicator_event (actor, command, action, code, "
        "indicator_id, change, reason, pull_request, inventory_commit) "
        "VALUES ('tester', 'sync', %s, %s, %s, '{}', 'test', 1, %s) "
        "RETURNING event_id",
        (action, code, indicator_id, "a" * 40),
    )


def _series(db, code="TESTM1", *, source="fred", inputs=None):
    derived = source == "derived"
    indicator_id = db.fetchval(
        "INSERT INTO core.indicator_series (code, source, source_code, title, "
        "frequency, geography, tier, licence, derivation, derivation_version, inputs) "
        "VALUES (%s, %s, %s, 'Synthetic', 'M', 'US', 'core', %s, %s, %s, %s) "
        "RETURNING indicator_id",
        (
            code,
            source,
            None if derived else code,
            "derived" if derived else "public",
            "A - B" if derived else None,
            1 if derived else None,
            inputs,
        ),
    )
    event_id = _event(db, code, indicator_id=indicator_id)
    db.execute(
        "INSERT INTO core.indicator_lifecycle (indicator_id, state, effective_from, "
        "event_id) VALUES (%s, 'active', '-infinity', %s)",
        (indicator_id, event_id),
    )
    db.execute(
        "INSERT INTO core.indicator_classification (indicator_id, basis, panel, "
        "source, is_record_of_use, effective_from, event_id) "
        "VALUES (%s, 'canonical', 'leading', 'CB LEI', true, '-infinity', %s)",
        (indicator_id, event_id),
    )
    return indicator_id


def _run(db):
    return db.fetchval(
        "INSERT INTO ops.ingestion_run (source, endpoint, status) "
        "VALUES ('fred', 'indicators', 'success') RETURNING ingestion_run_id"
    )


def _landing(db, indicator_id, run_id):
    return db.fetchval(
        "INSERT INTO landing.economic_payload (source, contract, contract_version, "
        "dismal_version, indicator_id, subject, payload, payload_sha256, bytes, "
        "ingestion_run_id) VALUES ('fred', 'dismal.fred.vintages', 1, '0.2.0', %s, "
        "'TESTM1', '{\"observations\": []}', %s, 10, %s) RETURNING landing_id",
        (indicator_id, "0" * 64, run_id),
    )


def _vintage(db, indicator_id, landing_id, run_id, **kw):
    row = {
        "obs_date": "2020-01-01",
        "period_end": "2020-01-31",
        "realtime_start": "2020-02-07",
        "value_text": "100.0",
        "value": "100.0",
        "vintage_source": "alfred",
        "available_on": "2020-02-07",
        "derivation_version": None,
        **kw,
    }
    return db.fetchval(
        "INSERT INTO core.indicator_vintage (indicator_id, obs_date, period_end, "
        "realtime_start, value_text, value, vintage_source, available_on, "
        "derivation_version, landing_id, ingestion_run_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING vintage_id",
        (
            indicator_id,
            row["obs_date"],
            row["period_end"],
            row["realtime_start"],
            row["value_text"],
            row["value"],
            row["vintage_source"],
            row["available_on"],
            row["derivation_version"],
            landing_id,
            run_id,
        ),
    )


@pytest.fixture()
def loaded(indicator_db):
    """One fetched series with a landed document and two vintages."""
    db = indicator_db
    sid = _series(db)
    run_id = _run(db)
    landing_id = _landing(db, sid, run_id)
    _vintage(db, sid, landing_id, run_id)
    _vintage(
        db,
        sid,
        landing_id,
        run_id,
        realtime_start="2020-03-06",
        available_on="2020-03-06",
        value_text="100.2",
        value="100.2",
    )
    return db, sid, landing_id, run_id


# ---------------------------------------------------------------------------
# The migration
# ---------------------------------------------------------------------------
def _since_0057() -> list[str]:
    """0057 and every migration after it, which a rollback to before 0057 undoes
    first (0058's reads depend on its tables)."""
    return [mig.version for mig in m.discover_migrations() if mig.version >= "0057"]


def test_0057_runs_up_down_and_up_and_leaves_the_treasury_tables(indicator_db):
    since = _since_0057()
    assert m.rollback(indicator_db.dsn, steps=len(since)) == since[::-1]
    for table in TABLES:
        assert indicator_db.fetchval("SELECT to_regclass(%s)", (table,)) is None
    # 0050's objects never belonged to 0057.
    for relation in ("core.economic_series", "mart.v_treasury_rate"):
        assert indicator_db.fetchval("SELECT to_regclass(%s)", (relation,))
    assert m.migrate(indicator_db.dsn, target="0057") == ["0057"]
    for table in TABLES:
        assert indicator_db.fetchval("SELECT to_regclass(%s)", (table,)) is not None
    # And the migration wrote no indicator row on the way (EI-R7).
    for table in TABLES:
        assert indicator_db.fetchval(f"SELECT count(*) FROM {table}") == 0, table
    assert m.migrate(indicator_db.dsn) == since[1:]


def test_the_down_refuses_while_the_registry_holds_anything(indicator_db):
    since = _since_0057()
    _series(indicator_db)
    try:
        with pytest.raises(Exception, match="cannot roll back 0057"):
            m.rollback(indicator_db.dsn, steps=len(since))
        states = dict((v, s) for v, _, s in m.status(indicator_db.dsn))
        assert states["0057"] == "applied"
        assert indicator_db.fetchval("SELECT count(*) FROM core.indicator_series") == 1
    finally:
        # A later migration's down holds no history while only the registry has
        # rows, so it may have rolled back before 0057 refused: restore it.
        m.migrate(indicator_db.dsn)


def test_no_migration_writes_an_indicator_series_row():
    """ADR 0031 §2: adding a series is a file change and a sync, never a schema
    change. The one INSERT into core.indicator_event is the purge function's:
    0057 wrote it, 0062 redefines the purge, and 0062's down restores 0057's."""
    pattern = re.compile(
        r"INSERT\s+INTO\s+(core\.indicator_\w+|landing\.economic_payload)", re.I
    )
    found = []
    for path in sorted(MIGRATIONS.glob("*.sql")):
        for target in pattern.findall(path.read_text()):
            found.append((path.name, target))
    assert found == [
        ("0057_indicators.up.sql", "core.indicator_event"),
        ("0062_indicator_composites.down.sql", "core.indicator_event"),
        ("0062_indicator_composites.up.sql", "core.indicator_event"),
    ], found


def test_every_column_and_table_has_a_comment(indicator_db):
    missing = []
    for table in TABLES:
        if not indicator_db.fetchval("SELECT obj_description(%s::regclass)", (table,)):
            missing.append(table)
        rows = indicator_db.fetchall(
            """
            SELECT a.attname, col_description(a.attrelid, a.attnum) AS comment
              FROM pg_attribute a
             WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped
            """,
            (table,),
        )
        assert rows, table
        missing += [f"{table}.{r['attname']}" for r in rows if not r["comment"]]
    assert not missing, missing


# ---------------------------------------------------------------------------
# Append-only
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE core.indicator_vintage SET value_text = '1'",
        "DELETE FROM core.indicator_vintage",
        "UPDATE landing.economic_payload SET bytes = 11",
        "DELETE FROM landing.economic_payload",
        "UPDATE core.indicator_lifecycle SET state = 'retired'",
        "DELETE FROM core.indicator_lifecycle",
        "UPDATE core.indicator_classification SET panel = 'lagging'",
        "DELETE FROM core.indicator_classification",
        "UPDATE core.indicator_event SET reason = 'rewritten'",
        "DELETE FROM core.indicator_event",
        "DELETE FROM core.indicator_series",
        "UPDATE core.indicator_series SET frequency = 'Q'",
        "UPDATE core.indicator_series SET source_code = 'OTHER'",
        "UPDATE core.indicator_series SET code = 'RENAMED'",
    ],
)
def test_history_is_never_updated_or_deleted(loaded, statement):
    db = loaded[0]
    with pytest.raises(errors.RestrictViolation):
        db.execute(statement)


def test_a_purge_setting_for_one_series_deletes_no_other(loaded):
    """The exception is per series: the setting names one indicator_id."""
    db, sid, _, _ = loaded
    with pytest.raises(_RolledBack):
        with db.transaction():
            db.execute(
                "SELECT set_config('fafnir.indicator_purge', %s, true)", (str(sid + 1),)
            )
            with pytest.raises(errors.RestrictViolation):
                db.execute(
                    "DELETE FROM core.indicator_vintage WHERE indicator_id = %s", (sid,)
                )
            raise _RolledBack


def test_a_registry_field_that_may_change_does(loaded):
    db, sid, _, _ = loaded
    db.execute(
        "UPDATE core.indicator_series SET title = 'Renamed at the source', "
        "lag_rule_days = 42, bound_low = 0, bound_high = 1000 WHERE indicator_id = %s",
        (sid,),
    )
    assert db.fetchval(
        "SELECT title FROM core.indicator_series WHERE indicator_id = %s", (sid,)
    ) == ("Renamed at the source")


def test_a_record_dated_before_the_latest_is_refused(loaded):
    """A record between two others would change what a read in between showed."""
    db, sid, _, _ = loaded
    event_id = _event(db, "TESTM1", "retire", sid)
    db.execute(
        "INSERT INTO core.indicator_lifecycle (indicator_id, state, effective_from, "
        "event_id) VALUES (%s, 'retired', '2025-01-01', %s)",
        (sid, event_id),
    )
    for statement in (
        "INSERT INTO core.indicator_lifecycle (indicator_id, state, effective_from, "
        "event_id) VALUES (%s, 'active', '2024-06-01', %s)",
        "INSERT INTO core.indicator_lifecycle (indicator_id, state, effective_from, "
        "event_id) VALUES (%s, 'active', '2025-01-01', %s)",
        "INSERT INTO core.indicator_classification (indicator_id, basis, panel, "
        "source, is_record_of_use, effective_from, event_id) VALUES "
        "(%s, 'canonical', 'lagging', 'x', true, '-infinity', %s)",
    ):
        with pytest.raises(errors.RestrictViolation):
            db.execute(statement, (sid, event_id))
    # A record after the latest is a change, and is written.
    db.execute(
        "INSERT INTO core.indicator_lifecycle (indicator_id, state, effective_from, "
        "event_id) VALUES (%s, 'active', '2026-01-01', %s)",
        (sid, event_id),
    )


# ---------------------------------------------------------------------------
# The vintage table's own rules
# ---------------------------------------------------------------------------
def test_a_value_is_never_known_after_it_became_current(loaded):
    db, sid, landing_id, run_id = loaded
    with pytest.raises(errors.CheckViolation):
        _vintage(
            db,
            sid,
            landing_id,
            run_id,
            obs_date="2020-02-01",
            period_end="2020-02-29",
            realtime_start="2020-03-06",
            available_on="2020-03-07",
        )


def test_a_fetched_value_names_its_landed_document_and_a_derived_one_none(loaded):
    db, sid, landing_id, run_id = loaded
    with pytest.raises(errors.CheckViolation):
        _vintage(db, sid, None, run_id, obs_date="2020-02-01", period_end="2020-02-29")
    with pytest.raises(errors.CheckViolation):
        _vintage(
            db,
            sid,
            landing_id,
            run_id,
            obs_date="2020-02-01",
            period_end="2020-02-29",
            vintage_source="derived",
            derivation_version=1,
        )


def test_a_missing_marker_is_a_row_with_no_value(loaded):
    db, sid, landing_id, run_id = loaded
    _vintage(
        db,
        sid,
        landing_id,
        run_id,
        realtime_start="2020-04-03",
        available_on="2020-04-03",
        value_text=".",
        value=None,
    )
    assert db.fetchall(
        "SELECT value_text, value FROM core.indicator_vintage "
        "WHERE indicator_id = %s ORDER BY realtime_start",
        (sid,),
    )[-1] == {"value_text": ".", "value": None}


def test_the_key_is_series_observation_and_realtime_start(loaded):
    db, sid, landing_id, run_id = loaded
    with pytest.raises(errors.UniqueViolation):
        _vintage(db, sid, landing_id, run_id, value_text="99.0", value="99.0")


def test_a_new_derivation_version_sits_beside_the_old(indicator_db):
    db = indicator_db
    sid = _series(db, "TESTD1", source="derived", inputs=["indicator:TESTM1"])
    for version in (1, 2):
        _vintage(
            db,
            sid,
            None,
            None,
            vintage_source="derived",
            derivation_version=version,
            available_on="2020-02-06",
        )
    with pytest.raises(errors.UniqueViolation):
        _vintage(
            db,
            sid,
            None,
            None,
            vintage_source="derived",
            derivation_version=2,
            available_on="2020-02-06",
        )


# ---------------------------------------------------------------------------
# core.fn_indicator_purge
# ---------------------------------------------------------------------------
def _retire(db, sid):
    event_id = _event(db, "TESTM1", "retire", sid)
    db.execute(
        "INSERT INTO core.indicator_lifecycle (indicator_id, state, effective_from, "
        "event_id) VALUES (%s, 'retired', '2025-01-01', %s)",
        (sid, event_id),
    )


def _purge(db, code="TESTM1"):
    return db.fetchval(
        "SELECT core.fn_indicator_purge(%s, 'operator', 'synthetic test', NULL)",
        (code,),
    )


def test_purge_refuses_a_series_that_is_not_retired(loaded):
    db = loaded[0]
    with pytest.raises(errors.RestrictViolation, match="not retired"):
        _purge(db)


def test_purge_refuses_a_series_another_series_derives_from(loaded):
    db, sid, _, _ = loaded
    _series(db, "TESTD1", source="derived", inputs=["indicator:TESTM1"])
    _retire(db, sid)
    with pytest.raises(errors.RestrictViolation, match="input of TESTD1"):
        _purge(db)


def test_purge_deletes_one_series_and_records_that_it_did(loaded):
    db, sid, _, run_id = loaded
    other = _series(db, "TESTM2")
    other_landing = _landing(db, other, run_id)
    _vintage(db, other, other_landing, run_id)
    _retire(db, sid)
    events_before = db.fetchval("SELECT count(*) FROM core.indicator_event")

    counts = _purge(db)

    assert counts == {
        "core.indicator_vintage": 2,
        "landing.economic_payload": 1,
        "core.indicator_classification": 1,
        "core.indicator_lifecycle": 2,
        "core.indicator_series": 1,
    }
    assert (
        db.fetchval("SELECT count(*) FROM core.indicator_series WHERE code = 'TESTM1'")
        == 0
    )
    # The other series is whole.
    assert (
        db.fetchval(
            "SELECT count(*) FROM core.indicator_vintage WHERE indicator_id = %s",
            (other,),
        )
        == 1
    )
    # Every event stays, and the purge adds its own.
    assert db.fetchval("SELECT count(*) FROM core.indicator_event") == events_before + 1
    purge = db.fetchone(
        "SELECT * FROM core.indicator_event ORDER BY event_id DESC LIMIT 1"
    )
    assert (purge["action"], purge["code"], purge["indicator_id"]) == (
        "purge",
        "TESTM1",
        sid,
    )
    assert purge["change"] == {"deleted": counts}


def test_after_a_purge_the_same_transaction_deletes_nothing_else(loaded):
    """The function clears its setting: what follows it is append-only again."""
    db, sid, _, _ = loaded
    other = _series(db, "TESTM2")
    _retire(db, sid)
    with pytest.raises(_RolledBack):
        with db.transaction():
            _purge(db)
            with pytest.raises(errors.RestrictViolation):
                db.execute(
                    "DELETE FROM core.indicator_lifecycle WHERE indicator_id = %s",
                    (other,),
                )
            raise _RolledBack
