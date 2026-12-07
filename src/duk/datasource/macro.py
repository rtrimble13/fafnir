"""
The indicator reads (fafnir ADR 0032 §3-§5, ADR 0033 §1-§4 and §7; migrations 0058
and 0060).

Two bulk reads of the economic indicators, each a
:class:`~duk.datasource.base.Panel` that unpacks as ``(table, lineage)``:

- ``panel_indicators``: the named series (or a panel's), as of a date or latest,
  on a grid (``native``, ``session``, ``month_end``), transformed (``level``,
  ``diff``, ``pct``, ``log_diff``, ``yoy``), from ``mart.fn_indicator_transform``.
- ``panel_indicator_vintages``: the revision history of stored series known as of a
  date, or every vintage (``latest``), from ``mart.fn_indicator_vintages``.

Neither has a default for *when*: a call gives ``as_of`` or ``latest=True``, and is
refused with neither or both, because these reads feed models (ADR 0032 §4). An
as-of read is ``real_time="strict"`` unless it says ``"dated"``; a latest read has no
real-time mode and its lineage block says ``latest (revised)``.

``value`` is float64 for a statistical consumer; ``value_exact``, ``level_exact`` and
``base_exact`` (and ``value_text`` in the vintages) are the exact NUMERIC as decimal
text, for a consumer that does not use binary floats (portable's invariant 1).

These reads are not served over the HTTP API (``duk.datasource.db.SERVED_READS``):
ADR 0034 restricts a ``third_party`` series to the owner's own keys, and that gate,
``duk macro``, the API and MCP are EI-6's (rtrimble13/fafnir#341, #342). Over a DSN
they read only ``mart``.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Optional

from duk.datasource.base import DataSourceError, Panel
from duk.datasource.db import _connect, _lineage, _lineage_source, _parse_date

#: Rows fetched per round trip from a server-side cursor.
_FETCH = 50_000

GRIDS = ("native", "session", "month_end")
TRANSFORMS = ("level", "diff", "pct", "log_diff", "yoy")
REAL_TIME = ("strict", "dated")

#: The SQLSTATEs the mart functions refuse a read with: their message is the answer.
_REFUSALS = {"22023", "P0002", "0A000", "22000", "22012"}


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------
def _when(as_of, latest, real_time, read: str) -> tuple[Optional[date], Optional[str]]:
    """``(as_of, real_time)`` checked: as of a date (strict unless dated), or latest
    with no real-time mode. Neither, or both, is refused."""
    if latest not in (True, False):
        raise DataSourceError(f"{read}: latest is True or False, not {latest!r}")
    when = _parse_date(as_of, "as-of date")
    if (when is None) == (not latest):
        raise DataSourceError(
            f"{read} reads as of a date or latest, and says which: give as_of, or "
            "latest=True, and not both (fafnir ADR 0032 §4)"
        )
    if latest:
        if real_time is not None:
            raise DataSourceError(
                f"{read}: a latest read has no real-time mode; it is the revised "
                "history, latest (revised)"
            )
        return None, None
    mode = "strict" if real_time is None else real_time
    if mode not in REAL_TIME:
        raise DataSourceError(f"{read}: real_time is strict or dated, not {mode!r}")
    return when, mode


def _codes(codes) -> list[str]:
    if codes is None:
        return []
    if isinstance(codes, str):
        raise DataSourceError("codes is a list of series codes, not one string")
    out = sorted({str(c) for c in codes})
    if not out:
        raise DataSourceError("codes is empty: name at least one series, or none")
    return out


def _refusal(exc: Exception) -> Optional[DataSourceError]:
    """A mart function's refusal, or a warehouse without these reads, as the
    message a caller acts on."""
    state = getattr(exc, "sqlstate", None)
    if state in ("42P01", "42883"):
        return DataSourceError(
            "this warehouse has no indicator reads: they arrive with fafnir migration "
            "0058 (`fafnir db migrate` on the host)"
        )
    if state == "42703" and "basis" in (
        getattr(getattr(exc, "diag", None), "message_primary", None) or str(exc)
    ):
        return DataSourceError(
            "this warehouse's NBER turns have no basis (announced or stated): it "
            "arrives with fafnir migration 0060 (`fafnir db migrate` on the host)"
        )
    if state in _REFUSALS:
        diag = getattr(exc, "diag", None)
        return DataSourceError(getattr(diag, "message_primary", None) or str(exc))
    return None


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
def _read(conn, sql: str, params: dict, columns: list[tuple[str, Any]]):
    """``sql``'s rows as an Arrow table, a batch at a time through a server-side
    cursor, typed by ``columns``."""
    import pyarrow as pa
    from psycopg.rows import tuple_row

    schema = pa.schema(columns)
    batches = []
    with conn.cursor(name="duk_macro") as cur:
        cur.row_factory = tuple_row
        cur.execute(sql, params)
        while True:
            chunk = cur.fetchmany(_FETCH)
            if not chunk:
                break
            batches.append(
                pa.record_batch(
                    [
                        pa.array(list(values), type=kind)
                        for (_, kind), values in zip(columns, zip(*chunk))
                    ],
                    schema=schema,
                )
            )
    return pa.Table.from_batches(batches, schema=schema)


def _unique(table, name: str) -> list:
    """The distinct non-null values of a list column, sorted."""
    import pyarrow.compute as pc

    if not table.num_rows:
        return []
    flat = pc.list_flatten(table.column(name))
    return sorted(v for v in pc.unique(flat).to_pylist() if v is not None)


_LANDING_SQL = """
    SELECT landing_id, code, source, contract, contract_version, dismal_version,
           payload_sha256, ingestion_run_id
      FROM mart.v_indicator_landing
     WHERE landing_id = ANY(%(ids)s::bigint[])
     ORDER BY landing_id
"""

_SERIES_SQL = """
    SELECT code, source, frequency, units, derivation, derivation_version, inputs,
           composite_of
      FROM mart.v_indicator_series
     WHERE code = ANY(%(codes)s)
     ORDER BY code COLLATE "C"
"""

_STATE_SQL = """
    SELECT code, panel, state, relation, vintages, observations, last_obs_date,
           last_available_on, max_ingestion_run_id, latest_loaded_at
      FROM mart.v_indicator_state
     WHERE code = ANY(%(codes)s)
     ORDER BY code COLLATE "C"
"""

_TREASURY_STATE_SQL = """
    SELECT series_code, max_ingestion_run_id, latest_loaded_at, observations
      FROM mart.v_treasury_rate_state
     WHERE series_code = ANY(%(codes)s)
     ORDER BY series_code COLLATE "C"
"""

_NBER_SQL = """
    SELECT turn_month, turn_type, announced_on, basis, source_ref, source_commit
      FROM mart.v_nber_turn_announcement
     WHERE (turn_type || ' ' || turn_month::text) = ANY(%(turns)s)
     ORDER BY turn_month, turn_type COLLATE "C"
"""

_NBER_STATE_SQL = """
    SELECT count(*) AS turns, max(loaded_at) AS latest_loaded_at
      FROM mart.v_nber_turn_announcement
"""


def _iso(value):
    return None if value is None else value.isoformat()


def _derivations(cur, codes: list[str]) -> tuple[list[dict], list[str], list[str]]:
    """The derivations behind ``codes``, legs included, and every stored indicator
    and Treasury series they reach."""
    seen: dict[str, dict] = {}
    stored: set[str] = set()
    treasury: set[str] = set()
    todo = list(codes)
    while todo:
        cur.execute(_SERIES_SQL, {"codes": todo})
        todo = []
        for row in cur.fetchall():
            if row["source"] != "derived":
                stored.add(row["code"])
                continue
            seen[row["code"]] = {
                "code": row["code"],
                "derivation": row["derivation"],
                "derivation_version": row["derivation_version"],
                "inputs": list(row["inputs"] or []),
            }
            for item in row["inputs"] or []:
                kind, _, code = item.partition(":")
                if kind == "treasury":
                    treasury.add(code)
                elif code not in seen and code not in stored:
                    todo.append(code)
    return (
        [seen[c] for c in sorted(seen)],
        sorted(stored),
        sorted(treasury),
    )


def _inputs(cur, table, codes: list[str]) -> tuple[dict, list[dict], dict]:
    """The lineage block's ``inputs`` (what the rows read: runs, landed documents,
    dismal versions, derivations, Treasury series, NBER turns), its ``sources``
    (the state of each table behind them) and the per-series ``state``."""
    derivations, stored, treasury = _derivations(cur, codes)
    landing_ids = _unique(table, "landing_ids")
    cur.execute(_LANDING_SQL, {"ids": landing_ids})
    landed = [
        {
            "landing_id": r["landing_id"],
            "code": r["code"],
            "source": r["source"],
            "contract": r["contract"],
            "contract_version": r["contract_version"],
            "dismal_version": r["dismal_version"],
            "payload_sha256": r["payload_sha256"],
            "ingestion_run_id": r["ingestion_run_id"],
        }
        for r in cur.fetchall()
    ]
    turns = _unique(table, "nber_turns")
    cur.execute(_NBER_SQL, {"turns": turns})
    nber = [
        {
            "turn_month": _iso(r["turn_month"]),
            "turn_type": r["turn_type"],
            "announced_on": _iso(r["announced_on"]),
            "basis": r["basis"],
            "source_ref": r["source_ref"],
            "source_commit": r["source_commit"],
        }
        for r in cur.fetchall()
    ]
    inputs = {
        "ingestion_runs": _unique(table, "ingestion_run_ids"),
        "landing_payloads": landed,
        "dismal_versions": sorted({d["dismal_version"] for d in landed}),
        "derivations": derivations,
        "treasury_series": treasury,
        "treasury_rows_read": len(_unique(table, "treasury_inputs")),
        "nber_turns": nber,
        # Announced and stated turns are counted apart: a stated turn's date is
        # the stated known-from date, not an announcement (migration 0060).
        "nber_turn_counts": {
            basis: sum(t["basis"] == basis for t in nber)
            for basis in ("announced", "stated")
        },
    }

    state_codes = sorted(set(codes) | set(stored) | {d["code"] for d in derivations})
    cur.execute(_STATE_SQL, {"codes": state_codes})
    state_rows = cur.fetchall()
    state = {
        r["code"]: {
            "panel": r["panel"],
            "state": r["state"],
            "relation": r["relation"],
            "vintages": r["vintages"],
            "observations": r["observations"],
            "last_obs_date": _iso(r["last_obs_date"]),
            "last_available_on": _iso(r["last_available_on"]),
            "max_ingestion_run_id": r["max_ingestion_run_id"],
            "latest_loaded_at": _iso(r["latest_loaded_at"]),
        }
        for r in state_rows
    }
    held = [r for r in state_rows if r["relation"] == "core.indicator_vintage"]
    sources = [
        _lineage_source(
            "core.indicator_vintage",
            max(
                (
                    r["max_ingestion_run_id"]
                    for r in held
                    if r["max_ingestion_run_id"] is not None
                ),
                default=None,
            ),
            max(
                (
                    r["latest_loaded_at"]
                    for r in held
                    if r["latest_loaded_at"] is not None
                ),
                default=None,
            ),
            rows=sum(r["vintages"] or 0 for r in held),
        )
    ]
    if treasury:
        cur.execute(_TREASURY_STATE_SQL, {"codes": treasury})
        rows = cur.fetchall()
        sources.append(
            _lineage_source(
                "core.economic_observation",
                max(
                    (
                        r["max_ingestion_run_id"]
                        for r in rows
                        if r["max_ingestion_run_id"] is not None
                    ),
                    default=None,
                ),
                max(
                    (
                        r["latest_loaded_at"]
                        for r in rows
                        if r["latest_loaded_at"] is not None
                    ),
                    default=None,
                ),
                rows=sum(r["observations"] or 0 for r in rows),
            )
        )
    cur.execute(_NBER_STATE_SQL)
    row = cur.fetchone()
    sources.append(
        _lineage_source(
            "core.nber_turn_announcement",
            None,
            row["latest_loaded_at"],
            rows=row["turns"],
        )
    )
    return inputs, sources, state


# ---------------------------------------------------------------------------
# panel_indicators
# ---------------------------------------------------------------------------
_MEMBERS_SQL = """
    SELECT code FROM mart.fn_indicator_panel_members(%(panel)s, %(as_of)s, %(latest)s)
"""

_TRANSFORM_SQL = """
    SELECT code, grid_date, session_date, obs_date, period_end, transform,
           value::float8, value::text, level::text, base_obs_date, base_value::text,
           age_days, vintage_source, realtime_start, available_on, dated_by_rule,
           strict_gap, hindsight, label_basis, derivation_version,
           vintage_ids, landing_ids, ingestion_run_ids, treasury_inputs, nber_turns
      FROM mart.fn_indicator_transform(%(codes)s, %(as_of)s, %(latest)s,
                                       %(real_time)s, %(grid)s, %(transform)s,
                                       %(start)s, %(end)s)
"""


def _transform_columns():
    import pyarrow as pa

    return [
        ("code", pa.string()),
        ("grid_date", pa.date32()),
        ("session_date", pa.date32()),
        ("obs_date", pa.date32()),
        ("period_end", pa.date32()),
        ("transform", pa.string()),
        ("value", pa.float64()),
        ("value_exact", pa.string()),
        ("level_exact", pa.string()),
        ("base_obs_date", pa.date32()),
        ("base_exact", pa.string()),
        ("age_days", pa.int32()),
        ("vintage_source", pa.string()),
        ("realtime_start", pa.date32()),
        ("available_on", pa.date32()),
        ("dated_by_rule", pa.bool_()),
        ("strict_gap", pa.bool_()),
        ("hindsight", pa.bool_()),
        ("label_basis", pa.string()),
        ("derivation_version", pa.int32()),
        ("vintage_ids", pa.list_(pa.int64())),
        ("landing_ids", pa.list_(pa.int64())),
        ("ingestion_run_ids", pa.list_(pa.int64())),
        ("treasury_inputs", pa.list_(pa.string())),
        ("nber_turns", pa.list_(pa.string())),
    ]


_LINEAGE_LISTS = [
    "vintage_ids",
    "landing_ids",
    "ingestion_run_ids",
    "treasury_inputs",
    "nber_turns",
]


def _count(table, name: str) -> int:
    import pyarrow.compute as pc

    if not table.num_rows:
        return 0
    return int(pc.sum(pc.cast(table.column(name), "int64")).as_py() or 0)


def _count_equal(table, name: str, value: str) -> int:
    """The rows whose ``name`` is ``value`` (a NULL is not)."""
    import pyarrow.compute as pc

    if not table.num_rows:
        return 0
    return int(
        pc.sum(pc.cast(pc.equal(table.column(name), value), "int64")).as_py() or 0
    )


def panel_indicators(
    *,
    dsn: str,
    as_of: Optional[str | date] = None,
    latest: bool = False,
    codes: Optional[list[str]] = None,
    panel: Optional[str] = None,
    real_time: Optional[str] = None,
    grid: str = "native",
    transform: str = "level",
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
) -> Panel:
    """Indicator values as of a date or latest, on a grid, transformed.

    The series are ``codes``, a ``panel``'s members as of the date (``leading``,
    ``coincident``, ``lagging``, ``none``), or both. A label (``USREC``) is never a
    panel member: it is read only by naming it.

    One row per series and grid date: ``code``; ``grid_date`` (the observation on the
    native grid, the session, or the calendar month-end); ``session_date`` (the
    session whose knowledge the row is: NULL on the native grid); ``obs_date`` and
    ``period_end`` of the observation used; ``transform``; ``value`` (float64) and
    ``value_exact`` (decimal text); ``level_exact``; ``base_obs_date`` and
    ``base_exact``, the observation a change is taken from; ``age_days`` (session
    less ``available_on``); ``vintage_source``; ``realtime_start``; ``available_on``
    (when every value the row read was known); ``dated_by_rule``, ``strict_gap``,
    ``hindsight`` and ``label_basis`` (fafnir ADR 0032 §4, ADR 0033 §6);
    ``derivation_version``. ``mart.fn_indicator_transform`` documents the grids
    and transforms; every value of a row is taken as known at the same date.

    The native grid takes ``start_date``/``end_date`` as an optional observation
    range; the session and month-end grids require both, and an as-of read's range
    ends on or before ``as_of``.

    The lineage block carries ``as_of`` (an ISO date, or ``latest``), the read
    basis, the real-time mode, the grid and transform, and ``inputs``: the
    ingestion runs, landed dismal documents and dismal versions behind the values,
    the derivations (with versions) and Treasury series they computed from, and
    the NBER turns that dated a label, each with its ``basis`` (``announced``, a
    dated committee announcement, or ``stated``, a turn before 1980 known from
    1980-06-03), counted by basis in ``nber_turn_counts``. ``flags`` counts the rows
    with ``strict_gap``, ``dated_by_rule`` and ``hindsight``, and the label rows an
    announced turn decided (``nber_announced``, ``label_basis = 'announcement'``)
    apart from those a stated turn decided (``nber_stated``). ``sources`` and ``state`` describe
    the tables as they are now, which a later load changes; ``inputs`` depends only
    on what the rows read.
    """
    when, mode = _when(as_of, latest, real_time, "panel_indicators")
    if grid not in GRIDS:
        raise DataSourceError(f"grid is one of {', '.join(GRIDS)}, not {grid!r}")
    if transform not in TRANSFORMS:
        raise DataSourceError(
            f"transform is one of {', '.join(TRANSFORMS)}, not {transform!r}"
        )
    start = _parse_date(start_date, "start date")
    end = _parse_date(end_date, "end date")
    named = _codes(codes)
    if not named and panel is None:
        raise DataSourceError("panel_indicators needs codes, a panel, or both")
    with _connect(dsn) as conn:
        try:
            with conn.cursor() as cur:
                members: list[str] = []
                if panel is not None:
                    cur.execute(
                        _MEMBERS_SQL,
                        {"panel": panel, "as_of": when, "latest": latest},
                    )
                    members = [r["code"] for r in cur.fetchall()]
                    if not members and not named:
                        raise DataSourceError(
                            f"the {panel} panel has no active member "
                            + ("now" if latest else f"as of {when}")
                        )
            wanted = sorted(set(named) | set(members))
            table = _read(
                conn,
                _TRANSFORM_SQL,
                {
                    "codes": wanted,
                    "as_of": when,
                    "latest": latest,
                    "real_time": mode,
                    "grid": grid,
                    "transform": transform,
                    "start": start,
                    "end": end,
                },
                _transform_columns(),
            )
            with conn.cursor() as cur:
                inputs, sources, state = _inputs(cur, table, wanted)
        except DataSourceError:
            raise
        except Exception as exc:  # noqa: BLE001 -- refusals are translated
            refusal = _refusal(exc)
            if refusal is not None:
                raise refusal from exc
            raise
    flags = {
        "strict_gaps": _count(table, "strict_gap"),
        "dated_by_rule": _count(table, "dated_by_rule"),
        "hindsight": _count(table, "hindsight"),
        "nber_announced": _count_equal(table, "label_basis", "announcement"),
        "nber_stated": _count_equal(table, "label_basis", "stated"),
    }
    table = table.drop_columns(_LINEAGE_LISTS)
    return Panel(
        table,
        _lineage(
            "panel_indicators",
            [
                "mart.fn_indicator_transform",
                "mart.fn_indicator_panel_members",
                "mart.v_indicator_vintage",
                "mart.v_indicator_series",
                "mart.v_indicator_classification",
                "mart.v_indicator_lifecycle",
                "mart.v_indicator_landing",
                "mart.v_indicator_state",
                "mart.v_nber_turn_announcement",
                "mart.v_treasury_rate_vintage",
                "mart.v_treasury_rate_state",
                "ref.trading_calendar",
            ],
            sources,
            {
                "as_of": "latest" if latest else when.isoformat(),
                "codes": named,
                "panel": panel,
                "real_time": mode,
                "grid": grid,
                "transform": transform,
                "start_date": _iso(start),
                "end_date": _iso(end),
            },
            as_of="latest" if latest else when.isoformat(),
            read_basis="latest (revised)" if latest else "as of",
            real_time=mode,
            series=wanted,
            inputs=inputs,
            flags=flags,
            state=state,
        ),
    )


# ---------------------------------------------------------------------------
# panel_indicator_vintages
# ---------------------------------------------------------------------------
_VINTAGES_SQL = """
    SELECT code, obs_date, period_end, realtime_start, realtime_end, value::float8,
           value_text, vintage_source, available_on, available_at, dated_by_rule,
           vintage_id, ARRAY[landing_id], ARRAY[ingestion_run_id]
      FROM mart.fn_indicator_vintages(%(codes)s, %(as_of)s, %(latest)s,
                                      %(start)s, %(end)s)
"""


def _vintage_columns():
    import pyarrow as pa

    return [
        ("code", pa.string()),
        ("obs_date", pa.date32()),
        ("period_end", pa.date32()),
        ("realtime_start", pa.date32()),
        ("realtime_end", pa.date32()),
        ("value", pa.float64()),
        ("value_text", pa.string()),
        ("vintage_source", pa.string()),
        ("available_on", pa.date32()),
        ("available_at", pa.timestamp("us", tz="UTC")),
        ("dated_by_rule", pa.bool_()),
        ("vintage_id", pa.int64()),
        ("landing_ids", pa.list_(pa.int64())),
        ("ingestion_run_ids", pa.list_(pa.int64())),
    ]


def panel_indicator_vintages(
    *,
    dsn: str,
    codes: list[str],
    as_of: Optional[str | date] = None,
    latest: bool = False,
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
) -> Panel:
    """The revision history of stored series: every vintage of the observations in
    the range known as of ``as_of`` (``available_on`` before it), or every vintage
    (``latest=True``).

    One row per vintage: ``code``, ``obs_date``, ``period_end``,
    ``realtime_start`` and ``realtime_end`` (the next vintage known then; NULL while
    current), ``value`` (float64; NULL for a withdrawn value) and ``value_text``
    (the source's text, ``.`` kept), ``vintage_source``, ``available_on``,
    ``available_at``, ``dated_by_rule`` (a ``lag_rule`` row read before its
    ``realtime_start``) and ``vintage_id``. A derived series stores no vintages and
    is refused. The lineage block is ``panel_indicators``'.
    """
    when, _ = _when(
        as_of, latest, None if latest else "dated", "panel_indicator_vintages"
    )
    named = _codes(codes)
    if not named:
        raise DataSourceError("panel_indicator_vintages needs codes")
    start = _parse_date(start_date, "start date")
    end = _parse_date(end_date, "end date")
    with _connect(dsn) as conn:
        try:
            table = _read(
                conn,
                _VINTAGES_SQL,
                {
                    "codes": named,
                    "as_of": when,
                    "latest": latest,
                    "start": start,
                    "end": end,
                },
                _vintage_columns(),
            )
            with conn.cursor() as cur:
                import pyarrow as pa

                padded = table.append_column(
                    "nber_turns", pa.array([[]] * table.num_rows, pa.list_(pa.string()))
                ).append_column(
                    "treasury_inputs",
                    pa.array([[]] * table.num_rows, pa.list_(pa.string())),
                )
                inputs, sources, state = _inputs(cur, padded, named)
        except Exception as exc:  # noqa: BLE001 -- refusals are translated
            refusal = _refusal(exc)
            if refusal is not None:
                raise refusal from exc
            raise
    flags = {"dated_by_rule": _count(table, "dated_by_rule")}
    table = table.drop_columns(["landing_ids", "ingestion_run_ids"])
    return Panel(
        table,
        _lineage(
            "panel_indicator_vintages",
            [
                "mart.fn_indicator_vintages",
                "mart.v_indicator_vintage",
                "mart.v_indicator_series",
                "mart.v_indicator_landing",
                "mart.v_indicator_state",
            ],
            sources,
            {
                "as_of": "latest" if latest else when.isoformat(),
                "codes": named,
                "start_date": _iso(start),
                "end_date": _iso(end),
            },
            as_of="latest" if latest else when.isoformat(),
            read_basis="latest (revised)" if latest else "as of",
            series=named,
            inputs=inputs,
            flags=flags,
            state=state,
        ),
    )
