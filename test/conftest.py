"""
Shared pytest fixtures.

Integration tests require a PostgreSQL database identified by the
``FAFNIR_TEST_DSN`` environment variable. When it is unset, integration-marked
tests are skipped automatically so the unit suite stays runnable anywhere.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

TEST_DSN = os.environ.get("FAFNIR_TEST_DSN")

# Ensure the migration runner can find sql/ when tests run from the repo root.
_REPO_ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("FAFNIR_SQL_DIR", str(_REPO_ROOT / "sql"))

#: Serialises migrations across xdist workers. Roles are cluster-wide, and 0001
#: creates them check-then-act; advisory locks are per database, so this is
#: always taken in the base database every worker shares.
_MIGRATE_LOCK = 0x7FAF_0001


def pytest_configure(config):
    """Under pytest-xdist, give each worker a database of its own.

    The suite truncates, rolls back and re-applies migrations freely, which only
    works with one test at a time per database. Each worker (gw0, gw1, ...) gets
    ``<dbname>_<worker>`` on the same server, created afresh, and
    ``FAFNIR_TEST_DSN`` is rewritten to it here -- before any test module is
    imported, so the modules that read it at import, and the subprocesses tests
    start, all see the worker's database. Run without -n, nothing changes.
    """
    global TEST_DSN
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not TEST_DSN or not worker:
        return
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from fafnir.db import migrate as m

    parts = conninfo_to_dict(TEST_DSN)
    name = f"{parts.get('dbname') or parts.get('user')}_{worker}"
    with psycopg.connect(TEST_DSN, autocommit=True) as base:
        base.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        base.execute(f'CREATE DATABASE "{name}"')
        parts["dbname"] = name
        TEST_DSN = make_conninfo(**parts)
        os.environ["FAFNIR_TEST_DSN"] = TEST_DSN
        base.execute("SELECT pg_advisory_lock(%s)", (_MIGRATE_LOCK,))
        try:
            m.migrate(TEST_DSN)
        finally:
            base.execute("SELECT pg_advisory_unlock(%s)", (_MIGRATE_LOCK,))


@pytest.fixture(autouse=True)
def _no_ambient_warehouse_api(monkeypatch):
    """No test reads the warehouse of whoever runs it, over its HTTP API.

    duk sends its warehouse reads to ``FAFNIR_API_URL``, with ``FAFNIR_API_KEY``,
    ahead of any DSN its config file names (ADR 0021). On a machine set up to read
    the warehouse that way (a laptop, or a cloud session with the API connected)
    every duk test would otherwise be pointed at the real warehouse: a test that
    replaces some reads with fakes fails, and the reads it did not replace go to
    production. A test that wants an API address sets one (test/duk/test_remote.py,
    test/fafnir_api/test_api_integration.py).
    """
    monkeypatch.delenv("FAFNIR_API_URL", raising=False)
    monkeypatch.delenv("FAFNIR_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def _fixed_terminal_width(monkeypatch):
    """Every test sees a 100-column terminal, the width the CLIs assume off a tty.

    The CLI tables are cut to ``shutil.get_terminal_size()``, which reads
    ``COLUMNS`` before anything else, and output is captured, so without it the
    width is the 100-column fallback. But GNU readline, which pytest imports at
    start-up, exports ``COLUMNS=80`` when there is no terminal: a test run inside
    pytest never sees it, while the pytest-xdist workers it starts inherit it, and
    there tables lost the columns the tests read (CI, 2026-12-13).
    """
    monkeypatch.setenv("COLUMNS", "100")


def pytest_collection_modifyitems(config, items):
    if TEST_DSN:
        return
    skip = pytest.mark.skip(reason="set FAFNIR_TEST_DSN to run integration tests")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def migrated_dsn():
    """Apply migrations + a small seed once per session; return the DSN."""
    from fafnir.db import migrate as m
    from fafnir.db import seed as s
    from fafnir.db.connection import Database

    m.migrate(TEST_DSN)
    with Database(TEST_DSN) as db:
        s.seed(db, 2023, 2024)
    return TEST_DSN


#: What the ``db`` fixture empties before each test, with ``RESTART IDENTITY
#: CASCADE``: core/ops/landing data, while ref/meta (seeded reference data) is kept.
CLEAN_TABLES = (
    "core.daily_price", "core.corporate_action", "core.adjustment_factor",
    "core.symbol_xref", "core.symbol_change", "core.company_profile",
    "core.security", "ops.data_quality_flag", "ops.ingestion_run",
    "ops.load_watermark", "ops.operator_override", "ops.dq_label",
    "ops.dq_audit_item", "ops.dq_audit_cycle",
    "ops.vendor_correction", "ops.split_kind_change", "ops.security_cik_change",
    "core.security_vendor_xref", "core.security_vendor_rejection",
    "core.vendor_security",
    "core.vendor_security_event",
    "landing.fmp_raw", "landing.sharadar_file", "landing.short_interest_file",
    # The indicator registry (0057) and the NBER audit (0058). Append-only by
    # trigger, which TRUNCATE does not fire: a test starts empty.
    "core.indicator_vintage", "landing.economic_payload",
    "core.indicator_release_date", "core.indicator_classification",
    "core.indicator_lifecycle", "core.indicator_event",
    "core.indicator_series", "core.indicator_release",
    "core.nber_turn_announcement", "core.nber_turn_event",
    # The composites' lineage (0062), append-only the same way.
    "core.indicator_composite_value", "core.indicator_composite_read",
    "core.indicator_composite_computation",
    # The regime runs (0065), append-only the same way.
    "core.regime_probability", "core.regime_run", "core.regime_model",
    # TIPS (0078): every other TIPS table references the issues.
    "core.tips_security", "core.tips_reference_cpi", "core.tips_real_curve",
    # ref is otherwise kept (it is seeded reference data), but the declared
    # universe is per-test state, not reference data.
    "ref.tracked_symbol",
)  # fmt: skip


@pytest.fixture(scope="session")
def _dirty_probe(migrated_dsn):
    """A query naming which tables ``TRUNCATE CLEAN_TABLES ... CASCADE`` would
    change: those holding a row, or whose identity/serial sequence has moved.

    TRUNCATE costs the same on an empty table as on a full one (new files for
    every table, partition and index, then a commit that syncs them), and most
    tests write to two or three of the ~30 tables the cascade reaches. Emptying
    only those keeps the per-test guarantee -- every reachable table empty, every
    sequence back at its start -- at a fraction of the cost.
    """
    from fafnir.db.connection import Database

    with Database(migrated_dsn, autocommit=True) as database:
        # Every table the CASCADE reaches (FK referrers, recursively), and the
        # sequences RESTART IDENTITY would reset (serial 'a', identity 'i').
        rows = database.fetchall(
            """
            WITH RECURSIVE reach(oid) AS (
                SELECT unnest(%s::regclass[])::oid
                UNION
                SELECT c.conrelid FROM pg_constraint c
                  JOIN reach r ON c.confrelid = r.oid
                 WHERE c.contype = 'f'
            )
            SELECT r.oid::regclass::text AS tbl,
                   array(SELECT d.objid::regclass::text
                           FROM pg_depend d
                           JOIN pg_class q ON q.oid = d.objid AND q.relkind = 'S'
                          WHERE d.refobjid = r.oid AND d.deptype IN ('a', 'i')
                   ) AS seqs
              FROM reach r JOIN pg_class k ON k.oid = r.oid
             WHERE NOT k.relispartition
            """,
            (list(CLEAN_TABLES),),
        )
    probes = []
    for row in rows:
        moved = "".join(
            f" OR pg_sequence_last_value('{seq}'::regclass) IS NOT NULL"
            for seq in row["seqs"]
        )
        tbl = row["tbl"]
        probes.append(f"SELECT '{tbl}' AS tbl WHERE EXISTS (SELECT FROM {tbl}){moved}")
    return "\nUNION ALL\n".join(probes)


@pytest.fixture()
def db(migrated_dsn, _dirty_probe):
    """A clean Database per test: core/ops/landing data truncated, ref/meta kept.

    Uses autocommit so that data written through this connection is visible to the
    separate connections opened by the duk db datasource within the same test.
    """
    from fafnir.db.connection import Database

    with Database(migrated_dsn, autocommit=True) as database:
        dirty = [r["tbl"] for r in database.fetchall(_dirty_probe)]
        if dirty:
            database.execute(f"TRUNCATE {', '.join(dirty)} RESTART IDENTITY CASCADE")
        yield database


#: The indicator tables (migrations 0057, 0058 and 0062) and the regime runs on them
#: (0065), children first.
INDICATOR_TABLES = (
    # The regime runs (0065) read the composites; 0065's down refuses while they
    # hold anything, as 0057's does.
    "core.regime_probability",
    "core.regime_run",
    "core.regime_model",
    "core.indicator_vintage",
    "landing.economic_payload",
    "core.indicator_release_date",
    "core.indicator_classification",
    "core.indicator_lifecycle",
    "core.indicator_event",
    "core.indicator_series",
    "core.indicator_release",
    "core.nber_turn_announcement",
    "core.nber_turn_event",
    "core.indicator_composite_value",
    "core.indicator_composite_read",
    "core.indicator_composite_computation",
)


@pytest.fixture()
def indicator_db(db):
    """``db``, with the indicator tables emptied again after the test.

    ``db`` empties them before each test; this also empties them after, because
    0057's and 0062's down migrations refuse while they hold anything, and
    test_migrations.py rolls the last migration back.
    """
    yield db
    db.execute(f"TRUNCATE {', '.join(INDICATOR_TABLES)} RESTART IDENTITY CASCADE")


@pytest.fixture()
def serve_wsgi():
    """Serve a WSGI app over real HTTP on a loopback port; returns its base URL.

    For the HTTP API (ADR 0021): the client half is only tested once a request has
    actually crossed a socket, headers and all. ``wsgiref`` is the standard
    library's server, so this needs nothing the unit suite does not have.
    """
    import threading
    from wsgiref.simple_server import WSGIRequestHandler, make_server

    class _Quiet(WSGIRequestHandler):
        def log_message(self, *args):  # the suite's output is not an access log
            pass

    servers = []

    def start(app) -> str:
        server = make_server("127.0.0.1", 0, app, handler_class=_Quiet)
        # shutdown() waits for serve_forever's next poll: at the default 0.5s,
        # every test that served an app paid half a second to stop it.
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()
