"""
Indicator rows as exact output: what ``duk macro`` prints and the MCP tools
return (fafnir ADR 0033 §6).

A read of ``duk.datasource.macro`` carries a float column for a statistical
consumer (``value``) beside its exact twin (``value_exact``, the stored
``NUMERIC`` as decimal text). Exact output keeps only the twin, under the float's
name, so a consumer with a no-float rule (portable's invariant 1) parses every
value once, as a decimal. Nothing here touches a database or a terminal.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any


class FloatInExactOutput(ValueError):
    """A binary float reached exact output: a read changed shape. Refused, never
    written."""


def plain(value: Any, *, csv_cell: bool = False) -> Any:
    """A value as JSON or CSV carries it: text stays text, dates ISO, lists stay
    lists (``;``-joined in a CSV cell), and never a binary float."""
    if isinstance(value, float):
        raise FloatInExactOutput(
            "a binary float reached exact output; the read's shape changed"
        )
    if isinstance(value, (dt.date, dt.datetime, dt.time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (list, tuple)):
        items = [plain(v) for v in value]
        if csv_cell:
            return ";".join("" if v is None else str(v) for v in items)
        return items
    return value


def exact_rows(table) -> list[dict]:
    """A read's rows with every value exact: each ``X_exact`` column takes the
    place, and the name, of its float twin ``X`` (``base_exact``, which has none,
    becomes ``base_value``); dates are ISO text."""
    names = table.column_names
    twins = {n[: -len("_exact")] for n in names if n.endswith("_exact")}
    order = []
    for name in names:
        if name in twins:
            order.append((f"{name}_exact", name))
        elif name.endswith("_exact"):
            base = name[: -len("_exact")]
            if base not in names:
                order.append((name, "base_value" if base == "base" else base))
        else:
            order.append((name, name))
    return [{out: plain(row[src]) for src, out in order} for row in table.to_pylist()]


def wide_rows(rows: list[dict], key: str = "grid_date") -> list[dict]:
    """One row per ``key`` date, one column per series (sorted), each cell the
    exact value text (null where the series has no row or no value there)."""
    codes = sorted({r["code"] for r in rows})
    by: dict = {}
    for r in rows:
        by.setdefault(r[key], {})[r["code"]] = r["value"]
    return [{"date": d, **{c: by[d].get(c) for c in codes}} for d in sorted(by)]
