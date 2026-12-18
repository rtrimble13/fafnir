"""duk.datasource.forecasts: a read pinned to one run (``--run``, ADR 0044 §2;
migration 0071) and the volatility of aggregates and asset classes (VM-A9, #364).

Integration tests (need FAFNIR_TEST_DSN) on norn's golden runs, loaded as fafnir
loads them. What is tested is what a reader would get silently wrong: a pinned
read that serves the designated rows instead of the run's own, a superseded run
read from nothing at all, a removed file read as empty, another model version's
run accepted, a class served by the wrong method, a long horizon under the wrong
class or horizon, an empty table in place of a refusal.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import uuid
from test.fafnir import forecast_artifact_fixture as F
from test.fafnir.test_forecast_load import _sync, fdb, load, store  # noqa: F401
from test.fafnir.test_forecast_small_tables import CMA, CMA_RUN, _variant

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from duk.datasource import base, forecasts
from fafnir.db import repository as repo
from fafnir.forecast import registry as fr

pytestmark = pytest.mark.integration

VOL = "golden_vol@1"
CMA_MODEL = "golden_cma@1"
SID = 1001
MID = dt.date(2024, 8, 15)
LAST = dt.date(2025, 1, 31)
JAN_31_2024 = dt.date(2024, 1, 31)


# -- a pinned read -------------------------------------------------------------
@pytest.fixture()
def vol(fdb, load, store, monkeypatch):  # noqa: F811
    _sync(fdb)
    for art in ("golden_vol.1", "realized"):
        result = load(art)
        assert result.status == "loaded", result.message
    monkeypatch.setenv(forecasts.STORE_ENV, str(store.root))
    return fdb


def _doubled(dataset: str, table: pa.Table) -> pa.Table:
    """Another backfill of every origin, its EWMA variances doubled: a run whose
    rows differ from the first's, designated over it once loaded."""
    if dataset != "security_state":
        return table
    name = "sec_vol_ewma__var_h1"
    idx = table.schema.get_field_index(name)
    return table.set_column(idx, name, pc.multiply(table.column(name), 2.0))


def _read(dsn, **kwargs):
    args = {"model": f"{VOL}:garch_t", "security_ids": [SID], "date": MID}
    return forecasts.forecast_vol(dsn=dsn, **{**args, **kwargs})


def _values(panel):
    keep = ("origin_date", "horizon_sessions", "variance", "blend_weight", "run_id")
    return [{k: r[k] for k in keep} for r in panel.table.to_pylist()]


def test_a_pinned_read_reproduces_a_superseded_run(
    vol, load, tmp_path, migrated_dsn  # noqa: F811
):
    before = _read(migrated_dsn)
    ewma_before = _read(migrated_dsn, model=VOL, horizon=1)
    second = F.variant(tmp_path, mutate=_doubled)
    result = load(second)
    assert result.status == "loaded" and F.MODEL_RUN in result.superseded
    assert not vol.fetchval(
        "SELECT bool_or(is_current) FROM forecast.partition WHERE run_id = %s "
        "AND dataset = 'security_state'",
        (F.MODEL_RUN,),
    )
    # The designated rows are the second run's ...
    now = _read(migrated_dsn, model=VOL, horizon=1).table.to_pylist()
    (was,) = ewma_before.table.to_pylist()
    assert now[0]["run_id"] == second.name
    assert now[0]["variance"] == 2 * was["variance"]
    # ... and pinning the first reads its own files, its fits included.
    pinned = _read(migrated_dsn, run_id=F.MODEL_RUN)
    assert _values(pinned) == _values(before)
    ewma = _read(migrated_dsn, model=VOL, horizon=1, run_id=F.MODEL_RUN)
    assert ewma.table.to_pylist()[0]["variance"] == was["variance"]
    notes = " ".join(pinned.lineage["notes"])
    assert f"pinned to run {F.MODEL_RUN} (backfill, backfilled, superseded" in notes
    assert pinned.lineage["args"]["run_id"] == F.MODEL_RUN
    assert {f["run_id"] for f in pinned.lineage["files"]} >= {F.MODEL_RUN}
    var = forecasts.forecast_var
    with pytest.raises(base.DataSourceError, match="no risk-free rate"):
        # The pinned run's origins and fits reach the VaR read too; the fixture
        # has no rate to price them with.
        var(dsn=migrated_dsn, model=VOL, date=MID, run_id=F.MODEL_RUN)


def test_a_pinned_read_without_a_date_is_the_runs_latest_origin(vol, migrated_dsn):
    panel = forecasts.forecast_vol(
        dsn=migrated_dsn,
        model=VOL,
        security_ids=[SID],
        run_id=F.MODEL_RUN,
        as_of=dt.date(2024, 9, 1),
        horizon=1,
    )
    assert {r["origin_date"] for r in panel.table.to_pylist()} == {dt.date(2024, 8, 30)}
    assert any("latest origin of run" in n for n in panel.lineage["notes"])


def test_a_removed_file_is_refused_with_its_date(vol, migrated_dsn):
    vol.execute(
        "UPDATE forecast.partition SET is_current = false, "
        "removed_at = '2026-12-01 12:00+00' WHERE run_id = %s AND year = 2024 "
        "AND dataset = 'security_state'",
        (F.MODEL_RUN,),
    )
    with pytest.raises(base.DataSourceError, match="removed from the store on 2026-12"):
        _read(migrated_dsn, run_id=F.MODEL_RUN)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"run_id": "not-a-run"}, "is not a run id"),
        ({"run_id": str(uuid.uuid4())}, "no forecast run"),
        ({"run_id": F.REALIZED_RUN}, "is a realized-set or score run, not golden_vol"),
        ({"run_id": F.MODEL_RUN, "provenance": "live"}, "is backfilled"),
        ({"run_id": F.MODEL_RUN, "date": dt.date(2025, 3, 3)}, "has no origin 2025"),
        ({"run_id": F.MODEL_RUN, "date": None, "as_of": dt.date(2020, 1, 2)}, "as of"),
    ],
)
def test_pinned_refusals(vol, migrated_dsn, kwargs, match):
    with pytest.raises(base.DataSourceError, match=match):
        _read(migrated_dsn, **kwargs)


def test_a_pinned_realized_read(vol, migrated_dsn):
    panel = forecasts.forecast_realized(
        dsn=migrated_dsn, security_ids=[SID], date=MID, run_id=F.REALIZED_RUN
    )
    rows = panel.table.to_pylist()
    assert rows and {r["run_id"] for r in rows} == {F.REALIZED_RUN}
    with pytest.raises(base.DataSourceError, match="golden_vol@1's, not the realized"):
        forecasts.forecast_realized(
            dsn=migrated_dsn, security_ids=[SID], date=MID, run_id=F.MODEL_RUN
        )


# -- the small tables: a pinned CMA run, aggregate and class volatility ---------
def _sync_active(db, active=("ac_vol_long_gjr_skewt", "ac_vol_long_sample")):
    """golden_cma@1 published, with the class volatility series ``active``."""
    doc = json.loads((F.FIXTURES / "cma-registry.json").read_text("utf-8"))
    doc["models"][0]["status"] = "published"
    for s in doc["series"]:
        if s["code"] in active:
            s["status"] = "active"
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


@pytest.fixture()
def cma(fdb, load):  # noqa: F811
    _sync_active(fdb)
    result = load(CMA)
    assert result.status == "loaded", result.message
    return fdb


def _stored(**match) -> list[dict]:
    table = pq.read_table(F.FIXTURES / CMA / "aggregate_forecast.parquet")
    return [r for r in table.to_pylist() if all(r[k] == v for k, v in match.items())]


def test_class_volatility_is_served_class_by_class(cma, migrated_dsn):
    panel = forecasts.forecast_vol(
        dsn=migrated_dsn, model=CMA_MODEL, level="asset_class", date=LAST
    )
    rows = panel.table.to_pylist()
    by_class = {}
    for r in rows:
        by_class.setdefault(r["entity_code"], set()).add(r["series_code"])
    assert by_class["us_equity"] == {"ac_vol_long_gjr_skewt"}
    assert by_class["ust_long"] == {"ac_vol_long_sample"}
    assert all(len(codes) == 1 for codes in by_class.values())
    assert {r["horizon_sessions"] for r in rows} == {756, 1260, 2520}
    for r in rows:
        (want,) = _stored(
            series_code=r["series_code"],
            entity_code=r["entity_code"],
            origin_date=LAST,
            horizon_sessions=r["horizon_sessions"],
        )
        assert r["variance"] == want["variance"]
        assert r["blend_weight"] == want["blend_weight"]
        h = r["horizon_sessions"]
        assert r["volatility_ann"] == pytest.approx(
            math.sqrt(252 / h * want["variance"]), rel=1e-15
        )
        assert (r["level"], r["source"], r["run_id"]) == (
            "asset_class",
            "stored",
            CMA_RUN,
        )
        assert r["method"] in ("gjr_skewt", "sample_monthly")
    assert panel.table.column_names[-7:] == [*forecasts.LINEAGE, "input_dq"]


def test_aggregate_volatility_by_a_named_method(cma, migrated_dsn):
    panel = forecasts.forecast_vol(
        dsn=migrated_dsn,
        model=f"{CMA_MODEL}:gjr_skewt",
        level="aggregate",
        entities=["us_market"],
        date=JAN_31_2024,
        horizon=[2520],
    )
    (row,) = panel.table.to_pylist()
    (want,) = _stored(
        series_code="agg_vol_long_gjr_skewt",
        entity_code="us_market",
        origin_date=JAN_31_2024,
        horizon_sessions=2520,
    )
    assert row["variance"] == want["variance"]
    assert row["long_run_variance"] == want["long_run_variance"]
    assert any("blended toward" in n for n in panel.lineage["notes"])


def test_two_active_series_for_one_class_are_refused():
    rows = [
        {"entity_code": "us_equity", "series_code": "a"},
        {"entity_code": "us_equity", "series_code": "b"},
        {"entity_code": "ust_long", "series_code": "b"},
    ]
    by_role = {
        "active": [{"series_code": "a"}, {"series_code": "b"}],
        "benchmark": [],
    }
    with pytest.raises(base.DataSourceError, match="several active .* for us_equity"):
        forecasts._cma_choose(
            by_role, rows, CMA_MODEL, key="entity_code", what="volatility"
        )
    chosen, _ = forecasts._cma_choose(
        by_role, rows[2:], CMA_MODEL, key="entity_code", what="volatility"
    )
    assert chosen == {"ust_long": "b"}


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"horizon": [21]}, "serves no horizon 21"),
        ({"entities": ["frontier"]}, "unknown asset class 'frontier'"),
        ({"security_ids": [SID]}, "not securities"),
        ({"model": f"{CMA_MODEL}:ewma"}, "no 'ewma' asset_class volatility"),
    ],
)
def test_entity_volatility_refusals(cma, migrated_dsn, kwargs, match):
    args = {"model": CMA_MODEL, "level": "asset_class", "date": LAST, **kwargs}
    with pytest.raises(base.DataSourceError, match=match):
        forecasts.forecast_vol(dsn=migrated_dsn, **args)


def test_no_active_series_is_refused_not_empty(fdb, load, migrated_dsn):  # noqa: F811
    _sync_active(fdb, active=())
    assert load(CMA).status == "loaded"
    with pytest.raises(base.DataSourceError, match="without a method named"):
        forecasts.forecast_vol(
            dsn=migrated_dsn, model=CMA_MODEL, level="aggregate", date=LAST
        )


def test_a_volatility_model_has_no_class_volatility(cma, migrated_dsn):
    _sync(cma)
    with pytest.raises(base.DataSourceError, match="are a cma model's"):
        forecasts.forecast_vol(dsn=migrated_dsn, model=VOL, level="asset_class")


def test_a_pinned_cma_run_and_a_research_run(
    cma, load, tmp_path, migrated_dsn  # noqa: F811
):
    panel = forecasts.forecast_cma(
        dsn=migrated_dsn, model=f"{CMA_MODEL}:cash_path", run_id=CMA_RUN
    )
    assert {r["origin_date"] for r in panel.table.to_pylist()} == {LAST}
    assert any(f"pinned to run {CMA_RUN}" in n for n in panel.lineage["notes"])
    cov = forecasts.forecast_covariance(
        dsn=migrated_dsn, model=CMA_MODEL, date=LAST, run_id=CMA_RUN
    )
    assert cov.lineage["run_ids"] == [CMA_RUN]
    research = _variant(tmp_path, run_type="research")
    assert load(research).status == "loaded"
    with pytest.raises(base.DataSourceError, match="research run is never designated"):
        forecasts.forecast_cma(
            dsn=migrated_dsn, model=f"{CMA_MODEL}:cash_path", run_id=research.name
        )
    with pytest.raises(base.DataSourceError, match="research run is never designated"):
        forecasts.forecast_vol(
            dsn=migrated_dsn,
            model=f"{CMA_MODEL}:gjr_skewt",
            level="aggregate",
            run_id=research.name,
        )


def test_the_commands(cma, migrated_dsn):
    from duk.cli import main

    env = {"FAFNIR_DSN": migrated_dsn}
    result = CliRunner().invoke(
        main,
        ["forecast", "vol", "--model", CMA_MODEL, "--class", "us_equity",
         "--horizon", "2520", "--annualize", "--json"],
        env=env,
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert '"entity_code": "us_equity"' in result.stdout
    result = CliRunner().invoke(
        main,
        ["forecast", "vol", "--model", CMA_MODEL, "--aggregate", "us_market",
         "--class", "us_equity"],
        env=env,
    )  # fmt: skip
    assert result.exit_code == 2 and "not both" in result.output
    result = CliRunner().invoke(
        main,
        ["forecast", "cma", "--model", f"{CMA_MODEL}:cash_path", "--run", CMA_RUN,
         "--csv"],
        env=env,
    )  # fmt: skip
    assert result.exit_code == 0, result.output
