"""duk.datasource.forecasts: the value reads, forecast_vol, forecast_var and
forecast_realized (fafnir ADR 0044; VM-A9, #364).

Integration tests (need FAFNIR_TEST_DSN) on norn's golden run, its realized set and
its score runs, loaded into a store as fafnir loads them. What is tested is what a
reader would get silently wrong: a derived horizon that is not the closed form of
the row's own fit, a later refit or origin read as of an earlier date, backfilled
rows read as live, a pending target dropped or zero, an empty frame in place of a
refusal. Each expected value is computed here from the fixture's files, not by the
module under test.
"""

from __future__ import annotations

import datetime as dt
import glob
import math
from test.duk.factor_support import factor_calendar, factor_loaded  # noqa: F401
from test.fafnir import forecast_artifact_fixture as F
from test.fafnir.test_forecast_load import (  # noqa: F401
    JAN_31,
    _evening,
    _sync,
    fdb,
    load,
    store,
)

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from duk.datasource import base
from duk.datasource import forecast_horizons as H
from duk.datasource import forecasts

pytestmark = pytest.mark.integration

MODEL = "golden_vol@1"
MID = dt.date(2024, 8, 15)  # an ordinary session
MONTH_END = dt.date(2024, 8, 30)
SID = 1001


@pytest.fixture()
def loaded(fdb, load, store, monkeypatch):  # noqa: F811
    _sync(fdb)
    for art in ("golden_vol.1", "realized"):
        result = load(art)
        assert result.status == "loaded", result.message
    monkeypatch.setenv(forecasts.STORE_ENV, str(store.root))
    return fdb


def _fixture(dataset: str, **match) -> list[dict]:
    src = "realized" if dataset == "security_realized" else "golden_vol.1"
    rows = []
    for path in sorted(
        glob.glob(str(F.FIXTURES / src / dataset / "**" / "*.parquet"), recursive=True)
    ):
        for r in pq.read_table(path).to_pylist():
            if all(r.get(k) == v for k, v in match.items()):
                rows.append(r)
    return rows


def _state(origin, sid=SID) -> dict:
    (row,) = _fixture("security_state", security_id=sid, origin_date=origin)
    return row


def _param(code, end, sid=SID) -> dict:
    (row,) = [
        r
        for r in _fixture("security_param", security_id=sid, series_code=code)
        if r["training_end"] == end and r["horizon_sessions"] is None
    ]
    return row


def _by(rows, *keys):
    return {tuple(r[k] for k in keys): r for r in rows}


def _sum_of_sessions(v1, p, h, phi_cap=0.995, start=63, delta=0.998):
    """V(h) session by session (norn methodology §6.5, §6.6), independently of
    forecast_horizons' closed form."""
    phi = p["alpha"] + p["beta"] + (p["gamma"] or 0.0) * p["kappa"]
    vl = p["omega"] / (1 - phi)
    vbar = p["long_run_var_shrunk"]
    total = 0.0
    for k in range(1, h + 1):
        if k <= start:
            total += vl + phi ** (k - 1) * (v1 - vl)
        else:
            pd_, vd = (phi_cap, vbar) if phi > phi_cap else (phi, vl)
            m = vd + pd_ ** (k - 1) * (v1 - vd)
            w = 1 - delta ** (k - start)
            total += (1 - w) * m + w * vbar
    return total


# -- forecast_vol ------------------------------------------------------------
def test_vol_serves_the_benchmark_with_its_lineage(loaded, migrated_dsn):
    panel = forecasts.forecast_vol(
        dsn=migrated_dsn, model=MODEL, security_ids=[SID], date=MID
    )
    rows = panel.table.to_pylist()
    v1 = _state(MID)["sec_vol_ewma__var_h1"]
    got = _by(rows, "horizon_sessions")
    assert sorted(h for (h,) in got) == [1, 21, 63, 252]
    assert got[(1,)]["variance"] == v1 and got[(1,)]["source"] == "stored"
    for h in (21, 63, 252):
        r = got[(h,)]
        assert r["variance"] == pytest.approx(h * v1, rel=1e-14)
        assert r["source"] == "derived" and r["blend_weight"] is None
        assert r["volatility_ann"] == pytest.approx(math.sqrt(252 * v1), rel=1e-12)
    r = got[(21,)]
    assert (r["symbol"], r["series_code"], r["method"]) == (
        "NORN1001",
        "sec_vol_ewma",
        "ewma",
    )
    assert (r["model_name"], r["model_version"], r["provenance"]) == (
        "golden_vol",
        "1",
        "backfilled",
    )
    assert r["run_id"] == F.MODEL_RUN and r["input_dq"] is False
    assert panel.table.column_names[-7:] == [*forecasts.LINEAGE, "input_dq"]
    lineage = panel.lineage
    assert any("serving the benchmark sec_vol_ewma" in n for n in lineage["notes"])
    assert lineage["run_ids"] == [F.MODEL_RUN]
    assert lineage["files"] and all("sha256" in f for f in lineage["files"])


def test_vol_derives_garch_horizons_from_the_rows_own_fit(loaded, migrated_dsn):
    code = "sec_vol_gjr_skewt"
    state = _state(MID)
    refit = state[f"{code}__refit"]
    p = _param(code, refit)
    panel = forecasts.forecast_vol(
        dsn=migrated_dsn,
        model=MODEL + ":gjr_skewt",
        security_ids=[SID],
        date=MID,
        horizon="5,21,63,126,252",
    )
    got = _by(panel.table.to_pylist(), "horizon_sessions")
    v1 = state[f"{code}__var_h1"]
    for h in (5, 21, 63, 126, 252):
        r = got[(h,)]
        assert r["variance"] == pytest.approx(_sum_of_sessions(v1, p, h), rel=1e-12)
        assert (r["refit_date"], r["training_end"]) == (p["refit_date"], refit)
        assert r["training_end"] <= MID
    assert got[(63,)]["blend_weight"] is None
    assert got[(252,)]["blend_weight"] == pytest.approx(1 - 0.998**189)
    assert any("capped and blended" in n for n in panel.lineage["notes"])
    assert any("candidate" in n for n in panel.lineage["notes"])


def test_vol_fallback_rows_are_flagged_and_served_from_the_ewma_state(
    loaded, migrated_dsn
):
    code = "sec_vol_garch_t"
    origin = F.origins()[0]
    state = _state(origin)
    assert state[f"{code}__fallback"] and state[f"{code}__refit"] is None
    panel = forecasts.forecast_vol(
        dsn=migrated_dsn,
        model=MODEL + ":garch_t",
        security_ids=[SID],
        date=origin,
        horizon=[21],
    )
    (r,) = panel.table.to_pylist()
    v1 = state[f"{code}__var_h1"]
    assert r["variance"] == pytest.approx(21 * v1, rel=1e-14)
    assert r["fallback_reason"] == state[f"{code}__fallback_reason"]
    assert any("fallbacks" in n for n in panel.lineage["notes"])


def test_vol_har_month_end_horizons_are_stored_only_there(loaded, migrated_dsn):
    code = "sec_vol_har_rv"
    har = MODEL + ":har_rv"
    (stored,) = [
        r
        for r in _fixture("security_monthend", security_id=SID, origin_date=MONTH_END)
        if r["series_code"] == code and r["horizon_sessions"] == 63
    ]
    panel = forecasts.forecast_vol(
        dsn=migrated_dsn, model=har, security_ids=[SID], date=MONTH_END, horizon=63
    )
    (r,) = panel.table.to_pylist()
    assert (r["variance"], r["source"]) == (stored["variance"], "stored")
    # An ordinary origin: named, refused with what is served; by default, dropped.
    with pytest.raises(base.DataSourceError, match="month-end origins only"):
        forecasts.forecast_vol(
            dsn=migrated_dsn, model=har, security_ids=[SID], date=MID, horizon=63
        )
    panel = forecasts.forecast_vol(
        dsn=migrated_dsn, model=har, security_ids=[SID], date=MID
    )
    got = _by(panel.table.to_pylist(), "horizon_sessions")
    assert sorted(h for (h,) in got) == [1, 21]
    assert got[(21,)]["variance"] == _state(MID)[f"{code}__var_h21"]
    assert any("not served at these origins" in n for n in panel.lineage["notes"])
    with pytest.raises(base.DataSourceError, match="serves no horizon 10"):
        forecasts.forecast_vol(dsn=migrated_dsn, model=har, date=MID, horizon=10)


def test_vol_as_of_and_the_origins(loaded, migrated_dsn):
    origins = F.origins()
    # Neither date nor range: the latest origin on or before the as-of.
    panel = forecasts.forecast_vol(
        dsn=migrated_dsn, model=MODEL, security_ids=[SID], as_of=MID, horizon=1
    )
    assert {r["origin_date"] for r in panel.table.to_pylist()} == {MID}
    assert panel.lineage["as_of"] == MID.isoformat()
    latest = forecasts.forecast_vol(
        dsn=migrated_dsn, model=MODEL, security_ids=[SID], horizon=1
    )
    assert {r["origin_date"] for r in latest.table.to_pylist()} == {origins[-1]}
    # A range is cut at the as-of; a date after it, or an as-of before the first
    # origin, is refused.
    panel = forecasts.forecast_vol(
        dsn=migrated_dsn,
        model=MODEL,
        security_ids=[SID],
        start_date="2024-08-01",
        end_date="2024-09-30",
        as_of=MID,
        horizon=1,
    )
    assert max(r["origin_date"] for r in panel.table.to_pylist()) == MID
    with pytest.raises(base.DataSourceError, match="after the as-of"):
        forecasts.forecast_vol(dsn=migrated_dsn, model=MODEL, date=MONTH_END, as_of=MID)
    with pytest.raises(base.DataSourceError, match="the first is 2024-01-02"):
        forecasts.forecast_vol(dsn=migrated_dsn, model=MODEL, as_of="2023-12-29")
    with pytest.raises(base.DataSourceError, match="no origin of golden_vol@1 is"):
        forecasts.forecast_vol(dsn=migrated_dsn, model=MODEL, date="2025-03-03")
    with pytest.raises(base.DataSourceError, match="aggregate volatility"):
        forecasts.forecast_vol(dsn=migrated_dsn, model=MODEL, level="aggregate")


def test_vol_provenance_live_and_any(
    loaded, load, tmp_path, migrated_dsn  # noqa: F811
):
    with pytest.raises(base.DataSourceError, match="before the first live night"):
        forecasts.forecast_vol(dsn=migrated_dsn, model=MODEL, provenance="live")
    # A live night for the last origin: designated over the backfill.
    live = F.variant(tmp_path, run_type="daily", origins=[JAN_31])
    assert load(live, now=_evening(JAN_31)).provenance == "live"
    rows = forecasts.forecast_vol(
        dsn=migrated_dsn,
        model=MODEL,
        security_ids=[SID],
        start_date="2025-01-30",
        end_date="2025-01-31",
        horizon=1,
    ).table.to_pylist()
    assert {(r["origin_date"], r["provenance"], r["run_id"]) for r in rows} == {
        (dt.date(2025, 1, 30), "backfilled", F.MODEL_RUN),
        (JAN_31, "live", live.name),
    }
    rows = forecasts.forecast_vol(
        dsn=migrated_dsn,
        model=MODEL,
        security_ids=[SID],
        start_date="2025-01-30",
        end_date="2025-01-31",
        provenance="live",
        horizon=1,
    ).table.to_pylist()
    assert {r["origin_date"] for r in rows} == {JAN_31}


def test_a_refit_after_its_origin_is_refused():
    code = "sec_vol_garch_t"
    row = {
        "security_id": SID,
        "origin_date": MID,
        f"{code}__var_h1": 1e-4,
        f"{code}__refit": MONTH_END,
    }
    with pytest.raises(base.DataSourceError, match="after its origin"):
        forecasts._state_fits(
            None,
            m={"model_id": 1},
            s={"series_code": code, "method": "garch_t"},
            rows=[row],
            origins={MID: ("r", "backfilled")},
            files=[],
        )


# -- forecast_var ------------------------------------------------------------
def _rates(db, rows):
    sid = db.fetchval("SELECT series_id FROM core.economic_series WHERE is_risk_free")
    for obs, value in rows:
        db.execute(
            "INSERT INTO core.economic_observation "
            "(series_id, obs_date, vintage_date, vintage_source, value, source) "
            "VALUES (%s, %s, %s::date + 1, 'estimated', %s, 'fred')",
            (sid, obs, obs, value),
        )


def _f(rate, origin, end):
    price = 1 - rate / 100 * 91 / 360
    return (end - origin).days * math.log(1 / price) / 91


def test_var_needs_the_risk_free_rate(loaded, migrated_dsn):
    with pytest.raises(base.DataSourceError, match="no risk-free rate"):
        forecasts.forecast_var(dsn=migrated_dsn, model=MODEL, date=MID)


def test_var_of_the_benchmark_and_of_a_fit(loaded, migrated_dsn):
    _rates(loaded, [(dt.date(2024, 8, 13), "5.20")])
    sessions = {
        1: dt.date(2024, 8, 16),
        10: dt.date(2024, 8, 29),
    }
    # EWMA: Normal constants.
    panel = forecasts.forecast_var(
        dsn=migrated_dsn, model=MODEL, security_ids=[SID], date=MID
    )
    rows = _by(panel.table.to_pylist(), "horizon_sessions", "confidence")
    assert len(rows) == 4
    v1 = _state(MID)["sec_vol_ewma__var_h1"]
    normal = forecasts._normal_constants()
    assert normal["z_q99"] == pytest.approx(-2.3263478740408408, rel=1e-12)
    assert normal["z_es95"] == pytest.approx(2.0627128075074257, rel=1e-12)
    for h, end in sessions.items():
        f = _f(5.20, MID, end)
        sd = math.sqrt(h * v1)
        r = rows[(h, 0.99)]
        assert r["var"] == pytest.approx(-(f + normal["z_q99"] * sd), rel=1e-12)
        assert r["es"] == pytest.approx(normal["z_es99"] * sd - f, rel=1e-12)
        assert r["distribution"] == "normal"
        assert r["approximation"] is (h > 1)
    assert any("approximation" in n for n in panel.lineage["notes"])
    # GJR-skew-t: the fit's constants and term structure.
    code = "sec_vol_gjr_skewt"
    state = _state(MID)
    p = _param(code, state[f"{code}__refit"])
    panel = forecasts.forecast_var(
        dsn=migrated_dsn,
        model=MODEL + ":gjr_skewt",
        security_ids=[SID],
        date=MID,
        horizon=10,
        confidence=0.95,
    )
    (r,) = panel.table.to_pylist()
    sd = math.sqrt(_sum_of_sessions(state[f"{code}__var_h1"], p, 10))
    f = _f(5.20, MID, sessions[10])
    assert r["var"] == pytest.approx(-(f + p["z_q95"] * sd), rel=1e-12)
    assert r["es"] == pytest.approx(p["z_es95"] * sd - f, rel=1e-12)
    assert r["distribution"] == "skew_t"
    with pytest.raises(base.DataSourceError, match="serves no VaR"):
        forecasts.forecast_var(dsn=migrated_dsn, model=MODEL + ":har_rv", date=MID)
    with pytest.raises(base.DataSourceError, match="not 21"):
        forecasts.forecast_var(dsn=migrated_dsn, model=MODEL, date=MID, horizon=21)
    with pytest.raises(base.DataSourceError, match="confidence 0.9"):
        forecasts.forecast_var(dsn=migrated_dsn, model=MODEL, date=MID, confidence=0.9)


# -- forecast_realized ---------------------------------------------------------
def test_realized_estimates(loaded, migrated_dsn):
    (want,) = _fixture("security_realized", security_id=SID, origin_date=MID)
    panel = forecasts.forecast_realized(
        dsn=migrated_dsn,
        security_ids=[SID],
        date=MID,
        series=["sec_ret_total_1m", "sec_rv_cc_21"],
    )
    (r,) = panel.table.to_pylist()
    assert r["sec_ret_total_1m"] == want["sec_ret_total_1m"]
    assert r["sec_rv_cc_21"] == want["sec_rv_cc_21"]
    assert (r["run_id"], r["provenance"]) == (F.REALIZED_RUN, "backfilled")
    assert panel.lineage["units"] == {
        "sec_ret_total_1m": "log_return",
        "sec_rv_cc_21": "variance_per_session",
    }
    assert panel.lineage["model"] is None
    panel = forecasts.forecast_realized(
        dsn=migrated_dsn,
        security_ids=[SID],
        date=MID,
        series="sec_ret_total_1m,sec_rv_cc_21",
        simple=True,
        annualize=True,
    )
    (r,) = panel.table.to_pylist()
    assert r["sec_ret_total_1m"] == pytest.approx(math.expm1(want["sec_ret_total_1m"]))
    assert r["sec_rv_cc_21"] == pytest.approx(math.sqrt(252 * want["sec_rv_cc_21"]))
    assert panel.lineage["units"]["sec_rv_cc_21"] == "annualized_volatility"
    every = forecasts.forecast_realized(dsn=migrated_dsn, date=MID).table
    assert every.num_rows == len(_fixture("security_realized", origin_date=MID))
    assert "sec_rv_semidev_252" in every.column_names
    with pytest.raises(base.DataSourceError, match="nearest: sec_rv_cc_21"):
        forecasts.forecast_realized(dsn=migrated_dsn, date=MID, series=["sec_rv_c_21"])


def test_realized_targets_pending_and_rescored(
    loaded, load, migrated_dsn  # noqa: F811
):
    assert load(F.SCORE_TARGETS).status == "loaded"
    origin = dt.date(2024, 8, 1)
    panel = forecasts.forecast_realized(
        dsn=migrated_dsn, security_ids=[1006, SID], date=origin, targets=True
    )
    rows = _by(panel.table.to_pylist(), "security_id", "horizon_sessions")
    pending = rows[(1006, 63)]
    assert pending["pending"] is True
    assert pending["realized_log_return"] is None
    assert pending["pending_reason"] == "delisting_return_not_loaded"
    assert rows[(SID, 63)]["pending"] is False
    assert rows[(SID, 63)]["realized_variance"] > 0
    assert any("pending" in n for n in panel.lineage["notes"])
    # As of a day before the 63-session targets matured: they are not read.
    early = forecasts.forecast_realized(
        dsn=migrated_dsn,
        security_ids=[SID],
        date=origin,
        targets=True,
        as_of="2024-09-03",
    ).table.to_pylist()
    assert {r["horizon_sessions"] for r in early} == {1, 5, 10, 21}
    # fu's return arrives: the rescoring's row is the latest loaded.
    assert load(F.RESCORE_TARGETS).status == "loaded"
    rows = _by(
        forecasts.forecast_realized(
            dsn=migrated_dsn, security_ids=[1006], date=origin, targets=True
        ).table.to_pylist(),
        "horizon_sessions",
    )
    assert rows[(63,)]["pending"] is False
    assert rows[(63,)]["realized_log_return"] is not None
    with pytest.raises(base.DataSourceError, match="name a date"):
        forecasts.forecast_realized(dsn=migrated_dsn, targets=True)


# -- the size guard and the command ------------------------------------------------
def test_the_size_guard():
    guard = forecasts._guard_values("forecast_vol", 4)
    guard({"date": "2024-08-15"})  # 6,000 x 1 x 4
    with pytest.raises(base.DataSourceError, match="more than the fafnir API"):
        guard({"start_date": "2024-01-01", "end_date": "2024-12-31"})
    guard({"start_date": "2024-01-01", "end_date": "2024-12-31", "security_ids": [1]})


def test_the_commands(loaded, migrated_dsn):
    from duk.cli import main

    env = {"FAFNIR_DSN": migrated_dsn}
    result = CliRunner().invoke(
        main,
        ["forecast", "vol", "sid:1001", "--date", "2024-08-15",
         "--model", MODEL, "--horizon", "21", "--json"],
        env=env,
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert '"volatility_ann"' in result.stdout
    result = CliRunner().invoke(
        main,
        ["forecast", "realized", "--date", "2024-08-15",
         "--series", "sec_rv_cc_21", "--csv"],
        env=env,
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    result = CliRunner().invoke(
        main,
        ["forecast", "var", "--date", "2024-08-15", "--model", MODEL],
        env=env,
    )  # fmt: skip
    assert result.exit_code == 1 and "no risk-free rate" in result.output


def test_horizons_module_agrees():
    # The read and the module share one closed form; a sanity anchor that the
    # session sum above is the methodology's.
    p = {"omega": 6e-6, "alpha": 0.08, "beta": 0.9, "gamma": 0.0, "kappa": 0.5,
         "long_run_var_shrunk": 3.2e-4}  # fmt: skip
    fit = H.Fit("garch_t", 6e-6, 0.08, 0.9, 0.0, 0.5, 3.2e-4)
    for h in (5, 63, 252):
        assert H.horizon_variance(5e-4, fit, h) == pytest.approx(
            _sum_of_sessions(5e-4, p, h), rel=1e-12
        )
