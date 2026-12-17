"""duk.datasource.forecasts: the registry, run, accuracy and diagnostics reads
(fafnir ADR 0044; VM-A9, #364).

Integration tests (need FAFNIR_TEST_DSN) on norn's golden run and its score runs,
loaded as fafnir loads them. What is tested is what a reader would get silently
wrong: the method rule, the as-of and provenance rules, live and backfilled pooled,
an empty frame in place of a refusal.
"""

from __future__ import annotations

import json
from test.duk.factor_support import factor_calendar, factor_loaded  # noqa: F401
from test.fafnir import forecast_artifact_fixture as F
from test.fafnir.test_forecast_load import _sync, fdb, load, store  # noqa: F401

import pytest
from click.testing import CliRunner

from duk.datasource import base, forecasts

pytestmark = pytest.mark.integration

MODEL = "golden_vol@1"


@pytest.fixture()
def scored(fdb, load):  # noqa: F811
    _sync(fdb)
    for art in ("golden_vol.1", F.SCORE_TARGETS, F.SCORE_ACCURACY):
        result = load(art)
        assert result.status == "loaded", result.message
    return fdb


def _production(db):
    db.execute("ALTER TABLE forecast.model_def DISABLE TRIGGER USER")
    db.execute(
        "UPDATE forecast.model_def SET status = 'production', promoted_at = now()"
    )
    db.execute("ALTER TABLE forecast.model_def ENABLE TRIGGER USER")


# -- the model and the method ------------------------------------------------
def test_parse_model():
    assert forecasts._parse_model("us_vol_v1") == ("us_vol_v1", None, None)
    assert forecasts._parse_model("us_vol_v1@2:gjr_skewt") == (
        "us_vol_v1",
        "2",
        "gjr_skewt",
    )
    assert forecasts._parse_model("us_cma_v1:lw") == ("us_cma_v1", None, "lw")
    for bad in ("@1", "x@", "x:", ":lw"):
        with pytest.raises(base.DataSourceError):
            forecasts._parse_model(bad)


def _m(series, method=None):
    return {"name": "m", "version": "1", "series": series, "method": method}


def _s(code, method, role, status="active", target="variance", level="security"):
    return {"series_code": code, "method": method, "role": role,
            "series_status": status, "target": target, "level": level}  # fmt: skip


def test_the_method_rule():
    bench = _s("sec_vol_ewma", "ewma", "benchmark")
    garch = _s("sec_vol_garch_t", "garch_t", "challenger")
    gjr = _s("sec_vol_gjr", "gjr_skewt", "challenger", status="candidate")
    # One active challenger: served.
    chosen, notes = forecasts._choose_series(_m([bench, garch, gjr]), target="variance")
    assert chosen is garch and notes == []
    # None active: the benchmark, said in a note.
    chosen, notes = forecasts._choose_series(_m([bench, gjr]), target="variance")
    assert chosen is bench and "serving the benchmark sec_vol_ewma" in notes[0]
    # Several active: refused, listed.
    other = _s("sec_vol_har", "har_rv", "challenger")
    with pytest.raises(
        base.DataSourceError, match="several active challengers.*sec_vol_har"
    ):
        forecasts._choose_series(_m([bench, garch, other]), target="variance")
    # A candidate only when named, and said.
    chosen, notes = forecasts._choose_series(
        _m([bench, gjr], "gjr_skewt"), target="variance"
    )
    assert chosen is gjr and "candidate" in notes[0]
    with pytest.raises(base.DataSourceError, match="no series for return"):
        forecasts._choose_series(_m([bench]), target="return")


def test_models_and_series(scored, migrated_dsn):
    panel = forecasts.forecast_models(dsn=migrated_dsn, model="golden_vol")
    rows = panel.table.to_pylist()
    assert {r["model_name"] for r in rows} == {"golden_vol"}
    assert [r["position"] for r in rows] == sorted(r["position"] for r in rows)
    assert json.loads(rows[0]["config"])
    with pytest.raises(base.DataSourceError, match="no forecast model version matches"):
        forecasts.forecast_models(
            dsn=migrated_dsn, model="golden_vol", status="production"
        )
    # No production version: the series read by name and version only.
    with pytest.raises(base.DataSourceError, match="no production version"):
        forecasts.forecast_series(dsn=migrated_dsn, model="golden_vol")
    with pytest.raises(base.DataSourceError, match="nearest: golden_vol"):
        forecasts.forecast_series(dsn=migrated_dsn, model="golden_vl@1")
    s = forecasts.forecast_series(dsn=migrated_dsn, model=MODEL).table.to_pylist()
    assert {r["role"] for r in s} <= {"benchmark", "challenger"}
    assert all(r["horizons"] for r in s)
    ewma = forecasts.forecast_series(dsn=migrated_dsn, model=MODEL + ":ewma").table
    assert set(ewma["method"].to_pylist()) == {"ewma"}
    with pytest.raises(base.DataSourceError, match="has no 'arima' series"):
        forecasts.forecast_series(dsn=migrated_dsn, model=MODEL + ":arima")


def test_runs(scored, migrated_dsn):
    rows = forecasts.forecast_runs(dsn=migrated_dsn, model=MODEL).table.to_pylist()
    assert len(rows) == 2  # the compute run and the accuracy score run
    assert {r["run_type"] for r in rows}
    assert all(json.loads(r["row_counts"]) for r in rows)
    with pytest.raises(base.DataSourceError, match="ending on or after"):
        forecasts.forecast_runs(dsn=migrated_dsn, model=MODEL, since="2099-01-01")


# -- accuracy -----------------------------------------------------------------
def test_accuracy_keeps_live_and_backfilled_apart(scored, migrated_dsn):
    panel = forecasts.forecast_accuracy(dsn=migrated_dsn, model=MODEL)
    rows = panel.table.to_pylist()
    assert len(rows) == 1400
    assert panel.table.column_names[-6:] == list(forecasts.LINEAGE)
    keys = [(r["series_code"], r["horizon_sessions"], r["level"], r["entity_code"],
             r["slice"], r["origin_month"], r["measure"], r["provenance"])
            for r in rows]  # fmt: skip
    assert len(set(keys)) == len(keys)
    assert {r["provenance"] for r in rows} <= {"live", "backfilled"}
    assert all(r["config_hash"] for r in rows)
    bench = {r["series_code"]: r["benchmark_code"] for r in rows}
    assert bench.get("sec_vol_garch_t") == "sec_vol_ewma"
    assert panel.lineage["provenance_rule"] == "any"


def test_accuracy_as_of_and_provenance(scored, migrated_dsn):
    rows = forecasts.forecast_accuracy(dsn=migrated_dsn, model=MODEL).table.to_pylist()
    through = sorted({r["complete_through"] for r in rows})
    cut = through[len(through) // 2]
    panel = forecasts.forecast_accuracy(dsn=migrated_dsn, model=MODEL, as_of=cut)
    kept = panel.table.to_pylist()
    assert kept and all(r["complete_through"] <= cut for r in kept)
    assert len(kept) < len(rows)
    assert any("origin axis" in n for n in panel.lineage["notes"])
    with pytest.raises(base.DataSourceError, match="first is complete through"):
        forecasts.forecast_accuracy(dsn=migrated_dsn, model=MODEL, as_of="2000-01-31")
    provs = {r["provenance"] for r in rows}
    for p in ("live", "backfilled"):
        if p in provs:
            got = forecasts.forecast_accuracy(
                dsn=migrated_dsn, model=MODEL, provenance=p
            )
            assert set(got.table["provenance"].to_pylist()) == {p}
        else:
            with pytest.raises(base.DataSourceError, match=f"no {p} accuracy row"):
                forecasts.forecast_accuracy(dsn=migrated_dsn, model=MODEL, provenance=p)
    with pytest.raises(base.DataSourceError, match="provenance 'all'"):
        forecasts.forecast_accuracy(dsn=migrated_dsn, model=MODEL, provenance="all")


def test_accuracy_filters_and_refusals(scored, migrated_dsn):
    got = forecasts.forecast_accuracy(
        dsn=migrated_dsn, model=MODEL + ":ewma", horizon="21"
    )
    assert set(got.table["series_code"].to_pylist()) == {"sec_vol_ewma"}
    assert set(got.table["horizon_sessions"].to_pylist()) == {21}
    with pytest.raises(base.DataSourceError, match="has no series sec_vol_nope"):
        forecasts.forecast_accuracy(
            dsn=migrated_dsn, model=MODEL, series=["sec_vol_nope"]
        )
    with pytest.raises(base.DataSourceError, match="no accuracy row"):
        forecasts.forecast_accuracy(dsn=migrated_dsn, model=MODEL, start_date="2099-01")
    _production(scored)
    # The production version by default.
    assert forecasts.forecast_accuracy(
        dsn=migrated_dsn, model="golden_vol"
    ).table.num_rows


# -- diagnostics --------------------------------------------------------------
def test_diagnostics(scored, migrated_dsn):
    panel = forecasts.forecast_diagnostics(dsn=migrated_dsn, model=MODEL)
    rows = panel.table.to_pylist()
    assert rows and panel.lineage["breaches"] == sum(r["breached"] for r in rows)
    breached = forecasts.forecast_diagnostics(
        dsn=migrated_dsn, model=MODEL, breached_only=True
    ).table.to_pylist()
    assert breached and all(r["breached"] for r in breached)
    scopes = {r["scope"] for r in rows}
    one = sorted(scopes)[0]
    got = forecasts.forecast_diagnostics(dsn=migrated_dsn, model=MODEL, scope=one)
    assert set(got.table["scope"].to_pylist()) == {one}
    with pytest.raises(base.DataSourceError, match="scope 'any'"):
        forecasts.forecast_diagnostics(dsn=migrated_dsn, model=MODEL, scope="any")


# -- the command group ---------------------------------------------------------
def test_the_commands(scored, migrated_dsn):
    from duk.cli import main as duk_main

    def duk(*args):
        return CliRunner().invoke(
            duk_main, ["forecast", *args], env={"FAFNIR_DSN": migrated_dsn}
        )

    out = duk("accuracy", "--model", MODEL, "--horizon", "21", "--json")
    assert out.exit_code == 0, out.output
    body = json.loads(out.stdout)
    assert body["provenance"]["read"] == "forecast_accuracy"
    assert {r["horizon_sessions"] for r in body["rows"]} == {21}
    out = duk("series", "--model", "golden_vol")
    assert out.exit_code == 1 and "no production version" in out.output
    for command in ("models", "runs", "diagnostics", "series"):
        out = duk(command, "--model", MODEL, "--csv")
        assert out.exit_code == 0, (command, out.output)
        assert out.stdout.splitlines()[0]  # the header


# -- the MCP tools -------------------------------------------------------------
def test_the_mcp_tools_give_the_rows_and_the_cap(scored, migrated_dsn, monkeypatch):
    from fafnir_mcp import tools

    answer = tools.forecast_accuracy(dsn=migrated_dsn, model=MODEL, horizon=[21])
    assert answer["truncated"] is False
    assert answer["provenance"]["read"] == "forecast_accuracy"
    assert {r["horizon_sessions"] for r in answer["rows"]} == {21}
    monkeypatch.setattr(tools, "FORECAST_ACCURACY_CAP", 10)
    cut = tools.forecast_accuracy(dsn=migrated_dsn, model=MODEL)
    assert cut["truncated"] is True and cut["row_count"] == 10
    with pytest.raises(Exception, match="no production version"):
        tools.forecast_series(dsn=migrated_dsn, model="golden_vol")
