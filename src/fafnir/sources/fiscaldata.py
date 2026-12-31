"""
Treasury's Fiscal Data API, for inflation-protected securities (ADR 0046).

``https://api.fiscaldata.treasury.gov`` is the Bureau of the Fiscal Service's open
data API: no key, and offered free and without restriction. Three tables are read:

``treasury_securities_auctions_v2``
    Every Treasury auction since 1979. The rows with ``inflation_protected = Yes``
    give each TIPS' terms and each reopening.
``tips_cpi_data_detail_v2``
    The reference CPI and index ratio for each outstanding TIPS and day. Seen
    2026-12-31: it starts on 2026-12-01, and Treasury says its history will follow.
``tips_cpi_data_detail``
    The table it replaces, from 2008-05-01 to 2026-11-30, no longer updated.
    Treasury retires it in spring 2027.

Every value arrives as text, a missing one as the text ``"null"``; numbers become
``Decimal`` here and never pass through a float. A row that lacks a field, or holds
one that is not what its name says, refuses the whole answer: these are Treasury's
own terms, and half a table of them is worse than yesterday's.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Iterator, Optional

from fafnir.sources.base import BaseSource, SourceError

BASE_URL = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service"
T_AUCTIONS = "v1/accounting/od/treasury_securities_auctions_v2"
T_INDEX = "v1/accounting/od/tips_cpi_data_detail_v2"
T_INDEX_RETIRING = "v1/accounting/od/tips_cpi_data_detail"

PAGE_SIZE = 10000
#: Treasury names each month's file by the day it was published: CPI_20261210.xml.
_FILE = re.compile(r"^CPI_(\d{4})(\d{2})(\d{2})\.xml$")

_AUCTION_FIELDS = (
    "cusip",
    "security_type",
    "original_security_term",
    "int_rate",
    "dated_date",
    "maturity_date",
    "ref_cpi_on_orig_dated_date",
    "reopening",
    "announcemt_date",
    "comp_auction_close_date",
    "issue_date",
    "high_yield",
    "adj_price",
    "index_ratio_on_issue_date",
    "grand_total_par_awarded",
)
_INDEX_FIELDS = ("cusip", "index_date", "ref_cpi", "index_ratio", "xml_link")


@dataclass(frozen=True)
class Auction:
    cusip: str
    security_type: str
    original_term: str
    coupon_pct: Decimal
    dated_date: date
    maturity_date: date
    ref_cpi_dated_date: Decimal
    is_reopening: bool
    announced_on: date
    auction_date: date
    issue_date: date
    high_yield_pct: Decimal
    adjusted_price: Decimal
    index_ratio: Decimal
    par_awarded: Decimal


@dataclass(frozen=True)
class IndexRow:
    cusip: str
    index_date: date
    ref_cpi: Decimal
    index_ratio: Decimal
    published_on: date
    source_file: str


class _Row:
    """One row of an answer, read field by field with its place in any error."""

    def __init__(self, table: str, row: Any):
        self.table = table
        self.row = row if isinstance(row, dict) else {}

    def _refuse(self, name: str, why: str) -> SourceError:
        return SourceError(
            f"{self.table}: {name} of {self.row.get('cusip', 'a row')!s} {why}"
        )

    def text(self, name: str) -> str:
        value = self.row.get(name)
        if not isinstance(value, str) or value.strip() in ("", "null"):
            raise self._refuse(name, "is missing")
        return value.strip()

    def day(self, name: str) -> date:
        value = self.text(name)
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise self._refuse(name, f"is {value!r}, not a date") from None

    def number(self, name: str) -> Decimal:
        value = self.text(name)
        try:
            number = Decimal(value)
        except InvalidOperation:
            number = Decimal("NaN")
        if not number.is_finite():
            raise self._refuse(name, f"is {value!r}, not a number")
        return number

    def flag(self, name: str) -> bool:
        value = self.text(name)
        if value not in ("Yes", "No"):
            raise self._refuse(name, f"is {value!r}, not Yes or No")
        return value == "Yes"


def parse_auction(raw: Any) -> Auction:
    row = _Row("treasury_securities_auctions_v2", raw)
    return Auction(
        cusip=row.text("cusip"),
        security_type=row.text("security_type"),
        original_term=row.text("original_security_term"),
        coupon_pct=row.number("int_rate"),
        dated_date=row.day("dated_date"),
        maturity_date=row.day("maturity_date"),
        ref_cpi_dated_date=row.number("ref_cpi_on_orig_dated_date"),
        is_reopening=row.flag("reopening"),
        announced_on=row.day("announcemt_date"),
        auction_date=row.day("comp_auction_close_date"),
        issue_date=row.day("issue_date"),
        high_yield_pct=row.number("high_yield"),
        adjusted_price=row.number("adj_price"),
        index_ratio=row.number("index_ratio_on_issue_date"),
        par_awarded=row.number("grand_total_par_awarded"),
    )


def parse_index_row(raw: Any) -> IndexRow:
    row = _Row("tips_cpi_data_detail", raw)
    name = row.text("xml_link")
    match = _FILE.match(name)
    try:
        published = date(*(int(g) for g in match.groups())) if match else None
    except ValueError:
        published = None
    if published is None:
        raise SourceError(
            f"tips_cpi_data_detail: {name!r} does not name its publication day "
            "(CPI_YYYYMMDD.xml expected)"
        )
    return IndexRow(
        cusip=row.text("cusip"),
        index_date=row.day("index_date"),
        ref_cpi=row.number("ref_cpi"),
        index_ratio=row.number("index_ratio"),
        published_on=published,
        source_file=name,
    )


class FiscalDataClient(BaseSource):
    """Reads the three tables, a page at a time."""

    name = "fiscaldata"

    def __init__(self, base_url: str = BASE_URL, **kwargs):
        kwargs.setdefault("rate_per_min", 60)
        kwargs.setdefault("timeout", 90)
        super().__init__(**kwargs)
        self.base_url = base_url.rstrip("/")

    def _rows(
        self, table: str, *, fields: tuple, where: str, sort: str
    ) -> Iterator[Any]:
        page, seen = 1, 0
        while True:
            body, _, _ = self._get(
                f"{self.base_url}/{table}",
                params={
                    "fields": ",".join(fields),
                    "filter": where,
                    "sort": sort,
                    "page[number]": page,
                    "page[size]": PAGE_SIZE,
                },
            )
            try:
                rows, total = body["data"], int(body["meta"]["total-count"])
            except (KeyError, TypeError, ValueError):
                raise SourceError(
                    f"{table}: the answer has no data and count"
                ) from None
            yield from rows
            seen += len(rows)
            if seen >= total:
                return
            if not rows:
                raise SourceError(f"{table}: {seen} of {total} rows arrived")
            page += 1

    def tips_auctions(self) -> list[Auction]:
        """Every auction of an inflation-protected security, oldest first."""
        return [
            parse_auction(r)
            for r in self._rows(
                T_AUCTIONS,
                fields=_AUCTION_FIELDS,
                where="inflation_protected:eq:Yes",
                sort="issue_date,cusip",
            )
        ]

    def tips_index(
        self, *, start: date, before: Optional[date] = None, retiring: bool = False
    ) -> Iterator[IndexRow]:
        """Reference CPI and index ratio rows from ``start``, before ``before``, in
        date order; from the table Treasury is retiring with ``retiring``."""
        where = f"index_date:gte:{start.isoformat()}"
        if before is not None:
            where += f",index_date:lt:{before.isoformat()}"
        for raw in self._rows(
            T_INDEX_RETIRING if retiring else T_INDEX,
            fields=_INDEX_FIELDS,
            where=where,
            sort="index_date,cusip",
        ):
            yield parse_index_row(raw)
