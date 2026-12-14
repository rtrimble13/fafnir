"""
The indicator reads (fafnir ADR 0032 §3-§5, ADR 0033 §1-§4, §6 and §7; migrations
0058, 0060 and 0061).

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

Two more reads describe what there is to read:

- ``indicator_series``: the registry, each series' classification, lifecycle,
  coverage and licence, with the classification records (evidence included) and
  lifecycle records beside it (``duk macro series``).
- ``indicator_calendar``: the release calendar in an explicit range
  (``duk macro calendar``).

Every read here is served (``duk.datasource.db.SERVED_READS``; EI-6, #341, #342):
the HTTP API answers it, and MCP mirrors it. ADR 0034 §4 restricts a
``third_party`` series, and a derived one that reaches it, to the owner's own keys:
``withhold_third_party=True`` takes such a series out of a value read and reports
it in the lineage block's ``withheld``, never silently. The API sets it from the
key (``ops.api_key.serves_third_party``, migration 0061) and refuses it from a
client; MCP sets it unless its server was started with ``--third-party``. Over a
DSN it is False: a reader with a database role reads ``mart`` as it is. A value
read answers at most :data:`API_ROWS` rows over the API, and is refused, never
truncated, past it. Over a DSN they read only ``mart``.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Optional

from duk.datasource.base import DataSourceError, Panel
from duk.datasource.db import (
    _connect,
    _lineage,
    _lineage_source,
    _parse_date,
    _served,
)

#: Rows fetched per round trip from a server-side cursor.
_FETCH = 50_000

GRIDS = ("native", "session", "month_end")
TRANSFORMS = ("level", "diff", "pct", "log_diff", "yoy")
REAL_TIME = ("strict", "dated")

#: The SQLSTATEs the mart functions refuse a read with: their message is the answer.
_REFUSALS = {"22023", "P0002", "0A000", "22000", "22012"}

#: The most rows a value read answers over the HTTP API, as the bulk panel reads
#: (``duk.datasource.panels.API_PANEL_ROWS``, ADR 0025 §4): the API builds one JSON
#: body in memory. A larger read is refused there, never truncated.
API_ROWS = 250_000

#: The relations migration 0061 added (EI-6): a warehouse without them answers
#: with the migration to run.
_SINCE_0061 = ("v_indicator_licence", "v_indicator_release_calendar")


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
    said = getattr(getattr(exc, "diag", None), "message_primary", None) or str(exc)
    if state == "42P01" and any(name in said for name in _SINCE_0061):
        return DataSourceError(
            "this warehouse has no indicator licences or release calendar for "
            "serving: they arrive with fafnir migration 0061 (`fafnir db migrate` "
            "on the host)"
        )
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
# The licence gate (ADR 0034 §4) and the API's size cap
# ---------------------------------------------------------------------------
_LICENCE_SQL = """
    SELECT code, licence, served_as, third_party_inputs
      FROM mart.v_indicator_licence
     WHERE code = ANY(%(codes)s)
     ORDER BY code COLLATE "C"
"""


def _gate(cur, codes: list[str], withhold: bool, read: str):
    """``(kept, withheld)``: the codes a read serves, and a record of each it
    withholds. Without ``withhold`` every code is kept and nothing is queried.

    A series is withheld when it is served as ``third_party``
    (``mart.v_indicator_licence``): it is one, or it reaches one through a
    derivation's inputs or a composite's members. A read that would serve nothing
    is refused, naming what was withheld, rather than answered empty."""
    if withhold not in (True, False):
        raise DataSourceError(
            f"withhold_third_party is True or False, not {withhold!r}"
        )
    if not withhold or not codes:
        return list(codes), []
    cur.execute(_LICENCE_SQL, {"codes": list(codes)})
    withheld = [
        {
            "code": r["code"],
            "licence": r["licence"],
            "third_party_inputs": list(r["third_party_inputs"] or []),
        }
        for r in cur.fetchall()
        if r["served_as"] == "third_party"
    ]
    gone = {w["code"] for w in withheld}
    kept = [c for c in codes if c not in gone]
    if withheld and not kept:
        raise DataSourceError(
            f"{read}: every series asked for is third_party, and this reader is not "
            "served third_party series (ADR 0034 §4): withheld "
            + ", ".join(sorted(gone))
        )
    return kept, withheld


def _third_party(withhold: bool) -> str:
    return "withheld" if withhold else "served"


def _api_rows(result) -> None:
    """The served value reads' check: an answer over :data:`API_ROWS` rows is
    refused over the API, with what to do instead."""
    rows = result.table.num_rows
    if rows > API_ROWS:
        raise DataSourceError(
            f"the read returned {rows:,} rows, more than the fafnir API answers "
            f"({API_ROWS:,}). Read it over a database connection on the host "
            "(FAFNIR_DSN), or narrow the series, the range or the grid"
        )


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


@_served(check=_api_rows)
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
    withhold_third_party: bool = False,
) -> Panel:
    """Indicator values as of a date or latest, on a grid, transformed.

    The series are ``codes``, a ``panel``'s members as of the date (``leading``,
    ``coincident``, ``lagging``, ``none``, or ``composites``: the three stored
    composites, EI-13), or both. A label (``USREC``) is never a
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

    ``withhold_third_party`` (set by the server that serves the read, never by
    its client: the HTTP API from the key, MCP from its start) leaves out every
    series served as ``third_party`` (ADR 0034 §4). The block's ``third_party`` is
    ``served`` or ``withheld``, and ``withheld`` lists each series left out with
    its licence and the third-party series it reaches; a read left with nothing
    is refused.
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
                wanted, withheld = _gate(
                    cur,
                    sorted(set(named) | set(members)),
                    withhold_third_party,
                    "panel_indicators",
                )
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
            ]
            + (["mart.v_indicator_licence"] if withhold_third_party else []),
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
            third_party=_third_party(withhold_third_party),
            withheld=withheld,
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
           value::text, value_text, vintage_source, available_on, available_at,
           dated_by_rule,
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
        ("value_exact", pa.string()),
        ("value_text", pa.string()),
        ("vintage_source", pa.string()),
        ("available_on", pa.date32()),
        ("available_at", pa.timestamp("us", tz="UTC")),
        ("dated_by_rule", pa.bool_()),
        ("vintage_id", pa.int64()),
        ("landing_ids", pa.list_(pa.int64())),
        ("ingestion_run_ids", pa.list_(pa.int64())),
    ]


@_served(check=_api_rows)
def panel_indicator_vintages(
    *,
    dsn: str,
    codes: list[str],
    as_of: Optional[str | date] = None,
    latest: bool = False,
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
    withhold_third_party: bool = False,
) -> Panel:
    """The revision history of stored series: every vintage of the observations in
    the range known as of ``as_of`` (``available_on`` before it), or every vintage
    (``latest=True``).

    One row per vintage: ``code``, ``obs_date``, ``period_end``,
    ``realtime_start`` and ``realtime_end`` (the next vintage known then; NULL while
    current), ``value`` (float64; NULL for a withdrawn value), ``value_exact``
    (the stored NUMERIC as decimal text) and ``value_text`` (the source's text,
    ``.`` kept), ``vintage_source``, ``available_on``,
    ``available_at``, ``dated_by_rule`` (a ``lag_rule`` row read before its
    ``realtime_start``) and ``vintage_id``. A derived series stores no vintages and
    is refused. The lineage block is ``panel_indicators``', and
    ``withhold_third_party`` is too.
    """
    when, _ = _when(
        as_of, latest, None if latest else "dated", "panel_indicator_vintages"
    )
    asked = _codes(codes)
    if not asked:
        raise DataSourceError("panel_indicator_vintages needs codes")
    start = _parse_date(start_date, "start date")
    end = _parse_date(end_date, "end date")
    with _connect(dsn) as conn:
        try:
            with conn.cursor() as cur:
                named, withheld = _gate(
                    cur, asked, withhold_third_party, "panel_indicator_vintages"
                )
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
            ]
            + (["mart.v_indicator_licence"] if withhold_third_party else []),
            sources,
            {
                "as_of": "latest" if latest else when.isoformat(),
                "codes": asked,
                "start_date": _iso(start),
                "end_date": _iso(end),
            },
            as_of="latest" if latest else when.isoformat(),
            read_basis="latest (revised)" if latest else "as of",
            series=named,
            third_party=_third_party(withhold_third_party),
            withheld=withheld,
            inputs=inputs,
            flags=flags,
            state=state,
        ),
    )


# ---------------------------------------------------------------------------
# indicator_series: the registry and the catalogue (`duk macro series`)
# ---------------------------------------------------------------------------
_REGISTRY_SQL = """
    SELECT s.code, s.title, s.source, s.source_code, s.units, s.frequency,
           s.seasonal_adjustment, s.geography, s.tier, l.licence, l.licence_note,
           l.served_as, l.third_party_inputs, st.panel, st.state, s.derivation,
           s.derivation_version, s.inputs, s.composite_of, s.release_time_et::text,
           s.lag_rule_days, st.relation, st.vintages, st.observations,
           st.first_obs_date, st.last_obs_date, st.last_available_on,
           st.max_ingestion_run_id, st.latest_loaded_at
      FROM mart.v_indicator_series s
      JOIN mart.v_indicator_licence l USING (code)
      JOIN mart.v_indicator_state st USING (code)
     WHERE %(all)s OR s.code = ANY(%(codes)s)
     ORDER BY s.code COLLATE "C"
"""

_CLASSIFICATION_SQL = """
    SELECT code, basis, panel, source, method, evidence::text, is_record_of_use,
           effective_from::text, effective_to::text
      FROM mart.v_indicator_classification
     WHERE code = ANY(%(codes)s)
     ORDER BY code COLLATE "C", basis COLLATE "C", effective_from
"""

_LIFECYCLE_SQL = """
    SELECT code, state, effective_from::text, effective_to::text
      FROM mart.v_indicator_lifecycle
     WHERE code = ANY(%(codes)s)
     ORDER BY code COLLATE "C", effective_from
"""


def _registry_columns():
    import pyarrow as pa

    return [
        ("code", pa.string()),
        ("title", pa.string()),
        ("source", pa.string()),
        ("source_code", pa.string()),
        ("units", pa.string()),
        ("frequency", pa.string()),
        ("seasonal_adjustment", pa.string()),
        ("geography", pa.string()),
        ("tier", pa.string()),
        ("licence", pa.string()),
        ("licence_note", pa.string()),
        ("served_as", pa.string()),
        ("third_party_inputs", pa.list_(pa.string())),
        ("panel", pa.string()),
        ("state", pa.string()),
        ("derivation", pa.string()),
        ("derivation_version", pa.int32()),
        ("inputs", pa.list_(pa.string())),
        ("composite_of", pa.string()),
        ("release_time_et", pa.string()),
        ("lag_rule_days", pa.int32()),
        ("relation", pa.string()),
        ("vintages", pa.int64()),
        ("observations", pa.int64()),
        ("first_obs_date", pa.date32()),
        ("last_obs_date", pa.date32()),
        ("last_available_on", pa.date32()),
        ("max_ingestion_run_id", pa.int64()),
        ("latest_loaded_at", pa.timestamp("us", tz="UTC")),
    ]


def _classification_columns():
    import pyarrow as pa

    return [
        ("code", pa.string()),
        ("basis", pa.string()),
        ("panel", pa.string()),
        ("source", pa.string()),
        ("method", pa.string()),
        ("evidence", pa.string()),
        ("is_record_of_use", pa.bool_()),
        ("effective_from", pa.string()),
        ("effective_to", pa.string()),
    ]


def _lifecycle_columns():
    import pyarrow as pa

    return [
        ("code", pa.string()),
        ("state", pa.string()),
        ("effective_from", pa.string()),
        ("effective_to", pa.string()),
    ]


@_served
def indicator_series(*, dsn: str, codes: Optional[list[str]] = None) -> Panel:
    """The registry: every series, or the named ``codes``, as it is now.

    One row per series: what it is (``title``, ``source`` and ``source_code``,
    ``units``, ``frequency``, ``seasonal_adjustment``, ``geography``, ``tier``),
    its licence (``licence``, ``licence_note``, and ``served_as``: ``third_party``
    where it is one or reaches one, ADR 0034 §4, naming ``third_party_inputs``),
    its classification and lifecycle now (``panel`` of record, ``state``), how it
    is made (``derivation`` and its version, ``inputs``, ``composite_of``,
    ``release_time_et``, ``lag_rule_days``) and its coverage (``relation``,
    ``vintages``, ``observations``, the first and last observation, the last
    ``available_on``, the highest ingestion run and the latest load).

    ``extras["classification"]`` holds every classification record (canonical,
    empirical, owner), the empirical ``evidence`` as the stored JSON text: leads
    and lags measured on revised data, which is evidence for a classification and
    never a dating rule. ``extras["lifecycle"]`` holds every lifecycle record.
    Dates there are text, ``-infinity`` included. An unknown code is refused.

    The registry describes series and holds no values, so nothing is withheld.
    The lineage block's ``as_of`` is ``now``: the registry as it is, which a
    later sync changes.
    """
    named = _codes(codes)
    with _connect(dsn) as conn:
        try:
            table = _read(
                conn,
                _REGISTRY_SQL,
                {"all": not named, "codes": named},
                _registry_columns(),
            )
            found = table.column("code").to_pylist()
            unknown = sorted(set(named) - set(found))
            if unknown:
                raise DataSourceError(
                    f"unknown indicator code(s): {', '.join(unknown)}"
                )
            classification = _read(
                conn, _CLASSIFICATION_SQL, {"codes": found}, _classification_columns()
            )
            lifecycle = _read(
                conn, _LIFECYCLE_SQL, {"codes": found}, _lifecycle_columns()
            )
        except DataSourceError:
            raise
        except Exception as exc:  # noqa: BLE001 -- refusals are translated
            refusal = _refusal(exc)
            if refusal is not None:
                raise refusal from exc
            raise
    loaded = [v for v in table.column("latest_loaded_at").to_pylist() if v]
    runs = [v for v in table.column("max_ingestion_run_id").to_pylist() if v]
    return Panel(
        table,
        _lineage(
            "indicator_series",
            [
                "mart.v_indicator_series",
                "mart.v_indicator_licence",
                "mart.v_indicator_state",
                "mart.v_indicator_classification",
                "mart.v_indicator_lifecycle",
            ],
            [
                _lineage_source(
                    "core.indicator_vintage",
                    max(runs, default=None),
                    max(loaded, default=None),
                    rows=sum(v or 0 for v in table.column("vintages").to_pylist()),
                )
            ],
            {"codes": named},
            as_of="now",
            read_basis="the registry as it is now",
            series=found,
        ),
        extras={"classification": classification, "lifecycle": lifecycle},
    )


# ---------------------------------------------------------------------------
# indicator_calendar: release dates in an explicit range (`duk macro calendar`)
# ---------------------------------------------------------------------------
_CALENDAR_SQL = """
    SELECT release_date, source, source_release_id, release_name, press_release,
           kind, kind_source, codes, landing_id, ingestion_run_id
      FROM mart.v_indicator_release_calendar
     WHERE release_date BETWEEN %(start)s AND %(end)s
       AND (%(all)s OR codes && %(codes)s::text[])
     ORDER BY release_date, source COLLATE "C", source_release_id COLLATE "C"
"""


def _calendar_columns():
    import pyarrow as pa

    return [
        ("release_date", pa.date32()),
        ("source", pa.string()),
        ("source_release_id", pa.string()),
        ("release_name", pa.string()),
        ("press_release", pa.bool_()),
        ("kind", pa.string()),
        ("kind_source", pa.string()),
        ("codes", pa.list_(pa.string())),
        ("landing_id", pa.int64()),
        ("ingestion_run_id", pa.int64()),
    ]


@_served
def indicator_calendar(
    *,
    dsn: str,
    start_date: str | date,
    end_date: str | date,
    codes: Optional[list[str]] = None,
) -> Panel:
    """Release dates from ``start_date`` to ``end_date``, both required (nothing is
    counted from today), of every release or of those publishing ``codes``.

    One row per release and date: ``release_date``, the release (``source``,
    ``source_release_id``, ``release_name``, ``press_release``), its ``kind``
    (regular, annual or benchmark, where a reviewed file says so; NULL where
    nobody has) and ``kind_source``, the registry's series it publishes now
    (``codes``), and the calendar document and load it came from. FRED lists
    scheduled future dates too: a date is a schedule, not a guarantee that data is
    available on it.
    """
    start = _parse_date(start_date, "start date")
    end = _parse_date(end_date, "end date")
    if start is None or end is None:
        raise DataSourceError(
            "indicator_calendar reads an explicit range: give start_date and end_date"
        )
    if end < start:
        raise DataSourceError(f"end date {end} precedes start date {start}")
    named = _codes(codes)
    with _connect(dsn) as conn:
        try:
            table = _read(
                conn,
                _CALENDAR_SQL,
                {"start": start, "end": end, "all": not named, "codes": named},
                _calendar_columns(),
            )
        except Exception as exc:  # noqa: BLE001 -- refusals are translated
            refusal = _refusal(exc)
            if refusal is not None:
                raise refusal from exc
            raise
    runs = [v for v in table.column("ingestion_run_id").to_pylist() if v]
    return Panel(
        table,
        _lineage(
            "indicator_calendar",
            ["mart.v_indicator_release_calendar"],
            [
                _lineage_source(
                    "core.indicator_release_date",
                    max(runs, default=None),
                    None,
                    rows=table.num_rows,
                )
            ],
            {
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "codes": named,
            },
            as_of="now",
            read_basis="the release calendar as it is now",
        ),
    )


# ---------------------------------------------------------------------------
# regime_probabilities (fafnir ADR 0036 §6; migration 0064, EI-14)
# ---------------------------------------------------------------------------
#: What every regime read is, in its lineage block and its MCP description: the
#: state of a month already observed, never a projection (EI-R15).
REGIME_LABEL = "filtered probability; not a forecast"
REGIME_PATHS = ("realtime", "run")

_REGIME_MODELS_SQL = (
    "SELECT name, version, config_hash, input_code FROM mart.v_regime_model "
    "ORDER BY name, version"
)
_REGIME_SQL = """
    SELECT model_name, model_version, as_of, reference_month, reference_age_months,
           state, probability, probability::text, run_type, run_id::text
      FROM mart.v_regime_realtime
     WHERE model_name = %(name)s AND model_version = %(version)s
       AND (%(as_of)s::date IS NULL OR as_of <= %(as_of)s::date)
       AND (%(start)s::date IS NULL OR as_of >= %(start)s::date)
       AND (%(end)s::date IS NULL OR as_of <= %(end)s::date)
     ORDER BY as_of, state
"""
_REGIME_STATE_SQL = """
    SELECT max(ingestion_run_id) AS run, max(loaded_at) AS loaded, count(*) AS runs
      FROM mart.v_regime_run
     WHERE model_name = %(name)s AND model_version = %(version)s
       AND run_type IN ('daily', 'backfill')
"""


def _regime_columns():
    import pyarrow as pa

    return [
        ("model_name", pa.string()),
        ("model_version", pa.string()),
        ("as_of", pa.date32()),
        ("reference_month", pa.date32()),
        ("reference_age_months", pa.int32()),
        ("state", pa.string()),
        ("probability", pa.float64()),
        ("probability_exact", pa.string()),
        ("run_type", pa.string()),
        ("run_id", pa.string()),
    ]


def _regime_model(cur, model: Optional[str]) -> dict:
    """The model version a regime read is of: ``name@version`` as given, or the one
    version loaded when none is named. More than one and none named is refused:
    a read says which model it is."""
    cur.execute(_REGIME_MODELS_SQL)
    models = cur.fetchall()
    labels = [f"{m['name']}@{m['version']}" for m in models]
    if model is None:
        if not models:
            raise DataSourceError(
                "this warehouse holds no regime run: none has been loaded "
                "(`fafnir regime load`, fafnir ADR 0036)"
            )
        if len(models) > 1:
            raise DataSourceError(
                "more than one regime model version is loaded; name one with "
                f"model='name@version': {', '.join(labels)}"
            )
        return models[0]
    if "@" not in model:
        raise DataSourceError(f"model is name@version, not {model!r}")
    if model not in labels:
        raise DataSourceError(
            f"no regime model {model} is loaded"
            + (f"; loaded: {', '.join(labels)}" if labels else "")
        )
    return models[labels.index(model)]


@_served
def regime_probabilities(
    *,
    dsn: str,
    as_of: Optional[str | date] = None,
    latest: bool = False,
    path: str = "realtime",
    model: Optional[str] = None,
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
) -> Panel:
    """The business-cycle regime model's filtered probabilities (fafnir ADR 0036
    §2 and §6): a filtered probability; not a forecast.

    Each run of the model (fu's ADR 0012) estimates it as known at its date
    ``as_of`` on the expanding window ending there, and gives the filtered
    probability of each state (``contraction``, ``expansion``) for its
    ``reference_month``, the last month the composite had then. A run as of D read
    only values available before D, so it is known on D; the read as of T serves
    the runs with ``as_of <= T``. Nothing is projected forward: the fitted
    transition probabilities are not applied past the reference month (EI-R15),
    and no earlier month is re-filtered with later parameters.

    ``path="realtime"`` (the default) is the real-time path, ``mart.v_regime_realtime``:
    per as-of date the daily run, or the backfill run where there is none, never a
    research run; ``start_date`` and ``end_date`` bound its as-of dates.
    ``path="run"`` is the one run the path holds last at T (or latest): two rows.
    ``model`` is ``name@version``; with none, the one version loaded (more than one
    is refused). As every value read here, it reads as of a date or latest and
    says which; neither, or both, is refused.

    One row per run and state: ``model_name``, ``model_version``, ``as_of``,
    ``reference_month``, ``reference_age_months``, ``state``, ``probability``
    (float64) and ``probability_exact`` (its text), ``run_type``, ``run_id``.
    The lineage block carries ``probability``: "filtered probability; not a
    forecast", the model and its hash, the path, and the runs' table state.
    """
    when, _mode = _when(as_of, latest, None, "regime_probabilities")
    if path not in REGIME_PATHS:
        raise DataSourceError(f"path is one of {', '.join(REGIME_PATHS)}, not {path!r}")
    start = _parse_date(start_date, "start date")
    end = _parse_date(end_date, "end date")
    if path == "run" and (start is not None or end is not None):
        raise DataSourceError(
            "path='run' reads the one run known at the date; start_date and "
            "end_date bound the realtime path"
        )
    if start is not None and end is not None and end < start:
        raise DataSourceError(f"end date {end} precedes start date {start}")
    with _connect(dsn) as conn:
        try:
            with conn.cursor() as cur:
                chosen = _regime_model(cur, model)
                cur.execute(
                    _REGIME_STATE_SQL,
                    {"name": chosen["name"], "version": chosen["version"]},
                )
                state = cur.fetchone()
            table = _read(
                conn,
                _REGIME_SQL,
                {
                    "name": chosen["name"],
                    "version": chosen["version"],
                    "as_of": when,
                    "start": start,
                    "end": end,
                },
                _regime_columns(),
            )
        except DataSourceError:
            raise
        except Exception as exc:  # noqa: BLE001 -- refusals are translated
            if getattr(exc, "sqlstate", None) in ("42P01", "42883"):
                raise DataSourceError(
                    "this warehouse has no regime runs: they arrive with fafnir "
                    "migration 0064 (`fafnir db migrate` on the host)"
                ) from exc
            raise
    label = f"{chosen['name']}@{chosen['version']}"
    if path == "run":
        import pyarrow.compute as pc

        if table.num_rows == 0:
            raise DataSourceError(
                f"no run of {label} is on the real-time path "
                + ("yet" if latest else f"as of {when}")
            )
        last = pc.max(table.column("as_of"))
        table = table.filter(pc.equal(table.column("as_of"), last))
    return Panel(
        table,
        _lineage(
            "regime_probabilities",
            ["mart.v_regime_realtime", "mart.v_regime_model", "mart.v_regime_run"],
            [
                _lineage_source(
                    "core.regime_run",
                    state["run"],
                    state["loaded"],
                    runs=state["runs"],
                )
            ],
            {
                "as_of": "latest" if latest else when.isoformat(),
                "path": path,
                "model": model,
                "start_date": _iso(start),
                "end_date": _iso(end),
            },
            as_of="latest" if latest else when.isoformat(),
            read_basis="latest" if latest else "as of",
            probability=REGIME_LABEL,
            model={
                "name": chosen["name"],
                "version": chosen["version"],
                "config_hash": chosen["config_hash"],
                "input_code": chosen["input_code"],
            },
            path=path,
        ),
    )
