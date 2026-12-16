"""
The duk factor API (roadmap milestone M7; fafnir ADRs 0024, 0026).

Reads of what ``fafnir factor load`` stored: the registry, factor returns,
the covariance matrix, index levels, run records and diagnostics from the
``factor`` schema's ``mart`` views, and the security-level panels (exposures,
specific returns, raw descriptors) from the Parquet store the loader publishes.
Each read returns a :class:`~duk.datasource.base.Panel`: an Arrow table, and in
place of a lineage block a **provenance** block naming the model version (name,
version, status, config hash), the dates read, the run ids the rows came from and
notes on what the rows cannot say.

Every number here is a floating-point estimate of a statistical model. There is
no exact form, so these reads have no ``--exact``.

Three rules a reader of this module relies on:

- **Only current runs are read.** For each model and session
  ``mart.v_factor_current_run`` names the one run whose rows stand; a row from any
  other run (a superseded one, or an older run whose file is still registered for
  the dates a later run did not cover) is never returned.
- **A style's transformed exposure follows the model's declared rule**
  (``config.artifact.transformed_rule``, fu ADR 0006 amendment item 4): ``stored``
  in its own ``<style>__transformed`` column, ``equal`` to the final exposure, or
  ``recovered`` as ``final x restandardize_scale + restandardize_shift`` from that
  run's diagnostics for the date. An imputed value has no transformed value (it is
  null, never computed). A missing value is null, never NaN. A model that
  declares no rule (contract version 1) has its stored styles served and the
  rest null, with a note: a rule is never guessed from what happens to be on
  disk.
- **The store is the host's.** Files are opened under the directory named by
  ``FAFNIR_FACTOR_STORE``, else ``[factor] store_dir`` of the process's fafnir
  configuration. Over the HTTP API that is the API service's environment, never
  an argument a client sends.

Each read is served (``_served``): over the HTTP API a request estimated beyond
:data:`~duk.datasource.panels.API_PANEL_ROWS` is refused with a message to read
over a database connection, never answered with a truncated table.
"""

from __future__ import annotations

import difflib
import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

# The bulk panel module's argument helpers, looked up when a read runs rather than
# bound here: ``duk.datasource.panels`` imports ``db``, which imports this module
# last, so when ``panels`` is the first module imported (as fu's data layer does) it
# is still loading at this point and has none of these names yet. Binding the module
# and reading its attributes on use breaks that cycle.
from duk.datasource import panels as _panels  # noqa: E402
from duk.datasource.base import DataSourceError, Panel
from duk.datasource.db import _connect, _parse_date, _served


def _range(start_date, end_date, read: str):
    return _panels._range(start_date, end_date, read)


def _ids(security_ids):
    return _panels._ids(security_ids)


def _sessions(start, end) -> int:
    return _panels._sessions(start, end)


def _refuse_over_api(read: str, estimate: int) -> None:
    _panels._refuse_over_api(read, estimate)


def _universe_estimate() -> int:
    return _panels._UNIVERSE_ESTIMATE


#: Said by every read's provenance, and by every command's help.
ESTIMATES = (
    "floating-point estimates of a statistical model: there is no exact decimal "
    "form, so these reads have no --exact"
)

#: The environment variable that names the store on the reading host.
STORE_ENV = "FAFNIR_FACTOR_STORE"

#: The diagnostics a recovered style's transformed exposure is computed from.
RESTANDARDIZE = ("restandardize_shift", "restandardize_scale")

#: The rules a model may declare for a style's transformed exposure.
TRANSFORMED_RULES = ("stored", "equal", "recovered")

#: Exposure-file columns about the row rather than a style, in the order read.
_ROW_COLUMNS = (
    "security_id",
    "date",
    "run_id",
    "in_estu",
    "covered",
    "industry_code",
    "industry_carried_back",
    "market_cap",
    "imputed",
)

#: Exposure-file columns ``factor_specific`` reads.
_SPECIFIC_COLUMNS = (
    "security_id",
    "date",
    "run_id",
    "covered",
    "in_estu",
    "total_return",
    "return_imputed",
    "specific_return",
    "specific_risk",
    "specific_risk_structural",
    "regression_weight",
)


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------
def _store_root() -> Path:
    """The factor store on this host: ``FAFNIR_FACTOR_STORE``, else fafnir's
    ``[factor] store_dir``."""
    named = os.environ.get(STORE_ENV, "").strip()
    if named:
        return Path(named)
    from fafnir.config import FafnirConfig

    return Path(FafnirConfig().factor_store_dir)


def _open_root() -> Path:
    root = _store_root()
    if not root.is_dir():
        raise DataSourceError(
            f"the factor store {root} is not a directory on this host. Set "
            f"{STORE_ENV}, or [factor] store_dir in ~/.fafnirrc, to the directory "
            "`fafnir factor load` publishes into (on the host: "
            "/mnt/fafnir-data/factor)"
        )
    return root


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
_MODELS_SQL = """
    SELECT model_id, model_name, model_version, model_family, model_status,
           config_hash, start_date, config
      FROM mart.v_factor_model_config
     ORDER BY model_name, model_version
"""

_MODEL_FACTORS_SQL = """
    SELECT m.position, m.factor_id, m.factor_code, m.factor_name, m.factor_family,
           m.role, m.definition_version, d.status AS factor_status,
           d.first_observed_date
      FROM mart.v_factor_model m
      JOIN mart.v_factor_def d ON d.factor_id = m.factor_id
     WHERE m.model_id = %(model_id)s
     ORDER BY m.position
"""


def _parse_model(spec: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    if spec is None or not str(spec).strip():
        return None, None
    text = str(spec).strip()
    if "@" in text:
        name, version = text.split("@", 1)
        if not name or not version:
            raise DataSourceError(f"model {text!r}: write NAME or NAME@VERSION")
        return name, version
    return text, None


def _nearest(word: str, choices: list[str]) -> str:
    near = difflib.get_close_matches(word, choices, n=3, cutoff=0.5)
    shown = near or sorted(choices)[:5]
    label = "nearest" if near else "known"
    return f"{label}: {', '.join(shown)}" if shown else "no model is registered"


def _resolve_model(cur, spec: Optional[str]) -> dict:
    """The model version ``spec`` names (NAME, NAME@VERSION, or None for the one
    production version), with its factors in position order."""
    name, version = _parse_model(spec)
    cur.execute(_MODELS_SQL)
    rows = cur.fetchall()
    labels = [f"{r['model_name']}@{r['model_version']}" for r in rows]
    if name is None:
        production = [r for r in rows if r["model_status"] == "production"]
        if len(production) == 1:
            chosen = production[0]
        elif not production:
            raise DataSourceError(
                "no model version is in production: name one with --model "
                f"NAME@VERSION ({_nearest('', labels)})"
            )
        else:
            names = ", ".join(sorted({r["model_name"] for r in production}))
            raise DataSourceError(
                f"several models have a production version ({names}): name one "
                "with --model NAME"
            )
    else:
        same = [r for r in rows if r["model_name"] == name]
        if not same:
            raise DataSourceError(
                f"unknown model {name!r} "
                f"({_nearest(name, sorted({r['model_name'] for r in rows}))})"
            )
        if version is None:
            production = [r for r in same if r["model_status"] == "production"]
            if not production:
                versions = ", ".join(f"{name}@{r['model_version']}" for r in same)
                raise DataSourceError(
                    f"model {name!r} has no production version: name one ({versions})"
                )
            chosen = production[0]
        else:
            match = [r for r in same if r["model_version"] == version]
            if not match:
                raise DataSourceError(
                    f"unknown version {name}@{version} "
                    f"({_nearest(f'{name}@{version}', labels)})"
                )
            chosen = match[0]
    cur.execute(_MODEL_FACTORS_SQL, {"model_id": chosen["model_id"]})
    factors = cur.fetchall()
    return {
        "model_id": int(chosen["model_id"]),
        "name": chosen["model_name"],
        "version": chosen["model_version"],
        "status": chosen["model_status"],
        "family": chosen["model_family"],
        "config_hash": chosen["config_hash"],
        "start_date": chosen["start_date"],
        "config": chosen["config"] or {},
        "factors": factors,
        "styles": [f["factor_code"] for f in factors if f["role"] == "style"],
    }


def _model_block(m: Optional[dict]) -> Optional[dict]:
    if m is None:
        return None
    return {
        "name": m["name"],
        "version": m["version"],
        "status": m["status"],
        "config_hash": m["config_hash"],
        "model_family": m["family"],
        "model_id": m["model_id"],
    }


def _provenance(
    read: str,
    m: Optional[dict],
    *,
    run_ids,
    notes: list[str],
    args: dict,
    **extra,
) -> dict:
    """A read's provenance block: the model version and whether it is the
    production one, what was asked, the runs the rows came from, and notes."""
    from fafnir import __version__ as fafnir_version

    notes = list(notes)
    if m is not None and m["status"] != "production":
        notes.insert(
            0,
            f"model {m['name']}@{m['version']} is {m['status']}, not a production "
            "version",
        )
    return {
        "read": read,
        "model": _model_block(m),
        "production": None if m is None else m["status"] == "production",
        **extra,
        "run_ids": sorted({str(r) for r in run_ids if r is not None}),
        "notes": notes,
        "estimates": ESTIMATES,
        "read_at": datetime.now(timezone.utc).isoformat(),
        "fafnir_version": fafnir_version,
        "args": args,
    }


def _first_observed_notes(m: dict, codes: list[str], start: date) -> list[str]:
    """A note per factor whose first fully observed date is after ``start``, and
    one for the factors whose date is not recorded."""
    by_code = {f["factor_code"]: f for f in m["factors"]}
    notes, unknown = [], []
    for code in codes:
        first = by_code[code]["first_observed_date"]
        if first is None:
            unknown.append(code)
        elif first > start:
            notes.append(
                f"{code}: first fully observed on {first.isoformat()}; on earlier "
                "dates its exposures are partly imputed"
            )
    if unknown:
        notes.append(
            "no first fully observed date is recorded for "
            f"{', '.join(unknown)}: whether {start.isoformat()} and later dates are "
            "fully observed is not known"
        )
    return notes


def _args(**kwargs) -> dict:
    out = {}
    for key, value in kwargs.items():
        out[key] = value.isoformat() if isinstance(value, date) else value
    return out


# ---------------------------------------------------------------------------
# Arrow
# ---------------------------------------------------------------------------
def _from_rows(columns: list[tuple[str, Any]], rows: list[dict]):
    import pyarrow as pa

    return pa.table(
        {name: pa.array([r[name] for r in rows], type=kind) for name, kind in columns},
        schema=pa.schema(columns),
    )


# ---------------------------------------------------------------------------
# factor_models
# ---------------------------------------------------------------------------
_REGISTRY_SQL = """
    SELECT c.model_name, c.model_version, c.model_status, c.model_family,
           c.config_hash, c.start_date, m.published_at, m.position, m.factor_code,
           m.factor_name, m.role, m.factor_family, d.status AS factor_status,
           d.first_observed_date
      FROM mart.v_factor_model_config c
      JOIN mart.v_factor_model m ON m.model_id = c.model_id
      LEFT JOIN mart.v_factor_def d ON d.factor_id = m.factor_id
     WHERE (%(name)s::text IS NULL OR c.model_name = %(name)s)
       AND (%(version)s::text IS NULL OR c.model_version = %(version)s)
     ORDER BY c.model_name, c.model_version, m.position
"""


@_served
def factor_models(*, dsn: str, model: Optional[str] = None) -> Panel:
    """The registry: one row per model version and factor, in position order.

    Columns: ``model_name``, ``model_version``, ``model_status`` (draft,
    published, production or superseded), ``model_family``, ``config_hash``,
    ``start_date``, ``published_at``, ``position``, ``factor_code``,
    ``factor_name``, ``role`` (market, industry or style), ``factor_family``,
    ``factor_status`` and ``first_observed_date`` (null when not yet measured).
    ``model`` NAME or NAME@VERSION narrows it; an unknown one is refused with the
    nearest names.
    """
    import pyarrow as pa

    name, version = _parse_model(model)
    m = None
    with _connect(dsn) as conn, conn.cursor() as cur:
        if version is not None:
            m = _resolve_model(cur, model)
        elif name is not None:
            cur.execute(_MODELS_SQL)
            names = sorted({r["model_name"] for r in cur.fetchall()})
            if name not in names:
                raise DataSourceError(
                    f"unknown model {name!r} ({_nearest(name, names)})"
                )
        cur.execute(_REGISTRY_SQL, {"name": name, "version": version})
        rows = cur.fetchall()
    columns = [
        ("model_name", pa.string()),
        ("model_version", pa.string()),
        ("model_status", pa.string()),
        ("model_family", pa.string()),
        ("config_hash", pa.string()),
        ("start_date", pa.date32()),
        ("published_at", pa.timestamp("us", tz="UTC")),
        ("position", pa.int32()),
        ("factor_code", pa.string()),
        ("factor_name", pa.string()),
        ("role", pa.string()),
        ("factor_family", pa.string()),
        ("factor_status", pa.string()),
        ("first_observed_date", pa.date32()),
    ]
    notes = []
    if any(r["first_observed_date"] is None for r in rows):
        notes.append(
            "first_observed_date is null where it has not been measured yet (fu "
            "measures it in the backfill)"
        )
    return Panel(
        _from_rows(columns, rows),
        _provenance(
            "factor_models", m, run_ids=[], notes=notes, args=_args(model=model)
        ),
    )


# ---------------------------------------------------------------------------
# factor_returns
# ---------------------------------------------------------------------------
_RETURNS_SQL = """
    SELECT r.trade_date, r.factor_code, f.position, f.role, r.factor_return,
           r.std_error, r.t_stat, r.run_id::text AS run_id
      FROM mart.v_factor_return r
      JOIN mart.v_factor_current_run c
        ON c.model_id = r.model_id AND c.trade_date = r.trade_date
       AND c.run_id = r.run_id
      JOIN mart.v_factor_model f
        ON f.model_id = r.model_id AND f.factor_id = r.factor_id
     WHERE r.model_id = %(model_id)s
       AND r.trade_date BETWEEN %(start)s AND %(end)s
       AND (%(codes)s::text[] IS NULL OR r.factor_code = ANY(%(codes)s::text[]))
     ORDER BY r.trade_date, f.position
"""


def _codes(m: dict, factors) -> Optional[list[str]]:
    if factors is None:
        return None
    wanted = [str(f) for f in factors]
    known = [f["factor_code"] for f in m["factors"]]
    for code in wanted:
        if code not in known:
            raise DataSourceError(
                f"model {m['name']}@{m['version']} has no factor {code!r} "
                f"({_nearest(code, known)})"
            )
    if not wanted:
        raise DataSourceError("factors is empty: name at least one, or none")
    return wanted


def _guard_returns(kwargs: dict) -> None:
    start, end = _range(
        kwargs.get("start_date"), kwargs.get("end_date"), "factor_returns"
    )
    n = len(kwargs.get("factors") or []) or 100
    _refuse_over_api("factor_returns", n * _sessions(start, end))


@_served(guard=_guard_returns)
def factor_returns(
    *,
    dsn: str,
    start_date: str | date,
    end_date: str | date,
    model: Optional[str] = None,
    factors: Optional[list[str]] = None,
    cumulative: bool = False,
) -> Panel:
    """Factor returns per session, decimal, with standard errors and t-statistics.

    Columns: ``trade_date``, ``factor_code``, ``position``, ``role``,
    ``factor_return``, ``std_error``, ``t_stat``, ``run_id``; with ``cumulative``
    also ``cumulative_return``, each factor's compounded return from the range's
    first session through the row's. Only each session's current run.
    """
    import pyarrow as pa

    start, end = _range(start_date, end_date, "factor_returns")
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _resolve_model(cur, model)
        codes = _codes(m, factors)
        cur.execute(
            _RETURNS_SQL,
            {"model_id": m["model_id"], "start": start, "end": end, "codes": codes},
        )
        rows = cur.fetchall()
    columns = [
        ("trade_date", pa.date32()),
        ("factor_code", pa.string()),
        ("position", pa.int32()),
        ("role", pa.string()),
        ("factor_return", pa.float64()),
        ("std_error", pa.float64()),
        ("t_stat", pa.float64()),
        ("run_id", pa.string()),
    ]
    if cumulative:
        level: dict[str, float] = {}
        for r in rows:
            prior = level.get(r["factor_code"], 1.0)
            level[r["factor_code"]] = prior * (1.0 + r["factor_return"])
            r["cumulative_return"] = level[r["factor_code"]] - 1.0
        columns.append(("cumulative_return", pa.float64()))
    wanted = codes or [f["factor_code"] for f in m["factors"]]
    notes = _first_observed_notes(
        m, [c for c in wanted if _role(m, c) == "style"], start
    )
    if not rows:
        notes.append(f"no factor returns stored between {start} and {end}")
    return Panel(
        _from_rows(columns, rows),
        _provenance(
            "factor_returns",
            m,
            run_ids=[r["run_id"] for r in rows],
            notes=notes,
            args=_args(
                model=model,
                start_date=start,
                end_date=end,
                factors=codes,
                cumulative=bool(cumulative),
            ),
            start_date=start.isoformat(),
            end_date=end.isoformat(),
        ),
    )


def _role(m: dict, code: str) -> str:
    return next(f["role"] for f in m["factors"] if f["factor_code"] == code)


# ---------------------------------------------------------------------------
# factor_covariance
# ---------------------------------------------------------------------------
_COVARIANCE_SQL = """
    SELECT v.trade_date, v.n_factors, v.packed_upper, v.half_life_sessions,
           v.run_id::text AS run_id
      FROM mart.v_factor_covariance v
      JOIN mart.v_factor_current_run c
        ON c.model_id = v.model_id AND c.trade_date = v.trade_date
       AND c.run_id = v.run_id
     WHERE v.model_id = %(model_id)s AND v.trade_date <= %(day)s
     ORDER BY v.trade_date DESC
     LIMIT 1
"""


def _unpack_upper(packed: list[float], n: int) -> list[list[float]]:
    """The symmetric ``n`` x ``n`` matrix whose upper triangle, row-major,
    is ``packed``."""
    if len(packed) != n * (n + 1) // 2:
        raise DataSourceError(
            f"a packed covariance of {len(packed)} values is not the upper "
            f"triangle of a {n} x {n} matrix"
        )
    out = [[0.0] * n for _ in range(n)]
    k = 0
    for i in range(n):
        for j in range(i, n):
            out[i][j] = out[j][i] = float(packed[k])
            k += 1
    return out


@_served
def factor_covariance(
    *,
    dsn: str,
    date: str | date,
    model: Optional[str] = None,
    correlation: bool = False,
) -> Panel:
    """The factor covariance matrix in force on ``date`` (the latest stored on or
    before it), labelled: column ``factor`` then one column per factor, both in
    the model's position order; daily variance units. ``correlation`` gives the
    correlation matrix instead."""
    import math

    import pyarrow as pa

    day = _parse_date(date, "date")
    if day is None:
        raise DataSourceError("factor_covariance needs a date")
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _resolve_model(cur, model)
        cur.execute(_COVARIANCE_SQL, {"model_id": m["model_id"], "day": day})
        row = cur.fetchone()
    if row is None:
        raise DataSourceError(
            f"no factor covariance of {m['name']}@{m['version']} on or before "
            f"{day}: it is produced once 252 sessions of factor returns exist "
            "(fu ADR 0007)"
        )
    codes = [f["factor_code"] for f in m["factors"]]
    if int(row["n_factors"]) != len(codes):
        raise DataSourceError(
            f"the covariance on {row['trade_date']} has {row['n_factors']} factors "
            f"and the model {len(codes)}: it cannot be labelled"
        )
    matrix = _unpack_upper(list(row["packed_upper"]), len(codes))
    if correlation:
        sd = [math.sqrt(matrix[i][i]) for i in range(len(codes))]
        matrix = [
            [
                (matrix[i][j] / (sd[i] * sd[j])) if sd[i] > 0 and sd[j] > 0 else None
                for j in range(len(codes))
            ]
            for i in range(len(codes))
        ]
    data = {"factor": pa.array(codes, type=pa.string())}
    for j, code in enumerate(codes):
        data[code] = pa.array(
            [matrix[i][j] for i in range(len(codes))], type=pa.float64()
        )
    notes = []
    if row["trade_date"] != day:
        notes.append(
            f"no covariance stored for {day}; the latest before it, "
            f"{row['trade_date']}, is shown"
        )
    return Panel(
        pa.table(data),
        _provenance(
            "factor_covariance",
            m,
            run_ids=[row["run_id"]],
            notes=notes,
            args=_args(model=model, date=day, correlation=bool(correlation)),
            as_of=row["trade_date"].isoformat(),
            half_life_sessions=row["half_life_sessions"],
            matrix="correlation" if correlation else "covariance",
        ),
    )


# ---------------------------------------------------------------------------
# factor_indices
# ---------------------------------------------------------------------------
_INDICES_SQL = """
    SELECT l.trade_date, l.factor_code, f.position, l.index_id, l.method,
           l.base_date, l.base_level, l.level, l.index_return,
           l.run_id::text AS run_id
      FROM mart.v_factor_index_level l
      JOIN mart.v_factor_current_run c
        ON c.model_id = l.model_id AND c.trade_date = l.trade_date
       AND c.run_id = l.run_id
      JOIN mart.v_factor_model f
        ON f.model_id = l.model_id AND f.factor_id = l.factor_id
     WHERE l.model_id = %(model_id)s
       AND l.trade_date BETWEEN %(start)s AND %(end)s
       AND (%(codes)s::text[] IS NULL OR l.factor_code = ANY(%(codes)s::text[]))
     ORDER BY l.trade_date, f.position, l.index_id
"""


@_served(guard=_guard_returns)
def factor_indices(
    *,
    dsn: str,
    start_date: str | date,
    end_date: str | date,
    model: Optional[str] = None,
    factors: Optional[list[str]] = None,
) -> Panel:
    """Factor-mimicking index levels and returns per session.

    Columns: ``trade_date``, ``factor_code``, ``position``, ``index_id``,
    ``method`` (``pure_factor`` in v1), ``base_date``, ``base_level``, ``level``,
    ``index_return``, ``run_id``. Only each session's current run.
    """
    import pyarrow as pa

    start, end = _range(start_date, end_date, "factor_indices")
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _resolve_model(cur, model)
        codes = _codes(m, factors)
        cur.execute(
            _INDICES_SQL,
            {"model_id": m["model_id"], "start": start, "end": end, "codes": codes},
        )
        rows = cur.fetchall()
    columns = [
        ("trade_date", pa.date32()),
        ("factor_code", pa.string()),
        ("position", pa.int32()),
        ("index_id", pa.int64()),
        ("method", pa.string()),
        ("base_date", pa.date32()),
        ("base_level", pa.float64()),
        ("level", pa.float64()),
        ("index_return", pa.float64()),
        ("run_id", pa.string()),
    ]
    notes = [] if rows else [f"no index levels stored between {start} and {end}"]
    return Panel(
        _from_rows(columns, rows),
        _provenance(
            "factor_indices",
            m,
            run_ids=[r["run_id"] for r in rows],
            notes=notes,
            args=_args(model=model, start_date=start, end_date=end, factors=codes),
            start_date=start.isoformat(),
            end_date=end.isoformat(),
        ),
    )


# ---------------------------------------------------------------------------
# factor_runs
# ---------------------------------------------------------------------------
_RUNS_SQL = """
    SELECT r.run_id::text AS run_id, r.model_name, r.model_version, r.run_type,
           r.date_from, r.date_to, r.status, r.fu_version, r.fu_git_sha,
           r.config_hash, r.row_counts::text AS row_counts, r.started_at,
           r.finished_at, r.loaded_at, r.superseded_at
      FROM mart.v_factor_run r
     WHERE (%(model_id)s::bigint IS NULL OR r.model_id = %(model_id)s)
       AND (%(since)s::date IS NULL OR r.date_to >= %(since)s)
     ORDER BY r.date_from, r.loaded_at, r.run_id
"""


@_served
def factor_runs(
    *, dsn: str, model: Optional[str] = None, since: Optional[str | date] = None
) -> Panel:
    """The runs fafnir has promoted, oldest first: ``run_id``, ``model_name``,
    ``model_version`` (both null for a descriptor-only run), ``run_type``,
    ``date_from``, ``date_to``, ``status`` (promoted or superseded),
    ``fu_version``, ``fu_git_sha``, ``config_hash``, ``row_counts`` (JSON text),
    ``started_at``, ``finished_at``, ``loaded_at``, ``superseded_at``.

    That is each run's code and configuration lineage. Its input lineage (the
    lineage block of every read fu made) is the operations tier's, in
    ``factor.run.inputs``: ``fafnir factor runs`` on the host.
    """
    import pyarrow as pa

    since_day = _parse_date(since, "since")
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _resolve_model(cur, model) if model else None
        cur.execute(
            _RUNS_SQL,
            {"model_id": None if m is None else m["model_id"], "since": since_day},
        )
        rows = cur.fetchall()
    ts = pa.timestamp("us", tz="UTC")
    columns = [
        ("run_id", pa.string()),
        ("model_name", pa.string()),
        ("model_version", pa.string()),
        ("run_type", pa.string()),
        ("date_from", pa.date32()),
        ("date_to", pa.date32()),
        ("status", pa.string()),
        ("fu_version", pa.string()),
        ("fu_git_sha", pa.string()),
        ("config_hash", pa.string()),
        ("row_counts", pa.string()),
        ("started_at", ts),
        ("finished_at", ts),
        ("loaded_at", ts),
        ("superseded_at", ts),
    ]
    return Panel(
        _from_rows(columns, rows),
        _provenance(
            "factor_runs",
            m,
            run_ids=[r["run_id"] for r in rows],
            notes=[
                "input lineage (the lineage block of each read fu made) is in "
                "factor.run.inputs, on the operations tier: `fafnir factor runs`"
            ],
            args=_args(model=model, since=since_day),
        ),
    )


# ---------------------------------------------------------------------------
# factor_diagnostics
# ---------------------------------------------------------------------------
_DIAGNOSTICS_SQL = """
    SELECT g.run_id::text AS run_id, g.trade_date, g.scope, g.name, g.factor_code,
           g.value, g.threshold, g.breached
      FROM mart.v_factor_diagnostic g
     WHERE g.model_id = %(model_id)s
       AND g.run_id = ANY(%(runs)s::uuid[])
       AND (%(day)s::date IS NULL OR g.trade_date = %(day)s OR g.trade_date IS NULL)
       AND (NOT %(breached)s OR g.breached)
     ORDER BY g.trade_date NULLS FIRST, g.scope, g.name, g.factor_code NULLS FIRST
"""

_CURRENT_ON_SQL = """
    SELECT run_id::text AS run_id FROM mart.v_factor_current_run
     WHERE model_id = %(model_id)s AND trade_date = %(day)s
"""

_RUN_STATUS_SQL = """
    SELECT status, model_name, model_version FROM mart.v_factor_run
     WHERE run_id = %(run)s::uuid
"""


@_served
def factor_diagnostics(
    *,
    dsn: str,
    model: Optional[str] = None,
    date: Optional[str | date] = None,
    run_id: Optional[str] = None,
    breached_only: bool = False,
) -> Panel:
    """Stored diagnostics (fu ADR 0008) and their breaches.

    With ``date``: the rows of the run current for that session, dated that day
    or whole-run. With ``run_id``: every row of that run. Columns: ``run_id``,
    ``trade_date`` (null for a whole-run statistic), ``scope``, ``name``,
    ``factor_code`` (null for a model-wide one), ``value`` (null where
    undefined), ``threshold`` and ``breached`` (false where no threshold applies).
    """
    import pyarrow as pa

    day = _parse_date(date, "date")
    if (day is None) == (run_id is None):
        raise DataSourceError("factor_diagnostics needs a date or a run id, not both")
    notes: list[str] = []
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _resolve_model(cur, model)
        if day is not None:
            cur.execute(_CURRENT_ON_SQL, {"model_id": m["model_id"], "day": day})
            runs = [r["run_id"] for r in cur.fetchall()]
            if not runs:
                notes.append(f"no run of the model is current for {day}")
        else:
            cur.execute(_RUN_STATUS_SQL, {"run": str(run_id)})
            found = cur.fetchone()
            if found is None:
                raise DataSourceError(f"no run {run_id} is stored")
            if (found["model_name"], found["model_version"]) != (
                m["name"],
                m["version"],
            ):
                raise DataSourceError(
                    f"run {run_id} is a run of "
                    f"{found['model_name']}@{found['model_version']}, not of "
                    f"{m['name']}@{m['version']}: name that model"
                )
            if found["status"] != "promoted":
                notes.append(f"run {run_id} is {found['status']}")
            runs = [str(run_id)]
        cur.execute(
            _DIAGNOSTICS_SQL,
            {
                "model_id": m["model_id"],
                "runs": runs,
                "day": day,
                "breached": bool(breached_only),
            },
        )
        rows = cur.fetchall()
    columns = [
        ("run_id", pa.string()),
        ("trade_date", pa.date32()),
        ("scope", pa.string()),
        ("name", pa.string()),
        ("factor_code", pa.string()),
        ("value", pa.float64()),
        ("threshold", pa.float64()),
        ("breached", pa.bool_()),
    ]
    breaches = sum(1 for r in rows if r["breached"])
    return Panel(
        _from_rows(columns, rows),
        _provenance(
            "factor_diagnostics",
            m,
            run_ids=runs,
            notes=notes,
            args=_args(
                model=model, date=day, run_id=run_id, breached_only=bool(breached_only)
            ),
            breaches=breaches,
        ),
    )


# ---------------------------------------------------------------------------
# The security-level panels: exposures, specific returns, raw descriptors
# ---------------------------------------------------------------------------
_CURRENT_SQL = """
    SELECT trade_date, run_id::text AS run_id FROM mart.v_factor_current_run
     WHERE model_id IS NOT DISTINCT FROM %(model_id)s
       AND trade_date BETWEEN %(start)s AND %(end)s
     ORDER BY trade_date
"""

_PARTITIONS_SQL = """
    SELECT path, run_id::text AS run_id, year, date_from, date_to, sha256
      FROM mart.v_factor_partition
     WHERE dataset = %(dataset)s
       AND model_id IS NOT DISTINCT FROM %(model_id)s
       AND date_to >= %(start)s AND date_from <= %(end)s
       AND run_id = ANY(%(runs)s::uuid[])
     ORDER BY date_from, path
"""

_RESTANDARDIZE_SQL = """
    SELECT g.trade_date, g.name, g.factor_code, g.value
      FROM mart.v_factor_diagnostic g
      JOIN mart.v_factor_current_run c
        ON c.model_id = g.model_id AND c.trade_date = g.trade_date
       AND c.run_id = g.run_id
     WHERE g.model_id = %(model_id)s AND g.scope = 'exposure'
       AND g.name = ANY(%(names)s)
       AND g.trade_date BETWEEN %(start)s AND %(end)s
"""


def _window(date_, start_date, end_date, read: str) -> tuple[date, date]:
    if date_ is not None:
        if start_date is not None or end_date is not None:
            raise DataSourceError(f"{read}: name a date, or a start and end, not both")
        day = _parse_date(date_, "date")
        return day, day
    return _range(start_date, end_date, read)


def _guard_panel(read: str):
    def guard(kwargs: dict) -> None:
        start, end = _window(
            kwargs.get("date"), kwargs.get("start_date"), kwargs.get("end_date"), read
        )
        ids = _ids(kwargs.get("security_ids"))
        n = len(ids) if ids is not None else _universe_estimate()
        _refuse_over_api(read, n * _sessions(start, end))

    return guard


def _read_store(
    cur,
    *,
    dataset: str,
    model_id: Optional[int],
    start: date,
    end: date,
    ids: Optional[list[int]],
    columns: Optional[list[str]] = None,
    files: Optional[list] = None,
):
    """The rows of the store's ``dataset`` files between ``start`` and ``end``,
    for ``ids`` (None: every security), from each session's current run only.
    Returns the table (sorted by security and date) and the current runs read.
    ``files``, if given, is extended with the registered files opened (their
    ``path``, ``run_id`` and ``sha256``)."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    cur.execute(_CURRENT_SQL, {"model_id": model_id, "start": start, "end": end})
    current = {r["trade_date"]: r["run_id"] for r in cur.fetchall()}
    if not current:
        return None, {}
    runs = sorted(set(current.values()))
    cur.execute(
        _PARTITIONS_SQL,
        {
            "dataset": dataset,
            "model_id": model_id,
            "start": start,
            "end": end,
            "runs": runs,
        },
    )
    parts = cur.fetchall()
    with_files = {p["run_id"] for p in parts}
    for run in runs:
        if run not in with_files:
            day = min(d for d, r in current.items() if r == run)
            raise DataSourceError(
                f"run {run} is current for {day} but no {dataset} file of it is "
                "registered: run `fafnir factor verify` on the host"
            )
    root = _open_root()
    filters = [("date", ">=", start), ("date", "<=", end)]
    if ids is not None:
        filters.append(("security_id", "in", ids))
    tables = []
    for p in parts:
        path = root / p["path"]
        if not path.is_file():
            raise DataSourceError(
                f"{p['path']} is registered but not in the store at {root}: run "
                "`fafnir factor verify --repair` on the host, or check "
                f"{STORE_ENV}"
            )
        table = pq.read_table(path, columns=columns, filters=filters)
        tables.append(table)
        if files is not None:
            files.append(
                {"path": p["path"], "run_id": p["run_id"], "sha256": p["sha256"]}
            )
    if not tables:
        return None, current
    table = pa.concat_tables(tables, promote_options="default")
    keep = pa.table(
        {
            "date": pa.array(list(current), type=pa.date32()),
            "run_id": pa.array(list(current.values()), type=pa.string()),
        }
    )
    table = table.join(keep, keys=["date", "run_id"], join_type="inner")
    table = table.sort_by([("security_id", "ascending"), ("date", "ascending")])
    return _nan_to_null(table), current


def _nan_to_null(table):
    """Missing as null: fu writes a missing float as NaN; a reader gets null, as
    every other read and JSON carry it."""
    import pyarrow as pa
    import pyarrow.compute as pc

    columns = []
    for field, column in zip(table.schema, table.columns):
        if pa.types.is_floating(field.type):
            column = pc.if_else(pc.is_nan(column), pa.scalar(None, field.type), column)
        columns.append(column)
    return pa.Table.from_arrays(columns, schema=table.schema)


def _imputed_bit(mask, i: int):
    import pyarrow as pa
    import pyarrow.compute as pc

    return pc.not_equal(pc.bit_wise_and(mask, pa.scalar(1 << i, pa.int32())), 0)


@_served(guard=_guard_panel("factor_exposures"))
def factor_exposures(
    *,
    dsn: str,
    model: Optional[str] = None,
    security_ids: Optional[list[int]] = None,
    date: Optional[str | date] = None,
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
    raw: bool = False,
) -> Panel:
    """Exposures per security and session, from the store (each session's current
    run only).

    Name ``security_ids`` over ``start_date``..``end_date``, or a ``date`` for a
    cross-section (with ``security_ids`` to narrow it). Columns: ``security_id``,
    ``date``, ``run_id``, ``in_estu``, ``covered``, ``industry_code``,
    ``industry_carried_back``, ``market_cap`` (contract version 2 files only),
    ``imputed`` (the bit mask, bit i the i-th style in position order), then per
    style in position order ``<style>`` (the final exposure the regression used),
    ``<style>__transformed`` (by the model's declared rule; null for an imputed
    value or an undeclared rule) and ``<style>__imputed``.

    ``raw`` reads the model-independent descriptors instead, their columns as
    stored (``knowledge_date``, ``estimated_fundamentals`` and ``run_id`` among
    them); ``model`` does not apply to them.
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    start, end = _window(date, start_date, end_date, "factor_exposures")
    ids = _ids(security_ids)
    if ids is None and date is None:
        raise DataSourceError(
            "factor_exposures: name securities, or a date for the whole cross-section"
        )
    args = _args(
        model=model,
        security_ids=ids,
        date=_parse_date(date, "date"),
        start_date=None if date is not None else start,
        end_date=None if date is not None else end,
        raw=bool(raw),
    )
    extra = {"start_date": start.isoformat(), "end_date": end.isoformat()}
    with _connect(dsn) as conn, conn.cursor() as cur:
        if raw:
            table, current = _read_store(
                cur, dataset="descriptor", model_id=None, start=start, end=end, ids=ids
            )
            notes = ["raw descriptors are model-independent; no model applies"]
            if table is None:
                notes.append(f"no descriptors stored between {start} and {end}")
                table = pa.table(
                    {
                        "security_id": pa.array([], pa.int64()),
                        "date": pa.array([], pa.date32()),
                    }
                )
            return Panel(
                table,
                _provenance(
                    "factor_exposures",
                    None,
                    run_ids=set(current.values()) if current else [],
                    notes=notes,
                    args=args,
                    dataset="descriptor",
                    **extra,
                ),
            )
        m = _resolve_model(cur, model)
        styles = m["styles"]
        table, current = _read_store(
            cur,
            dataset="exposure",
            model_id=m["model_id"],
            start=start,
            end=end,
            ids=ids,
        )
        rules = _declared_rules(m)
        recovered = [s for s in styles if rules.get(s) == "recovered"]
        constants: dict[tuple, float] = {}
        if table is not None and recovered:
            cur.execute(
                _RESTANDARDIZE_SQL,
                {
                    "model_id": m["model_id"],
                    "names": list(RESTANDARDIZE),
                    "start": start,
                    "end": end,
                },
            )
            for r in cur.fetchall():
                constants[(r["trade_date"], r["name"], r["factor_code"])] = r["value"]
    notes = _first_observed_notes(m, styles, start)
    undeclared = [s for s in styles if rules.get(s) is None]
    if undeclared:
        notes.append(
            "the model declares no transformed-value rule for "
            f"{', '.join(undeclared)} (config.artifact.transformed_rule, contract "
            "version 2): their __transformed columns are null"
        )
    if table is None:
        notes.append(f"no exposures stored between {start} and {end}")
        return Panel(
            _empty_exposures(styles),
            _provenance(
                "factor_exposures",
                m,
                run_ids=[],
                notes=notes,
                args=args,
                dataset="exposure",
                **extra,
            ),
        )
    out: dict[str, Any] = {}
    names = table.column_names
    for col in _ROW_COLUMNS:
        if col in names:
            out[col] = table.column(col)
    mask = table.column("imputed")
    dates = table.column("date").to_pylist()
    for i, style in enumerate(styles):
        final = pc.cast(table.column(style), pa.float64())
        imputed = _imputed_bit(mask, i)
        rule = rules.get(style)
        if rule == "stored":
            col = f"{style}__transformed"
            if col not in names:
                raise DataSourceError(
                    f"style {style} is declared stored but the exposure files have "
                    f"no {col} column"
                )
            transformed = pc.cast(table.column(col), pa.float64())
        elif rule == "equal":
            transformed = final
        elif rule == "recovered":
            transformed = _recover(style, final, dates, constants)
        else:
            transformed = pa.nulls(table.num_rows, pa.float64())
        transformed = pc.if_else(imputed, pa.scalar(None, pa.float64()), transformed)
        out[style] = final
        out[f"{style}__transformed"] = transformed
        out[f"{style}__imputed"] = imputed
    result = pa.table(out)
    return Panel(
        result,
        _provenance(
            "factor_exposures",
            m,
            run_ids=set(table.column("run_id").to_pylist()),
            notes=notes,
            args=args,
            dataset="exposure",
            transformed_rule={s: rules.get(s) for s in styles},
            **extra,
        ),
    )


def _declared_rules(m: dict) -> dict:
    """Each style's transformed-value rule, as the model declares it: its
    ``transformed_rule`` when it has one, else (contract version 1) its stored
    styles alone. Never inferred from the files."""
    artifact = (m["config"] or {}).get("artifact") or {}
    rule = artifact.get("transformed_rule")
    if isinstance(rule, dict):
        bad = sorted(s for s, r in rule.items() if r not in TRANSFORMED_RULES)
        if bad:
            raise DataSourceError(
                f"model {m['name']}@{m['version']}: style {bad[0]!r} has rule "
                f"{rule[bad[0]]!r}"
            )
        return {s: rule.get(s) for s in m["styles"]}
    stored = set(artifact.get("transformed_stored_for") or [])
    return {s: ("stored" if s in stored else None) for s in m["styles"]}


def _recover(style: str, final, dates: list, constants: dict):
    """``final x scale + shift``, with each row's date's constants."""
    import pyarrow as pa

    values = final.to_pylist()
    out = []
    for value, day in zip(values, dates):
        if value is None:
            out.append(None)
            continue
        shift = constants.get((day, "restandardize_shift", style))
        scale = constants.get((day, "restandardize_scale", style))
        if shift is None or scale is None:
            raise DataSourceError(
                f"no restandardize constants for {style} on {day}, which its "
                "transformed exposure is recovered from: run `fafnir factor verify` "
                "on the host"
            )
        out.append(value * scale + shift)
    return pa.array(out, type=pa.float64())


def _empty_exposures(styles: list[str]):
    import pyarrow as pa

    data = {
        "security_id": pa.array([], pa.int64()),
        "date": pa.array([], pa.date32()),
        "run_id": pa.array([], pa.string()),
    }
    for style in styles:
        data[style] = pa.array([], pa.float64())
        data[f"{style}__transformed"] = pa.array([], pa.float64())
        data[f"{style}__imputed"] = pa.array([], pa.bool_())
    return pa.table(data)


#: The relations ``factor_specific`` reads, as its lineage block names them.
_SPECIFIC_RELATIONS = (
    "mart.v_factor_model_config",
    "mart.v_factor_model",
    "mart.v_factor_def",
    "mart.v_factor_current_run",
    "mart.v_factor_partition",
    "mart.v_factor_run",
)

_SPECIFIC_RUNS_SQL = """
    SELECT run_id::text AS run_id, loaded_at, fu_version, config_hash
      FROM mart.v_factor_run
     WHERE run_id = ANY(%(runs)s::uuid[])
     ORDER BY run_id
"""


@_served(guard=_guard_panel("factor_specific"))
def factor_specific(
    *,
    dsn: str,
    security_ids: list[int],
    start_date: str | date,
    end_date: str | date,
    model: Optional[str] = None,
    delisted_only: bool = False,
) -> Panel:
    """Specific returns and specific risk per security and session, from the
    store (each session's current run only).

    Columns: ``security_id``, ``date``, ``run_id``, ``covered``, ``in_estu``,
    ``total_return``, ``return_imputed`` (an imputed delisting return),
    ``specific_return``, ``specific_risk`` (daily, from the EWMA or the
    structural fallback), ``specific_risk_structural`` and ``regression_weight``.
    ``delisted_only`` keeps only the rows whose ``return_imputed`` is true: fu's
    imputed delisting returns, the rows norn reads.

    The block is a provenance block (the model version, ``run_ids``, notes) that
    is also a run manifest's lineage block (fafnir#396): ``relations`` names the
    views read, and ``sources`` has one entry per fu run the rows came from
    (relation ``factor.run``, its ``run_id``, ``latest_loaded_at`` its load,
    ``fu_version``, ``config_hash`` and the store ``files`` opened, each with its
    registered SHA-256). ``max_ingestion_run_id`` is null: a factor load records
    the fu run, not an ingestion run. ``fu_run_id`` is the run when the rows came
    from exactly one; with more, ``run_ids`` lists them and ``fu_run_id`` is
    absent.
    """
    start, end = _range(start_date, end_date, "factor_specific")
    ids = _ids(security_ids)
    if ids is None:
        raise DataSourceError("factor_specific: name the securities")
    files: list[dict] = []
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _resolve_model(cur, model)
        table, _ = _read_store(
            cur,
            dataset="exposure",
            model_id=m["model_id"],
            start=start,
            end=end,
            ids=ids,
            columns=list(_SPECIFIC_COLUMNS),
            files=files,
        )
        notes = []
        if table is None:
            notes.append(f"no exposures stored between {start} and {end}")
            table = _empty_specific()
        else:
            table = table.select(list(_SPECIFIC_COLUMNS))
        if delisted_only:
            import pyarrow.compute as pc

            table = table.filter(pc.fill_null(table.column("return_imputed"), False))
        run_ids = sorted(set(table.column("run_id").to_pylist()) - {None})
        runs = []
        if run_ids:
            cur.execute(_SPECIFIC_RUNS_SQL, {"runs": run_ids})
            runs = cur.fetchall()
    sources = [
        {
            "relation": "factor.run",
            "max_ingestion_run_id": None,
            "latest_loaded_at": (
                None if r["loaded_at"] is None else r["loaded_at"].isoformat()
            ),
            "run_id": r["run_id"],
            "fu_version": r["fu_version"],
            "config_hash": r["config_hash"],
            "files": sorted(
                (
                    {"path": f["path"], "sha256": f["sha256"]}
                    for f in files
                    if f["run_id"] == r["run_id"]
                ),
                key=lambda f: f["path"],
            ),
        }
        for r in runs
    ]
    extra = {"fu_run_id": run_ids[0]} if len(run_ids) == 1 else {}
    return Panel(
        table,
        _provenance(
            "factor_specific",
            m,
            run_ids=run_ids,
            notes=notes,
            args=_args(
                model=model,
                security_ids=ids,
                start_date=start,
                end_date=end,
                delisted_only=bool(delisted_only),
            ),
            start_date=start.isoformat(),
            end_date=end.isoformat(),
            relations=list(_SPECIFIC_RELATIONS),
            sources=sources,
            **extra,
        ),
    )


def _empty_specific():
    import pyarrow as pa

    kinds = {
        "security_id": pa.int64(),
        "date": pa.date32(),
        "run_id": pa.string(),
        "covered": pa.bool_(),
        "in_estu": pa.bool_(),
        "total_return": pa.float64(),
        "return_imputed": pa.bool_(),
        "specific_return": pa.float64(),
        "specific_risk": pa.float64(),
        "specific_risk_structural": pa.bool_(),
        "regression_weight": pa.float64(),
    }
    return pa.table({c: pa.array([], kinds[c]) for c in _SPECIFIC_COLUMNS})


#: The reads by name, for ``duk factor`` and the MCP tools.
READS = {
    "models": factor_models,
    "exposures": factor_exposures,
    "returns": factor_returns,
    "specific": factor_specific,
    "covariance": factor_covariance,
    "indices": factor_indices,
    "runs": factor_runs,
    "diagnostics": factor_diagnostics,
}
