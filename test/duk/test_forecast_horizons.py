"""duk.datasource.forecast_horizons (fafnir ADR 0044 §4; VM-A9, #364).

Held to the contract's expected values (doc/schemas/examples/
forecast-horizons.example.json) to 1e-12 relative, the same file norn's term
structure is held to; to the per-session form it sums; to closed-form cases; and,
for the GJR persistence with κ, to a simulation.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

from duk.datasource import forecast_horizons as fh

EXAMPLE = (
    Path(__file__).resolve().parents[2]
    / "doc"
    / "schemas"
    / "examples"
    / "forecast-horizons.example.json"
)
DOC = json.loads(EXAMPLE.read_text("utf-8"))
REL = 1e-12


def _fit(case) -> fh.Fit:
    p = case["params"]
    return fh.Fit(
        method=case["method"],
        omega=p.get("omega"),
        alpha=p.get("alpha"),
        beta=p.get("beta"),
        gamma=p.get("gamma", 0.0),
        kappa=p.get("kappa"),
        long_run_var_shrunk=p.get("long_run_var_shrunk"),
    )


def _blend() -> fh.Blend:
    c = DOC["constants"]
    return fh.Blend(phi_cap=c["phi_cap"], start_h=c["blend_start_h"],
                    delta=c["blend_delta"])  # fmt: skip


def test_the_module_constants_are_the_contracts():
    assert _blend() == fh.DEFAULT_BLEND


@pytest.mark.parametrize("case", DOC["cases"], ids=lambda c: c["name"])
def test_the_contract_examples(case):
    fit, exp = _fit(case), case["expected"]
    assert fit.persistence() == pytest.approx(exp["phi"], rel=REL)
    if exp["long_run_variance"] is None:
        assert fit.long_run_variance() is None
    else:
        assert fit.long_run_variance() == pytest.approx(
            exp["long_run_variance"], rel=REL
        )
    assert fit.persistence_capped() is exp["persistence_capped"]
    for h, v in exp["variance"].items():
        got = fh.horizon_variance(case["var_h1"], fit, int(h))
        assert got == pytest.approx(v, rel=REL), h
    for kind in ("var", "es"):
        for h, levels in exp[kind].items():
            for level, v in levels.items():
                tail = fh.var_es(case["var_h1"], fit, case["params"],
                                 case["rf_log_return"][h], int(h), float(level))  # fmt: skip
                assert getattr(tail, kind) == pytest.approx(v, rel=REL), (h, level)
                assert tail.approximation is (int(h) > 1)


@pytest.mark.parametrize("case", DOC["cases"], ids=lambda c: c["name"])
def test_the_closed_form_is_the_sum_of_its_sessions(case):
    fit = _fit(case)
    total = 0.0
    for k in range(1, 300):
        total += fh.session_variance(case["var_h1"], fit, k)
        if k in (1, 5, 63, 64, 126, 252, 299):
            assert fh.horizon_variance(case["var_h1"], fit, k) == pytest.approx(
                total, rel=1e-10
            ), k


def test_closed_form_cases():
    # φ = 0: every session after the first is V_L = ω.
    flat = fh.Fit("garch_t", omega=2e-4, alpha=0.0, beta=0.0, kappa=0.5)
    assert fh.horizon_variance(5e-4, flat, 10) == pytest.approx(5e-4 + 9 * 2e-4)
    # Starting at V_L, the term structure is flat: h·V_L.
    fit = fh.Fit("garch_t", omega=1e-6, alpha=0.05, beta=0.9, kappa=0.5)
    vl = fit.long_run_variance()
    assert vl == pytest.approx(2e-5)
    assert fh.horizon_variance(vl, fit, 63) == pytest.approx(63 * vl, rel=1e-13)
    # EWMA is the square-root-of-time rule at every horizon, never blended.
    ewma = fh.Fit("ewma")
    assert fh.horizon_variance(4e-4, ewma, 2520) == pytest.approx(2520 * 4e-4)
    assert fh.blend_weight(252, ewma) is None
    assert fh.blend_weight(63, fit) is None
    assert fh.blend_weight(64, fit) == pytest.approx(1 - 0.998)


def test_kappa_by_simulation():
    """E[σ²_{t+k}] of a simulated GJR(1,1) with standardized Student-t shocks (κ =
    E[z² 1{z<0}] = 1/2 by symmetry) matches V_L + φ^{k−1}(σ²_{t+1} − V_L)."""
    rng = np.random.default_rng(20261217)
    nu, n, steps = 7.0, 400_000, 10
    fit = fh.Fit("gjr_skewt", omega=2e-6, alpha=0.03, beta=0.88, gamma=0.12, kappa=0.5)
    # κ itself, from the shocks.
    z = rng.standard_t(nu, size=n) / math.sqrt(nu / (nu - 2))
    assert np.mean(z * z * (z < 0)) == pytest.approx(0.5, abs=0.01)
    var = np.full(n, 4e-4)
    for k in range(1, steps + 1):
        expected = fh.session_variance(4e-4, fit, k)
        assert var.mean() == pytest.approx(expected, rel=0.01), k
        z = rng.standard_t(nu, size=n) / math.sqrt(nu / (nu - 2))
        x2 = var * z * z
        var = fit.omega + (fit.alpha + fit.gamma * (z < 0)) * x2 + fit.beta * var


def test_what_cannot_be_derived_is_refused():
    fit = fh.Fit("garch_t", omega=1e-6, alpha=0.05, beta=0.9, kappa=0.5)
    with pytest.raises(fh.HorizonError, match="shrunk long-run variance"):
        fh.horizon_variance(2e-4, fit, 64)
    with pytest.raises(fh.HorizonError, match="positive"):
        fh.horizon_variance(0.0, fit, 5)
    with pytest.raises(fh.HorizonError, match="no omega"):
        fh.horizon_variance(2e-4, fh.Fit("garch_t", alpha=0.1, beta=0.8), 5)
    with pytest.raises(fh.HorizonError, match="outside"):
        fh.horizon_variance(2e-4, fh.Fit("garch_t", omega=1e-6, alpha=0.2,
                                         beta=0.85, kappa=0.5), 5)  # fmt: skip
    with pytest.raises(fh.HorizonError, match="no closed form"):
        fh.horizon_variance(2e-4, fh.Fit("har_rv"), 5)
    with pytest.raises(fh.HorizonError, match="defined to 63"):
        fh.var_es(2e-4, fit, {"z_q95": -1.6, "z_es95": 2.0}, 0.0, 126, 0.05)
    with pytest.raises(fh.HorizonError, match="z_q99"):
        fh.var_es(2e-4, fit, {"z_q95": -1.6, "z_es95": 2.0}, 0.0, 1, 0.01)
