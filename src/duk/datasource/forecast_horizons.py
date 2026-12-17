"""Horizons derived on read from a forecast's stored state (fafnir ADR 0044 §4).

Most horizons are not stored (ADR 0038 §3): a row holds the next session's variance
σ²_{t+1|t} and names its fit, whose parameters give the rest in closed form. This
module is the one place a served horizon is computed. Pure functions over float64,
no I/O. norn computes the same closed forms for scoring (its
``volatility/garch.py``); both are held to the contract's expected values,
``doc/schemas/examples/forecast-horizons.example.json``, so the number served and
the number scored cannot drift apart unnoticed.

Units: variances of daily log total returns, decimal; ``horizon_variance(h)`` is
cumulative over sessions t+1 … t+h. VaR and ES are losses, positive, in log-return
units, about the risk-free log return over the horizon (zero excess).

The term structure (norn methodology §6.5, §6.6):

- **GARCH-t and GJR-skew-t.** φ = α + β + γκ (γ = 0 for GARCH; κ = E[z² 1{z<0}]
  stored per fit) and V_L = ω / (1 − φ). E[σ²_{t+k}] = V_L + φ^{k−1}(σ²_{t+1} − V_L),
  and V(h) = h·V_L + (σ²_{t+1} − V_L)(1 − φ^h)/(1 − φ) up to
  :data:`BLEND_START_H` sessions.
- **Above it, the cap and the blend.** The session variance becomes
  (1 − w_k) m_k + w_k V̄, with w_k = 1 − δ^{k − 63} and V̄ the shrunk long-run
  variance stored with the fit; m_k runs on the fitted φ and V_L, or, where φ
  exceeds :data:`PHI_CAP`, on φ_cap and V̄.
- **EWMA** (the benchmark): φ = 1, V(h) = h·σ²_{t+1}, never capped or blended.

VaR_a(h) = −(F(h) + q_a √V(h)) and ES_a(h) = e_a √V(h) − F(h), from the stored
standardized constants (``z_q95``, ``z_q99``, ``z_es95``, ``z_es99``) and F(h) the
risk-free log return over the horizon. Above one session that scales the one-session
distribution by √V(h): an approximation, which a read states (:data:`APPROXIMATION`).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

#: The persistence above which the blend runs on φ_cap and V̄ (methodology §6.6).
PHI_CAP = 0.995
#: The last session served on the fitted term structure; the blend starts after it.
BLEND_START_H = 63
#: The blend's decay: w_k = 1 − δ^{k − 63}.
BLEND_DELTA = 0.998
#: The horizons a read may ask for, in sessions (ADR 0044 §2).
HORIZONS = (1, 5, 21, 63, 126, 252, 756, 1260, 2520)
#: The tail probabilities VaR and ES are served at, and their constants' columns.
TAIL_CONSTANTS = {0.05: ("z_q95", "z_es95"), 0.01: ("z_q99", "z_es99")}
#: The horizons VaR and ES are served at.
VAR_HORIZONS = (1, 10)
#: What a VaR or ES above one session says it is.
APPROXIMATION = (
    "the one-session standardized distribution scaled by the square root of the "
    "cumulative variance: an approximation (norn methodology §6.11)"
)
#: The methods whose rows carry the GARCH family's parameters.
GARCH_METHODS = ("garch_t", "gjr_skewt")


class HorizonError(ValueError):
    """A horizon cannot be derived from what is stored: the read refuses it."""


@dataclass(frozen=True)
class Blend:
    """The cap and blend's constants (norn's model configuration, methodology
    §6.6). The defaults are ``us_vol_v1@1``'s and the contract example's."""

    phi_cap: float = PHI_CAP
    start_h: int = BLEND_START_H
    delta: float = BLEND_DELTA


DEFAULT_BLEND = Blend()


@dataclass(frozen=True)
class Fit:
    """What a horizon needs of a row's fit. EWMA rows carry ``method = "ewma"``
    and nothing else; GARCH-family rows carry ω, α, β, γ (0 for GARCH-t) and κ,
    and V̄ for a horizon above the blend's start."""

    method: str
    omega: Optional[float] = None
    alpha: Optional[float] = None
    beta: Optional[float] = None
    gamma: Optional[float] = 0.0
    kappa: Optional[float] = None
    long_run_var_shrunk: Optional[float] = None

    @property
    def is_ewma(self) -> bool:
        return self.method == "ewma"

    def persistence(self) -> float:
        """φ = α + β + γκ; 1 for EWMA."""
        if self.is_ewma:
            return 1.0
        if self.method not in GARCH_METHODS:
            raise HorizonError(f"no closed form for method {self.method!r}")
        gamma = self.gamma or 0.0
        needed = {"omega": self.omega, "alpha": self.alpha, "beta": self.beta}
        if gamma:
            needed["kappa"] = self.kappa
        missing = [k for k, v in needed.items() if v is None or not math.isfinite(v)]
        if missing:
            raise HorizonError(f"the fit has no {', '.join(missing)}")
        phi = self.alpha + self.beta + gamma * (self.kappa if gamma else 0.0)
        if not 0.0 <= phi < 1.0:
            raise HorizonError(f"persistence {phi!r} is outside [0, 1)")
        if not self.omega > 0.0:
            raise HorizonError(f"omega must be positive, not {self.omega!r}")
        return phi

    def long_run_variance(self) -> Optional[float]:
        """V_L = ω / (1 − φ); None for EWMA, which has none."""
        if self.is_ewma:
            return None
        return self.omega / (1.0 - self.persistence())

    def persistence_capped(self, blend: Blend = DEFAULT_BLEND) -> bool:
        return not self.is_ewma and self.persistence() > blend.phi_cap


def _geometric(r: float, n: int) -> float:
    """r + r² + … + rⁿ for 0 ≤ r ≤ 1, accurate near 1."""
    if n <= 0 or r == 0.0:
        return 0.0
    if r == 1.0:
        return float(n)
    return r * -math.expm1(n * math.log(r)) / (1.0 - r)


def _check_variance(var_h1: float) -> None:
    if var_h1 is None or not (math.isfinite(var_h1) and var_h1 > 0.0):
        raise HorizonError(f"the next-session variance must be positive: {var_h1!r}")


def session_variance(
    var_h1: float, fit: Fit, k: int, blend: Blend = DEFAULT_BLEND
) -> float:
    """E[σ²_{t+k|t}], session k's variance, capped and blended above the blend's
    start. The per-session form :func:`horizon_variance` sums in closed form."""
    _check_variance(var_h1)
    if k < 1:
        raise HorizonError(f"a horizon is at least one session: {k!r}")
    if fit.is_ewma:
        return var_h1
    phi = fit.persistence()
    vl = fit.omega / (1.0 - phi)
    if k <= blend.start_h:
        return vl + phi ** (k - 1) * (var_h1 - vl)
    vbar = _vbar(fit, blend)
    phi_d, vl_d = (blend.phi_cap, vbar) if phi > blend.phi_cap else (phi, vl)
    m = vl_d + phi_d ** (k - 1) * (var_h1 - vl_d)
    w = 1.0 - blend.delta ** (k - blend.start_h)
    return (1.0 - w) * m + w * vbar


def _vbar(fit: Fit, blend: Blend) -> float:
    v = fit.long_run_var_shrunk
    if v is None or not (math.isfinite(v) and v > 0.0):
        raise HorizonError(
            f"a horizon above {blend.start_h} sessions needs the shrunk long-run "
            "variance, which this fit does not carry"
        )
    return v


def horizon_variance(
    var_h1: float, fit: Fit, h: int, blend: Blend = DEFAULT_BLEND
) -> float:
    """V(h) = Σ_{k=1}^{h} E[σ²_{t+k|t}], in closed form."""
    _check_variance(var_h1)
    if h < 1:
        raise HorizonError(f"a horizon is at least one session: {h!r}")
    if fit.is_ewma:
        return h * var_h1
    phi = fit.persistence()
    vl = fit.omega / (1.0 - phi)
    h0 = blend.start_h
    n = min(h, h0)
    base = n * vl + (var_h1 - vl) * (1.0 + _geometric(phi, n - 1))
    if h <= h0:
        return base
    vbar = _vbar(fit, blend)
    phi_d, vl_d = (blend.phi_cap, vbar) if phi > blend.phi_cap else (phi, vl)
    j = h - h0
    d = blend.delta
    return (
        base
        + j * vbar
        + (vl_d - vbar) * _geometric(d, j)
        + (var_h1 - vl_d) * phi_d ** (h0 - 1) * _geometric(d * phi_d, j)
    )


def blend_weight(h: int, fit: Fit, blend: Blend = DEFAULT_BLEND) -> Optional[float]:
    """The blend's weight on V̄ at the horizon's last session, w_h; None where no
    blend applies (EWMA, or h at or below the blend's start)."""
    if fit.is_ewma or h <= blend.start_h:
        return None
    return 1.0 - blend.delta ** (h - blend.start_h)


@dataclass(frozen=True)
class Tail:
    """VaR and ES at tail probability ``level`` over ``horizon`` sessions."""

    level: float
    horizon: int
    var: float
    es: float
    approximation: bool


def var_es(
    var_h1: float,
    fit: Fit,
    constants: dict,
    rf_log_return: float,
    horizon: int,
    level: float,
    blend: Blend = DEFAULT_BLEND,
) -> Tail:
    """VaR and ES as losses: −(F + q·√V(h)) and e·√V(h) − F, with ``constants`` the
    stored ``z_q95`` … ``z_es99`` and ``rf_log_return`` F over the horizon."""
    if level not in TAIL_CONSTANTS:
        raise HorizonError(f"VaR and ES are served at {sorted(TAIL_CONSTANTS)}")
    if horizon > blend.start_h:
        raise HorizonError(f"VaR and ES are defined to {blend.start_h} sessions")
    q_col, e_col = TAIL_CONSTANTS[level]
    q, e = constants.get(q_col), constants.get(e_col)
    if q is None or e is None or not (math.isfinite(q) and math.isfinite(e)):
        raise HorizonError(f"the fit has no {q_col} or {e_col}")
    if rf_log_return is None or not math.isfinite(rf_log_return):
        raise HorizonError(f"no risk-free log return over {horizon} sessions")
    sd = math.sqrt(horizon_variance(var_h1, fit, horizon, blend))
    return Tail(
        level=level,
        horizon=horizon,
        var=-(rf_log_return + q * sd),
        es=e * sd - rf_log_return,
        approximation=horizon > 1,
    )
