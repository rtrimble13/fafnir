"""
The Federal Reserve Board's fitted TIPS yield curve (ADR 0046).

``feds200805.csv`` holds, for every business day since 1999-01-04, the parameters of
a smooth zero-coupon real yield curve fitted to that day's TIPS prices: Gurkaynak,
Sack and Wright, "The TIPS Yield Curve and Inflation Compensation" (FEDS 2008-05).
The Board posts it about once a week, on a Tuesday for the days up to the Friday
before. It is a staff research product, not an official release, and may be revised
or delayed. The Board's site says its information is in the public domain unless
marked otherwise, and asks to be cited.

A yield at ``t`` years, continuously compounded, in percent, is

    BETA0 + BETA1 a(t/TAU1) + BETA2 (a(t/TAU1) - exp(-t/TAU1))
          + BETA3 (a(t/TAU2) - exp(-t/TAU2)),        a(x) = (1 - exp(-x)) / x

with no BETA3 term on the days (before 2004) that have none. A holiday's row is all
``NA`` and is left out.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Optional

from fafnir.sources.base import BaseSource, SourceError

URL = "https://www.federalreserve.gov/data/yield-curve-tables/feds200805.csv"
_REQUIRED = ("BETA0", "BETA1", "BETA2", "TAU1")
_SECOND = ("BETA3", "TAU2")


@dataclass(frozen=True)
class CurveDay:
    curve_date: date
    beta0: Decimal
    beta1: Decimal
    beta2: Decimal
    beta3: Optional[Decimal]
    tau1: Decimal
    tau2: Optional[Decimal]


def parse(content: bytes) -> list[CurveDay]:
    """Every fitted day of the file, oldest first. Anything that is not a whole set of
    parameters or a whole absence of them refuses the file."""
    lines = csv.reader(io.StringIO(content.decode("utf-8-sig", errors="replace")))
    header = next((r for r in lines if r and r[0] == "Date"), None)
    missing = sorted({*_REQUIRED, *_SECOND} - set(header or ()))
    if missing:
        raise SourceError(f"the Fed's TIPS curve file has no column {missing[0]}")
    days = []
    for row in lines:
        if not row:
            continue
        if len(row) != len(header):
            raise SourceError(f"the Fed's TIPS curve file breaks off at {row[0]!r}")
        cells = dict(zip(header, row))
        values: dict[str, Optional[Decimal]] = {}
        try:
            day = date.fromisoformat(cells["Date"])
            for name in (*_REQUIRED, *_SECOND):
                text = cells[name]
                values[name] = None if text in ("NA", "") else Decimal(text)
        except (ValueError, InvalidOperation):
            raise SourceError(
                f"the Fed's TIPS curve file: {row[0]!r} is not a day's parameters"
            ) from None
        if all(v is None for v in values.values()):
            continue
        if (
            any(values[n] is None for n in _REQUIRED)
            or (values["BETA3"] is None) != (values["TAU2"] is None)
            or any(v is not None and not v.is_finite() for v in values.values())
            or values["TAU1"] <= 0
            or (values["TAU2"] is not None and values["TAU2"] <= 0)
        ):
            raise SourceError(f"the Fed's TIPS curve for {day} is not a whole curve")
        days.append(
            CurveDay(
                day,
                *(values[n] for n in ("BETA0", "BETA1", "BETA2")),
                values["BETA3"],
                values["TAU1"],
                values["TAU2"],
            )
        )
    if not days:
        raise SourceError("the Fed's TIPS curve file holds no curve")
    dates = [d.curve_date for d in days]
    if dates != sorted(set(dates)):
        raise SourceError("the Fed's TIPS curve file is not one row per day, in order")
    return days


class FedCurveClient(BaseSource):
    """Downloads the file: about 15 MB, the whole history every time."""

    name = "fedcurve"

    def __init__(self, url: str = URL, **kwargs):
        kwargs.setdefault("rate_per_min", 6)
        kwargs.setdefault("timeout", 120)
        super().__init__(**kwargs)
        self.url = url

    def curve(self) -> list[CurveDay]:
        content, _, _ = self._get(self.url, raw=True)
        return parse(content)
