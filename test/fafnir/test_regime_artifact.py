"""The regime artifact against the contract, without the database (EI-14, #349).

``fafnir.regime.artifact`` holds an artifact to everything that needs no
database; ``fafnir.regime.load``'s pure parts (the input comparison, the
probability check) are here too. The roadmap's tests: a non-converged run is
refused, and a smoothed-probability artifact, or one carrying an in-sample path,
is refused. Every artifact is SYNTHETIC (regime_artifacts.py).
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from test.fafnir import regime_artifacts as ra

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from fafnir.regime import load as rl
from fafnir.regime.artifact import (
    RegimeArtifactInvalid,
    input_digest,
    open_regime_artifact,
    regime_config_hash,
)

ROOT = Path(__file__).resolve().parents[2]
D = dt.date.fromisoformat


def test_the_packaged_schema_is_doc_schemas():
    packaged = ROOT / "src" / "fafnir" / "regime" / "schemas"
    doc = ROOT / "doc" / "schemas" / "regime-manifest.schema.json"
    assert (packaged / doc.name).read_bytes() == doc.read_bytes()


def test_the_hash_and_digest_rules_are_the_readmes():
    m = ra.example()
    assert regime_config_hash(m["model"]["document"]) == m["model"]["config_hash"]
    assert (
        input_digest([(D("1960-03-01"), "-0.0012"), (D("1960-02-01"), "0.0031")])
        == "1ff19ce3bcd9c71552ed51ca27082a600ce66f5f0bfc9cc723e715adbe070354"
    )


def test_a_converged_artifact_opens(tmp_path):
    art = open_regime_artifact(ra.write(tmp_path / "run"))
    assert art.label == "us_cycle_v1@1"
    assert [p.state for p in art.probabilities] == ["contraction", "expansion"]
    assert [p.probability for p in art.probabilities] == [0.125, 0.875]
    assert art.parameters_record()["p_expansion_stay"] == {
        "estimate": 0.97,
        "standard_error": 0.01,
    }
    assert len(art.manifest_sha256) == 64


def _refused(directory) -> str:
    with pytest.raises(RegimeArtifactInvalid) as exc:
        open_regime_artifact(directory)
    return str(exc.value)


def test_a_refused_run_is_never_loaded(tmp_path):
    run = ra.write(tmp_path / "run")
    for f in ("probability.parquet", "parameter.parquet"):
        (run / f).unlink()

    def refuse(m):
        m["convergence"].update(
            status="refused",
            reason="sigma_at_floor",
            detail="sigma at its floor",
            best_start=None,
        )
        m["outputs"] = []

    ra.rewrite(run, refuse)
    assert "did not converge (sigma_at_floor" in _refused(run)


def test_a_smoothed_file_beside_the_two_is_refused(tmp_path):
    run = ra.write(tmp_path / "run")
    pq.write_table(pa.table({"p": [0.5]}), run / "smoothed.parquet")
    assert "smoothed.parquet: not a file the manifest lists" in _refused(run)


def test_a_smoothed_dataset_in_the_manifest_is_refused(tmp_path):
    run = ra.write(tmp_path / "run")

    def add(m):
        extra = dict(m["outputs"][0], path="smoothed.parquet", dataset="smoothed")
        m["outputs"].append(extra)

    ra.rewrite(run, add)
    assert "does not match the regime contract" in _refused(run)


def test_an_in_sample_path_is_refused(tmp_path):
    # Two rows, as the contract counts them, but the second is an earlier month
    # re-filtered with today's parameters: an in-sample path.
    rows = [
        {
            "as_of": D("2026-12-14"),
            "reference_month": D("2026-10-01"),
            "state": "contraction",
            "probability": 0.1,
        },
        {
            "as_of": D("2026-12-14"),
            "reference_month": D("2026-09-01"),
            "state": "expansion",
            "probability": 0.9,
        },
    ]
    run = ra.write(tmp_path / "run", prob_rows=rows)
    assert "never an in-sample path" in _refused(run)


def test_an_edited_document_is_refused(tmp_path):
    run = ra.write(tmp_path / "run")
    ra.rewrite(run, lambda m: m["model"]["document"]["starts"].update(seed=1))
    assert "the document hashes to" in _refused(run)


def test_a_version_2_artifact_with_an_outlier_limit_opens(tmp_path):
    limit = {"outliers": {"rule": "limit_to_median_mad", "max_robust_sd": 4}}
    run = ra.write(
        tmp_path / "run",
        document_changes=limit,
        manifest_changes={"contract_version": 2},
    )
    art = open_regime_artifact(run)
    assert art.manifest["model"]["document"]["outliers"] == limit["outliers"]
    # The same document under version 1 is outside the contract.
    ra.rewrite(run, lambda m: m.update(contract_version=1))
    _refused(run)


def test_a_changed_file_is_refused(tmp_path):
    run = ra.write(tmp_path / "run")
    ra.write(tmp_path / "other", probabilities=(0.5, 0.5))
    (run / "probability.parquet").write_bytes(
        (tmp_path / "other" / "probability.parquet").read_bytes()
    )
    assert "is not the manifest's" in _refused(run)


def test_states_out_of_order_are_refused(tmp_path):
    rows = [
        {
            "as_of": D("2026-12-14"),
            "reference_month": D("2026-10-01"),
            "state": s,
            "probability": p,
        }
        for s, p in (("expansion", 0.9), ("contraction", 0.1))
    ]
    assert "in that order" in _refused(ra.write(tmp_path / "run", prob_rows=rows))


def test_a_factor_manifest_is_sent_to_the_factor_loader(tmp_path):
    run = ra.write(tmp_path / "run")
    ra.rewrite(run, lambda m: m.update(kind="factor"))
    assert "fafnir factor load" in _refused(run)


def test_a_daily_run_on_a_lag_rule_value_is_refused(tmp_path):
    run = ra.write(tmp_path / "run")
    ra.rewrite(run, lambda m: m["input"].update(real_time="dated", dated_by_rule=1))
    assert "does not match the regime contract" in _refused(run)


def test_the_reference_age_is_checked(tmp_path):
    run = ra.write(tmp_path / "run")
    ra.rewrite(run, lambda m: m.update(reference_age_months=1))
    assert "reference_age_months is 1" in _refused(run)


# ---------------------------------------------------------------------------
# The loader's pure checks
# ---------------------------------------------------------------------------
def _rows(values, start="2026-01-01", realtime="2026-12-11"):
    out = []
    month = D(start)
    for v in values:
        out.append(
            {
                "obs_date": month,
                "value_exact": v,
                "realtime_start": D(realtime),
                "dated_by_rule": False,
                "strict_gap": False,
                "derivation_version": 1,
            }
        )
        month = (month + dt.timedelta(days=32)).replace(day=1)
    return out


def _record(rows) -> dict:
    s = rl._summarize(rows)
    return {
        k: s[k]
        for k in (
            "first_month",
            "last_month",
            "months",
            "last_realtime_start",
            "dated_by_rule",
            "values_sha256",
        )
    }


def test_the_input_comparison_agrees_with_the_same_rows(tmp_path):
    rows = _rows([None, "0.001", "-0.002", "0.003"])
    record = _record(rows)
    assert record["first_month"] == "2026-02-01"  # the leading null is outside
    assert record["months"] == 3
    art = open_regime_artifact(
        ra.write(tmp_path / "run", start_month="2026-01-01", input_record=record)
    )
    assert rl.compare_input(art, rows) == {}


def test_the_input_comparison_names_every_difference(tmp_path):
    rows = _rows([None, "0.001", "-0.002", "0.003"])
    art = open_regime_artifact(
        ra.write(tmp_path / "run", start_month="2026-01-01", input_record=_record(rows))
    )
    revised = [dict(r) for r in rows]
    revised[2]["value_exact"] = "-0.0021"
    revised[3]["realtime_start"] = D("2026-12-12")
    diffs = rl.compare_input(art, revised)
    assert set(diffs) == {"values_sha256", "last_realtime_start"}
    later = rows + _rows(["0.004"], start="2026-05-01")
    assert set(rl.compare_input(art, later)) >= {"last_month", "months"}
    v2 = [dict(r, derivation_version=2) for r in rows]
    assert set(rl.compare_input(art, v2)) == {"derivation_version"}
    gap = [dict(r) for r in rows]
    gap[1]["strict_gap"] = True
    assert set(rl.compare_input(art, gap)) == {"strict_gaps"}


@pytest.mark.parametrize(
    "probs, reason",
    [
        ((0.2, 0.8), None),
        ((0.2, 0.7), "the states do not sum to 1"),
        ((-0.1, 1.1), "outside [0, 1]"),
        ((float("nan"), 1.0), "outside [0, 1]"),
    ],
)
def test_the_probability_check(tmp_path, probs, reason):
    art = open_regime_artifact(ra.write(tmp_path / "run", probabilities=probs))
    found = rl.probability_conditions(art)
    assert [c["reason"] for c in found] == ([reason] if reason else [])


def test_the_load_result_says_what_the_rows_are(tmp_path):
    out = rl.load_regime_artifact("unused", tmp_path / "missing").as_dict()
    assert out["status"] == "invalid" and out["exit_code"] == 3
    assert out["label"] == "filtered probability; not a forecast"
    assert json.dumps(out)
