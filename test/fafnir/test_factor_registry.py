"""The factor registry file: its hash, its refusals and what a sync plans (M2).

Unit tests: nothing here needs a database. The stored registry is handed to
``plan_sync`` as the dicts the repository would return.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from fafnir.config import FafnirConfig
from fafnir.factor import registry as fr

SCHEMAS = Path(__file__).resolve().parents[2] / "doc" / "schemas"
EXAMPLE = SCHEMAS / "examples" / "factor-registry.example.json"

#: The example model's hash. Pinned: ``fu`` computes the same hash from the same
#: file, so a change here is a change to the contract between the two.
EXAMPLE_HASH = "0001f1cc35eca239ca028e1ca6a2223c66be87c7a8de9ecfd514c3bbc3fe7016"


@pytest.fixture()
def doc() -> dict:
    return json.loads(EXAMPLE.read_text("utf-8"))


def _rehash(doc: dict) -> dict:
    """Give every model the hash of what it now says."""
    for model in doc["models"]:
        model.setdefault("status", "draft")
        normal = {
            **model,
            "factors": [
                {
                    "definition_version": "",
                    "orthogonalize_against": [],
                    "descriptor_weights": {},
                    **f,
                }
                for f in model["factors"]
            ],
        }
        model["config_hash"] = fr.config_hash(normal)
    return doc


def _state(registry: dict, status: str = "published") -> dict:
    """The stored registry after ``registry`` was synced, every model ``status``."""
    return {
        "factors": {f["code"]: dict(f) for f in registry["factors"]},
        "models": {
            (m["name"], m["version"]): {
                "name": m["name"],
                "version": m["version"],
                "status": status,
                "config_hash": m["config_hash"],
                "indices": {(x["factor"], x["method"]): dict(x) for x in m["indices"]},
            }
            for m in registry["models"]
        },
    }


# -- the hash ---------------------------------------------------------------
def test_the_example_models_hash_is_the_pinned_one(doc):
    parsed = fr.parse_registry(doc)
    assert parsed["models"][0]["config_hash"] == EXAMPLE_HASH
    assert fr.config_hash(parsed["models"][0]) == EXAMPLE_HASH


def test_canonical_json_is_sorted_compact_and_refuses_nan():
    assert fr.canonical_json({"b": 1, "a": [1.5, "é"]}) == '{"a":[1.5,"é"],"b":1}'
    with pytest.raises(ValueError):
        fr.canonical_json({"x": float("nan")})


def test_a_number_has_one_spelling_whatever_wrote_it(doc):
    # 5.0 and 5 are one number: a config that went through JSONB, YAML or another
    # language's JSON writer must keep its hash.
    assert fr.canonical_json({"k": 5.0, "w": [1.0, 0.25]}) == '{"k":5,"w":[1,0.25]}'
    assert fr.canonical_json({"flag": True}) == '{"flag":true}'
    with pytest.raises(ValueError):
        fr.canonical_json({"x": float("inf")})
    model = fr.parse_registry(doc)["models"][0]
    respelled = json.loads(
        json.dumps(model),
        parse_float=lambda t: int(float(t)) if float(t).is_integer() else float(t),
    )
    assert fr.config_hash(respelled) == fr.config_hash(model) == EXAMPLE_HASH


def test_a_factors_absent_or_null_optional_fields_hash_as_their_defaults():
    def model(**factor):
        return {
            "model_family": "barra_xs",
            "start_date": "1999-01-04",
            "config": {"k": 5},
            "factors": [{"code": "size", "role": "style", "position": 1, **factor}],
        }

    spelled = model(
        definition_version="", orthogonalize_against=[], descriptor_weights={}
    )
    absent = model()
    null = model(
        definition_version=None, orthogonalize_against=None, descriptor_weights=None
    )
    assert fr.config_hash(absent) == fr.config_hash(null) == fr.config_hash(spelled)
    assert fr.config_hash(model(definition_version="2")) != fr.config_hash(spelled)


def test_the_hash_covers_what_changes_outputs_and_nothing_else(doc):
    model = fr.parse_registry(doc)["models"][0]
    base = fr.config_hash(model)

    def changed(mutate) -> bool:
        other = copy.deepcopy(model)
        mutate(other)
        return fr.config_hash(other) != base

    assert changed(lambda m: m["config"]["winsorize"].update(k=3.0))
    assert changed(lambda m: m.update(start_date="2001-01-02"))
    assert changed(lambda m: m["factors"][3].update(definition_version="2"))
    assert changed(lambda m: m["factors"][5].update(orthogonalize_against=["beta"]))
    assert changed(lambda m: m["factors"].pop())
    # A label, a status or an index definition changes no number.
    assert not changed(lambda m: m.update(name="other", version="9", status="draft"))
    assert not changed(lambda m: m["indices"].clear())
    # Nor does the order the factors are listed in: position is the order.
    assert not changed(lambda m: m["factors"].reverse())


# -- what the file must be ---------------------------------------------------
def test_the_example_parses_and_fills_in_defaults(doc):
    del doc["factors"][0]["description"]
    del doc["factors"][0]["status"]
    parsed = fr.parse_registry(doc)
    assert parsed["factors"][0]["description"] == ""
    assert parsed["factors"][0]["status"] == "research"
    assert [f["position"] for f in parsed["models"][0]["factors"]] == list(range(6))


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda d: d.update(registry_version=2), "registry_version is 2"),
        (lambda d: d.update(extra=1), "unknown key"),
        (lambda d: d["factors"][0].update(code="Market"), "lower case"),
        (lambda d: d["factors"][0].update(factor_family="macro"), "factor_family"),
        (lambda d: d["factors"].append(dict(d["factors"][0])), "listed twice"),
        (lambda d: d["factors"][0].update(lookback_sessions=True), "must be int"),
        (lambda d: d["models"][0].update(status="production"), "set by fafnir"),
        (lambda d: d["models"][0]["factors"][5].update(position=9), "0 to 5"),
        (lambda d: d["models"][0]["factors"][1].update(role="market"), "more than one"),
        (
            lambda d: d["models"][0]["factors"][5].update(
                orthogonalize_against=["momentum"]
            ),
            "orthogonalized against momentum",
        ),
        (lambda d: d["models"][0]["factors"][0].update(code="nope"), "not in the file"),
        (lambda d: d["models"][0]["indices"][0].update(factor="market_x"), "index on"),
        (lambda d: d["models"][0]["indices"][0].update(base_level=0), "positive"),
        (lambda d: d["models"][0].update(start_date="1999-13-01"), "YYYY-MM-DD"),
    ],
)
def test_a_malformed_file_is_refused_naming_the_place(doc, mutate, message):
    mutate(doc)
    with pytest.raises(fr.RegistryRefused, match=message):
        fr.parse_registry(doc)


def test_a_hash_that_does_not_match_the_model_is_refused(doc):
    doc["models"][0]["config"]["winsorize"]["k"] = 4.0
    with pytest.raises(fr.RegistryRefused, match="hash disagree"):
        fr.parse_registry(doc)


def test_text_that_is_not_json_is_refused():
    with pytest.raises(fr.RegistryRefused, match="not JSON"):
        fr.load_registry("{")


# -- the schema and the parser agree ----------------------------------------
def test_the_json_schema_accepts_the_example_and_the_parsers_refusals(doc):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((SCHEMAS / "factor-registry.schema.json").read_text("utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    jsonschema.Draft202012Validator.check_schema(schema)
    assert not list(validator.iter_errors(doc))

    for mutate in (
        lambda d: d.update(registry_version=2),
        lambda d: d.update(extra=1),
        lambda d: d["factors"][0].update(code="Market"),
        lambda d: d["factors"][0].update(factor_family="macro"),
        lambda d: d["models"][0].update(status="production"),
        lambda d: d["models"][0]["factors"][0].update(role="other"),
        lambda d: d["models"][0]["indices"][0].update(base_level=0),
        lambda d: d["models"][0].pop("config_hash"),
    ):
        bad = copy.deepcopy(doc)
        mutate(bad)
        assert list(validator.iter_errors(bad)), "the schema accepted a refused file"
        with pytest.raises(fr.RegistryRefused):
            fr.parse_registry(bad)


# -- planning ---------------------------------------------------------------
def test_an_empty_registry_takes_everything(doc):
    plan = fr.plan_sync(fr.parse_registry(doc), {"factors": {}, "models": {}})
    assert not plan.refusals
    assert len(plan.factors_add) == 7
    assert [m["name"] for m in plan.models_add] == ["example_model"]
    assert len(plan.indices_add) == 3
    assert plan.changes == 11


def test_a_second_sync_of_the_same_file_plans_nothing(doc):
    parsed = fr.parse_registry(doc)
    plan = fr.plan_sync(parsed, _state(parsed))
    assert plan.changes == 0 and not plan.refusals
    assert plan.factors_unchanged == 7 and plan.models_unchanged == 1


def test_a_factor_may_change_and_a_missing_one_is_left_alone(doc):
    parsed = fr.parse_registry(doc)
    state = _state(parsed)
    state["factors"]["old_factor"] = {"code": "old_factor"}
    doc["factors"][6]["status"] = "retired"
    plan = fr.plan_sync(fr.parse_registry(doc), state)
    assert [f["code"] for f in plan.factors_update] == ["quality_candidate"]
    assert plan.factors_not_in_file == ["old_factor"]
    assert not plan.refusals


@pytest.mark.parametrize("status", ["published", "production", "superseded"])
def test_a_published_models_configuration_cannot_change(doc, status):
    state = _state(fr.parse_registry(doc), status)
    doc["models"][0]["config"]["winsorize"]["k"] = 3.0
    plan = fr.plan_sync(fr.parse_registry(_rehash(doc)), state)
    assert len(plan.refusals) == 1
    assert status in plan.refusals[0] and "new model version" in plan.refusals[0]
    assert not plan.models_update


def test_a_published_models_factor_set_cannot_change(doc):
    state = _state(fr.parse_registry(doc))
    doc["models"][0]["factors"].pop()
    doc["models"][0]["indices"].pop()
    plan = fr.plan_sync(fr.parse_registry(_rehash(doc)), state)
    assert plan.refusals and "cannot change" in plan.refusals[0]


def test_a_draft_model_may_change_and_be_published(doc):
    state = _state(fr.parse_registry(doc), "draft")
    plan = fr.plan_sync(fr.parse_registry(doc), state)
    assert [m["name"] for m in plan.models_publish] == ["example_model"]

    doc["models"][0]["config"]["winsorize"]["k"] = 3.0
    plan = fr.plan_sync(fr.parse_registry(_rehash(doc)), state)
    assert [m["name"] for m in plan.models_update] == ["example_model"]
    assert not plan.refusals


def test_a_published_model_does_not_return_to_draft(doc):
    state = _state(fr.parse_registry(doc))
    doc["models"][0]["status"] = "draft"
    plan = fr.plan_sync(fr.parse_registry(doc), state)
    assert plan.refusals and "return to draft" in plan.refusals[0]


def test_the_same_configuration_under_another_label_is_refused(doc):
    state = _state(fr.parse_registry(doc))
    doc["models"][0]["version"] = "2"
    plan = fr.plan_sync(fr.parse_registry(doc), state)
    assert plan.refusals and "same model version" in plan.refusals[0]
    assert not plan.models_add


def test_a_published_models_index_cannot_be_rebased_but_one_can_be_added(doc):
    state = _state(fr.parse_registry(doc))
    doc["models"][0]["indices"][0]["base_level"] = 1000.0
    doc["models"][0]["indices"].append(
        {
            "factor": "market",
            "method": "pure_factor",
            "base_date": "1999-01-04",
            "base_level": 100.0,
        }
    )
    plan = fr.plan_sync(fr.parse_registry(doc), state)
    assert len(plan.refusals) == 1 and "re-based" in plan.refusals[0]
    assert [x["factor"] for _, x in plan.indices_add] == ["market"]


# -- configuration ----------------------------------------------------------
def test_factor_settings_default_and_read_the_file(tmp_path):
    cfg = FafnirConfig("/nonexistent/fafnirrc")
    assert cfg.factor_store_dir == "var/fafnir/factor"
    assert cfg.factor_artifact_dir == "var/fafnir/factor-artifacts"
    assert cfg.factor_artifact_retention_days == 30

    path = tmp_path / "fafnirrc"
    path.write_text(
        '[factor]\nstore_dir = "/mnt/fafnir-data/factor"\n'
        'artifact_dir = "/mnt/fafnir-data/factor-artifacts"\n'
        "artifact_retention_days = 7\n",
        encoding="utf-8",
    )
    cfg = FafnirConfig(str(path))
    assert cfg.factor_store_dir == "/mnt/fafnir-data/factor"
    assert cfg.factor_artifact_dir == "/mnt/fafnir-data/factor-artifacts"
    assert cfg.factor_artifact_retention_days == 7

    path.write_text("[factor]\nartifact_retention_days = -1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="0 or more"):
        FafnirConfig(str(path)).factor_artifact_retention_days
