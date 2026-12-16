"""The factor schema's constraints and `fafnir factor registry sync` (0049, M2).

Integration tests (need FAFNIR_TEST_DSN). The constraints are the ones a silently
wrong registry would get past: two production versions of a model, two current
runs for one session, a published model that changes.
"""

from __future__ import annotations

import copy
import json
import types
import uuid
from pathlib import Path

import psycopg
import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.db import repository as repo
from fafnir.factor import registry as fr

pytestmark = pytest.mark.integration

EXAMPLE = (
    Path(__file__).resolve().parents[2]
    / "doc"
    / "schemas"
    / "examples"
    / "factor-registry.example.json"
)
HASH_A = "a" * 64
HASH_B = "b" * 64


@pytest.fixture()
def fdb(db):
    """The per-test database with the factor schema emptied.

    A published model version cannot be deleted (that is the point of it), so the
    cleanup switches the freeze triggers off for its own transaction.
    """

    def empty():
        db.execute("ALTER TABLE factor.model_def DISABLE TRIGGER USER")
        db.execute("ALTER TABLE factor.model_factor DISABLE TRIGGER USER")
        db.execute("""
            TRUNCATE factor.diagnostic, factor.index_level, factor.index_def,
                     factor.factor_covariance, factor.regression_stat,
                     factor.factor_return, factor.partition, factor.current_run,
                     factor.run, factor.model_factor, factor.model_def,
                     factor.factor_def
            RESTART IDENTITY CASCADE
            """)
        db.execute("ALTER TABLE factor.model_def ENABLE TRIGGER USER")
        db.execute("ALTER TABLE factor.model_factor ENABLE TRIGGER USER")

    empty()
    yield db
    empty()


def _model(db, name="m", version="1", status="draft", config_hash=HASH_A) -> int:
    model_id = db.fetchval(
        """
        INSERT INTO factor.model_def
               (name, version, model_family, config, config_hash, start_date)
        VALUES (%s, %s, 'barra_xs', '{"k": 5}'::jsonb, %s, '1999-01-04')
        RETURNING model_id
        """,
        (name, version, config_hash),
    )
    if status != "draft":
        _set_status(db, model_id, status)
    return model_id


def _set_status(db, model_id: int, status: str) -> None:
    db.execute(
        "UPDATE factor.model_def SET status = %s, "
        "published_at = COALESCE(published_at, now()) WHERE model_id = %s",
        (status, model_id),
    )


def _factor(db, code="size") -> int:
    return db.fetchval(
        "INSERT INTO factor.factor_def (code, name, factor_family) "
        "VALUES (%s, %s, 'style') RETURNING factor_id",
        (code, code),
    )


def _run(db, model_id=None) -> str:
    run_id = str(uuid.uuid4())
    db.execute(
        """
        INSERT INTO factor.run
               (run_id, model_id, run_type, date_from, date_to, fu_version,
                fu_git_sha, config_hash, inputs, manifest, artifact_sha256,
                started_at, finished_at)
        VALUES (%s, %s, 'daily', '2026-12-01', '2026-12-02', '0.1.0', 'abc1234',
                %s, '[]'::jsonb, '{}'::jsonb, %s, now(), now())
        """,
        (run_id, model_id, None if model_id is None else HASH_A, "c" * 64),
    )
    return run_id


# -- constraints ------------------------------------------------------------
def test_only_one_version_of_a_model_is_production(fdb):
    _model(fdb, version="1", status="production", config_hash=HASH_A)
    second = _model(fdb, version="2", status="published", config_hash=HASH_B)
    with pytest.raises(psycopg.errors.UniqueViolation):
        _set_status(fdb, second, "production")
    # Another model has its own production version.
    _model(fdb, name="other", status="production", config_hash="d" * 64)


def test_one_run_is_current_per_model_and_session(fdb):
    model_id = _model(fdb)
    first, second = _run(fdb, model_id), _run(fdb, model_id)
    insert = (
        "INSERT INTO factor.current_run (model_id, trade_date, run_id) "
        "VALUES (%s, %s, %s)"
    )
    fdb.execute(insert, (model_id, "2026-12-01", first))
    fdb.execute(insert, (model_id, "2026-12-02", first))
    with pytest.raises(psycopg.errors.UniqueViolation):
        fdb.execute(insert, (model_id, "2026-12-02", second))
    # Making the second run current is a change of the row, not a second row.
    fdb.execute(
        "UPDATE factor.current_run SET run_id = %s "
        "WHERE model_id = %s AND trade_date = '2026-12-02'",
        (second, model_id),
    )


def test_one_descriptor_run_is_current_per_session(fdb):
    """model_id NULL is the model-independent descriptor set, and NULLs count as
    equal in the key: without that, every descriptor run could be current."""
    first, second = _run(fdb), _run(fdb)
    insert = (
        "INSERT INTO factor.current_run (model_id, trade_date, run_id) "
        "VALUES (NULL, %s, %s)"
    )
    fdb.execute(insert, ("2026-12-02", first))
    with pytest.raises(psycopg.errors.UniqueViolation):
        fdb.execute(insert, ("2026-12-02", second))


def test_a_draft_model_may_change_and_be_deleted(fdb):
    model_id = _model(fdb)
    factor_id = _factor(fdb)
    fdb.execute(
        "INSERT INTO factor.model_factor (model_id, factor_id, role, position) "
        "VALUES (%s, %s, 'style', 0)",
        (model_id, factor_id),
    )
    fdb.execute(
        "UPDATE factor.model_def SET config = '{\"k\": 3}'::jsonb, config_hash = %s "
        "WHERE model_id = %s",
        (HASH_B, model_id),
    )
    fdb.execute("DELETE FROM factor.model_def WHERE model_id = %s", (model_id,))
    assert fdb.fetchval("SELECT count(*) FROM factor.model_factor") == 0


@pytest.mark.parametrize("status", ["published", "production", "superseded"])
def test_a_published_models_definition_is_frozen(fdb, status):
    model_id = _model(fdb)
    factor_id, other = _factor(fdb, "size"), _factor(fdb, "beta")
    fdb.execute(
        "INSERT INTO factor.model_factor (model_id, factor_id, role, position) "
        "VALUES (%s, %s, 'style', 0)",
        (model_id, factor_id),
    )
    _set_status(fdb, model_id, status)

    frozen = psycopg.errors.RestrictViolation
    with pytest.raises(frozen, match="definition cannot change"):
        fdb.execute(
            "UPDATE factor.model_def SET config = '{\"k\": 3}'::jsonb "
            "WHERE model_id = %s",
            (model_id,),
        )
    with pytest.raises(frozen, match="definition cannot change"):
        fdb.execute(
            "UPDATE factor.model_def SET start_date = '2001-01-02' WHERE model_id = %s",
            (model_id,),
        )
    with pytest.raises(frozen, match="cannot return to draft"):
        fdb.execute(
            "UPDATE factor.model_def SET status = 'draft', published_at = NULL "
            "WHERE model_id = %s",
            (model_id,),
        )
    with pytest.raises(frozen, match="cannot be deleted"):
        fdb.execute("DELETE FROM factor.model_def WHERE model_id = %s", (model_id,))
    with pytest.raises(frozen, match="factors cannot change"):
        fdb.execute(
            "INSERT INTO factor.model_factor (model_id, factor_id, role, position) "
            "VALUES (%s, %s, 'style', 1)",
            (model_id, other),
        )
    with pytest.raises(frozen, match="factors cannot change"):
        fdb.execute(
            "UPDATE factor.model_factor SET position = 5 WHERE model_id = %s",
            (model_id,),
        )
    with pytest.raises(frozen, match="factors cannot change"):
        fdb.execute("DELETE FROM factor.model_factor WHERE model_id = %s", (model_id,))
    # Its status may still move forward: that changes no output.
    _set_status(fdb, model_id, "superseded")


def test_a_covariance_row_holds_a_whole_upper_triangle(fdb):
    model_id = _model(fdb)
    run_id = _run(fdb, model_id)
    insert = """
        INSERT INTO factor.factor_covariance
               (model_id, trade_date, n_factors, packed_upper, half_life_sessions,
                run_id)
        VALUES (%s, %s, 3, %s, 126, %s)
        """
    fdb.execute(insert, (model_id, "2026-12-01", [1.0] * 6, run_id))
    with pytest.raises(psycopg.errors.CheckViolation):
        fdb.execute(insert, (model_id, "2026-12-02", [1.0] * 5, run_id))


def test_a_registered_file_stays_inside_the_store(fdb):
    run_id = _run(fdb)
    insert = """
        INSERT INTO factor.partition
               (run_id, dataset, model_id, year, path, sha256, row_count,
                date_from, date_to, columns)
        VALUES (%s, %s, %s, 2026, %s, %s, 10, '2026-12-01', '2026-12-02',
                '[]'::jsonb)
        """
    sha = "e" * 64
    fdb.execute(
        insert, (run_id, "descriptor", None, "descriptor/year=2026/a.parquet", sha)
    )
    for path in ("/etc/passwd", "descriptor/../../x.parquet", "../x.parquet"):
        with pytest.raises(psycopg.errors.CheckViolation):
            fdb.execute(insert, (run_id, "descriptor", None, path, sha))
    # A descriptor file has no model, and an exposure file has one.
    with pytest.raises(psycopg.errors.CheckViolation):
        fdb.execute(
            insert, (run_id, "exposure", None, "exposure/year=2026/a.parquet", sha)
        )
    # A path is registered once.
    with pytest.raises(psycopg.errors.UniqueViolation):
        fdb.execute(
            insert, (run_id, "descriptor", None, "descriptor/year=2026/a.parquet", sha)
        )


def test_a_diagnostic_is_one_row_per_key_even_with_no_date_or_factor(fdb):
    run_id = _run(fdb)
    insert = (
        "INSERT INTO factor.diagnostic (run_id, scope, name, value) "
        "VALUES (%s, 'exposure', 'coverage', 0.98)"
    )
    fdb.execute(insert, (run_id,))
    with pytest.raises(psycopg.errors.UniqueViolation):
        fdb.execute(insert, (run_id,))


def test_the_mart_views_read_what_the_tables_hold(fdb):
    model_id = _model(fdb, status="production")
    factor_id = _factor(fdb)
    run_id = _run(fdb, model_id)
    fdb.execute(
        "INSERT INTO factor.factor_return (model_id, factor_id, trade_date, "
        "factor_return, std_error, t_stat, run_id) "
        "VALUES (%s, %s, '2026-12-02', 0.0012, 0.0004, 3.0, %s)",
        (model_id, factor_id, run_id),
    )
    index_id = fdb.fetchval(
        "INSERT INTO factor.index_def (model_id, factor_id, method, base_date, "
        "base_level) VALUES (%s, %s, 'pure_factor', '1999-01-04', 100) "
        "RETURNING index_id",
        (model_id, factor_id),
    )
    fdb.execute(
        "INSERT INTO factor.index_level (index_id, trade_date, level, index_return, "
        "run_id) VALUES (%s, '2026-12-02', 101.5, 0.0012, %s)",
        (index_id, run_id),
    )
    row = fdb.fetchone("SELECT * FROM mart.v_factor_return")
    assert (row["model_name"], row["factor_code"], row["factor_return"]) == (
        "m",
        "size",
        0.0012,
    )
    assert fdb.fetchval("SELECT level FROM mart.v_factor_index_level") == 101.5
    run = fdb.fetchone("SELECT * FROM mart.v_factor_run")
    assert str(run["run_id"]) == run_id
    # The seam leaves the operations tier's columns behind.
    assert not {"manifest", "inputs", "host"} & set(run)
    assert fdb.fetchval("SELECT count(*) FROM mart.v_factor_model") == 1


# -- fafnir factor registry sync ---------------------------------------------
@pytest.fixture()
def sync(fdb, migrated_dsn, tmp_path):
    """Run the command on a registry document; returns (result, document)."""

    def run(doc: dict, *args: str):
        path = tmp_path / "registry.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return CliRunner().invoke(
            cli.factor_registry_sync,
            [str(path), *args],
            obj={"config": types.SimpleNamespace(dsn=migrated_dsn)},
        )

    return run


@pytest.fixture()
def doc() -> dict:
    return json.loads(EXAMPLE.read_text("utf-8"))


def _rehash(doc: dict) -> dict:
    for model in doc["models"]:
        model["config_hash"] = fr.config_hash(model)
    return doc


def _counts(db) -> dict:
    return {
        t: db.fetchval(f"SELECT count(*) FROM factor.{t}")
        for t in ("factor_def", "model_def", "model_factor", "index_def")
    }


def test_sync_loads_the_example_registry(fdb, sync, doc):
    result = sync(doc)
    assert result.exit_code == 0, result.output
    assert "Synced the factor registry" in result.output
    assert _counts(fdb) == {
        "factor_def": 7,
        "model_def": 1,
        "model_factor": 6,
        "index_def": 3,
    }
    model = fdb.fetchone("SELECT * FROM factor.model_def")
    assert model["status"] == "published" and model["published_at"] is not None
    assert model["config_hash"] == doc["models"][0]["config_hash"]
    # The stored document hashes to the stored hash: what was written is what was read.
    state = repo.factor_registry_state(fdb)
    assert set(state["factors"]) == {f["code"] for f in doc["factors"]}
    against = fdb.fetchone("""
        SELECT mf.orthogonalize_against, mf.descriptor_weights
          FROM factor.model_factor mf
          JOIN factor.factor_def f USING (factor_id)
         WHERE f.code = 'residual_volatility'
        """)
    codes = {
        r["factor_id"]: r["code"]
        for r in fdb.fetchall("SELECT factor_id, code FROM factor.factor_def")
    }
    assert [codes[i] for i in against["orthogonalize_against"]] == ["beta", "size"]
    assert against["descriptor_weights"]["daily_std"] == 0.75


def test_sync_is_idempotent(fdb, sync, doc):
    assert sync(doc).exit_code == 0
    before = fdb.fetchall(
        "SELECT factor_id, code, updated_at FROM factor.factor_def ORDER BY 1"
    )
    result = sync(doc)
    assert result.exit_code == 0, result.output
    assert "Nothing to change" in result.output
    after = fdb.fetchall(
        "SELECT factor_id, code, updated_at FROM factor.factor_def ORDER BY 1"
    )
    assert after == before
    assert _counts(fdb)["model_factor"] == 6


def test_a_dry_run_writes_nothing(fdb, sync, doc):
    result = sync(doc, "--dry-run")
    assert result.exit_code == 0, result.output
    assert "Dry run: nothing written." in result.output
    assert "example_model 1" in result.output
    assert sum(_counts(fdb).values()) == 0


def test_sync_refuses_to_change_a_published_model_and_writes_nothing(fdb, sync, doc):
    assert sync(doc).exit_code == 0
    changed = copy.deepcopy(doc)
    changed["models"][0]["config"]["winsorize"]["k"] = 3.0
    # The same file also carries a harmless change, which must not land either.
    changed["factors"][6]["status"] = "retired"
    changed["factors"].append(
        {"code": "new_factor", "name": "New", "factor_family": "technical"}
    )
    result = sync(_rehash(changed))
    assert result.exit_code == 1
    assert "Refused: model example_model version 1 is published" in result.output
    assert "nothing was written" in result.output
    assert _counts(fdb)["factor_def"] == 7
    assert (
        fdb.fetchval(
            "SELECT status FROM factor.factor_def WHERE code = 'quality_candidate'"
        )
        == "candidate"
    )
    assert (
        fdb.fetchval("SELECT config->'winsorize'->>'k' FROM factor.model_def") == "5.0"
    )


def test_a_changed_model_goes_in_as_a_new_version(fdb, sync, doc):
    assert sync(doc).exit_code == 0
    second = copy.deepcopy(doc["models"][0])
    second["version"] = "2"
    second["config"]["winsorize"]["k"] = 3.0
    doc["models"].append(second)
    result = sync(_rehash(doc))
    assert result.exit_code == 0, result.output
    assert "Model versions added: example_model 2" in result.output
    assert _counts(fdb)["model_def"] == 2


def test_a_draft_model_is_updated_then_frozen_once_published(fdb, sync, doc):
    doc["models"][0]["status"] = "draft"
    assert sync(doc).exit_code == 0
    assert fdb.fetchval("SELECT status FROM factor.model_def") == "draft"

    doc["models"][0]["factors"].pop()  # drop residual_volatility
    doc["models"][0]["indices"] = doc["models"][0]["indices"][:2]
    result = sync(_rehash(doc))
    assert result.exit_code == 0, result.output
    assert "Draft model versions updated: example_model 1" in result.output
    assert _counts(fdb)["model_factor"] == 5

    doc["models"][0]["status"] = "published"
    result = sync(doc)
    assert result.exit_code == 0, result.output
    assert "Model versions published: example_model 1" in result.output

    doc["models"][0]["factors"].pop()
    doc["models"][0]["indices"] = doc["models"][0]["indices"][:1]
    assert sync(_rehash(doc)).exit_code == 1
    assert _counts(fdb)["model_factor"] == 5


def test_a_factor_is_updated_and_retired_softly(fdb, sync, doc):
    assert sync(doc).exit_code == 0
    doc["factors"][6]["status"] = "retired"
    doc["factors"][6]["description"] = "Retired after evaluation."
    result = sync(doc)
    assert result.exit_code == 0, result.output
    assert "Factors updated: quality_candidate" in result.output
    row = fdb.fetchone(
        "SELECT * FROM factor.factor_def WHERE code = 'quality_candidate'"
    )
    assert row["status"] == "retired" and row["retired_at"] is not None
    assert row["description"] == "Retired after evaluation."
    # A factor the file no longer lists is left as it is.
    doc["factors"].pop()
    result = sync(doc)
    assert result.exit_code == 0, result.output
    assert "left as they are" in result.output
    assert _counts(fdb)["factor_def"] == 7


def test_a_malformed_file_is_one_line_and_exit_one(fdb, sync, doc):
    doc["models"][0]["factors"][5]["position"] = 9
    result = sync(doc)
    assert result.exit_code == 1
    assert "factor positions must be 0 to 5" in result.output
    assert sum(_counts(fdb).values()) == 0


def test_json_output_is_one_object(fdb, sync, doc):
    result = sync(doc, "--json", "--dry-run")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["dry_run"] is True and payload["applied"] is False
    assert len(payload["factors"]["added"]) == 7
    assert payload["models"]["added"] == ["example_model 1"]
    assert payload["refused"] is False
