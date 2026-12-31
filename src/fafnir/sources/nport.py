"""
SEC Form N-PORT: what a fund held, as it filed it (ADR 0045).

A registered fund reports its whole portfolio to the SEC on Form N-PORT. The report
for the last month of each of its fiscal quarters is public, as form ``NPORT-P``
(an amendment is ``NPORT-P/A``), about 60 days after the month's end. Two reads,
both through :class:`~fafnir.sources.edgar.EdgarClient`:

the submission's SGML header
    When the SEC accepted it, its period, and the fund it is for: a series ID, and
    the share classes of the series with their tickers. A trust's CIK names every
    fund in it, so the series is what tells two of them apart. A unit investment
    trust (SPY) has no series, and its CIK is the fund.
``primary_doc.xml``
    The report: the fund's net assets and one ``invstOrSec`` per position.

Not every fund files it: a commodity pool (DBC) and a grantor trust (GLD) do not,
nor does an exchange-traded note.

Nothing here imports the warehouse (ADR 0017), and nothing here fetches.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Optional
from zoneinfo import ZoneInfo

from fafnir.sources.base import SourceError

#: The public forms. ``NPORT-EX`` (exhibits alone) and ``NT NPORT-P`` (a notice of
#: late filing) hold no portfolio.
FORMS = frozenset({"NPORT-P", "NPORT-P/A"})

#: The document of a submission that holds the report.
DOCUMENT = "primary_doc.xml"

#: How a filing writes "not given". ``NA`` is not here: it is a country and a ticker.
_NOT_GIVEN = frozenset({"", "N/A", "XXXX"})

#: EDGAR writes its times in US Eastern.
_EDGAR_TZ = ZoneInfo("America/New_York")


def is_nport(form_type: str) -> bool:
    return form_type.strip().upper() in FORMS


# ---------------------------------------------------------------------------
# The header
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ShareClass:
    class_id: str
    name: Optional[str] = None
    ticker: Optional[str] = None

    def as_dict(self) -> dict:
        return {"class_id": self.class_id, "name": self.name, "ticker": self.ticker}


@dataclass(frozen=True)
class NportHeader:
    accepted_at: datetime
    period_end: Optional[date]
    series_id: Optional[str]
    series_name: Optional[str]
    classes: tuple[ShareClass, ...] = ()


_ACCEPTED = re.compile(r"<ACCEPTANCE-DATETIME>\s*(\d{14})")
_PERIOD = re.compile(r"CONFORMED PERIOD OF REPORT:\s*(\d{8})")
_SERIES = re.compile(r"<SERIES>(.*?)(?=<SERIES>|</SERIES>|\Z)", re.DOTALL)
_CLASS = re.compile(
    r"<CLASS-CONTRACT>(.*?)(?=<CLASS-CONTRACT>|</CLASS-CONTRACT>|\Z)", re.DOTALL
)
_HEADER_END = re.compile(r"</SEC-HEADER>", re.IGNORECASE)


def _tag(block: str, name: str) -> Optional[str]:
    """The text after ``<name>`` on its line, or None when absent or empty."""
    match = re.search(rf"<{re.escape(name)}>[ \t]*([^\r\n<]*)", block)
    return (match.group(1).strip() or None) if match else None


def parse_nport_header(text: str) -> NportHeader:
    """The header of an N-PORT submission.

    Refused (:class:`SourceError`) without its end tag or an acceptance time, which
    dates everything read from the filing, and when it names more than one series: an
    N-PORT report is one fund's.
    """
    end = _HEADER_END.search(text)
    if not end:
        raise SourceError("the N-PORT header has no end tag: read in part")
    head = text[: end.start()]
    accepted = _ACCEPTED.search(head)
    if not accepted:
        raise SourceError("the N-PORT header has no ACCEPTANCE-DATETIME")
    try:
        accepted_at = datetime.strptime(accepted.group(1), "%Y%m%d%H%M%S")
        period = _PERIOD.search(head)
        period_end = (
            datetime.strptime(period.group(1), "%Y%m%d").date() if period else None
        )
    except ValueError as exc:
        raise SourceError(f"the N-PORT header has a bad date: {exc}") from None
    series = {}
    for block in _SERIES.findall(head):
        series_id = _tag(block, "SERIES-ID")
        if series_id:
            series[series_id] = block
    if len(series) > 1:
        raise SourceError(f"the N-PORT header names {len(series)} series, not one")
    series_id, block = next(iter(series.items()), (None, ""))
    classes = []
    for part in _CLASS.findall(block):
        class_id = _tag(part, "CLASS-CONTRACT-ID")
        if class_id:
            classes.append(
                ShareClass(
                    class_id,
                    _tag(part, "CLASS-CONTRACT-NAME"),
                    _tag(part, "CLASS-CONTRACT-TICKER-SYMBOL"),
                )
            )
    return NportHeader(
        accepted_at=accepted_at.replace(tzinfo=_EDGAR_TZ),
        period_end=period_end,
        series_id=series_id,
        series_name=_tag(block, "SERIES-NAME"),
        classes=tuple(classes),
    )


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class NportHolding:
    """One position, as filed. ``line_no`` is its place in the filing, from 1."""

    line_no: int
    name: Optional[str] = None
    title: Optional[str] = None
    lei: Optional[str] = None
    cusip: Optional[str] = None
    isin: Optional[str] = None
    ticker: Optional[str] = None
    other_id: Optional[str] = None
    balance: Optional[Decimal] = None
    units: Optional[str] = None
    currency: Optional[str] = None
    exchange_rate: Optional[Decimal] = None
    value_usd: Optional[Decimal] = None
    weight_pct: Optional[Decimal] = None
    payoff_profile: Optional[str] = None
    asset_category: Optional[str] = None
    issuer_category: Optional[str] = None
    country: Optional[str] = None
    is_restricted: Optional[bool] = None
    fair_value_level: Optional[str] = None
    maturity_date: Optional[date] = None
    coupon_kind: Optional[str] = None
    coupon_rate: Optional[Decimal] = None


@dataclass(frozen=True)
class NportReport:
    cik: Optional[str]  # ten digits
    series_id: Optional[str]
    series_name: Optional[str]
    report_date: date
    fiscal_year_end: Optional[date]
    total_assets: Optional[Decimal]
    total_liabilities: Optional[Decimal]
    net_assets: Optional[Decimal]
    holdings: list[NportHolding] = field(default_factory=list)


def _local(element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _child(element, *path: str):
    """The first descendant along ``path``, by local name; None when a step is
    missing. The document's namespace is not relied on."""
    for name in path:
        if element is None:
            return None
        element = next((c for c in element if _local(c) == name), None)
    return element


def _text(element, *path: str) -> Optional[str]:
    found = _child(element, *path)
    text = (found.text or "").strip() if found is not None else ""
    return None if text.upper() in _NOT_GIVEN else text


def _attr(element, name: str) -> Optional[str]:
    if element is None:
        return None
    value = (element.get(name) or "").strip()
    return None if value.upper() in _NOT_GIVEN else value


def _number(text: Optional[str], what: str) -> Optional[Decimal]:
    if text is None:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        value = Decimal("NaN")
    if not value.is_finite():
        raise SourceError(f"{what} is not a number: {text!r}")
    return value


def _day(text: Optional[str], what: str) -> Optional[date]:
    if text is None:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        raise SourceError(f"{what} is not a date: {text!r}") from None


def _identifier(text: Optional[str], length: int) -> Optional[str]:
    """A CUSIP, ISIN or LEI, upper case; None for a placeholder (all zeros) or anything
    not ``length`` letters and digits."""
    value = (text or "").strip().upper()
    if len(value) != length or not value.isalnum() or not value.strip("0"):
        return None
    return value


def _either(element, plain: str, conditional: str, attribute: str):
    """N-PORT writes a listed value as ``<plain>`` and any other as
    ``<conditional attribute= desc=>``: the value, or the description where the
    attribute only says ``OTHER``."""
    value = _text(element, plain)
    if value:
        return value
    other = _child(element, conditional)
    value = _attr(other, attribute)
    if value and value.upper() != "OTHER":
        return value
    return _attr(other, "desc") or value


def _holding(element, line_no: int) -> NportHolding:
    where = f"position {line_no}:"
    ids = _child(element, "identifiers")
    other = _child(ids, "other")
    other_value = _attr(other, "value")
    currency, rate = _text(element, "curCd"), None
    if currency is None:
        conditional = _child(element, "currencyConditional")
        currency = _attr(conditional, "curCd")
        rate = _number(_attr(conditional, "exchangeRt"), f"{where} exchange rate")
    units = _text(element, "units")
    if units == "OU":
        units = _text(element, "descOthUnits") or units
    restricted = _text(element, "isRestrictedSec")
    debt = _child(element, "debtSec")
    return NportHolding(
        line_no=line_no,
        name=_text(element, "name"),
        title=_text(element, "title"),
        lei=_identifier(_text(element, "lei"), 20),
        cusip=_identifier(_text(element, "cusip"), 9),
        isin=_identifier(_attr(_child(ids, "isin"), "value"), 12),
        ticker=_attr(_child(ids, "ticker"), "value"),
        other_id=(
            f"{_attr(other, 'otherDesc') or 'other'}={other_value}"
            if other_value
            else None
        ),
        balance=_number(_text(element, "balance"), f"{where} balance"),
        units=units,
        currency=currency,
        exchange_rate=rate,
        value_usd=_number(_text(element, "valUSD"), f"{where} valUSD"),
        weight_pct=_number(_text(element, "pctVal"), f"{where} pctVal"),
        payoff_profile=_text(element, "payoffProfile"),
        asset_category=_either(element, "assetCat", "assetConditional", "assetCat"),
        issuer_category=_either(element, "issuerCat", "issuerConditional", "issuerCat"),
        country=_text(element, "invCountry"),
        is_restricted=None if restricted is None else restricted.upper() == "Y",
        fair_value_level=_text(element, "fairValLevel"),
        maturity_date=_day(_text(debt, "maturityDt"), f"{where} maturityDt"),
        coupon_kind=_text(debt, "couponKind"),
        coupon_rate=_number(_text(debt, "annualizedRt"), f"{where} annualizedRt"),
    )


def parse_nport(document: bytes) -> NportReport:
    """Read a report whole, or refuse it (:class:`SourceError`): a position whose
    value or weight does not read is never dropped in silence."""
    if b"<!DOCTYPE" in document[:4096] or b"<!ENTITY" in document[:4096]:
        raise SourceError("the N-PORT document declares a DTD: not read")
    try:
        root = ET.fromstring(document)
    except ET.ParseError as exc:
        raise SourceError(f"the N-PORT document is not XML: {exc}") from None
    form = _child(root, "formData")
    general = _child(form, "genInfo")
    fund = _child(form, "fundInfo")
    report_date = _day(_text(general, "repPdDate"), "repPdDate")
    if report_date is None:
        raise SourceError("the N-PORT document has no repPdDate")
    cik = _text(general, "regCik")
    if cik is not None and not (cik.isdigit() and len(cik) <= 10):
        raise SourceError(f"the N-PORT document's regCik is not a CIK: {cik!r}")
    listed = _child(form, "invstOrSecs")
    positions = [
        _holding(element, n)
        for n, element in enumerate(
            (e for e in (listed if listed is not None else ()) if _is_position(e)),
            start=1,
        )
    ]
    return NportReport(
        cik=cik.zfill(10) if cik else None,
        series_id=_text(general, "seriesId"),
        series_name=_text(general, "seriesName"),
        report_date=report_date,
        fiscal_year_end=_day(_text(general, "repPdEnd"), "repPdEnd"),
        total_assets=_number(_text(fund, "totAssets"), "totAssets"),
        total_liabilities=_number(_text(fund, "totLiabs"), "totLiabs"),
        net_assets=_number(_text(fund, "netAssets"), "netAssets"),
        holdings=positions,
    )


def _is_position(element) -> bool:
    return _local(element) == "invstOrSec"
