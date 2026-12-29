"""The factor DQ checks over a run's outputs, and the artifact contract (ADR 0029
§5, ADR 0026 §1-§2; milestone M6).

No database. Each run-level check passes on a run `fu` wrote (the fixture artifacts,
test/fixtures/factor/README.md) and trips on a copy of it changed to break exactly
the property the check states. The contract tests hold the package's schema copies
to doc/schemas and every fixture manifest to the schema.
"""

from __future__ import annotations

import copy
import dataclasses
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest

from fafnir.factor import artifact as fa
from fafnir.factor import checks as fc

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "test" / "fixtures" / "factor"
SCHEMAS = ROOT / "doc" / "schemas"


def _registry() -> dict:
    return json.loads((FIXTURES / "registry.json").read_text("utf-8"))


def _run_data(name: str = "run1") -> fc.RunData:
    art = fa.open_artifact(FIXTURES / name)
    model = _registry()["models"][0]
    styles = [
        f["code"]
        for f in sorted(model["factors"], key=lambda f: f["position"])
        if f["role"] == "style"
    ]
    exposure = art.large("exposure")
    return fc.RunData(
        run_id=art.run_id,
        sessions=sorted(set(exposure["date"])),
        styles=styles,
        exposure=exposure,
        factor_return=art.small("factor_return"),
        regression_stat=art.small("regression_stat"),
        index_level=art.small("index_level"),
        index_defs={
            (x["factor"], x["method"]): (
                pd.Timestamp(x["base_date"]).date(),
                x["base_level"],
            )
            for x in model["indices"]
        },
        summary=art.manifest["summary"],
    )


@pytest.fixture()
def run() -> fc.RunData:
    return _run_data()


def _checks(conditions, name):
    return [c for c in conditions if c.check == name]


# -- the contract --------------------------------------------------------------
@pytest.mark.parametrize(
    "name", ["factor-manifest.schema.json", "factor-registry.schema.json"]
)
def test_the_packaged_schemas_are_doc_schemas(name):
    packaged = ROOT / "src" / "fafnir" / "factor" / "schemas" / name
    assert packaged.read_bytes() == (SCHEMAS / name).read_bytes()


@pytest.mark.parametrize("name", ["run1", "run2", "run2b"])
def test_fus_artifacts_meet_the_contract(name):
    art = fa.open_artifact(FIXTURES / name)
    assert art.manifest["contract_version"] == 2
    assert {o.dataset for o in art.outputs} == {
        "descriptor",
        "exposure",
        *fa.SMALL_DATASETS,
    }


def test_the_example_manifest_and_registry_validate():
    import jsonschema

    jsonschema.validate(
        json.loads((SCHEMAS / "examples" / "factor-manifest.example.json").read_text()),
        fa.manifest_schema(),
    )
    jsonschema.validate(_registry(), fa.registry_schema())


# -- every check passes on what fu wrote ------------------------------------------
@pytest.mark.parametrize("name", ["run1", "run2", "run2b"])
def test_every_run_level_check_passes_on_fus_runs(name):
    data = _run_data(name)
    if name != "run1":
        # A continuing run starts from the levels its predecessor left.
        first = _run_data("run1")
        last = (
            first.index_level.sort_values("date")
            .groupby(["factor_code", "method"])["level"]
            .last()
        )
        data.prev_levels = last.to_dict()
        e = first.exposure
        data.prev_industry = e[e["date"] == max(e["date"])].set_index("security_id")[
            "industry_code"
        ]
    assert fc.run_checks(data) == []


# -- and trips on a run broken to fail it ------------------------------------------
def test_coverage_trips_on_a_session_without_rows(run):
    gone = run.sessions[5]
    run.exposure = run.exposure[run.exposure["date"] != gone]
    found = _checks(fc.check_coverage(run), "factor_coverage")
    errors = [c.key for c in found if c.severity == "error"]
    assert {"run_id": run.run_id, "date": str(gone)} in errors
    # The manifest's counts no longer describe the files either.
    assert {"run_id": run.run_id, "summary": "security_dates"} in errors
    # and every security now has a one-session hole, a warning each.
    assert {c.severity for c in found if "security_id" in c.key} == {"warn"}


def test_an_exit_row_is_counted_in_security_dates_not_per_day(run):
    # fu's summary: security_dates counts every exposure row, securities_per_day
    # the covered ones. An exit row (covered false) on the busiest day is in the
    # first count and not the second (the M9 pilot's 1999 run, 2026-12-19).
    e = run.exposure
    per_day = e.groupby("date").size()
    busiest = per_day.idxmax()
    row = e[e["date"] == busiest].iloc[[0]].copy()
    row["security_id"] = int(e["security_id"].max()) + 1
    row["covered"] = False
    run.exposure = pd.concat([e, row], ignore_index=True)
    run.summary = dict(run.summary, security_dates=run.summary["security_dates"] + 1)
    assert _checks(fc.check_coverage(run), "factor_coverage") == []
    # Counted as covered, the same row is one the manifest does not describe.
    run.exposure.loc[run.exposure.index[-1], "covered"] = True
    keys = [c.key for c in fc.check_coverage(run) if c.severity == "error"]
    assert keys == [{"run_id": run.run_id, "summary": "securities_per_day"}]


def test_coverage_warns_of_a_hole_in_a_securitys_coverage(run):
    sid = int(run.exposure["security_id"].iloc[0])
    hole = (run.exposure["security_id"] == sid) & (
        run.exposure["date"] == run.sessions[3]
    )
    run.exposure = run.exposure[~hole]
    run.summary = None  # the counts no longer match the manifest either
    found = fc.check_coverage(run)
    assert [c.severity for c in found] == ["warn"]
    assert found[0].key["security_id"] == str(sid)


def test_a_holes_key_does_not_move_with_the_span_judged(run):
    # The nightly's span ends a session later every night. A key that moved with it
    # made every accepted hole a new flag the next night (2026-12-29).
    sid = int(run.exposure["security_id"].iloc[0])
    run.key_base = {"model": "m.1"}
    run.summary = None

    def key(missing, first=0, last=len(run.sessions)):
        sessions = run.sessions[first:last]
        e = run.exposure[run.exposure["date"].isin(sessions)]
        gone = [run.sessions[i] for i in missing]
        e = e[~((e["security_id"] == sid) & e["date"].isin(gone))]
        found = fc.check_coverage(
            dataclasses.replace(run, sessions=sessions, exposure=e)
        )
        assert [c.severity for c in found] == ["warn"]
        return found[0].key

    named = {
        "model": "m.1",
        "security_id": str(sid),
        "last_missing": str(run.sessions[4]),
    }
    assert key([2, 4]) == named
    assert key([2, 4], last=len(run.sessions) - 1) == named
    assert key([2, 4], first=1) == named
    # The first hole has left the span; the last one names it still.
    assert key([2, 4], first=3) == named
    # A later hole is a new condition.
    assert key([2, 4, 6]) == dict(named, last_missing=str(run.sessions[6]))


def test_estu_size_trips_on_a_collapse_against_its_history(run):
    history = pd.Series(
        {
            pd.Timestamp("2020-01-02").date() + pd.Timedelta(days=i): 34.0
            for i in range(30)
        }
    )
    run.estu_history = history
    stats = run.regression_stat.copy()
    stats.loc[stats.index[-1], "n_estu"] = 10
    run.regression_stat = stats
    found = fc.check_estu_size(run)
    assert len(found) == 1 and found[0].severity == "warn"


def test_standardization_trips_on_a_rescaled_style(run):
    e = run.exposure.copy()
    day = run.sessions[4]
    e.loc[e["date"] == day, "momentum"] *= 1.01
    run.exposure = e
    found = fc.check_standardization(run)
    assert [(c.key["date"], c.key["factor"]) for c in found] == [(str(day), "momentum")]


def test_industry_constraint_trips_on_a_moved_industry_return(run):
    fr = run.factor_return.copy()
    day = sorted(fr["date"])[-1]
    at = (fr["date"] == day) & (fr["factor_code"] == "ind_alpha")
    fr.loc[at, "factor_return"] += 1e-4
    run.factor_return = fr
    found = fc.check_industry_constraint(run)
    assert [c.key["date"] for c in found] == [str(day)]


def _departure(imputed=True, in_run=True):
    """Three sessions, two industries, where security 1 left the coverage universe
    after the first and its delisting return lands on the third, carried into that
    regression with its last cross-section row (fu ADR 0003 C1): no row on the
    second session, an exit row (no industry) with an imputed return on the third.
    The industry returns sum to zero with security 1 in ind_a. With ``in_run``
    false it departed in the run before, so its last row is not in this run."""
    from datetime import date as _d

    d0, d1, d2 = _d(2020, 1, 2), _d(2020, 1, 3), _d(2020, 1, 6)
    rows = []
    for d in (d0, d1, d2):
        for s, ind in ((2, "ind_a"), (3, "ind_b"), (4, "ind_b")):
            rows.append((s, d, ind, None if d == d0 else 1.0, False))
    if in_run:
        rows.append((1, d0, "ind_a", None, False))
    rows.append((1, d2, None, 1.0, imputed))
    e = pd.DataFrame(
        rows,
        columns=[
            "security_id",
            "date",
            "industry_code",
            "regression_weight",
            "return_imputed",
        ],
    )
    # d1: ind_a share 1/3, ind_b 2/3; d2: one half each (security 1 in ind_a).
    fr = pd.DataFrame(
        [
            ("ind_a", d1, 0.02),
            ("ind_b", d1, -0.01),
            ("ind_a", d2, 0.01),
            ("ind_b", d2, -0.01),
        ],
        columns=["factor_code", "date", "factor_return"],
    )
    return fc.RunData(
        run_id="r", sessions=[d0, d1, d2], styles=[], exposure=e, factor_return=fr
    )


def test_industry_constraint_reads_a_carried_delisting_with_its_last_industry():
    assert fc.check_industry_constraint(_departure()) == []


def test_industry_constraint_still_trips_on_a_missing_industry_not_imputed():
    found = fc.check_industry_constraint(_departure(imputed=False))
    assert [(c.key["date"], c.detail) for c in found] == [
        ("2020-01-06", {"regression_rows_without_industry": 1})
    ]


def test_industry_constraint_reads_a_delisting_the_day_after_its_exit_row():
    # It left the universe on the second session with an exit row (no industry),
    # and its delisting return landed on the third.
    from datetime import date as _d

    data = _departure()
    e = data.exposure
    exit_row = pd.DataFrame(
        [(1, _d(2020, 1, 3), None, None, False)], columns=list(e.columns)
    )
    data.exposure = pd.concat([e, exit_row], ignore_index=True)
    assert fc.check_industry_constraint(data) == []


def test_industry_constraint_reads_a_departure_from_the_run_before():
    data = _departure(in_run=False)
    found = fc.check_industry_constraint(data)
    assert [c.detail for c in found] == [{"regression_rows_without_industry": 1}]
    data.prev_last_industry = pd.Series({1: "ind_a"})
    assert fc.check_industry_constraint(data) == []


def test_industry_constraint_reads_the_last_industry_it_had():
    # The wrong industry would break the sum: the check uses the one it had.
    data = _departure(in_run=False)
    data.prev_last_industry = pd.Series({1: "ind_b"})
    found = fc.check_industry_constraint(data)
    assert [c.key["date"] for c in found] == ["2020-01-06"]
    assert "weighted_sum" in found[0].detail


def test_index_consistency_trips_on_a_level_that_does_not_compound(run):
    il = run.index_level.copy()
    at = (il["factor_code"] == "size") & (il["date"] == run.sessions[7])
    il.loc[at, "level"] *= 1.0001
    run.index_level = il
    found = fc.check_index_consistency(run)
    # The bad level and the next one (which compounds from it correctly but
    # disagrees with the one before) are both reported.
    assert {c.key["date"] for c in found} >= {str(run.sessions[7])}


def test_return_outlier_trips_on_a_jump_past_its_history(run):
    rng = np.random.default_rng(1)
    days = pd.bdate_range("2019-06-03", periods=120).date
    run.return_history = pd.DataFrame(
        {"factor_code": "size", "date": days, "factor_return": rng.normal(0, 1e-3, 120)}
    )
    fr = run.factor_return.copy()
    at = (fr["factor_code"] == "size") & (fr["date"] == sorted(fr["date"])[2])
    fr.loc[at, "factor_return"] = 0.05
    run.factor_return = fr
    found = fc.check_return_outlier(run)
    assert [(c.key["factor"], c.severity) for c in found] == [("size", "warn")]


def test_imputation_rate_trips_when_most_of_a_style_is_imputed(run):
    e = run.exposure.copy()
    day = run.sessions[2]
    bit = run.styles.index("value")
    e.loc[(e["date"] == day) & e["in_estu"], "imputed"] |= 1 << bit
    run.exposure = e
    found = fc.check_imputation_rate(run)
    assert [(c.key["date"], c.key["factor"]) for c in found] == [(str(day), "value")]


def test_a_check_names_what_it_cannot_see():
    # Contract version 2 carries market_cap: both halves of the standardization
    # check are judged, and only coverage's limit is reported.
    assert set(fc.not_checked()) == {"factor_coverage"}
    assert set(fc.ALL_CHECKS) == {
        *fc.RUN_CHECKS,
        "factor_store_register",
        "factor_run_gap",
    }
    assert len(fc.ALL_CHECKS) == 9


# -- the artifact reader refuses what the manifest does not vouch for ---------------
def _copy(tmp_path: Path, name: str = "run1") -> Path:
    import shutil

    target = tmp_path / name
    shutil.copytree(FIXTURES / name, target)
    return target


def test_a_tampered_file_is_refused(tmp_path):
    art = _copy(tmp_path)
    target = next((art / "exposure").rglob("*.parquet"))
    data = bytearray(target.read_bytes())
    data[len(data) // 2] ^= 0xFF
    target.write_bytes(bytes(data))
    with pytest.raises(fa.ArtifactInvalid, match="sha256"):
        fa.open_artifact(art)


def test_a_file_the_manifest_does_not_list_is_refused(tmp_path):
    art = _copy(tmp_path)
    (art / "notes.txt").write_text("hello")
    with pytest.raises(fa.ArtifactInvalid, match="does not list"):
        fa.open_artifact(art)


def test_a_manifest_outside_the_schema_is_refused(tmp_path):
    art = _copy(tmp_path)
    manifest = json.loads((art / "manifest.json").read_text())
    manifest["summary"]["sesions"] = 3
    (art / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(fa.ArtifactInvalid, match="schema"):
        fa.open_artifact(art)


def test_rows_and_dates_must_be_the_manifests(tmp_path):
    art = _copy(tmp_path)
    manifest = json.loads((art / "manifest.json").read_text())
    broken = copy.deepcopy(manifest)
    broken["outputs"][0]["row_count"] += 1
    (art / "manifest.json").write_text(json.dumps(broken))
    with pytest.raises(fa.ArtifactInvalid, match="rows"):
        fa.open_artifact(art)
    broken = copy.deepcopy(manifest)
    broken["outputs"][0]["date_to"] = "2020-06-30"
    (art / "manifest.json").write_text(json.dumps(broken))
    with pytest.raises(fa.ArtifactInvalid, match="dates"):
        fa.open_artifact(art)


def test_an_exposure_file_names_the_manifests_model(tmp_path):
    art = _copy(tmp_path)
    manifest = json.loads((art / "manifest.json").read_text())
    manifest["model"]["version"] = "2"
    (art / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(fa.ArtifactInvalid, match="model=us_equity_v1.2"):
        fa.open_artifact(art)


def test_the_reader_reads_dates_not_footers():
    art = fa.open_artifact(FIXTURES / "run1")
    exposure = art.files("exposure")[0]
    dates = pq.read_table(exposure.abspath, columns=["date"]).column("date").to_pylist()
    assert (exposure.date_from, exposure.date_to) == (min(dates), max(dates))
