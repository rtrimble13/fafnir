"""
What a fund is made of, by its own published figures (fafnir ADR 0047, migration
0079): the read behind ``duk fund mix``.

The splits come from files the operator loads (``fafnir fund mix``). Every share is a
``Decimal``, as stored. The read returns ``rows`` and a ``lineage`` block (ADR 0025
§3).
"""

from __future__ import annotations

from datetime import date
from typing import Optional

from duk import identifiers
from duk.datasource.base import DataSourceError
from duk.datasource.db import (
    _connect,
    _lineage,
    _lineage_source,
    _parse_date,
    _resolve_by_identifier,
    _resolve_security_id,
    _served,
)

DIMENSIONS = ("asset_class", "region", "country", "sector")

#: The newest split of each fund and dimension that was known by the day.
_MIX_SQL = """
    WITH newest AS (
        SELECT security_id, dimension, max(as_of_date) AS as_of_date
          FROM mart.v_fund_mix
         WHERE is_current AND security_id = ANY(%(ids)s)
           AND (%(as_of)s::date IS NULL
                OR coalesce(published_on, as_of_date) <= %(as_of)s::date)
         GROUP BY security_id, dimension
    )
    SELECT m.security_id, m.symbol, m.dimension, m.as_of_date, m.published_on,
           m.source, m.label, m.label_given, m.weight
      FROM mart.v_fund_mix m
      JOIN newest USING (security_id, dimension, as_of_date)
     WHERE m.is_current AND m.dimension = ANY(%(dimensions)s)
     ORDER BY m.symbol, m.security_id,
              array_position(%(dimensions)s::text[], m.dimension),
              m.weight DESC, m.label
"""

_STATE_SQL = """
    SELECT relation, row_count, max_ingestion_run_id, latest_loaded_at
      FROM mart.v_fund_mix_state
"""


def _read(cur, sql: str, params: Optional[dict] = None) -> list[dict]:
    try:
        cur.execute(sql, params)
    except Exception as exc:  # noqa: BLE001 -- one case is translated
        if getattr(exc, "sqlstate", None) == "42P01":
            raise DataSourceError(
                "this warehouse holds no fund splits: they arrive with fafnir "
                "migration 0079 (`fafnir db migrate`, then `fafnir fund mix`, on the "
                "host)"
            ) from exc
        raise
    return [dict(r) for r in cur.fetchall()]


def _security(cur, text: str) -> int:
    """The one security a ticker or an identifier names."""
    try:
        ident = identifiers.parse(text)
    except identifiers.IdentifierError as exc:
        raise DataSourceError(str(exc)) from exc
    if ident.scheme == identifiers.TICKER:
        sid = _resolve_security_id(cur, ident.value)
        if sid is None:
            raise DataSourceError(f"no security found for {text}")
        return sid
    found = _resolve_by_identifier(cur, ident)
    if len(found) != 1:
        what = "no security found" if not found else f"{len(found)} securities found"
        raise DataSourceError(f"{what} for {text}")
    return int(found[0]["security_id"])


@_served
def fund_mix(
    *,
    dsn: str,
    symbols: list[str],
    as_of: Optional[str | date] = None,
    dimensions: Optional[list[str]] = None,
) -> dict:
    """What each fund is made of, by asset class, region, country and sector.

    ``rows``: ``security_id``, ``symbol``, ``dimension``, ``as_of_date`` (the day the
    shares are of), ``published_on`` (None where it was not given), ``source``,
    ``label``, ``label_given`` (as the operator's file has it) and ``weight``, a share
    of net assets as a fraction. Only the newest date held of each dimension, which
    may differ between them.

    The shares of a dimension may add up to less than 1: the rest is not known, and
    nothing is scaled to hide it. A sector is one of the security master's sectors and
    a country a two-letter code where fafnir knew the label.

    ``as_of`` reads what had been published by the end of that day (the split's own
    date stands in where no publication date was given). A fund with nothing to show
    is named in the lineage block's ``without_mix``; an unknown one is an error.
    """
    if isinstance(symbols, str) or not symbols:
        raise DataSourceError("symbols is a list of at least one fund")
    known = _parse_date(as_of, "as-of date")
    if isinstance(dimensions, str):
        raise DataSourceError("dimensions is a list, not one string")
    wanted = [d for d in DIMENSIONS if not dimensions or d in dimensions]
    unknown = sorted(set(dimensions or []) - set(DIMENSIONS))
    if unknown:
        raise DataSourceError(
            f"not a dimension: {', '.join(unknown)} (one of {', '.join(DIMENSIONS)})"
        )
    asked = list(dict.fromkeys(str(s).strip() for s in symbols))
    with _connect(dsn) as conn, conn.cursor() as cur:
        state = _read(cur, _STATE_SQL)
        ids = {s: _security(cur, s) for s in asked}
        rows = _read(
            cur,
            _MIX_SQL,
            {"ids": sorted(set(ids.values())), "as_of": known, "dimensions": wanted},
        )
    have = {r["security_id"] for r in rows}
    lineage = _lineage(
        "fund_mix",
        ["mart.v_fund_mix", "mart.v_fund_mix_state"],
        [
            _lineage_source(
                s["relation"],
                s["max_ingestion_run_id"],
                s["latest_loaded_at"],
                rows=s["row_count"],
            )
            for s in state
        ],
        {
            "symbols": asked,
            "as_of": known.isoformat() if known else None,
            "dimensions": wanted,
        },
        without_mix=[s for s, sid in ids.items() if sid not in have],
    )
    return {"rows": rows, "lineage": lineage}
