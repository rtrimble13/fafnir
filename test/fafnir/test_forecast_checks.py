"""The forecast artifact contract and the structural checks, without a database
(VM-A7; ADR 0038 §4, ADR 0039 §3, ADR 0040 §1 and §3).

Each check trips on a frame built to trip it and passes on norn's own artifacts
(test/fixtures/forecast/README.md); each refusal of the artifact reader is shown on
a copy of them broken one way. The loader against PostgreSQL is
test_forecast_load.py.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
from pathlib import Path
from test.fafnir import forecast_artifact_fixture as F

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from fafnir.forecast import artifact as fa
from fafnir.forecast import checks as fc
from fafnir.ingest import forecasts as loader

ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "doc" / "schemas"
NY = loader.NEW_YORK


def _ctx(model: bool = True) -> loader._Context:
    if not model:
        return loader._Context(None, None, [], [], None)
    config = json.loads((F.FIXTURES / "golden_vol-1.json").read_text())["config"]
    return loader._Context(
        1, "golden_vol.1", list(F.SERIES), ["sec_vol_ewma"], fc.ewma_lambda(config)
    )


def _only(conditions, check):
    return [c for c in conditions if c.check == check]


def _d(text: str) -> pd.Timestamp:
    return pd.Timestamp(text)


# -- the contract ----------------------------------------------------------------
def test_the_packaged_manifest_schema_is_doc_schemas():
    name = "forecast-manifest.schema.json"
    packaged = ROOT / "src" / "fafnir" / "forecast" / "schemas" / name
    assert packaged.read_bytes() == (SCHEMAS / name).read_bytes()
    assert fa.manifest_schema() == json.loads((SCHEMAS / name).read_text())


@pytest.mark.parametrize(
    "source, run_id, datasets",
    [
        (
            "golden_vol.1",
            F.MODEL_RUN,
            {"security_state", "security_param", "security_monthend"},
        ),
        ("realized", F.REALIZED_RUN, {"security_realized"}),
    ],
)
def test_norns_artifacts_meet_the_contract(source, run_id, datasets):
    art = fa.open_artifact(F.FIXTURES / source)
    assert art.run_id == run_id
    assert {o.dataset for o in art.outputs} == datasets
    assert {o.year for o in art.outputs} == {2024, 2025}
    for o in art.outputs:
        kinds = {t: e for _, t, e in o.columns}
        assert kinds.get("double", "BYTE_STREAM_SPLIT") == "BYTE_STREAM_SPLIT"
        assert kinds.get("float", "BYTE_STREAM_SPLIT") == "BYTE_STREAM_SPLIT"


@pytest.mark.parametrize("source", ["golden_vol.1", "realized"])
def test_every_check_passes_on_norns_artifacts(source):
    art = fa.open_artifact(F.FIXTURES / source)
    conditions, tally = loader.run_checks(art, _ctx(source != "realized"))
    assert conditions == []
    assert tally.as_counts()["universe"] == art.manifest["counts"]["universe"]
    assert tally.as_counts()["origins_with_rows"] == len(art.origins)


# -- what the reader refuses (exit 3) ---------------------------------------------
@pytest.fixture()
def art(tmp_path) -> Path:
    target = tmp_path / F.MODEL_RUN
    shutil.copytree(F.FIXTURES / "golden_vol.1", target)
    return target


STATE_2025 = f"security_state/model=golden_vol.1/year=2025/{F.MODEL_RUN}.parquet"


def _refused(path: Path, match: str) -> None:
    with pytest.raises(fa.ArtifactInvalid, match=match):
        fa.open_artifact(path)


def test_an_unlisted_file_is_refused(art):
    (art / "security_state" / "notes.txt").write_text("x")
    _refused(art, "does not list")


def test_a_tampered_file_is_refused(art):
    path = art / STATE_2025
    data = bytearray(path.read_bytes())
    data[200] ^= 0xFF
    path.write_bytes(bytes(data))
    _refused(art, "sha256")


def test_dictionary_encoded_floats_are_refused(art):
    table = pq.read_table(art / STATE_2025)
    pq.write_table(table, art / STATE_2025, compression="zstd", use_dictionary=True)
    F.vouch(art, STATE_2025)
    _refused(art, "dictionary-encoded")


def test_a_float_that_is_not_byte_stream_split_is_refused(art):
    table = pq.read_table(art / STATE_2025)
    columns = F.write(
        table,
        art / STATE_2025,
        column_encoding={f.name: "PLAIN" for f in table.schema},
    )
    F.vouch(art, STATE_2025, columns)
    _refused(art, "not BYTE_STREAM_SPLIT")


def test_an_encoding_the_manifest_does_not_state_is_refused(art):
    manifest = json.loads((art / "manifest.json").read_text())
    for out in manifest["outputs"]:
        if out["path"] == STATE_2025:
            out["columns"][0]["encoding"] = "PLAIN"
    (art / "manifest.json").write_text(json.dumps(manifest))
    _refused(art, "the columns differ: security_id is int64 DELTA_BINARY_PACKED")


def test_a_row_of_another_run_is_refused(art):
    table = pq.read_table(art / STATE_2025)
    ids = [F.MODEL_RUN] * (table.num_rows - 1) + [
        "00000000-0000-0000-0000-000000000000"
    ]
    table = table.set_column(
        table.schema.get_field_index("run_id"), "run_id", pa.array(ids)
    )
    F.write(table, art / STATE_2025)
    F.vouch(art, STATE_2025)
    _refused(art, "carry run_id")


def test_a_file_not_named_after_its_run_or_model_is_refused(art):
    manifest = json.loads((art / "manifest.json").read_text())
    renamed = STATE_2025.replace(F.MODEL_RUN, "other")
    (art / renamed).parent.mkdir(parents=True, exist_ok=True)
    shutil.move(art / STATE_2025, art / renamed)
    for out in manifest["outputs"]:
        if out["path"] == STATE_2025:
            out["path"] = renamed
    (art / "manifest.json").write_text(json.dumps(manifest))
    _refused(art, "named after its run")

    manifest["outputs"] = [
        dict(o, path=o["path"].replace("model=golden_vol.1", "model=golden_vol.2"))
        for o in manifest["outputs"]
    ]
    (art / "manifest.json").write_text(json.dumps(manifest))
    _refused(art, r"model=golden_vol\.1/year=YYYY")


def test_a_small_table_is_refused_until_it_is_loaded(art):
    manifest = json.loads((art / "manifest.json").read_text())
    first = manifest["outputs"][0]
    manifest["outputs"].append(
        dict(first, path="param.parquet", dataset="param", year=None)
    )
    (art / "manifest.json").write_text(json.dumps(manifest))
    _refused(art, "does not load param yet")


def test_origins_out_of_order_or_outside_the_run_are_refused(art):
    manifest = json.loads((art / "manifest.json").read_text())
    dates = manifest["origins"]["dates"]
    dates[0], dates[1] = dates[1], dates[0]
    (art / "manifest.json").write_text(json.dumps(manifest))
    _refused(art, "ascending")

    dates[0], dates[1] = dates[1], dates[0]
    manifest["origins"]["dates"] = [d for d in dates if d != "2025-01-15"]
    (art / "manifest.json").write_text(json.dumps(manifest))
    _refused(art, "not origins of the run, first 2025-01-15")


def test_a_manifest_that_does_not_match_the_schema_is_refused(art):
    manifest = json.loads((art / "manifest.json").read_text())
    manifest["run_type"] = "daily"  # with provenance backfilled
    (art / "manifest.json").write_text(json.dumps(manifest))
    _refused(art, "does not match the schema")


# -- forecast_manifest_rows ---------------------------------------------------------
def test_manifest_rows_trips_on_a_count_the_files_do_not_hold():
    art = fa.open_artifact(F.FIXTURES / "golden_vol.1")
    _, tally = loader.run_checks(art, _ctx())
    manifest = json.loads(json.dumps(art.manifest))
    manifest["counts"]["fits"] += 1
    manifest["counts"]["fallback"]["bound"] -= 1
    manifest["origins"]["dates"].append("2025-02-03")
    found = fc.check_manifest_rows(manifest, tally, primary="security_state")
    assert {c.key.get("count") or c.key.get("rule") for c in found} == {
        "fits",
        "fallback",
        "an origin has no rows",
    }
    assert all(c.severity == "error" for c in found)


# -- forecast_finite ----------------------------------------------------------------
def test_finite_trips_on_nan_and_infinity_but_not_on_null():
    table = pa.table(
        {
            "security_id": pa.array([1, 2, None], pa.int64()),
            "origin_date": pa.array([dt.date(2024, 1, 2)] * 3),
            "x__var_h1": pa.array([1.0, None, 2.0]),
            "y__var_h1": pa.array([float("nan"), 1.0, float("inf")], pa.float32()),
        }
    )
    found = fc.check_finite(table, path="p", key_columns=("security_id", "origin_date"))
    assert {(c.key["column"], c.detail["rows"]) for c in found} == {
        ("security_id", 1),
        ("y__var_h1", 2),
    }


# -- forecast_variance_positive -------------------------------------------------------
def test_variance_positive_trips_on_zero_and_below():
    frame = pd.DataFrame(
        {
            "security_id": [1, 2, 3],
            "origin_date": [_d("2024-01-02")] * 3,
            "a__var_h1": [1e-4, 0.0, None],
            "a__var_h5": [5e-4, 5e-4, -1.0],
            "a__refit": [None] * 3,
        }
    )
    found = fc.check_variance_positive(frame, path="p")
    assert {(c.key["column"], c.detail["rows"]) for c in found} == {
        ("a__var_h1", 1),
        ("a__var_h5", 1),
    }
    monthend = pd.DataFrame(
        {
            "security_id": [1],
            "origin_date": [_d("2024-01-31")],
            "series_code": ["a"],
            "horizon_sessions": [63],
            "variance": [0.0],
        }
    )
    assert fc.check_variance_positive(monthend, path="p")[0].key["series"] == "a"


# -- forecast_params ----------------------------------------------------------------
def _params(**overrides) -> pd.DataFrame:
    row = dict(
        security_id=1,
        series_code="sec_vol_gjr_skewt",
        refit_date=_d("2024-01-31"),
        training_start=_d("2022-01-31"),
        training_end=_d("2024-01-31"),
        alpha=0.05,
        beta=0.9,
        gamma=0.05,
        kappa=0.5,
        nu=6.0,
        converged=True,
        fallback_reason=None,
    )
    row.update(overrides)
    return pd.DataFrame([row])


@pytest.mark.parametrize(
    "overrides, rule",
    [
        (dict(beta=0.93), "phi = alpha + beta + gamma*kappa >= 1"),
        (dict(kappa=1.5), "kappa outside [0, 1]"),
        (dict(nu=2.0), "nu <= 2"),
        (dict(converged=False), "not converged without a fallback_reason"),
        (dict(training_end=_d("2024-02-01")), "training_end after the refit"),
        (dict(training_start=_d("2024-02-01")), "training_start after training_end"),
    ],
)
def test_params_trips_on_each_constraint(overrides, rule):
    assert fc.check_params(_params(), path="p") == []
    found = fc.check_params(_params(**overrides), path="p")
    assert rule in {c.key["rule"] for c in found}


def test_a_rejected_fit_served_by_a_fallback_is_not_held_to_phi():
    frame = _params(beta=0.95, converged=False, fallback_reason="nonstationary")
    assert fc.check_params(frame, path="p") == []


def test_training_end_trips_when_a_state_row_uses_a_later_fit():
    params = pd.concat(
        [
            _params(
                series_code="a",
                refit_date=_d("2024-01-31"),
                training_end=_d("2024-01-31"),
            ),
            _params(
                series_code="a",
                refit_date=_d("2024-02-29"),
                training_end=_d("2024-03-05"),
            ),
        ]
    )
    state = pd.DataFrame(
        {
            "security_id": [1, 1, 1, 1],
            "origin_date": [
                _d(d) for d in ("2024-02-01", "2024-03-01", "2024-03-06", "2024-01-30")
            ],
            "a__refit": [
                _d(d) for d in ("2024-01-31", "2024-02-29", "2024-02-29", "2024-01-31")
            ],
        }
    )
    found, unknown = fc.check_training_end(
        state, path="p", series=["a"], refits=fc.refit_index(params)
    )
    assert unknown == 0
    assert {c.key["rule"]: c.detail["rows"] for c in found} == {
        # 2024-01-30 is served by the 2024-01-31 refit, which also trained past it.
        "refit after the origin": 1,
        # ... and 2024-03-01 by the 2024-02-29 refit, trained to 2024-03-05.
        "training_end after the origin": 2,
    }
    _, unknown = fc.check_training_end(state, path="p", series=["a"], refits=None)
    assert unknown == 4


# -- forecast_term_structure ------------------------------------------------------------
def test_term_structure_trips_when_a_longer_horizon_holds_less():
    state = pd.DataFrame(
        {
            "security_id": [1, 2],
            "origin_date": [_d("2024-01-02")] * 2,
            "har__var_h1": [1e-4, 1e-4],
            "har__var_h5": [5e-4, 0.9e-4],
            "har__var_h21": [2e-3, 2e-3],
        }
    )
    found = fc.check_term_structure_state(state, path="p")
    assert [(c.key["horizons"], c.detail["rows"]) for c in found] == [([1, 5], 1)]

    monthend = pd.DataFrame(
        {
            "security_id": [1, 1, 1],
            "origin_date": [_d("2024-01-31")] * 3,
            "series_code": ["har"] * 3,
            "horizon_sessions": [63, 126, 252],
            "variance": [0.04, 0.03, 0.08],
        }
    )
    assert fc.check_term_structure_monthend(monthend, path="p")[0].detail["rows"] == 1
    monthend["variance"] = [0.04, 0.08, 0.16]
    assert fc.check_term_structure_monthend(monthend, path="p") == []


def test_term_structure_trips_on_a_cma_outside_its_band():
    def cma(**values):
        return pd.DataFrame(
            [
                {
                    "entity_code": "us_equity",
                    "origin_date": _d("2024-01-31"),
                    "horizon_sessions": 2520,
                    "statistic": k,
                    "value": v,
                }
                for k, v in values.items()
            ]
        )

    good = dict(
        exp_return_geo=0.06,
        exp_return_arith=0.07,
        outcome_p05=-0.02,
        outcome_p25=0.03,
        outcome_p75=0.09,
        outcome_p95=0.14,
        assumption_low=0.04,
        assumption_high=0.08,
    )
    assert fc.check_cma(cma(**good)) == []
    rules = {
        c.key["rule"]
        for c in fc.check_cma(
            cma(**dict(good, outcome_p25=0.065, exp_return_arith=0.05))
        )
    }
    assert rules == {
        "outcome_p25 > exp_return_geo",
        "exp_return_geo > exp_return_arith",
    }
    assert fc.check_cma(cma(**dict(good, outcome_p95=0.08)))[0].key["rule"] == (
        "outcome_p75 > outcome_p95"
    )
    assert fc.check_cma(cma(**dict(good, assumption_high=0.05)))[0].key["rule"] == (
        "exp_return_geo > assumption_high"
    )
    # A class without an assumption band (a bucket, cash) is checked on the rest.
    bucket = {k: v for k, v in good.items() if not k.startswith("assumption")}
    assert fc.check_cma(cma(**bucket)) == []


# -- forecast_covariance_psd -------------------------------------------------------------
def _packed(m: np.ndarray) -> list[float]:
    return list(m[np.triu_indices(len(m))])


def test_covariance_psd_recomputes_the_eigenvalues():
    psd = np.array([[0.04, 0.01, 0.0], [0.01, 0.09, 0.02], [0.0, 0.02, 0.16]])
    bad = np.array([[0.04, 0.09], [0.09, 0.04]])  # eigenvalues 0.13 and -0.05
    frame = pd.DataFrame(
        {
            "series_code": ["cov", "cov", "cov"],
            "method": ["lw", "lw", "ewma"],
            "origin_date": [_d("2024-01-31"), _d("2024-02-29"), _d("2024-01-31")],
            "n_classes": [3, 2, 3],
            "packed_upper": [_packed(psd), _packed(bad), [0.1, 0.2]],
            "psd_min_eig": [0.03, 0.01, 0.0],  # claimed, never trusted
        }
    )
    found = fc.check_covariance_psd(frame)
    assert [(c.key["method"], c.detail["rule"]) for c in found] == [
        ("lw", "not positive semi-definite"),
        ("ewma", "2 values for an upper triangle of 3"),
    ]
    assert found[0].detail["min_eigenvalue"] == pytest.approx(-0.05)


# -- forecast_ewma_floor -------------------------------------------------------------------
def test_ewma_floor_trips_when_the_variance_falls_faster_than_lambda():
    days = [dt.date(2024, 1, d) for d in (2, 3, 4, 5, 8)]
    frame = pd.DataFrame(
        {
            "security_id": [1] * 5 + [2] * 2,
            "origin_date": [pd.Timestamp(d) for d in days]
            + [pd.Timestamp(days[0]), pd.Timestamp(days[4])],
            "e__var_h1": [1.0, 0.94, 0.9, 0.9, 0.8, 1.0, 0.1],
        }
    )
    found, carry = fc.check_ewma_floor(
        frame, path="p", series=["e"], lam=0.94, origins=days
    )
    # 0.94 -> 0.9 is 0.957 (fine); 0.9 -> 0.8 is 0.889 (trips); security 2's two
    # rows are not consecutive origins and are not compared.
    assert [(c.key["series"], c.detail["rows"]) for c in found] == [("e", 1)]
    assert found[0].detail["min_ratio"] == pytest.approx(0.8 / 0.9)

    # The next file starts where this one stopped: its first row is judged
    # against the carried last one.
    nxt = [dt.date(2024, 1, 9)]
    found, _ = fc.check_ewma_floor(
        pd.DataFrame(
            {
                "security_id": [1],
                "origin_date": [pd.Timestamp(nxt[0])],
                "e__var_h1": [0.5],
            }
        ),
        path="q",
        series=["e"],
        lam=0.94,
        origins=days + nxt,
        carry=carry,
    )
    assert found and found[0].key["path"] == "q"


def test_the_models_ewma_lambda_is_found_wherever_it_is_nested():
    assert fc.ewma_lambda({"realized": {"ewma": {"ewma_lambda": 0.94}}}) == 0.94
    assert (
        fc.ewma_lambda({"a": [{"ewma_lambda": 0.9}], "b": {"ewma_lambda": 0.94}})
        is None
    )
    assert fc.ewma_lambda({}) is None


def test_the_ewma_floor_trips_on_a_golden_file_made_to_fall(tmp_path):
    def fall(dataset, table):
        if dataset != "security_state":
            return table
        values = table.column("sec_vol_ewma__var_h1").to_pylist()
        values[5] = values[4] * 0.5 if values[4] is not None else values[5]
        i = table.schema.get_field_index("sec_vol_ewma__var_h1")
        return table.set_column(
            i, "sec_vol_ewma__var_h1", pa.array(values, pa.float64())
        )

    art = fa.open_artifact(F.variant(tmp_path, mutate=fall))
    found, _ = loader.run_checks(art, _ctx())
    # One condition per file: the 2024 and the 2025 file were each made to fall.
    assert {c.check for c in found} == {"forecast_ewma_floor"}
    assert {c.key["path"].split("/")[2] for c in found} == {"year=2024", "year=2025"}


# -- provenance (ADR 0040 §3) ----------------------------------------------------------------
SESSIONS = [dt.date(2025, 1, 30), dt.date(2025, 1, 31), dt.date(2025, 2, 3)]


def _at(day: int, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(2025, 2, day, hour, minute, tzinfo=NY)


@pytest.mark.parametrize(
    "promoted, expected, downgraded",
    [
        (_at(1, 20), ["backfilled", "live"], [dt.date(2025, 1, 30)]),
        (_at(3, 9, 29), ["backfilled", "live"], [dt.date(2025, 1, 30)]),
        (_at(3, 9, 30), ["backfilled", "backfilled"], SESSIONS[:2]),
    ],
)
def test_a_live_row_is_one_promoted_before_the_next_open(
    promoted, expected, downgraded
):
    per_origin, late = loader.assign_provenance(
        SESSIONS[:2],
        run_type="daily",
        claimed="live",
        promoted_at=promoted,
        sessions=SESSIONS,
    )
    assert [p for _, p in per_origin] == expected
    assert late == downgraded
    kinds = {"backfilled", "live"} if len(set(expected)) > 1 else set(expected)
    assert loader.run_provenance(per_origin) == (
        "mixed" if len(kinds) > 1 else kinds.pop()
    )


def test_a_backfilled_claim_is_never_upgraded_and_an_unknown_next_open_is_not_live():
    early = dt.datetime(2025, 1, 30, 17, tzinfo=NY)
    for run_type, claimed in (("backfill", "backfilled"), ("research", "backfilled")):
        per_origin, late = loader.assign_provenance(
            SESSIONS[:1],
            run_type=run_type,
            claimed=claimed,
            promoted_at=early,
            sessions=SESSIONS,
        )
        assert per_origin == [(SESSIONS[0], "backfilled")] and late == []
    per_origin, late = loader.assign_provenance(
        [SESSIONS[2]],
        run_type="daily",
        claimed="live",
        promoted_at=early,
        sessions=SESSIONS,
    )
    assert per_origin == [(SESSIONS[2], "backfilled")] and late == [SESSIONS[2]]


def test_the_open_is_new_yorks_whatever_the_season():
    assert loader.next_open(dt.date(2025, 1, 31)).utcoffset() == dt.timedelta(hours=-5)
    assert loader.next_open(dt.date(2025, 7, 1)).utcoffset() == dt.timedelta(hours=-4)
    assert loader.next_open(dt.date(2025, 7, 1)).astimezone(dt.timezone.utc).hour == 13


# -- RV14: the factor loader untouched -------------------------------------------------
def test_the_forecast_loader_imports_nothing_of_the_factor_platform_but_sha256_file():
    """ADR 0039 §6: the forecast loader copies the factor loader and imports only
    helpers the factor platform's M9 does not change. As fafnir.factor stands at
    VM-A7, that is sha256_file alone: its JSON Schema check is factor-specific
    (it says the contract's market_cap rule first), so it was copied."""
    import ast

    files = [
        *sorted((ROOT / "src" / "fafnir" / "forecast").glob("*.py")),
        ROOT / "src" / "fafnir" / "ingest" / "forecasts.py",
    ]
    imported = set()
    for path in files:
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
                "fafnir.factor"
            ):
                imported |= {f"{node.module}.{a.name}" for a in node.names}
            elif isinstance(node, ast.Import):
                imported |= {
                    a.name for a in node.names if a.name.startswith("fafnir.factor")
                }
    assert imported == {"fafnir.factor.artifact.sha256_file"}
