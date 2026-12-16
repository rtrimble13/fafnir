"""
The U.S. Bureau of Labor Statistics, read through ``dismal bls`` (ADR 0034).

fafnir reads BLS directly only for a series FRED lacks, and for the
``indicator_mirror_disagreement`` cross-check (ADR 0034 §2–§3). The core
inventory needs none; the path exists before it is needed. One command::

    dismal bls data <SERIES_ID> --document --start YYYY-MM --end YYYY-MM --format json

prints the ``dismal.bls.values`` v1 contract document: BLS's current values, as
BLS's text, with the request that produced them. BLS serves current values only,
so nothing here is a vintage: the loader dates each value by when it saw it, by
the release calendar, or by the series' lag rule (ADR 0032 §2). The window is
always the caller's; dismal counts nothing from today's date in a contract
command.

The key is dismal's: it reads ``BLS_API_KEY`` from the environment. Nothing here
imports the warehouse (ADR 0017).
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fafnir.sources import dismal
from fafnir.sources.dismal import DismalCommand, Document, PeriodValue, require

#: BLS's period codes (``M01``..``M12``, ``M13`` the annual average; ``Q01``..``Q04``,
#: ``Q05`` the annual average; ``S01``/``S02``, ``S03`` the annual; ``A01``).
_MONTHLY = {f"M{m:02d}": m for m in range(1, 13)}
_QUARTERLY = {f"Q{q:02d}": q for q in range(1, 5)}


class BlsClient(DismalCommand):
    """Runs ``dismal bls`` and returns its contract document."""

    vendor = "BLS"
    key_env = "BLS_API_KEY"

    def values(self, series_id: str, start: str, end: str) -> Document:
        """``series_id``'s current values from month ``start`` to month ``end``
        (``YYYY-MM``, both inclusive), as ``dismal.bls.values`` v1."""
        document = self.document(
            [
                "bls",
                "data",
                series_id,
                "--document",
                "--start",
                start,
                "--end",
                end,
                "--format",
                "json",
            ],
            dismal.BLS_VALUES,
        )
        parse_values(document.payload, series_id)
        return document


def parse_values(payload: Any, series_id: str) -> list[PeriodValue]:
    """One series' rows of a ``dismal.bls.values`` v1 document, oldest first.

    Every row is returned with its frequency, including the annual averages
    (``M13``, ``Q05``) and annual or semiannual rows, as ``A`` or ``S``; which of
    them belong to the series is the loader's decision, made against the
    registry's frequency. A period code BLS does not define refuses the document.
    """
    c = dismal.BLS_VALUES
    dismal.check_head(payload, c)
    series = payload.get("series")
    require(isinstance(series, list) and bool(series), c, "no series list")
    wanted = [
        s for s in series if isinstance(s, dict) and s.get("series_id") == series_id
    ]
    require(len(wanted) == 1, c, f"{series_id} is not in the document exactly once")
    observations = wanted[0].get("observations")
    require(isinstance(observations, list), c, f"{series_id}: no observations list")
    out = []
    for i, raw in enumerate(observations):
        where = f"{series_id} observations[{i}]"
        require(isinstance(raw, dict), c, f"{where}: not an object")
        year, period, value = raw.get("year"), raw.get("period"), raw.get("value")
        require(
            isinstance(year, str) and len(year) == 4 and year.isdigit(),
            c,
            f"{where}: year",
        )
        require(isinstance(period, str), c, f"{where}: period")
        require(isinstance(value, str), c, f"{where}: value is not text")
        y = int(year)
        if period in _MONTHLY:
            out.append(
                PeriodValue(
                    date(y, _MONTHLY[period], 1), "M", f"{year}-{period}", value
                )
            )
        elif period in _QUARTERLY:
            month = 3 * (_QUARTERLY[period] - 1) + 1
            out.append(PeriodValue(date(y, month, 1), "Q", f"{year}-{period}", value))
        elif period in ("M13", "Q05", "A01", "S03"):
            out.append(PeriodValue(date(y, 1, 1), "A", f"{year}-{period}", value))
        elif period in ("S01", "S02"):
            month = 1 if period == "S01" else 7
            out.append(PeriodValue(date(y, month, 1), "S", f"{year}-{period}", value))
        else:
            require(False, c, f"{where}: period {period!r} is not one BLS defines")
    return out
