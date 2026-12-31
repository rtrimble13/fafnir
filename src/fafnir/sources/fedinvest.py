"""
Treasury's daily security prices, read from a file a person saved (ADR 0046).

The Federal Investments Program ("FedInvest") posts a price for every marketable
Treasury each business day, at
https://www.treasurydirect.gov/GA-FI/FedInvest/selectSecurityPriceDate. That site's
robots.txt asks every automated reader but one to stay out, so nothing here makes a
request: a person opens the page, picks a day, and saves either

- the page itself (HTML), which states its day ("Prices For: December 30, 2026"); or
- its CSV, which does not, so the caller has to give it.

Both carry the same eight columns: CUSIP, security type, rate, maturity date, call
date, buy, sell, end of day. ``0.000000`` means no price was posted. The HTML form
was read from the page of 2026-12-30. The CSV's form is the published description of
it and has not been checked against a file (``UNVERIFIED``): anything else in it is
refused, never guessed at.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Optional

from fafnir.sources.base import SourceError

TIPS = "TIPS"
_STATED_DAY = re.compile(r"Prices For:\s*([A-Z][a-z]+ \d{1,2}, \d{4})")
_CUSIP = re.compile(r"^[0-9A-Z]{9}$")


@dataclass(frozen=True)
class PriceRow:
    cusip: str
    coupon_pct: Decimal
    maturity_date: date
    buy: Optional[Decimal]
    sell: Optional[Decimal]
    end_of_day: Optional[Decimal]


@dataclass(frozen=True)
class PriceFile:
    price_date: date
    sha256: str
    #: Every security in the file; only the TIPS are kept as rows.
    securities: int
    tips: tuple[PriceRow, ...]


class _Table(HTMLParser):
    """The cells of every table row, and the page's text."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self.text: list[str] = []
        self._cell: Optional[list[str]] = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.rows.append([])
        elif tag == "td":
            self._cell = []

    def handle_endtag(self, tag):
        if tag == "td" and self._cell is not None:
            if self.rows:
                self.rows[-1].append("".join(self._cell).strip())
            self._cell = None

    def handle_data(self, data):
        self.text.append(data)
        if self._cell is not None:
            self._cell.append(data)


def _price(text: str, cusip: str) -> Optional[Decimal]:
    try:
        value = Decimal(text)
    except InvalidOperation:
        value = Decimal("NaN")
    if not value.is_finite() or value < 0:
        raise SourceError(f"{cusip}: {text!r} is not a price")
    return value or None


def _tips_row(cells: list[str]) -> PriceRow:
    cusip, _, rate, maturity, _, buy, sell, close = cells
    try:
        coupon = Decimal(rate.removesuffix("%"))
        matures = datetime.strptime(maturity, "%m/%d/%Y").date()
    except (InvalidOperation, ValueError):
        raise SourceError(
            f"{cusip}: rate {rate!r} or maturity {maturity!r} is not one"
        ) from None
    row = PriceRow(
        cusip, coupon, matures, *(_price(p, cusip) for p in (buy, sell, close))
    )
    if row.buy is None and row.sell is None and row.end_of_day is None:
        raise SourceError(f"{cusip}: the file gives it no price at all")
    return row


def parse(content: bytes, *, price_date: Optional[date] = None) -> PriceFile:
    """Read a saved page or CSV. ``price_date`` is required for a CSV, and for a page
    must agree with the day the page states."""
    text = content.decode("utf-8-sig", errors="replace")
    if "<html" in text[:2000].lower() or "<!doctype html" in text[:2000].lower():
        table = _Table()
        table.feed(text)
        stated = _STATED_DAY.search(" ".join("".join(table.text).split()))
        if stated is None:
            raise SourceError(
                "the page does not say which day its prices are for: save the page "
                "that shows them, not the one that asks for a date"
            )
        day = datetime.strptime(stated.group(1), "%B %d, %Y").date()
        if price_date is not None and price_date != day:
            raise SourceError(f"the page's prices are for {day}, not {price_date}")
        rows = [r for r in table.rows if len(r) == 8]
    else:
        if price_date is None:
            raise SourceError("a CSV does not state its day: give it with --date")
        day = price_date
        rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text)) if r]
        if rows and rows[0][0].upper() == "CUSIP":
            rows = rows[1:]
    if not rows:
        raise SourceError("the file holds no prices")
    for row in rows:
        if len(row) != 8 or not _CUSIP.match(row[0]):
            raise SourceError(
                f"a row is not CUSIP, type, rate, maturity, call, buy, sell and end "
                f"of day: {','.join(row)[:80]!r}"
            )
    tips = tuple(_tips_row(r) for r in rows if r[1].upper() == TIPS)
    if not tips:
        raise SourceError("the file holds no TIPS")
    if len({t.cusip for t in tips}) != len(tips):
        raise SourceError("the file gives a TIPS twice")
    return PriceFile(day, hashlib.sha256(content).hexdigest(), len(rows), tips)
