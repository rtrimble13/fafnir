"""The structural checks on one run's staged outputs (VM-A7; ADR 0042 §2).

The loader runs them on the files it has verified and staged, before anything is
promoted. Each check states one property and a tolerance, so it can be ported; an
``error`` refuses the load (exit 4), and nothing else blocks a promotion. Each
check is a pure function of Arrow tables or pandas frames and returns
:class:`Condition` s, one per check, file, series and rule that failed, with how
many rows broke it and the first of them, never one per row.

- ``forecast_manifest_rows``: the manifest's counts equal the rows. Every origin
  has rows; the securities per origin, the rows flagged ``input_dq``, the fits, the
  non-converged fits and the fallbacks by reason are what the files hold.
- ``forecast_finite``: every float value is finite (null is allowed: a refused
  value is null by contract); every key column is non-null.
- ``forecast_variance_positive``: every stored variance > 0.
- ``forecast_params``: φ = α + β + γκ < 1 where the fit is used, 0 ≤ κ ≤ 1, ν > 2,
  ``converged`` false only with a ``fallback_reason``, ``training_start ≤
  training_end ≤ refit_date``; and for every state row, its refit ≤ the origin and
  that refit's ``training_end ≤`` the origin (ADR 0040 §1).
- ``forecast_term_structure``: stored horizon variances non-decreasing in h; for
  CMAs, the outcome quantiles increasing around ``exp_return_geo``, equity's
  assumption band holding it, and ``exp_return_arith ≥ exp_return_geo``; for the
  reverse-optimization cross-check, a class in the matrix exactly when it has a
  weight and an implied return, weights in [0, 1] and δ > 0.
- ``forecast_covariance_psd``: every asset-class covariance whole (its cells the
  packed upper triangle of its classes, their figures one per matrix) and positive
  semi-definite, recomputed here: smallest eigenvalue ≥ −1e-12 × trace.
- ``forecast_ewma_floor``: within the run, each EWMA variance ≥ λ × the previous
  session's.

:data:`NOT_CHECKED` says what is left unverified, and every load reports it.

Copied in spirit from :mod:`fafnir.factor.checks`, not imported (ADR 0039 §6).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Optional

import numpy as np

CHECKS = (
    "forecast_manifest_rows",
    "forecast_finite",
    "forecast_variance_positive",
    "forecast_params",
    "forecast_term_structure",
    "forecast_covariance_psd",
    "forecast_ewma_floor",
    "forecast_targets",
    "forecast_accuracy",
)

#: A stored variance column of a security_state file: ``<series>__var_h<N>``.
STATE_VARIANCE = re.compile(r"^(?P<series>[a-z][a-z0-9_]*)__var_h(?P<h>[0-9]+)$")
#: Relative tolerance of the EWMA floor: σ²_{t+1} ≥ λ σ²_t (1 − tol).
EWMA_REL_TOL = 1e-9
#: Relative tolerance of a non-decreasing term structure: v(h') ≥ v(h) (1 − tol)
#: for h < h'. Stored horizons are float32, whose rounding is ~6e-8.
TERM_REL_TOL = 1e-6
#: Absolute tolerance of the CMA band and mean orderings.
CMA_ABS_TOL = 1e-12
#: A covariance is PSD when its smallest eigenvalue ≥ −PSD_REL_TOL × its trace.
PSD_REL_TOL = 1e-12
#: How many examples a condition carries.
EXAMPLES = 3

#: What the checks leave unverified, reported with every load.
NOT_CHECKED = {
    "forecast_term_structure": (
        "a stored horizon's consistency with the derived horizons it borders: the "
        "derivation is duk forecast's (VM-A9); until then only monotonicity in h "
        "is checked"
    ),
    "forecast_manifest_rows": (
        "counts.refused and counts.pending: a refused value is not a row, so the "
        "files cannot show it; they are stored with the run as norn states them"
    ),
    "forecast_manifest_rows (small tables)": (
        "a run with no security-level file (a CMA model's) has its counts.universe, "
        "the classes present per origin, stored as norn states it: a present class "
        "may be refused every figure, so the files cannot show it"
    ),
}

#: What a score run's checks leave unverified, beside NOT_CHECKED.
NOT_CHECKED_SCORE = {
    "forecast_manifest_rows (score)": (
        "a model's score run holds no security-level file, so its counts.universe "
        "is stored as norn states it; its targets run's universe is checked"
    ),
    "forecast_accuracy": (
        "an accuracy value against the targets and forecasts it summarizes: "
        "recomputing it is norn's (norn run reproduce)"
    ),
}

#: The accuracy rows' provenance: live and backfilled are never pooled (ADR 0040
#: §6); ``any`` is a read's, stated as such.
ACCURACY_PROVENANCE = ("live", "backfilled", "any")


@dataclass(frozen=True)
class Condition:
    """One failed property: the check, its severity, where, and what was seen."""

    check: str
    severity: str
    key: dict
    detail: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "check": self.check,
            "severity": self.severity,
            "key": self.key,
            "detail": self.detail,
        }


def _error(check: str, key: dict, **detail: Any) -> Condition:
    return Condition(check, "error", key, detail)


def _plain(value: Any) -> Any:
    """A JSON-safe scalar for a condition's detail."""
    if value is None:
        return None
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        f = float(value)
        return f if np.isfinite(f) else str(f)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()[:10]
    return value


def _examples(frame, columns: Iterable[str]) -> list[dict]:
    cols = [c for c in columns if c in frame.columns]
    return [
        {c: _plain(v) for c, v in zip(cols, row)}
        for row in frame[cols].head(EXAMPLES).itertuples(index=False)
    ]


def _date_column(frame) -> str:
    return "origin_date" if "origin_date" in frame.columns else "refit_date"


# ---------------------------------------------------------------------------
# forecast_finite
# ---------------------------------------------------------------------------
def check_finite(table, *, path: str, key_columns: Iterable[str]) -> list[Condition]:
    """Every key column non-null; every float value finite where it is not null.

    ``table`` is a :class:`pyarrow.Table`: a null and a NaN are told apart there,
    and only a NaN or an infinity is refused.
    """
    import pyarrow.compute as pc
    import pyarrow.types as pt

    out = []
    for name in key_columns:
        if name in table.column_names and table.column(name).null_count:
            out.append(
                _error(
                    "forecast_finite",
                    {"path": path, "column": name},
                    rule="key column is null",
                    rows=table.column(name).null_count,
                )
            )
    for f in table.schema:
        if not pt.is_floating(f.type):
            continue
        col = table.column(f.name)
        bad = pc.or_(pc.is_nan(col), pc.is_inf(col))
        n = pc.sum(pc.fill_null(bad, False)).as_py() or 0
        if n:
            values = pc.filter(col, pc.fill_null(bad, False)).to_pylist()[:EXAMPLES]
            out.append(
                _error(
                    "forecast_finite",
                    {"path": path, "column": f.name},
                    rule="value is not finite",
                    rows=n,
                    examples=[str(v) for v in values],
                )
            )
    return out


# ---------------------------------------------------------------------------
# forecast_variance_positive
# ---------------------------------------------------------------------------
def variance_columns(names: Iterable[str]) -> list[str]:
    """The stored variance columns of a file: ``<series>__var_h<N>`` and
    ``variance``."""
    return [n for n in names if n == "variance" or STATE_VARIANCE.match(n)]


def check_variance_positive(frame, *, path: str) -> list[Condition]:
    """Every stored variance > 0 (a null is a refusal and is not judged)."""
    out = []
    for name in variance_columns(frame.columns):
        values = frame[name]
        bad = frame[values.notna() & (values <= 0)]
        if len(bad):
            key = {"path": path, "column": name}
            if name == "variance" and "series_code" in frame.columns:
                for code, part in bad.groupby("series_code", sort=True):
                    out.append(
                        _error(
                            "forecast_variance_positive",
                            {**key, "series": code},
                            rows=len(part),
                            min=_plain(part[name].min()),
                            examples=_examples(
                                part,
                                (
                                    "security_id",
                                    "entity_code",
                                    "origin_date",
                                    "horizon_sessions",
                                    name,
                                ),
                            ),
                        )
                    )
                continue
            out.append(
                _error(
                    "forecast_variance_positive",
                    key,
                    rows=len(bad),
                    min=_plain(values[bad.index].min()),
                    examples=_examples(bad, ("security_id", _date_column(frame), name)),
                )
            )
    return out


# ---------------------------------------------------------------------------
# forecast_params
# ---------------------------------------------------------------------------
def check_params(frame, *, path: str) -> list[Condition]:
    """The parameter rules of one ``security_param`` file (pandas; null is NaN).

    φ = α + β + γκ (γ absent: 0) must be < 1 where the fit is used, that is where
    there is no ``fallback_reason``: a fallback serves another method's value, and
    norn records the rejected fit that caused it.
    """
    out = []

    def rule(name: str, bad, show: tuple[str, ...]) -> None:
        part = frame[bad.fillna(False).astype(bool)]
        if not len(part):
            return
        for code, rows in part.groupby("series_code", sort=True):
            out.append(
                _error(
                    "forecast_params",
                    {"path": path, "series": code, "rule": name},
                    rows=len(rows),
                    examples=_examples(rows, ("security_id", "refit_date", *show)),
                )
            )

    cols = frame.columns
    rule(
        "training_end after the refit",
        frame["training_end"] > frame["refit_date"],
        ("training_end",),
    )
    if "training_start" in cols:
        rule(
            "training_start after training_end",
            frame["training_start"] > frame["training_end"],
            ("training_start", "training_end"),
        )
    if "converged" in cols:
        reason = (
            frame["fallback_reason"]
            if "fallback_reason" in cols
            else frame["converged"].map(lambda _: None)
        )
        rule(
            "not converged without a fallback_reason",
            (frame["converged"] == False) & reason.isna(),  # noqa: E712
            ("converged",),
        )
    if "nu" in cols:
        rule("nu <= 2", frame["nu"].notna() & (frame["nu"] <= 2), ("nu",))
    if "kappa" in cols:
        k = frame["kappa"]
        rule("kappa outside [0, 1]", k.notna() & ((k < 0) | (k > 1)), ("kappa",))
    if "alpha" in cols and "beta" in cols:
        gamma = frame["gamma"].fillna(0.0) if "gamma" in cols else 0.0
        kappa = frame["kappa"].fillna(0.5) if "kappa" in cols else 0.5
        phi = frame["alpha"] + frame["beta"] + gamma * kappa
        used = frame["fallback_reason"].isna() if "fallback_reason" in cols else True
        bad = frame["alpha"].notna() & frame["beta"].notna() & used & (phi >= 1.0)
        rule("phi = alpha + beta + gamma*kappa >= 1", bad, ("alpha", "beta", "gamma"))
    return out


def refit_index(frame):
    """``security_param`` rows reduced to the latest ``training_end`` per security,
    series and refit: what a state row's refit is checked against."""
    keyed = frame[["security_id", "series_code", "refit_date", "training_end"]]
    return keyed.groupby(["security_id", "series_code", "refit_date"])[
        "training_end"
    ].max()


def check_training_end(
    frame, *, path: str, series: Iterable[str], refits
) -> tuple[list[Condition], int]:
    """ADR 0040 §1 on a ``security_state`` file: each series' refit in force is
    on or before the origin, and that refit's ``training_end`` is too.

    ``refits`` is :func:`refit_index` over the run's parameter files. A refit the
    run does not hold (one made before the run's first origin) cannot be judged
    here; the count of such rows is returned beside the conditions.
    """
    import pandas as pd

    out: list[Condition] = []
    unknown = 0
    for code in series:
        col = f"{code}__refit"
        if col not in frame.columns:
            continue
        rows = frame.loc[frame[col].notna(), ["security_id", "origin_date", col]]
        late = rows[rows[col] > rows["origin_date"]]
        if len(late):
            out.append(
                _error(
                    "forecast_params",
                    {"path": path, "series": code, "rule": "refit after the origin"},
                    rows=len(late),
                    examples=_examples(late, ("security_id", "origin_date", col)),
                )
            )
        if refits is None or not len(rows):
            unknown += len(rows)
            continue
        keys = pd.MultiIndex.from_arrays(
            [rows["security_id"], pd.Series(code, index=rows.index), rows[col]]
        )
        ends = refits.reindex(keys).to_numpy()
        found = pd.notna(ends)
        unknown += int((~found).sum())
        te = pd.Series(ends, index=rows.index)
        bad = rows[found & (te > rows["origin_date"]).to_numpy()]
        if len(bad):
            shown = bad.assign(training_end=te[bad.index])
            out.append(
                _error(
                    "forecast_params",
                    {
                        "path": path,
                        "series": code,
                        "rule": "training_end after the origin",
                    },
                    rows=len(bad),
                    examples=_examples(
                        shown, ("security_id", "origin_date", col, "training_end")
                    ),
                )
            )
    return out, unknown


# ---------------------------------------------------------------------------
# forecast_term_structure
# ---------------------------------------------------------------------------
def check_term_structure_state(frame, *, path: str) -> list[Condition]:
    """A ``security_state`` file's stored horizons (``__var_h<N>``) are
    non-decreasing in N, series by series."""
    by_series: dict[str, list[tuple[int, str]]] = {}
    for name in frame.columns:
        m = STATE_VARIANCE.match(name)
        if m:
            by_series.setdefault(m.group("series"), []).append(
                (int(m.group("h")), name)
            )
    out = []
    for code, cols in sorted(by_series.items()):
        cols.sort()
        for (h1, c1), (h2, c2) in zip(cols, cols[1:]):
            a, b = frame[c1], frame[c2]
            bad = frame[a.notna() & b.notna() & (b < a * (1 - TERM_REL_TOL))]
            if len(bad):
                out.append(
                    _error(
                        "forecast_term_structure",
                        {"path": path, "series": code, "horizons": [h1, h2]},
                        rows=len(bad),
                        examples=_examples(bad, ("security_id", "origin_date", c1, c2)),
                    )
                )
    return out


def check_term_structure_monthend(
    frame, *, path: str, entity: tuple[str, ...] = ("security_id",)
) -> list[Condition]:
    """A ``security_monthend`` file's variances (or ``aggregate_forecast``'s, its
    ``entity`` the level and code) are non-decreasing in ``horizon_sessions`` for
    each entity, origin and series."""
    keys = [*entity, "origin_date", "series_code"]
    data = frame.loc[frame["variance"].notna(), [*keys, "horizon_sessions", "variance"]]
    data = data.sort_values([*keys, "horizon_sessions"])
    prev = data.groupby(keys, sort=False)["variance"].shift()
    bad = data[prev.notna() & (data["variance"] < prev * (1 - TERM_REL_TOL))]
    out = []
    for code, rows in bad.groupby("series_code", sort=True):
        out.append(
            _error(
                "forecast_term_structure",
                {"path": path, "series": code, "rule": "variance falls with h"},
                rows=len(rows),
                examples=_examples(
                    rows, (*entity, "origin_date", "horizon_sessions", "variance")
                ),
            )
        )
    return out


def check_cma(frame, *, path: str = "cma") -> list[Condition]:
    """CMAs (the ``cma`` table's long form: one row per series, entity, origin,
    horizon and statistic; migration 0068, norn methodology §8.6). The outcome
    quantiles increase and the median, ``exp_return_geo``, lies between the central
    two; equity's assumption band holds ``exp_return_geo``; and
    ``exp_return_arith ≥ exp_return_geo``."""
    keys = [
        c
        for c in (
            "series_code",
            "entity_code",
            "asset_class_code",
            "origin_date",
            "horizon_sessions",
        )
        if c in frame.columns
    ]
    wide = frame.pivot_table(index=keys, columns="statistic", values="value")
    out = []

    def rule(name: str, bad) -> None:
        rows = wide[bad.fillna(False)]
        if len(rows):
            shown = rows.reset_index()
            out.append(
                _error(
                    "forecast_term_structure",
                    {"path": path, "rule": name},
                    rows=len(rows),
                    examples=_examples(shown, list(shown.columns)),
                )
            )

    have = set(wide.columns)
    # (lower, upper): lower ≤ upper on every row that has both.
    for lower, upper in (
        ("outcome_p05", "outcome_p25"),
        ("outcome_p25", "exp_return_geo"),
        ("exp_return_geo", "outcome_p75"),
        ("outcome_p75", "outcome_p95"),
        ("assumption_low", "exp_return_geo"),
        ("exp_return_geo", "assumption_high"),
        ("exp_return_geo", "exp_return_arith"),
    ):
        if {lower, upper} <= have:
            rule(f"{lower} > {upper}", wide[lower] > wide[upper] + CMA_ABS_TOL)
    return out


def check_cma_implied(frame, *, path: str = "cma_implied.parquet") -> list[Condition]:
    """The reverse-optimization cross-check (norn methodology §8.8; migration
    0068): a class is in the matrix exactly when it has a weight and an implied
    return; the stated and given weights lie in [0, 1]; δ > 0. A row that broke one
    would be refused by the table, after the checks said the run was sound."""
    out = []
    held = frame["in_matrix"].fillna(False).astype(bool)
    rules = (
        (
            "in_matrix exactly when weight and implied_excess are set",
            (held != frame["weight"].notna())
            | (held != frame["implied_excess"].notna()),
        ),
        (
            "reference_weight in [0, 1]",
            (frame["reference_weight"] < 0) | (frame["reference_weight"] > 1),
        ),
        ("weight in [0, 1]", (frame["weight"] < 0) | (frame["weight"] > 1)),
        ("delta > 0", ~(frame["delta"] > 0)),
    )
    for rule, bad in rules:
        rows = frame[bad.fillna(False).astype(bool)]
        if len(rows):
            out.append(
                _error(
                    "forecast_term_structure",
                    {"path": path, "rule": rule},
                    rows=len(rows),
                    examples=_examples(
                        rows,
                        (
                            "series_code",
                            "asset_class_code",
                            "origin_date",
                            "reference_weight",
                            "in_matrix",
                            "weight",
                            "implied_excess",
                            "delta",
                        ),
                    ),
                )
            )
    return out


# ---------------------------------------------------------------------------
# forecast_covariance_psd
# ---------------------------------------------------------------------------
def unpack_upper(packed: Iterable[float], n: int) -> np.ndarray:
    """The symmetric n × n matrix of its upper triangle packed by rows."""
    values = np.asarray(list(packed), dtype="float64")
    if len(values) != n * (n + 1) // 2:
        raise ValueError(f"{len(values)} values for an upper triangle of {n}")
    out = np.zeros((n, n))
    out[np.triu_indices(n)] = values
    return out + np.triu(out, 1).T


#: A matrix's figures, which each of its cells repeats (norn's datasets.py).
MATRIX_FIGURES = ("n_classes", "n_months", "shrinkage", "psd_min_eig")


def gather_covariance(
    frame, methods: dict, *, path: str = "asset_class_covariance.parquet"
) -> tuple[Any, list[Condition]]:
    """norn's flat covariance rows (one per cell, ``position`` its index in the
    upper triangle packed by rows) gathered into one row per series and origin:
    ``method`` (the series' registered method, ``lw`` or ``ewma``),
    ``n_classes``, ``classes`` (the class codes in the order of the diagonal),
    ``packed_upper``, ``n_months``, ``shrinkage`` and ``psd_min_eig``.

    A matrix whose cells are not exactly its triangle (a position missing or
    twice, a cell whose classes are not its row's and column's), whose figures
    differ between its cells, whose method is neither, or whose shrinkage is set
    other than for Ledoit-Wolf is refused, never repaired: it would load as a
    different matrix."""
    import pandas as pd

    out: list[Condition] = []
    gathered = []
    for (code, origin), cells in frame.groupby(
        ["series_code", "origin_date"], sort=True
    ):
        key = {"path": path, "series_code": code, "origin_date": _plain(origin)}

        def bad(rule: str, **detail: Any) -> None:
            out.append(_error("forecast_covariance_psd", key, rule=rule, **detail))

        cells = cells.sort_values("position")
        figures = {}
        for name in MATRIX_FIGURES:
            values = cells[name]
            if values.isna().any() and not values.isna().all():
                bad(f"{name} differs between the matrix's cells")
                break
            distinct = values.dropna().unique()
            if len(distinct) > 1:
                bad(f"{name} differs between the matrix's cells")
                break
            figures[name] = None if values.isna().all() else _plain(distinct[0])
        else:
            n = int(figures["n_classes"])
            size = n * (n + 1) // 2
            positions = cells["position"].astype(int).tolist()
            if positions != list(range(size)):
                bad(
                    "the cells are not the upper triangle packed by rows",
                    n_classes=n,
                    cells=len(positions),
                )
                continue
            rows, cols = np.triu_indices(n)
            diagonal = cells.iloc[[k for k in range(size) if rows[k] == cols[k]]]
            classes = diagonal["row_class_code"].tolist()
            if len(set(classes)) != n:
                bad("a class is on the diagonal twice")
                continue
            want_row = [classes[i] for i in rows]
            want_col = [classes[j] for j in cols]
            if (
                cells["row_class_code"].tolist() != want_row
                or cells["col_class_code"].tolist() != want_col
            ):
                bad("a cell's classes are not its row's and column's")
                continue
            method = methods.get(code)
            if method not in ("lw", "ewma"):
                bad(f"series method {method!r} is neither lw nor ewma")
                continue
            if (method == "lw") != (figures["shrinkage"] is not None):
                bad("shrinkage is stated exactly for Ledoit-Wolf")
                continue
            gathered.append(
                {
                    "series_code": code,
                    "method": method,
                    "origin_date": pd.Timestamp(origin).date(),
                    "n_classes": n,
                    "classes": classes,
                    "packed_upper": cells["value"].astype("float64").tolist(),
                    "n_months": int(figures["n_months"]),
                    "shrinkage": figures["shrinkage"],
                    "psd_min_eig": figures["psd_min_eig"],
                }
            )
    columns = [
        "series_code",
        "method",
        "origin_date",
        "n_classes",
        "classes",
        "packed_upper",
        "n_months",
        "shrinkage",
        "psd_min_eig",
    ]
    return pd.DataFrame(gathered, columns=columns), out


def check_covariance_psd(
    frame, *, path: str = "asset_class_covariance"
) -> list[Condition]:
    """Every covariance PSD by its own eigenvalues (``n_classes``, ``packed_upper``
    per row), never by the ``psd_min_eig`` it claims: smallest eigenvalue ≥
    −1e-12 × trace. Refused, never repaired."""
    keys = [c for c in ("series_code", "method", "origin_date") if c in frame.columns]
    out = []
    for row in frame.itertuples(index=False):
        key = {"path": path, **{k: _plain(getattr(row, k)) for k in keys}}
        try:
            m = unpack_upper(row.packed_upper, int(row.n_classes))
        except ValueError as exc:
            out.append(_error("forecast_covariance_psd", key, rule=str(exc)))
            continue
        if not np.isfinite(m).all():
            out.append(_error("forecast_covariance_psd", key, rule="not finite"))
            continue
        low = float(np.linalg.eigvalsh(m).min())
        if low < -PSD_REL_TOL * float(np.trace(m)):
            out.append(
                _error(
                    "forecast_covariance_psd",
                    key,
                    rule="not positive semi-definite",
                    min_eigenvalue=low,
                    trace=float(np.trace(m)),
                )
            )
    return out


# ---------------------------------------------------------------------------
# forecast_ewma_floor
# ---------------------------------------------------------------------------
def check_ewma_floor(
    frame,
    *,
    path: str,
    series: Iterable[str],
    lam: float,
    origins: list[date],
    carry: Optional[dict] = None,
) -> tuple[list[Condition], dict]:
    """σ²_{t+1} ≥ λ σ²_t for consecutive origins of the run, security by security
    (σ_{t+1}/σ_t ≥ √λ): the EWMA recursion σ²_{t+1} = λσ²_t + (1 − λ)x_t² cannot
    fall faster. Only consecutive origins of the run are compared.

    ``carry`` holds each series' last value per security from the run's previous
    file (the year before), so a year boundary is judged too; the new carry is
    returned with the conditions.
    """
    import pandas as pd

    position = {pd.Timestamp(d): i for i, d in enumerate(origins)}
    carry = dict(carry or {})
    out = []
    for code in series:
        col = f"{code}__var_h1"
        if col not in frame.columns:
            continue
        rows = frame.loc[frame[col].notna(), ["security_id", "origin_date", col]]
        rows = rows.assign(pos=rows["origin_date"].map(position))
        before = carry.get(code)
        if before is not None and len(before):
            rows = pd.concat([before, rows], ignore_index=True)
        rows = rows.sort_values(["security_id", "pos"])
        g = rows.groupby("security_id", sort=False)
        prev = g[col].shift()
        prev_pos = g["pos"].shift()
        pair = prev.notna() & (rows["pos"] - prev_pos == 1)
        bad = rows[pair & (rows[col] < lam * prev * (1 - EWMA_REL_TOL))]
        if len(bad):
            shown = bad.assign(
                previous=prev[bad.index], ratio=bad[col] / prev[bad.index]
            )
            out.append(
                _error(
                    "forecast_ewma_floor",
                    {"path": path, "series": code},
                    rows=len(bad),
                    ewma_lambda=lam,
                    min_ratio=_plain((rows[col] / prev)[pair].min()),
                    examples=_examples(
                        shown, ("security_id", "origin_date", col, "previous", "ratio")
                    ),
                )
            )
        carry[code] = rows.groupby("security_id", sort=False).tail(1)
    return out, carry


def ewma_lambda(config: Any) -> Optional[float]:
    """The model configuration's ``ewma_lambda``, wherever it is nested; None when
    it names none, or more than one value."""
    found: set[float] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "ewma_lambda" and isinstance(v, (int, float)):
                    found.add(float(v))
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(config)
    return found.pop() if len(found) == 1 else None


# ---------------------------------------------------------------------------
# forecast_manifest_rows
# ---------------------------------------------------------------------------
@dataclass
class Tally:
    """What the files hold, counted as :func:`check_manifest_rows` compares it
    with the manifest's ``counts``: rows per origin of the primary dataset
    (``security_state`` for a model, ``security_realized`` for the realized set),
    rows flagged ``input_dq``, fits (``security_param`` rows), non-converged fits,
    and the fallbacks by reason in ``security_state``."""

    per_origin: dict = field(default_factory=dict)
    input_dq_rows: int = 0
    fits: int = 0
    nonconverged: int = 0
    fallback: dict = field(default_factory=dict)
    refits_outside_run: int = 0
    pending: dict = field(default_factory=dict)

    def add(
        self,
        dataset: str,
        frame,
        *,
        primary: Optional[str],
        series: Iterable[str] = (),
    ):
        import pandas as pd

        if dataset == primary:
            # A target file has a row per horizon: its universe is the securities.
            by = frame.groupby("origin_date")
            sizes = (
                by["security_id"].nunique()
                if dataset == "security_target"
                else by.size()
            )
            for d, n in sizes.items():
                day = pd.Timestamp(d).date()
                self.per_origin[day] = self.per_origin.get(day, 0) + int(n)
        if dataset in ("security_target", "aggregate_target"):
            on = frame["pending"].fillna(False).astype(bool)
            for reason, n in frame.loc[on, "pending_reason"].value_counts().items():
                self.pending[reason] = self.pending.get(reason, 0) + int(n)
        if "input_dq" in frame.columns:
            self.input_dq_rows += int(
                frame["input_dq"].fillna(False).astype(bool).sum()
            )
        if dataset == "security_param":
            self.fits += len(frame)
            if "converged" in frame.columns:
                converged = frame["converged"]
                self.nonconverged += int(
                    (converged.notna() & ~converged.fillna(True).astype(bool)).sum()
                )
        if dataset == "security_state":
            for code in series:
                col = f"{code}__fallback_reason"
                if col in frame.columns:
                    for reason, n in frame[col].value_counts().items():
                        self.fallback[reason] = self.fallback.get(reason, 0) + int(n)

    def as_counts(self) -> dict:
        sizes = list(self.per_origin.values())
        return {
            "universe": {"min": min(sizes), "max": max(sizes)} if sizes else None,
            "input_dq_rows": self.input_dq_rows,
            "fits": self.fits,
            "nonconverged": self.nonconverged,
            "fallback": dict(sorted(self.fallback.items())),
            "origins_with_rows": len(sizes),
            "refits_outside_run": self.refits_outside_run,
            "pending": dict(sorted(self.pending.items())),
        }


def check_manifest_rows(
    manifest: dict, tally: Tally, *, primary: Optional[str]
) -> list[Condition]:
    """The manifest's counts against the files: every origin has rows in the
    primary dataset; the universe's min and max, ``input_dq_rows``, ``fits``,
    ``nonconverged`` and ``fallback`` by reason are what the files hold. (Each
    file's own row count is held to the manifest when the artifact is opened.)

    A score run's ``pending`` by reason is its targets' pending rows. A model's
    score run (``primary`` None) holds no security-level file: its origins and
    universe are not checked here."""
    out = []
    claimed = manifest["counts"]
    seen = tally.as_counts()
    missing = sorted(
        d
        for d in manifest["origins"]["dates"]
        if primary is not None and date.fromisoformat(d) not in tally.per_origin
    )
    if missing:
        out.append(
            _error(
                "forecast_manifest_rows",
                {"dataset": primary, "rule": "an origin has no rows"},
                origins=len(missing),
                examples=missing[:EXAMPLES],
            )
        )

    def compare(name: str, want: Any, have: Any) -> None:
        if want != have:
            out.append(
                _error(
                    "forecast_manifest_rows",
                    {"count": name},
                    manifest=want,
                    files=have,
                )
            )

    if primary is not None:
        compare("universe", claimed["universe"], seen["universe"])
    if manifest.get("purpose") is not None:
        compare("pending", dict(sorted(claimed["pending"].items())), seen["pending"])
    compare("input_dq_rows", claimed["input_dq_rows"], seen["input_dq_rows"])
    compare("fits", claimed["fits"], seen["fits"])
    compare("nonconverged", claimed["nonconverged"], seen["nonconverged"])
    compare("fallback", dict(sorted(claimed["fallback"].items())), seen["fallback"])
    return out


# ---------------------------------------------------------------------------
# forecast_targets
# ---------------------------------------------------------------------------
def check_targets(frame, *, path: str) -> list[Condition]:
    """A realized target (security or aggregate, ADR 0040 §7 and §8): it matures
    after its origin; it is pending exactly when it has no value, and then it has
    its reason; its variance is not negative; an aggregate's pending members are
    among its members. A pending target read as a zero would be silently wrong."""
    import pandas as pd

    out = []
    pending = frame["pending"].astype(bool)
    rules = {
        "matured_on is after origin_date": frame["matured_on"] > frame["origin_date"],
        "pending exactly when realized_log_return is null": (
            pending == frame["realized_log_return"].isna()
        ),
        "pending exactly when realized_variance is null": (
            pending == frame["realized_variance"].isna()
        ),
        "pending exactly when pending_reason is set": (
            pending == frame["pending_reason"].notna()
        ),
        "realized_variance is not negative": ~(frame["realized_variance"] < 0),
    }
    if "n_members" in frame.columns:
        members = frame["n_members"]
        held = frame["n_members_pending"]
        rules["n_members_pending is within n_members"] = ~(
            (held < 0) | (members < 0) | (held > members)
        )
        rules["an aggregate with a pending member is pending"] = ~(
            (held.fillna(0) > 0) & ~pending
        )
        rules["member counts are an aggregate's"] = (frame["level"] == "aggregate") | (
            members.isna() & held.isna()
        )
    key = [c for c in ("level", "entity_code", "security_id") if c in frame.columns] + [
        "origin_date",
        "horizon_sessions",
    ]
    for rule, ok in rules.items():
        bad = frame[~pd.Series(ok, index=frame.index).fillna(False).astype(bool)]
        if len(bad):
            out.append(
                _error(
                    "forecast_targets",
                    {"path": path, "rule": rule},
                    rows=len(bad),
                    examples=_examples(bad, key),
                )
            )
    return out


def check_pending_register(targets, pending, *, path: str) -> list[Condition]:
    """The run's pending register is its pending security targets, key for key:
    a pending target the register misses would never be rescored, and a register
    row with no pending target would wait forever. ``targets`` and ``pending`` are
    frames of (security_id, origin_date, horizon_sessions)."""
    key = ["security_id", "origin_date", "horizon_sessions"]
    want = set(map(tuple, targets[key].itertuples(index=False, name=None)))
    have = set(map(tuple, pending[key].itertuples(index=False, name=None)))
    out = []
    for rule, rows in (
        ("a pending security target is not in pending_target", sorted(want - have)),
        ("a pending_target row is not a pending security target", sorted(have - want)),
    ):
        if rows:
            out.append(
                _error(
                    "forecast_targets",
                    {"path": path, "rule": rule},
                    rows=len(rows),
                    examples=[
                        {k: _plain(v) for k, v in zip(key, r)} for r in rows[:EXAMPLES]
                    ],
                )
            )
    return out


# ---------------------------------------------------------------------------
# forecast_accuracy
# ---------------------------------------------------------------------------
def check_accuracy(frame, *, path: str) -> list[Condition]:
    """An accuracy row as ``forecast.accuracy`` holds it (norn ADR 0007): its month
    is a month's first day, its provenance live, backfilled or any, its horizon
    positive, its counts not negative and its flagged rows among its rows. (A null
    value is a statistic norn could not compute, stated with its counts.)"""
    import pandas as pd

    month = pd.to_datetime(frame["origin_month"])
    rules = {
        "origin_month is the first of a month": month.dt.day == 1,
        "provenance is live, backfilled or any": frame["provenance"].isin(
            ACCURACY_PROVENANCE
        ),
        "counts are not negative": (
            (frame["n"] >= 0) & (frame["n_pending"] >= 0) & (frame["n_refused"] >= 0)
        ),
        "n_flagged_input is within n": (frame["n_flagged_input"] >= 0)
        & (frame["n_flagged_input"] <= frame["n"]),
        "horizon_sessions is positive": frame["horizon_sessions"] > 0,
    }
    key = ["series_code", "horizon_sessions", "slice", "origin_month", "measure"]
    out = []
    for rule, ok in rules.items():
        bad = frame[~ok.fillna(False).astype(bool)]
        if len(bad):
            out.append(
                _error(
                    "forecast_accuracy",
                    {"path": path, "rule": rule},
                    rows=len(bad),
                    examples=_examples(bad, key),
                )
            )
    return out
