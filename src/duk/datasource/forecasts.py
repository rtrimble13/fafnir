"""
The duk forecast API (fafnir ADRs 0040, 0044; VM-A9).

Reads of what ``fafnir forecast load`` stored from norn's runs: the registry (model
versions and their series), the run records, accuracy aggregates and diagnostics
from the ``forecast`` schema's ``mart`` views; the realized set, security
volatility, VaR and expected returns from the store's Parquet files (``FAFNIR_FORECAST_STORE``, else
``[forecast] store_dir``), each origin's designated run only, with horizons derived
on read (:mod:`duk.datasource.forecast_horizons`). Each read returns a
:class:`~duk.datasource.base.Panel`: an Arrow table, and a **provenance** block
naming the model version, what was asked, the runs the rows came from, the as-of
and provenance rules applied, and notes on what the rows cannot say.

The rules every read follows (ADR 0040, ADR 0044 §2):

- **Which model and method.** ``--model NAME[@VERSION][:METHOD]``. Without a
  version, the production version; without a method, the version's one active
  challenger for the target and level, else its benchmark (said in a note); several
  active challengers are refused, named. A draft's candidate series is read only by
  naming it.
- **As of** (ADR 0040 §5) is on the origin axis: nothing whose content depends on a
  session after D. For accuracy, only rows with ``complete_through ≤ D``.
- **Provenance** ``live|backfilled|any`` (default ``any``); it is always a column,
  so an ``any`` read shows which rows are live, and live and backfilled accuracy are
  never pooled.
- **Refusals rather than empty frames** (ADR 0044 §6). A read with nothing to
  return raises :class:`~duk.datasource.base.DataSourceError` saying why: an
  unknown model, version, method or series (with the nearest names), no production
  version, an as-of date before the first row, ``live`` before the first live row.

Every number is a floating-point estimate: these reads have no ``--exact``.
Missing is null, never NaN.
"""

from __future__ import annotations

import difflib
import json
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from duk.datasource import forecast_horizons as _horizons
from duk.datasource.base import DataSourceError, Panel
from duk.datasource.db import _connect, _parse_date, _served

#: Said by every read's provenance, and by every command's help.
ESTIMATES = (
    "floating-point estimates of a statistical model: there is no exact decimal "
    "form, so these reads have no --exact"
)
#: ``--provenance``'s values; ``any`` is the default (ADR 0044 §2).
PROVENANCES = ("live", "backfilled", "any")
#: ``--level``'s values.
LEVELS = ("security", "aggregate", "asset_class")
#: Said where as-of applies (ADR 0040 §6).
AS_OF_NOTE = (
    "as of is on the origin axis: what a forecaster could have known at the close "
    "of D, not what fafnir held on D; a backfilled origin can change when a later "
    "backfill is designated (pin --run to reproduce a read)"
)
#: The lineage columns that end every forecast row (ADR 0044 §3).
LINEAGE = (
    "run_id",
    "model_name",
    "model_version",
    "config_hash",
    "method",
    "provenance",
)


# ---------------------------------------------------------------------------
# Models and methods
# ---------------------------------------------------------------------------
_MODELS_SQL = """
    SELECT DISTINCT model_id, model_name, model_version, model_family, model_status,
           config_hash, start_date, config, published_at, promoted_at
      FROM mart.v_forecast_model
     ORDER BY model_name, model_version
"""

_MODEL_SERIES_SQL = """
    SELECT m.position, m.series_id, m.series_code, m.series_name, m.target, m.level,
           m.method, m.unit, m.horizons, m.stored_horizons, m.cadence, m.role,
           m.series_status, s.benchmark_code
      FROM mart.v_forecast_model m
      JOIN mart.v_forecast_series s ON s.series_id = m.series_id
     WHERE m.model_id = %(model_id)s
     ORDER BY m.position
"""


def _parse_model(
    spec: Optional[str],
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """``NAME[@VERSION][:METHOD]`` as (name, version, method); all None for None."""
    if spec is None or not str(spec).strip():
        return None, None, None
    text = str(spec).strip()
    method = None
    if ":" in text:
        text, method = text.split(":", 1)
        if not method:
            raise DataSourceError(f"model {spec!r}: write NAME[@VERSION][:METHOD]")
    if "@" in text:
        name, version = text.split("@", 1)
        if not name or not version:
            raise DataSourceError(f"model {spec!r}: write NAME[@VERSION][:METHOD]")
        return name, version, method
    if not text:
        raise DataSourceError(f"model {spec!r}: write NAME[@VERSION][:METHOD]")
    return text, None, method


def _nearest(word: str, choices: Sequence[str], what: str = "model") -> str:
    near = difflib.get_close_matches(word, list(choices), n=3, cutoff=0.5)
    shown = near or sorted(choices)[:5]
    label = "nearest" if near else "known"
    return f"{label}: {', '.join(shown)}" if shown else f"no {what} is registered"


def _resolve_model(cur, spec: Optional[str]) -> dict:
    """The model version ``spec`` names (None: the one production version), with
    its series in position order and the method named, if any."""
    name, version, method = _parse_model(spec)
    cur.execute(_MODELS_SQL)
    rows = cur.fetchall()
    labels = [f"{r['model_name']}@{r['model_version']}" for r in rows]
    if name is None:
        production = [r for r in rows if r["model_status"] == "production"]
        if not production:
            raise DataSourceError(
                "no forecast model version is in production: name one with --model "
                f"NAME@VERSION ({_nearest('', labels)})"
            )
        if len(production) > 1:
            names = ", ".join(sorted({r["model_name"] for r in production}))
            raise DataSourceError(
                f"several forecast models have a production version ({names}): name "
                "one with --model NAME"
            )
        chosen = production[0]
    else:
        same = [r for r in rows if r["model_name"] == name]
        if not same:
            raise DataSourceError(
                f"unknown forecast model {name!r} "
                f"({_nearest(name, sorted({r['model_name'] for r in rows}))})"
            )
        if version is None:
            production = [r for r in same if r["model_status"] == "production"]
            if not production:
                versions = ", ".join(f"{name}@{r['model_version']}" for r in same)
                raise DataSourceError(
                    f"forecast model {name!r} has no production version: name one "
                    f"({versions})"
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
    cur.execute(_MODEL_SERIES_SQL, {"model_id": chosen["model_id"]})
    series = cur.fetchall()
    if method is not None and method not in {s["method"] for s in series}:
        methods = sorted({s["method"] for s in series})
        raise DataSourceError(
            f"{chosen['model_name']}@{chosen['model_version']} has no {method!r} "
            f"series ({_nearest(method, methods, 'method')})"
        )
    return {
        "model_id": int(chosen["model_id"]),
        "name": chosen["model_name"],
        "version": chosen["model_version"],
        "status": chosen["model_status"],
        "family": chosen["model_family"],
        "config_hash": chosen["config_hash"],
        "start_date": chosen["start_date"],
        "config": chosen["config"] or {},
        "series": series,
        "method": method,
    }


def _choose_series(
    m: dict,
    *,
    target: Optional[str] = None,
    level: Optional[str] = None,
    targets: Optional[Sequence[str]] = None,
) -> tuple[dict, list[str]]:
    """The series a value read serves for ``m`` (ADR 0044 §2), and its notes.

    Among the version's series for the target (or any of ``targets``) and level:
    those of ``m["method"]`` when named; else the one ``active`` challenger; else
    the benchmark, with a note; several active challengers are refused, listed. A
    ``candidate`` series is served only when its method is named."""
    wanted = set(targets or ([target] if target else []))
    pool = [
        s
        for s in m["series"]
        if (not wanted or s["target"] in wanted)
        and (level is None or s["level"] == level)
    ]
    what = "/".join(sorted(wanted)) or "any target"
    where = f"{m['name']}@{m['version']}"
    if not pool:
        raise DataSourceError(
            f"{where} has no series for {what} at level {level or 'any'}"
        )
    if m["method"] is not None:
        named = [s for s in pool if s["method"] == m["method"]]
        if not named:
            raise DataSourceError(
                f"{where} has no {m['method']!r} series for {what} at level "
                f"{level or 'any'}"
            )
        if len(named) > 1:
            raise DataSourceError(
                f"{where} has several {m['method']!r} series for {what}: "
                + ", ".join(s["series_code"] for s in named)
            )
        notes = []
        if named[0]["series_status"] == "candidate":
            notes.append(f"{named[0]['series_code']} is a candidate series")
        return named[0], notes
    active = [
        s for s in pool if s["role"] == "challenger" and s["series_status"] == "active"
    ]
    if len(active) == 1:
        return active[0], []
    if len(active) > 1:
        raise DataSourceError(
            f"{where} has several active challengers for {what}: "
            + ", ".join(f"{s['series_code']} (:{s['method']})" for s in active)
            + "; name one with --model NAME@VERSION:METHOD"
        )
    bench = [s for s in pool if s["role"] == "benchmark"]
    if len(bench) != 1:
        raise DataSourceError(
            f"{where} has no active challenger and "
            + (
                "no benchmark"
                if not bench
                else "several benchmarks ("
                + ", ".join(f"{s['series_code']}, :{s['method']}" for s in bench)
                + ")"
            )
            + f" for {what}; name a method with --model NAME@VERSION:METHOD"
        )
    return bench[0], [
        f"no active challenger for {what}: serving the benchmark "
        f"{bench[0]['series_code']} (:{bench[0]['method']})"
    ]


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
        "method": m.get("method"),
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
    """A read's provenance block (the ``duk factor`` pattern): the model version,
    what was asked, the rules applied, the runs the rows came from, notes."""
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


def _args(**kwargs) -> dict:
    out = {}
    for key, value in kwargs.items():
        out[key] = value.isoformat() if isinstance(value, date) else value
    return out


def _provenance_rule(provenance: Optional[str]) -> str:
    value = (provenance or "any").strip().lower()
    if value not in PROVENANCES:
        raise DataSourceError(
            f"provenance {provenance!r}: one of {', '.join(PROVENANCES)}"
        )
    return value


def _list(values) -> Optional[list]:
    if values is None:
        return None
    if isinstance(values, (str, int, float)):
        values = [values]
    out = []
    for v in values:
        if isinstance(v, str):
            out.extend(x.strip() for x in v.split(",") if x.strip())
        else:
            out.append(v)
    return out or None


def _json_text(value) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, default=str)


def _from_rows(columns: list[tuple[str, Any]], rows: list[dict]):
    import pyarrow as pa

    return pa.table(
        {name: pa.array([r[name] for r in rows], type=kind) for name, kind in columns},
        schema=pa.schema(columns),
    )


def _lineage_columns():
    import pyarrow as pa

    return [(c, pa.string()) for c in LINEAGE]


# ---------------------------------------------------------------------------
# forecast_models
# ---------------------------------------------------------------------------
_REGISTRY_SQL = """
    SELECT m.model_id, m.model_name, m.model_version, m.model_family,
           m.model_status AS status, m.config_hash, m.config, m.start_date,
           m.published_at, m.promoted_at, m.series_code, m.method, m.role, m.position
      FROM mart.v_forecast_model m
     WHERE (%(name)s::text IS NULL OR m.model_name = %(name)s)
       AND (%(version)s::text IS NULL OR m.model_version = %(version)s)
       AND (%(status)s::text IS NULL OR m.model_status = %(status)s)
     ORDER BY m.model_name, m.model_version, m.position NULLS FIRST
"""


@_served
def forecast_models(
    *, dsn: str, model: Optional[str] = None, status: Optional[str] = None
) -> Panel:
    """The registry: each forecast model version and its series in position order.

    One row per version and series: ``model_name``, ``model_version``,
    ``model_family``, ``status`` (draft, published, production, superseded),
    ``config_hash``, ``config`` (the configuration as published, JSON text),
    ``start_date``, ``published_at``, ``promoted_at``, ``series_code``, ``method``,
    ``role`` (benchmark or challenger), ``position``. ``model`` NAME lists that
    model's versions, NAME@VERSION one version; ``status`` filters.
    """
    import pyarrow as pa

    name, version, method = _parse_model(model)
    if method is not None:
        raise DataSourceError("forecast_models takes NAME[@VERSION], not a method")
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(_REGISTRY_SQL, {"name": name, "version": version, "status": status})
        rows = cur.fetchall()
    if not rows:
        raise DataSourceError(
            "no forecast model version matches"
            + (f" {model}" if model else "")
            + (f" with status {status}" if status else "")
            + ": `duk forecast models` lists them"
        )
    for r in rows:
        r["config"] = _json_text(r["config"])
    ts = pa.timestamp("us", tz="UTC")
    columns = [
        ("model_name", pa.string()),
        ("model_version", pa.string()),
        ("model_family", pa.string()),
        ("status", pa.string()),
        ("config_hash", pa.string()),
        ("config", pa.string()),
        ("start_date", pa.date32()),
        ("published_at", ts),
        ("promoted_at", ts),
        ("series_code", pa.string()),
        ("method", pa.string()),
        ("role", pa.string()),
        ("position", pa.int32()),
    ]
    return Panel(
        _from_rows(columns, rows),
        _provenance(
            "forecast_models",
            None,
            run_ids=[],
            notes=[],
            args=_args(model=model, status=status),
        ),
    )


# ---------------------------------------------------------------------------
# forecast_series
# ---------------------------------------------------------------------------
_SERIES_SQL = """
    SELECT s.series_id, s.code AS series_code, s.name, s.target, s.level, s.method,
           s.unit, s.horizons, s.stored_horizons, s.cadence, s.benchmark_code,
           s.status, s.fu_model_ref, s.first_origin
      FROM mart.v_forecast_series s
     WHERE (%(status)s::text IS NULL OR s.status = %(status)s)
       AND (%(target)s::text IS NULL OR s.target = %(target)s)
     ORDER BY s.code
"""


@_served
def forecast_series(
    *,
    dsn: str,
    model: Optional[str] = None,
    status: Optional[str] = None,
    target: Optional[str] = None,
) -> Panel:
    """Series definitions: ``series_code``, ``name``, ``target``, ``level``,
    ``method``, ``unit``, ``horizons`` and ``stored_horizons`` (sessions, as text
    lists), ``cadence``, ``role`` (with ``model``: benchmark or challenger in that
    version; null without), ``benchmark_code``, ``status`` (the series' lifecycle:
    candidate, active, deprecated, retired), ``fu_model_ref``, ``first_origin``.
    With ``model``, that version's series in position order."""
    import pyarrow as pa

    m = None
    with _connect(dsn) as conn, conn.cursor() as cur:
        if model:
            m = _resolve_model(cur, model)
        cur.execute(_SERIES_SQL, {"status": status, "target": target})
        rows = cur.fetchall()
    if m is not None:
        role = {s["series_id"]: s for s in m["series"]}
        rows = sorted(
            (r for r in rows if r["series_id"] in role),
            key=lambda r: role[r["series_id"]]["position"],
        )
        if m["method"]:
            rows = [r for r in rows if r["method"] == m["method"]]
        for r in rows:
            r["role"] = role[r["series_id"]]["role"]
    else:
        for r in rows:
            r["role"] = None
    if not rows:
        raise DataSourceError(
            "no forecast series matches"
            + (f" in {model}" if model else "")
            + (f" with status {status}" if status else "")
            + (f" for target {target}" if target else "")
        )
    for r in rows:
        for col in ("horizons", "stored_horizons"):
            r[col] = None if r[col] is None else ",".join(str(int(h)) for h in r[col])
    columns = [
        ("series_code", pa.string()),
        ("name", pa.string()),
        ("target", pa.string()),
        ("level", pa.string()),
        ("method", pa.string()),
        ("unit", pa.string()),
        ("horizons", pa.string()),
        ("stored_horizons", pa.string()),
        ("cadence", pa.string()),
        ("role", pa.string()),
        ("benchmark_code", pa.string()),
        ("status", pa.string()),
        ("fu_model_ref", pa.string()),
        ("first_origin", pa.date32()),
    ]
    return Panel(
        _from_rows(columns, rows),
        _provenance(
            "forecast_series",
            m,
            run_ids=[],
            notes=[],
            args=_args(model=model, status=status, target=target),
        ),
    )


# ---------------------------------------------------------------------------
# forecast_runs
# ---------------------------------------------------------------------------
_RUNS_SQL = """
    SELECT r.run_id::text AS run_id, r.model_name, r.model_version, r.run_type,
           r.claimed_provenance, r.provenance, r.date_from, r.date_to,
           r.norn_version, r.norn_git_sha, r.arch_version, r.config_hash,
           r.row_counts, r.status, r.loaded_at
      FROM mart.v_forecast_run r
     WHERE (%(model_id)s::bigint IS NULL OR r.model_id = %(model_id)s)
       AND (%(since)s::date IS NULL OR r.date_to >= %(since)s)
     ORDER BY r.date_from, r.loaded_at, r.run_id
"""


@_served
def forecast_runs(
    *, dsn: str, model: Optional[str] = None, since: Optional[str | date] = None
) -> Panel:
    """The runs fafnir has loaded, oldest first: ``run_id``, ``model_name``,
    ``model_version`` (null for a realized-set run), ``run_type``,
    ``claimed_provenance`` (norn's claim), ``provenance`` (the loader's decision),
    ``date_from``, ``date_to``, ``norn_version``, ``norn_git_sha``,
    ``arch_version``, ``config_hash``, ``row_counts`` (JSON text), ``status``
    (promoted or superseded), ``loaded_at``."""
    import pyarrow as pa

    since_day = _parse_date(since, "since")
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _resolve_model(cur, model) if model else None
        cur.execute(
            _RUNS_SQL,
            {"model_id": None if m is None else m["model_id"], "since": since_day},
        )
        rows = cur.fetchall()
    if not rows:
        raise DataSourceError(
            "no forecast run is loaded"
            + (f" for {m['name']}@{m['version']}" if m else "")
            + (f" ending on or after {since_day}" if since_day else "")
        )
    for r in rows:
        r["row_counts"] = _json_text(r["row_counts"])
    columns = [
        ("run_id", pa.string()),
        ("model_name", pa.string()),
        ("model_version", pa.string()),
        ("run_type", pa.string()),
        ("claimed_provenance", pa.string()),
        ("provenance", pa.string()),
        ("date_from", pa.date32()),
        ("date_to", pa.date32()),
        ("norn_version", pa.string()),
        ("norn_git_sha", pa.string()),
        ("arch_version", pa.string()),
        ("config_hash", pa.string()),
        ("row_counts", pa.string()),
        ("status", pa.string()),
        ("loaded_at", pa.timestamp("us", tz="UTC")),
    ]
    return Panel(
        _from_rows(columns, rows),
        _provenance(
            "forecast_runs",
            m,
            run_ids=[r["run_id"] for r in rows],
            notes=[
                "input lineage (the lineage block of each read norn made) is in "
                "forecast.run.manifest, on the operations tier: `fafnir forecast runs`"
            ],
            args=_args(model=model, since=since_day),
        ),
    )


# ---------------------------------------------------------------------------
# forecast_accuracy
# ---------------------------------------------------------------------------
_ACCURACY_SQL = """
    SELECT a.series_code, NULL::text AS benchmark_code, a.horizon_sessions, a.level,
           a.entity_code, a.slice, a.origin_month, a.measure, a.value, a.n,
           a.n_pending, a.n_refused, a.n_flagged_input, a.complete_through,
           a.run_id::text AS run_id, a.model_name, a.model_version, a.provenance,
           s.method
      FROM mart.v_forecast_accuracy a
      JOIN mart.v_forecast_series s ON s.series_id = a.series_id
     WHERE a.model_id = %(model_id)s
       AND (%(series)s::text[] IS NULL OR a.series_code = ANY(%(series)s))
       AND (%(method)s::text IS NULL OR s.method = %(method)s)
       AND (%(horizons)s::int[] IS NULL OR a.horizon_sessions = ANY(%(horizons)s))
       AND (%(level)s::text IS NULL OR a.level = %(level)s)
       AND (%(entity)s::text IS NULL OR a.entity_code = %(entity)s)
       AND (%(slice)s::text IS NULL OR a.slice = %(slice)s)
       AND (%(start)s::date IS NULL OR a.origin_month >= %(start)s)
       AND (%(end)s::date IS NULL OR a.origin_month <= %(end)s)
     ORDER BY a.series_code, a.horizon_sessions, a.level, a.entity_code NULLS FIRST,
              a.slice, a.origin_month, a.measure, a.provenance
"""


def _month(value, name: str) -> Optional[date]:
    """``YYYY-MM`` (or a date) as the first of its month."""
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value.replace(day=1)
    text = str(value).strip()
    try:
        if len(text) == 7:
            return datetime.strptime(text, "%Y-%m").date()
        return _parse_date(text, name).replace(day=1)
    except ValueError as exc:
        raise DataSourceError(f"{name} {value!r}: write YYYY-MM") from exc


@_served
def forecast_accuracy(
    *,
    dsn: str,
    model: Optional[str] = None,
    series: Optional[Sequence[str]] = None,
    horizon=None,
    level: Optional[str] = None,
    entity: Optional[str] = None,
    slice: Optional[str] = None,  # noqa: A002 - the column's name
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
    as_of: Optional[str | date] = None,
    provenance: Optional[str] = None,
) -> Panel:
    """Accuracy aggregates of a model version's series (norn ADR 0007): one row per
    series, horizon, level, entity, slice, origin month, measure and provenance.

    Columns: ``series_code``, ``benchmark_code``, ``horizon_sessions``, ``level``,
    ``entity_code``, ``slice``, ``origin_month``, ``measure``, ``value``, ``n``,
    ``n_pending``, ``n_refused``, ``n_flagged_input``, ``complete_through``, then
    the lineage columns. Live and backfilled are always separate rows; ``any`` is
    every row. ``start_date``/``end_date`` are months (YYYY-MM); ``as_of`` keeps
    rows with ``complete_through ≤ D`` (ADR 0040 §5). ``:METHOD`` in ``model``
    keeps that method's series.
    """
    import pyarrow as pa

    rule = _provenance_rule(provenance)
    as_of_day = _parse_date(as_of, "as_of")
    start, end = _month(start_date, "start_date"), _month(end_date, "end_date")
    horizons = [int(h) for h in _list(horizon) or []] or None
    series = _list(series)
    if level is not None and level not in LEVELS:
        raise DataSourceError(f"level {level!r}: one of {', '.join(LEVELS)}")
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _resolve_model(cur, model)
        known = {s["series_code"] for s in m["series"]}
        unknown = [c for c in series or [] if c not in known]
        if unknown:
            raise DataSourceError(
                f"{m['name']}@{m['version']} has no series {', '.join(unknown)} "
                f"({_nearest(unknown[0], sorted(known), 'series')})"
            )
        cur.execute(
            _ACCURACY_SQL,
            {
                "model_id": m["model_id"],
                "series": series,
                "method": m["method"],
                "horizons": horizons,
                "level": level,
                "entity": entity,
                "slice": slice,
                "start": start,
                "end": end,
            },
        )
        rows = cur.fetchall()
    where = f"{m['name']}@{m['version']}"
    if not rows:
        raise DataSourceError(
            f"no accuracy row of {where} matches: no score run of it is loaded for "
            "those series, horizons, levels and months"
        )
    notes: list[str] = []
    if as_of_day is not None:
        first = min(r["complete_through"] for r in rows)
        rows = [r for r in rows if r["complete_through"] <= as_of_day]
        if not rows:
            raise DataSourceError(
                f"as of {as_of_day} no accuracy row of {where} is complete: the "
                f"first is complete through {first}"
            )
        notes.append(
            f"as of {as_of_day}: only rows complete through that day ({AS_OF_NOTE})"
        )
    if rule != "any":
        kept = [r for r in rows if r["provenance"] == rule]
        if not kept:
            raise DataSourceError(
                f"no {rule} accuracy row of {where} matches"
                + (
                    ": there is none before the first live night"
                    if rule == "live"
                    else ""
                )
            )
        rows = kept
    benchmarks = {s["series_code"]: s["benchmark_code"] for s in m["series"]}
    for r in rows:
        r["benchmark_code"] = benchmarks.get(r["series_code"])
        r["config_hash"] = m["config_hash"]
    pending = sum(r["n_pending"] for r in rows)
    if pending:
        notes.append(
            f"{pending} targets are pending (a delisting whose imputed return fu "
            "has not delivered): counted in n_pending, never scored without it"
        )
    columns = [
        ("series_code", pa.string()),
        ("benchmark_code", pa.string()),
        ("horizon_sessions", pa.int32()),
        ("level", pa.string()),
        ("entity_code", pa.string()),
        ("slice", pa.string()),
        ("origin_month", pa.date32()),
        ("measure", pa.string()),
        ("value", pa.float64()),
        ("n", pa.int64()),
        ("n_pending", pa.int64()),
        ("n_refused", pa.int64()),
        ("n_flagged_input", pa.int64()),
        ("complete_through", pa.date32()),
        *_lineage_columns(),
    ]
    return Panel(
        _from_rows(columns, rows),
        _provenance(
            "forecast_accuracy",
            m,
            run_ids=[r["run_id"] for r in rows],
            notes=notes,
            args=_args(
                model=model,
                series=series,
                horizon=horizons,
                level=level,
                entity=entity,
                slice=slice,
                start_date=start,
                end_date=end,
                as_of=as_of_day,
                provenance=rule,
            ),
            as_of=as_of_day.isoformat() if as_of_day else None,
            provenance_rule=rule,
        ),
    )


# ---------------------------------------------------------------------------
# forecast_diagnostics
# ---------------------------------------------------------------------------
_DIAGNOSTICS_SQL = """
    SELECT d.origin_date, d.series_code, d.scope, d.name, d.entity_code, d.value,
           d.threshold, d.breached, d.run_id::text AS run_id, r.model_name,
           r.model_version, r.config_hash, s.method, r.provenance
      FROM mart.v_forecast_diagnostic d
      JOIN mart.v_forecast_run r ON r.run_id = d.run_id
      LEFT JOIN mart.v_forecast_series s ON s.series_id = d.series_id
     WHERE d.model_id = %(model_id)s
       AND (%(run)s::uuid IS NULL OR d.run_id = %(run)s::uuid)
       AND (%(run)s::uuid IS NOT NULL OR r.status = 'promoted')
       AND (%(method)s::text IS NULL OR s.method = %(method)s)
       AND (%(scope)s::text IS NULL OR d.scope = %(scope)s)
       AND (%(start)s::date IS NULL OR d.origin_date >= %(start)s
            OR d.origin_date IS NULL)
       AND (%(end)s::date IS NULL OR d.origin_date <= %(end)s
            OR d.origin_date IS NULL)
       AND (NOT %(breached)s OR d.breached)
     ORDER BY d.origin_date NULLS FIRST, d.series_code NULLS FIRST, d.scope, d.name,
              d.entity_code NULLS FIRST, d.run_id
"""

#: ``--scope``'s values (norn ADR 0007): a fit, an evaluation, an output.
SCOPES = ("fit", "evaluation", "output")


@_served
def forecast_diagnostics(
    *,
    dsn: str,
    model: Optional[str] = None,
    date: Optional[str | date] = None,  # noqa: F811 - the flag's name
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
    scope: Optional[str] = None,
    breached_only: bool = False,
    run_id: Optional[str] = None,
) -> Panel:
    """Stored diagnostics of a model version's runs and their thresholds.

    Columns: ``origin_date`` (null for a whole-run statistic), ``series_code``,
    ``scope`` (fit, evaluation, output), ``name``, ``entity_code``, ``value``,
    ``threshold``, ``breached``, then the lineage columns. The promoted runs'
    rows, or ``run_id``'s whatever its status. A breach is reported, never undoes a
    load (ADR 0042 §7)."""
    import pyarrow as pa

    day = _parse_date(date, "date")
    start = _parse_date(start_date, "start_date")
    end = _parse_date(end_date, "end_date")
    if day is not None and (start or end):
        raise DataSourceError("forecast_diagnostics takes a date or a range, not both")
    if day is not None:
        start = end = day
    if scope is not None and scope not in SCOPES:
        raise DataSourceError(f"scope {scope!r}: one of {', '.join(SCOPES)}")
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _resolve_model(cur, model)
        cur.execute(
            _DIAGNOSTICS_SQL,
            {
                "model_id": m["model_id"],
                "run": run_id,
                "method": m["method"],
                "scope": scope,
                "start": start,
                "end": end,
                "breached": bool(breached_only),
            },
        )
        rows = cur.fetchall()
    where = f"{m['name']}@{m['version']}"
    if not rows:
        raise DataSourceError(
            f"no diagnostic of {where} matches"
            + (" (breached only)" if breached_only else "")
            + (f" in run {run_id}" if run_id else "")
            + ": `duk forecast runs` lists its runs"
        )
    columns = [
        ("origin_date", pa.date32()),
        ("series_code", pa.string()),
        ("scope", pa.string()),
        ("name", pa.string()),
        ("entity_code", pa.string()),
        ("value", pa.float64()),
        ("threshold", pa.float64()),
        ("breached", pa.bool_()),
        *_lineage_columns(),
    ]
    return Panel(
        _from_rows(columns, rows),
        _provenance(
            "forecast_diagnostics",
            m,
            run_ids=[r["run_id"] for r in rows],
            notes=[],
            args=_args(
                model=model,
                date=day,
                start_date=start,
                end_date=end,
                scope=scope,
                breached_only=bool(breached_only),
                run_id=run_id,
            ),
            breaches=sum(1 for r in rows if r["breached"]),
        ),
    )


# ---------------------------------------------------------------------------
# The store and the designated rows: forecast_realized, forecast_vol, forecast_var
# ---------------------------------------------------------------------------
#: The environment variable that names the forecast store on the reading host.
STORE_ENV = "FAFNIR_FORECAST_STORE"
#: Sessions in a year: what ``volatility_ann`` and ``--annualize`` scale by.
ANNUAL_SESSIONS = 252
#: ``forecast_vol``'s horizons when none are named (ADR 0044 §2).
DEFAULT_VOL_HORIZONS = (1, 21, 63, 252)
#: The aggregates or asset classes the size guard counts when none are named.
ENTITY_ESTIMATE = 50
#: ``forecast_var``'s confidence levels, and the tail probability of each.
CONFIDENCES = {0.95: 0.05, 0.99: 0.01}
#: ``forecast_returns``' horizons, for the API's size guard: norn's return models
#: serve these four at month-ends (its ADR 0003).
RETURN_HORIZONS = (21, 63, 126, 252)
#: ``flags`` bit 0: the row rests on a fallback (the manifest's ``flag_bits``).
FALLBACK_FLAG = 1
#: The standardized distribution of each method's VaR and ES. A row served from
#: the EWMA state, and every fallback row, is Normal (norn methodology §6.11).
DISTRIBUTIONS = {"ewma": "normal", "garch_t": "student_t", "gjr_skewt": "skew_t"}
#: A volatility series' horizons stored in ``security_state`` (HAR's; the others
#: store the next session only).
HAR_STATE = {1: "__var_h1", 5: "__var_h5", 21: "__var_h21"}
#: What a realized read's ``--simple`` and ``--annualize`` turn each unit into.
REALIZED_UNITS = {
    "log_return": ("simple_return", "--simple: exp(x) - 1"),
    "variance_per_session": (
        "annualized_volatility",
        "--annualize: sqrt(252 x the variance per session)",
    ),
    "variance_over_horizon": (
        "annualized_volatility",
        "--annualize: sqrt(252 / h x the variance over h sessions)",
    ),
}


def _normal_constants() -> dict:
    """The standard Normal's ``z_q95`` … ``z_es99``: the quantile at the tail
    probability and the expected shortfall beyond it, as a positive number."""
    from statistics import NormalDist

    n = NormalDist()
    out = {}
    for a, (q_col, e_col) in _horizons.TAIL_CONSTANTS.items():
        z = n.inv_cdf(a)
        out[q_col] = z
        out[e_col] = n.pdf(z) / a
    return out


def _store_root():
    """The forecast store on this host: ``FAFNIR_FORECAST_STORE``, else fafnir's
    ``[forecast] store_dir``. Never a path a client sends."""
    import os
    from pathlib import Path

    named = os.environ.get(STORE_ENV, "").strip()
    if named:
        return Path(named)
    from fafnir.config import FafnirConfig

    return Path(FafnirConfig().forecast_store_dir)


def _open_root():
    root = _store_root()
    if not root.is_dir():
        raise DataSourceError(
            f"the forecast store {root} is not a directory on this host. Set "
            f"{STORE_ENV}, or [forecast] store_dir in ~/.fafnirrc, to the directory "
            "`fafnir forecast load` publishes into (on the host: "
            "/mnt/fafnir-data/forecast)"
        )
    return root


_BOUNDS_SQL = """
    SELECT min(origin_date) AS first, max(origin_date) AS last,
           min(origin_date) FILTER (WHERE provenance = 'live') AS first_live
      FROM mart.v_forecast_designated_run
     WHERE model_id IS NOT DISTINCT FROM %(model_id)s
"""

_LATEST_SQL = """
    SELECT max(origin_date) AS origin
      FROM mart.v_forecast_designated_run
     WHERE model_id IS NOT DISTINCT FROM %(model_id)s
       AND (%(as_of)s::date IS NULL OR origin_date <= %(as_of)s)
       AND (%(provenance)s::text IS NULL OR provenance = %(provenance)s)
"""

_DESIGNATED_SQL = """
    SELECT origin_date, run_id::text AS run_id, provenance
      FROM mart.v_forecast_designated_run
     WHERE model_id IS NOT DISTINCT FROM %(model_id)s
       AND origin_date BETWEEN %(start)s AND %(end)s
     ORDER BY origin_date
"""

_FILES_SQL = """
    SELECT path, run_id::text AS run_id, date_from, date_to, sha256
      FROM mart.v_forecast_partition
     WHERE dataset = %(dataset)s
       AND model_id IS NOT DISTINCT FROM %(model_id)s
       AND date_to >= %(start)s AND date_from <= %(end)s
       AND (%(runs)s::uuid[] IS NULL OR run_id = ANY(%(runs)s::uuid[]))
     ORDER BY date_from, path
"""

_SYMBOLS_SQL = """
    SELECT security_id, symbol FROM mart.v_security_profile
     WHERE security_id = ANY(%(ids)s)
"""

_RUN_SQL = """
    SELECT run_id::text AS run_id, provenance, loaded_at
      FROM mart.v_forecast_run
     WHERE run_id = ANY(%(runs)s::uuid[])
"""

_RISK_FREE_SQL = """
    SELECT trade_date, rate_pct FROM mart.fn_risk_free(%(start)s, %(end)s)
"""

#: A read pinned to one run (``--run``) opens that run's files whether or not
#: they are current (migration 0071), and every other file only if it is.
_PINNED_FILES_SQL = """
    SELECT path, run_id::text AS run_id, date_from, date_to, sha256, removed_at
      FROM mart.v_forecast_run_partition
     WHERE dataset = %(dataset)s
       AND model_id IS NOT DISTINCT FROM %(model_id)s
       AND date_to >= %(start)s AND date_from <= %(end)s
       AND (%(runs)s::uuid[] IS NULL OR run_id = ANY(%(runs)s::uuid[]))
       AND ((is_current AND removed_at IS NULL) OR run_id = %(pinned)s::uuid)
     ORDER BY date_from, path
"""

_PINNED_RUN_SQL = """
    SELECT run_id::text AS run_id, model_id, model_name, model_version, run_type,
           provenance, date_from, date_to, status, superseded_at
      FROM mart.v_forecast_run
     WHERE run_id = %(run)s::uuid
"""

_RUN_DESIGNATED_SQL = """
    SELECT origin_date
      FROM mart.v_forecast_designated_run
     WHERE run_id = %(run)s::uuid AND origin_date BETWEEN %(start)s AND %(end)s
     ORDER BY origin_date
"""


def _parse_run(run_id) -> str:
    import uuid

    try:
        return str(uuid.UUID(str(run_id).strip()))
    except ValueError:
        raise DataSourceError(
            f"run {run_id!r} is not a run id: `duk forecast runs` lists them"
        ) from None


def _pinned_run(cur, run_id, *, model_id: Optional[int], what: str, rule: str):
    """The run ``--run`` names, refused when it is not loaded, belongs to another
    model version (or to none, for the realized set and score runs), or has
    another provenance than ``--provenance`` asks."""
    run = _parse_run(run_id)
    cur.execute(_PINNED_RUN_SQL, {"run": run})
    r = cur.fetchone()
    if r is None:
        raise DataSourceError(
            f"no forecast run {run} is loaded: `duk forecast runs` lists them"
        )
    if r["model_id"] != model_id:
        owner = (
            f"{r['model_name']}@{r['model_version']}'s"
            if r["model_id"] is not None
            else "a realized-set or score run"
        )
        raise DataSourceError(f"run {run} is {owner}, not {what}'s")
    if rule != "any" and r["provenance"] != rule:
        raise DataSourceError(
            f"run {run} is {r['provenance']}: --provenance {rule} reads none of it"
        )
    return r


def _run_note(r: dict) -> str:
    state = r["status"]
    if r["superseded_at"] is not None:
        state += f" on {r['superseded_at'].date()}"
    return (
        f"pinned to run {r['run_id']} ({r['run_type']}, {r['provenance']}, {state}): "
        "its own rows, whether or not it is designated for their origins"
    )


def _run_origins(
    cur,
    *,
    run_id,
    model_id: Optional[int],
    what: str,
    dataset: Optional[str],
    day: Optional[date],
    start: Optional[date],
    end: Optional[date],
    as_of: Optional[date],
    rule: str,
) -> tuple[dict, list[str]]:
    """The origins a read pinned to one run serves (ADR 0044 §2, ``--run``), as
    :func:`_origins` returns them: the run's own, from its ``dataset`` files
    (current or not), or for the small tables (``dataset`` None) the origins it
    is still designated for, since they hold the designated run's rows only."""
    r = _pinned_run(cur, run_id, model_id=model_id, what=what, rule=rule)
    run = r["run_id"]
    lo, hi = r["date_from"], r["date_to"]
    span = f"its origins run from {lo} to {hi}"
    if as_of is not None and as_of < lo:
        raise DataSourceError(f"as of {as_of} run {run} has no origin: {span}")
    top = hi if as_of is None else min(hi, as_of)
    notes = [_run_note(r)]
    if day is not None:
        if as_of is not None and day > as_of:
            raise DataSourceError(
                f"date {day} is after the as-of {as_of}: an as-of read serves no "
                "origin after it"
            )
        if not lo <= day <= hi:
            raise DataSourceError(f"run {run} has no origin {day}: {span}")
        first = last = day
    elif start is not None:
        if as_of is not None and start > as_of:
            raise DataSourceError(
                f"the range starts on {start}, after the as-of {as_of}"
            )
        first, last = max(start, lo), min(end, top)
        if first > last:
            raise DataSourceError(
                f"run {run} has no origin between {start} and {end}: {span}"
            )
        if as_of is not None and end > as_of:
            notes.append(f"origins after the as-of {as_of} are not read")
    else:
        first, last = lo, top
    if dataset is None:
        cur.execute(_RUN_DESIGNATED_SQL, {"run": run, "start": first, "end": last})
        dates = [x["origin_date"] for x in cur.fetchall()]
        if not dates:
            why = (
                "a research run is never designated"
                if r["run_type"] == "research"
                else "another run is designated there"
            )
            raise DataSourceError(
                f"run {run} has no rows in the small tables between {first} and "
                f"{last}: they hold each origin's designated run only, and {why}"
            )
    else:
        table, _ = _read_files(
            cur,
            dataset=dataset,
            model_id=model_id,
            start=first,
            end=last,
            runs=[run],
            columns=["origin_date"],
            filters=[("origin_date", ">=", first), ("origin_date", "<=", last)],
            files=[],
            pinned=run,
        )
        dates = (
            []
            if table is None
            else sorted(d for d in set(table.column("origin_date").to_pylist()))
        )
        if not dates:
            raise DataSourceError(
                f"run {run} stored no {dataset} between {first} and {last}: {span}"
            )
    if day is None and start is None:
        dates = [dates[-1]]
        notes.append(
            f"the latest origin of run {run}"
            + (f" on or before {as_of}" if as_of else "")
            + f": {dates[0]}"
        )
    return {d: (run, r["provenance"]) for d in dates}, notes


def _value_origins(cur, *, run_id, dataset, **kwargs) -> tuple[dict, list[str]]:
    """Each origin's designated run (:func:`_origins`), or with ``run_id`` that
    run's own origins (:func:`_run_origins`)."""
    if run_id is None:
        return _origins(cur, **kwargs)
    return _run_origins(cur, run_id=run_id, dataset=dataset, **kwargs)


def _window_args(day, start_date, end_date, as_of, read: str):
    """(date, start, end, as_of) parsed, with the combinations a read refuses."""
    d = _parse_date(day, "date")
    start = _parse_date(start_date, "start_date")
    end = _parse_date(end_date, "end_date")
    as_of_day = _parse_date(as_of, "as_of")
    if d is not None and (start is not None or end is not None):
        raise DataSourceError(f"{read}: name a date, or a start and end, not both")
    if (start is None) != (end is None):
        raise DataSourceError(f"{read}: name a start date and an end date")
    if start is not None and end < start:
        raise DataSourceError(f"{read}: the end date {end} is before the start {start}")
    return d, start, end, as_of_day


def _origins(
    cur,
    *,
    model_id: Optional[int],
    what: str,
    day: Optional[date],
    start: Optional[date],
    end: Optional[date],
    as_of: Optional[date],
    rule: str,
) -> tuple[dict, list[str]]:
    """The designated origins a value read serves (ADR 0040 §4, §5), as
    ``{origin: (run_id, provenance)}``, and the notes that say how they were
    chosen. ``day``: that origin; ``start``..``end``: those in range; neither: the
    latest. With ``as_of``, nothing after it."""
    notes: list[str] = []
    cur.execute(_BOUNDS_SQL, {"model_id": model_id})
    bounds = cur.fetchone()
    if bounds is None or bounds["first"] is None:
        raise DataSourceError(f"no origin of {what} is loaded")
    first, first_live = bounds["first"], bounds["first_live"]
    if as_of is not None and as_of < first:
        raise DataSourceError(
            f"as of {as_of} there is no origin of {what}: the first is {first}"
        )
    if rule == "live" and (
        first_live is None or (as_of is not None and as_of < first_live)
    ):
        raise DataSourceError(
            f"no live origin of {what}: there is none before the first live night"
            + (f" ({first_live})" if first_live else ", and none has run yet")
            + "; --provenance any reads the backfilled ones"
        )
    if day is not None:
        if as_of is not None and day > as_of:
            raise DataSourceError(
                f"date {day} is after the as-of {as_of}: an as-of read serves no "
                "origin after it"
            )
        start = end = day
    elif start is not None:
        if as_of is not None:
            if start > as_of:
                raise DataSourceError(
                    f"the range starts on {start}, after the as-of {as_of}"
                )
            if end > as_of:
                notes.append(f"origins after the as-of {as_of} are not read")
                end = as_of
    else:
        cur.execute(
            _LATEST_SQL,
            {
                "model_id": model_id,
                "as_of": as_of,
                "provenance": None if rule == "any" else rule,
            },
        )
        latest = cur.fetchone()["origin"]
        if latest is None:
            raise DataSourceError(f"no {rule} origin of {what} is loaded")
        start = end = latest
        notes.append(
            f"the latest origin{f' on or before {as_of}' if as_of else ''}: {latest}"
        )
    cur.execute(_DESIGNATED_SQL, {"model_id": model_id, "start": start, "end": end})
    rows = cur.fetchall()
    span = f"on {start}" if start == end else f"between {start} and {end}"
    if not rows:
        raise DataSourceError(
            f"no origin of {what} is designated {span}: its origins run from "
            f"{first} to {bounds['last']}"
        )
    if rule != "any":
        rows = [r for r in rows if r["provenance"] == rule]
        if not rows:
            raise DataSourceError(f"no {rule} origin of {what} {span}")
    return {r["origin_date"]: (r["run_id"], r["provenance"]) for r in rows}, notes


def _open_file(root, part: dict):
    path = root / part["path"]
    if not path.is_file():
        raise DataSourceError(
            f"{part['path']} is registered but not in the store at {root}: run "
            f"`fafnir forecast verify` on the host, or check {STORE_ENV}"
        )
    return path


def _read_files(
    cur,
    *,
    dataset: str,
    model_id: Optional[int],
    start: date,
    end: date,
    runs: Optional[list[str]],
    columns: list[str],
    filters: list,
    files: list,
    pinned: Optional[str] = None,
):
    """The rows of the registered ``dataset`` files whose origins overlap
    ``start``..``end`` (of ``runs`` only, when given), with ``filters`` applied.
    ``files`` is extended with each file opened (``path``, ``run_id``,
    ``sha256``). None when no file matches. The current files only, and with
    ``pinned`` that run's too, current or not; a file of it that was removed
    from the store is refused with the date."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    args = {
        "dataset": dataset,
        "model_id": model_id,
        "start": start,
        "end": end,
        "runs": runs,
    }
    if pinned is None:
        cur.execute(_FILES_SQL, args)
    else:
        cur.execute(_PINNED_FILES_SQL, {**args, "pinned": pinned})
    parts = cur.fetchall()
    removed = [p for p in parts if p.get("removed_at") is not None]
    if removed:
        p = removed[0]
        raise DataSourceError(
            f"run {p['run_id']}'s {dataset} file {p['path']} was removed from the "
            f"store on {p['removed_at'].date()} (past retention, or purged): the run "
            "can no longer be read; read the designated rows without --run"
        )
    if not parts:
        return None, parts
    root = _open_root()
    tables = []
    for part in parts:
        path = _open_file(root, part)
        names = set(pq.read_schema(path).names)
        missing = [c for c in columns if c not in names]
        if missing:
            raise DataSourceError(
                f"{part['path']} has no column {', '.join(missing)}: the file is not "
                f"what its run's model version writes"
            )
        tables.append(pq.read_table(path, columns=columns, filters=filters or None))
        files.append(
            {"path": part["path"], "run_id": part["run_id"], "sha256": part["sha256"]}
        )
    table = pa.concat_tables(tables, promote_options="default")
    return _nan_to_null(table), parts


def _read_designated(
    cur,
    *,
    dataset: str,
    model_id: Optional[int],
    origins: dict,
    ids: Optional[list[int]],
    columns: list[str],
    files: list,
    extra_filters: Sequence = (),
    pinned: Optional[str] = None,
):
    """The rows of ``dataset`` at ``origins`` from each origin's designated run
    only (ADR 0040 §4): a file's rows of an origin another run is designated for
    are dropped. With ``pinned``, ``origins`` all name that run, and its files
    are read whether or not they are current."""
    import pyarrow as pa

    start, end = min(origins), max(origins)
    runs = sorted({run for run, _ in origins.values()})
    filters = [("origin_date", ">=", start), ("origin_date", "<=", end)]
    if ids is not None:
        filters.append(("security_id", "in", ids))
    filters.extend(extra_filters)
    wanted = list(dict.fromkeys(["security_id", "origin_date", "run_id", *columns]))
    table, parts = _read_files(
        cur,
        dataset=dataset,
        model_id=model_id,
        start=start,
        end=end,
        runs=runs,
        columns=wanted,
        filters=filters,
        files=files,
        pinned=pinned,
    )
    found = {p["run_id"] for p in parts}
    for run in runs:
        if run not in found and dataset in ("security_state", "security_realized"):
            day = min(d for d, (r, _) in origins.items() if r == run)
            raise DataSourceError(
                f"run {run} is {'pinned' if pinned else 'designated'} for {day} but "
                f"no {dataset} file of it is registered: run `fafnir forecast "
                "verify` on the host"
            )
    if table is None:
        return None
    keep = pa.table(
        {
            "origin_date": pa.array(list(origins), type=pa.date32()),
            "run_id": pa.array([r for r, _ in origins.values()], type=pa.string()),
        }
    )
    table = table.join(keep, keys=["origin_date", "run_id"], join_type="inner")
    return table.sort_by([("security_id", "ascending"), ("origin_date", "ascending")])


def _nan_to_null(table):
    """Missing as null: norn writes a missing float as NaN; a reader gets null."""
    import pyarrow as pa
    import pyarrow.compute as pc

    columns = []
    for field, column in zip(table.schema, table.columns):
        if pa.types.is_floating(field.type):
            column = pc.if_else(pc.is_nan(column), pa.scalar(None, field.type), column)
        columns.append(column)
    return pa.Table.from_arrays(columns, schema=table.schema)


def _symbols(cur, ids) -> dict:
    ids = sorted({int(i) for i in ids})
    if not ids:
        return {}
    cur.execute(_SYMBOLS_SQL, {"ids": ids})
    return {int(r["security_id"]): r["symbol"] for r in cur.fetchall()}


def _requested_horizons(
    horizon, offered: Sequence[int], default: Sequence[int], code: str
) -> tuple[list[int], bool]:
    """The horizons asked for, each one the series serves, and whether they were
    named (a named horizon nothing can serve is refused; a default one is
    dropped with a note)."""
    named = [int(h) for h in _list(horizon) or []]
    if not named:
        return [h for h in default if h in offered], False
    bad = [h for h in named if h not in offered]
    if bad:
        raise DataSourceError(
            f"{code} serves no horizon {', '.join(map(str, bad))}: its horizons are "
            f"{', '.join(map(str, offered))} sessions"
        )
    return sorted(set(named)), True


def _blend(m: dict) -> _horizons.Blend:
    """The cap and blend's constants from the model version's configuration: a
    version without them serves no horizon above the blend's start."""
    garch = (m.get("config") or {}).get("garch") or {}
    keys = ("phi_cap", "blend_start_h", "blend_delta")
    missing = [k for k in keys if garch.get(k) is None]
    if missing:
        raise _horizons.HorizonError(
            f"{m['name']}@{m['version']}'s configuration has no garch."
            + ", garch.".join(missing)
        )
    return _horizons.Blend(
        phi_cap=float(garch["phi_cap"]),
        start_h=int(garch["blend_start_h"]),
        delta=float(garch["blend_delta"]),
    )


def _garch_blend(m: dict, method: str) -> Optional[_horizons.Blend]:
    """The blend of a GARCH-family series (None for the others, which have none);
    a version whose configuration lacks it is refused, never given a default."""
    if method not in _horizons.GARCH_METHODS:
        return None
    try:
        return _blend(m)
    except _horizons.HorizonError as exc:
        raise DataSourceError(str(exc)) from None


_PARAM_COLUMNS = [
    "security_id",
    "series_code",
    "refit_date",
    "horizon_sessions",
    "training_end",
    "omega",
    "alpha",
    "beta",
    "gamma",
    "kappa",
    "long_run_var_shrunk",
    "z_q95",
    "z_q99",
    "z_es95",
    "z_es99",
    "run_id",
]


def _fits(
    cur,
    *,
    m: dict,
    code: str,
    keys: set,
    prefer: dict,
    files: list,
    pinned: Optional[str] = None,
) -> dict:
    """The fits ``keys`` name, ``(security_id, training_end)`` → the parameter
    row (the GARCH family's, horizon null; HAR's at one session). A refit stored
    by several runs is taken from the run that made it: the one designated for
    its training end (``prefer``), else the only one."""
    if not keys:
        return {}
    ends = sorted({k[1] for k in keys})
    ids = sorted({k[0] for k in keys})
    table, _ = _read_files(
        cur,
        dataset="security_param",
        model_id=m["model_id"],
        start=date.min,
        end=date.max,
        runs=None,
        columns=_PARAM_COLUMNS,
        filters=[
            ("series_code", "=", code),
            ("security_id", "in", ids),
            ("training_end", "in", ends),
        ],
        files=files,
        pinned=pinned,
    )
    candidates: dict = {}
    for r in [] if table is None else table.to_pylist():
        if r["horizon_sessions"] not in (None, 1):
            continue
        key = (int(r["security_id"]), r["training_end"])
        if key in keys:
            candidates.setdefault(key, []).append(r)
    out = {}
    for key, rows in candidates.items():
        made_by = prefer.get(key[1])
        chosen = [r for r in rows if r["run_id"] == made_by] or rows
        distinct = {tuple(r.get(c) for c in _PARAM_COLUMNS[5:15]) for r in chosen}
        if len(distinct) > 1:
            raise DataSourceError(
                f"the {code} refit of {key[1]} for security {key[0]} is stored with "
                f"different parameters by runs {', '.join(sorted(r['run_id'] for r in chosen))}"
                " and none of them is designated for its training end"
            )
        out[key] = chosen[0]
    return out


def _fit_of(method: str, row: Optional[dict]) -> _horizons.Fit:
    """A row's fit for :mod:`forecast_horizons`: EWMA's, or one served from the
    EWMA state (a fallback with no fit), is φ = 1."""
    if method not in _horizons.GARCH_METHODS or row is None:
        return _horizons.Fit(method="ewma")
    return _horizons.Fit(
        method=method,
        omega=row["omega"],
        alpha=row["alpha"],
        beta=row["beta"],
        gamma=row["gamma"] or 0.0,
        kappa=row["kappa"],
        long_run_var_shrunk=row["long_run_var_shrunk"],
    )


def _guard_values(read: str, default_horizons: int):
    """The API's size guard (ADR 0044 §5): securities (6,000 when none are named)
    × origins × horizons, estimated from the arguments before anything is read."""

    def guard(kwargs: dict) -> None:
        from duk.datasource import panels as _panels

        d, start, end, _ = _window_args(
            kwargs.get("date"),
            kwargs.get("start_date"),
            kwargs.get("end_date"),
            kwargs.get("as_of"),
            read,
        )
        ids = _panels._ids(kwargs.get("security_ids"))
        n = len(ids) if ids is not None else _panels._UNIVERSE_ESTIMATE
        if kwargs.get("level", "security") != "security":
            n = len(_list(kwargs.get("entities")) or []) or ENTITY_ESTIMATE
        origins = _panels._sessions(start, end) if start is not None else 1
        horizons = len(_list(kwargs.get("horizon")) or []) or default_horizons
        if read == "forecast_var":
            horizons *= len(_list(kwargs.get("confidence")) or []) or len(CONFIDENCES)
        if read == "forecast_realized" and not kwargs.get("targets"):
            horizons = 1
        _panels._refuse_over_api(read, n * origins * horizons)

    return guard


def _value_lineage(m: dict, s: dict, origins: dict, row: dict) -> dict:
    run, provenance = origins[row["origin_date"]]
    return {
        "run_id": run,
        "model_name": m["name"],
        "model_version": m["version"],
        "config_hash": m["config_hash"],
        "method": s["method"],
        "provenance": provenance,
        "input_dq": row.get("input_dq"),
    }


def _value_columns(head: list):
    import pyarrow as pa

    return [*head, *_lineage_columns(), ("input_dq", pa.bool_())]


def _state_rows(
    cur,
    *,
    m: dict,
    s: dict,
    origins: dict,
    ids: Optional[list[int]],
    files: list,
    with_har: bool = False,
    pinned: Optional[str] = None,
):
    code = s["series_code"]
    columns = [
        "input_dq",
        f"{code}__var_h1",
        f"{code}__refit",
        f"{code}__fallback",
        f"{code}__fallback_reason",
        f"{code}__flags",
    ]
    if with_har:
        columns += [f"{code}{HAR_STATE[5]}", f"{code}{HAR_STATE[21]}"]
    table = _read_designated(
        cur,
        dataset="security_state",
        model_id=m["model_id"],
        origins=origins,
        ids=ids,
        columns=columns,
        files=files,
        pinned=pinned,
    )
    return [] if table is None else table.to_pylist()


def _state_fits(cur, *, m, s, rows, origins, files, pinned=None) -> dict:
    """The fits the state rows name, each checked to end on or before the row's
    origin (ADR 0040 §5: never a later refit). A refit several runs stored is
    taken from the run designated for its training end, or the pinned run."""
    code = s["series_code"]
    keys = set()
    for r in rows:
        refit = r[f"{code}__refit"]
        if refit is None or r[f"{code}__var_h1"] is None:
            continue
        if refit > r["origin_date"]:
            raise DataSourceError(
                f"{code} at {r['origin_date']} for security {r['security_id']} names "
                f"a refit ending {refit}, after its origin: the run breaks the "
                "point-in-time rule; refusing to serve it"
            )
        keys.add((int(r["security_id"]), refit))
    if not keys:
        return {}
    if pinned is not None:
        prefer = {k[1]: pinned for k in keys}
    else:
        prefer = {d: run for d, (run, _) in origins.items()}
        cur.execute(
            _DESIGNATED_SQL,
            {
                "model_id": m["model_id"],
                "start": min(k[1] for k in keys),
                "end": max(k[1] for k in keys),
            },
        )
        prefer.update({r["origin_date"]: r["run_id"] for r in cur.fetchall()})
    fits = _fits(
        cur, m=m, code=code, keys=keys, prefer=prefer, files=files, pinned=pinned
    )
    if s["method"] in _horizons.GARCH_METHODS:
        lost = sorted(keys - set(fits))
        if lost:
            sid, end = lost[0]
            raise DataSourceError(
                f"the parameters of {len(lost)} {code} refits are in no current "
                f"file (the first: security {sid}, training end {end}): run "
                "`fafnir forecast verify` on the host"
            )
    return fits


@_served(guard=_guard_values("forecast_vol", len(DEFAULT_VOL_HORIZONS)))
def forecast_vol(
    *,
    dsn: str,
    model: Optional[str] = None,
    security_ids: Optional[Sequence[int]] = None,
    date: Optional[str | date] = None,  # noqa: F811 - the flag's name
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
    horizon=None,
    as_of: Optional[str | date] = None,
    provenance: Optional[str] = None,
    level: str = "security",
    entities: Optional[Sequence[str]] = None,
    run_id: Optional[str] = None,
) -> Panel:
    """Volatility forecasts: the designated rows of the model version's variance
    series (the method rule), at each horizon asked (default 1, 21, 63, 252
    sessions, those the series serves), or with ``run_id`` that run's own rows.

    Columns: ``security_id``, ``symbol`` (today's ticker), ``origin_date``,
    ``series_code``, ``horizon_sessions``, ``variance`` (of the log total return,
    cumulative over sessions t+1 … t+h), ``volatility`` (its square root),
    ``volatility_ann`` (√(252/h · variance)), ``source`` (``stored`` or
    ``derived`` by :mod:`duk.datasource.forecast_horizons` from the row's fit),
    ``blend_weight`` (above the blend's start: the weight on V̄ at the horizon's
    last session), ``refit_date``, ``training_end``, ``flags``,
    ``fallback_reason`` (the reason code of a fallback row, norn ADR 0005), then
    the lineage columns and ``input_dq``.

    ``date``: one origin (the cross-section; ``security_ids`` narrow it);
    ``start_date``..``end_date``: the origins in range; neither: the latest.
    ``as_of``: nothing after it (ADR 0040 §5).

    ``level`` ``aggregate`` or ``asset_class`` (``entities`` narrows them by
    code): the stored long horizons of a cma model version's run, 756, 1,260
    and 2,520 sessions at month-end origins, by the method rule class by class;
    columns ``level``, ``entity_code``, ``origin_date``, ``series_code``,
    ``horizon_sessions``, ``variance``, ``volatility``, ``volatility_ann``,
    ``source`` (``stored``), ``blend_weight``, ``long_run_variance``, ``flags``,
    then the lineage columns and ``input_dq``. Their daily volatility waits on
    a run that writes ``aggregate_state``.
    """
    import math

    import pyarrow as pa

    rule = _provenance_rule(provenance)
    day, start, end, as_of_day = _window_args(
        date, start_date, end_date, as_of, "forecast_vol"
    )
    if level not in LEVELS:
        raise DataSourceError(f"level {level!r}: one of {', '.join(LEVELS)}")
    if level != "security":
        if security_ids:
            raise DataSourceError(
                f"forecast_vol at level {level}: name {level.replace('_', ' ')} "
                "codes (entities), not securities"
            )
        return _entity_vol(
            dsn=dsn,
            model=model,
            level=level,
            entities=_list(entities),
            day=day,
            start=start,
            end=end,
            horizon=horizon,
            as_of=as_of_day,
            rule=rule,
            run_id=run_id,
        )
    if entities:
        raise DataSourceError(
            "forecast_vol: entities are aggregate or asset-class codes; name "
            "level aggregate or asset_class"
        )
    from duk.datasource import panels as _panels

    ids = _panels._ids(security_ids)
    files: list = []
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _resolve_model(cur, model)
        s, notes = _choose_series(m, target="variance", level="security")
        code, method = s["series_code"], s["method"]
        offered = [int(h) for h in s["horizons"] or []]
        stored = [int(h) for h in s["stored_horizons"] or []]
        horizons, named = _requested_horizons(
            horizon, offered, DEFAULT_VOL_HORIZONS, code
        )
        where = f"{m['name']}@{m['version']}"
        origins, more = _value_origins(
            cur,
            run_id=run_id,
            dataset="security_state",
            model_id=m["model_id"],
            what=where,
            day=day,
            start=start,
            end=end,
            as_of=as_of_day,
            rule=rule,
        )
        notes.extend(more)
        pinned = None if run_id is None else next(iter(origins.values()))[0]
        har = method == "har_rv"
        rows = _state_rows(
            cur,
            m=m,
            s=s,
            origins=origins,
            ids=ids,
            files=files,
            with_har=har,
            pinned=pinned,
        )
        fits = _state_fits(
            cur, m=m, s=s, rows=rows, origins=origins, files=files, pinned=pinned
        )
        monthend: dict = {}
        if har and any(h in stored for h in horizons):
            table = _read_designated(
                cur,
                dataset="security_monthend",
                model_id=m["model_id"],
                origins=origins,
                ids=ids,
                columns=["series_code", "horizon_sessions", "variance", "flags"],
                files=files,
                pinned=pinned,
                extra_filters=[
                    ("series_code", "=", code),
                    ("horizon_sessions", "in", [h for h in horizons if h in stored]),
                ],
            )
            for r in [] if table is None else table.to_pylist():
                key = (int(r["security_id"]), r["origin_date"], r["horizon_sessions"])
                monthend[key] = r
        symbols = _symbols(cur, [r["security_id"] for r in rows])

    blend = _garch_blend(m, method)
    out: list[dict] = []
    absent = 0
    fallback = 0
    lost: dict = {}
    for r in rows:
        v1 = r[f"{code}__var_h1"]
        if v1 is None:
            absent += 1  # refused or short at this origin: counted by norn's run
            continue
        sid = int(r["security_id"])
        refit = r[f"{code}__refit"]
        fit_row = fits.get((sid, refit)) if refit is not None else None
        fit = _fit_of(method, fit_row)
        reason = r[f"{code}__fallback_reason"]
        if r[f"{code}__fallback"]:
            fallback += 1
        base = {
            "security_id": sid,
            "symbol": symbols.get(sid),
            "origin_date": r["origin_date"],
            "series_code": code,
            "refit_date": fit_row["refit_date"] if fit_row else None,
            "training_end": refit,
            "flags": r[f"{code}__flags"],
            "fallback_reason": reason,
            **_value_lineage(m, s, origins, r),
        }
        for h in horizons:
            weight = None
            flags = base["flags"]
            if har:
                if h in HAR_STATE:
                    value = r[f"{code}{HAR_STATE[h]}"]
                else:
                    stored_row = monthend.get((sid, r["origin_date"], h))
                    value = None if stored_row is None else stored_row["variance"]
                    if stored_row is not None:
                        flags = stored_row["flags"]
                if value is None:
                    lost.setdefault(
                        h,
                        (
                            "stored at month-end origins only"
                            if h not in HAR_STATE
                            else "not stored for these rows"
                        ),
                    )
                    continue
                source = "stored"
            elif h == 1:
                value, source = float(v1), "stored"
            else:
                try:
                    value = _horizons.horizon_variance(float(v1), fit, h, blend)
                    weight = _horizons.blend_weight(h, fit, blend)
                except _horizons.HorizonError as exc:
                    lost.setdefault(h, str(exc))
                    continue
                source = "derived"
            out.append(
                {
                    **base,
                    "horizon_sessions": h,
                    "variance": value,
                    "volatility": math.sqrt(value),
                    "volatility_ann": math.sqrt(ANNUAL_SESSIONS / h * value),
                    "source": source,
                    "blend_weight": weight,
                    "flags": flags,
                }
            )
    served = {r["horizon_sessions"] for r in out}
    missing = [h for h in horizons if h not in served]
    if not out or (named and missing):
        what = ", ".join(map(str, missing or horizons))
        why = "; ".join(f"{h}: {lost[h]}" for h in missing if h in lost)
        have = ", ".join(map(str, sorted(served))) or "none"
        raise DataSourceError(
            f"no {code} value at horizon {what} for the origins and securities read"
            + (f" ({why})" if why else "")
            + f"; served there: {have}"
        )
    if missing:
        notes.append(
            f"horizons {', '.join(map(str, missing))} of {code} are not served at these "
            "origins: " + "; ".join(f"{h}: {lost.get(h, 'no value')}" for h in missing)
        )
    if blend is not None and any(h > blend.start_h for h in served):
        notes.append(
            f"horizons above {blend.start_h} sessions are capped and blended toward "
            "the fit's shrunk long-run variance V̄ (norn methodology §6.6); "
            "blend_weight is the weight on V̄ at the horizon's last session"
        )
    if har and any(h in stored for h in served):
        notes.append(
            f"{code}'s horizons {', '.join(map(str, stored))} are stored at month-ends, "
            "blended toward V̄ by norn (methodology §6.8)"
        )
    if fallback:
        notes.append(
            f"{fallback} rows are fallbacks (fallback_reason, norn ADR 0005): a "
            "row with no fit is served from the EWMA state, h x σ²"
        )
    if absent:
        notes.append(
            f"{absent} security-origins have no {code} value (refused or too short "
            "a history in norn's run): absent, never zero"
        )
    if as_of_day is not None:
        notes.append(f"as of {as_of_day} ({AS_OF_NOTE})")
    out.sort(key=lambda x: (x["security_id"], x["origin_date"], x["horizon_sessions"]))
    columns = _value_columns(
        [
            ("security_id", pa.int64()),
            ("symbol", pa.string()),
            ("origin_date", pa.date32()),
            ("series_code", pa.string()),
            ("horizon_sessions", pa.int32()),
            ("variance", pa.float64()),
            ("volatility", pa.float64()),
            ("volatility_ann", pa.float64()),
            ("source", pa.string()),
            ("blend_weight", pa.float64()),
            ("refit_date", pa.date32()),
            ("training_end", pa.date32()),
            ("flags", pa.int32()),
            ("fallback_reason", pa.string()),
        ]
    )
    return Panel(
        _from_rows(columns, out),
        _provenance(
            "forecast_vol",
            m,
            run_ids=[r["run_id"] for r in out],
            notes=notes,
            args=_args(
                model=model,
                security_ids=ids,
                date=day,
                start_date=start,
                end_date=end,
                horizon=horizons,
                as_of=as_of_day,
                provenance=rule,
                level=level,
                run_id=pinned,
            ),
            series_code=code,
            as_of=as_of_day.isoformat() if as_of_day else None,
            provenance_rule=rule,
            origins=_span(origins),
            files=files,
            units={
                "variance": "variance of the log total return over the horizon, "
                "decimal",
                "volatility": "its square root",
                "volatility_ann": "sqrt(252 / h x variance)",
            },
        ),
    )


def _span(origins: dict) -> dict:
    return {
        "first": min(origins).isoformat(),
        "last": max(origins).isoformat(),
        "count": len(origins),
    }


@_served(guard=_guard_values("forecast_var", len(_horizons.VAR_HORIZONS)))
def forecast_var(
    *,
    dsn: str,
    model: Optional[str] = None,
    security_ids: Optional[Sequence[int]] = None,
    date: Optional[str | date] = None,  # noqa: F811 - the flag's name
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
    horizon=None,
    confidence=None,
    as_of: Optional[str | date] = None,
    provenance: Optional[str] = None,
    run_id: Optional[str] = None,
) -> Panel:
    """Value at risk and expected shortfall of the model version's variance
    series (the method rule; HAR serves none), at 1 and 10 sessions and 95% and
    99% unless narrowed; the designated rows, or with ``run_id`` that run's.

    Columns: ``security_id``, ``symbol``, ``origin_date``, ``series_code``,
    ``horizon_sessions``, ``confidence``, ``var`` and ``es`` (losses, positive
    decimal log returns, about the risk-free log return over the horizon:
    −(F + q√V(h)) and e√V(h) − F), ``distribution`` (``normal``, ``student_t``,
    ``skew_t``: the fit's standardized constants; Normal for EWMA and every
    fallback row), ``approximation`` (true above one session: the one-session
    distribution scaled by √V(h)), then the lineage columns and ``input_dq``.

    F is the DTB3 rate in force at the origin (``mart.fn_risk_free``) held flat
    over the calendar days to session t + h (norn methodology §7.1); a row with
    no rate is absent and counted in a note.
    """
    import math

    import pyarrow as pa

    rule = _provenance_rule(provenance)
    day, start, end, as_of_day = _window_args(
        date, start_date, end_date, as_of, "forecast_var"
    )
    named_conf = [float(c) for c in _list(confidence) or []]
    bad = [c for c in named_conf if c not in CONFIDENCES]
    if bad:
        raise DataSourceError(
            f"confidence {', '.join(map(str, bad))}: one of "
            + ", ".join(map(str, CONFIDENCES))
        )
    confidences = sorted(set(named_conf)) or list(CONFIDENCES)
    from duk.datasource import panels as _panels

    ids = _panels._ids(security_ids)
    files: list = []
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _resolve_model(cur, model)
        s, notes = _choose_series(m, target="variance", level="security")
        code, method = s["series_code"], s["method"]
        if method not in DISTRIBUTIONS:
            raise DataSourceError(
                f"{code} (:{method}) serves no VaR or ES: name :ewma, :garch_t or "
                ":gjr_skewt"
            )
        named = [int(h) for h in _list(horizon) or []]
        bad_h = [h for h in named if h not in _horizons.VAR_HORIZONS]
        if bad_h:
            raise DataSourceError(
                f"VaR and ES are served at {', '.join(map(str, _horizons.VAR_HORIZONS))}"
                f" sessions, not {', '.join(map(str, bad_h))}"
            )
        horizons = sorted(set(named)) or list(_horizons.VAR_HORIZONS)
        where = f"{m['name']}@{m['version']}"
        origins, more = _value_origins(
            cur,
            run_id=run_id,
            dataset="security_state",
            model_id=m["model_id"],
            what=where,
            day=day,
            start=start,
            end=end,
            as_of=as_of_day,
            rule=rule,
        )
        notes.extend(more)
        pinned = None if run_id is None else next(iter(origins.values()))[0]
        rows = _state_rows(
            cur, m=m, s=s, origins=origins, ids=ids, files=files, pinned=pinned
        )
        fits = _state_fits(
            cur, m=m, s=s, rows=rows, origins=origins, files=files, pinned=pinned
        )
        cur.execute(
            _RISK_FREE_SQL,
            {"start": min(origins), "end": max(origins) + timedelta(days=40)},
        )
        sessions = cur.fetchall()
        symbols = _symbols(cur, [r["security_id"] for r in rows])
    position = {r["trade_date"]: i for i, r in enumerate(sessions)}
    rate = {
        r["trade_date"]: None if r["rate_pct"] is None else float(r["rate_pct"])
        for r in sessions
    }
    # EWMA has no blend: VaR's only use of one is its limit, the blend's start.
    blend = _garch_blend(m, method) or _horizons.DEFAULT_BLEND
    normal = _normal_constants()
    out: list[dict] = []
    no_rate: set = set()
    no_session: set = set()
    lost: dict = {}
    for r in rows:
        v1 = r[f"{code}__var_h1"]
        if v1 is None:
            continue
        sid = int(r["security_id"])
        origin = r["origin_date"]
        refit = r[f"{code}__refit"]
        fit_row = fits.get((sid, refit)) if refit is not None else None
        fit = _fit_of(method, fit_row)
        normal_row = fit_row is None or bool(r[f"{code}__fallback"])
        constants = normal if normal_row else fit_row
        base = {
            "security_id": sid,
            "symbol": symbols.get(sid),
            "origin_date": origin,
            "series_code": code,
            "distribution": "normal" if normal_row else DISTRIBUTIONS[method],
            **_value_lineage(m, s, origins, r),
        }
        for h in horizons:
            i = position.get(origin)
            if i is None or i + h >= len(sessions):
                no_session.add(origin)
                continue
            pct = rate.get(origin)
            if pct is None:
                no_rate.add(origin)
                continue
            price = 1.0 - pct / 100.0 * 91.0 / 360.0
            f = (sessions[i + h]["trade_date"] - origin).days * math.log(1 / price) / 91
            for c in confidences:
                try:
                    tail = _horizons.var_es(
                        float(v1), fit, constants, f, h, CONFIDENCES[c], blend
                    )
                except _horizons.HorizonError as exc:
                    lost.setdefault(h, str(exc))
                    continue
                out.append(
                    {
                        **base,
                        "horizon_sessions": h,
                        "confidence": c,
                        "var": tail.var,
                        "es": tail.es,
                        "approximation": tail.approximation,
                    }
                )
    if no_rate:
        notes.append(
            f"{len(no_rate)} origins have no risk-free rate published before them "
            f"(the first: {min(no_rate)}): their VaR and ES are absent, never zero"
        )
    if no_session:
        notes.append(
            f"{len(no_session)} origins are too near the calendar's end to name "
            f"session t + h (the first: {min(no_session)}): absent"
        )
    if lost:
        notes.append(
            "not derived: "
            + "; ".join(f"{h} sessions: {why}" for h, why in lost.items())
        )
    if not out:
        raise DataSourceError(
            f"no VaR of {code} can be served for the origins and securities read"
            + (f": {notes[-1]}" if notes else "")
        )
    if any(r["approximation"] for r in out):
        notes.append(f"above one session: {_horizons.APPROXIMATION}")
    if any(r["distribution"] == "normal" for r in out) and method != "ewma":
        notes.append(
            "rows with distribution normal are fallbacks: Normal constants "
            "(norn methodology §6.11)"
        )
    if as_of_day is not None:
        notes.append(f"as of {as_of_day} ({AS_OF_NOTE})")
    out.sort(
        key=lambda x: (
            x["security_id"],
            x["origin_date"],
            x["horizon_sessions"],
            x["confidence"],
        )
    )
    columns = _value_columns(
        [
            ("security_id", pa.int64()),
            ("symbol", pa.string()),
            ("origin_date", pa.date32()),
            ("series_code", pa.string()),
            ("horizon_sessions", pa.int32()),
            ("confidence", pa.float64()),
            ("var", pa.float64()),
            ("es", pa.float64()),
            ("distribution", pa.string()),
            ("approximation", pa.bool_()),
        ]
    )
    return Panel(
        _from_rows(columns, out),
        _provenance(
            "forecast_var",
            m,
            run_ids=[r["run_id"] for r in out],
            notes=notes,
            args=_args(
                model=model,
                security_ids=ids,
                date=day,
                start_date=start,
                end_date=end,
                horizon=horizons,
                confidence=confidences,
                as_of=as_of_day,
                provenance=rule,
                run_id=pinned,
            ),
            series_code=code,
            as_of=as_of_day.isoformat() if as_of_day else None,
            provenance_rule=rule,
            origins=_span(origins),
            files=files,
            units={
                "var": "loss, positive, decimal log return about the risk-free log "
                "return over the horizon",
                "es": "the same",
            },
        ),
    )


# ---------------------------------------------------------------------------
# forecast_returns
# ---------------------------------------------------------------------------
_RETURN_COLUMNS = [
    "series_code",
    "horizon_sessions",
    "exp_log_return",
    "pred_sd",
    "beta",
    "rf_component",
    "erp",
    "flags",
    "input_dq",
]


def _annual_return(exp_log_return: float, pred_sd: float, h: int) -> float:
    """The expected simple return over ``h`` sessions, at an annual rate:
    exp((M + ½ sd²) · 252/h) − 1. M is the expected log return; under the lognormal
    law norn's benchmarks state it for, E[1 + R] = exp(M + ½ sd²)."""
    import math

    return math.expm1((exp_log_return + pred_sd**2 / 2) * ANNUAL_SESSIONS / h)


@_served(guard=_guard_values("forecast_returns", len(RETURN_HORIZONS)))
def forecast_returns(
    *,
    dsn: str,
    model: Optional[str] = None,
    security_ids: Optional[Sequence[int]] = None,
    date: Optional[str | date] = None,  # noqa: F811 - the flag's name
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
    horizon=None,
    as_of: Optional[str | date] = None,
    provenance: Optional[str] = None,
    run_id: Optional[str] = None,
) -> Panel:
    """Expected security returns at month-end origins: the designated rows of a
    return model version's series (the method rule), at each horizon asked (default
    every one it serves: 21, 63, 126 and 252 sessions), or with ``run_id`` that
    run's own rows. While a version holds only its two benchmarks, the shrunk mean
    and the CAPM-implied return, a read names one: ``us_ret_v1:shrunk_mean`` or
    ``us_ret_v1:capm``.

    Columns: ``security_id``, ``symbol`` (today's ticker), ``origin_date``,
    ``series_code``, ``horizon_sessions``, ``exp_log_return`` (the expected log
    total return, cumulative over sessions t+1 … t+h), ``exp_return_ann`` (the
    expected **simple** return at an annual rate, exp((exp_log_return + pred_sd²/2)
    · 252/h) − 1), ``pred_sd`` (the predictive standard deviation of the log return
    over the horizon), ``beta`` and ``erp`` (the CAPM-implied return's: the shrunk β
    and the equity risk premium over the horizon; null for the shrunk mean),
    ``rf_component`` (the risk-free log return over the horizon), ``flags``, then
    the lineage columns and ``input_dq``.

    A value norn refused (a short history, no peers, no variance) has no row: the
    securities named without one are listed in a note, and a read with none at all
    is refused.
    """
    import pyarrow as pa

    from duk.datasource import panels as _panels

    rule = _provenance_rule(provenance)
    day, start, end, as_of_day = _window_args(
        date, start_date, end_date, as_of, "forecast_returns"
    )
    ids = _panels._ids(security_ids)
    files: list = []
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _resolve_model(cur, model)
        s, notes = _choose_series(m, target="return", level="security")
        code = s["series_code"]
        offered = [int(h) for h in s["horizons"] or []]
        horizons, named = _requested_horizons(horizon, offered, offered, code)
        origins, more = _value_origins(
            cur,
            run_id=run_id,
            dataset="security_monthend",
            model_id=m["model_id"],
            what=f"{m['name']}@{m['version']}",
            day=day,
            start=start,
            end=end,
            as_of=as_of_day,
            rule=rule,
        )
        notes.extend(more)
        pinned = None if run_id is None else next(iter(origins.values()))[0]
        table = _read_designated(
            cur,
            dataset="security_monthend",
            model_id=m["model_id"],
            origins=origins,
            ids=ids,
            columns=_RETURN_COLUMNS,
            files=files,
            pinned=pinned,
            extra_filters=[
                ("series_code", "=", code),
                ("horizon_sessions", "in", horizons),
            ],
        )
        rows = [] if table is None else table.to_pylist()
        symbols = _symbols(cur, [r["security_id"] for r in rows])
    broken = [r for r in rows if r["exp_log_return"] is None or r["pred_sd"] is None]
    if broken:
        r = broken[0]
        raise DataSourceError(
            f"{len(broken)} {code} rows have no expected return or no predictive "
            f"standard deviation (the first: security {r['security_id']} at "
            f"{r['origin_date']}): the file is not what a return run writes; run "
            "`fafnir forecast verify` on the host"
        )
    served = {r["horizon_sessions"] for r in rows}
    missing = [h for h in horizons if h not in served]
    if not rows or (named and missing):
        raise DataSourceError(
            f"no {code} value at horizon {', '.join(map(str, missing or horizons))} "
            "for the origins and securities read: norn stores none for a security "
            "it refused (under a year of history, no peers, no variance or no equity "
            "premium at the origin); served there: "
            + (", ".join(map(str, sorted(served))) or "none")
        )
    if missing:
        notes.append(
            f"horizons {', '.join(map(str, missing))} of {code} have no value at these "
            "origins"
        )
    if ids is not None:
        have = {(int(r["security_id"]), r["origin_date"]) for r in rows}
        lost = sorted((d, sid) for d in origins for sid in ids if (sid, d) not in have)
        if lost:
            first = f"security {lost[0][1]} at {lost[0][0]}"
            notes.append(
                f"{len(lost)} of the security-origins asked have no {code} value "
                f"(the first: {first}): refused by norn or not covered; absent, "
                "never zero"
            )
    fallback = sum(1 for r in rows if (r["flags"] or 0) & FALLBACK_FLAG)
    if fallback:
        notes.append(
            f"{fallback} rows rest on a fallback variance (flags bit 0, norn ADR "
            "0005): pred_sd is the volatility model's fallback row's"
        )
    notes.append(
        "pred_sd leaves out the uncertainty of the estimated mean and beta (norn "
        "methodology §7.5): an interval from it is too narrow by that much"
    )
    if as_of_day is not None:
        notes.append(f"as of {as_of_day} ({AS_OF_NOTE})")
    out = [
        {
            "security_id": int(r["security_id"]),
            "symbol": symbols.get(int(r["security_id"])),
            "exp_return_ann": _annual_return(
                r["exp_log_return"], r["pred_sd"], r["horizon_sessions"]
            ),
            **{
                c: r[c]
                for c in ("origin_date", *_RETURN_COLUMNS)
                if c not in ("input_dq",)
            },
            **_value_lineage(m, s, origins, r),
        }
        for r in rows
    ]
    out.sort(key=lambda x: (x["security_id"], x["origin_date"], x["horizon_sessions"]))
    columns = _value_columns(
        [
            ("security_id", pa.int64()),
            ("symbol", pa.string()),
            ("origin_date", pa.date32()),
            ("series_code", pa.string()),
            ("horizon_sessions", pa.int32()),
            ("exp_log_return", pa.float64()),
            ("exp_return_ann", pa.float64()),
            ("pred_sd", pa.float64()),
            ("beta", pa.float64()),
            ("rf_component", pa.float64()),
            ("erp", pa.float64()),
            ("flags", pa.int32()),
        ]
    )
    return Panel(
        _from_rows(columns, out),
        _provenance(
            "forecast_returns",
            m,
            run_ids=[r["run_id"] for r in out],
            notes=notes,
            args=_args(
                model=model,
                security_ids=ids,
                date=day,
                start_date=start,
                end_date=end,
                horizon=horizons,
                as_of=as_of_day,
                provenance=rule,
                run_id=pinned,
            ),
            series_code=code,
            as_of=as_of_day.isoformat() if as_of_day else None,
            provenance_rule=rule,
            origins=_span(origins),
            files=files,
            units={
                "exp_log_return": "expected log total return over the horizon, decimal",
                "exp_return_ann": "expected simple total return at an annual rate, "
                "decimal: exp((exp_log_return + pred_sd^2 / 2) x 252 / h) - 1",
                "pred_sd": "standard deviation of the log total return over the "
                "horizon, decimal",
                "rf_component": "risk-free log return over the horizon, decimal",
                "erp": "expected simple return of the market less cash over the "
                "horizon, decimal",
            },
        ),
    )


# ---------------------------------------------------------------------------
# forecast_realized
# ---------------------------------------------------------------------------
_REALIZED_SERIES_SQL = """
    SELECT code AS series_code, unit, method, status
      FROM mart.v_forecast_series
     WHERE target = 'realized' AND level = 'security'
     ORDER BY code
"""

_TARGET_COLUMNS = [
    "horizon_sessions",
    "matured_on",
    "realized_log_return",
    "realized_variance",
    "pending",
    "pending_reason",
    "delisting_return_source",
]


def _realized_transform(value, unit: str, simple: bool, annualize: bool, h: int = 1):
    import math

    if value is None:
        return None
    if unit == "log_return" and simple:
        return math.expm1(value)
    if unit == "variance_per_session" and annualize:
        return math.sqrt(ANNUAL_SESSIONS * value) if value >= 0 else None
    if unit == "variance_over_horizon" and annualize:
        return math.sqrt(ANNUAL_SESSIONS / h * value) if value >= 0 else None
    return value


@_served(guard=_guard_values("forecast_realized", len(_horizons.HORIZONS)))
def forecast_realized(
    *,
    dsn: str,
    security_ids: Optional[Sequence[int]] = None,
    date: Optional[str | date] = None,  # noqa: F811 - the flag's name
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
    series: Optional[Sequence[str]] = None,
    targets: bool = False,
    horizon=None,
    as_of: Optional[str | date] = None,
    provenance: Optional[str] = None,
    simple: bool = False,
    annualize: bool = False,
    run_id: Optional[str] = None,
) -> Panel:
    """The realized set, outside any model version: trailing returns and realized
    variances per security and origin, or with ``targets`` the realized targets
    forecasts are scored against. ``run_id`` reads that run's rows only: a
    realized-set run's estimates, or a score run's targets.

    Estimates: ``security_id``, ``symbol``, ``origin_date``, one column per
    realized series (``series`` narrows them; their units in the provenance
    block), ``flags``, ``run_id``, ``provenance``; each origin's designated
    realized-set run. ``simple`` turns the log returns into simple returns,
    ``annualize`` the variances per session into annualized volatilities.

    Targets: ``security_id``, ``symbol``, ``origin_date``, ``horizon_sessions``,
    ``matured_on``, ``realized_log_return``, ``realized_variance`` (cumulative
    over the window), ``pending``, ``pending_reason``,
    ``delisting_return_source``, ``run_id``, ``provenance``: the latest-loaded
    row per key. A pending target is returned as pending, with null values and its
    reason, never as a missing row. ``as_of`` keeps targets matured on or before
    it (ADR 0040 §5). ``date`` or ``start_date``..``end_date`` is required.
    """
    import pyarrow as pa

    rule = _provenance_rule(provenance)
    day, start, end, as_of_day = _window_args(
        date, start_date, end_date, as_of, "forecast_realized"
    )
    from duk.datasource import panels as _panels

    ids = _panels._ids(security_ids)
    files: list = []
    notes: list[str] = []
    with _connect(dsn) as conn, conn.cursor() as cur:
        if targets:
            if day is None and start is None:
                raise DataSourceError(
                    "forecast_realized with targets: name a date, or a start and end"
                )
            if series:
                raise DataSourceError(
                    "targets are per horizon, not per series: drop series"
                )
            rows, units = _targets(
                cur,
                ids=ids,
                start=day or start,
                end=day or end,
                horizon=horizon,
                as_of=as_of_day,
                rule=rule,
                files=files,
                notes=notes,
                run_id=run_id,
            )
        else:
            if horizon:
                raise DataSourceError(
                    "horizon applies to targets: the realized estimates are per "
                    "series"
                )
            rows, units = _estimates(
                cur,
                ids=ids,
                day=day,
                start=start,
                end=end,
                series=_list(series),
                as_of=as_of_day,
                rule=rule,
                files=files,
                notes=notes,
                run_id=run_id,
            )
        symbols = _symbols(cur, [r["security_id"] for r in rows])
    out_units = {}
    for col, unit in units.items():
        target_unit = REALIZED_UNITS.get(unit)
        changed = target_unit is not None and (
            (unit == "log_return" and simple) or (unit != "log_return" and annualize)
        )
        out_units[col] = target_unit[0] if changed else unit
    for r in rows:
        r["symbol"] = symbols.get(int(r["security_id"]))
        h = int(r.get("horizon_sessions") or 1)
        for col, unit in units.items():
            r[col] = _realized_transform(r[col], unit, simple, annualize, h)
    if simple:
        notes.append(f"{REALIZED_UNITS['log_return'][1]} for every log return")
    if annualize:
        notes.append(
            "--annualize: sqrt(252 / h x the variance) for every variance (h is 1 "
            "for the estimates, which are per session)"
        )
    if as_of_day is not None:
        notes.append(f"as of {as_of_day} ({AS_OF_NOTE})")
    head = [
        ("security_id", pa.int64()),
        ("symbol", pa.string()),
        ("origin_date", pa.date32()),
    ]
    if targets:
        head += [
            ("horizon_sessions", pa.int32()),
            ("matured_on", pa.date32()),
            ("realized_log_return", pa.float64()),
            ("realized_variance", pa.float64()),
            ("pending", pa.bool_()),
            ("pending_reason", pa.string()),
            ("delisting_return_source", pa.string()),
        ]
    else:
        head += [(c, pa.float64()) for c in units]
        head += [("flags", pa.int32())]
    columns = [*head, ("run_id", pa.string()), ("provenance", pa.string())]
    return Panel(
        _from_rows(columns, rows),
        _provenance(
            "forecast_realized",
            None,
            run_ids=[r["run_id"] for r in rows],
            notes=notes,
            args=_args(
                security_ids=ids,
                date=day,
                start_date=start,
                end_date=end,
                series=_list(series),
                targets=bool(targets),
                horizon=_list(horizon),
                as_of=as_of_day,
                provenance=rule,
                simple=bool(simple),
                annualize=bool(annualize),
                run_id=None if run_id is None else _parse_run(run_id),
            ),
            as_of=as_of_day.isoformat() if as_of_day else None,
            provenance_rule=rule,
            files=files,
            units=out_units,
            delisting_return_sources=sorted(
                {
                    r["delisting_return_source"]
                    for r in rows
                    if r.get("delisting_return_source")
                }
            ),
        ),
    )


def _estimates(
    cur, *, ids, day, start, end, series, as_of, rule, files, notes, run_id=None
):
    cur.execute(_REALIZED_SERIES_SQL)
    defs = {r["series_code"]: r for r in cur.fetchall()}
    if not defs:
        raise DataSourceError("no realized series is registered")
    if series:
        unknown = [c for c in series if c not in defs]
        if unknown:
            raise DataSourceError(
                f"no realized series {', '.join(unknown)} "
                f"({_nearest(unknown[0], sorted(defs), 'series')})"
            )
        codes = list(dict.fromkeys(series))
    else:
        codes = sorted(defs)
    origins, more = _value_origins(
        cur,
        run_id=run_id,
        dataset="security_realized",
        model_id=None,
        what="the realized set",
        day=day,
        start=start,
        end=end,
        as_of=as_of,
        rule=rule,
    )
    notes.extend(more)
    table = _read_designated(
        cur,
        dataset="security_realized",
        model_id=None,
        origins=origins,
        ids=ids,
        columns=[*codes, "flags"],
        files=files,
        pinned=None if run_id is None else next(iter(origins.values()))[0],
    )
    rows = [] if table is None else table.to_pylist()
    if not rows:
        raise DataSourceError(
            "no realized estimate of the securities named is stored at those origins"
        )
    for r in rows:
        r["provenance"] = origins[r["origin_date"]][1]
    return rows, {c: defs[c]["unit"] for c in codes}


def _targets(cur, *, ids, start, end, horizon, as_of, rule, files, notes, run_id=None):
    horizons = [int(h) for h in _list(horizon) or []]
    if as_of is not None and start > as_of:
        raise DataSourceError(f"the origins start on {start}, after the as-of {as_of}")
    pinned = None
    if run_id is not None:
        r = _pinned_run(
            cur, run_id, model_id=None, what="the realized targets", rule=rule
        )
        pinned = r["run_id"]
        notes.append(_run_note(r))
    filters = [("origin_date", ">=", start), ("origin_date", "<=", end)]
    if ids is not None:
        filters.append(("security_id", "in", ids))
    if horizons:
        filters.append(("horizon_sessions", "in", horizons))
    table, parts = _read_files(
        cur,
        dataset="security_target",
        model_id=None,
        start=start,
        end=end,
        runs=None if pinned is None else [pinned],
        columns=["security_id", "origin_date", *_TARGET_COLUMNS, "run_id"],
        filters=filters,
        files=files,
        pinned=pinned,
    )
    if table is None or table.num_rows == 0:
        raise DataSourceError(
            f"no realized target is loaded for origins {start} to {end}"
            + (
                f" from run {pinned}"
                if pinned
                else ": a target is stored once a score run has scored its forecast"
            )
        )
    cur.execute(_RUN_SQL, {"runs": sorted({p["run_id"] for p in parts})})
    runs = {r["run_id"]: r for r in cur.fetchall()}
    latest: dict = {}
    for r in table.to_pylist():
        key = (r["security_id"], r["origin_date"], r["horizon_sessions"])
        held = latest.get(key)
        if held is None or (
            runs[r["run_id"]]["loaded_at"],
            r["run_id"],
        ) > (runs[held["run_id"]]["loaded_at"], held["run_id"]):
            latest[key] = r
    rows = [latest[k] for k in sorted(latest)]
    if as_of is not None:
        before = len(rows)
        rows = [r for r in rows if r["matured_on"] <= as_of]
        if before != len(rows):
            notes.append(
                f"{before - len(rows)} targets maturing after {as_of} are not read"
            )
    for r in rows:
        r["provenance"] = runs[r["run_id"]]["provenance"]
    if rule != "any":
        rows = [r for r in rows if r["provenance"] == rule]
    if not rows:
        raise DataSourceError(
            f"no {'' if rule == 'any' else rule + ' '}realized target of origins "
            f"{start} to {end} has matured" + (f" as of {as_of}" if as_of else "")
        )
    pending = sum(1 for r in rows if r["pending"])
    if pending:
        reasons = sorted({r["pending_reason"] for r in rows if r["pending"]})
        notes.append(
            f"{pending} targets are pending ({', '.join(reasons)}): returned as "
            "pending with null values, never scored without fu's delisting return"
        )
    return rows, {
        "realized_log_return": "log_return",
        "realized_variance": "variance_over_horizon",
    }


#: The reads by name, for ``duk forecast`` and the MCP tools.
# ---------------------------------------------------------------------------
# The CMA model's small tables: forecast_cma, forecast_covariance
# ---------------------------------------------------------------------------
#: The CMA horizons in sessions, by years (norn methodology §8: 252 · Y).
CMA_HORIZONS = {3: 756, 5: 1260, 10: 2520}
#: The statistics of a CMA row (migration 0068), in the order they are shown.
CMA_STATISTICS = (
    "exp_return_geo",
    "exp_return_arith",
    "volatility",
    "outcome_p05",
    "outcome_p25",
    "outcome_p75",
    "outcome_p95",
    "assumption_low",
    "assumption_high",
)
#: The reverse-optimization cross-check is a table of its own (migration 0068):
#: an implied return is never read as a CMA.
CROSS_CHECK_METHOD = "reverse_optimization"
#: Months in a year: what --annualize scales a monthly covariance by.
ANNUAL_MONTHS = 12

_CLASSES_SQL = """
    SELECT code, name, construction, gap_note
      FROM mart.v_forecast_asset_class_def
     ORDER BY code
"""

_CMA_SQL = """
    SELECT c.series_code, c.asset_class_code, c.origin_date, c.horizon_sessions,
           c.statistic, c.value, c.assumptions, c.gap_note, c.run_id::text AS run_id,
           c.provenance
      FROM mart.v_forecast_cma c
     WHERE c.model_id = %(model_id)s
       AND c.origin_date = ANY(%(origins)s::date[])
       AND c.series_code = ANY(%(series)s)
       AND c.horizon_sessions = ANY(%(horizons)s)
       AND (%(classes)s::text[] IS NULL OR c.asset_class_code = ANY(%(classes)s))
     ORDER BY c.origin_date, c.asset_class_code, c.series_code, c.horizon_sessions
"""

_COVARIANCE_SQL = """
    SELECT series_code, method, origin_date, n_classes, class_codes, packed_upper,
           n_months, shrinkage, psd_min_eig, run_id::text AS run_id, provenance
      FROM mart.v_forecast_asset_class_covariance
     WHERE model_id = %(model_id)s AND series_id = %(series_id)s
       AND origin_date = %(origin)s
"""


def _cma_model(cur, model: Optional[str], read: str) -> dict:
    m = _resolve_model(cur, model)
    if m["family"] != "cma":
        raise DataSourceError(
            f"{read}: {m['name']}@{m['version']} is a {m['family']} model; the CMAs "
            "and the covariance are a cma model's (--model us_cma_v1)"
        )
    return m


def _cma_horizons(horizon) -> list[int]:
    """``--horizon 3y|5y|10y`` (or the sessions, 756, 1260, 2520); all three for
    none. Any other is refused, never interpolated."""
    named = _list(horizon)
    if not named:
        return sorted(CMA_HORIZONS.values())
    out = []
    for h in named:
        text = str(h).strip().lower()
        years = text[:-1] if text.endswith("y") else None
        if years is not None and years.isdigit() and int(years) in CMA_HORIZONS:
            out.append(CMA_HORIZONS[int(years)])
        elif text.isdigit() and int(text) in CMA_HORIZONS.values():
            out.append(int(text))
        else:
            raise DataSourceError(
                f"horizon {h!r}: a CMA's horizons are 3y, 5y and 10y "
                "(756, 1260 and 2520 sessions)"
            )
    return sorted(set(out))


def _cma_series(m: dict) -> tuple[dict[str, list[dict]], list[str]]:
    """The CMA series each class may be served by (ADR 0044 §2, by class): every
    series of target ``cma`` but the cross-check. With a method named, its series
    alone; else the active challengers. The benchmark is a past average, so it is
    served for want of a method only while the version has no active challenger at
    all (said in a note): beside approved forecasts it would pass for one, for a
    class none covers or at an origin where a class's own was refused. Returns the
    candidates by role and the notes; which class each serves is the rows'."""
    where = f"{m['name']}@{m['version']}"
    pool = [
        s
        for s in m["series"]
        if s["target"] == "cma" and s["method"] != CROSS_CHECK_METHOD
    ]
    if not pool:
        raise DataSourceError(f"{where} has no CMA series")
    if m["method"] is not None:
        named = [s for s in pool if s["method"] == m["method"]]
        if not named:
            raise DataSourceError(
                f"{where} has no {m['method']!r} CMA series "
                f"({_nearest(m['method'], sorted({s['method'] for s in pool}), 'method')})"
            )
        notes = [
            f"{s['series_code']} is a candidate series"
            for s in named
            if s["series_status"] == "candidate"
        ]
        return {"named": named}, notes
    active = [
        s for s in pool if s["role"] == "challenger" and s["series_status"] == "active"
    ]
    bench = [s for s in pool if s["role"] == "benchmark"]
    if len(bench) > 1:
        raise DataSourceError(f"{where} has several CMA benchmarks")
    return {"active": active, "benchmark": [] if active else bench}, []


def _cma_choose(
    by_role: dict,
    rows: list[dict],
    where: str,
    *,
    key: str = "asset_class_code",
    what: str = "CMA",
) -> tuple[dict, list[str]]:
    """Per class (per ``key``: an aggregate's or class's code), the series whose
    rows are served: the named method's; else the class's one active challenger,
    else the benchmark. Two active challengers for one class are refused, named."""
    have: dict[str, set[str]] = {}
    for r in rows:
        have.setdefault(r[key], set()).add(r["series_code"])
    chosen: dict[str, str] = {}
    benchmark_for: list[str] = []
    for cls, codes in sorted(have.items()):
        if "named" in by_role:
            pick = [
                s["series_code"] for s in by_role["named"] if s["series_code"] in codes
            ]
            if len(pick) == 1:
                chosen[cls] = pick[0]
            continue
        active = [
            s["series_code"] for s in by_role["active"] if s["series_code"] in codes
        ]
        if len(active) > 1:
            raise DataSourceError(
                f"{where} has several active {what} challengers for {cls}: "
                + ", ".join(active)
                + "; name one with --model NAME@VERSION:METHOD"
            )
        if active:
            chosen[cls] = active[0]
            continue
        bench = [
            s["series_code"] for s in by_role["benchmark"] if s["series_code"] in codes
        ]
        if bench:
            chosen[cls] = bench[0]
            benchmark_for.append(cls)
    notes = []
    if benchmark_for:
        bench_codes = sorted({s["series_code"] for s in by_role["benchmark"]})
        notes.append(
            "no active challenger: serving the benchmark "
            f"{', '.join(bench_codes)} for " + ", ".join(benchmark_for)
        )
    return chosen, notes


def _assumption(doc: dict, name: str) -> Optional[float]:
    for a in doc.get("assumptions") or []:
        if a.get("name") == name:
            return a.get("value")
    return None


@_served
def forecast_cma(
    *,
    dsn: str,
    model: Optional[str] = None,
    date: Optional[str | date] = None,  # noqa: F811 - the flag's name
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
    horizon=None,
    classes: Optional[Sequence[str]] = None,
    as_of: Optional[str | date] = None,
    provenance: Optional[str] = None,
    run_id: Optional[str] = None,
) -> Panel:
    """Capital market assumptions of a cma model version (norn methodology §8;
    migration 0068): one row per class, origin (a month-end), horizon and series,
    the statistics side by side.

    Columns: ``class_code``, ``class_name``, ``origin_date``, ``horizon_years``,
    ``horizon_sessions``, ``series_code``, ``exp_return_geo``,
    ``exp_return_arith``, ``volatility``, ``outcome_p05`` … ``outcome_p95`` (the
    quantiles of the realized annualized geometric return if the CMA were exactly
    right), ``assumption_low`` and ``assumption_high`` (equity's assumption band,
    null for the other classes), ``inflation_assumption``,
    ``real_growth_assumption``, ``gap_note``, ``assumptions`` (the row's building
    blocks and stated assumptions, JSON), then the lineage columns. Annual, decimal.

    The method rule applies class by class: a method named serves its series;
    else each class's one active challenger. The benchmark, a past average, is
    served without being named only by a version with no active challenger (a note
    says so); beside active ones, a class or origin without a forecast has no row
    and a note. The reverse-optimization cross-check is never a CMA and is not
    served here. A class with no figure at an origin is named in the notes.
    ``date`` (a month-end origin), ``start_date``..``end_date``, or neither (the
    latest); ``as_of``: nothing after it (ADR 0040 §5). ``run_id``: that run's
    origins only, which the small tables hold while it is designated for them."""
    import pyarrow as pa

    rule = _provenance_rule(provenance)
    day, start, end, as_of_day = _window_args(
        date, start_date, end_date, as_of, "forecast_cma"
    )
    horizons = _cma_horizons(horizon)
    wanted = _list(classes)
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _cma_model(cur, model, "forecast_cma")
        where = f"{m['name']}@{m['version']}"
        by_role, notes = _cma_series(m)
        cur.execute(_CLASSES_SQL)
        known = {r["code"]: r for r in cur.fetchall()}
        if wanted:
            unknown = [c for c in wanted if c not in known]
            if unknown:
                raise DataSourceError(
                    f"unknown asset class {unknown[0]!r} "
                    f"({_nearest(unknown[0], sorted(known), 'asset class')})"
                )
        origins, more = _value_origins(
            cur,
            run_id=run_id,
            dataset=None,
            model_id=m["model_id"],
            what=where,
            day=day,
            start=start,
            end=end,
            as_of=as_of_day,
            rule=rule,
        )
        notes += more
        codes = sorted({s["series_code"] for v in by_role.values() for s in v})
        cur.execute(
            _CMA_SQL,
            {
                "model_id": m["model_id"],
                "origins": sorted(origins),
                "series": codes,
                "horizons": horizons,
                "classes": wanted,
            },
        )
        found = cur.fetchall()
    if not found:
        raise DataSourceError(
            f"{where} has no CMA "
            + ("of " + ", ".join(codes) + " " if codes else "")
            + f"at the origins read ({min(origins)} to {max(origins)})"
            + (" for " + ", ".join(wanted) if wanted else "")
            + ": every class was refused there, or the series is another's "
            "(name a method with --model NAME@VERSION:METHOD)"
        )
    chosen, more = _cma_choose(by_role, found, where)
    notes += more
    wide: dict[tuple, dict] = {}
    for r in found:
        if chosen.get(r["asset_class_code"]) != r["series_code"]:
            continue
        key = (r["origin_date"], r["asset_class_code"], r["horizon_sessions"])
        row = wide.get(key)
        if row is None:
            doc = r["assumptions"] if isinstance(r["assumptions"], dict) else {}
            cls = known.get(r["asset_class_code"], {})
            run, prov = origins[r["origin_date"]]
            row = wide[key] = {
                "class_code": r["asset_class_code"],
                "class_name": cls.get("name"),
                "origin_date": r["origin_date"],
                "horizon_years": r["horizon_sessions"] // ANNUAL_SESSIONS,
                "horizon_sessions": r["horizon_sessions"],
                "series_code": r["series_code"],
                **{stat: None for stat in CMA_STATISTICS},
                "inflation_assumption": _assumption(doc, "inflation"),
                "real_growth_assumption": _assumption(doc, "real_growth"),
                "gap_note": r["gap_note"] or None,
                "assumptions": _json_text(doc),
                "run_id": r["run_id"],
                "model_name": m["name"],
                "model_version": m["version"],
                "config_hash": m["config_hash"],
                "method": next(
                    s["method"]
                    for s in m["series"]
                    if s["series_code"] == r["series_code"]
                ),
                "provenance": r["provenance"],
            }
            if (run, prov) != (r["run_id"], r["provenance"]):
                raise DataSourceError(
                    f"{where} on {r['origin_date']}: the CMA row's run {r['run_id']} is "
                    f"not the designated {run}; reload the run (fafnir forecast load)"
                )
        row[r["statistic"]] = r["value"]
    rows = sorted(
        wide.values(),
        key=lambda r: (r["origin_date"], r["class_code"], r["horizon_sessions"]),
    )
    asked = wanted or sorted(known)
    without = False
    for origin in sorted(origins):
        served = {r["class_code"] for r in rows if r["origin_date"] == origin}
        absent = [c for c in asked if c not in served]
        if absent:
            without = True
            notes.append(f"no CMA on {origin} for " + ", ".join(absent))
    past = [
        s["method"]
        for s in m["series"]
        if s["target"] == "cma"
        and s["method"] != CROSS_CHECK_METHOD
        and s["role"] == "benchmark"
    ]
    if without and by_role.get("active") and past:
        notes.append(
            "a class without a forecast is not served its past average; read that by "
            f"name (--model {where}:{past[0]})"
        )
    columns = [
        ("class_code", pa.string()),
        ("class_name", pa.string()),
        ("origin_date", pa.date32()),
        ("horizon_years", pa.int32()),
        ("horizon_sessions", pa.int32()),
        ("series_code", pa.string()),
        *((stat, pa.float64()) for stat in CMA_STATISTICS),
        ("inflation_assumption", pa.float64()),
        ("real_growth_assumption", pa.float64()),
        ("gap_note", pa.string()),
        ("assumptions", pa.string()),
        *_lineage_columns(),
    ]
    return Panel(
        _from_rows(columns, rows),
        _provenance(
            "forecast_cma",
            m,
            run_ids=[r["run_id"] for r in rows],
            notes=notes,
            args=_args(
                model=model,
                date=day,
                start_date=start,
                end_date=end,
                horizon=horizons,
                classes=wanted,
                as_of=as_of_day,
                provenance=rule,
                run_id=None if run_id is None else _parse_run(run_id),
            ),
            as_of=None if as_of_day is None else as_of_day.isoformat(),
            as_of_rule=AS_OF_NOTE if as_of_day is not None else None,
            provenance_rule=rule,
            units="annual, decimal (0.06 is 6%)",
        ),
    )


@_served
def forecast_covariance(
    *,
    dsn: str,
    model: Optional[str] = None,
    date: Optional[str | date] = None,  # noqa: F811 - the flag's name
    as_of: Optional[str | date] = None,
    provenance: Optional[str] = None,
    correlation: bool = False,
    annualize: bool = False,
    run_id: Optional[str] = None,
) -> Panel:
    """The asset-class covariance of a cma model version at one month-end origin
    (``date``, else the latest on or before ``as_of``), unpacked: one row per
    class, ``class_code`` then a column per class in the matrix's order, then the
    lineage columns. Covariances of monthly log returns; ``annualize`` scales by
    12; ``correlation`` gives the correlations instead (a correlation has no
    unit, so the two are not taken together).

    The method rule picks the series (``:lw``, the Ledoit-Wolf benchmark, or
    ``:ewma``). ``n_months``, ``psd_min_eig`` and ``shrinkage`` are in the
    provenance block, with the classes not in the matrix. ``run_id``: that run's
    matrix, while it is designated for the origin."""
    import math

    import pyarrow as pa

    if correlation and annualize:
        raise DataSourceError(
            "forecast_covariance: a correlation has no unit to annualize; take "
            "--correlation or --annualize"
        )
    rule = _provenance_rule(provenance)
    day, _, _, as_of_day = _window_args(date, None, None, as_of, "forecast_covariance")
    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _cma_model(cur, model, "forecast_covariance")
        where = f"{m['name']}@{m['version']}"
        s, notes = _choose_series(m, target="covariance", level="asset_class")
        origins, more = _value_origins(
            cur,
            run_id=run_id,
            dataset=None,
            model_id=m["model_id"],
            what=where,
            day=day,
            start=None,
            end=None,
            as_of=as_of_day,
            rule=rule,
        )
        notes += more
        (origin,) = origins
        cur.execute(
            _COVARIANCE_SQL,
            {"model_id": m["model_id"], "series_id": s["series_id"], "origin": origin},
        )
        found = cur.fetchone()
        cur.execute(_CLASSES_SQL)
        known = [r["code"] for r in cur.fetchall()]
    if found is None:
        raise DataSourceError(
            f"{where} has no {s['series_code']} matrix on {origin}: too few classes "
            "had the months it needs there, or the run refused it"
        )
    run, prov = origins[origin]
    if found["run_id"] != run:
        raise DataSourceError(
            f"{where} on {origin}: the matrix's run {found['run_id']} is not the "
            f"designated {run}; reload the run (fafnir forecast load)"
        )
    codes = list(found["class_codes"])
    n = int(found["n_classes"])
    packed = [float(v) for v in found["packed_upper"]]
    if len(codes) != n or len(packed) != n * (n + 1) // 2:
        raise DataSourceError(f"{where} on {origin}: the stored matrix is not whole")
    matrix = [[0.0] * n for _ in range(n)]
    k = 0
    for i in range(n):
        for j in range(i, n):
            matrix[i][j] = matrix[j][i] = packed[k]
            k += 1
    if correlation:
        sd = [math.sqrt(matrix[i][i]) for i in range(n)]
        matrix = [[matrix[i][j] / (sd[i] * sd[j]) for j in range(n)] for i in range(n)]
    elif annualize:
        matrix = [[v * ANNUAL_MONTHS for v in row] for row in matrix]
    absent = [c for c in known if c not in codes]
    if absent:
        notes.append("not in the matrix on " + f"{origin}: " + ", ".join(absent))
    rows = [
        {
            "class_code": codes[i],
            **{codes[j]: matrix[i][j] for j in range(n)},
            "run_id": run,
            "model_name": m["name"],
            "model_version": m["version"],
            "config_hash": m["config_hash"],
            "method": s["method"],
            "provenance": prov,
        }
        for i in range(n)
    ]
    columns = [
        ("class_code", pa.string()),
        *((c, pa.float64()) for c in codes),
        *_lineage_columns(),
    ]
    unit = (
        "correlation"
        if correlation
        else (
            "annual covariance of log returns (monthly x 12)"
            if annualize
            else "monthly covariance of log returns"
        )
    )
    return Panel(
        _from_rows(columns, rows),
        _provenance(
            "forecast_covariance",
            m,
            run_ids=[run],
            notes=notes,
            args=_args(
                model=model,
                date=day,
                as_of=as_of_day,
                provenance=rule,
                correlation=bool(correlation),
                annualize=bool(annualize),
                run_id=None if run_id is None else _parse_run(run_id),
            ),
            origin_date=origin.isoformat(),
            series_code=s["series_code"],
            n_classes=n,
            n_months=found["n_months"],
            shrinkage=found["shrinkage"],
            psd_min_eig=found["psd_min_eig"],
            units=unit,
            as_of=None if as_of_day is None else as_of_day.isoformat(),
            provenance_rule=rule,
        ),
    )


# ---------------------------------------------------------------------------
# Aggregate and asset-class volatility: forecast_vol at those levels
# ---------------------------------------------------------------------------
_ENTITY_SQL = {
    "aggregate": "SELECT code FROM mart.v_forecast_aggregate_def ORDER BY code",
    "asset_class": "SELECT code FROM mart.v_forecast_asset_class_def ORDER BY code",
}

_AGGREGATE_FORECAST_SQL = """
    SELECT series_code, level, entity_code, origin_date, horizon_sessions, variance,
           long_run_variance, blend_weight, input_dq, flags, run_id::text AS run_id,
           provenance
      FROM mart.v_forecast_aggregate_forecast
     WHERE model_id = %(model_id)s AND level = %(level)s
       AND origin_date = ANY(%(origins)s::date[])
       AND series_code = ANY(%(series)s)
       AND horizon_sessions = ANY(%(horizons)s)
       AND (%(entities)s::text[] IS NULL OR entity_code = ANY(%(entities)s))
     ORDER BY entity_code, origin_date, series_code, horizon_sessions
"""


def _entity_series(m: dict, level: str) -> tuple[dict[str, list[dict]], list[str]]:
    """The variance series that may serve each aggregate or class (the method
    rule class by class, as :func:`_cma_series` for the CMAs)."""
    where = f"{m['name']}@{m['version']}"
    pool = [s for s in m["series"] if s["target"] == "variance" and s["level"] == level]
    if not pool:
        raise DataSourceError(
            f"{where} has no {level.replace('_', '-')} volatility series. The long "
            "horizons of aggregates and asset classes (756, 1260 and 2520 sessions) "
            "are a cma model's (--model us_cma_v1); their daily volatility waits on "
            "a run that writes aggregate_state"
        )
    if m["method"] is not None:
        named = [s for s in pool if s["method"] == m["method"]]
        if not named:
            raise DataSourceError(
                f"{where} has no {m['method']!r} {level} volatility series "
                f"({_nearest(m['method'], sorted({s['method'] for s in pool}), 'method')})"
            )
        notes = [
            f"{s['series_code']} is a candidate series"
            for s in named
            if s["series_status"] == "candidate"
        ]
        return {"named": named}, notes
    active = [
        s for s in pool if s["role"] == "challenger" and s["series_status"] == "active"
    ]
    bench = [s for s in pool if s["role"] == "benchmark"]
    return {"active": active, "benchmark": bench}, []


def _entity_vol(
    *,
    dsn: str,
    model: Optional[str],
    level: str,
    entities: Optional[list],
    day: Optional[date],
    start: Optional[date],
    end: Optional[date],
    horizon,
    as_of: Optional[date],
    rule: str,
    run_id: Optional[str],
) -> Panel:
    """forecast_vol for aggregates and asset classes: the stored month-end
    horizons of ``forecast.aggregate_forecast`` (VM-A7's small tables)."""
    import math

    import pyarrow as pa

    with _connect(dsn) as conn, conn.cursor() as cur:
        m = _resolve_model(cur, model)
        where = f"{m['name']}@{m['version']}"
        by_role, notes = _entity_series(m, level)
        pool = [s for v in by_role.values() for s in v]
        codes = sorted({s["series_code"] for s in pool})
        offered = sorted({int(h) for s in pool for h in s["stored_horizons"] or []})
        horizons, _ = _requested_horizons(horizon, offered, offered, ", ".join(codes))
        cur.execute(_ENTITY_SQL[level])
        known = [r["code"] for r in cur.fetchall()]
        if entities:
            unknown = [c for c in entities if c not in known]
            if unknown:
                raise DataSourceError(
                    f"unknown {level.replace('_', ' ')} {unknown[0]!r} "
                    f"({_nearest(unknown[0], known, level.replace('_', ' '))})"
                )
        if not pool:
            raise DataSourceError(
                f"{where} has no {level} volatility series that can serve without a "
                "method named: name one with --model NAME@VERSION:METHOD"
            )
        origins, more = _value_origins(
            cur,
            run_id=run_id,
            dataset=None,
            model_id=m["model_id"],
            what=where,
            day=day,
            start=start,
            end=end,
            as_of=as_of,
            rule=rule,
        )
        notes += more
        cur.execute(
            _AGGREGATE_FORECAST_SQL,
            {
                "model_id": m["model_id"],
                "level": level,
                "origins": sorted(origins),
                "series": codes,
                "horizons": horizons,
                "entities": entities,
            },
        )
        found = cur.fetchall()
    if not found:
        raise DataSourceError(
            f"{where} has no {level} volatility of {', '.join(codes)} at the origins "
            f"read ({min(origins)} to {max(origins)})"
            + (" for " + ", ".join(entities) if entities else "")
            + ": the run refused them there, or too short a history"
        )
    chosen, more = _cma_choose(
        by_role, found, where, key="entity_code", what=f"{level} volatility"
    )
    notes += more
    methods = {s["series_code"]: s["method"] for s in m["series"]}
    out = []
    for r in found:
        if chosen.get(r["entity_code"]) != r["series_code"]:
            continue
        run, prov = origins[r["origin_date"]]
        if (run, prov) != (r["run_id"], r["provenance"]):
            raise DataSourceError(
                f"{where} on {r['origin_date']}: the {r['entity_code']} row's run "
                f"{r['run_id']} is not the designated {run}; reload the run "
                "(fafnir forecast load)"
            )
        h = int(r["horizon_sessions"])
        out.append(
            {
                "level": level,
                "entity_code": r["entity_code"],
                "origin_date": r["origin_date"],
                "series_code": r["series_code"],
                "horizon_sessions": h,
                "variance": r["variance"],
                "volatility": math.sqrt(r["variance"]),
                "volatility_ann": math.sqrt(ANNUAL_SESSIONS / h * r["variance"]),
                "source": "stored",
                "blend_weight": r["blend_weight"],
                "long_run_variance": r["long_run_variance"],
                "flags": r["flags"],
                "run_id": run,
                "model_name": m["name"],
                "model_version": m["version"],
                "config_hash": m["config_hash"],
                "method": methods.get(r["series_code"]),
                "provenance": prov,
                "input_dq": r["input_dq"],
            }
        )
    served = {r["horizon_sessions"] for r in out}
    missing = [h for h in horizons if h not in served]
    if missing:
        notes.append(
            f"no {level} volatility at horizon {', '.join(map(str, missing))} at "
            "these origins"
        )
    asked = entities or known
    for origin in sorted(origins):
        have = {r["entity_code"] for r in out if r["origin_date"] == origin}
        absent = [c for c in asked if c not in have]
        if absent:
            notes.append(f"no {level} volatility on {origin} for " + ", ".join(absent))
    if any(r["blend_weight"] is not None for r in out):
        notes.append(
            "the long horizons are blended toward the fit's long-run variance "
            "(long_run_variance; norn methodology §6.6): blend_weight is the weight "
            "on it at the horizon's last session"
        )
    if as_of is not None:
        notes.append(f"as of {as_of} ({AS_OF_NOTE})")
    out.sort(key=lambda x: (x["entity_code"], x["origin_date"], x["horizon_sessions"]))
    columns = _value_columns(
        [
            ("level", pa.string()),
            ("entity_code", pa.string()),
            ("origin_date", pa.date32()),
            ("series_code", pa.string()),
            ("horizon_sessions", pa.int32()),
            ("variance", pa.float64()),
            ("volatility", pa.float64()),
            ("volatility_ann", pa.float64()),
            ("source", pa.string()),
            ("blend_weight", pa.float64()),
            ("long_run_variance", pa.float64()),
            ("flags", pa.int32()),
        ]
    )
    pinned = None if run_id is None else next(iter(origins.values()))[0]
    return Panel(
        _from_rows(columns, out),
        _provenance(
            "forecast_vol",
            m,
            run_ids=[r["run_id"] for r in out],
            notes=notes,
            args=_args(
                model=model,
                level=level,
                entities=entities,
                date=day,
                start_date=start,
                end_date=end,
                horizon=horizons,
                as_of=as_of,
                provenance=rule,
                run_id=pinned,
            ),
            as_of=as_of.isoformat() if as_of else None,
            provenance_rule=rule,
            origins=_span(origins),
            units={
                "variance": "variance of the log total return over the horizon, "
                "decimal",
                "volatility": "its square root",
                "volatility_ann": "sqrt(252 / h x variance)",
                "long_run_variance": "per session, decimal",
            },
        ),
    )


READS = {
    "models": forecast_models,
    "series": forecast_series,
    "runs": forecast_runs,
    "realized": forecast_realized,
    "vol": forecast_vol,
    "var": forecast_var,
    "returns": forecast_returns,
    "accuracy": forecast_accuracy,
    "diagnostics": forecast_diagnostics,
    "cma": forecast_cma,
    "covariance": forecast_covariance,
}
