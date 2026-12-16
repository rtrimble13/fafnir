"""The stored forecast checks, after promotion (VM-A10, A10.1; ADR 0042 §3-§4).

The loader's structural checks (:mod:`fafnir.forecast.checks`) judge one run's staged
files and refuse a load. These judge what readers get once runs are promoted: the
designated rows of every model version (ADR 0040 §4), across run boundaries, and the
store and the pending register as a whole. They flag (``ops.data_quality_flag``,
``check_name`` ``forecast_*``) and never block. They run whole in ``fafnir dq run``
and scoped to a night's runs at the end of the forecast nightly
(:func:`stored_conditions` with ``run_ids``).

Each check states one property and a tolerance, as a function of frames, so it can
be ported (ADR 0029 §5). A condition is one flag: for the checks over the series,
one per check, model version, series and origin (``record_key``), with how many
securities broke it and the first of them (``detail``), never one per row.

- ``forecast_bounds`` (warn): the annualized volatility of every daily series' one-
  session variance, √(252 σ²), and of every stored month-end horizon, √(252 v/h),
  within :data:`VOL_BOUNDS` (S3's 0.01-3.0); the annualized expected log return of a
  month-end horizon, 252 μ/h, within :data:`RETURN_BOUNDS`.
- ``forecast_coverage`` (warn): the securities with a value at an origin, against
  the trailing median of the model's previous designated origins (as
  ``factor_estu_size``): more than :data:`COVERAGE_BAND` away is flagged, with the
  refusals (a row without a value) and fallbacks of each series counted.
- ``forecast_ewma_floor_boundary`` (warn): where consecutive designated origins come
  from different runs, each EWMA variance ≥ λ × the previous origin's (σ_{t+1}/σ_t ≥
  √λ), the loader's ``forecast_ewma_floor`` across the boundary it cannot see. A
  flag, not a refusal: the previous row may be the wrong one.
- ``forecast_store_register`` (error): the files on disk match ``forecast.partition``
  (``fafnir forecast verify`` without checksums).
- ``forecast_run_gap`` (warn), a query (:mod:`fafnir.dq.checks`): an origin of a
  production model version, from its ``start_date`` to its last designated origin,
  with no designated run (sessions for a model of daily series, month-ends else).
- ``forecast_pending_resolvable`` (warn): a pending target whose delisting return
  ``duk factor specific`` now serves, not yet rescored (``fafnir forecast status``'s
  ``resolvable``, target by target).
- ``forecast_pending_age`` (info), a query: a pending target whose delisting is more
  than :data:`PENDING_AGE_SESSIONS` sessions old: fu's return has not arrived.
- ``forecast_stale_run`` (warn, interim): :data:`STALE_RUN_MIN` or more equal
  consecutive values of a daily series for one security. Retired when dorq ships
  issue D1 (:data:`RETIRE_ON`).
- ``forecast_missing_session`` (warn, interim): a designated origin with no row for a
  security that has rows before and after it in the series and a price bar on that
  session. Retired when dorq ships issue D2.

Consecutive means adjacent in the model version's designated origins; an origin
with no designated run at all is ``forecast_run_gap``'s. :data:`NOT_CHECKED` says
what is left unverified.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Optional, Sequence

import numpy as np
import pandas as pd

from fafnir.forecast.checks import Condition, _plain, ewma_lambda

#: Every stored check, in the order ``fafnir dq run`` reports them.
CHECKS = (
    "forecast_bounds",
    "forecast_coverage",
    "forecast_ewma_floor_boundary",
    "forecast_store_register",
    "forecast_run_gap",
    "forecast_pending_resolvable",
    "forecast_pending_age",
    "forecast_stale_run",
    "forecast_missing_session",
)
#: The checks that are queries, written by :mod:`fafnir.dq.checks` and re-checked
#: by ``dq recheck``; the rest read Parquet files or ``duk``.
QUERY_CHECKS = ("forecast_run_gap", "forecast_pending_age")
#: The interim checks for dorq's measured gaps, with the dorq issue each waits on
#: (ADR 0042 §4, §6). Each is removed in the pull request that reads the dorq
#: release closing its issue.
RETIRE_ON = {
    "forecast_stale_run": "dorq issue D1: stale runs for point series",
    "forecast_missing_session": "dorq issue D2: a complete coverage mode for computed series",
}

#: Annualized volatility bounds of S3's profile (ADR 0042 §5).
VOL_BOUNDS = (0.01, 3.0)
#: Annualized expected log return bounds: outside ±100% a year is not a forecast.
RETURN_BOUNDS = (-1.0, 1.0)
#: Sessions a year, for annualizing (norn methodology §2).
ANNUAL = 252
#: The securities with a value at an origin more than this share away from the
#: trailing median are flagged.
COVERAGE_BAND = 0.25
#: The trailing window of designated origins, and the fewest it needs.
COVERAGE_WINDOW = 63
COVERAGE_MIN_HISTORY = 20
#: Equal consecutive values that make a stale run.
STALE_RUN_MIN = 3
#: Sessions after which a pending target's delisting return is overdue.
PENDING_AGE_SESSIONS = 252
#: Relative tolerance of the EWMA floor across a boundary (as the loader's).
EWMA_REL_TOL = 1e-9
#: How many securities a condition names.
EXAMPLES = 5

#: What the stored checks leave unverified.
NOT_CHECKED = {
    "forecast_coverage": (
        "against the model's own trailing coverage, not norn's coverage universe, "
        "which fafnir does not hold; aggregates are not judged until their tables load"
    ),
    "forecast_bounds": (
        "aggregate and CMA rows are not judged until their tables load; realized "
        "estimates are not forecasts and are not bounded"
    ),
}


@dataclass
class Series:
    """A model version's designated daily state, read year by year in order, and
    what each check carries from one year to the next."""

    model: str
    codes: list[str]
    ewma: list[str]
    lam: Optional[float]
    position: dict  # designated origin -> its index among them
    designated: dict  # designated origin -> run_id
    scope: Optional[set] = None  # origins judged; None: every one
    carry: dict = field(default_factory=dict)  # (check, code) -> last row per security
    carry_pos: Optional[pd.DataFrame] = None  # last position per security
    history: list = field(default_factory=list)  # (origin, n) of past origins
    #: ω of each GARCH-family fit, by (security, series, training_end).
    omega: dict = field(default_factory=dict)


def _key(model: str, series: Optional[str], origin: Any) -> dict:
    out = {"model": model, "origin": str(_plain(origin))}
    if series is not None:
        out["series"] = series
    return out


def _judged(s: Series, origin: Any) -> bool:
    return s.scope is None or pd.Timestamp(origin).date() in s.scope


def _per_origin(
    check: str,
    severity: str,
    s: Series,
    series: Optional[str],
    bad: pd.DataFrame,
    columns: Sequence[str],
    **detail: Any,
) -> list[Condition]:
    """One condition per origin of ``bad``, naming its first securities."""
    out = []
    for origin, rows in bad.groupby("origin_date", sort=True):
        if not _judged(s, origin):
            continue
        cols = [c for c in columns if c in rows.columns]
        out.append(
            Condition(
                check,
                severity,
                _key(s.model, series, origin),
                {
                    "securities": int(rows["security_id"].nunique()),
                    "examples": [
                        {c: _plain(v) for c, v in zip(cols, r)}
                        for r in rows[cols].head(EXAMPLES).itertuples(index=False)
                    ],
                    **detail,
                },
            )
        )
    return out


# ---------------------------------------------------------------------------
# forecast_bounds
# ---------------------------------------------------------------------------
def check_bounds_state(frame: pd.DataFrame, s: Series) -> list[Condition]:
    """√(252 σ²_{t+1|t}) of every daily series within :data:`VOL_BOUNDS`."""
    lo, hi = VOL_BOUNDS
    out = []
    for code in s.codes:
        col = f"{code}__var_h1"
        if col not in frame.columns:
            continue
        rows = frame.loc[frame[col].notna(), ["security_id", "origin_date", col]]
        vol = np.sqrt(ANNUAL * rows[col].astype("float64").clip(lower=0))
        bad = rows.assign(annual_vol=vol)[(vol < lo) | (vol > hi)]
        out.extend(
            _per_origin(
                "forecast_bounds",
                "warn",
                s,
                code,
                bad,
                ("security_id", "annual_vol"),
                measure="annual_vol",
                bounds=list(VOL_BOUNDS),
                horizon_sessions=1,
            )
        )
    return out


def check_bounds_monthend(frame: pd.DataFrame, s: Series) -> list[Condition]:
    """√(252 v/h) of every stored month-end horizon within :data:`VOL_BOUNDS`, and
    252 μ/h within :data:`RETURN_BOUNDS`."""
    out = []
    h = frame["horizon_sessions"].astype("float64")
    measures = []
    if "variance" in frame.columns:
        measures.append(
            ("annual_vol", np.sqrt(ANNUAL * frame["variance"].astype("float64").clip(lower=0) / h),
             VOL_BOUNDS, frame["variance"].notna())
        )  # fmt: skip
    if "exp_log_return" in frame.columns:
        measures.append(
            ("annual_return", ANNUAL * frame["exp_log_return"].astype("float64") / h,
             RETURN_BOUNDS, frame["exp_log_return"].notna())
        )  # fmt: skip
    for name, value, (lo, hi), present in measures:
        bad = frame.assign(**{name: value})[present & ((value < lo) | (value > hi))]
        for (code, horizon), rows in bad.groupby(["series_code", "horizon_sessions"]):
            out.extend(
                _per_origin(
                    "forecast_bounds",
                    "warn",
                    s,
                    code,
                    rows,
                    ("security_id", name),
                    measure=name,
                    bounds=[lo, hi],
                    horizon_sessions=int(horizon),
                )
            )
    return out


# ---------------------------------------------------------------------------
# forecast_coverage
# ---------------------------------------------------------------------------
def check_coverage(frame: pd.DataFrame, s: Series) -> list[Condition]:
    """The securities with a value at each origin against the trailing median of
    the previous :data:`COVERAGE_WINDOW` designated origins."""
    cols = [f"{c}__var_h1" for c in s.codes if f"{c}__var_h1" in frame.columns]
    if not cols:
        return []
    valued = frame[cols].notna().any(axis=1)
    out = []
    for origin, rows in frame.groupby("origin_date", sort=True):
        n = int(valued[rows.index].sum())
        past = [m for _, m in s.history[-COVERAGE_WINDOW:]]
        if _judged(s, origin) and len(past) >= COVERAGE_MIN_HISTORY:
            median = float(np.median(past))
            if median > 0 and abs(n - median) > COVERAGE_BAND * median:
                refused = {c: int(rows[f"{c}__var_h1"].isna().sum()) for c in s.codes
                           if f"{c}__var_h1" in rows.columns}  # fmt: skip
                fallbacks = {c: int(rows[f"{c}__fallback"].fillna(False).sum())
                             for c in s.codes if f"{c}__fallback" in rows.columns}  # fmt: skip
                out.append(
                    Condition(
                        "forecast_coverage",
                        "warn",
                        _key(s.model, None, origin),
                        {
                            "level": "security",
                            "securities": n,
                            "trailing_median": median,
                            "band": COVERAGE_BAND,
                            "rows": int(len(rows)),
                            "refused": refused,
                            "fallbacks": fallbacks,
                        },
                    )
                )
        s.history.append((origin, n))
    s.history = s.history[-COVERAGE_WINDOW:]
    return out


# ---------------------------------------------------------------------------
# Pairs of consecutive designated origins, security by security
# ---------------------------------------------------------------------------
def _consecutive(frame: pd.DataFrame, s: Series, check: str, code: str) -> pd.DataFrame:
    """The series' rows with a value, after the last row per security that the same
    check carried from the previous year (``carried``), sorted by security and
    position, with the value and run of the row before when it is at the adjacent
    designated origin (``adjacent``)."""
    col = f"{code}__var_h1"
    rows = frame.loc[frame[col].notna(), ["security_id", "origin_date", "run_id", col]]
    refit = f"{code}__refit"
    rows = rows.assign(
        carried=False,
        length=1,
        refit=frame.loc[rows.index, refit] if refit in frame.columns else None,
    )
    before = s.carry.get((check, code))
    if before is not None and len(before):
        rows = pd.concat([before.assign(carried=True), rows], ignore_index=True)
    pos = rows["origin_date"].map(lambda d: s.position[pd.Timestamp(d).date()])
    rows = rows.assign(pos=pos).sort_values(["security_id", "pos"], ignore_index=True)
    g = rows.groupby("security_id", sort=False)
    rows["prev_value"] = g[col].shift()
    rows["prev_run"] = g["run_id"].shift()
    rows["adjacent"] = (rows["pos"] - g["pos"].shift()) == 1
    return rows


def _carry(s: Series, check: str, code: str, rows: pd.DataFrame) -> None:
    col = f"{code}__var_h1"
    last = rows.groupby("security_id", sort=False).tail(1)
    s.carry[(check, code)] = last[
        ["security_id", "origin_date", "run_id", col, "length", "refit"]
    ]


def check_ewma_floor_boundary(frame: pd.DataFrame, s: Series) -> list[Condition]:
    """σ²_{t+1} ≥ λ σ²_t where the two designated rows come from different runs."""
    if s.lam is None:
        return []
    check = "forecast_ewma_floor_boundary"
    out = []
    for code in s.ewma:
        col = f"{code}__var_h1"
        if col not in frame.columns:
            continue
        rows = _consecutive(frame, s, check, code)
        boundary = rows["adjacent"] & (rows["run_id"] != rows["prev_run"])
        floor = s.lam * rows["prev_value"] * (1 - EWMA_REL_TOL)
        bad = rows.assign(ratio=rows[col] / rows["prev_value"])[
            boundary & ~rows["carried"] & (rows[col] < floor)
        ]
        out.extend(
            _per_origin(
                check,
                "warn",
                s,
                code,
                bad,
                ("security_id", "run_id", "prev_run", "ratio"),
                ewma_lambda=s.lam,
                floor=math.sqrt(s.lam),
            )
        )
        _carry(s, check, code, rows)
    return out


def check_stale_run(frame: pd.DataFrame, s: Series) -> list[Condition]:
    """:data:`STALE_RUN_MIN` equal consecutive values, flagged at the origin where
    the run reaches that length (once per run)."""
    check = "forecast_stale_run"
    out = []
    for code in s.codes:
        col = f"{code}__var_h1"
        if col not in frame.columns:
            continue
        rows = _consecutive(frame, s, check, code)
        same = rows["adjacent"] & (rows[col] == rows["prev_value"])
        if s.omega:
            # A fit with α = β = 0 holds ω while its shock term is zero: the
            # model's own constant, not a value that failed to update.
            at_omega = [
                s.omega.get((int(a), code, r)) == v
                for a, r, v in zip(rows["security_id"], rows["refit"], rows[col])
            ]
            same = same & ~np.asarray(at_omega, dtype=bool)
        run = (~same).cumsum()  # a new run at every row that does not repeat
        # A run's length counts on from its first row's: 1, or a carried row's own.
        base = rows.groupby(run)["length"].transform("first")
        rows["length"] = base + rows.groupby(run).cumcount()
        bad = rows[~rows["carried"] & (rows["length"] == STALE_RUN_MIN)]
        out.extend(
            _per_origin(
                check,
                "warn",
                s,
                code,
                bad,
                ("security_id", col),
                run_length_at_least=STALE_RUN_MIN,
                retire_on=RETIRE_ON[check],
            )
        )
        _carry(s, check, code, rows)
    return out


def missing_candidates(frame: pd.DataFrame, s: Series) -> pd.DataFrame:
    """Each (security, designated origin) with no row while the security has rows
    at designated origins before and after it: the candidates of
    ``forecast_missing_session``, before the price bars are read."""
    rows = frame[["security_id", "origin_date"]].drop_duplicates()
    rows = rows.assign(
        pos=rows["origin_date"].map(lambda d: s.position[pd.Timestamp(d).date()])
    )
    if s.carry_pos is not None and len(s.carry_pos):
        rows = pd.concat([s.carry_pos, rows], ignore_index=True)
    rows = rows.sort_values(["security_id", "pos"], ignore_index=True)
    sid = rows["security_id"].to_numpy()
    pos = rows["pos"].to_numpy(dtype="int64")
    same = np.r_[False, sid[1:] == sid[:-1]]
    gap = np.flatnonzero(same & (np.r_[0, np.diff(pos)] > 1))
    s.carry_pos = rows.groupby("security_id", sort=False).tail(1)[
        ["security_id", "origin_date", "pos"]
    ]
    by_pos = {p: d for d, p in s.position.items()}
    out = [
        (int(sid[i]), by_pos[p])
        for i in gap
        for p in range(int(pos[i - 1]) + 1, int(pos[i]))
        if _judged(s, by_pos[p])
    ]
    return pd.DataFrame(out, columns=["security_id", "origin_date"])


def check_missing_session(
    candidates: pd.DataFrame, traded: set, s: Series
) -> list[Condition]:
    """The candidates on which the security has a price bar."""
    if not len(candidates):
        return []
    mask = [
        (int(a), b) in traded
        for a, b in zip(candidates["security_id"], candidates["origin_date"])
    ]
    bad = candidates[mask]
    return _per_origin(
        "forecast_missing_session",
        "warn",
        s,
        None,
        bad,
        ("security_id",),
        retire_on=RETIRE_ON["forecast_missing_session"],
    )


STATE_CHECKS = (
    check_bounds_state,
    check_coverage,
    check_ewma_floor_boundary,
    check_stale_run,
)


def series_for(
    model: dict, series: Sequence[dict], designated: dict, scope: Optional[set]
) -> Series:
    """The checks' view of a model version: its daily series, the EWMA ones and λ."""
    origins = sorted(designated)
    codes = [r["code"] for r in series if r["target"] != "realized"]
    return Series(
        model=f"{model['name']}.{model['version']}",
        codes=codes,
        ewma=[r["code"] for r in series if r["method"] == "ewma"],
        lam=ewma_lambda(model["config"]),
        position={d: i for i, d in enumerate(origins)},
        designated=dict(designated),
        scope=scope,
    )


# ---------------------------------------------------------------------------
# Reading what is stored
# ---------------------------------------------------------------------------
#: The dataset each check's flag names (``table_name``).
TABLE = {
    "forecast_bounds": "security_state",
    "forecast_coverage": "security_state",
    "forecast_ewma_floor_boundary": "security_state",
    "forecast_store_register": "forecast.partition",
    "forecast_run_gap": "forecast.designated_run",
    "forecast_pending_resolvable": "forecast.pending_target",
    "forecast_pending_age": "forecast.pending_target",
    "forecast_stale_run": "security_state",
    "forecast_missing_session": "security_state",
}


def _read(
    store, parts: Sequence[dict], lo: date, hi: date, wanted: Sequence[str]
) -> pd.DataFrame:
    import pyarrow as pa
    import pyarrow.parquet as pq

    tables = []
    for p in parts:
        path = store.published(p["path"])
        if not path.exists():
            continue  # forecast_store_register reports it
        have = set(pq.read_schema(path).names)
        tables.append(
            pq.read_table(
                path,
                columns=[c for c in wanted if c in have],
                filters=[("origin_date", ">=", lo), ("origin_date", "<=", hi)],
            )
        )
    if not tables:
        return pd.DataFrame()
    return pa.concat_tables(tables, promote_options="default").to_pandas()


def _omegas(store, parts: Sequence[dict]) -> dict:
    """ω of every GARCH-family fit in the files, by (security, series,
    training_end): a row names its fit by ``__refit``, the fit's training end."""
    import pyarrow.parquet as pq

    out = {}
    for p in parts:
        if p["dataset"] != "security_param":
            continue
        path = store.published(p["path"])
        if not path.exists():
            continue
        cols = ["security_id", "series_code", "training_end", "omega"]
        for r in pq.read_table(path, columns=cols).to_pylist():
            if r["omega"] is not None:
                key = (int(r["security_id"]), r["series_code"], r["training_end"])
                out[key] = r["omega"]
    return out


def _designated_rows(frame: pd.DataFrame, s: Series) -> pd.DataFrame:
    if not len(frame):
        return frame
    keep = [s.designated.get(pd.Timestamp(d).date()) == r
            for d, r in zip(frame["origin_date"], frame["run_id"])]  # fmt: skip
    return frame[keep].reset_index(drop=True)


def model_conditions(db, store, model: dict, scope: Optional[set]) -> list[Condition]:
    """The checks over one model version's designated files: the whole of them, or
    the origins ``scope`` (a night's), read with the lookback the checks need."""
    from fafnir.db import repository as repo

    designated = repo.forecast_designated(db, model["model_id"])
    if not designated or (scope is not None and not scope):
        return []
    s = series_for(
        model, repo.forecast_model_series(db, model["model_id"]), designated, scope
    )
    origins = sorted(designated)
    if scope is None:
        lo, hi = origins[0], origins[-1]
    else:
        lo = origins[max(0, s.position[min(scope)] - COVERAGE_WINDOW)]
        hi = max(scope)
    current = [
        p for p in repo.forecast_partitions(db, model["model_id"]) if p["is_current"]
    ]
    parts = [p for p in current if p["date_from"] <= hi and p["date_to"] >= lo]
    out: list[Condition] = []
    state_cols = ["security_id", "origin_date", "run_id"]
    for c in s.codes:
        state_cols += [f"{c}__var_h1", f"{c}__fallback", f"{c}__refit"]
    s.omega = _omegas(store, current)
    for year in sorted({p["year"] for p in parts if p["dataset"] == "security_state"}):
        mine = [
            p for p in parts if p["dataset"] == "security_state" and p["year"] == year
        ]
        frame = _designated_rows(_read(store, mine, lo, hi, state_cols), s)
        if not len(frame):
            continue
        for check in STATE_CHECKS:
            out.extend(check(frame, s))
        candidates = missing_candidates(frame, s)
        if len(candidates):
            traded = repo.forecast_traded(
                db,
                candidates["security_id"].astype(int).tolist(),
                [pd.Timestamp(d).date() for d in candidates["origin_date"]],
            )
            out.extend(check_missing_session(candidates, traded, s))
    monthend = [p for p in parts if p["dataset"] == "security_monthend"]
    cols = ["security_id", "origin_date", "run_id", "series_code", "horizon_sessions",
            "variance", "exp_log_return"]  # fmt: skip
    frame = _designated_rows(_read(store, monthend, lo, hi, cols), s)
    if len(frame):
        found = check_bounds_monthend(frame, s)
        for c in found:
            c.detail["dataset"] = "security_monthend"
        out.extend(found)
    return out


def register_conditions(db, store) -> list[Condition]:
    """``forecast_store_register``: the store against ``forecast.partition``,
    without checksums (``fafnir forecast verify`` reads every byte)."""
    from fafnir.ingest.forecasts import verify_store

    report = verify_store(db, store, deep=False)
    return [
        Condition(
            "forecast_store_register",
            "error",
            {
                "problem": p["problem"],
                **{k: str(p[k]) for k in ("path", "run_id") if k in p},
            },
            {k: _plain(v) for k, v in p.items()},
        )
        for p in report.problems
    ]


def pending_conditions(
    dsn: str, today: Optional[date] = None
) -> tuple[list[Condition], str]:
    """``forecast_pending_resolvable``, target by target, and a note when the read
    of fu's returns could not be made (then nothing is flagged: never a guess)."""
    from fafnir.ingest.forecasts import resolvable_targets

    found, _runs, note = resolvable_targets(dsn, today=today)
    if found is None:
        return [], note
    return [
        Condition(
            "forecast_pending_resolvable",
            "warn",
            {
                "security_id": int(r["security_id"]),
                "origin": str(r["origin_date"]),
                "horizon": int(r["horizon_sessions"]),
            },
            {
                "delisting_date": str(r["delisting_date"]),
                "reason": r["reason"],
                "run_id": r["run_id"],
                "rescore": "norn score --rescore-pending, then fafnir forecast load",
            },
        )
        for r in found
    ], note


def stored_conditions(
    db,
    store,
    *,
    run_ids: Optional[Sequence[str]] = None,
    dsn: Optional[str] = None,
    today: Optional[date] = None,
) -> tuple[list[Condition], dict]:
    """Every stored check that reads files or ``duk``, whole or scoped to the
    origins the runs ``run_ids`` are designated for (a night's), with what was not
    checked. Without ``store`` the file checks do not run; without ``dsn`` the
    pending read does not."""
    from fafnir.db import repository as repo

    out: list[Condition] = []
    notes = dict(NOT_CHECKED)
    wanted = None if run_ids is None else {str(r) for r in run_ids}
    if store is None:
        notes["files"] = (
            "no forecast store configured: the checks over files did not run"
        )
    else:
        for model in repo.forecast_designated_models(db):
            scope = None
            if wanted is not None:
                d = repo.forecast_designated(db, model["model_id"])
                scope = {o for o, r in d.items() if r in wanted}
            out.extend(model_conditions(db, store, model, scope))
        out.extend(register_conditions(db, store))
    if dsn is None:
        notes["forecast_pending_resolvable"] = (
            "no database DSN to read fu's returns through duk"
        )
    else:
        found, note = pending_conditions(dsn, today)
        out.extend(found)
        if note:
            notes["forecast_pending_resolvable"] = note
    return out, notes
