"""The forecast contract and registry file: the hash, the refusals, a sync's plan (A2.2).

Unit tests: nothing here needs a database. The stored registry is handed to
``plan_sync`` as the dicts ``fafnir.db.repository.forecast_registry_state`` would
return. The sync against PostgreSQL is test_forecast_registry_sync.py.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from fafnir.config import FafnirConfig
from fafnir.forecast import registry as fr

SCHEMAS = Path(__file__).resolve().parents[2] / "doc" / "schemas"
EXAMPLE = SCHEMAS / "examples" / "forecast-registry.example.json"
MANIFEST = SCHEMAS / "examples" / "forecast-manifest.example.json"

#: The example models' hashes. Pinned: norn computes the same hashes from the same
#: file (norn.artifacts.registry.config_hash), so a change here is a change to the
#: contract between the two repositories, and to doc/operations.md.
EXAMPLE_HASHES = {
    "us_vol_v1": "51edf18948be4ad0aa821539b6920dca95e7f78781581a9697425138a5924c77",
    "us_cma_v1": "d31e67422cfa920f2917791f9a10fd467748d352f5a20dd67c874f6def934fc1",
}


@pytest.fixture()
def doc() -> dict:
    return json.loads(EXAMPLE.read_text("utf-8"))


def _rehash(doc: dict) -> dict:
    """Give every model the hash of what it now says."""
    for model in doc["models"]:
        model["config_hash"] = fr.config_hash(model)
    return doc


def _state(registry: dict, status: str = "published", **extra) -> dict:
    """The stored registry after ``registry`` was synced: each model the file
    publishes at ``status``, each draft one draft (or ``status``, if that is draft)."""
    return {
        "series": {s["code"]: dict(s) for s in registry["series"]},
        "aggregates": {a["code"]: dict(a) for a in registry["aggregates"]},
        "asset_classes": {a["code"]: dict(a) for a in registry["asset_classes"]},
        "models": {
            (m["name"], m["version"]): {
                "name": m["name"],
                "version": m["version"],
                "status": status if m["status"] == "published" else "draft",
                "config_hash": m["config_hash"],
                "series": [s["code"] for s in m["series"]],
            }
            for m in registry["models"]
        },
        "fu_model_refs": set(),
        "security_ids": set(),
        **extra,
    }


EMPTY = {
    "series": {},
    "aggregates": {},
    "asset_classes": {},
    "models": {},
    "fu_model_refs": set(),
    "security_ids": set(),
}


def _series(doc: dict, code: str) -> dict:
    return next(s for s in doc["series"] if s["code"] == code)


# -- the hash ---------------------------------------------------------------
def test_the_example_models_hashes_are_the_pinned_ones(doc):
    """The cross-repository anchor (ADR 0039 §7): this value, committed here and
    in doc/operations.md, is what norn's config_hash must reproduce."""
    parsed = fr.parse_registry(doc)
    assert {m["name"]: m["config_hash"] for m in parsed["models"]} == EXAMPLE_HASHES
    assert {m["name"]: fr.config_hash(m) for m in parsed["models"]} == EXAMPLE_HASHES


def test_canonical_json_is_sorted_compact_and_refuses_nan():
    assert fr.canonical_json({"b": [1.0, 0.5], "a": "é"}) == '{"a":"é","b":[1,0.5]}'
    with pytest.raises(ValueError):
        fr.canonical_json({"x": float("nan")})


def test_the_hash_covers_the_name_and_what_changes_outputs_and_nothing_else(doc):
    """The model document: name, family, start date, configuration and series list
    (ADR 0039 §7). Not the version label or the status."""
    model = fr.parse_registry(doc)["models"][0]
    base = fr.config_hash(model)
    for change in (
        lambda m: m.update(name="us_vol_v2"),
        lambda m: m.update(start_date="2002-01-02"),
        lambda m: m["config"].update(phi_cap=0.99),
        lambda m: m["series"][1].update(role="benchmark"),
        lambda m: m["series"][1].update(definition_version="2"),
        lambda m: m.update(series=m["series"][:-1]),
    ):
        other = copy.deepcopy(model)
        change(other)
        assert fr.config_hash(other) != base
    for same in (
        lambda m: m.update(version="7"),
        lambda m: m.update(status="draft"),
        lambda m: m["config"].update(fit_scale=100),  # 100.0 in the file
        lambda m: m.update(series=list(reversed(m["series"]))),  # position orders
    ):
        other = copy.deepcopy(model)
        same(other)
        assert fr.config_hash(other) == base


def test_the_factor_rule_is_copied_not_imported():
    """RV14: a change to the factor registry's canonical JSON cannot move a
    forecast hash."""
    from fafnir.factor import registry as factor_registry

    assert fr.canonical_json is not factor_registry.canonical_json


# -- reading the file -------------------------------------------------------
def test_the_example_parses_and_fills_in_defaults(doc):
    del doc["series"][0]["description"]
    del doc["aggregates"][0]["status"]
    parsed = fr.parse_registry(doc)
    assert [s["code"] for s in parsed["series"]][:2] == [
        "sec_vol_ewma",
        "sec_vol_gjr_skewt",
    ]
    assert parsed["series"][0]["description"] == ""
    assert parsed["aggregates"][0]["status"] == "active"
    assert parsed["models"][0]["status"] == "published"
    assert [s["position"] for s in parsed["models"][0]["series"]] == [0, 1, 2, 3]


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda d: d.update(registry_version=2), "registry_version is 2"),
        (lambda d: d.update(extra=1), "unknown key 'extra'"),
        (lambda d: d["series"][0].update(code="Vol"), "lower case"),
        (lambda d: d["series"][0].update(target="vol"), "target 'vol'"),
        (lambda d: d["series"][0].update(horizons=[5, 1]), "ascending"),
        (lambda d: d["series"][0].update(horizons=[1, 1]), "ascending"),
        (lambda d: d["series"][0].update(horizons=[0, 1]), "positive"),
        (lambda d: d["series"][2].update(stored_horizons=[504]), "not all among"),
        (lambda d: d["series"][4].update(horizons=[21]), "realized series"),
        (lambda d: d["series"][1].update(benchmark="sec_vol_gjr_skewt"), "own bench"),
        (lambda d: d["series"][0].update(fu_model_ref="us_equity_v1"), "NAME@VERSION"),
        (lambda d: d["series"].append(copy.deepcopy(d["series"][0])), "listed twice"),
        (lambda d: d["aggregates"][1].update(gate=""), "says what it waits on"),
        (lambda d: d["asset_classes"][0].update(proxy_aggregate=None), "exactly"),
        (lambda d: d["asset_classes"][1].update(duration_bucket=None), "exactly"),
        (lambda d: d["asset_classes"][2].update(curve_series=[]), "exactly"),
        (lambda d: d["models"][0].update(status="production"), "promote"),
        (lambda d: d["models"][0].update(model_family="garch"), "model_family"),
        (lambda d: d["models"][0]["series"][3].update(position=9), "0 to 3"),
        (lambda d: d["models"][0]["series"][0].update(code="nope"), "not in the file"),
        (lambda d: d["models"][0]["series"][0].update(role="hero"), "role 'hero'"),
        (lambda d: d["models"][0].update(config_hash="abc"), "not a sha256"),
        (lambda d: d["models"][1].update(version="x y"), "not a valid version"),
    ],
)
def test_a_malformed_file_is_refused_naming_the_place(doc, mutate, message):
    mutate(doc)
    with pytest.raises(fr.RegistryRefused, match=message):
        # Rehash first, so the refusal is the one named, not the hash's.
        fr.parse_registry(doc if "sha256" in message else _rehash(doc))


def test_a_hash_that_does_not_match_the_model_is_refused(doc):
    doc["models"][0]["config"]["phi_cap"] = 0.99
    with pytest.raises(fr.RegistryRefused, match="hashes to"):
        fr.parse_registry(doc)


def test_two_versions_with_one_configuration_are_refused(doc):
    twin = copy.deepcopy(doc["models"][0])
    twin["version"] = "2"
    doc["models"].append(twin)
    with pytest.raises(fr.RegistryRefused, match="same config_hash"):
        fr.parse_registry(doc)


def test_text_that_is_not_json_is_refused():
    with pytest.raises(fr.RegistryRefused, match="not JSON"):
        fr.load_registry("{")


# -- the contract's JSON Schemas ----------------------------------------------
jsonschema = pytest.importorskip("jsonschema")


def _validator(name: str):
    schema = json.loads((SCHEMAS / name).read_text("utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(
        schema, format_checker=jsonschema.FormatChecker()
    )


def test_the_registry_schema_accepts_the_example_and_the_parsers_refusals(doc):
    validator = _validator("forecast-registry.schema.json")
    assert not [e.message for e in validator.iter_errors(doc)]
    for mutate in (
        lambda d: d.update(registry_version=2),
        lambda d: d.update(extra=1),
        lambda d: d["series"][0].update(code="Vol"),
        lambda d: d["series"][0].update(unit="percent"),
        lambda d: d["series"][0].update(horizons=[0]),
        lambda d: d["series"][0].update(fu_model_ref="us_equity_v1"),
        lambda d: d["aggregates"][1].pop("gate"),
        lambda d: d["asset_classes"][0].pop("proxy_aggregate"),
        lambda d: d["asset_classes"][1].update(duration_bucket=None),
        lambda d: d["models"][0].update(status="production"),
        lambda d: d["models"][0]["series"][0].update(role="hero"),
        lambda d: d["models"][0].pop("config_hash"),
    ):
        bad = copy.deepcopy(doc)
        mutate(bad)
        assert list(validator.iter_errors(bad)), "the schema accepted a refused file"
        with pytest.raises(fr.RegistryRefused):
            fr.parse_registry(bad)


@pytest.fixture()
def manifest() -> dict:
    return json.loads(MANIFEST.read_text("utf-8"))


def test_the_example_manifest_is_valid_and_names_the_example_model(manifest, doc):
    validator = _validator("forecast-manifest.schema.json")
    assert not [e.message for e in validator.iter_errors(manifest)]
    model = doc["models"][0]
    assert manifest["contract_version"] == 1
    assert manifest["model"] == {
        "name": model["name"],
        "version": model["version"],
        "model_family": model["model_family"],
        "config_hash": model["config_hash"],
    }
    assert manifest["diagnostics"]["config_hash"] == (
        __import__("hashlib")
        .sha256(fr.canonical_json(manifest["diagnostics"]["config"]).encode())
        .hexdigest()
    )


def test_a_realized_set_run_has_no_model_and_only_its_own_files(manifest):
    validator = _validator("forecast-manifest.schema.json")
    realized = copy.deepcopy(manifest)
    realized["model"] = None
    assert list(validator.iter_errors(realized)), "model files with no model"
    realized["outputs"] = [
        {
            **manifest["outputs"][0],
            "path": f"security_realized/year=2026/{manifest['run_id']}.parquet",
            "dataset": "security_realized",
        }
    ]
    assert not [e.message for e in validator.iter_errors(realized)]


def _scored_run(manifest: dict) -> dict:
    return {
        "read": "norn_run",
        "run_id": "6f1c2b9e-4d3a-5e8f-9a0b-1c2d3e4f5a6b",
        "manifest_sha256": "a" * 64,
        "model": {
            "name": manifest["model"]["name"],
            "version": manifest["model"]["version"],
            "config_hash": manifest["model"]["config_hash"],
        },
        "provenance": "backfilled",
    }


def test_a_score_run_names_the_runs_it_scored(manifest):
    """A score run's accuracy artifact names each run it scored as a ``norn_run`` input
    (contract 1, amendment of 2026-12-16); a duk read keeps its lineage block."""
    validator = _validator("forecast-manifest.schema.json")
    scored = copy.deepcopy(manifest)
    scored["inputs"] = [_scored_run(manifest), *manifest["inputs"]]
    assert not [e.message for e in validator.iter_errors(scored)]


def _accuracy_output(manifest: dict) -> dict:
    return {
        **manifest["outputs"][3],
        "path": "accuracy.parquet",
        "dataset": "accuracy",
    }


@pytest.mark.parametrize("purpose", ["score", "rescore_pending"])
def test_a_score_run_states_its_purpose(manifest, purpose):
    validator = _validator("forecast-manifest.schema.json")
    scored = copy.deepcopy(manifest)
    scored["purpose"] = purpose
    scored["inputs"] = [_scored_run(manifest), *manifest["inputs"]]
    scored["outputs"] = [_accuracy_output(manifest)]
    assert not [e.message for e in validator.iter_errors(scored)]
    # Its targets go to a realized-set run with the same purpose.
    targets = copy.deepcopy(scored)
    targets["model"] = None
    path = f"security_target/year=2026/{manifest['run_id']}.parquet"
    targets["outputs"] = [
        {**manifest["outputs"][0], "path": path, "dataset": "security_target"}
    ]
    assert not [e.message for e in validator.iter_errors(targets)]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda m: m.update(purpose="compute"),
        # A run with a purpose writes no forecasts.
        lambda m: m.update(purpose="score"),
    ],
)
def test_a_purpose_outside_the_contract_is_invalid(manifest, mutate):
    validator = _validator("forecast-manifest.schema.json")
    bad = copy.deepcopy(manifest)  # the example is a compute run: forecasts, no purpose
    mutate(bad)
    assert list(validator.iter_errors(bad))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda i: i.pop("manifest_sha256"),
        lambda i: i.update(manifest_sha256="xyz"),
        lambda i: i.update(run_id="not-a-uuid"),
        lambda i: i.update(provenance="any"),
        lambda i: i["model"].pop("config_hash"),
        lambda i: i["model"].update(model_family="volatility"),
    ],
)
def test_a_scored_run_input_outside_the_contract_is_invalid(manifest, mutate):
    validator = _validator("forecast-manifest.schema.json")
    bad = copy.deepcopy(manifest)
    entry = _scored_run(manifest)
    mutate(entry)
    bad["inputs"] = [entry, *manifest["inputs"]]
    assert list(validator.iter_errors(bad))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda m: m.update(contract_version=2),
        lambda m: m.pop("run_id"),
        lambda m: m.update(run_id="not-a-uuid"),
        lambda m: m.update(run_type="nightly"),
        # The claim follows the run type (norn ADR 0006 decision 10).
        lambda m: m.update(provenance="backfilled"),
        lambda m: m.update(run_type="backfill"),
        lambda m: m["origins"].update(dates=[]),
        lambda m: m["origins"].update(date_from="2026-11-3"),
        lambda m: m["code"].pop("arch_version"),
        lambda m: m["model"].update(config_hash="abc"),
        lambda m: m["diagnostics"].pop("config_hash"),
        lambda m: m.update(outputs=[]),
        lambda m: m.update(unknown=1),
        lambda m: m["outputs"][0].update(sha256="xyz"),
        lambda m: m["outputs"][0].update(row_count=-1),
        lambda m: m["outputs"][0].update(columns=[]),
        lambda m: m["outputs"][0]["columns"][0].pop("encoding"),
        lambda m: m["outputs"][0].update(dataset="security_risk"),
        # A path outside the contract's layout, and one that climbs out of it.
        lambda m: m["outputs"][0].update(path="security_state/2026.parquet"),
        lambda m: m["outputs"][1].update(path="security_monthend/../../etc/x.parquet"),
        lambda m: m["outputs"][3].update(path="params.parquet"),
        lambda m: m["outputs"][3].update(year=2026),
        lambda m: m["inputs"][0].pop("sources"),
        lambda m: m["inputs"][5].pop("sha256"),
        lambda m: m["counts"].pop("pending"),
        lambda m: m["counts"]["refused"].update(short_history=-1),
        lambda m: m["flag_bits"][0].update(bit=31),
        lambda m: m["limitations"][0].pop("text"),
    ],
)
def test_a_manifest_outside_the_contract_is_invalid(manifest, mutate):
    validator = _validator("forecast-manifest.schema.json")
    bad = copy.deepcopy(manifest)
    mutate(bad)
    assert list(validator.iter_errors(bad))


# -- planning ---------------------------------------------------------------
def test_an_empty_registry_takes_everything(doc):
    plan = fr.plan_sync(fr.parse_registry(doc), EMPTY)
    assert not plan.refusals
    assert len(plan.series_add) == 6
    assert len(plan.aggregates_add) == 2 and len(plan.asset_classes_add) == 3
    assert [m["name"] for m in plan.models_add] == ["us_vol_v1", "us_cma_v1"]
    assert plan.changes == 13


def test_a_second_sync_of_the_same_file_plans_nothing(doc):
    parsed = fr.parse_registry(doc)
    plan = fr.plan_sync(parsed, _state(parsed))
    assert plan.changes == 0 and not plan.refusals
    assert plan.series_unchanged == 6 and plan.models_unchanged == 2


def test_a_series_may_change_and_a_missing_one_is_left_alone(doc):
    parsed = fr.parse_registry(doc)
    state = _state(parsed)
    state["series"]["old_series"] = {"code": "old_series"}
    _series(doc, "ac_cma_building_block")["description"] = "Reworded."
    plan = fr.plan_sync(fr.parse_registry(doc), state)
    assert [s["code"] for s in plan.series_update] == ["ac_cma_building_block"]
    assert plan.series_not_in_file == ["old_series"]
    assert not plan.refusals


# The four refusals of A2.2, each on its own.
@pytest.mark.parametrize("status", ["published", "production", "superseded"])
def test_a_published_version_cannot_change(doc, status):
    parsed = fr.parse_registry(doc)
    doc["models"][0]["config"]["phi_cap"] = 0.99
    plan = fr.plan_sync(fr.parse_registry(_rehash(doc)), _state(parsed, status))
    assert plan.refusals and f"us_vol_v1@1 is {status} and cannot change" in (
        plan.refusals[0]
    )


def test_a_published_versions_series_list_cannot_change(doc):
    parsed = fr.parse_registry(doc)
    doc["models"][0]["series"].pop()
    plan = fr.plan_sync(fr.parse_registry(_rehash(doc)), _state(parsed))
    assert len(plan.refusals) == 1 and "cannot change" in plan.refusals[0]


@pytest.mark.parametrize(
    "kind, code, have, want",
    [
        ("series", "sec_vol_ewma", "active", "candidate"),
        ("series", "sec_vol_gjr_skewt", "retired", "deprecated"),
        ("series", "ac_cma_building_block", "candidate", "research"),
        ("aggregates", "us_market", "active", "gated"),
        ("aggregates", "us_market", "retired", "active"),
        ("asset_classes", "cash", "retired", "active"),
    ],
)
def test_a_status_moving_backward_is_refused(doc, kind, code, have, want):
    parsed = fr.parse_registry(doc)
    state = _state(parsed)
    state[kind][code]["status"] = have
    entry = next(e for e in doc[kind] if e["code"] == code)
    entry["status"] = want
    if want == "gated":
        entry["gate"] = "waits"
    plan = fr.plan_sync(fr.parse_registry(doc), state)
    assert len(plan.refusals) == 1
    assert f"is {have} here and {want} in the file" in plan.refusals[0]


@pytest.mark.parametrize("status", ["published", "production", "superseded"])
def test_a_published_model_does_not_return_to_draft(doc, status):
    parsed = fr.parse_registry(doc)
    # A file that says published of a production or superseded version is that
    # version unchanged: promotion is fafnir's, not the file's.
    plan = fr.plan_sync(parsed, _state(parsed, status))
    assert not plan.refusals and plan.models_unchanged == 2
    doc["models"][0]["status"] = "draft"
    plan = fr.plan_sync(fr.parse_registry(doc), _state(parsed, status))
    assert len(plan.refusals) == 1
    assert "does not return to it" in plan.refusals[0]


def test_a_status_moving_forward_is_an_update(doc):
    parsed = fr.parse_registry(doc)
    _series(doc, "sec_vol_gjr_skewt")["status"] = "active"
    doc["aggregates"][1].update(status="active", gate="")
    plan = fr.plan_sync(fr.parse_registry(doc), _state(parsed))
    assert not plan.refusals
    assert [s["code"] for s in plan.series_update] == ["sec_vol_gjr_skewt"]
    assert [a["code"] for a in plan.aggregates_update] == ["us_sic_35"]


def test_an_unknown_fu_model_ref_is_refused_and_a_known_one_accepted(doc):
    _series(doc, "ac_cma_building_block")["fu_model_ref"] = "us_equity_v1@1"
    parsed = fr.parse_registry(doc)
    assert fr.references(parsed)["fu_model_refs"] == ["us_equity_v1@1"]
    plan = fr.plan_sync(parsed, EMPTY)
    assert len(plan.refusals) == 1
    assert "fu_model_ref us_equity_v1@1 is not a fu model version" in plan.refusals[0]
    plan = fr.plan_sync(parsed, {**EMPTY, "fu_model_refs": {"us_equity_v1@1"}})
    assert not plan.refusals


def test_retiring_a_series_the_production_version_names_is_refused(doc):
    parsed = fr.parse_registry(doc)
    state = _state(parsed)
    state["models"][("us_vol_v1", "1")]["status"] = "production"
    _series(doc, "sec_vol_har_rv")["status"] = "retired"
    plan = fr.plan_sync(fr.parse_registry(doc), state)
    assert len(plan.refusals) == 1
    assert "named by the production version us_vol_v1@1" in plan.refusals[0]
    # The same retirement once no production version names it is an update.
    state["models"][("us_vol_v1", "1")]["status"] = "superseded"
    plan = fr.plan_sync(fr.parse_registry(doc), state)
    assert not plan.refusals
    assert [s["code"] for s in plan.series_update] == ["sec_vol_har_rv"]


def test_what_a_published_versions_series_means_cannot_change(doc):
    parsed = fr.parse_registry(doc)
    _series(doc, "sec_vol_har_rv")["stored_horizons"] = [63, 126]
    plan = fr.plan_sync(fr.parse_registry(doc), _state(parsed))
    assert len(plan.refusals) == 1 and "stored_horizons" in plan.refusals[0]
    # Under a draft version the same change is an update.
    plan = fr.plan_sync(fr.parse_registry(doc), _state(parsed, "draft"))
    assert not plan.refusals and len(plan.series_update) == 1


def test_references_outside_the_file_must_be_stored(doc):
    _series(doc, "sec_vol_gjr_skewt")["benchmark"] = "sec_vol_garch_t"
    doc["asset_classes"][0]["proxy_aggregate"] = "us_size_1"
    doc["asset_classes"].append(
        {
            "code": "reits",
            "name": "REITs",
            "construction": "proxy_security",
            "proxy_security_id": 4242,
        }
    )
    parsed = fr.parse_registry(doc)
    plan = fr.plan_sync(parsed, EMPTY)
    assert len(plan.refusals) == 3
    assert any("benchmark sec_vol_garch_t" in r for r in plan.refusals)
    assert any("proxy aggregate us_size_1" in r for r in plan.refusals)
    assert any("proxy_security_id 4242" in r for r in plan.refusals)
    stored = {
        **EMPTY,
        "series": {"sec_vol_garch_t": {"code": "sec_vol_garch_t"}},
        "aggregates": {"us_size_1": {"code": "us_size_1"}},
        "security_ids": {4242},
    }
    assert not fr.plan_sync(parsed, stored).refusals


def test_a_draft_model_may_change_and_be_published(doc):
    parsed = fr.parse_registry(doc)
    state = _state(parsed, "draft")
    doc["models"][1]["config"]["cma_inflation"] = 0.03
    doc["models"][0]["status"] = "published"
    plan = fr.plan_sync(fr.parse_registry(_rehash(doc)), state)
    assert not plan.refusals
    assert [m["name"] for m in plan.models_update] == ["us_cma_v1"]
    assert [m["name"] for m in plan.models_publish] == ["us_vol_v1"]


def test_the_same_configuration_under_another_label_is_refused(doc):
    parsed = fr.parse_registry(doc)
    state = _state(parsed)
    doc["models"] = [copy.deepcopy(doc["models"][0])]
    doc["models"][0]["version"] = "2"
    plan = fr.plan_sync(fr.parse_registry(doc), state)
    assert len(plan.refusals) == 1 and "same configuration" in plan.refusals[0]


# -- configuration ----------------------------------------------------------
def test_forecast_settings_default_and_read_the_file(tmp_path):
    cfg = FafnirConfig("/nonexistent/fafnirrc")
    assert cfg.forecast_store_dir == "var/fafnir/forecast"
    assert cfg.forecast_artifact_dir == "var/fafnir/forecast-artifacts"
    assert cfg.forecast_norn_state_dir == "var/fafnir/norn-state"
    assert cfg.forecast_norn_work_dir == "var/fafnir/norn-work"
    assert cfg.forecast_artifact_retention_days == 30
    # the release checkout beside fafnir and fu (ADR 0043 amendment, 2026-12-18)
    assert cfg.norn_bin == "/opt/norn/.venv/bin/norn"

    path = tmp_path / "fafnirrc"
    path.write_text(
        '[forecast]\nstore_dir = "/mnt/fafnir-data/forecast"\n'
        'artifact_dir = "/mnt/fafnir-data/forecast-artifacts"\n'
        'norn_state_dir = "/mnt/fafnir-data/norn-state"\n'
        'norn_work_dir = "/mnt/fafnir-data/norn-work"\n'
        "artifact_retention_days = 7\n",
        encoding="utf-8",
    )
    cfg = FafnirConfig(str(path))
    assert cfg.forecast_store_dir == "/mnt/fafnir-data/forecast"
    assert cfg.forecast_artifact_dir == "/mnt/fafnir-data/forecast-artifacts"
    assert cfg.forecast_norn_state_dir == "/mnt/fafnir-data/norn-state"
    assert cfg.forecast_norn_work_dir == "/mnt/fafnir-data/norn-work"
    assert cfg.forecast_artifact_retention_days == 7

    path.write_text("[forecast]\nartifact_retention_days = -1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="0 or more"):
        FafnirConfig(str(path)).forecast_artifact_retention_days


def test_config_get_prints_the_forecast_directories(tmp_path):
    from click.testing import CliRunner

    from fafnir import cli

    path = tmp_path / "fafnirrc"
    path.write_text(
        '[forecast]\nstore_dir = "/data/forecast"\nartifact_dir = "/data/fa"\n',
        encoding="utf-8",
    )
    cfg = FafnirConfig(str(path))
    for key, want in (
        ("forecast_store_dir", "/data/forecast"),
        ("forecast_artifact_dir", "/data/fa"),
    ):
        result = CliRunner().invoke(cli.config_get, [key], obj={"config": cfg})
        assert result.exit_code == 0, result.output
        assert result.output.strip() == want


def test_the_rc_file_documents_every_forecast_key():
    rc = (Path(__file__).resolve().parents[2] / "etc" / "fafnirrc").read_text("utf-8")
    section = rc.split("[forecast]", 1)[1].split("\n[", 1)[0]
    for key in (
        "store_dir",
        "artifact_dir",
        "norn_state_dir",
        "norn_work_dir",
        "artifact_retention_days",
    ):
        assert f"# {key} = " in section, key


# -- the expected derived horizons, VaR and ES (ADR 0044 §4) -------------------
HORIZONS = SCHEMAS / "examples" / "forecast-horizons.example.json"


def _closed_form(params: dict, var_h1: float, h: int, constants: dict) -> float:
    """V_t(h) by norn's methodology's closed forms (6.5 to h = 63, 6.6 above it),
    computed independently of the per-session definition the file was made from."""
    if "ewma_lambda" in params:
        return h * var_h1
    h0, delta, cap = (
        constants["blend_start_h"],
        constants["blend_delta"],
        constants["phi_cap"],
    )
    phi = params["alpha"] + params["beta"] + params["gamma"] * params["kappa"]
    vl = params["omega"] / (1 - phi)

    def exact(n: int) -> float:
        return n * vl + (var_h1 - vl) * (1 - phi**n) / (1 - phi)

    if h <= h0:
        return exact(h)
    vbar = params["long_run_var_shrunk"]
    phi_d, vl_d = (cap, vbar) if phi > cap else (phi, vl)
    j = h - h0
    return (
        exact(h0)
        + j * vbar
        + (vl_d - vbar) * delta * (1 - delta**j) / (1 - delta)
        + (var_h1 - vl_d)
        * delta
        * phi_d**h0
        * (1 - (delta * phi_d) ** j)
        / (1 - delta * phi_d)
    )


def test_the_expected_derived_values_follow_the_closed_forms():
    """The contract's expected values, which duk's forecast_horizons (VM-A9) and
    norn's term structure are both held to, agree with the closed forms: the
    sum of per-session variances the file was built from and the methodology's
    closed form are two computations of one number."""
    doc = json.loads(HORIZONS.read_text("utf-8"))
    constants = doc["constants"]
    assert {c["name"] for c in doc["cases"]} == {
        "garch_t_uncapped",
        "gjr_skewt_capped",
        "ewma_benchmark",
    }
    for case in doc["cases"]:
        p, want = case["params"], case["expected"]
        for h, value in want["variance"].items():
            got = _closed_form(p, case["var_h1"], int(h), constants)
            assert got == pytest.approx(value, rel=1e-11), (case["name"], h)
        # Cumulative variance always increases with h, across the blend too.
        values = [want["variance"][h] for h in sorted(want["variance"], key=int)]
        assert values == sorted(values)
        for h in ("1", "10"):
            sd = want["variance"][h] ** 0.5
            f = case["rf_log_return"][h]
            assert want["var"][h]["0.05"] == pytest.approx(-(f + p["z_q95"] * sd))
            assert want["var"][h]["0.01"] == pytest.approx(-(f + p["z_q99"] * sd))
            assert want["es"][h]["0.05"] == pytest.approx(p["z_es95"] * sd - f)
            assert want["es"][h]["0.01"] == pytest.approx(p["z_es99"] * sd - f)
            # ES beyond VaR at each level, both losses.
            for a in ("0.05", "0.01"):
                assert 0 < want["var"][h][a] < want["es"][h][a]
    capped = {c["name"]: c["expected"]["persistence_capped"] for c in doc["cases"]}
    assert capped == {
        "garch_t_uncapped": False,
        "gjr_skewt_capped": True,
        "ewma_benchmark": False,
    }


def test_the_expected_values_use_the_distributions_constants():
    """Normal for EWMA, Student t (the McNeil, Frey and Embrechts form) for
    GARCH-t: q_a = sqrt((nu-2)/nu) t_a, e_a = sqrt((nu-2)/nu) g(t_a)/a
    (nu + t_a^2)/(nu - 1)."""
    stats = pytest.importorskip("scipy.stats")
    cases = {c["name"]: c for c in json.loads(HORIZONS.read_text("utf-8"))["cases"]}
    ewma = cases["ewma_benchmark"]["params"]
    for a, q, e in ((0.05, "z_q95", "z_es95"), (0.01, "z_q99", "z_es99")):
        z = stats.norm.ppf(a)
        assert ewma[q] == pytest.approx(z, rel=1e-12)
        assert ewma[e] == pytest.approx(stats.norm.pdf(z) / a, rel=1e-12)
    garch = cases["garch_t_uncapped"]["params"]
    nu = garch["nu"]
    scale = ((nu - 2) / nu) ** 0.5
    for a, q, e in ((0.05, "z_q95", "z_es95"), (0.01, "z_q99", "z_es99")):
        t = stats.t.ppf(a, nu)
        assert garch[q] == pytest.approx(scale * t, rel=1e-12)
        assert garch[e] == pytest.approx(
            scale * stats.t.pdf(t, nu) / a * (nu + t * t) / (nu - 1), rel=1e-12
        )
