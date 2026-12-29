"""The factor DQ checks over one run's outputs (ADR 0029 §5).

Seven of the nine checks are properties of a run's own files and are written here
once, as functions of a :class:`RunData`. The loader runs them on the staged files
before it promotes anything (ADR 0026 §3, step 3), and ``fafnir dq run`` runs them
on what the store and the ``factor`` tables hold (:mod:`fafnir.dq.checks`). The
other two, ``factor_store_register`` and ``factor_run_gap``, are about the store
and the register as a whole and live with the stored checks.

Each check states one property and a tolerance, so it can be expressed in another
engine without being redesigned (ADR 0029 §5). A check returns
:class:`Condition` s; ``error`` ones stop a load, ``warn`` ones are reported and
flagged and do not.

What one check cannot see is said, not guessed (:func:`not_checked`). Every
exposure file carries ``market_cap`` (contract version 2; version 1, which had none,
is retired), so both halves of ``factor_standardization`` are always checked: the
cap-weighted mean and the equal-weighted standard deviation. A file without
``market_cap`` is an error, never a mean left unjudged.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Optional

import numpy as np
import pandas as pd

#: The equal-weighted standard deviation of a style's final exposures over the
#: estimation universe is 1 within this (fu standardizes in float64 and stores
#: float32, so a few parts in 10^7 is rounding).
STANDARDIZATION_SD_TOL = 1e-4
#: The cap-weighted mean of a style's final exposures over the estimation universe
#: is 0 within this (contract version 2; float32 values, float64 caps).
STANDARDIZATION_MEAN_TOL = 1e-4
#: Fewer estimation-universe values than this on a date: the moment is not judged.
STANDARDIZATION_MIN_N = 10
#: |sum of cap share x industry return| is zero within this (both float64).
INDUSTRY_CONSTRAINT_TOL = 1e-9
#: An index level agrees with level(t-1) x (1 + f(t)) within this, relatively.
INDEX_LEVEL_REL_TOL = 1e-9
#: An index return equals the factor return within this.
INDEX_RETURN_TOL = 1e-12
#: An ESTU size more than this share away from its trailing median is flagged.
ESTU_SIZE_BAND = 0.25
#: The trailing window, and the fewest earlier sessions it needs.
ESTU_SIZE_WINDOW = 63
ESTU_SIZE_MIN_HISTORY = 20
#: A factor return beyond this many trailing standard deviations is flagged.
RETURN_OUTLIER_SIGMAS = 8.0
RETURN_OUTLIER_WINDOW = 252
RETURN_OUTLIER_MIN_HISTORY = 60
#: A style imputed for more than this share of the estimation universe on a date.
IMPUTATION_RATE_MAX = 0.50

#: What the run-level checks do not verify, reported with every result.
NOT_CHECKED = {
    "factor_coverage": (
        "coverage is judged against the run's own rows and summary, not against "
        "the warehouse's universe"
    ),
}


def not_checked() -> dict:
    """What a run's checks leave unverified."""
    return dict(NOT_CHECKED)


@dataclass(frozen=True)
class Condition:
    """One failed property: the check, its severity, what it is about, the numbers."""

    check: str
    severity: str  # 'error' stops a load; 'warn' does not
    key: dict
    detail: dict

    def as_dict(self) -> dict:
        return {
            "check": self.check,
            "severity": self.severity,
            "key": self.key,
            "detail": self.detail,
        }


@dataclass
class RunData:
    """One run's outputs, and the stored context its boundary needs.

    ``exposure`` holds the run's exposure rows (or None for a run without them).
    ``styles`` are the model's style factor codes in position order, which is also
    the bit order of the exposure file's ``imputed`` mask. The ``prev_*`` and
    ``*_history`` fields are what the warehouse already holds before the run's
    first session; empty when it holds nothing, and a check then judges the run
    alone.
    """

    run_id: str
    sessions: list[date]
    styles: list[str]
    exposure: Optional[pd.DataFrame] = None
    factor_return: Optional[pd.DataFrame] = None
    regression_stat: Optional[pd.DataFrame] = None
    index_level: Optional[pd.DataFrame] = None
    index_defs: dict = field(default_factory=dict)  # (code, method) -> (date, level)
    summary: Optional[dict] = None
    prev_levels: dict = field(default_factory=dict)  # (code, method) -> level
    prev_industry: Optional[pd.Series] = None  # security_id -> industry code
    #: security_id -> the industry on the security's last row with one in the stored
    #: exposure file the session before the run belongs to: a departed security's
    #: last cross-section row, for a delisting return carried into the run.
    prev_last_industry: Optional[pd.Series] = None
    return_history: Optional[pd.DataFrame] = None  # factor_code, date, factor_return
    estu_history: Optional[pd.Series] = None  # date -> n_estu, before the run
    #: What every condition's key starts with: the run, or for the nightly checks
    #: over a model's stored series, the model. Never the span judged: it moves
    #: every night, and a flag's key must not, or an acceptance would not hold.
    key_base: Optional[dict] = None


def _key(run: RunData, **parts: Any) -> dict:
    base = run.key_base if run.key_base is not None else {"run_id": run.run_id}
    return {**base, **{k: str(v) for k, v in parts.items()}}


def _finite(x: float) -> float | None:
    return None if x is None or not math.isfinite(x) else float(x)


# ---------------------------------------------------------------------------
# factor_coverage
# ---------------------------------------------------------------------------
def check_coverage(run: RunData) -> list[Condition]:
    """Every session of the run has exposure rows; the per-day counts are the ones
    the manifest's summary states; and a security covered on two sessions is
    covered on every session between them.

    A session with no rows, or counts that disagree with the summary, is an
    ``error`` (the run is incomplete or its manifest misdescribes it). A hole in a
    security's coverage is a ``warn``: a security can leave the coverage universe
    for a stretch (no market cap for a while) and come back.

    The summary's ``security_dates`` counts every exposure row, and its
    ``securities_per_day`` the day's cross-section: the covered rows. An exit row
    (``covered`` false: a security that left the coverage universe on a day it had
    a return, fu's ADR 0002) is in the first and not the second, so the per-day
    counts are of covered rows (ADR 0026, amendment 2026-12-19).
    """
    if run.exposure is None:
        return []
    out: list[Condition] = []
    e = run.exposure
    covered = e[e["covered"]] if "covered" in e.columns else e
    per_day = covered.groupby("date").size()
    missing = [d for d in run.sessions if d not in per_day.index]
    for d in missing:
        out.append(
            Condition("factor_coverage", "error", _key(run, date=d), {"rows": 0})
        )
    if run.summary and "securities_per_day" in run.summary and len(per_day):
        claimed = run.summary["securities_per_day"]
        found = {"min": int(per_day.min()), "max": int(per_day.max())}
        if found != {"min": claimed["min"], "max": claimed["max"]}:
            out.append(
                Condition(
                    "factor_coverage",
                    "error",
                    _key(run, summary="securities_per_day"),
                    {"manifest": claimed, "files": found},
                )
            )
    if run.summary and "security_dates" in run.summary:
        if int(run.summary["security_dates"]) != len(e):
            out.append(
                Condition(
                    "factor_coverage",
                    "error",
                    _key(run, summary="security_dates"),
                    {"manifest": run.summary["security_dates"], "files": len(e)},
                )
            )
    position = {d: i for i, d in enumerate(run.sessions)}
    idx = covered["date"].map(position)
    span = idx.groupby(covered["security_id"]).agg(["min", "max", "count"])
    holes = span[(span["max"] - span["min"] + 1) > span["count"]]
    held = idx[covered["security_id"].isin(holes.index)]
    held = held.groupby(covered["security_id"]).agg(set)
    for sid, row in holes.iterrows():
        # The hole is named by its last missing session, which stays the same as
        # the judged span moves, and changes when a new hole opens.
        last_missing = max(
            set(range(int(row["min"]), int(row["max"]))).difference(held[sid])
        )
        out.append(
            Condition(
                "factor_coverage",
                "warn",
                _key(
                    run,
                    security_id=int(sid),
                    last_missing=run.sessions[last_missing],
                ),
                {
                    "first": str(run.sessions[int(row["min"])]),
                    "last": str(run.sessions[int(row["max"])]),
                    "sessions_missing": int(row["max"] - row["min"] + 1 - row["count"]),
                },
            )
        )
    return out


# ---------------------------------------------------------------------------
# factor_estu_size
# ---------------------------------------------------------------------------
def check_estu_size(run: RunData) -> list[Condition]:
    """The estimation universe of each regression (``regression_stat.n_estu``) is
    within :data:`ESTU_SIZE_BAND` of its median over the trailing
    :data:`ESTU_SIZE_WINDOW` sessions, judged once there are
    :data:`ESTU_SIZE_MIN_HISTORY` of them (stored history first, then the run's)."""
    if run.regression_stat is None or run.regression_stat.empty:
        return []
    series = run.regression_stat.set_index("date")["n_estu"].sort_index()
    if run.estu_history is not None and len(run.estu_history):
        series = pd.concat([run.estu_history.sort_index(), series])
        series = series[~series.index.duplicated(keep="last")]
    values = series.to_numpy(dtype=float)
    dates = list(series.index)
    own = set(run.regression_stat["date"])
    out = []
    for i, d in enumerate(dates):
        if d not in own or i < ESTU_SIZE_MIN_HISTORY:
            continue
        window = values[max(0, i - ESTU_SIZE_WINDOW) : i]
        median = float(np.median(window))
        if median <= 0:
            continue
        drift = values[i] / median - 1.0
        if abs(drift) > ESTU_SIZE_BAND:
            out.append(
                Condition(
                    "factor_estu_size",
                    "warn",
                    _key(run, date=d),
                    {
                        "n_estu": int(values[i]),
                        "trailing_median": median,
                        "drift": round(drift, 6),
                    },
                )
            )
    return out


# ---------------------------------------------------------------------------
# factor_standardization
# ---------------------------------------------------------------------------
def check_standardization(run: RunData) -> list[Condition]:
    """Each style's final exposures over the estimation universe have, on every
    date, an equal-weighted (population) standard deviation of 1 within
    :data:`STANDARDIZATION_SD_TOL` and a cap-weighted mean of 0 within
    :data:`STANDARDIZATION_MEAN_TOL`, weighted by the row's ``market_cap``. Exposure
    rows without a ``market_cap`` column are an error and the mean is not judged.
    A style absent on a date (every value null) is not judged; fu leaves a style
    out rather than fill it (its ADR 0005). On a date whose estimation-universe rows
    carry a cap on some rows and not others, the cap is missing where the contract
    needs it: an error, and the mean is not judged."""
    if run.exposure is None:
        return []
    estu = run.exposure[run.exposure["in_estu"]]
    has_cap = "market_cap" in estu.columns
    out = []
    if not has_cap:
        out.append(
            Condition(
                "factor_standardization",
                "error",
                _key(run, factor="market_cap"),
                {"reason": "no market_cap column (contract version 2 needs one)"},
            )
        )
    else:
        counts = estu.groupby("date")["market_cap"].agg(
            n="size", with_cap=lambda c: int(c.notna().sum())
        )
        partial = counts[(counts["with_cap"] > 0) & (counts["with_cap"] < counts["n"])]
        for d, row in partial.iterrows():
            out.append(
                Condition(
                    "factor_standardization",
                    "error",
                    _key(run, date=d, factor="market_cap"),
                    {
                        "estu_rows": int(row["n"]),
                        "rows_without_market_cap": int(row["n"] - row["with_cap"]),
                    },
                )
            )
        judged_dates = set(counts.index[counts["with_cap"] == counts["n"]])
    for style in run.styles:
        if style not in estu.columns:
            continue
        cols = ["date", style, "market_cap"] if has_cap else ["date", style]
        values = estu[cols].dropna(subset=[style])
        if values.empty:
            continue
        grouped = values.groupby("date")
        stats = pd.DataFrame(
            {
                "n": grouped.size(),
                "sd": grouped[style].apply(
                    lambda s: float(np.std(s.to_numpy(float), ddof=0))
                ),
            }
        )
        if has_cap:
            cap = values["market_cap"].to_numpy(float)
            weighted = (
                pd.DataFrame(
                    {
                        "date": values["date"].to_numpy(),
                        "w": cap,
                        "wx": cap * values[style].to_numpy(float),
                    }
                )
                .groupby("date")[["w", "wx"]]
                .sum()
            )
            mean = weighted["wx"] / weighted["w"].where(weighted["w"] > 0)
            stats["mean"] = mean.where(mean.index.isin(list(judged_dates)))
        enough = stats["n"] >= STANDARDIZATION_MIN_N
        bad_sd = stats[enough & ((stats["sd"] - 1.0).abs() > STANDARDIZATION_SD_TOL)]
        for d, row in bad_sd.iterrows():
            out.append(
                Condition(
                    "factor_standardization",
                    "error",
                    _key(run, date=d, factor=style),
                    {
                        "sd": _finite(row["sd"]),
                        "n": int(row["n"]),
                        "tolerance": STANDARDIZATION_SD_TOL,
                    },
                )
            )
        if has_cap:
            bad_mean = stats[
                enough
                & stats["mean"].notna()
                & (stats["mean"].abs() > STANDARDIZATION_MEAN_TOL)
            ]
            for d, row in bad_mean.iterrows():
                out.append(
                    Condition(
                        "factor_standardization",
                        "error",
                        _key(run, date=d, factor=style, moment="cap_weighted_mean"),
                        {
                            "cap_weighted_mean": _finite(row["mean"]),
                            "n": int(row["n"]),
                            "tolerance": STANDARDIZATION_MEAN_TOL,
                        },
                    )
                )
    return out


# ---------------------------------------------------------------------------
# factor_industry_constraint
# ---------------------------------------------------------------------------
def check_industry_constraint(run: RunData) -> list[Condition]:
    """The cap-weighted industry factor returns of each regression sum to zero.

    The weights are rebuilt from the exposure file: the regression for ``t`` uses
    the cross-section at ``t-1``, its rows are those dated ``t`` with a
    ``regression_weight``, a row's weight is proportional to the square root of its
    cap (so its cap share is weight² over the sum), and its industry is the one on
    the security's row dated ``t-1`` (``prev_industry`` for the run's first
    session). A session whose previous industries are not available is skipped.

    One row has no ``t-1`` row by design: an imputed delisting return that lands
    after its security left the coverage universe joins the regression with the
    security's last cross-section row (fu ADR 0003, finding C1). Its industry is the
    one on that row: the security's last row with an industry before ``t``, in this
    run or, when it departed before the run began, in the stored file before it
    (``prev_last_industry``). The ``t-1`` row is missing, or is the exit row the
    security left with, which has no industry. Only rows whose return is imputed
    are read so; any other regression row without a ``t-1`` industry is an error.
    """
    if run.exposure is None or run.factor_return is None:
        return []
    e = run.exposure
    rows = e[e["regression_weight"].notna()]
    if rows.empty:
        return []
    order = {d: i for i, d in enumerate(run.sessions)}
    industry = e.set_index(["date", "security_id"])["industry_code"]
    returns = run.factor_return.set_index(["date", "factor_code"])["factor_return"]
    out = []
    for d, g in rows.groupby("date"):
        i = order.get(d)
        if i is None:
            continue
        if i == 0:
            if run.prev_industry is None or run.prev_industry.empty:
                continue
            ind = g["security_id"].map(run.prev_industry)
        else:
            prev = run.sessions[i - 1]
            ind = pd.Series(
                [industry.get((prev, s)) for s in g["security_id"]], index=g.index
            )
        if ind.isna().any():
            ind = _departed_industry(run, d, g, ind)
        if ind.isna().any():
            out.append(
                Condition(
                    "factor_industry_constraint",
                    "error",
                    _key(run, date=d),
                    {"regression_rows_without_industry": int(ind.isna().sum())},
                )
            )
            continue
        w2 = g["regression_weight"].to_numpy(float) ** 2
        shares = pd.Series(w2, index=ind.to_numpy()).groupby(level=0).sum() / w2.sum()
        total = 0.0
        absent = []
        for code, share in shares.items():
            f = returns.get((d, code))
            if f is None or not math.isfinite(f):
                absent.append(code)
                continue
            total += share * f
        if absent or abs(total) > INDUSTRY_CONSTRAINT_TOL:
            out.append(
                Condition(
                    "factor_industry_constraint",
                    "error",
                    _key(run, date=d),
                    {
                        "weighted_sum": total,
                        "tolerance": INDUSTRY_CONSTRAINT_TOL,
                        "industries_without_return": sorted(absent),
                    },
                )
            )
    return out


def _departed_industry(
    run: RunData, d: date, g: pd.DataFrame, ind: pd.Series
) -> pd.Series:
    """``ind`` with the industry of each carried delisting return filled in: a row
    of ``g`` (the regression rows dated ``d``) whose return is imputed and which has
    no industry at ``t-1`` (no row that day, or only the exit row it left the
    coverage universe with, which carries none) takes its security's last industry
    before ``d``, from this run's rows, then from ``prev_last_industry``."""
    e = run.exposure
    if "return_imputed" not in g.columns:
        return ind
    carried = ind.isna() & g["return_imputed"].fillna(False).astype(bool)
    if not carried.any():
        return ind
    ind = ind.copy()
    known = e[e["industry_code"].notna() & (e["date"] < d)]
    for idx in g.index[carried]:
        s = g.at[idx, "security_id"]
        mine = known[known["security_id"] == s]
        if not mine.empty:
            ind.at[idx] = mine.loc[mine["date"].idxmax(), "industry_code"]
        elif run.prev_last_industry is not None and s in run.prev_last_industry.index:
            ind.at[idx] = run.prev_last_industry.at[s]
    return ind


# ---------------------------------------------------------------------------
# factor_index_consistency
# ---------------------------------------------------------------------------
def check_index_consistency(run: RunData) -> list[Condition]:
    """Each index level is level(t-1) x (1 + factor return(t)), and its
    ``index_return`` is that factor return; on its base date its level is the base
    level. A session with no factor return leaves the level unchanged. The level
    before the run's first session is the stored one (``prev_levels``)."""
    if run.index_level is None or run.index_level.empty:
        return []
    returns = {}
    if run.factor_return is not None:
        returns = {
            (r.factor_code, r.date): r.factor_return
            for r in run.factor_return.itertuples()
        }
    out = []
    for (code, method), g in run.index_level.groupby(["factor_code", "method"]):
        base = run.index_defs.get((code, method))
        prev = run.prev_levels.get((code, method))
        for r in g.sort_values("date").itertuples():
            f = returns.get((code, r.date))
            problem = None
            if base is not None and r.date == base[0]:
                if not math.isclose(r.level, base[1], rel_tol=INDEX_LEVEL_REL_TOL):
                    problem = {"level": r.level, "base_level": base[1]}
            elif prev is not None:
                expected = prev * (1.0 + f) if f is not None else prev
                if not math.isclose(r.level, expected, rel_tol=INDEX_LEVEL_REL_TOL):
                    problem = {
                        "level": r.level,
                        "expected": expected,
                        "previous": prev,
                        "factor_return": f,
                    }
                elif f is not None and (
                    r.index_return is None
                    or not math.isfinite(r.index_return)
                    or abs(r.index_return - f) > INDEX_RETURN_TOL
                ):
                    problem = {
                        "index_return": _finite(r.index_return),
                        "factor_return": f,
                    }
            elif base is None or r.date != base[0]:
                problem = {"level": r.level, "reason": "no previous level"}
            if problem:
                out.append(
                    Condition(
                        "factor_index_consistency",
                        "error",
                        _key(run, date=r.date, factor=code, method=method),
                        problem,
                    )
                )
            prev = r.level
    return out


# ---------------------------------------------------------------------------
# factor_return_outlier
# ---------------------------------------------------------------------------
def check_return_outlier(run: RunData) -> list[Condition]:
    """A factor return beyond :data:`RETURN_OUTLIER_SIGMAS` standard deviations of
    the same factor's previous :data:`RETURN_OUTLIER_WINDOW` returns (stored ones
    first), judged once there are :data:`RETURN_OUTLIER_MIN_HISTORY`."""
    if run.factor_return is None or run.factor_return.empty:
        return []
    frames = [run.factor_return[["factor_code", "date", "factor_return"]]]
    if run.return_history is not None and len(run.return_history):
        frames.insert(0, run.return_history[["factor_code", "date", "factor_return"]])
    allr = pd.concat(frames).drop_duplicates(["factor_code", "date"], keep="last")
    own = set(zip(run.factor_return["factor_code"], run.factor_return["date"]))
    out = []
    for code, g in allr.groupby("factor_code"):
        g = g.sort_values("date")
        values = g["factor_return"].to_numpy(float)
        for i, d in enumerate(g["date"]):
            if (code, d) not in own or i < RETURN_OUTLIER_MIN_HISTORY:
                continue
            window = values[max(0, i - RETURN_OUTLIER_WINDOW) : i]
            sd = float(np.std(window, ddof=1))
            if sd > 0 and abs(values[i]) > RETURN_OUTLIER_SIGMAS * sd:
                out.append(
                    Condition(
                        "factor_return_outlier",
                        "warn",
                        _key(run, date=d, factor=code),
                        {
                            "factor_return": float(values[i]),
                            "trailing_sd": sd,
                            "sigmas": round(abs(values[i]) / sd, 3),
                        },
                    )
                )
    return out


# ---------------------------------------------------------------------------
# factor_imputation_rate
# ---------------------------------------------------------------------------
def check_imputation_rate(run: RunData) -> list[Condition]:
    """The share of the estimation universe whose exposure to a style was imputed
    is at most :data:`IMPUTATION_RATE_MAX` on each date. The exposure file's
    ``imputed`` mask holds one bit per style in the model's position order."""
    if run.exposure is None or "imputed" not in run.exposure.columns:
        return []
    estu = run.exposure[run.exposure["in_estu"]]
    if estu.empty:
        return []
    mask = estu["imputed"].to_numpy(np.int64)
    dates = estu["date"].to_numpy()
    out = []
    for bit, style in enumerate(run.styles):
        share = pd.Series((mask >> bit) & 1).groupby(dates).mean()
        for d, value in share[share > IMPUTATION_RATE_MAX].items():
            out.append(
                Condition(
                    "factor_imputation_rate",
                    "warn",
                    _key(run, date=d, factor=style),
                    {"share": round(float(value), 6), "threshold": IMPUTATION_RATE_MAX},
                )
            )
    return out


#: The run-level checks in the order they run, by name.
RUN_CHECKS: dict[str, Callable[[RunData], list[Condition]]] = {
    "factor_coverage": check_coverage,
    "factor_estu_size": check_estu_size,
    "factor_standardization": check_standardization,
    "factor_industry_constraint": check_industry_constraint,
    "factor_index_consistency": check_index_consistency,
    "factor_return_outlier": check_return_outlier,
    "factor_imputation_rate": check_imputation_rate,
}

#: All nine checks of ADR 0029 §5: the run-level ones and the two about the store.
ALL_CHECKS = (*RUN_CHECKS, "factor_store_register", "factor_run_gap")


def run_checks(run: RunData) -> list[Condition]:
    """Every run-level check over ``run``, errors first."""
    found: list[Condition] = []
    for check in RUN_CHECKS.values():
        found.extend(check(run))
    return sorted(found, key=lambda c: (c.severity != "error", c.check))
