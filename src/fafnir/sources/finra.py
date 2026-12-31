"""
FINRA's equity short interest files (factor library FL-0).

FINRA publishes the short positions its members report under Rule 4560 twice a month,
one public file per settlement date, no key needed::

    https://cdn.finra.org/equity/otcmarket/biweekly/shrtYYYYMMDD.csv

The date is the settlement date. The file is text with a header line, its fields
separated by ``|``, and quoted with ``"`` from the file of 2026-09-15 on.

Measured on 2026-12-31, over all 216 files FINRA served then:

- the first is 2017-12-29's, and none is missing since;
- each covers exchange-listed securities as well as over-the-counter ones, 15,495 rows
  in the first and 22,600 in the last, one row per symbol, under one header;
- FINRA publishes the figures on its schedule's day, the seventh session after the
  settlement date, but uploads this file at 6:00 Eastern on a later Monday, up to
  seven days after. Files up to mid-2023 were all uploaded again on 2023-07-27, and
  a few later ones have been since, so ``Last-Modified`` does not date a publication;
- symbols carry no punctuation: BRK.B is ``BRKB``, a preferred is ``BACPRL``.

:func:`parse` reads one file. A header without the columns the archive is for is
refused whole (:class:`FinraFormatError`): FINRA changed the layout, and guessing at
it would store wrong numbers. A single row that cannot be read is set aside and
reported, and the rest of the file stands.

Nothing here imports the warehouse (ADR 0017).
"""

from __future__ import annotations

import csv
import hashlib
import io
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import format_datetime, parsedate_to_datetime
from typing import Iterable, NamedTuple, Optional

import requests

from fafnir.logging_config import get_logger
from fafnir.sources.base import (
    MAX_RETRY_AFTER_SECONDS,
    RateLimiter,
    SourceError,
    TransientSourceError,
)

logger = get_logger("sources.finra")

BASE_URL = "https://cdn.finra.org/equity/otcmarket/biweekly"
#: Requests a minute. The nightly makes one or two; only the backfill is held by it.
DEFAULT_RATE_PER_MIN = 60
#: The files are public and FINRA asks for no identification. A plain product name.
USER_AGENT = "fafnir-warehouse"

#: How the CDN's storage answers for a file it does not hold: a 403 with this in the
#: body, not a 404. Any other 403 is a refusal, and an error.
_MISSING_OBJECT = b"<Code>AccessDenied</Code>"

#: The columns a file must have, by FINRA's names.
REQUIRED = (
    "symbolCode",
    "currentShortPositionQuantity",
    "settlementDate",
)
#: The columns read when the file has them.
OPTIONAL = (
    "issueName",
    "issuerServicesGroupExchangeCode",
    "marketClassCode",
    "previousShortPositionQuantity",
    "averageDailyVolumeQuantity",
    "daysToCoverQuantity",
    "stockSplitFlag",
    "revisionFlag",
)


class FinraNotFound(SourceError):
    """FINRA does not hold the file: not published yet, or no longer online."""


class FinraFormatError(SourceError):
    """The file is not laid out as a short interest file."""


class ShortInterestRow(NamedTuple):
    """One row of a file, typed."""

    line_no: int
    symbol: str
    issue_name: Optional[str]
    exchange_code: Optional[str]
    market_class: Optional[str]
    short_position: int
    previous_short_position: Optional[int]
    average_daily_volume: Optional[int]
    days_to_cover: Optional[Decimal]
    is_split: bool
    is_revised: bool


@dataclass(frozen=True)
class RejectedRow:
    """A row that could not be read, and why."""

    line_no: int
    reason: str
    text: str


@dataclass
class ShortInterestFile:
    """A parsed file."""

    settlement_date: date
    columns: list[str]
    rows: list[ShortInterestRow] = field(default_factory=list)
    rejected: list[RejectedRow] = field(default_factory=list)


@dataclass(frozen=True)
class Download:
    """A file as FINRA served it."""

    file_name: str
    content: bytes
    last_modified: Optional[datetime]


def file_name(settlement_date: date) -> str:
    return f"shrt{settlement_date:%Y%m%d}.csv"


def _date(text: str) -> date:
    """``2026-12-15`` or ``20261215``."""
    text = text.strip()
    return datetime.strptime(text, "%Y-%m-%d" if "-" in text else "%Y%m%d").date()


def _count(text: str) -> Optional[int]:
    """A share count: a whole number, zero or more. Empty is None."""
    text = text.strip()
    if not text:
        return None
    value = Decimal(text)
    if not value.is_finite() or value < 0 or value != value.to_integral_value():
        raise ValueError(f"not a share count: {text!r}")
    return int(value)


def _ratio(text: str) -> Optional[Decimal]:
    text = text.strip()
    if not text:
        return None
    value = Decimal(text)
    if not value.is_finite() or value < 0:
        raise ValueError(f"not a ratio: {text!r}")
    return value


def _flag(text: str) -> bool:
    """FINRA marks a flag with a letter (``S``, ``R``, ``Y``) and leaves it empty
    otherwise; ``N`` is read as unset too."""
    return text.strip().upper() not in ("", "N")


def parse(content: bytes) -> ShortInterestFile:
    """Read one file. Raises :class:`FinraFormatError` when it is not a short interest
    file: a missing column, no rows, or more than one settlement date."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("cp1252", errors="replace")
    header, _, _ = text.partition("\n")
    delimiter = "|" if "|" in header else ","
    # An unquoted file can hold a quote in an issue's name, which is then a quote.
    quoted = delimiter == "," or header.startswith('"')
    quoting = csv.QUOTE_MINIMAL if quoted else csv.QUOTE_NONE
    reader = csv.reader(
        io.StringIO(text, newline=""), delimiter=delimiter, quoting=quoting
    )
    columns = [c.strip() for c in next(reader, [])]
    missing = [c for c in REQUIRED if c not in columns]
    if missing:
        raise FinraFormatError(
            f"no column {', '.join(missing)} in the header {columns[:20]}"
        )
    at = {c: columns.index(c) for c in REQUIRED + OPTIONAL if c in columns}

    rows: list[ShortInterestRow] = []
    rejected: list[RejectedRow] = []
    dates: set[date] = set()
    for values in reader:
        line_no = reader.line_num
        if not any(v.strip() for v in values):
            continue
        try:
            if len(values) != len(columns):
                raise ValueError(f"{len(values)} fields, the header has {len(columns)}")
            cell = {c: values[i] for c, i in at.items()}
            symbol = cell["symbolCode"].strip()
            if not symbol:
                raise ValueError("no symbol")
            position = _count(cell["currentShortPositionQuantity"])
            if position is None:
                raise ValueError("no short position")
            settled = _date(cell["settlementDate"])
            row = ShortInterestRow(
                line_no=line_no,
                symbol=symbol,
                issue_name=cell.get("issueName", "").strip() or None,
                exchange_code=cell.get("issuerServicesGroupExchangeCode", "").strip()
                or None,
                market_class=cell.get("marketClassCode", "").strip() or None,
                short_position=position,
                previous_short_position=_count(
                    cell.get("previousShortPositionQuantity", "")
                ),
                average_daily_volume=_count(cell.get("averageDailyVolumeQuantity", "")),
                days_to_cover=_ratio(cell.get("daysToCoverQuantity", "")),
                is_split=_flag(cell.get("stockSplitFlag", "")),
                is_revised=_flag(cell.get("revisionFlag", "")),
            )
        except (ValueError, InvalidOperation) as exc:
            reason = str(exc) or "not a number"
            if isinstance(exc, InvalidOperation):
                reason = "not a number"
            rejected.append(RejectedRow(line_no, reason, delimiter.join(values)[:300]))
            continue
        dates.add(settled)
        rows.append(row)
    if not rows:
        raise FinraFormatError(f"no readable row ({len(rejected)} rejected)")
    if len(dates) > 1:
        raise FinraFormatError(
            "more than one settlement date: "
            + ", ".join(str(d) for d in sorted(dates)[:5])
        )
    return ShortInterestFile(dates.pop(), columns, rows, rejected)


class FinraClient:
    """Throttled, retrying downloads of the files."""

    name = "finra"

    def __init__(
        self,
        *,
        rate_per_min: int = DEFAULT_RATE_PER_MIN,
        timeout: int = 60,
        max_retries: int = 4,
        session: Optional[requests.Session] = None,
        base_url: str = BASE_URL,
        sleep=time.sleep,
    ) -> None:
        self.limiter = RateLimiter(rate_per_min, period=60.0)
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        self.base_url = base_url.rstrip("/")
        self._session = session or requests.Session()
        self._sleep = sleep
        self.request_count = 0
        self.bytes_downloaded = 0

    def download(
        self,
        settlement_date: date,
        *,
        unless: Iterable[str] = (),
        modified_since: Optional[datetime] = None,
    ) -> Optional[Download]:
        """The file of one settlement date. ``unless`` holds the sha256 of each
        version already held, and ``modified_since`` the ``Last-Modified`` of the
        latest; None when FINRA still serves one of them. Raises
        :class:`FinraNotFound` when FINRA does not hold the file."""
        name = file_name(settlement_date)
        resp = self._get(f"{self.base_url}/{name}", modified_since)
        if resp.status_code == 304 or hashlib.sha256(resp.content).hexdigest() in set(
            unless
        ):
            return None
        return Download(
            name, resp.content, _http_date(resp.headers.get("Last-Modified"))
        )

    def _get(
        self, url: str, modified_since: Optional[datetime] = None
    ) -> requests.Response:
        headers = {"User-Agent": USER_AGENT}
        if modified_since is not None:
            headers["If-Modified-Since"] = format_datetime(
                modified_since.astimezone(timezone.utc), usegmt=True
            )
        last: Optional[str] = None
        for attempt in range(self.max_retries):
            is_last = attempt == self.max_retries - 1
            self.limiter.acquire()
            try:
                resp = self._session.get(url, headers=headers, timeout=self.timeout)
            except requests.RequestException as exc:
                last = f"{type(exc).__name__}: {exc}"
                if not is_last:
                    self._sleep(min(60.0, 2.0**attempt))
                continue
            self.request_count += 1
            self.bytes_downloaded += len(resp.content)
            status = resp.status_code
            if status in (200, 304):
                return resp
            if status == 404 or (
                status == 403 and _MISSING_OBJECT in resp.content[:2048]
            ):
                raise FinraNotFound(f"{url}: not at FINRA (HTTP {status})")
            if status != 429 and status < 500:
                raise SourceError(f"{url}: HTTP {status}")
            last = f"HTTP {status}"
            if not is_last:
                self._sleep(
                    _retry_after(resp.headers.get("Retry-After"))
                    or min(60.0, 2.0**attempt)
                )
        raise TransientSourceError(f"{url}: no answer after retries ({last})")


def _http_date(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None


def _retry_after(value: Optional[str]) -> Optional[int]:
    try:
        return max(0, min(int(float(value or "")), MAX_RETRY_AFTER_SECONDS))
    except ValueError:
        return None
