"""duk.datasource.forecasts: the CMA and covariance reads (fafnir ADR 0044;
VM-A9, #364), on norn's golden CMA run loaded as fafnir loads it.

Integration tests (need FAFNIR_TEST_DSN). What is tested is what a reader would
get silently wrong: a figure under the wrong class or horizon, a matrix unpacked
in the wrong order, an annualized correlation, a refused class shown as nothing at
all, the cross-check read as a CMA, an empty table in place of a refusal.
"""

from __future__ import annotations

import datetime as dt
import math
from test.duk.test_forecast_pinned_reads import _sync_active
from test.fafnir import forecast_artifact_fixture as F
from test.fafnir.test_forecast_load import fdb, load, store  # noqa: F401
from test.fafnir.test_forecast_small_tables import CMA, CMA_RUN, _sync_cma

import pyarrow.parquet as pq
import pytest

from duk.datasource import base, forecasts

pytestmark = pytest.mark.integration

MODEL = "golden_cma@1"
LAST = dt.date(2025, 1, 31)
JAN_31_2024 = dt.date(2024, 1, 31)


@pytest.fixture()
def cma(fdb, load):  # noqa: F811
    _sync_cma(fdb)
    result = load(CMA)
    assert result.status == "loaded", result.message
    return fdb


def _file(name: str):
    return pq.read_table(F.FIXTURES / CMA / f"{name}.parquet")


def test_a_named_method_serves_its_classes_with_every_statistic(cma, migrated_dsn):
    panel = forecasts.forecast_cma(
        dsn=migrated_dsn, model=f"{MODEL}:yield_rolldown", date=LAST, horizon="5y"
    )
    rows = panel.table.to_pylist()
    assert {r["class_code"] for r in rows} == {
        "ust_short",
        "ust_intermediate",
        "ust_long",
    }
    assert {r["horizon_sessions"] for r in rows} == {1260}
    assert {r["horizon_years"] for r in rows} == {5}
    flat = [
        r
        for r in _file("cma").to_pylist()
        if r["series_code"] == "ac_cma_yield_rolldown"
        and r["origin_date"] == LAST
        and r["horizon_sessions"] == 1260
    ]
    for r in rows:
        mine = {
            f["statistic"]: f["value"]
            for f in flat
            if f["asset_class_code"] == r["class_code"]
        }
        for stat, value in mine.items():
            assert r[stat] == value, (r["class_code"], stat)
        # Equity's band only: null here, never a zero.
        assert r["assumption_low"] is None and r["assumption_high"] is None
        assert r["run_id"] == CMA_RUN and r["provenance"] == "backfilled"
        assert r["method"] == "yield_rolldown"
    notes = " ".join(panel.lineage["notes"])
    assert "candidate series" in notes and "no CMA on 2025-01-31 for" in notes
    assert "us_equity" in notes  # served by another method: named as absent


def test_equitys_row_states_its_assumptions(cma, migrated_dsn):
    panel = forecasts.forecast_cma(
        dsn=migrated_dsn,
        model=f"{MODEL}:building_block_exval",
        date=JAN_31_2024,
        horizon="3y",
        classes=["us_equity"],
    )
    (row,) = panel.table.to_pylist()
    assert row["series_code"] == "ac_cma_building_block_exval"
    assert row["assumption_low"] <= row["exp_return_geo"] <= row["assumption_high"]
    assert row["outcome_p25"] <= row["exp_return_geo"] <= row["outcome_p75"]
    assert row["inflation_assumption"] == 0.025
    assert row["real_growth_assumption"] == 0.02


def test_the_default_serves_the_benchmark_and_refuses_when_it_has_no_figure(
    cma, migrated_dsn
):
    # golden_cma's trailing benchmark is refused at every origin (its history is
    # short): a refusal that says so, never an empty table.
    with pytest.raises(base.DataSourceError, match="has no CMA of ac_cma_trailing"):
        forecasts.forecast_cma(dsn=migrated_dsn, model=MODEL, date=LAST)


#: What an owner's review makes active (norn ADR 0008's amendment of 2026-12-29).
REVIEWED = (
    "ac_cma_building_block",
    "ac_cma_yield_rolldown",
    "ac_cma_cash",
)


def _past_average(db, cls: str) -> None:
    """``cls``'s trailing history at every origin: the fixture's is too short for one."""
    with db.transaction():
        db.execute(
            """
            INSERT INTO forecast.cma
                (model_id, series_id, asset_class_id, origin_date, horizon_sessions,
                 statistic, value, assumptions, run_id, provenance)
            SELECT c.model_id, b.series_id, k.asset_class_id, c.origin_date,
                   c.horizon_sessions, c.statistic, 0.11, '{}', c.run_id, c.provenance
              FROM forecast.cma c
              JOIN forecast.series_def s USING (series_id)
              JOIN forecast.series_def b ON b.code = 'ac_cma_trailing'
              JOIN forecast.asset_class_def k ON k.code = %s
             WHERE s.code = 'ac_cma_cash' AND c.statistic = 'exp_return_geo'
            """,
            (cls,),
        )


def test_a_reviewed_version_serves_forecasts_and_never_a_past_average(
    fdb, load, migrated_dsn  # noqa: F811
):
    """norn#107. REITs have no forecast, and equity's was refused for a short history:
    both had their past average served as if it were one."""
    _sync_active(fdb, active=REVIEWED)
    assert load(CMA).status == "loaded"
    for cls in ("reits", "us_equity", "ust_long"):
        _past_average(fdb, cls)
    panel = forecasts.forecast_cma(dsn=migrated_dsn, model=MODEL, date=LAST)
    served = {r["class_code"]: r["series_code"] for r in panel.table.to_pylist()}
    assert served == {
        "ust_short": "ac_cma_yield_rolldown",
        "ust_intermediate": "ac_cma_yield_rolldown",
        "ust_long": "ac_cma_yield_rolldown",
        "cash": "ac_cma_cash",
    }
    notes = panel.lineage["notes"]
    assert f"no CMA on {LAST} for ig_credit, intl_developed, reits, us_equity" in notes
    assert any("--model golden_cma@1:trailing" in n for n in notes)
    # Asked for alone, the class is refused; by name, its past average is served.
    with pytest.raises(base.DataSourceError, match="has no CMA .* for reits"):
        forecasts.forecast_cma(
            dsn=migrated_dsn, model=MODEL, date=LAST, classes=["reits"]
        )
    named = forecasts.forecast_cma(
        dsn=migrated_dsn, model=f"{MODEL}:trailing", date=LAST, classes=["reits"]
    )
    assert {r["exp_return_geo"] for r in named.table.to_pylist()} == {0.11}


def test_a_version_without_a_review_says_it_serves_the_past_average(
    cma, migrated_dsn  # noqa: F811
):
    _past_average(cma, "reits")
    panel = forecasts.forecast_cma(dsn=migrated_dsn, model=MODEL, date=LAST)
    assert {r["series_code"] for r in panel.table.to_pylist()} == {"ac_cma_trailing"}
    assert any(
        "serving the benchmark ac_cma_trailing for reits" in n
        for n in panel.lineage["notes"]
    )


def test_the_cross_check_is_not_a_cma(cma, migrated_dsn):
    with pytest.raises(base.DataSourceError, match="no 'reverse_optimization' CMA"):
        forecasts.forecast_cma(
            dsn=migrated_dsn, model=f"{MODEL}:reverse_optimization", date=LAST
        )


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"horizon": "7y"}, "3y, 5y and 10y"),
        ({"classes": ["frontier"]}, "unknown asset class 'frontier'"),
        ({"date": dt.date(2024, 2, 1)}, "no origin of golden_cma@1 is designated"),
        ({"as_of": dt.date(2023, 12, 29)}, "there is no origin"),
        ({"model": "golden_cma@1:nope"}, "has no 'nope' series"),
    ],
)
def test_cma_refusals(cma, migrated_dsn, kwargs, match):
    args = {"model": f"{MODEL}:cash_path", "date": LAST, **kwargs}
    with pytest.raises(base.DataSourceError, match=match):
        forecasts.forecast_cma(dsn=migrated_dsn, **args)


def test_as_of_serves_the_latest_origin_on_or_before_it(cma, migrated_dsn):
    panel = forecasts.forecast_cma(
        dsn=migrated_dsn, model=f"{MODEL}:cash_path", as_of=dt.date(2024, 7, 15)
    )
    assert {r["origin_date"] for r in panel.table.to_pylist()} == {dt.date(2024, 6, 28)}


def test_the_covariance_unpacks_in_the_matrixs_order(cma, migrated_dsn):
    panel = forecasts.forecast_covariance(
        dsn=migrated_dsn, model=MODEL, date=JAN_31_2024
    )
    prov = panel.lineage
    assert prov["series_code"] == "ac_cov_lw" and prov["shrinkage"] is not None
    assert any("serving the benchmark ac_cov_lw" in n for n in prov["notes"])
    rows = panel.table.to_pylist()
    codes = [r["class_code"] for r in rows]
    assert panel.table.column_names[1 : 1 + len(codes)] == codes
    cells = [
        r
        for r in _file("asset_class_covariance").to_pylist()
        if r["series_code"] == "ac_cov_lw" and r["origin_date"] == JAN_31_2024
    ]
    assert len(cells) == len(codes) * (len(codes) + 1) // 2
    by_code = {r["class_code"]: r for r in rows}
    for c in cells:
        assert by_code[c["row_class_code"]][c["col_class_code"]] == c["value"]
        assert by_code[c["col_class_code"]][c["row_class_code"]] == c["value"]
    assert prov["n_months"] == cells[0]["n_months"]


def test_correlation_and_annualize(cma, migrated_dsn):
    base_ = forecasts.forecast_covariance(
        dsn=migrated_dsn, model=f"{MODEL}:ewma", date=LAST
    )
    assert base_.lineage["shrinkage"] is None
    cov = {r["class_code"]: r for r in base_.table.to_pylist()}
    ann = forecasts.forecast_covariance(
        dsn=migrated_dsn, model=f"{MODEL}:ewma", date=LAST, annualize=True
    )
    corr = forecasts.forecast_covariance(
        dsn=migrated_dsn, model=f"{MODEL}:ewma", date=LAST, correlation=True
    )
    codes = list(cov)
    for a, b in zip(ann.table.to_pylist(), corr.table.to_pylist()):
        i = a["class_code"]
        for j in codes:
            assert a[j] == pytest.approx(12 * cov[i][j], rel=1e-15)
            want = cov[i][j] / math.sqrt(cov[i][i] * cov[j][j])
            assert b[j] == pytest.approx(want, rel=1e-12)
        assert b[i] == pytest.approx(1.0, rel=1e-12)
    with pytest.raises(base.DataSourceError, match="no unit to annualize"):
        forecasts.forecast_covariance(
            dsn=migrated_dsn, model=MODEL, correlation=True, annualize=True
        )


def test_a_volatility_model_is_refused(cma, migrated_dsn):
    from test.fafnir.test_forecast_load import _sync

    _sync(cma)
    with pytest.raises(base.DataSourceError, match="is a volatility model"):
        forecasts.forecast_cma(dsn=migrated_dsn, model="golden_vol@1")


def test_the_reads_are_registered():
    assert forecasts.READS["cma"] is forecasts.forecast_cma
    assert forecasts.READS["covariance"] is forecasts.forecast_covariance
