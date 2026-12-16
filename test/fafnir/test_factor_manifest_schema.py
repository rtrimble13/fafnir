"""The run-artifact manifest contract (ADR 0026 §2; fu ADR 0006).

``doc/schemas/factor-manifest.schema.json`` is the authoritative copy; ``fu``
vendors it and tests its own manifests against it. This test holds the schema
itself to JSON Schema, the example manifest to the schema, and the schema to the
things the loader will rely on.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

jsonschema = pytest.importorskip("jsonschema")

SCHEMAS = Path(__file__).resolve().parents[2] / "doc" / "schemas"


@pytest.fixture(scope="module")
def validator():
    schema = json.loads((SCHEMAS / "factor-manifest.schema.json").read_text("utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(
        schema, format_checker=jsonschema.FormatChecker()
    )


@pytest.fixture()
def manifest() -> dict:
    path = SCHEMAS / "examples" / "factor-manifest.example.json"
    return json.loads(path.read_text("utf-8"))


def test_the_example_manifest_is_valid(validator, manifest):
    assert not [e.message for e in validator.iter_errors(manifest)]


def test_the_example_names_every_file_of_the_artifact_contract(manifest):
    datasets = sorted(o["dataset"] for o in manifest["outputs"])
    assert datasets == [
        "descriptor",
        "diagnostic",
        "exposure",
        "factor_covariance",
        "factor_return",
        "index_level",
        "regression_stat",
    ]
    assert manifest["contract_version"] == 2


def test_the_example_manifest_names_the_example_registrys_model(manifest):
    registry = json.loads(
        (SCHEMAS / "examples" / "factor-registry.example.json").read_text("utf-8")
    )
    model = registry["models"][0]
    assert manifest["model"]["config_hash"] == model["config_hash"]
    assert (manifest["model"]["name"], manifest["model"]["version"]) == (
        model["name"],
        model["version"],
    )


def test_a_descriptor_only_run_has_no_model(validator, manifest):
    manifest["model"] = None
    manifest["outputs"] = [
        o for o in manifest["outputs"] if o["dataset"] == "descriptor"
    ]
    assert not list(validator.iter_errors(manifest))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda m: m.update(contract_version=3),
        lambda m: m.pop("run_id"),
        lambda m: m.update(run_id="not-a-uuid"),
        lambda m: m.update(run_type="nightly"),
        lambda m: m.update(date_from="2026-12-2"),
        lambda m: m.pop("inputs"),
        lambda m: m.update(outputs=[]),
        lambda m: m.update(unknown=1),
        lambda m: m["model"].pop("config_hash"),
        lambda m: m["model"].update(config_hash="abc"),
        lambda m: m["code"].pop("fu_git_sha"),
        lambda m: m["outputs"][0].update(sha256="xyz"),
        lambda m: m["outputs"][0].update(row_count=-1),
        lambda m: m["outputs"][0].update(columns=[]),
        # A path outside the contract's layout, and one that climbs out of it.
        lambda m: m["outputs"][0].update(path="descriptor/2026.parquet"),
        lambda m: m["outputs"][1].update(path="exposure/../../etc/x.parquet"),
        lambda m: m["outputs"][2].update(path="returns.parquet"),
        lambda m: m["inputs"][0].pop("sources"),
        lambda m: m["summary"].pop("sessions"),
        lambda m: m["summary"].update(sesions=3),  # a misspelled key is refused
    ],
)
def test_a_manifest_outside_the_contract_is_invalid(validator, manifest, mutate):
    bad = copy.deepcopy(manifest)
    mutate(bad)
    assert list(validator.iter_errors(bad))


def _exposure(manifest: dict) -> dict:
    return next(o for o in manifest["outputs"] if o["dataset"] == "exposure")


def test_contract_version_2_needs_market_cap_in_the_exposure_file(validator, manifest):
    """Version 2's one layout change (ADR 0026, amendment 2026-12-03): the
    exposure file carries the cap its exposures were standardized with."""
    for mutate in (
        lambda o: o.update(
            columns=[c for c in o["columns"] if c["name"] != "market_cap"]
        ),
        lambda o: next(c for c in o["columns"] if c["name"] == "market_cap").update(
            type="float"
        ),
    ):
        bad = copy.deepcopy(manifest)
        mutate(_exposure(bad))
        assert list(validator.iter_errors(bad))


def test_contract_version_1_is_still_read_without_market_cap(validator, manifest):
    """A version 1 manifest validates without the column: fafnir still loads
    version 1 runs, with the cap-weighted mean left unchecked."""
    old = copy.deepcopy(manifest)
    old["contract_version"] = 1
    exposure = _exposure(old)
    exposure["columns"] = [c for c in exposure["columns"] if c["name"] != "market_cap"]
    assert not [e.message for e in validator.iter_errors(old)]
