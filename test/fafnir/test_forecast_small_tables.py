"""The small tables a CMA model's run writes, loaded by `fafnir forecast load`
(VM-A7; ADR 0039 §3; migrations 0059 and 0068).

Integration tests (need FAFNIR_TEST_DSN). The artifact is norn's own
`golden_cma.1` (test/fixtures/forecast/README.md) and variants of it. What is
tested is what would leave a reader with a silently wrong CMA or covariance: a
matrix gathered in the wrong order or with a cell missing, a figure loaded
against the wrong class, rows of a run that is not designated, a replaced run's
rows left beside the new one's, a band or a matrix that breaks its own rules
loaded anyway.
"""

from __future__ import annotations

import datetime as dt
import json
from test.fafnir import forecast_artifact_fixture as F
from test.fafnir.test_forecast_load import fdb, load, store  # noqa: F401

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest

from fafnir.db import repository as repo
from fafnir.forecast import checks as fchecks
from fafnir.forecast import registry as fr

pytestmark = pytest.mark.integration

CMA = "golden_cma.1"
CMA_RUN = "1fe5aba9-5517-53d5-83e0-dede463a00a5"
TABLES = ("cma", "cma_implied", "aggregate_forecast", "asset_class_covariance")
JAN_31_2024 = dt.date(2024, 1, 31)


def _sync_cma(db, status: str = "published", name: str = "cma-registry.json") -> None:
    """Sync norn's registry file for golden_cma@1: its series, the aggregates and
    its asset classes (norn 0.32.0); or another model's file, ``name``."""
    doc = json.loads((F.FIXTURES / name).read_text("utf-8"))
    doc["models"][0]["status"] = status
    parsed = fr.load_registry(json.dumps(doc))
    wanted = fr.references(parsed)
    with db.transaction():
        repo.lock_forecast_registry(db)
        state = repo.forecast_registry_state(db)
        state["fu_model_refs"] = set()
        state["security_ids"] = repo.existing_security_ids(db, wanted["security_ids"])
        plan = fr.plan_sync(parsed, state)
        assert not plan.refusals, plan.refusals
        repo.apply_forecast_registry_sync(db, plan)


def _counts(db) -> dict:
    return {t: db.fetchval(f"SELECT count(*) FROM forecast.{t}") for t in TABLES}


def _file(name: str) -> pa.Table:
    return pq.read_table(F.FIXTURES / CMA / f"{name}.parquet")


def _variant(tmp_path, *, run_type=None, mutate=None):
    def manifest(doc):
        if run_type is not None:
            doc["run_type"] = run_type

    return F.rerun(tmp_path, CMA, mutate=mutate, manifest=manifest)


def test_a_cma_run_loads_every_small_table_against_its_classes(fdb, load):  # noqa: F811
    _sync_cma(fdb)
    result = load(CMA)
    assert (result.status, result.exit_code) == ("loaded", 0), result.message
    assert result.conditions == []
    assert result.provenance == "backfilled"
    groups = _file("asset_class_covariance").group_by(["series_code", "origin_date"])
    matrices = groups.aggregate([("position", "count")]).num_rows
    assert _counts(fdb) == {
        "cma": _file("cma").num_rows,
        "cma_implied": _file("cma_implied").num_rows,
        "aggregate_forecast": _file("aggregate_forecast").num_rows,
        "asset_class_covariance": matrices,
    }
    assert {k: result.counts[k] for k in TABLES} == _counts(fdb)
    # Every row carries the run and the provenance its origin was designated with.
    for t in TABLES:
        assert fdb.fetchall(
            f"SELECT DISTINCT run_id::text AS r, provenance AS p FROM forecast.{t}"
        ) == [{"r": CMA_RUN, "p": "backfilled"}]
    # A figure is stored against its own class and series, assumptions intact.
    want = (
        _file("cma")
        .filter(pc.equal(pc.field("asset_class_code"), "us_equity"))
        .to_pylist()[0]
    )
    got = fdb.fetchone(
        """
        SELECT c.value, c.assumptions FROM forecast.cma c
          JOIN forecast.asset_class_def a USING (asset_class_id)
          JOIN forecast.series_def s USING (series_id)
         WHERE a.code = 'us_equity' AND s.code = %s AND c.origin_date = %s
           AND c.horizon_sessions = %s AND c.statistic = %s
        """,
        (
            want["series_code"],
            want["origin_date"],
            want["horizon_sessions"],
            want["statistic"],
        ),
    )
    assert got["value"] == want["value"]
    assert got["assumptions"] == json.loads(want["assumptions"])
    # An aggregate's long horizon is stored against the aggregate.
    n = fdb.fetchval("""
        SELECT count(*) FROM forecast.aggregate_forecast f
          JOIN forecast.aggregate_def a ON a.aggregate_id = f.entity_id
         WHERE f.level = 'aggregate' AND a.code = 'us_market'
        """)
    flat = _file("aggregate_forecast")
    assert n == pc.sum(pc.equal(flat["entity_code"], "us_market")).as_py()


def test_a_matrix_is_gathered_in_its_packing_order_with_its_classes(
    fdb, load  # noqa: F811
):  # noqa: F811
    _sync_cma(fdb)
    assert load(CMA).exit_code == 0
    cells = [
        r
        for r in _file("asset_class_covariance").to_pylist()
        if r["series_code"] == "ac_cov_lw" and r["origin_date"] == JAN_31_2024
    ]
    cells.sort(key=lambda r: r["position"])
    n = cells[0]["n_classes"]
    diagonal = [
        r["row_class_code"] for r in cells if r["row_class_code"] == r["col_class_code"]
    ]
    row = fdb.fetchone(
        """
        SELECT v.method, v.n_classes, v.packed_upper, v.shrinkage, v.n_months,
               ARRAY(SELECT a.code FROM unnest(v.classes) WITH ORDINALITY u(id, k)
                       JOIN forecast.asset_class_def a ON a.asset_class_id = u.id
                      ORDER BY u.k) AS codes
          FROM forecast.asset_class_covariance v
          JOIN forecast.series_def s USING (series_id)
         WHERE s.code = 'ac_cov_lw' AND v.origin_date = %s
        """,
        (JAN_31_2024,),
    )
    assert row["method"] == "lw" and row["n_classes"] == n
    assert row["codes"] == diagonal
    assert row["packed_upper"] == [r["value"] for r in cells]
    assert row["shrinkage"] == cells[0]["shrinkage"] is not None
    assert row["n_months"] == cells[0]["n_months"]
    # The matrix read back is the one norn wrote, cell by cell.
    m = fchecks.unpack_upper(row["packed_upper"], n)
    for r in cells:
        i, j = diagonal.index(r["row_class_code"]), diagonal.index(r["col_class_code"])
        assert m[i, j] == m[j, i] == r["value"]
    ewma = fdb.fetchval("""
        SELECT count(*) FROM forecast.asset_class_covariance v
          JOIN forecast.series_def s USING (series_id)
         WHERE s.code = 'ac_cov_ewma' AND v.method = 'ewma' AND v.shrinkage IS NULL
        """)
    assert ewma > 0


def test_a_research_run_loads_and_takes_no_small_row(fdb, load, tmp_path):  # noqa: F811
    _sync_cma(fdb, status="draft")
    result = load(_variant(tmp_path, run_type="research"))
    assert (result.status, result.exit_code) == ("loaded", 0), result.message
    assert _counts(fdb) == dict.fromkeys(TABLES, 0)


def test_a_later_run_replaces_the_rows_it_is_designated_for(
    fdb, load, tmp_path  # noqa: F811
):  # noqa: F811
    _sync_cma(fdb)
    assert load(CMA).exit_code == 0

    def drop_reits(dataset, table):
        # The later run's figures without one class at the first origin: its old
        # rows must not stay beside the new run's.
        if dataset != "cma_implied":
            return table
        gone = pc.and_(
            pc.equal(table["asset_class_code"], "reits"),
            pc.equal(table["origin_date"], pa.scalar(JAN_31_2024, pa.date32())),
        )
        return table.filter(pc.invert(gone))

    later = _variant(tmp_path, mutate=drop_reits)
    result = load(later)
    assert result.exit_code == 0, result.message
    assert result.superseded == [CMA_RUN]
    for t in TABLES:
        assert fdb.fetchval(f"SELECT count(DISTINCT run_id) FROM forecast.{t}") == 1, t
    left = fdb.fetchval(
        """
        SELECT count(*) FROM forecast.cma_implied i
          JOIN forecast.asset_class_def a USING (asset_class_id)
         WHERE a.code = 'reits' AND i.origin_date = %s
        """,
        (JAN_31_2024,),
    )
    assert left == 0
    assert _counts(fdb)["cma_implied"] == _file("cma_implied").num_rows - 1


def _refused(result, check: str, rule: str) -> None:
    assert (result.status, result.exit_code) == ("check_failed", 4), result.message
    found = {
        (c["check"], c["key"].get("rule") or c["detail"].get("rule"))
        for c in result.conditions
    }
    assert (check, rule) in found, found


def _cells(table, series: str, origin: dt.date):
    return pc.and_(
        pc.equal(table["series_code"], series),
        pc.equal(table["origin_date"], pa.scalar(origin, pa.date32())),
    )


def _set(table, column: str, where, value) -> pa.Table:
    idx = table.schema.get_field_index(column)
    col = pc.if_else(
        where, pa.scalar(value, table.schema.field(column).type), table[column]
    )
    return table.set_column(idx, column, col)


def test_a_matrix_that_is_not_psd_is_refused_and_nothing_loads(
    fdb, load, tmp_path  # noqa: F811
):  # noqa: F811
    _sync_cma(fdb)

    def break_psd(dataset, table):
        if dataset != "asset_class_covariance":
            return table
        # The first off-diagonal cell far beyond the variances it joins.
        first = pc.and_(
            _cells(table, "ac_cov_lw", JAN_31_2024), pc.equal(table["position"], 1)
        )
        return _set(table, "value", first, 1.0)

    result = load(_variant(tmp_path, mutate=break_psd))
    _refused(result, "forecast_covariance_psd", "not positive semi-definite")
    assert _counts(fdb) == dict.fromkeys(TABLES, 0)


def test_a_matrix_with_a_cell_missing_is_refused(fdb, load, tmp_path):  # noqa: F811
    _sync_cma(fdb)

    def drop_cell(dataset, table):
        if dataset != "asset_class_covariance":
            return table
        cell = pc.and_(
            _cells(table, "ac_cov_ewma", JAN_31_2024), pc.equal(table["position"], 2)
        )
        return table.filter(pc.invert(cell))

    result = load(_variant(tmp_path, mutate=drop_cell))
    _refused(
        result,
        "forecast_covariance_psd",
        "the cells are not the upper triangle packed by rows",
    )


def test_a_cell_named_for_the_wrong_classes_is_refused(
    fdb, load, tmp_path  # noqa: F811
):  # noqa: F811
    _sync_cma(fdb)

    def swap(dataset, table):
        if dataset != "asset_class_covariance":
            return table
        cell = pc.and_(
            _cells(table, "ac_cov_lw", JAN_31_2024), pc.equal(table["position"], 1)
        )
        return _set(table, "col_class_code", cell, "cash")

    result = load(_variant(tmp_path, mutate=swap))
    _refused(
        result,
        "forecast_covariance_psd",
        "a cell's classes are not its row's and column's",
    )


def test_a_cma_band_out_of_order_is_refused(fdb, load, tmp_path):  # noqa: F811
    _sync_cma(fdb)

    def lift_p05(dataset, table):
        if dataset != "cma":
            return table
        p05 = pc.equal(table["statistic"], "outcome_p05")
        return _set(table, "value", p05, 10.0)

    result = load(_variant(tmp_path, mutate=lift_p05))
    _refused(result, "forecast_term_structure", "outcome_p05 > outcome_p25")


def test_an_implied_weight_above_one_is_refused(fdb, load, tmp_path):  # noqa: F811
    _sync_cma(fdb)

    def heavy(dataset, table):
        if dataset != "cma_implied":
            return table
        return _set(table, "weight", pc.is_valid(table["weight"]), 1.5)

    result = load(_variant(tmp_path, mutate=heavy))
    _refused(result, "forecast_term_structure", "weight in [0, 1]")


def test_a_long_horizon_that_falls_with_h_is_refused(fdb, load, tmp_path):  # noqa: F811
    _sync_cma(fdb)

    def fall(dataset, table):
        if dataset != "aggregate_forecast":
            return table
        longest = pc.equal(table["horizon_sessions"], 2520)
        return _set(table, "variance", longest, 1e-9)

    result = load(_variant(tmp_path, mutate=fall))
    _refused(result, "forecast_term_structure", "variance falls with h")


def test_a_class_fafnir_does_not_hold_is_refused(fdb, load, tmp_path):  # noqa: F811
    _sync_cma(fdb)

    def rename(dataset, table):
        if dataset != "cma":
            return table
        named = pc.equal(table["asset_class_code"], "cash")
        return _set(table, "asset_class_code", named, "frontier")

    result = load(_variant(tmp_path, mutate=rename))
    assert result.exit_code == 3
    assert "asset_class 'frontier'" in result.message


def test_gather_refuses_figures_that_differ_between_a_matrixs_cells():
    frame = _file("asset_class_covariance").to_pandas(date_as_object=False)
    methods = {"ac_cov_lw": "lw", "ac_cov_ewma": "ewma"}
    whole, found = fchecks.gather_covariance(frame, methods)
    assert found == [] and len(whole) > 0
    for _, m in whole.iterrows():
        assert (
            np.linalg.eigvalsh(
                fchecks.unpack_upper(m["packed_upper"], m["n_classes"])
            ).min()
            > -1e-12
        )
    first = frame.index[
        (frame["series_code"] == "ac_cov_lw") & (frame["position"] == 0)
    ][0]
    frame.loc[first, "n_months"] += 1
    _, found = fchecks.gather_covariance(frame, methods)
    assert [c.detail["rule"] for c in found] == [
        "n_months differs between the matrix's cells"
    ]
    _, found = fchecks.gather_covariance(frame.assign(shrinkage=0.5), methods)
    assert "shrinkage is stated exactly for Ledoit-Wolf" in {
        c.detail["rule"] for c in found
    }
