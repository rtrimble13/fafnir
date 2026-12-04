"""Loading fu's factor fixtures for the duk factor API's tests (roadmap M7).

The artifacts are fu's own (test/fixtures/factor/README.md): three runs of the model
``us_equity_v1`` version ``1`` on fu's golden fixture. ``load_fixture_runs`` syncs
the registry, loads run1 and run2 as research runs of the draft model, publishes it,
loads run2b (a backfill of run2's dates, which supersedes run2) and makes the
version production, so a read without --model resolves to it. Every number is
synthetic.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path
from typing import Optional

import pytest

from fafnir.db import repository as repo
from fafnir.factor import registry as fr
from fafnir.factor.store import Store
from fafnir.ingest import factors as loader

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "factor"
RUN1 = "b1bec0f8-d3ed-5bce-be21-a589b086a58e"
RUN2 = "413e4467-ac49-557b-a25f-49d0eb38bce5"
RUN2B = "24c93a95-514a-5135-91a3-0299f108005a"
FACTOR_TABLES = """
    factor.diagnostic, factor.index_level, factor.index_def,
    factor.factor_covariance, factor.regression_stat, factor.factor_return,
    factor.partition, factor.current_run, factor.run, factor.model_factor,
    factor.model_def, factor.factor_def
"""


def empty_factor_schema(db) -> None:
    db.execute("ALTER TABLE factor.model_def DISABLE TRIGGER USER")
    db.execute("ALTER TABLE factor.model_factor DISABLE TRIGGER USER")
    db.execute(f"TRUNCATE {FACTOR_TABLES} RESTART IDENTITY CASCADE")
    db.execute("ALTER TABLE factor.model_def ENABLE TRIGGER USER")
    db.execute("ALTER TABLE factor.model_factor ENABLE TRIGGER USER")


def add_2020_weekdays(db) -> list[dt.date]:
    """2020's weekdays as NYSE sessions (fu's golden fixture counts every weekday
    a session, Memorial Day among them); returns the days added."""
    day, added = dt.date(2020, 1, 1), []
    while day.year == 2020:
        if day.weekday() < 5:
            row = db.fetchone(
                """
                INSERT INTO ref.trading_calendar (exchange_code, trade_date, is_open)
                VALUES ('NYSE', %s, true) ON CONFLICT DO NOTHING RETURNING trade_date
                """,
                (day,),
            )
            if row:
                added.append(day)
        day += dt.timedelta(days=1)
    return added


def remove_days(db, added: list[dt.date]) -> None:
    db.execute(
        "DELETE FROM ref.trading_calendar WHERE exchange_code = 'NYSE' "
        "AND trade_date = ANY(%s)",
        (added,),
    )


def registry_doc(status: str = "draft", artifact: Optional[dict] = None) -> dict:
    doc = json.loads((FIXTURES / "registry.json").read_text("utf-8"))
    model = doc["models"][0]
    model["status"] = status
    if artifact is not None:
        model["config"] = copy.deepcopy(model["config"])
        model["config"]["artifact"] = artifact
        model["config_hash"] = fr.config_hash(model)
    return doc


def sync(db, doc: dict) -> None:
    parsed = fr.load_registry(json.dumps(doc))
    with db.transaction():
        repo.lock_factor_registry(db)
        plan = fr.plan_sync(parsed, repo.factor_registry_state(db))
        assert not plan.refusals, plan.refusals
        repo.apply_factor_registry_sync(db, plan)


def load_fixture_runs(db, dsn: str, store_root: Path) -> Store:
    """run1, run2 and run2b loaded; the model published and in production."""
    store = Store(store_root)
    sync(db, registry_doc("draft"))
    for name in ("run1", "run2"):
        result = loader.load_artifact(dsn, store, FIXTURES / name)
        assert result.exit_code == 0, result.message
    sync(db, registry_doc("published"))
    result = loader.load_artifact(dsn, store, FIXTURES / "run2b")
    assert result.exit_code == 0, result.message
    db.execute("UPDATE factor.model_def SET status = 'production'")
    return store


@pytest.fixture()
def factor_calendar(db):
    """The factor schema emptied, and 2020's weekdays as NYSE sessions, for the
    test's duration."""
    empty_factor_schema(db)
    added = add_2020_weekdays(db)
    yield db
    empty_factor_schema(db)
    remove_days(db, added)


@pytest.fixture()
def factor_loaded(factor_calendar, migrated_dsn, tmp_path, monkeypatch):
    """fu's three runs loaded; the model in production; reads pointed at the store
    (FAFNIR_FACTOR_STORE, as the API service's environment names it on the host)."""
    from duk.datasource import factors

    root = tmp_path / "store"
    store = load_fixture_runs(factor_calendar, migrated_dsn, root)
    monkeypatch.setenv(factors.STORE_ENV, str(root))
    return {"db": factor_calendar, "dsn": migrated_dsn, "store": store}


def security_named(db, symbol: str, security_id: int) -> int:
    """A security in the master with ``security_id`` (one of the fixture's) and
    ticker ``symbol``, so a command can name a fixture security."""
    from fafnir.db import repository as repo

    db.execute(
        "SELECT setval(pg_get_serial_sequence('core.security', 'security_id'), %s)",
        (security_id - 1,),
    )
    repo.ensure_exchange(db, "NASDAQ", "NASDAQ", "US")
    sid = repo.upsert_security(
        db,
        primary_symbol=symbol,
        company_name=f"{symbol} Inc",
        asset_type="equity",
        exchange_code="NASDAQ",
        source="sharadar",
    )
    repo.upsert_symbol_xref(db, security_id=sid, symbol=symbol)
    assert sid == security_id
    return sid
