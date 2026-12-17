"""`fafnir forecast promote|purge`, retention and the backup mirror against
PostgreSQL (VM-A7 A7.2, fafnir#362; ADR 0038 §5 and §6).

Integration tests (need FAFNIR_TEST_DSN), on norn's golden artifacts as
test_forecast_load.py loads them. What is tested is what would lose data or serve
the wrong version silently: a purge or a prune that takes a file the retention rule
keeps, or a Postgres row; a promotion without its evidence; a backup copy that
deletes what it exists to bring back, or keeps what it was told to drop.
"""

from __future__ import annotations

import datetime as dt
import json
import types
from test.fafnir import forecast_artifact_fixture as F
from test.fafnir.test_forecast_load import (  # noqa: F401  (fixtures)
    _evening,
    _run,
    _sync,
    fdb,
    load,
    store,
)

import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.db import repository as repo
from fafnir.forecast.store import Store
from fafnir.ingest import forecasts as loader

pytestmark = pytest.mark.integration

FEB_10 = dt.date(2025, 2, 10)
FEB_12 = dt.date(2025, 2, 12)
CHALLENGERS = ("sec_vol_garch_t", "sec_vol_gjr_skewt", "sec_vol_har_rv")


def _model_id(db, version: str = "1", name: str = "golden_vol") -> int:
    return db.fetchval(
        "SELECT model_id FROM forecast.model_def WHERE name = %s AND version = %s",
        (name, version),
    )


def _add_version(
    db,
    version: str,
    *,
    name: str = "golden_vol",
    family: str = "volatility",
    status: str = "published",
    with_run: bool = True,
) -> int:
    """Another version of the golden model (same series), registered as norn's
    sync would leave it, with a copy of the golden run as its loaded run."""
    src = _model_id(db)
    model_id = db.fetchval(
        """
        INSERT INTO forecast.model_def
            (name, version, model_family, config, config_hash, start_date, status,
             published_at)
        SELECT %(name)s, %(version)s, %(family)s, config,
               encode(sha256(convert_to(%(name)s || %(version)s, 'UTF8')), 'hex'),
               start_date, 'draft', NULL
          FROM forecast.model_def WHERE model_id = %(src)s
        RETURNING model_id
        """,
        {"name": name, "version": version, "family": family, "src": src},
    )
    if family != "cma":
        db.execute(
            """
            INSERT INTO forecast.model_series
                (model_id, series_id, position, role, definition_version)
            SELECT %s, series_id, position, role, definition_version
              FROM forecast.model_series WHERE model_id = %s
            """,
            (model_id, src),
        )
    if status != "draft":  # series are frozen once the version leaves draft
        db.execute(
            "UPDATE forecast.model_def SET status = %s, published_at = now() "
            "WHERE model_id = %s",
            (status, model_id),
        )
    if with_run:
        _copy_run(db, model_id)
    return model_id


def _copy_run(db, model_id: int, run_type: str = "backfill") -> str:
    assert _run(db, F.MODEL_RUN), "load golden_vol.1 first"
    return db.fetchval(
        """
        INSERT INTO forecast.run
            (run_id, model_id, run_type, claimed_provenance, provenance, date_from,
             date_to, norn_version, norn_git_sha, arch_version, config_hash, inputs,
             manifest, artifact_sha256, row_counts, status, host, started_at,
             finished_at, loaded_at)
        SELECT gen_random_uuid(), m.model_id, %s, 'backfilled', 'backfilled',
               r.date_from, r.date_to, r.norn_version, r.norn_git_sha,
               r.arch_version, m.config_hash, r.inputs, r.manifest,
               r.artifact_sha256, r.row_counts, 'promoted', r.host, r.started_at,
               r.finished_at, r.loaded_at
          FROM forecast.run r, forecast.model_def m
         WHERE r.run_id = %s AND m.model_id = %s
        RETURNING run_id::text
        """,
        (run_type, F.MODEL_RUN, model_id),
    )


def _score(db, run_id: str, model_id: int, codes=CHALLENGERS) -> None:
    """Accuracy rows that make ``run_id`` the evaluation report of ``codes``."""
    for code in codes:
        db.execute(
            """
            INSERT INTO forecast.accuracy
                (model_id, series_id, horizon_sessions, level, origin_month, measure,
                 provenance, value, n, n_pending, n_refused, n_flagged_input,
                 complete_through, run_id, computed_at)
            SELECT %s, series_id, 21, 'security', DATE '2025-01-01', 'qlike',
                   'backfilled', 0.5, 100, 0, 0, 0, DATE '2025-01-31', %s, now()
              FROM forecast.series_def WHERE code = %s
            """,
            (model_id, run_id, code),
        )


def _status(db, model_id: int) -> str:
    return db.fetchval(
        "SELECT status FROM forecast.model_def WHERE model_id = %s", (model_id,)
    )


def _set_status(db, model_id: int, status: str, promoted: dt.datetime) -> None:
    db.execute(
        "UPDATE forecast.model_def SET status = %s, promoted_at = %s "
        "WHERE model_id = %s",
        (status, promoted, model_id),
    )


def _evidence(db) -> list[dict]:
    return [
        r["params"]
        for r in db.fetchall(
            "SELECT params FROM ops.ingestion_run WHERE endpoint = 'forecast_promote' "
            "ORDER BY ingestion_run_id"
        )
    ]


def _promote(db, version, **kw):
    kw.setdefault("dry_run", False)
    with db.transaction():
        return loader.promote_model_version(db, "golden_vol", version, **kw)


def _purge(db, store, version, dry_run=False, name="golden_vol"):  # noqa: F811
    with db.transaction():
        return loader.purge_model_version(db, store, name, version, dry_run=dry_run)


@pytest.fixture()
def clean_evidence(fdb):  # noqa: F811
    yield
    fdb.execute("DELETE FROM ops.ingestion_run WHERE endpoint = 'forecast_promote'")


# -- promote ------------------------------------------------------------------------
def test_promote_refuses_a_challenger_without_its_evaluation_report(
    fdb, load, clean_evidence  # noqa: F811
):
    _sync(fdb)
    assert load("golden_vol.1").status == "loaded"
    v1 = _model_id(fdb)
    with pytest.raises(loader.VersionRefused, match="missing: sec_vol_garch_t"):
        _promote(fdb, "1")
    with pytest.raises(
        loader.VersionRefused, match="no challenger series sec_vol_ewma"
    ):
        _promote(fdb, "1", evaluations={"sec_vol_ewma": F.MODEL_RUN})
    evaluations = {c: F.MODEL_RUN for c in CHALLENGERS}
    with pytest.raises(loader.VersionRefused, match="stored no accuracy"):
        _promote(fdb, "1", evaluations=evaluations)
    _score(fdb, F.MODEL_RUN, v1, CHALLENGERS[:2])
    with pytest.raises(loader.VersionRefused, match="sec_vol_har_rv"):
        _promote(fdb, "1", evaluations=evaluations)
    assert _status(fdb, v1) == "published" and _evidence(fdb) == []

    _score(fdb, F.MODEL_RUN, v1, CHALLENGERS[2:])
    dry = _promote(fdb, "1", evaluations=evaluations, dry_run=True)
    assert (dry["changed"], dry["demoted"]) == (True, [])
    assert _status(fdb, v1) == "published"
    out = _promote(fdb, "1", evaluations=evaluations, now=_evening(FEB_10))
    assert (out["changed"], out["demoted"]) == (True, [])
    assert _status(fdb, v1) == "production"
    [params] = _evidence(fdb)
    assert params["model"] == "golden_vol@1"
    assert params["evaluations"] == evaluations
    again = _promote(fdb, "1")
    assert again["changed"] is False and len(_evidence(fdb)) == 1


def test_promote_supersedes_the_previous_production_version(
    fdb, load, clean_evidence  # noqa: F811
):
    _sync(fdb)
    load("golden_vol.1")
    v1 = _model_id(fdb)
    _set_status(fdb, v1, "production", _evening(FEB_10))
    v2 = _add_version(fdb, "2")
    evaluation = _copy_run(fdb, v2, run_type="research")
    _score(fdb, evaluation, v2)
    out = _promote(
        fdb,
        "2",
        evaluations={c: evaluation for c in CHALLENGERS},
        now=_evening(FEB_12),
    )
    assert out["demoted"] == ["1"]
    assert (_status(fdb, v1), _status(fdb, v2)) == ("superseded", "production")
    assert _evidence(fdb)[0]["superseded"] == ["1"]
    # The previous version's evaluation does not stand for the new one's.
    _add_version(fdb, "3")
    with pytest.raises(loader.VersionRefused, match="stored no accuracy"):
        _promote(fdb, "3", evaluations={c: evaluation for c in CHALLENGERS})


def test_promote_refuses_a_draft_a_version_without_a_run_and_an_unknown_one(
    fdb, load  # noqa: F811
):
    _sync(fdb)
    load("golden_vol.1")
    _add_version(fdb, "2", status="draft")
    _add_version(fdb, "3", with_run=False)
    with pytest.raises(loader.VersionRefused, match="draft"):
        _promote(fdb, "2")
    with pytest.raises(loader.VersionRefused, match="no loaded daily or backfill"):
        _promote(fdb, "3")
    with pytest.raises(loader.VersionRefused, match="not in the registry"):
        _promote(fdb, "9")


def test_a_research_run_alone_does_not_qualify_a_version(fdb, load):  # noqa: F811
    _sync(fdb)
    load("golden_vol.1")
    v2 = _add_version(fdb, "2", with_run=False)
    _copy_run(fdb, v2, run_type="research")
    with pytest.raises(loader.VersionRefused, match="no loaded daily or backfill"):
        _promote(fdb, "2")


def test_a_cma_needs_the_owners_review(fdb, load, clean_evidence):  # noqa: F811
    _sync(fdb)
    load("golden_vol.1")
    _add_version(fdb, "1", name="golden_cma", family="cma")
    with fdb.transaction():
        with pytest.raises(loader.VersionRefused, match="owner's recorded review"):
            loader.promote_model_version(fdb, "golden_cma", "1", dry_run=False)
    with fdb.transaction():
        out = loader.promote_model_version(
            fdb, "golden_cma", "1", owner_review="  R.T., memo 12  ", dry_run=False
        )
    assert out["evidence"] == {"owner_review": "R.T., memo 12"}
    assert _evidence(fdb)[0]["owner_review"] == "R.T., memo 12"


# -- purge --------------------------------------------------------------------------
def _versions_around(fdb):  # noqa: F811
    """golden_vol@1 (loaded, files) older than the prior @2 and production @3."""
    v1 = _model_id(fdb)
    v2 = _add_version(fdb, "2")
    v3 = _add_version(fdb, "3")
    _set_status(fdb, v1, "superseded", _evening(dt.date(2025, 2, 3)))
    _set_status(fdb, v2, "superseded", _evening(dt.date(2025, 2, 5)))
    _set_status(fdb, v3, "production", _evening(dt.date(2025, 2, 7)))
    return v1, v2, v3


def test_purge_keeps_production_and_the_prior_version(fdb, load, store):  # noqa: F811
    _sync(fdb)
    load("golden_vol.1")
    _versions_around(fdb)
    with pytest.raises(loader.VersionRefused, match="production"):
        _purge(fdb, store, "3")
    with pytest.raises(loader.VersionRefused, match="version before production"):
        _purge(fdb, store, "2")


def test_purge_removes_the_files_and_keeps_every_row(fdb, load, store):  # noqa: F811
    _sync(fdb)
    load("golden_vol.1")
    load("realized")
    v1, _, _ = _versions_around(fdb)
    # Ten of the origins were live: the dry run says what a purge takes for good.
    fdb.execute(
        """
        UPDATE forecast.designated_run SET provenance = 'live'
         WHERE model_id = %s AND origin_date IN (
             SELECT origin_date FROM forecast.designated_run WHERE model_id = %s
              ORDER BY origin_date DESC LIMIT 10)
        """,
        (v1, v1),
    )
    tables = ("forecast.run", "forecast.designated_run", "forecast.partition")
    before = {t: fdb.fetchval(f"SELECT count(*) FROM {t}") for t in tables}
    files = store.published_files()

    dry = _purge(fdb, store, "1", dry_run=True)
    assert len(dry["files"]) == 6 and dry["live_origins"] == 10
    assert dry["live_to"] == F.origins()[-1]
    assert store.published_files() == files

    out = _purge(fdb, store, "1")
    assert sorted(out["files"]) == sorted(dry["files"])
    assert store.published_files() == files - set(out["files"])
    assert {t: fdb.fetchval(f"SELECT count(*) FROM {t}") for t in tables} == before
    rows = repo.forecast_partitions(fdb, v1)
    assert all(r["removed_at"] is not None and not r["is_current"] for r in rows)
    assert _run(fdb, F.MODEL_RUN)["status"] == "promoted"
    assert loader.verify_store(fdb, store).problems == []
    # The realized set belongs to no version and stays.
    assert all(
        r["removed_at"] is None
        for r in repo.forecast_partitions(fdb)
        if r["model_id"] is None
    )
    assert _purge(fdb, store, "1")["files"] == []


def test_verify_repair_finishes_a_purge_a_crash_left(
    fdb, load, store, monkeypatch  # noqa: F811
):
    _sync(fdb)
    load("golden_vol.1")
    _versions_around(fdb)
    monkeypatch.setattr(Store, "remove", lambda self, rel: False)
    _purge(fdb, store, "1")
    monkeypatch.undo()
    problems = loader.verify_store(fdb, store).problems
    assert {p["problem"] for p in problems} == {"removed_but_present"}
    repaired = loader.verify_store(fdb, store, repair=True)
    assert len(repaired.repaired) == 6
    assert loader.verify_store(fdb, store).problems == []


# -- retention ----------------------------------------------------------------------
def _superseded_run(fdb, load, tmp_path):  # noqa: F811
    """The golden run superseded by a whole later backfill on 12 February."""
    _sync(fdb)
    assert load("golden_vol.1", now=_evening(FEB_10)).status == "loaded"
    later = F.variant(tmp_path / "artifacts")
    assert load(later, now=_evening(FEB_12)).superseded == [F.MODEL_RUN]
    return later


def test_prune_superseded_removes_files_only_after_the_retention_period(
    fdb, load, store, tmp_path  # noqa: F811
):
    later = _superseded_run(fdb, load, tmp_path)
    golden = {
        r["path"] for r in repo.forecast_partitions(fdb) if r["run_id"] == F.MODEL_RUN
    }
    early = loader.verify_store(
        fdb, store, prune_superseded=True, now=_evening(FEB_12) + dt.timedelta(days=29)
    )
    assert early.pruned == [] and golden <= store.published_files()

    when = _evening(FEB_12) + dt.timedelta(days=31)
    report = loader.verify_store(fdb, store, prune_superseded=True, now=when)
    assert {p["path"] for p in report.pruned} == golden
    assert report.problems == []
    assert not golden & store.published_files()
    rows = [r for r in repo.forecast_partitions(fdb) if r["run_id"] == F.MODEL_RUN]
    assert len(rows) == 6 and {r["removed_at"] for r in rows} == {when}
    assert _run(fdb, F.MODEL_RUN)["status"] == "superseded"
    # The later run is current and untouched.
    assert all(
        store.published(r["path"]).exists()
        for r in repo.forecast_partitions(fdb)
        if r["run_id"] == later.name
    )
    again = loader.verify_store(fdb, store, prune_superseded=True, now=when)
    assert again.pruned == []


def test_prune_superseded_deletes_artifacts_loaded_before_the_retention_period(
    fdb, load, store, tmp_path  # noqa: F811
):
    later = _superseded_run(fdb, load, tmp_path)
    artifacts = tmp_path / "artifacts"
    unloaded = F.variant(artifacts)  # norn wrote it; fafnir never loaded it
    other = artifacts / "notes"
    other.mkdir()
    report = loader.verify_store(
        fdb,
        store,
        prune_superseded=True,
        artifact_dir=artifacts,
        artifact_retention_days=30,
        now=_evening(FEB_12) + dt.timedelta(days=29),
    )
    assert [p for p in report.pruned if "artifact" in p] == []
    # Past the 30 days, but norn score still reads it: its last origin, 2025-01-31,
    # is within score_keep_days (ADR 0038 §5, amended 2026-12-17).
    report = loader.verify_store(
        fdb,
        store,
        prune_superseded=True,
        artifact_dir=artifacts,
        artifact_retention_days=30,
        now=_evening(FEB_12) + dt.timedelta(days=31),
    )
    assert [p for p in report.pruned if "artifact" in p] == [] and later.exists()
    report = loader.verify_store(
        fdb,
        store,
        prune_superseded=True,
        artifact_dir=artifacts,
        artifact_retention_days=30,
        score_keep_days=270,
        now=_evening(dt.date(2025, 1, 31)) + dt.timedelta(days=271),
    )
    assert [p["run_id"] for p in report.pruned if "artifact" in p] == [later.name]
    assert not later.exists() and unloaded.exists() and other.exists()


def test_an_artifact_norn_score_may_still_read_is_kept(
    fdb, load, store, tmp_path  # noqa: F811
):
    """A realized-set run is never read by norn score: the 30 days alone. A model
    run is kept while its last origin is within score_keep_days, and while an open
    pending target's rescoring needs its month or the refits before it."""
    _sync(fdb)
    artifacts = tmp_path / "artifacts"
    model = F.variant(artifacts, run_type="backfill")
    realized = F.variant(artifacts, source="realized")
    assert load(model, now=_evening(FEB_12)).status == "loaded"
    assert load(realized, now=_evening(FEB_12)).status == "loaded"

    def prune(when, keep=270):
        report = loader.verify_store(
            fdb,
            store,
            deep=False,
            prune_superseded=True,
            artifact_dir=artifacts,
            artifact_retention_days=30,
            score_keep_days=keep,
            now=when,
        )
        return [p["run_id"] for p in report.pruned if "artifact" in p]

    assert prune(_evening(FEB_12) + dt.timedelta(days=31)) == [realized.name]
    assert model.exists() and not realized.exists()

    # A delisting in December 2024 whose return fu has not loaded: the month is
    # rescored when it arrives, so the run stays past score_keep_days.
    fdb.execute(
        """
        INSERT INTO forecast.pending_target
               (security_id, origin_date, horizon_sessions, delisting_date, reason,
                run_id)
        VALUES (1006, '2024-12-02', 21, '2024-12-20', 'delisting_return_not_loaded',
                %s)
        """,
        (model.name,),
    )
    late = _evening(dt.date(2025, 1, 31)) + dt.timedelta(days=400)
    assert prune(late) == [] and model.exists()
    fdb.execute("DELETE FROM forecast.pending_target")
    assert prune(late) == [model.name] and not model.exists()


# -- the backup mirror --------------------------------------------------------------
def _mirror(fdb, store, backup, **kw):  # noqa: F811
    return loader.mirror_backup(fdb, store, backup, **kw)


def test_the_mirror_copies_checks_and_reports(fdb, load, store, tmp_path):  # noqa: F811
    _sync(fdb)
    load("golden_vol.1")
    load("realized")
    backup = tmp_path / "backup"
    first = _mirror(fdb, store, backup)
    registered = {r["path"] for r in repo.forecast_partitions(fdb)}
    assert set(first.copied) == registered and first.problems == []
    assert Store(backup).published_files() == registered
    (store.root / ".staging" / "x").mkdir(parents=True)
    second = _mirror(fdb, store, backup)
    assert second.copied == [] and second.checked == 8 and second.problems == []
    assert not (backup / ".staging").exists()

    paths = sorted(registered)
    # A corrupt copy is replaced from the store's good file.
    Store(backup).published(paths[0]).write_bytes(b"corrupt")
    # A file gone from the store is reported, and its copy kept.
    store.published(paths[1]).unlink()
    # A copy nothing ever registered is reported, and kept.
    stray = backup / "security_realized" / "year=2024" / "stray.parquet"
    stray.write_bytes(b"x")
    third = _mirror(fdb, store, backup)
    assert [r["path"] for r in third.repaired] == [paths[0]]
    assert {(p["problem"], p["path"]) for p in third.problems} == {
        ("missing_from_store", paths[1]),
        ("unregistered_copy", "security_realized/year=2024/stray.parquet"),
    }
    assert Store(backup).published(paths[1]).exists() and stray.exists()


def test_the_mirror_deletes_a_removed_file_only_after_the_dumps_retention(
    fdb, load, store, tmp_path  # noqa: F811
):
    _superseded_run(fdb, load, tmp_path)
    backup = tmp_path / "backup"
    _mirror(fdb, store, backup)
    when = _evening(FEB_12) + dt.timedelta(days=31)
    pruned = loader.verify_store(fdb, store, prune_superseded=True, now=when).pruned
    golden = {p["path"] for p in pruned}

    kept = _mirror(fdb, store, backup, prune=True, now=when + dt.timedelta(days=13))
    assert kept.deleted == [] and kept.kept_removed == 6 and kept.problems == []
    unpruned = _mirror(fdb, store, backup, now=when + dt.timedelta(days=15))
    assert unpruned.deleted == [] and unpruned.kept_removed == 6

    later = when + dt.timedelta(days=15)
    out = _mirror(fdb, store, backup, prune=True, now=later)
    assert {d["path"] for d in out.deleted} == golden
    assert not golden & Store(backup).published_files()
    log = json.loads((backup / "removed" / f"{later.date()}.json").read_text())
    assert {e["path"] for e in log} == golden
    entry = log[0]
    assert entry["run_id"] == F.MODEL_RUN and entry["model"] == "golden_vol@1"
    assert entry["why"] == "retention" and entry["sha256"]
    assert out.problems == []


def test_the_mirror_logs_a_purge_as_a_purge(fdb, load, store, tmp_path):  # noqa: F811
    _sync(fdb)
    load("golden_vol.1")
    _versions_around(fdb)
    backup = tmp_path / "backup"
    _mirror(fdb, store, backup)
    _purge(fdb, store, "1")
    out = _mirror(
        fdb,
        store,
        backup,
        prune=True,
        now=dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=15),
    )
    assert {d["why"] for d in out.deleted} == {"purge"} and len(out.deleted) == 6


# -- the commands -------------------------------------------------------------------
@pytest.fixture()
def invoke(fdb, migrated_dsn, store, tmp_path):  # noqa: F811
    config = types.SimpleNamespace(
        dsn=migrated_dsn,
        forecast_store_dir=str(store.root),
        forecast_artifact_dir=str(tmp_path / "artifacts"),
        forecast_artifact_retention_days=30,
        forecast_score_keep_days=270,
    )

    def run(command, *args):
        return CliRunner().invoke(command, list(args), obj={"config": config})

    return run


def test_the_version_commands(fdb, load, store, invoke, clean_evidence):  # noqa: F811
    _sync(fdb)
    load("golden_vol.1")
    v1 = _model_id(fdb)
    out = invoke(cli.forecast_promote, "--model", "golden_vol", "--version", "1")
    assert out.exit_code == 2 and "--dry-run first" in out.output
    out = invoke(
        cli.forecast_promote, "--model", "golden_vol", "--version", "1", "--dry-run"
    )
    assert out.exit_code == 1 and "missing: sec_vol_garch_t" in out.output
    out = invoke(
        cli.forecast_promote,
        "--model",
        "golden_vol",
        "--version",
        "1",
        "--evaluation",
        "nonsense",
        "--dry-run",
    )
    assert out.exit_code == 2 and "SERIES=RUN_ID" in out.output
    _score(fdb, F.MODEL_RUN, v1)
    args = [a for c in CHALLENGERS for a in ("--evaluation", f"{c}={F.MODEL_RUN}")]
    out = invoke(
        cli.forecast_promote, "--model", "golden_vol", "--version", "1", *args, "--yes"
    )
    assert out.exit_code == 0, out.output
    assert "Made golden_vol@1 production" in out.output
    assert _status(fdb, v1) == "production"

    out = invoke(
        cli.forecast_purge, "--model", "golden_vol", "--version", "1", "--dry-run"
    )
    assert out.exit_code == 1 and "production" in out.output


def test_verify_mirrors_and_prunes_from_the_command(
    fdb, load, store, invoke, tmp_path  # noqa: F811
):
    _sync(fdb)
    load("golden_vol.1")
    backup = tmp_path / "backup"
    out = invoke(cli.forecast_verify, "--prune-backup")
    assert out.exit_code == 2
    out = invoke(cli.forecast_verify, "--backup-dir", str(backup), "--json")
    assert out.exit_code == 0, out.output
    report = json.loads(out.output)
    assert len(report["backup"]["copied"]) == 6 and report["pruned"] == []
    out = invoke(
        cli.forecast_verify,
        "--store-dir",
        str(tmp_path / "elsewhere"),
        "--backup-dir",
        str(backup),
        "--prune-superseded",
    )
    assert out.exit_code == 4  # every registered file is missing from that store
    assert "missing_from_store" in out.output
