"""`fafnir forecast registry sync` against PostgreSQL (A2.2; ADR 0039 §7).

Integration tests (need FAFNIR_TEST_DSN): the example registry loads, a second
sync changes nothing, a dry run writes nothing, and each of the four refusals the
issue names leaves the database as it was. The planning rules themselves are unit
tested in test_forecast_registry.py.
"""

from __future__ import annotations

import copy
import json
import types
from pathlib import Path

import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.db import repository as repo
from fafnir.forecast import registry as fr

pytestmark = pytest.mark.integration

EXAMPLE = (
    Path(__file__).resolve().parents[2]
    / "doc"
    / "schemas"
    / "examples"
    / "forecast-registry.example.json"
)
REGISTRY = (
    "series_def",
    "aggregate_def",
    "asset_class_def",
    "model_def",
    "model_series",
)


@pytest.fixture()
def fdb(db):
    """The per-test database with the forecast registry emptied (the freeze
    triggers off for the cleanup's own statements), and any fu model version a
    test registered removed."""

    def empty():
        db.execute("ALTER TABLE forecast.model_def DISABLE TRIGGER USER")
        db.execute("ALTER TABLE forecast.model_series DISABLE TRIGGER USER")
        db.execute(
            "TRUNCATE "
            + ", ".join(f"forecast.{t}" for t in REGISTRY)
            + " RESTART IDENTITY CASCADE"
        )
        db.execute("ALTER TABLE forecast.model_def ENABLE TRIGGER USER")
        db.execute("ALTER TABLE forecast.model_series ENABLE TRIGGER USER")
        db.execute("DELETE FROM factor.model_def WHERE name = 'fc_test_equity'")

    empty()
    yield db
    empty()


@pytest.fixture()
def sync(fdb, migrated_dsn, tmp_path):
    """Run the command on a registry document."""

    def run(doc: dict, *args: str):
        path = tmp_path / "registry.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return CliRunner().invoke(
            cli.forecast_registry_sync,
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


def _series(doc: dict, code: str) -> dict:
    return next(s for s in doc["series"] if s["code"] == code)


def _snapshot(db) -> dict:
    """Every registry row, to show a refused sync changed nothing."""
    return {
        t: db.fetchall(f"SELECT * FROM forecast.{t} ORDER BY 1, 2") for t in REGISTRY
    }


def _promote(db, name: str, version: str) -> None:
    """What `fafnir forecast promote` (VM-A7) will do: make a version production."""
    db.execute(
        "UPDATE forecast.model_def SET status = 'production', promoted_at = now() "
        "WHERE name = %s AND version = %s",
        (name, version),
    )


def test_sync_loads_the_example_registry(fdb, sync, doc):
    result = sync(doc)
    assert result.exit_code == 0, result.output
    assert "Synced the forecast registry" in result.output
    counts = {t: fdb.fetchval(f"SELECT count(*) FROM forecast.{t}") for t in REGISTRY}
    assert counts == {
        "series_def": 6,
        "aggregate_def": 2,
        "asset_class_def": 3,
        "model_def": 2,
        "model_series": 5,
    }
    models = {
        r["name"]: r
        for r in fdb.fetchall("SELECT * FROM forecast.model_def ORDER BY name")
    }
    assert models["us_vol_v1"]["status"] == "published"
    assert models["us_vol_v1"]["published_at"] is not None
    assert models["us_cma_v1"]["status"] == "draft"
    assert models["us_cma_v1"]["published_at"] is None
    # What was written hashes to what was read: the stored model document,
    # rebuilt from the tables, gives the stored hash.
    stored = fdb.fetchall("""
        SELECT m.name, m.model_family, m.start_date, m.config, m.config_hash,
               s.code, ms.role, ms.position, ms.definition_version
          FROM forecast.model_def m
          JOIN forecast.model_series ms USING (model_id)
          JOIN forecast.series_def s USING (series_id)
         WHERE m.name = 'us_vol_v1'
        """)
    first = stored[0]
    rebuilt = {
        "name": first["name"],
        "model_family": first["model_family"],
        "start_date": first["start_date"].isoformat(),
        "config": first["config"],
        "series": [
            {k: r[k] for k in ("code", "role", "position", "definition_version")}
            for r in stored
        ],
    }
    assert fr.config_hash(rebuilt) == first["config_hash"]
    # References resolved to ids: a benchmark, a proxy aggregate.
    assert fdb.fetchval("""
            SELECT b.code FROM forecast.series_def s
              JOIN forecast.series_def b ON b.series_id = s.benchmark_series_id
             WHERE s.code = 'sec_vol_gjr_skewt'
            """) == "sec_vol_ewma"
    assert (
        fdb.fetchval(
            "SELECT proxy_aggregate_code FROM mart.v_forecast_asset_class_def "
            "WHERE code = 'us_equity'"
        )
        == "us_market"
    )
    assert fdb.fetchval("SELECT count(*) FROM mart.v_forecast_model") == 5


def test_a_second_sync_changes_nothing(fdb, sync, doc):
    assert sync(doc).exit_code == 0
    before = _snapshot(fdb)
    result = sync(doc)
    assert result.exit_code == 0, result.output
    assert "Nothing to change" in result.output
    assert _snapshot(fdb) == before
    # The state read back plans nothing either: the stored rows are the file's.
    parsed = fr.parse_registry(doc)
    state = repo.forecast_registry_state(fdb)
    state.update(fu_model_refs=set(), security_ids=set())
    plan = fr.plan_sync(parsed, state)
    assert plan.changes == 0 and not plan.refusals


def test_a_dry_run_writes_nothing(fdb, sync, doc):
    result = sync(doc, "--dry-run")
    assert result.exit_code == 0, result.output
    assert "Dry run: nothing written." in result.output
    assert "Model versions added: us_vol_v1@1, us_cma_v1@1" in result.output
    assert all(not rows for rows in _snapshot(fdb).values())


def test_json_output_is_one_object(fdb, sync, doc):
    result = sync(doc, "--json", "--dry-run")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["dry_run"] is True and payload["applied"] is False
    assert payload["refused"] is False
    assert len(payload["series"]["added"]) == 6
    assert payload["models"]["added"] == ["us_vol_v1@1", "us_cma_v1@1"]


def test_a_refused_file_writes_nothing_and_exits_one(fdb, sync, doc):
    """The first refusal: a change to a published version. The same file's
    harmless changes do not land either: a sync is all or nothing."""
    assert sync(doc).exit_code == 0
    before = _snapshot(fdb)
    changed = copy.deepcopy(doc)
    changed["models"][0]["config"]["phi_cap"] = 0.99
    _series(changed, "ac_cma_building_block")["description"] = "Harmless."
    changed["aggregates"].append(
        {
            "code": "us_size_1",
            "name": "US size, smallest quintile",
            "kind": "size_bucket",
            "universe": "common_stock",
            "weighting": "cap_prior_close",
            "definition": {"quintile": 1},
        }
    )
    result = sync(_rehash(changed))
    assert result.exit_code == 1
    assert "Refused: model us_vol_v1@1 is published and cannot change" in (
        result.output
    )
    assert "nothing was written" in result.output
    assert _snapshot(fdb) == before


def test_a_status_moving_backward_is_refused(fdb, sync, doc):
    assert sync(doc).exit_code == 0
    before = _snapshot(fdb)
    _series(doc, "sec_vol_ewma")["status"] = "candidate"
    result = sync(doc)
    assert result.exit_code == 1
    assert "sec_vol_ewma is active here and candidate in the file" in result.output
    assert _snapshot(fdb) == before
    # And a model back to draft.
    _series(doc, "sec_vol_ewma")["status"] = "active"
    doc["models"][0]["status"] = "draft"
    result = sync(doc)
    assert result.exit_code == 1
    assert "does not return to it" in result.output
    assert _snapshot(fdb) == before


def test_an_unknown_fu_model_ref_is_refused_and_a_registered_one_loads(fdb, sync, doc):
    """Phase B's link to fu, checked against mart.v_factor_model."""
    _series(doc, "ac_cma_building_block")["fu_model_ref"] = "fc_test_equity@1"
    result = sync(doc)
    assert result.exit_code == 1
    assert "fu_model_ref fc_test_equity@1 is not a fu model version" in result.output
    assert all(not rows for rows in _snapshot(fdb).values())

    fdb.execute(
        "INSERT INTO factor.model_def "
        "(name, version, model_family, config, config_hash, start_date) "
        "VALUES ('fc_test_equity', '1', 'barra_xs', '{}', %s, '2001-01-02')",
        ("e" * 64,),
    )
    result = sync(doc)
    assert result.exit_code == 0, result.output
    assert (
        fdb.fetchval(
            "SELECT fu_model_ref FROM forecast.series_def "
            "WHERE code = 'ac_cma_building_block'"
        )
        == "fc_test_equity@1"
    )


def test_retiring_a_series_the_production_version_names_is_refused(fdb, sync, doc):
    assert sync(doc).exit_code == 0
    _promote(fdb, "us_vol_v1", "1")
    before = _snapshot(fdb)
    _series(doc, "sec_vol_har_rv")["status"] = "retired"
    result = sync(doc)
    assert result.exit_code == 1
    assert "named by the production version us_vol_v1@1" in result.output
    assert _snapshot(fdb) == before
    # Deprecating it is allowed: the step before a new version removes it.
    _series(doc, "sec_vol_har_rv")["status"] = "deprecated"
    result = sync(doc)
    assert result.exit_code == 0, result.output
    assert "Series updated: sec_vol_har_rv" in result.output


def test_a_series_no_production_version_names_retires_softly(fdb, sync, doc):
    assert sync(doc).exit_code == 0
    _series(doc, "ac_cma_building_block")["status"] = "retired"
    result = sync(doc)
    assert result.exit_code == 0, result.output
    row = fdb.fetchone(
        "SELECT status, retired_at FROM forecast.series_def "
        "WHERE code = 'ac_cma_building_block'"
    )
    assert row["status"] == "retired" and row["retired_at"] is not None
    # Left out of the next file, it stays as it is.
    doc["series"] = [s for s in doc["series"] if s["code"] != "ac_cma_building_block"]
    doc["models"] = doc["models"][:1]
    result = sync(doc)
    assert result.exit_code == 0, result.output
    assert "left as they are" in result.output
    assert fdb.fetchval("SELECT count(*) FROM forecast.series_def") == 6


def test_a_draft_version_is_updated_then_frozen_once_published(fdb, sync, doc):
    assert sync(doc).exit_code == 0
    doc["models"][1]["config"]["cma_inflation"] = 0.03
    result = sync(_rehash(doc))
    assert result.exit_code == 0, result.output
    assert "Draft model versions updated: us_cma_v1@1" in result.output

    doc["models"][1]["status"] = "published"
    result = sync(doc)
    assert result.exit_code == 0, result.output
    assert "Model versions published: us_cma_v1@1" in result.output

    doc["models"][1]["config"]["cma_inflation"] = 0.025
    assert sync(_rehash(doc)).exit_code == 1
    assert (
        fdb.fetchval(
            "SELECT config->>'cma_inflation' FROM forecast.model_def "
            "WHERE name = 'us_cma_v1'"
        )
        == "0.03"
    )


def test_a_proxy_security_must_exist(fdb, sync, doc):
    security_id = fdb.fetchval(
        "INSERT INTO core.security (primary_symbol, company_name) "
        "VALUES ('ZZRT', 'Synthetic REIT ETF') RETURNING security_id"
    )
    reits = {
        "code": "reits",
        "name": "REITs",
        "construction": "proxy_security",
        "proxy_security_id": security_id + 1000,
    }
    doc["asset_classes"].append(reits)
    result = sync(doc)
    assert result.exit_code == 1
    assert f"proxy_security_id {security_id + 1000} is not a security" in result.output
    reits["proxy_security_id"] = security_id
    result = sync(doc)
    assert result.exit_code == 0, result.output
    assert (
        fdb.fetchval(
            "SELECT proxy_symbol FROM mart.v_forecast_asset_class_def "
            "WHERE code = 'reits'"
        )
        == "ZZRT"
    )


def test_a_malformed_file_is_one_line_and_exit_one(fdb, sync, doc):
    doc["models"][0]["series"][3]["position"] = 9
    result = sync(doc)
    assert result.exit_code == 1
    assert "series positions must be 0 to 3" in result.output
    assert all(not rows for rows in _snapshot(fdb).values())
