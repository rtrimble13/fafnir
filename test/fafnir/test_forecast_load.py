"""`fafnir forecast load|runs|verify` against PostgreSQL (VM-A7, fafnir#361; ADR
0038, 0039, 0040).

Integration tests (need FAFNIR_TEST_DSN). The artifacts are norn's own
(test/fixtures/forecast/README.md) and variants made from them
(forecast_artifact_fixture.py). What is tested is what would leave the warehouse
silently wrong: a second load that changes something, a failure that leaves half a
run visible, a tampered or re-used run accepted, a live label on a row that was not
in time, a designation that hands a reader the wrong run, a file the register and
the disk disagree about.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import types
from pathlib import Path
from test.fafnir import forecast_artifact_fixture as F

import pyarrow as pa
import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.db import repository as repo
from fafnir.db import seed
from fafnir.forecast import checks as fchecks
from fafnir.forecast import registry as fr
from fafnir.forecast.store import Store, StoreError
from fafnir.ingest import forecasts as loader

pytestmark = pytest.mark.integration

FORECAST_TABLES = """
    forecast.diagnostic, forecast.accuracy, forecast.pending_target,
    forecast.aggregate_target, forecast.asset_class_covariance, forecast.cma,
    forecast.aggregate_forecast, forecast.aggregate_state, forecast.param,
    forecast.partition, forecast.designated_run, forecast.run,
    forecast.model_series, forecast.model_def, forecast.asset_class_def,
    forecast.aggregate_def, forecast.series_def
"""
RUN_TABLES = ("forecast.run", "forecast.designated_run", "forecast.partition")
NY = loader.NEW_YORK
ORIGINS = F.origins()
JAN_30, JAN_31 = dt.date(2025, 1, 30), dt.date(2025, 1, 31)


@pytest.fixture()
def fdb(db):
    """The test database with the forecast schema emptied, 2025's NYSE sessions
    (the test seed holds 2023-2024 only), and norn's 50 synthetic securities."""

    def empty():
        db.execute("ALTER TABLE forecast.model_def DISABLE TRIGGER USER")
        db.execute("ALTER TABLE forecast.model_series DISABLE TRIGGER USER")
        db.execute(f"TRUNCATE {FORECAST_TABLES} RESTART IDENTITY CASCADE")
        db.execute("ALTER TABLE forecast.model_def ENABLE TRIGGER USER")
        db.execute("ALTER TABLE forecast.model_series ENABLE TRIGGER USER")

    empty()
    added = []
    for day in seed.trading_days(2025, 2025):
        row = db.fetchone(
            """
            INSERT INTO ref.trading_calendar (exchange_code, trade_date, is_open)
            VALUES ('NYSE', %s, true) ON CONFLICT DO NOTHING RETURNING trade_date
            """,
            (day,),
        )
        if row:
            added.append(day)
    db.execute(
        "INSERT INTO core.security (security_id, primary_symbol) OVERRIDING SYSTEM "
        "VALUE SELECT g, 'NORN' || g FROM generate_series(1001, 1050) g"
    )
    yield db
    empty()
    db.execute(
        "DELETE FROM ref.trading_calendar WHERE exchange_code = 'NYSE' "
        "AND trade_date = ANY(%s)",
        (added,),
    )


def _sync(db, status: str = "published") -> None:
    doc = json.loads((F.FIXTURES / "registry.json").read_text("utf-8"))
    doc["models"][0]["status"] = status
    parsed = fr.load_registry(json.dumps(doc))
    with db.transaction():  # the fixture's connection is autocommit
        repo.lock_forecast_registry(db)
        state = repo.forecast_registry_state(db)
        state["fu_model_refs"] = set()
        state["security_ids"] = set()
        plan = fr.plan_sync(parsed, state)
        assert not plan.refusals, plan.refusals
        repo.apply_forecast_registry_sync(db, plan)


@pytest.fixture()
def store(tmp_path) -> Store:
    return Store(tmp_path / "store")


@pytest.fixture()
def load(fdb, migrated_dsn, store):
    def run(where, dry_run=False, now=None):
        path = where if isinstance(where, Path) else F.FIXTURES / where
        return loader.load_artifact(migrated_dsn, store, path, dry_run=dry_run, now=now)

    return run


def _count(db, table: str) -> int:
    return db.fetchval(f"SELECT count(*) FROM {table}")


def _state(db) -> dict:
    return {t: _count(db, t) for t in RUN_TABLES}


def _designated(db, origin: dt.date, model: bool = True) -> dict:
    return db.fetchone(
        """
        SELECT run_id::text AS run_id, provenance, reason,
               replaced_run_id::text AS replaced
          FROM forecast.designated_run
         WHERE origin_date = %s AND (model_id IS NOT NULL) = %s
        """,
        (origin, model),
    )


def _run(db, run_id: str) -> dict:
    return db.fetchone(
        "SELECT run_type, claimed_provenance, provenance, status, superseded_at, "
        "loaded_at FROM forecast.run WHERE run_id = %s",
        (run_id,),
    )


def _current(db, run_id: str) -> set[bool]:
    return {
        r["is_current"]
        for r in db.fetchall(
            "SELECT is_current FROM forecast.partition WHERE run_id = %s", (run_id,)
        )
    }


def _evening(day: dt.date, hour: int = 18) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(hour), tzinfo=NY)


# -- loading -------------------------------------------------------------------------
def test_norns_runs_load_and_a_second_load_changes_nothing(fdb, load, store):
    _sync(fdb)
    model = load("golden_vol.1")
    assert (model.status, model.exit_code) == ("loaded", 0), model.message
    assert (model.provenance, model.published) == ("backfilled", 6)
    assert model.designation["reasons"] == {"first": 272}
    assert model.conditions == []
    realized = load("realized")
    assert (realized.status, realized.model) == ("loaded", "realized")

    run = _run(fdb, F.MODEL_RUN)
    assert (run["run_type"], run["claimed_provenance"], run["provenance"]) == (
        "backfill",
        "backfilled",
        "backfilled",
    )
    assert run["status"] == "promoted"
    assert _count(fdb, "forecast.designated_run") == 2 * 272
    assert _designated(fdb, JAN_31) == {
        "run_id": F.MODEL_RUN,
        "provenance": "backfilled",
        "reason": "first",
        "replaced": None,
    }
    assert _designated(fdb, JAN_31, model=False)["run_id"] == F.REALIZED_RUN
    parts = repo.forecast_partitions(fdb)
    model_id = fdb.fetchval("SELECT model_id FROM forecast.model_def")
    assert {p["path"] for p in parts} == {
        f"security_state/model={model_id}/year=2024/{F.MODEL_RUN}.parquet",
        f"security_state/model={model_id}/year=2025/{F.MODEL_RUN}.parquet",
        f"security_param/model={model_id}/year=2024/{F.MODEL_RUN}.parquet",
        f"security_param/model={model_id}/year=2025/{F.MODEL_RUN}.parquet",
        f"security_monthend/model={model_id}/year=2024/{F.MODEL_RUN}.parquet",
        f"security_monthend/model={model_id}/year=2025/{F.MODEL_RUN}.parquet",
        f"security_realized/year=2024/{F.REALIZED_RUN}.parquet",
        f"security_realized/year=2025/{F.REALIZED_RUN}.parquet",
    }
    assert all(p["is_current"] for p in parts)
    assert store.published_files() == {p["path"] for p in parts}
    assert store.staging_runs() == []
    columns = fdb.fetchval(
        "SELECT columns FROM forecast.partition WHERE dataset = 'security_state' "
        "LIMIT 1"
    )
    assert columns[2] == {
        "name": "sec_vol_ewma__var_h1",
        "type": "double",
        "encoding": "BYTE_STREAM_SPLIT",
    }
    logged = fdb.fetchall(
        "SELECT source, endpoint, status, rows_inserted FROM ops.ingestion_run "
        "ORDER BY ingestion_run_id"
    )
    assert [(r["source"], r["endpoint"], r["status"]) for r in logged] == [
        ("norn", "forecast_load", "success")
    ] * 2
    assert logged[0]["rows_inserted"] == 11368 + 880 + 4440 + 376 + 1596 + 129

    before = _state(fdb)
    again = load("golden_vol.1")
    assert (again.status, again.exit_code, again.published) == (
        "already_loaded",
        0,
        0,
    )
    assert _state(fdb) == before
    assert _count(fdb, "ops.ingestion_run") == 2
    assert loader.verify_store(fdb, store).problems == []


def test_a_dry_run_writes_nothing(fdb, load, store):
    _sync(fdb)
    result = load("golden_vol.1", dry_run=True)
    assert (result.status, result.exit_code) == ("dry_run", 0)
    assert result.origins == {"live": 0, "backfilled": 272}
    assert _state(fdb) == {t: 0 for t in RUN_TABLES}
    assert _count(fdb, "ops.ingestion_run") == 0
    assert not store.root.exists()


def test_the_same_run_from_a_different_manifest_is_refused(fdb, load, tmp_path):
    _sync(fdb)
    assert load("golden_vol.1").status == "loaded"
    art = tmp_path / F.MODEL_RUN
    shutil.copytree(F.FIXTURES / "golden_vol.1", art)
    manifest = json.loads((art / "manifest.json").read_text())
    manifest["host"] = "elsewhere"
    (art / "manifest.json").write_text(json.dumps(manifest))
    result = load(art)
    assert (result.status, result.exit_code) == ("invalid", 3)
    assert "a run is immutable" in result.message


def test_a_tampered_file_is_refused_before_anything_is_staged(
    fdb, load, store, tmp_path
):
    _sync(fdb)
    art = tmp_path / F.MODEL_RUN
    shutil.copytree(F.FIXTURES / "golden_vol.1", art)
    victim = next(art.rglob("*.parquet"))
    data = bytearray(victim.read_bytes())
    data[100] ^= 0xFF
    victim.write_bytes(bytes(data))
    result = load(art)
    assert (result.status, result.exit_code) == ("invalid", 3)
    assert "sha256" in result.message
    assert _state(fdb) == {t: 0 for t in RUN_TABLES}
    assert not store.root.exists()


def test_the_registry_decides_which_runs_load(fdb, load, tmp_path):
    result = load("golden_vol.1")
    assert result.exit_code == 3 and "not in the registry" in result.message

    _sync(fdb, status="draft")
    result = load("golden_vol.1")
    assert result.exit_code == 3 and "only a research run" in result.message
    research = load(F.variant(tmp_path, run_type="research"))
    assert (research.status, research.exit_code) == ("loaded", 0), research.message
    assert "designated for no origin" in research.message

    fdb.execute("UPDATE forecast.model_def SET config_hash = repeat('0', 64)")
    result = load(F.variant(tmp_path, run_type="research"))
    assert result.exit_code == 3 and "config_hash" in result.message


def test_every_series_and_security_must_be_registered(fdb, load, tmp_path):
    _sync(fdb)

    def other_series(dataset, table):
        if dataset != "security_param":
            return table
        codes = table.column("series_code").to_pylist()
        codes[0] = "sec_vol_unregistered"
        i = table.schema.get_field_index("series_code")
        return table.set_column(i, "series_code", pa.array(codes))

    result = load(F.variant(tmp_path, mutate=other_series))
    assert result.exit_code == 3
    assert "'sec_vol_unregistered' is not one of model golden_vol.1's" in result.message

    fdb.execute("DELETE FROM core.security WHERE security_id = 1007")
    result = load("realized")
    assert result.exit_code == 3 and "core.security, first 1007" in result.message


def test_every_origin_is_a_session(fdb, load):
    _sync(fdb)
    fdb.execute(
        "DELETE FROM ref.trading_calendar WHERE exchange_code = 'NYSE' "
        "AND trade_date = '2025-01-15'"
    )
    result = load("golden_vol.1")
    assert result.exit_code == 3
    assert "not NYSE sessions, first 2025-01-15" in result.message


def test_training_end_after_an_origin_is_refused(fdb, load, store, tmp_path):
    _sync(fdb)

    def late(dataset, table):
        if dataset != "security_param":
            return table
        ends = table.column("training_end").to_pylist()
        ends[0] = ends[0] + dt.timedelta(days=5)
        i = table.schema.get_field_index("training_end")
        return table.set_column(i, "training_end", pa.array(ends, pa.date32()))

    result = load(F.variant(tmp_path, mutate=late))
    assert (result.status, result.exit_code) == ("check_failed", 4)
    # The parameter set breaks the rule, and so does every state row it serves.
    assert {c["key"]["rule"] for c in result.conditions} == {
        "training_end after the refit",
        "training_end after the origin",
    }
    assert _state(fdb) == {t: 0 for t in RUN_TABLES}
    assert store.published_files() == set() and store.staging_runs() == []
    run = fdb.fetchone("SELECT status, params FROM ops.ingestion_run")
    assert run["status"] == "failed"
    assert run["params"]["conditions"][0]["check"] == "forecast_params"


# -- provenance and designation (ADR 0040 §3, §4) ---------------------------------------
def test_a_nightly_run_that_caught_up_an_origin_is_mixed(fdb, load, tmp_path):
    _sync(fdb)
    art = F.variant(tmp_path, run_type="daily", origins=[JAN_30, JAN_31])
    result = load(art, now=_evening(JAN_31))
    assert result.status == "loaded", result.message
    # Promoted on the evening of the 31st: in time for the 31st's next open, too
    # late for the 30th's (09:30 on the 31st).
    assert result.provenance == "mixed"
    assert result.origins == {"live": 1, "backfilled": 1}
    assert result.downgraded == [JAN_30]
    assert "stored backfilled (first 2025-01-30)" in result.message
    assert _designated(fdb, JAN_30)["provenance"] == "backfilled"
    assert _designated(fdb, JAN_31)["provenance"] == "live"
    run = _run(fdb, art.name)
    assert (run["claimed_provenance"], run["provenance"]) == ("live", "mixed")
    assert run["loaded_at"] == _evening(JAN_31)


def test_a_live_claim_promoted_after_the_next_open_is_stored_backfilled(
    fdb, load, tmp_path, migrated_dsn
):
    _sync(fdb)
    art = F.variant(tmp_path, run_type="daily", origins=[JAN_31])
    late = dt.datetime(2025, 2, 3, 9, 31, tzinfo=NY)
    result = load(art, now=late)
    assert (result.status, result.provenance) == ("loaded", "backfilled")
    assert "norn claimed live" in result.message
    run = _run(fdb, art.name)
    assert (run["claimed_provenance"], run["provenance"]) == ("live", "backfilled")
    assert _designated(fdb, JAN_31)["provenance"] == "backfilled"
    runs = CliRunner().invoke(
        cli.forecast_runs,
        ["--provenance", "backfilled"],
        obj={"config": types.SimpleNamespace(dsn=migrated_dsn)},
    )
    assert "backfilled*" in runs.output and "* norn claimed live" in runs.output


def test_a_backfill_after_a_live_origin_is_not_designated(fdb, load, tmp_path):
    _sync(fdb)
    live = F.variant(tmp_path, run_type="daily", origins=[JAN_31])
    assert load(live, now=_evening(JAN_31)).provenance == "live"

    backfill = load("golden_vol.1", now=_evening(dt.date(2025, 2, 10)))
    assert backfill.status == "loaded"
    # Every origin but the live one is the backfill's; the live one stays.
    assert backfill.designation == {
        "reasons": {"first": 271},
        "kept_live": 1,
        "replaced": [],
    }
    assert "1 kept by an earlier live run" in backfill.message
    assert _designated(fdb, JAN_31)["run_id"] == live.name
    assert _designated(fdb, JAN_30)["run_id"] == F.MODEL_RUN
    assert _run(fdb, live.name)["status"] == "promoted"

    # A backfill over the live origin alone is designated nowhere: superseded at
    # once, its files never current.
    only = F.variant(tmp_path, origins=[JAN_31])
    result = load(only, now=_evening(dt.date(2025, 2, 11)))
    assert result.designation["kept_live"] == 1 and result.superseded == [only.name]
    assert _run(fdb, only.name)["status"] == "superseded"
    assert _current(fdb, only.name) == {False}


def test_a_same_night_live_rerun_is_designated(fdb, load, tmp_path):
    _sync(fdb)
    first = F.variant(tmp_path, run_type="daily", origins=[JAN_31])
    second = F.variant(
        tmp_path,
        run_type="daily",
        origins=[JAN_31],
        mutate=lambda dataset, table: table,  # a re-run: same rows, another id
    )
    assert load(first, now=_evening(JAN_31, 18)).provenance == "live"
    result = load(second, now=_evening(JAN_31, 21))
    assert result.designation["reasons"] == {"later_live": 1}
    assert result.superseded == [first.name]
    assert _designated(fdb, JAN_31) == {
        "run_id": second.name,
        "provenance": "live",
        "reason": "later_live",
        "replaced": first.name,
    }
    assert _run(fdb, first.name)["status"] == "superseded"
    assert _current(fdb, first.name) == {False}
    assert _current(fdb, second.name) == {True}


def test_a_later_backfill_replaces_a_backfill(fdb, load, tmp_path):
    _sync(fdb)
    assert load("golden_vol.1", now=_evening(dt.date(2025, 2, 10))).status == "loaded"
    january = [d for d in ORIGINS if d.year == 2025]
    partial = F.variant(tmp_path, origins=january)
    result = load(partial, now=_evening(dt.date(2025, 2, 11)))
    assert result.designation["reasons"] == {"later_backfill": len(january)}
    assert result.superseded == []  # the first backfill still holds 2024
    assert _designated(fdb, JAN_31)["replaced"] == F.MODEL_RUN
    assert _run(fdb, F.MODEL_RUN)["status"] == "promoted"
    # The first run's 2025 files are no longer what a reader gets; its 2024 files
    # and its 2024 parameters, which may serve January's origins, stay current.
    current = {
        (r["dataset"], r["year"]): r["is_current"]
        for r in fdb.fetchall(
            "SELECT dataset, year, is_current FROM forecast.partition "
            "WHERE run_id = %s",
            (F.MODEL_RUN,),
        )
    }
    assert current[("security_state", 2025)] is False
    assert current[("security_monthend", 2025)] is False
    assert current[("security_state", 2024)] is True
    assert current[("security_param", 2024)] is True

    whole = F.variant(tmp_path)
    result = load(whole, now=_evening(dt.date(2025, 2, 12)))
    assert result.designation["reasons"] == {"later_backfill": 272}
    assert sorted(result.superseded) == sorted([F.MODEL_RUN, partial.name])
    assert _current(fdb, F.MODEL_RUN) == {False}


def test_a_research_run_is_never_designated(fdb, load, tmp_path):
    _sync(fdb)
    assert load("golden_vol.1").status == "loaded"
    research = F.variant(tmp_path, run_type="research")
    result = load(research)
    assert result.designation["reasons"] == {} and result.superseded == []
    assert _run(fdb, research.name)["status"] == "promoted"
    assert _current(fdb, research.name) == {False}
    assert _designated(fdb, JAN_31)["run_id"] == F.MODEL_RUN


# -- atomicity (ADR 0039 §3) ------------------------------------------------------------
def test_a_failure_while_staging_promotes_nothing(fdb, load, store, monkeypatch):
    _sync(fdb)
    real = Store.stage

    def stage(self, run_id, files):
        files = list(files)
        real(self, run_id, files[:1])
        raise StoreError("disk full")

    monkeypatch.setattr(Store, "stage", stage)
    result = load("golden_vol.1")
    assert (result.status, result.exit_code) == ("error", 1)
    assert _state(fdb) == {t: 0 for t in RUN_TABLES}
    assert store.published_files() == set()
    assert fdb.fetchval("SELECT status FROM ops.ingestion_run") == "failed"
    assert loader.verify_store(fdb, store).problems == [
        {"problem": "staging_leftover", "run_id": F.MODEL_RUN}
    ]
    loader.verify_store(fdb, store, repair=True)
    assert store.staging_runs() == []


def test_a_failure_while_checking_promotes_nothing(fdb, load, store, monkeypatch):
    _sync(fdb)
    error = fchecks.Condition(
        "forecast_variance_positive", "error", {"path": "x", "column": "y"}, {}
    )
    monkeypatch.setattr(
        loader, "run_checks", lambda art, ctx: ([error], fchecks.Tally())
    )
    result = load("golden_vol.1")
    assert (result.status, result.exit_code) == ("check_failed", 4)
    assert _state(fdb) == {t: 0 for t in RUN_TABLES} and not store.root.exists()


def test_a_failure_while_promoting_rolls_back_every_table(
    fdb, load, store, monkeypatch
):
    _sync(fdb)
    real = repo.promote_forecast_run

    def promote(db, **kw):
        real(db, **kw)  # every write of step 4, then the failure
        raise RuntimeError("connection lost")

    monkeypatch.setattr(repo, "promote_forecast_run", promote)
    with pytest.raises(RuntimeError):
        load("golden_vol.1")
    assert _state(fdb) == {t: 0 for t in RUN_TABLES}
    assert store.published_files() == set() and store.staging_runs() == []
    assert fdb.fetchval("SELECT status FROM ops.ingestion_run") == "failed"


def test_a_crash_between_commit_and_rename_is_finished_by_verify(
    fdb, load, store, monkeypatch
):
    _sync(fdb)

    def publish(self, run_id, rel, sha256):
        raise StoreError("killed")

    with monkeypatch.context() as m:
        m.setattr(Store, "publish", publish)
        result = load("golden_vol.1")
    assert (result.status, result.exit_code) == ("error", 1)
    assert "verify --repair" in result.message
    assert _count(fdb, "forecast.run") == 1
    report = loader.verify_store(fdb, store)
    assert {p["problem"] for p in report.problems} == {"unfinished_rename"}
    assert report.exit_code == 4

    repaired = loader.verify_store(fdb, store, repair=True)
    assert len(repaired.repaired) == 6 and repaired.problems == []
    assert loader.verify_store(fdb, store).problems == []
    assert store.staging_runs() == []
    assert load("golden_vol.1").status == "already_loaded"


def test_loading_the_run_again_finishes_its_renames(fdb, load, store, monkeypatch):
    _sync(fdb)
    with monkeypatch.context() as m:
        m.setattr(
            Store,
            "publish",
            lambda self, run_id, rel, sha: (_ for _ in ()).throw(StoreError("x")),
        )
        load("golden_vol.1")
    again = load("golden_vol.1")
    assert (again.status, again.published) == ("already_loaded", 6)
    assert loader.verify_store(fdb, store).problems == []


def test_verify_finds_what_the_register_and_the_disk_disagree_on(fdb, load, store):
    _sync(fdb)
    load("realized")
    parts = repo.forecast_partitions(fdb)
    store.published(parts[0]["path"]).unlink()
    stray = store.root / "security_realized" / "year=2024" / "stray.parquet"
    stray.write_bytes(b"x")
    problems = {p["problem"] for p in loader.verify_store(fdb, store).problems}
    assert problems == {"missing", "unregistered"}


# -- the commands -------------------------------------------------------------------------
@pytest.fixture()
def invoke(fdb, migrated_dsn, store, tmp_path):
    config = types.SimpleNamespace(
        dsn=migrated_dsn,
        forecast_store_dir=str(store.root),
        forecast_artifact_dir=str(tmp_path / "artifacts"),
        forecast_artifact_retention_days=30,
        forecast_score_keep_days=270,
        forecast_nightly_min_bar_share=0.95,
        log_dir=str(tmp_path / "log"),
    )

    def run(command, *args):
        return CliRunner().invoke(command, list(args), obj={"config": config})

    return run


def test_the_commands_exit_with_the_loaders_codes(fdb, invoke, store, tmp_path):
    _sync(fdb)
    loaded = invoke(cli.forecast_load, str(F.FIXTURES / "golden_vol.1"), "--json")
    assert loaded.exit_code == 0, loaded.output
    assert json.loads(loaded.output)["status"] == "loaded"
    again = invoke(cli.forecast_load, str(F.FIXTURES / "golden_vol.1"))
    assert again.exit_code == 0 and "already loaded" in again.output

    art = tmp_path / "copy"
    shutil.copytree(F.FIXTURES / "realized", art)
    (art / "stray.parquet").write_bytes(b"x")
    assert invoke(cli.forecast_load, str(art)).exit_code == 3

    def negative(dataset, table):
        i = table.schema.get_field_index("sec_vol_garch_t__var_h1")
        values = [-1.0 if v is not None else v for v in table.column(i).to_pylist()]
        return table.set_column(i, "sec_vol_garch_t__var_h1", pa.array(values))

    refused = invoke(
        cli.forecast_load,
        str(
            F.variant(
                tmp_path,
                mutate=lambda d, t: negative(d, t) if d == "security_state" else t,
            )
        ),
    )
    assert refused.exit_code == 4 and "forecast_variance_positive" in refused.output

    runs = invoke(cli.forecast_runs, "--json", "--model", "golden_vol@1")
    rows = json.loads(runs.output)
    assert [(r["run_id"], r["designated_origins"]) for r in rows] == [
        (F.MODEL_RUN, 272)
    ]
    assert invoke(cli.forecast_runs, "--model", "realized").output.startswith("No runs")
    table = invoke(cli.forecast_runs)
    assert "golden_vol@1" in table.output and "backfilled" in table.output

    assert invoke(cli.forecast_verify).exit_code == 0
    store.published(repo.forecast_partitions(fdb)[0]["path"]).unlink()
    assert invoke(cli.forecast_verify, "--json").exit_code == 4
    assert invoke(cli.forecast_load, "/no/such/dir").exit_code == 2
