"""
The duk forecast API (fafnir ADRs 0040, 0044; VM-A9).

Reads of what ``fafnir forecast load`` stored from norn's runs: the registry (model
versions and their series), the run records, accuracy aggregates and diagnostics
from the ``forecast`` schema's ``mart`` views; the forecasts themselves, with their
horizons derived on read (:mod:`duk.datasource.forecast_horizons`), join this
module read by read. Each read returns a :class:`~duk.datasource.base.Panel`: an
Arrow table, and a **provenance** block naming the model version, what was asked,
the runs the rows came from, the as-of and provenance rules applied, and notes on
what the rows cannot say.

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
from datetime import date, datetime, timezone
from typing import Any, Optional, Sequence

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
            + ("no benchmark" if not bench else "several benchmarks")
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
    if isinstance(values, (str, int)):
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


#: The reads by name, for ``duk forecast`` and the MCP tools.
READS = {
    "models": forecast_models,
    "series": forecast_series,
    "runs": forecast_runs,
    "accuracy": forecast_accuracy,
    "diagnostics": forecast_diagnostics,
}
