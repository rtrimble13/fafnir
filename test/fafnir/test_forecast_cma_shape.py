"""forecast.cma as norn's methodology §8.6 makes it, and the cross-check's table
(migration 0068; norn#21, norn#23; the owner's decision of 2026-12-15).

What could go wrong silently: equity's two totals overwriting each other under one
key; a merged band, or a statistic §8.6 does not have, loaded as if it were one; an
implied return stored for a class the matrix does not hold, or a held class without
one; the migration run over rows whose old band has no place in the new statistics.
"""

from __future__ import annotations

from pathlib import Path
from test.fafnir.test_forecast_schema import _model, _run, _series, fdb  # noqa: F401

import psycopg
import pytest

pytestmark = pytest.mark.integration

MIGRATIONS = Path(__file__).parents[2] / "sql" / "migrations"
UP = MIGRATIONS / "0068_forecast_cma_section_8_6.up.sql"
DOWN = MIGRATIONS / "0068_forecast_cma_section_8_6.down.sql"


def _classes(db) -> dict[str, int]:
    aggregate_id = db.fetchval(
        "INSERT INTO forecast.aggregate_def (code, name, kind, universe, weighting, "
        "definition, definition_version, status) VALUES ('us_market', 'US market', "
        "'market', 'common_stock', 'cap_prior_close', '{}', '1', 'active') "
        "RETURNING aggregate_id"
    )
    rows = (
        ("us_equity", "aggregate", aggregate_id, [], None),
        ("ust_long", "treasury_curve", None, ["DGS20"], "long"),
        ("cash", "risk_free", None, ["DTB3"], None),
    )
    return {
        code: db.fetchval(
            "INSERT INTO forecast.asset_class_def (code, name, construction, "
            "proxy_aggregate_id, curve_series, duration_bucket, status) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'active') RETURNING asset_class_id",
            (code, code, construction, agg, curve, bucket),
        )
        for code, construction, agg, curve, bucket in rows
    }


CMA = (
    "INSERT INTO forecast.cma (model_id, series_id, asset_class_id, origin_date, "
    "horizon_sessions, statistic, value, assumptions, run_id, provenance) "
    "VALUES (%s, %s, %s, '2026-11-30', 756, %s, %s, '{}', %s, 'live')"
)


def test_equitys_two_totals_are_two_series_under_one_class(fdb):  # noqa: F811
    model_id = _model(fdb, name="us_cma_v1")
    full = _series(fdb, "ac_cma_building_block")
    exval = _series(fdb, "ac_cma_building_block_exval")
    run_id = _run(fdb, model_id)
    equity = _classes(fdb)["us_equity"]
    fdb.execute(CMA, (model_id, full, equity, "exp_return_geo", 0.061, run_id))
    fdb.execute(CMA, (model_id, exval, equity, "exp_return_geo", 0.072, run_id))
    rows = fdb.fetchall(
        "SELECT series_code, value FROM mart.v_forecast_cma ORDER BY series_code"
    )
    assert [(r["series_code"], r["value"]) for r in rows] == [
        ("ac_cma_building_block", 0.061),
        ("ac_cma_building_block_exval", 0.072),
    ]
    with pytest.raises(psycopg.errors.UniqueViolation):
        fdb.execute(CMA, (model_id, full, equity, "exp_return_geo", 0.05, run_id))


def test_the_statistics_are_section_8_6s_and_the_old_band_is_refused(fdb):  # noqa: F811
    model_id = _model(fdb, name="us_cma_v1")
    full = _series(fdb, "ac_cma_building_block")
    run_id = _run(fdb, model_id)
    equity = _classes(fdb)["us_equity"]
    for statistic, value in (
        ("exp_return_geo", 0.06),
        ("exp_return_arith", 0.075),
        ("volatility", 0.16),
        ("outcome_p05", -0.09),
        ("outcome_p25", 0.0),
        ("outcome_p75", 0.12),
        ("outcome_p95", 0.21),
        ("assumption_low", 0.04),
        ("assumption_high", 0.08),
    ):
        fdb.execute(CMA, (model_id, full, equity, statistic, value, run_id))
    for statistic in ("band_low", "band_high", "outcome_p50"):
        with pytest.raises(psycopg.errors.CheckViolation, match="ck_cma_statistic"):
            fdb.execute(CMA, (model_id, full, equity, statistic, 0.05, run_id))


IMPLIED = (
    "INSERT INTO forecast.cma_implied (model_id, series_id, asset_class_id, "
    "origin_date, reference_weight, in_matrix, weight, implied_excess, delta, run_id, "
    "provenance) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 2.5, %s, 'backfilled')"
)


def test_an_implied_return_is_held_only_for_a_class_the_matrix_holds(fdb):  # noqa: F811
    model_id = _model(fdb, name="us_cma_v1")
    series_id = _series(fdb, "ac_ro_implied")
    run_id = _run(fdb, model_id)
    ids = _classes(fdb)
    good = [
        ("2026-11-30", ids["us_equity"], 0.40, True, 0.727, 0.041),
        ("2026-11-30", ids["ust_long"], 0.05, False, None, None),
    ]
    for day, cls, ref, held, w, pi in good:
        fdb.execute(IMPLIED, (model_id, series_id, cls, day, ref, held, w, pi, run_id))
    rows = fdb.fetchall(
        "SELECT asset_class_code, in_matrix, implied_excess, delta "
        "FROM mart.v_forecast_cma_implied ORDER BY asset_class_code"
    )
    assert [
        (r["asset_class_code"], r["in_matrix"], r["implied_excess"]) for r in rows
    ] == [
        ("us_equity", True, 0.041),
        ("ust_long", False, None),
    ]
    assert {r["delta"] for r in rows} == {2.5}
    for day, ref, held, w, pi in (
        ("2026-10-30", 0.40, True, None, 0.04),  # held without a weight
        ("2026-09-30", 0.40, True, 0.7, None),  # held without its implied return
        ("2026-08-31", 0.40, False, 0.7, 0.04),  # not held, yet given one
        ("2026-07-31", 1.2, True, 0.7, 0.04),  # a stated weight above one
        ("2026-06-30", 0.40, True, 1.5, 0.04),  # a weight above one
        ("2026-05-29", 0.40, True, 0.7, float("inf")),
    ):
        with pytest.raises(psycopg.errors.CheckViolation):
            fdb.execute(
                IMPLIED,
                (model_id, series_id, ids["us_equity"], day, ref, held, w, pi, run_id),
            )


def test_the_migration_refuses_rows_the_other_shape_cannot_hold(fdb):  # noqa: F811
    """Down refuses over a row 0059's shape has no place for; up refuses over a
    band_low row. Each runs whole or not at all, so the table is as it was."""
    model_id = _model(fdb, name="us_cma_v1")
    full = _series(fdb, "ac_cma_building_block")
    run_id = _run(fdb, model_id)
    equity = _classes(fdb)["us_equity"]
    fdb.execute(CMA, (model_id, full, equity, "outcome_p05", -0.09, run_id))
    with pytest.raises(psycopg.errors.RaiseException, match="cannot hold"):
        fdb.execute(DOWN.read_text())
    fdb.execute("ROLLBACK")  # the refused script's open transaction
    assert fdb.fetchval("SELECT count(*) FROM forecast.cma_implied") == 0
    fdb.execute("DELETE FROM forecast.cma")
    fdb.execute(DOWN.read_text())
    try:
        fdb.execute(CMA, (model_id, full, equity, "band_low", 0.03, run_id))
        with pytest.raises(
            psycopg.errors.RaiseException, match="band_low or band_high"
        ):
            fdb.execute(UP.read_text())
        fdb.execute("ROLLBACK")
        fdb.execute("DELETE FROM forecast.cma")
    finally:
        fdb.execute(UP.read_text())
    assert fdb.fetchval("SELECT to_regclass('forecast.cma_implied') IS NOT NULL")
