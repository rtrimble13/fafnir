"""The regime run-artifact manifest contract (ADR 0036 §1; fu ADR 0012, decision 19).

``doc/schemas/regime-manifest.schema.json`` is the authoritative copy; fu vendors it
and tests its own manifests against it. This test holds the schema itself to JSON
Schema, the example manifest to the schema, the example's hash to its model document,
and the schema to the rules the loader relies on: a run carries one month's filtered
probabilities and its parameters, nothing smoothed, no path and no projection
(EI-R15); a refused run carries no file; only a research run reads values dated by a
lag rule.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from fafnir.factor.registry import canonical_json

jsonschema = pytest.importorskip("jsonschema")

SCHEMAS = Path(__file__).resolve().parents[2] / "doc" / "schemas"

#: The example's model document hashes to this (doc/schemas/README.md); fu
#: reproduces it on its own side.
EXAMPLE_HASH = "1ea07e6235b66393745fe7759cb6092de179b4f3ffcc32d7ba71da8f9ac6e5d2"


@pytest.fixture(scope="module")
def validator():
    schema = json.loads((SCHEMAS / "regime-manifest.schema.json").read_text("utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(
        schema, format_checker=jsonschema.FormatChecker()
    )


@pytest.fixture()
def manifest() -> dict:
    path = SCHEMAS / "examples" / "regime-manifest.example.json"
    return json.loads(path.read_text("utf-8"))


def _sha(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def test_the_example_manifest_is_valid(validator, manifest):
    assert not [e.message for e in validator.iter_errors(manifest)]
    assert manifest["contract_version"] == 1
    assert manifest["kind"] == "regime"


def test_the_example_hash_is_its_documents(manifest):
    assert manifest["model"]["config_hash"] == _sha(manifest["model"]["document"])
    assert manifest["model"]["config_hash"] == EXAMPLE_HASH
    assert manifest["model"]["document"]["name"] == manifest["model"]["name"]


def test_a_changed_parameter_changes_the_hash(manifest):
    document = copy.deepcopy(manifest["model"]["document"])
    document["starts"]["seed"] += 1
    assert _sha(document) != EXAMPLE_HASH
    # An integral float is the same number, with the same hash.
    document = copy.deepcopy(manifest["model"]["document"])
    document["estimation"]["max_iter"] = 500.0
    assert _sha(document) == EXAMPLE_HASH


def test_the_input_digest_rule_is_pinned():
    rows = [["1960-02-01", "0.0031"], ["1960-03-01", "-0.0012"]]
    assert (
        _sha(rows) == "1ff19ce3bcd9c71552ed51ca27082a600ce66f5f0bfc9cc723e715adbe070354"
    )


def test_the_window_and_reference_month_agree_in_the_example(manifest):
    assert manifest["reference_month"] == manifest["window"]["last_month"]
    assert manifest["window"]["last_month"] == manifest["input"]["last_month"]


def test_a_refused_run_is_valid_with_no_file(validator, manifest):
    refused = copy.deepcopy(manifest)
    refused["convergence"].update(
        status="refused",
        reason="sigma_at_floor",
        detail="the contraction standard deviation is at its floor",
        best_start=None,
        loglik=None,
        grad_norm=None,
    )
    refused["outputs"] = []
    assert not [e.message for e in validator.iter_errors(refused)]
    # ...and a refused run with its files, or with no reason, is not.
    with_files = copy.deepcopy(refused)
    with_files["outputs"] = manifest["outputs"]
    assert list(validator.iter_errors(with_files))
    no_reason = copy.deepcopy(refused)
    no_reason["convergence"]["reason"] = None
    assert list(validator.iter_errors(no_reason))


def test_a_research_run_may_read_values_dated_by_rule(validator, manifest):
    research = copy.deepcopy(manifest)
    research["run_type"] = "research"
    research["input"].update(real_time="dated", dated_by_rule=14)
    assert not list(validator.iter_errors(research))
    for run_type in ("daily", "backfill"):
        research["run_type"] = run_type
        assert list(validator.iter_errors(research)), run_type


def test_version_2_is_a_document_with_an_outlier_limit_and_only_that(
    validator, manifest
):
    limit = {"rule": "limit_to_median_mad", "max_robust_sd": 4}
    two = copy.deepcopy(manifest)
    two["contract_version"] = 2
    two["model"]["document"]["outliers"] = limit
    assert not [e.message for e in validator.iter_errors(two)]
    assert _sha(two["model"]["document"]) != EXAMPLE_HASH
    # The limit under version 1, or version 2 without it, is neither.
    one = copy.deepcopy(two)
    one["contract_version"] = 1
    assert list(validator.iter_errors(one))
    for bad in ({**limit, "max_robust_sd": 0}, {**limit, "rule": "drop"}, {}):
        two["model"]["document"]["outliers"] = bad
        assert list(validator.iter_errors(two)), bad


def _output(m: dict, dataset: str) -> dict:
    return next(o for o in m["outputs"] if o["dataset"] == dataset)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda m: m.update(contract_version=2),
        lambda m: m.update(kind="factor"),
        lambda m: m.pop("run_id"),
        lambda m: m.update(run_type="nightly"),
        lambda m: m.update(as_of="2026-12-1"),
        lambda m: m.update(reference_month="2026-10-31"),
        lambda m: m.update(unknown=1),
        lambda m: m["model"].update(config_hash="abc"),
        lambda m: m["model"].pop("document"),
        lambda m: m["model"]["document"].update(probit=True),
        lambda m: m["model"]["document"]["specification"].update(ar_order=1),
        lambda m: m["model"]["document"]["starts"].update(split_quantiles=[0.0]),
        lambda m: m["input"].pop("values_sha256"),
        lambda m: m["input"].update(grid="month_end"),
        lambda m: m["convergence"].update(status="converged", best_start=None),
        lambda m: m["convergence"]["starts"][0].update(origin="nber 1"),
        lambda m: m["code"].pop("fu_git_sha"),
        lambda m: m.update(inputs=[]),
        lambda m: m["inputs"][0].pop("sources"),
        # Only its two files, each exactly as the contract lays it out.
        lambda m: m.update(outputs=m["outputs"][:1]),
        lambda m: m["outputs"].append(dict(m["outputs"][0])),
        lambda m: _output(m, "probability").update(row_count=3),
        lambda m: _output(m, "probability").update(path="x/probability.parquet"),
        lambda m: _output(m, "parameter").update(row_count=5),
        lambda m: _output(m, "probability")["columns"].append(
            {"name": "smoothed", "type": "double"}
        ),
        lambda m: _output(m, "probability")["columns"].append(
            {"name": "predicted", "type": "double"}
        ),
    ],
)
def test_a_manifest_outside_the_contract_is_invalid(validator, manifest, mutate):
    bad = copy.deepcopy(manifest)
    mutate(bad)
    assert list(validator.iter_errors(bad))


@pytest.mark.parametrize("dataset", ["smoothed", "path", "predicted", "forecast"])
def test_no_dataset_holds_a_smoothed_path_or_projected_probability(
    validator, manifest, dataset
):
    """EI-R15 and ADR 0036 §2: the contract has no place for any of them."""
    bad = copy.deepcopy(manifest)
    bad["outputs"].append(
        {
            "path": f"{dataset}.parquet",
            "dataset": dataset,
            "sha256": "0" * 64,
            "row_count": 2,
            "columns": [{"name": "probability", "type": "double"}],
        }
    )
    assert list(validator.iter_errors(bad))
