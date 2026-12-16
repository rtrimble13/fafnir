"""
The U.S. Bureau of Economic Analysis, read through ``dismal bea`` (ADR 0034).

As for BLS (:mod:`fafnir.sources.bls`): read only for a series FRED lacks and
for the mirror cross-check, current values only, and so never a vintage. One
command::

    dismal bea data <DATASET> --table <TABLE> --frequency <M|Q> \\
        --start YYYY --end YYYY --document --format json

prints the ``dismal.bea.values`` v1 contract document. A BEA table holds many
series; dismal keys each by the dataset's identifying columns joined by ``:``.

A BEA series' ``source_code`` in the registry is therefore three parts,
``DATASET/TABLE/SERIES_KEY`` (for example ``NIPA/T10106/A191RX``): what to ask
dismal for, and which of the table's series is the one. :func:`split_source_code`
refuses any other shape.

The key is dismal's: it reads ``BEA_API_KEY`` from the environment. Nothing here
imports the warehouse (ADR 0017).
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from fafnir.sources import dismal
from fafnir.sources.dismal import DismalCommand, Document, PeriodValue, require

_PERIOD = re.compile(r"^(?P<year>[0-9]{4})(?:(?P<q>Q[1-4])|M(?P<m>0[1-9]|1[0-2]))?$")


def split_source_code(source_code: str) -> tuple[str, str, str]:
    """``DATASET/TABLE/SERIES_KEY`` -> its three parts, or ValueError."""
    parts = source_code.split("/", 2)
    if len(parts) != 3 or not all(p.strip() for p in parts):
        raise ValueError(
            f"BEA source_code {source_code!r} is not DATASET/TABLE/SERIES_KEY "
            "(for example NIPA/T10106/A191RX)"
        )
    return parts[0], parts[1], parts[2]


class BeaClient(DismalCommand):
    """Runs ``dismal bea`` and returns its contract document."""

    vendor = "BEA"
    key_env = "BEA_API_KEY"

    def values(
        self, dataset: str, table: str, frequency: str, start: str, end: str
    ) -> Document:
        """A table's current values at one frequency (``M`` or ``Q``) from year
        ``start`` to year ``end`` (both inclusive), as ``dismal.bea.values`` v1."""
        return self.document(
            [
                "bea",
                "data",
                dataset,
                "--table",
                table,
                "--frequency",
                frequency,
                "--start",
                start,
                "--end",
                end,
                "--document",
                "--format",
                "json",
            ],
            dismal.BEA_VALUES,
        )


def parse_values(payload: Any, series_key: str) -> list[PeriodValue]:
    """One series' rows of a ``dismal.bea.values`` v1 document, oldest first.
    ``YYYYQn`` is quarterly, ``YYYYMmm`` monthly, ``YYYY`` annual; any other
    period refuses the document. The value is BEA's ``DataValue`` text,
    thousands separators and markers included."""
    c = dismal.BEA_VALUES
    dismal.check_head(payload, c)
    series = payload.get("series")
    require(isinstance(series, list), c, "no series list")
    wanted = [
        s for s in series if isinstance(s, dict) and s.get("series_id") == series_key
    ]
    require(len(wanted) == 1, c, f"{series_key} is not in the document exactly once")
    rows = wanted[0].get("rows")
    require(isinstance(rows, list), c, f"{series_key}: no rows list")
    out = []
    for i, raw in enumerate(rows):
        where = f"{series_key} rows[{i}]"
        require(isinstance(raw, dict), c, f"{where}: not an object")
        period, value = raw.get("time_period"), raw.get("value")
        require(isinstance(value, str), c, f"{where}: value is not text")
        match = _PERIOD.match(period) if isinstance(period, str) else None
        require(
            match is not None, c, f"{where}: time period {period!r} is not one BEA uses"
        )
        year = int(match["year"])
        if match["q"]:
            q = int(match["q"][1])
            out.append(PeriodValue(date(year, 3 * (q - 1) + 1, 1), "Q", period, value))
        elif match["m"]:
            out.append(PeriodValue(date(year, int(match["m"]), 1), "M", period, value))
        else:
            out.append(PeriodValue(date(year, 1, 1), "A", period, value))
    return out
