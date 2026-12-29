"""`fafnir factor load` and the commands around it (ADR 0024, 0026, 0029; M6).

Integration tests (need FAFNIR_TEST_DSN). The artifacts are `fu`'s own
(test/fixtures/factor/README.md). What is tested is what would leave the
warehouse silently wrong: a second load that changes something, a failure that
leaves half a run visible, a tampered or re-used run accepted, a file the register
and the disk disagree about, a check that does not trip.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import shutil
import types
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.db import repository as repo
from fafnir.db import seed
from fafnir.dq import checks as dq
from fafnir.factor import artifact as fa
from fafnir.factor import checks as fc
from fafnir.factor import registry as fr
from fafnir.factor.store import Store, StoreError
from fafnir.ingest import factors as loader

pytestmark = pytest.mark.integration

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "factor"
RUN1 = "3c98ddbb-891f-50f1-9527-26319a8a9af4"
RUN2 = "bee08892-7a8c-5064-96c0-f732cc11510d"
RUN2B = "07697714-7de2-54fb-81c4-72b8d6df92b4"
FACTOR_TABLES = """
    factor.diagnostic, factor.index_level, factor.index_def,
    factor.factor_covariance, factor.regression_stat, factor.factor_return,
    factor.partition, factor.current_run, factor.run, factor.model_factor,
    factor.model_def, factor.factor_def
"""


@pytest.fixture()
def fdb(db):
    """The test database with the factor schema emptied, and 2020's NYSE sessions
    (the test seed holds 2023-2024 only) for the test's duration."""

    def empty():
        db.execute("ALTER TABLE factor.model_def DISABLE TRIGGER USER")
        db.execute("ALTER TABLE factor.model_factor DISABLE TRIGGER USER")
        db.execute(f"TRUNCATE {FACTOR_TABLES} RESTART IDENTITY CASCADE")
        db.execute("ALTER TABLE factor.model_def ENABLE TRIGGER USER")
        db.execute("ALTER TABLE factor.model_factor ENABLE TRIGGER USER")

    empty()
    added = []
    for day in seed.trading_days(2020, 2020):
        row = db.fetchone(
            """
            INSERT INTO ref.trading_calendar (exchange_code, trade_date, is_open)
            VALUES ('NYSE', %s, true) ON CONFLICT DO NOTHING RETURNING trade_date
            """,
            (day,),
        )
        if row:
            added.append(day)
    yield db
    empty()
    db.execute(
        "DELETE FROM ref.trading_calendar WHERE exchange_code = 'NYSE' "
        "AND trade_date = ANY(%s)",
        (added,),
    )


def _sync(db, status: str = "draft") -> None:
    doc = json.loads((FIXTURES / "registry.json").read_text("utf-8"))
    doc["models"][0]["status"] = status
    parsed = fr.load_registry(json.dumps(doc))
    with db.transaction():  # the fixture's connection is autocommit
        repo.lock_factor_registry(db)
        plan = fr.plan_sync(parsed, repo.factor_registry_state(db))
        assert not plan.refusals
        repo.apply_factor_registry_sync(db, plan)


@pytest.fixture()
def store(tmp_path) -> Store:
    return Store(tmp_path / "store")


@pytest.fixture()
def load(fdb, migrated_dsn, store):
    def run(where, dry_run=False):
        path = where if isinstance(where, Path) else FIXTURES / where
        return loader.load_artifact(migrated_dsn, store, path, dry_run=dry_run)

    return run


def _count(db, table: str) -> int:
    return db.fetchval(f"SELECT count(*) FROM {table}")


def _state(db) -> dict:
    tables = [t.strip() for t in FACTOR_TABLES.split(",")]
    return {t: _count(db, t) for t in tables}


def _copy(tmp_path: Path, name: str) -> Path:
    target = tmp_path / "artifacts" / name
    shutil.copytree(FIXTURES / name, target)
    return target


def _rewrite(art: Path, rel: str, table) -> None:
    """Replace one file of an artifact and make its manifest vouch for it."""
    path = art / rel
    pq.write_table(table, path, compression="zstd")
    manifest = json.loads((art / "manifest.json").read_text())
    for out in manifest["outputs"]:
        if out["path"] == rel:
            out["sha256"] = fa.sha256_file(path)
            out["row_count"] = table.num_rows
            out["columns"] = [
                {"name": f.name, "type": str(f.type)} for f in table.schema
            ]
    (art / "manifest.json").write_text(json.dumps(manifest))


# -- loading -------------------------------------------------------------------
def test_fus_runs_load_and_a_second_load_changes_nothing(fdb, load, store):
    _sync(fdb)
    first = load("run1")
    assert (first.status, first.exit_code) == ("loaded", 0)
    assert first.conditions == []
    second = load("run2")
    assert (second.status, second.exit_code) == ("loaded", 0)
    assert second.conditions == []

    state = _state(fdb)
    assert state["factor.run"] == 2
    assert state["factor.partition"] == 4
    assert (
        fdb.fetchval(
            "SELECT count(DISTINCT trade_date) FROM factor.current_run "
            "WHERE model_id IS NOT NULL"
        )
        == 15 + 7  # NYSE sessions: Memorial Day (2020-05-25) is not one
    )
    for p in repo.factor_partitions(fdb):
        published = store.published(p["path"])
        assert fa.sha256_file(published) == p["sha256"]
        assert p["path"].startswith(("descriptor/year=2020/", "exposure/model="))
    assert store.staging_runs() == []

    again = [load("run1"), load("run2")]
    assert [(r.status, r.exit_code) for r in again] == [("already_loaded", 0)] * 2
    assert _state(fdb) == state
    run = fdb.fetchone(
        "SELECT status, ingestion_run_id, fu_git_sha FROM factor.run "
        "WHERE run_id = %s",
        (RUN1,),
    )
    assert run["status"] == "promoted" and run["ingestion_run_id"] is not None
    assert run["fu_git_sha"].startswith("7d93069")


def test_every_factor_check_passes_on_what_was_loaded(fdb, load, store):
    _sync(fdb)
    load("run1")
    load("run2")
    out = dq.run_factor_checks(fdb, str(store.root))
    assert list(out) == list(dq.FACTOR_CHECKS)
    assert set(out.values()) == {0}
    assert _count(fdb, "ops.data_quality_flag") == 0


def test_a_dry_run_writes_nothing(fdb, load, store):
    _sync(fdb)
    result = load("run1", dry_run=True)
    assert (result.status, result.exit_code) == ("dry_run", 0)
    assert _count(fdb, "factor.run") == 0
    assert _count(fdb, "ops.ingestion_run") == 0
    assert not store.root.exists()


# -- what is refused, with nothing staged --------------------------------------------
def test_the_same_run_from_a_different_manifest_is_refused(fdb, load, tmp_path):
    _sync(fdb)
    load("run1")
    art = _copy(tmp_path, "run1")
    manifest = json.loads((art / "manifest.json").read_text())
    manifest["host"] = "elsewhere"
    (art / "manifest.json").write_text(json.dumps(manifest))
    result = load(art)
    assert (result.status, result.exit_code) == ("invalid", 3)
    assert "a different manifest" in result.message


def test_a_tampered_file_is_refused_before_anything_is_staged(
    fdb, load, store, tmp_path
):
    _sync(fdb)
    art = _copy(tmp_path, "run1")
    target = next((art / "exposure").rglob("*.parquet"))
    data = bytearray(target.read_bytes())
    data[100] ^= 0x01
    target.write_bytes(bytes(data))
    result = load(art)
    assert (result.status, result.exit_code) == ("invalid", 3)
    assert "sha256" in result.message
    assert _count(fdb, "factor.run") == 0 and not store.root.exists()


def _empty(art: Path, rel: str) -> None:
    """Empty one small file, its manifest range the run's: what fu writes for a
    dataset with nothing to give in the run's range."""
    table = pq.read_table(art / rel).slice(0, 0)
    _rewrite(art, rel, table)
    manifest = json.loads((art / "manifest.json").read_text())
    for out in manifest["outputs"]:
        if out["path"] == rel:
            out["date_from"], out["date_to"] = (
                manifest["date_from"],
                manifest["date_to"],
            )
    (art / "manifest.json").write_text(json.dumps(manifest))


def test_a_run_that_starts_the_model_loads_without_a_covariance(
    fdb, load, store, tmp_path
):
    # fu's first matrix needs factor_cov_min_sessions (252) sessions of factor
    # returns, so the run that starts a model (us_equity_v1's 1999) has none.
    _sync(fdb)
    art = _copy(tmp_path, "run1")
    _empty(art, "factor_covariance.parquet")
    result = load(art)
    assert (result.status, result.exit_code) == ("loaded", 0), result.message
    assert _count(fdb, "factor.factor_covariance") == 0
    assert _count(fdb, "factor.factor_return") > 0
    assert _count(fdb, "factor.regression_stat") > 0


@pytest.mark.parametrize("rel", ["regression_stat.parquet", "factor_return.parquet"])
def test_any_other_small_file_without_rows_is_refused(fdb, load, tmp_path, rel):
    _sync(fdb)
    art = _copy(tmp_path, "run1")
    _empty(art, rel)
    result = load(art)
    assert (result.status, result.exit_code) == ("invalid", 3)
    assert f"{rel}: no dated rows" in result.message
    assert _count(fdb, "factor.run") == 0


def test_the_registry_decides_which_runs_load(fdb, load, tmp_path):
    unknown = load("run1")
    assert unknown.exit_code == 3 and "not in the registry" in unknown.message

    _sync(fdb)
    art = _copy(tmp_path, "run1")
    manifest = json.loads((art / "manifest.json").read_text())
    manifest["model"]["config_hash"] = "0" * 64
    (art / "manifest.json").write_text(json.dumps(manifest))
    result = load(art)
    assert result.exit_code == 3 and "config_hash" in result.message

    # A draft model's research runs load; a backfill of it does not.
    draft = load("run2b")
    assert draft.exit_code == 3 and "draft" in draft.message


def test_the_transformed_columns_are_the_models(fdb, load, tmp_path):
    _sync(fdb)
    art = _copy(tmp_path, "run1")
    rel = next(o.path for o in fa.open_artifact(art).outputs if o.dataset == "exposure")
    table = pq.read_table(art / rel).drop_columns(["residual_volatility__transformed"])
    _rewrite(art, rel, table)
    fa.open_artifact(art)  # the contract alone does not know the model's rule
    result = load(art)
    assert result.exit_code == 3
    assert "transformed columns" in result.message


def _descriptor_file(art: Path) -> str:
    return next(
        o.path for o in fa.open_artifact(art).outputs if o.dataset == "descriptor"
    )


def test_a_descriptor_no_registered_model_names_is_refused(fdb, load, tmp_path):
    """A research descriptor fu stored beside the model's own would otherwise be
    loaded with no definition behind it (R6)."""
    import pyarrow as pa

    _sync(fdb)
    art = _copy(tmp_path, "run1")
    rel = _descriptor_file(art)
    table = pq.read_table(art / rel)
    table = table.append_column(
        "my_research_signal", pa.array([0.5] * table.num_rows, pa.float32())
    )
    _rewrite(art, rel, table)
    fa.open_artifact(art)  # the contract alone does not know the registry
    before = _state(fdb)
    result = load(art)
    assert (result.status, result.exit_code) == ("invalid", 3)
    assert "'my_research_signal' is not one model" in result.message
    assert _state(fdb) == before


def test_a_descriptor_stored_wider_than_float32_is_refused(fdb, load, tmp_path):
    import pyarrow as pa

    _sync(fdb)
    art = _copy(tmp_path, "run1")
    rel = _descriptor_file(art)
    table = pq.read_table(art / rel)
    i = table.schema.get_field_index("beta")
    table = table.set_column(i, "beta", table.column("beta").cast(pa.float64()))
    _rewrite(art, rel, table)
    result = load(art)
    assert result.exit_code == 3
    assert "'beta' is double" in result.message


def test_a_model_may_name_a_descriptor_its_run_does_not_store(fdb):
    """nonlinear_size is weighted on size_cubed, which fu derives and does not
    store: the check is a subset, so fu's own runs (loaded above) pass."""
    _sync(fdb)
    model = repo.factor_model_by_label(fdb, "us_equity_v1", "1")
    codes = repo.factor_descriptor_codes(fdb, model["model_id"])
    assert "size_cubed" in codes and "beta" in codes
    assert repo.factor_descriptor_codes(fdb) == codes


def test_every_date_is_a_session(fdb, load):
    _sync(fdb)
    fdb.execute(
        "DELETE FROM ref.trading_calendar WHERE exchange_code = 'NYSE' "
        "AND trade_date = '2020-05-27'"
    )
    result = load("run1")
    assert result.exit_code == 3 and "2020-05-27" in result.message


# -- atomicity: a failure at each step leaves nothing visible --------------------------
def test_a_failure_while_staging_promotes_nothing(fdb, load, store, monkeypatch):
    _sync(fdb)
    real = Store.stage

    def stage(self, run_id, files):
        files = list(files)
        real(self, run_id, files[:1])
        raise StoreError("disk full")

    monkeypatch.setattr(Store, "stage", stage)
    result = load("run1")
    assert (result.status, result.exit_code) == ("error", 1)
    assert _count(fdb, "factor.run") == 0
    assert store.published_files() == set()
    failed = fdb.fetchone("SELECT status FROM ops.ingestion_run")
    assert failed["status"] == "failed"
    # What staging left is for verify --repair to remove.
    assert loader.verify_store(fdb, store).problems == [
        {"problem": "staging_leftover", "run_id": RUN1}
    ]
    loader.verify_store(fdb, store, repair=True)
    assert store.staging_runs() == []


def test_a_failure_while_checking_promotes_nothing(fdb, load, store, monkeypatch):
    _sync(fdb)
    error = fc.Condition(
        "factor_standardization",
        "error",
        {"run_id": RUN1, "date": "2020-05-20"},
        {"sd": 1.5},
    )
    monkeypatch.setattr(fc, "run_checks", lambda data: [error])
    result = load("run1")
    assert (result.status, result.exit_code) == ("dq_failed", 4)
    assert result.conditions[0]["check"] == "factor_standardization"
    assert _count(fdb, "factor.run") == 0 and not store.root.exists()
    run = fdb.fetchone("SELECT status, params FROM ops.ingestion_run")
    assert run["status"] == "failed"
    assert run["params"]["conditions"][0]["check"] == "factor_standardization"


def test_a_failure_while_promoting_rolls_back_every_table(
    fdb, load, store, monkeypatch
):
    _sync(fdb)
    real = repo.promote_factor_run

    def promote(db, **kw):
        real(db, **kw)  # every write of step 4, then the failure
        raise RuntimeError("connection lost")

    monkeypatch.setattr(repo, "promote_factor_run", promote)
    with pytest.raises(RuntimeError):
        load("run1")
    state = _state(fdb)
    assert {
        k: v
        for k, v in state.items()
        if k
        not in (
            "factor.factor_def",
            "factor.model_def",
            "factor.model_factor",
            "factor.index_def",
        )
    } == {
        k: 0
        for k in state
        if k
        not in (
            "factor.factor_def",
            "factor.model_def",
            "factor.model_factor",
            "factor.index_def",
        )
    }
    assert store.published_files() == set() and store.staging_runs() == []


def test_a_crash_between_commit_and_rename_is_finished_by_verify(
    fdb, load, store, monkeypatch
):
    _sync(fdb)

    def publish(self, run_id, rel, sha256):
        raise StoreError("killed")

    with monkeypatch.context() as m:
        m.setattr(Store, "publish", publish)
        result = load("run1")
    assert (result.status, result.exit_code) == ("error", 1)
    assert "verify --repair" in result.message
    # Committed: the run is recorded, its files are registered, still in staging.
    assert _count(fdb, "factor.run") == 1
    report = loader.verify_store(fdb, store)
    assert {p["problem"] for p in report.problems} == {"unfinished_rename"}
    assert report.exit_code == 4

    repaired = loader.verify_store(fdb, store, repair=True)
    assert len(repaired.repaired) == 2 and repaired.problems == []
    assert loader.verify_store(fdb, store).problems == []
    assert store.staging_runs() == []
    assert load("run1").status == "already_loaded"


def test_loading_the_run_again_finishes_its_renames(fdb, load, store, monkeypatch):
    _sync(fdb)
    with monkeypatch.context() as m:
        m.setattr(
            Store,
            "publish",
            lambda self, run_id, rel, sha: (_ for _ in ()).throw(StoreError("x")),
        )
        load("run1")
    again = load("run1")
    assert (again.status, again.published) == ("already_loaded", 2)
    assert loader.verify_store(fdb, store).problems == []


# -- supersession and retention ---------------------------------------------------------
def test_a_recomputed_range_supersedes_and_is_pruned_after_30_days(
    fdb, load, store, tmp_path
):
    _sync(fdb, status="published")
    for name in ("run1", "run2", "run2b"):
        assert load(name).exit_code == 0
    runs = {r["run_id"]: r for r in repo.factor_runs(fdb)}
    assert runs[RUN2]["status"] == "superseded"
    assert runs[RUN2B]["status"] == "promoted" and runs[RUN1]["status"] == "promoted"
    assert (
        fdb.fetchval(
            "SELECT count(*) FROM factor.factor_return WHERE run_id = %s", (RUN2,)
        )
        == 0
    )
    current = fdb.fetchval(
        "SELECT array_agg(DISTINCT run_id::text) FROM factor.current_run "
        "WHERE trade_date >= '2020-06-08'"
    )
    assert current == [RUN2B]

    # The nightly prune keeps a superseded run's files for 30 days.
    soon = loader.verify_store(fdb, store, prune_superseded=True)
    assert soon.pruned == []
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=31)
    artifacts = tmp_path / "artifacts"
    old = shutil.copytree(FIXTURES / "run1", artifacts / RUN1)
    stamp = (later - dt.timedelta(days=40)).timestamp()
    os.utime(old / "manifest.json", (stamp, stamp))
    report = loader.verify_store(
        fdb,
        store,
        prune_superseded=True,
        now=later,
        artifact_dir=artifacts,
        artifact_retention_days=30,
    )
    fdb.commit()
    pruned_runs = {p["run_id"] for p in report.pruned}
    assert pruned_runs == {RUN2, RUN1}  # run2's two files, and run1's artifact
    assert not old.exists()
    assert (
        fdb.fetchval("SELECT count(*) FROM factor.partition WHERE run_id = %s", (RUN2,))
        == 0
    )
    assert (
        fdb.fetchval("SELECT count(*) FROM factor.run WHERE run_id = %s", (RUN2,)) == 1
    )
    assert loader.verify_store(fdb, store).problems == []


# -- the stored checks trip ---------------------------------------------------------------
def test_the_store_register_check_trips_on_a_missing_file(fdb, load, store):
    _sync(fdb)
    load("run1")
    victim = repo.factor_partitions(fdb)[0]["path"]
    store.published(victim).unlink()
    out = dq.run_factor_checks(fdb, str(store.root))
    assert out["factor_store_register"] == 1
    flag = fdb.fetchone(
        "SELECT severity, record_key FROM ops.data_quality_flag "
        "WHERE check_name = 'factor_store_register'"
    )
    assert flag["severity"] == "error"
    assert flag["record_key"] == {"problem": "missing", "path": victim, "run_id": RUN1}
    # Once per open condition.
    assert dq.run_factor_checks(fdb, str(store.root))["factor_store_register"] == 0


def test_the_run_gap_check_trips_on_a_production_session_without_a_run(
    fdb, load, store
):
    _sync(fdb, status="published")
    load("run1")
    load("run2")
    loader.promote_model_version(fdb, "us_equity_v1", "1", dry_run=False)
    fdb.execute(
        "DELETE FROM factor.current_run WHERE model_id IS NOT NULL "
        "AND trade_date = '2020-06-01'"
    )
    out = dq.run_factor_checks(fdb, str(store.root))
    assert out["factor_run_gap"] == 1


def test_the_nightly_judges_a_models_stored_series(fdb, load, store):
    _sync(fdb)
    load("run1")
    fdb.execute(
        "UPDATE factor.index_level SET level = level * 1.01 "
        "WHERE trade_date = '2020-05-27'"
    )
    out = dq.run_factor_checks(fdb, str(store.root))
    assert out["factor_index_consistency"] > 0
    key = fdb.fetchval(
        "SELECT record_key FROM ops.data_quality_flag "
        "WHERE check_name = 'factor_index_consistency' LIMIT 1"
    )
    assert key["model"] == "us_equity_v1.1"


# -- model versions -------------------------------------------------------------------------
def _flag(check: str, key: dict) -> dict:
    return {"check": check, "severity": "warn", "key": key, "detail": {}}


def _accept_all(db) -> None:
    db.execute(
        "UPDATE ops.data_quality_flag SET resolved_at = now(), accepted_at = now() "
        "WHERE check_name LIKE 'factor_%%' AND resolved_at IS NULL"
    )


def test_an_accepted_condition_stays_closed_and_a_later_hole_is_new(fdb):
    fdb.execute("DELETE FROM ops.data_quality_flag WHERE table_name = 'factor.run'")
    key = {"model": "m.1", "security_id": "7", "last_missing": "2020-03-04"}
    assert repo.write_factor_flags(fdb, [_flag("factor_coverage", key)]) == 1
    assert repo.write_factor_flags(fdb, [_flag("factor_coverage", key)]) == 0
    _accept_all(fdb)
    assert repo.write_factor_flags(fdb, [_flag("factor_coverage", key)]) == 0
    later = dict(key, last_missing="2020-04-01")
    assert repo.write_factor_flags(fdb, [_flag("factor_coverage", later)]) == 1


@pytest.mark.parametrize("accepted", [True, False])
def test_a_flag_keyed_on_the_old_span_answers_inside_it_only(fdb, accepted):
    """The keys the nightly wrote before 3.90.1: with the span, and no
    ``last_missing``."""
    fdb.execute("DELETE FROM ops.data_quality_flag WHERE table_name = 'factor.run'")
    span = {"model": "m.1", "from": "2020-01-02", "to": "2020-03-31"}
    old = [
        _flag("factor_coverage", dict(span, security_id="7")),
        _flag("factor_return_outlier", dict(span, date="2020-03-09", factor="beta")),
    ]
    assert repo.write_factor_flags(fdb, old) == 2
    if accepted:
        _accept_all(fdb)

    def hole(sid: str, last: str, model: str = "m.1") -> dict:
        return _flag(
            "factor_coverage",
            {"model": model, "security_id": sid, "last_missing": last},
        )

    def outlier(day: str, factor: str) -> dict:
        return _flag(
            "factor_return_outlier", {"model": "m.1", "date": day, "factor": factor}
        )

    same = [hole("7", "2020-03-04"), outlier("2020-03-09", "beta")]
    assert repo.write_factor_flags(fdb, same) == 0
    new = [
        hole("7", "2020-04-01"),  # after the span judged then
        hole("8", "2020-03-04"),  # another security
        hole("7", "2020-03-04", model="m.2"),  # another model
        outlier("2020-03-10", "beta"),
        outlier("2020-03-09", "size"),
    ]
    assert repo.write_factor_flags(fdb, new) == 5


def test_a_resolved_flag_on_the_old_span_does_not_answer(fdb):
    fdb.execute("DELETE FROM ops.data_quality_flag WHERE table_name = 'factor.run'")
    old = {"model": "m.1", "from": "2020-01-02", "to": "2020-03-31", "security_id": "7"}
    repo.write_factor_flags(fdb, [_flag("factor_coverage", old)])
    fdb.execute(
        "UPDATE ops.data_quality_flag SET resolved_at = now() "
        "WHERE table_name = 'factor.run'"
    )
    now = {"model": "m.1", "security_id": "7", "last_missing": "2020-03-04"}
    assert repo.write_factor_flags(fdb, [_flag("factor_coverage", now)]) == 1


def test_promote_and_purge_follow_the_retention_rule(fdb, load, store):
    _sync(fdb)
    with pytest.raises(loader.VersionRefused, match="draft"):
        loader.promote_model_version(fdb, "us_equity_v1", "1", dry_run=True)
    fdb.execute(
        "UPDATE factor.model_def SET status = 'published', " "published_at = now()"
    )
    with pytest.raises(loader.VersionRefused, match="no loaded run"):
        loader.promote_model_version(fdb, "us_equity_v1", "1", dry_run=True)
    load("run1")

    plan = loader.purge_model_version(fdb, store, "us_equity_v1", "1", dry_run=True)
    assert len(plan["files"]) == 1 and plan["rows"] > 0
    assert all(store.published(p).exists() for p in plan["files"])

    out = loader.promote_model_version(fdb, "us_equity_v1", "1", dry_run=False)
    assert out["changed"] and out["demoted"] == []
    with pytest.raises(loader.VersionRefused, match="production"):
        loader.purge_model_version(fdb, store, "us_equity_v1", "1", dry_run=True)

    # The version before production is kept too.
    fdb.execute("UPDATE factor.model_def SET status = 'superseded'")
    with pytest.raises(loader.VersionRefused, match="before production"):
        loader.purge_model_version(fdb, store, "us_equity_v1", "1", dry_run=True)

    # Neither: purged, files and register rows, the run record kept.
    fdb.execute("UPDATE factor.model_def SET status = 'published'")
    done = loader.purge_model_version(fdb, store, "us_equity_v1", "1", dry_run=False)
    assert not any(store.published(p).exists() for p in done["files"])
    assert (
        fdb.fetchval("SELECT count(*) FROM factor.partition WHERE dataset = 'exposure'")
        == 0
    )
    assert _count(fdb, "factor.run") == 1


# -- the commands -------------------------------------------------------------------------
@pytest.fixture()
def invoke(fdb, migrated_dsn, store, tmp_path):
    config = types.SimpleNamespace(
        dsn=migrated_dsn,
        factor_store_dir=str(store.root),
        factor_artifact_dir=str(tmp_path / "artifacts"),
        factor_artifact_retention_days=30,
    )

    def run(command, *args):
        return CliRunner().invoke(command, list(args), obj={"config": config})

    return run


def test_the_commands_exit_with_fus_codes(fdb, invoke, store, tmp_path):
    _sync(fdb)
    loaded = invoke(cli.factor_load, str(FIXTURES / "run1"), "--json")
    assert loaded.exit_code == 0, loaded.output
    assert json.loads(loaded.output)["status"] == "loaded"
    assert invoke(cli.factor_load, str(FIXTURES / "run1")).exit_code == 0

    art = _copy(tmp_path, "run2")
    (art / "stray.parquet").write_bytes(b"x")
    assert invoke(cli.factor_load, str(art)).exit_code == 3

    runs = invoke(cli.factor_runs, "--json")
    assert [r["run_id"] for r in json.loads(runs.output)] == [RUN1]

    assert invoke(cli.factor_verify).exit_code == 0
    store.published(repo.factor_partitions(fdb)[0]["path"]).unlink()
    assert invoke(cli.factor_verify, "--json").exit_code == 4

    no_flag = invoke(cli.factor_promote, "--model", "us_equity_v1", "--version", "1")
    assert no_flag.exit_code == 2


def test_a_backfilled_manifest_keeps_fus_state_block(fdb, load):
    _sync(fdb)
    load("run1")
    load("run2")
    inputs = fdb.fetchval("SELECT inputs FROM factor.run WHERE run_id = %s", (RUN2,))
    assert any(block["read"] == "fu_state" for block in inputs)
    manifest = json.loads((FIXTURES / "run2" / "manifest.json").read_text())
    stored = fdb.fetchval("SELECT manifest FROM factor.run WHERE run_id = %s", (RUN2,))
    assert stored == copy.deepcopy(manifest)


def test_a_continuing_runs_first_session_is_judged_against_the_stored_day(
    fdb, load, tmp_path
):
    """The first regression of a run uses the industries of the day before it,
    which only the store holds: the check reads them there rather than skipping."""
    _sync(fdb)
    load("run1")
    art = _copy(tmp_path, "run2")
    table = pq.read_table(art / "factor_return.parquet").to_pandas()
    at = (table["date"] == dt.date(2020, 6, 8)) & (table["factor_code"] == "ind_alpha")
    table.loc[at, "factor_return"] += 1e-4
    import pyarrow as pa

    _rewrite(
        art,
        "factor_return.parquet",
        pa.Table.from_pandas(
            table,
            preserve_index=False,
            schema=pq.read_schema(art / "factor_return.parquet"),
        ),
    )
    result = load(art)
    assert result.exit_code == 4
    found = {(c["check"], c["key"].get("date")) for c in result.conditions}
    assert ("factor_industry_constraint", "2020-06-08") in found
