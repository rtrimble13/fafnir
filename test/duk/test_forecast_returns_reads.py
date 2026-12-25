"""duk.datasource.forecasts: the expected security returns, ``forecast_returns``
(fafnir ADR 0044; VM-A9, #364), on norn's golden return run loaded as fafnir loads it.

Integration tests (need FAFNIR_TEST_DSN). What is tested is what a reader would get
silently wrong: one benchmark served as the other, a log return read as a simple one,
an annual rate of the wrong horizon, a refused security shown as zero or not said to be
missing, a later month-end read as of an earlier date, an empty table in place of a
refusal. Each expected value is computed here from the fixture's files.
"""

from __future__ import annotations

import datetime as dt
import math
from test.duk.test_forecast_reads import _production
from test.fafnir import forecast_artifact_fixture as F
from test.fafnir.test_forecast_load import _sync, fdb, load, store  # noqa: F401
from test.fafnir.test_forecast_small_tables import CMA, _sync_cma

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from duk.datasource import base, forecasts

pytestmark = pytest.mark.integration

RET = "golden_ret.1"
RET_RUN = "e694bdda-d8e9-547c-858f-73fb1c400396"
CAPM, MEAN = "golden_ret@1:capm", "golden_ret@1:shrunk_mean"
AUG = dt.date(2024, 8, 30)
SID, ETF = 1001, 1046
HORIZONS = [21, 63, 126, 252]


@pytest.fixture()
def returns(fdb, load, store, monkeypatch):  # noqa: F811
    _sync(fdb)
    _sync_cma(fdb)
    _sync_cma(fdb, name="ret-registry.json")
    for art in ("golden_vol.1", CMA, RET):
        result = load(art)
        assert result.status == "loaded", result.message
    monkeypatch.setenv(forecasts.STORE_ENV, str(store.root))
    return fdb


def _file(series: str, **match) -> dict:
    rows = []
    for path in sorted((F.FIXTURES / RET).rglob("*.parquet")):
        rows += [
            r
            for r in pq.read_table(path).to_pylist()
            if r["series_code"] == series and all(r[k] == v for k, v in match.items())
        ]
    return {
        (r["security_id"], r["origin_date"], r["horizon_sessions"]): r for r in rows
    }


def _read(dsn, model=CAPM, **kwargs):
    return forecasts.forecast_returns(dsn=dsn, model=model, **kwargs)


def _key(r):
    return r["security_id"], r["origin_date"], r["horizon_sessions"]


@pytest.mark.parametrize(
    ("model", "series"), [(CAPM, "sec_ret_capm"), (MEAN, "sec_ret_shrunk_mean")]
)
def test_a_cross_section_is_the_runs_rows_of_the_method_named(
    returns, migrated_dsn, model, series
):
    panel = _read(migrated_dsn, model, date=AUG)
    rows = panel.table.to_pylist()
    want = _file(series, origin_date=AUG)
    assert {_key(r) for r in rows} == set(want) and len(rows) == len(want)
    for r in rows:
        w = want[_key(r)]
        for c in ("exp_log_return", "pred_sd", "rf_component", "beta", "erp", "flags"):
            assert r[c] == w[c], (c, _key(r))
        assert r["input_dq"] == w["input_dq"]
        # The expected simple return at an annual rate, not the log return's.
        mean = math.exp(w["exp_log_return"] + w["pred_sd"] ** 2 / 2)
        annual = mean ** (252 / w["horizon_sessions"]) - 1
        assert r["exp_return_ann"] == pytest.approx(annual, rel=1e-9)
        assert (r["series_code"], r["run_id"]) == (series, RET_RUN)
        assert (r["method"], r["provenance"]) == (model.split(":")[1], "backfilled")
    assert {r["horizon_sessions"] for r in rows} == set(HORIZONS)
    assert panel.table.column_names == [
        "security_id", "symbol", "origin_date", "series_code", "horizon_sessions",
        "exp_log_return", "exp_return_ann", "pred_sd", "beta", "rf_component", "erp",
        "flags", *forecasts.LINEAGE, "input_dq",
    ]  # fmt: skip
    assert "simple" in panel.lineage["units"]["exp_return_ann"]
    assert panel.lineage["run_ids"] == [RET_RUN]


def test_the_capm_annual_return_is_its_components(returns, migrated_dsn):
    """At 252 sessions the simple return is the risk-free one plus beta times the
    premium: the reader's figure undoes norn's log conversion exactly."""
    panel = _read(migrated_dsn, date=AUG, horizon=252)
    for r in panel.table.to_pylist():
        want = math.expm1(r["rf_component"]) + r["beta"] * r["erp"]
        assert r["exp_return_ann"] == pytest.approx(want, abs=1e-6)


def test_a_security_with_no_value_is_named_never_zero(returns, migrated_dsn):
    # An ETF has no shrunk mean: no peers of like securities (norn methodology 7.2).
    panel = _read(migrated_dsn, MEAN, security_ids=[SID, ETF], date=AUG)
    assert {r["security_id"] for r in panel.table.to_pylist()} == {SID}
    assert any(f"security {ETF} at {AUG}" in n for n in panel.lineage["notes"])
    with pytest.raises(base.DataSourceError, match="norn stores none for a security"):
        _read(migrated_dsn, MEAN, security_ids=[ETF], date=AUG)
    assert _read(migrated_dsn, security_ids=[ETF], date=AUG).table.num_rows == 4


def test_as_of_serves_the_month_end_before_it(returns, migrated_dsn):
    panel = _read(migrated_dsn, security_ids=[SID], as_of="2024-09-15", horizon=[21])
    (row,) = panel.table.to_pylist()
    assert row["origin_date"] == AUG
    panel = _read(
        migrated_dsn, security_ids=[SID], start_date="2024-07-01",
        end_date="2024-12-31", as_of="2024-09-15", horizon=[21],
    )  # fmt: skip
    assert [r["origin_date"] for r in panel.table.to_pylist()] == [
        dt.date(2024, 7, 31),
        AUG,
    ]


def test_the_refusals(returns, migrated_dsn):
    for message, kwargs in {
        "several benchmarks .*:shrunk_mean.*:capm": {"model": "golden_ret@1"},
        "no series for return": {"model": "golden_vol@1"},
        "serves no horizon 5": {"date": AUG, "horizon": 5},
        "no origin of golden_ret@1 is designated on 2024-08-15": {"date": "2024-08-15"},
        "there is no origin": {"as_of": "2024-01-15"},
        "no live origin": {"provenance": "live"},
        "not golden_ret@1's": {"run_id": F.MODEL_RUN},
    }.items():
        with pytest.raises(base.DataSourceError, match=message):
            _read(migrated_dsn, **kwargs)


def test_a_pinned_run_reads_its_own_rows_after_another_is_designated(
    returns, load, migrated_dsn, tmp_path  # noqa: F811
):
    def shifted(dataset, table):
        i = table.schema.get_field_index("exp_log_return")
        import pyarrow.compute as pc

        moved = pc.cast(pc.add(table.column(i), 0.01), table.schema.field(i).type)
        return table.set_column(i, "exp_log_return", moved)

    later = F.rerun(tmp_path, RET, mutate=shifted)
    result = load(later)
    assert result.status == "loaded", result.message
    args = {"security_ids": [SID], "date": AUG, "horizon": [252]}
    (now,) = _read(migrated_dsn, **args).table.to_pylist()
    (then,) = _read(migrated_dsn, run_id=RET_RUN, **args).table.to_pylist()
    assert (now["run_id"], then["run_id"]) == (later.name, RET_RUN)
    want = _file("sec_ret_capm")[(SID, AUG, 252)]["exp_log_return"]
    assert then["exp_log_return"] == want
    assert now["exp_log_return"] == pytest.approx(want + 0.01, abs=1e-7)


def test_the_command(returns, migrated_dsn):
    from duk.cli import main

    _production(returns)
    env = {"FAFNIR_DSN": migrated_dsn}
    args = ["forecast", "returns", "sid:1001", "--date", str(AUG), "--horizon", "252"]
    result = CliRunner().invoke(
        main, [*args, "--model", "golden_ret:capm", "--json"], env=env
    )
    assert result.exit_code == 0, result.output
    assert '"exp_return_ann"' in result.stdout
    result = CliRunner().invoke(main, [*args, "--model", "golden_ret"], env=env)
    assert result.exit_code == 1 and "name a method" in result.output
    assert forecasts.READS["returns"] is forecasts.forecast_returns


def test_the_size_guard():
    guard = forecasts._guard_values("forecast_returns", 4)
    guard({"date": "2024-08-30"})
    with pytest.raises(base.DataSourceError, match="more than the fafnir API"):
        guard({"start_date": "2024-01-01", "end_date": "2024-12-31"})
