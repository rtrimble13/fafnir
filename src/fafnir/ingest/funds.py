"""
Funds the operator loads by hand (ADR 0047, migration 0079): a mutual fund no vendor
feeds, and any fund's splits by asset class, geography and sector.

Three steps, each from the CLI (``fafnir fund``) and each on its own schedule:

:func:`add_fund`
    Puts the fund in the security master, or takes over one a vendor used to feed.
:func:`load_prices`
    NAVs and distributions from a CSV file, into ``core.daily_price`` and
    ``core.corporate_action`` as ``source = 'operator'`` rows, and then the fund's
    adjustment factors. From there every price read serves the fund like any other.
:func:`load_mix`
    Splits from a CSV file, into ``core.fund_mix``.

A FILE IS LOADED WHOLE OR NOT AT ALL. It is read and checked in full first, and every
problem found is listed with its line. A person made or downloaded the file and is
there to fix it, so nothing is quarantined and no flag is raised.

NOTHING STORED IS REWRITTEN UNASKED. Files overlap (each month's download usually
holds the last one's), so a value that is already stored is passed over, and one that
differs from what is stored stops the load: a NAV off by a digit, another fund's file,
or a distribution-adjusted download. ``revise`` says the file is right. It changes
rows that were loaded by hand and never a vendor's.

RAW NAVS ONLY. A NAV is published in cents (``fund_nav``: 0.01). A download adjusted
for distributions is not, and storing one would count every distribution twice, so a
file whose NAVs are mostly off the cent is refused unless the operator says the fund
is quoted that way.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Iterable, Optional

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.ingest import adjustments
from fafnir.ingest import daily_price as dp
from fafnir.ingest.fund_nav import CENT, off_cent
from fafnir.ingest.rates import eastern_today
from fafnir.ingest.runlog import RunLog
from fafnir.ingest.security_master import ensure_venue
from fafnir.ingest.tracked import FUND_EXCHANGE
from fafnir.logging_config import get_logger

logger = get_logger("ingest.funds")

SOURCE = "operator"
PRICE_ENDPOINT = "fund-prices"
MIX_ENDPOINT = "fund-mix"

#: Two NAVs, or two distributions, this close are the same one. A distribution is
#: declared to six decimals or so; a NAV is published in cents.
NAV_TOLERANCE = Decimal("0.005")
DISTRIBUTION_TOLERANCE = Decimal("0.000001")
#: A NAV this far from the one before it, distribution included, is reported: more
#: often a slipped digit than a day's return.
LARGE_MOVE = Decimal("0.20")
#: Shares may add up to this much without being refused (rounding), and this little
#: without being reported.
MIX_MAX, MIX_FULL = Decimal("1.01"), Decimal("0.99")
#: Problems listed before the rest are counted.
MAX_PROBLEMS = 20

DIMENSIONS = ("asset_class", "region", "country", "sector")

_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,14}$")
_DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%b %d, %Y", "%B %d, %Y", "%Y%m%d")

#: Column names, lower case with every run of other characters as one space.
_FUND_COLUMNS = ("symbol", "fund", "ticker")
_DATE_COLUMNS = ("date", "trade date", "nav date")
_NAV_COLUMNS = ("nav", "price", "close", "nav price", "close price")
#: Everything a row paid, and the parts it may be given in, which are added up.
_TOTAL_COLUMNS = ("distribution", "distributions", "total distribution")
_PART_COLUMNS = (
    "dividend",
    "dividends",
    "income",
    "capital gain",
    "capital gains",
    "cap gain",
    "cap gains",
    "short term gain",
    "short term gains",
    "long term gain",
    "long term gains",
    "short term capital gain",
    "short term capital gains",
    "long term capital gain",
    "long term capital gains",
)
#: A column with one of these words that is none of the above is asked about, never
#: passed over: money left out of a return would not be missed.
_MONEY_WORDS = {
    *("distribution", "distributions", "dividend", "dividends"),
    *("gain", "gains", "income"),
}
_MIX_COLUMNS = {
    "as_of": ("as of", "as of date", "date"),
    "dimension": ("dimension", "split", "type"),
    "label": ("label", "name", "category"),
    "source": ("source",),
    "published": ("published", "published on"),
}
_PERCENT_COLUMNS = ("percent", "weight pct", "weight percent", "pct")
_WEIGHT_COLUMNS = ("weight", "fraction")
_DIMENSION_NAMES = {
    "asset class": "asset_class",
    "asset classes": "asset_class",
    "region": "region",
    "regions": "region",
    "geography": "region",
    "country": "country",
    "countries": "country",
    "sector": "sector",
    "sectors": "sector",
}

#: The sectors the security master holds, and what S&P/MSCI's GICS and other fact
#: sheets call them. The names map one to one; a few companies sit elsewhere in the
#: two schemes.
SECTORS = (
    "Basic Materials",
    "Communication Services",
    "Consumer Cyclical",
    "Consumer Defensive",
    "Energy",
    "Financial Services",
    "Healthcare",
    "Industrials",
    "Real Estate",
    "Technology",
    "Utilities",
)
_SECTOR_ALIASES = {
    "materials": "Basic Materials",
    "communications": "Communication Services",
    "communication": "Communication Services",
    "telecommunication services": "Communication Services",
    "consumer discretionary": "Consumer Cyclical",
    "consumer staples": "Consumer Defensive",
    "financials": "Financial Services",
    "financial": "Financial Services",
    "health care": "Healthcare",
    "industrial": "Industrials",
    "information technology": "Technology",
    **{s.lower(): s for s in SECTORS},
}
#: Countries as fund companies write them, to ISO 3166-1 alpha-2. A code is taken as
#: it is; a name that is not here is kept as given and reported.
_COUNTRY_CODES = {
    "argentina": "AR",
    "australia": "AU",
    "austria": "AT",
    "belgium": "BE",
    "bermuda": "BM",
    "brazil": "BR",
    "canada": "CA",
    "cayman islands": "KY",
    "chile": "CL",
    "china": "CN",
    "colombia": "CO",
    "czech republic": "CZ",
    "czechia": "CZ",
    "denmark": "DK",
    "egypt": "EG",
    "finland": "FI",
    "france": "FR",
    "germany": "DE",
    "greece": "GR",
    "hong kong": "HK",
    "hungary": "HU",
    "india": "IN",
    "indonesia": "ID",
    "ireland": "IE",
    "israel": "IL",
    "italy": "IT",
    "japan": "JP",
    "kazakhstan": "KZ",
    "korea": "KR",
    "south korea": "KR",
    "republic of korea": "KR",
    "kuwait": "KW",
    "luxembourg": "LU",
    "malaysia": "MY",
    "mexico": "MX",
    "netherlands": "NL",
    "new zealand": "NZ",
    "norway": "NO",
    "peru": "PE",
    "philippines": "PH",
    "poland": "PL",
    "portugal": "PT",
    "qatar": "QA",
    "russia": "RU",
    "saudi arabia": "SA",
    "singapore": "SG",
    "south africa": "ZA",
    "spain": "ES",
    "sweden": "SE",
    "switzerland": "CH",
    "taiwan": "TW",
    "thailand": "TH",
    "turkey": "TR",
    "turkiye": "TR",
    "united arab emirates": "AE",
    "united kingdom": "GB",
    "uk": "GB",
    "great britain": "GB",
    "united states": "US",
    "united states of america": "US",
    "usa": "US",
    "u s": "US",
    "vietnam": "VN",
}


class FileRefused(ValueError):
    """A file that cannot be loaded, with every reason found."""

    def __init__(self, problems: Iterable[str]):
        self.problems = list(problems)
        shown = self.problems[:MAX_PROBLEMS]
        more = len(self.problems) - len(shown)
        if more:
            shown.append(f"... and {more} more")
        super().__init__("nothing was loaded:\n" + "\n".join(f"  - {p}" for p in shown))


class _DryRun(Exception):
    """Ends a dry run's transaction, so everything it did is rolled back."""


# ---------------------------------------------------------------------------
# Reading a file
# ---------------------------------------------------------------------------
def _words(text: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


@dataclass
class Table:
    """A CSV file: its columns by normalised name, and its rows with line numbers."""

    columns: dict[str, str]
    rows: list[tuple[int, dict[str, str]]]
    sha256: str

    def one(self, names: Iterable[str], what: str, *, required=True) -> Optional[str]:
        """The one column with one of these names."""
        found = [n for n in names if n in self.columns]
        if len(found) > 1:
            raise FileRefused(
                [
                    f"two columns could be the {what}: "
                    + ", ".join(self.columns[n] for n in found)
                ]
            )
        if not found and required:
            raise FileRefused(
                [
                    f"no {what} column: name one of the columns "
                    + " or ".join(repr(n) for n in names)
                ]
            )
        return found[0] if found else None


def read_table(content: bytes) -> Table:
    """A CSV with one header line, separated by commas, semicolons or tabs."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = content.decode("cp1252")
        except UnicodeDecodeError:
            raise FileRefused(["not a text file; save it as CSV"]) from None
    if "\x00" in text:
        raise FileRefused(["not a CSV file; save the sheet as CSV"])
    lines = text.splitlines()
    first = next((i for i, line in enumerate(lines) if line.strip()), None)
    if first is None:
        raise FileRefused(["the file is empty"])
    delimiter = max(",;\t", key=lines[first].count)
    reader = csv.reader(io.StringIO("\n".join(lines[first:])), delimiter=delimiter)
    try:
        records = [(first + reader.line_num, r) for r in reader]
    except csv.Error as exc:
        raise FileRefused([f"not a CSV file: {exc}"]) from exc
    header = records[0][1]
    names = [_words(h) for h in header]
    twice = [n for n, k in Counter(n for n in names if n).items() if k > 1]
    if twice:
        raise FileRefused([f"the header names {n!r} twice" for n in twice])
    rows, problems = [], []
    for line, cells in records[1:]:
        if not any(c.strip() for c in cells):
            continue
        if any(c.strip() for c in cells[len(names) :]):
            problems.append(f"line {line}: more values than the header has columns")
            continue
        cells = cells + [""] * (len(names) - len(cells))
        rows.append((line, {n: c.strip() for n, c in zip(names, cells) if n}))
    if problems:
        raise FileRefused(problems)
    if not rows:
        raise FileRefused(["the file has a header and no rows"])
    return Table(
        {n: h.strip() for n, h in zip(names, header) if n},
        rows,
        hashlib.sha256(content).hexdigest(),
    )


def _date(text: str) -> date:
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            continue
    raise ValueError(f"not a date: {text!r} (write 2026-12-31 or 12/31/2026)")


def _number(text: str) -> Decimal:
    raw = text.replace("$", "").replace(",", "").replace("%", "").strip()
    if raw.startswith("(") and raw.endswith(")"):
        raw = "-" + raw[1:-1]
    try:
        value = Decimal(raw)
    except InvalidOperation:
        value = Decimal("NaN")
    if not value.is_finite():
        raise ValueError(f"not a number: {text!r}")
    return value


def _blank(text: str) -> bool:
    return text in ("", "-", "--") or text.lower() in ("n/a", "na", "null")


# ---------------------------------------------------------------------------
# 1. The fund
# ---------------------------------------------------------------------------
@dataclass
class FundAdded:
    security_id: int
    symbol: str
    name: Optional[str]
    #: ``new`` (minted), ``adopted`` (it was there) or ``listed`` (already by hand).
    status: str

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def _identifier(value: Optional[str], length: int, what: str) -> Optional[str]:
    text = re.sub(r"[\s\-]", "", value or "").upper()
    if not text:
        return None
    if len(text) != length or not text.isalnum():
        raise ValueError(f"not {what}: {value!r} ({length} letters and digits)")
    return text


def add_fund(
    db: Database,
    symbol: str,
    *,
    name: Optional[str] = None,
    cik: Optional[str] = None,
    isin: Optional[str] = None,
    cusip: Optional[str] = None,
    currency: str = "USD",
    note: Optional[str] = None,
    added_by: str,
) -> FundAdded:
    """Put a fund in the security master for the operator to load.

    A ticker no listed security has is minted, as ``asset_type = 'fund'`` on the MUTF
    venue. One that is there already is taken over with its history, if it is a fund
    and no vendor feeds it: most funds FMP used to feed. The caller commits.
    """
    symbol = symbol.strip().upper()
    if not _SYMBOL.match(symbol):
        raise ValueError(f"not a ticker: {symbol!r}")
    name = " ".join((name or "").split()) or None
    cik = repo.normalize_cik(cik) if cik else None
    isin = _identifier(isin, 12, "an ISIN")
    cusip = _identifier(cusip, 9, "a CUSIP")
    currency = currency.strip().upper()
    if not re.fullmatch("[A-Z]{3}", currency):
        raise ValueError(f"not a currency code: {currency!r}")

    sid = repo.active_security_for_symbol(db, symbol, source=SOURCE)
    if sid is None:
        if name is None:
            raise ValueError(f"{symbol} is not in fafnir yet: give its --name")
        ensure_venue(db, FUND_EXCHANGE)
        sid = repo.upsert_security(
            db,
            primary_symbol=symbol,
            company_name=name,
            asset_type="fund",
            exchange_code=FUND_EXCHANGE,
            currency=currency,
            is_fund=True,
            cik=cik,
            isin=isin,
            cusip=cusip,
            source=SOURCE,
        )
        repo.upsert_symbol_xref(db, security_id=sid, symbol=symbol, source=SOURCE)
        status = "new"
    else:
        found = repo.fund_security(db, sid)
        what = f"{symbol} is {found['name'] or 'a security'} (security {sid})"
        if found["is_etf"] or not (found["is_fund"] or found["asset_type"] == "fund"):
            raise ValueError(f"{what}, which is not a mutual fund")
        if found["vendor_fed"] and found["feed_frozen_on"] is None:
            raise ValueError(f"{what}, and a vendor feeds its prices already")
        if found["currency"] != currency:
            raise ValueError(f"{what}, priced in {found['currency']}, not {currency}")
        for column, given in (("cik", cik), ("isin", isin), ("cusip", cusip)):
            if given and found[column] and found[column].strip().upper() != given:
                raise ValueError(
                    f"{what} with {column.upper()} {found[column]}, not {given}: is "
                    "it the same fund?"
                )
        status = "listed" if repo.is_manual_fund(db, sid) else "adopted"
        repo.adopt_manual_fund(db, sid, name=name, cik=cik, isin=isin, cusip=cusip)
    repo.set_manual_fund(db, sid, note=note, added_by=added_by)
    return FundAdded(sid, symbol, repo.fund_security(db, sid)["name"], status)


def _listed(db: Database, symbol: str) -> tuple[Optional[int], str]:
    """The security a ticker or ``sid:N`` names, and what to call it."""
    text = symbol.strip().upper()
    if text.startswith("SID:"):
        sid = int(text[4:]) if text[4:].isdigit() else None
        found = repo.fund_security(db, sid) if sid is not None else None
        return (sid, found["symbol"]) if found else (None, text)
    return repo.active_security_for_symbol(db, text, source=SOURCE), text


# ---------------------------------------------------------------------------
# 2. Prices and distributions
# ---------------------------------------------------------------------------
@dataclass
class PriceRow:
    line: int
    fund: str
    day: date
    nav: Optional[Decimal]
    #: Each distribution column's amount.
    paid: dict[str, Decimal]


@dataclass
class PriceFile:
    rows: list[PriceRow]
    sha256: str
    #: Columns the load does not read, as the file names them.
    ignored: list[str]
    has_distributions: bool


def parse_prices(content: bytes, *, fund: Optional[str] = None) -> PriceFile:
    """A price file: a date, a NAV, and optionally distributions and the fund.

    ``fund`` names the fund of a file with no such column, which is what a fund
    company's download is.
    """
    table = read_table(content)
    day_col = table.one(_DATE_COLUMNS, "date")
    nav_col = table.one(_NAV_COLUMNS, "NAV", required=False)
    fund_col = table.one(_FUND_COLUMNS, "fund", required=False)
    total = table.one(_TOTAL_COLUMNS, "distribution", required=False)
    paid_cols = [c for c in _PART_COLUMNS if c in table.columns]
    if total and paid_cols:
        raise FileRefused(
            [
                f"is {table.columns[total]!r} the total of "
                + ", ".join(repr(table.columns[c]) for c in paid_cols)
                + "? Keep the total or the parts"
            ]
        )
    paid_cols = [total] if total else paid_cols
    unsure = [
        h
        for n, h in table.columns.items()
        if n not in paid_cols and _MONEY_WORDS & set(n.split())
    ]
    if unsure:
        raise FileRefused(
            [
                f"is {h!r} money the fund paid per share? Name it 'income', "
                "'dividend' or 'capital gains' if so, or take it out"
                for h in unsure
            ]
        )
    if nav_col is None and not paid_cols:
        raise FileRefused(["no NAV column: name it 'nav', 'price' or 'close'"])
    if fund_col and fund:
        raise FileRefused(
            ["the file names its funds, and --fund names one too: leave one out"]
        )
    if not fund_col and not fund:
        raise FileRefused(
            ["the file does not say which fund it is: use --fund, or add a column"]
        )
    problems, rows = [], []
    for line, cells in table.rows:
        try:
            symbol = (fund or cells[fund_col]).strip().upper()
            if not symbol:
                raise ValueError("no fund")
            day = _date(cells[day_col])
            nav = None
            if nav_col and not _blank(cells[nav_col]):
                nav = _number(cells[nav_col])
                if nav <= 0:
                    raise ValueError(f"a NAV of {nav}")
            paid = {}
            for c in paid_cols:
                if _blank(cells[c]):
                    continue
                amount = _number(cells[c])
                if amount < 0:
                    raise ValueError(f"a distribution of {amount}")
                if amount:
                    paid[c] = amount
            if nav is None and not paid:
                raise ValueError("no NAV and no distribution")
        except ValueError as exc:
            problems.append(f"line {line}: {exc}")
            continue
        rows.append(PriceRow(line, symbol, day, nav, paid))
    if problems:
        raise FileRefused(problems)
    read = {day_col, nav_col, fund_col, *paid_cols}
    return PriceFile(
        rows,
        table.sha256,
        [h for n, h in table.columns.items() if n not in read],
        bool(paid_cols),
    )


@dataclass
class FundPrices:
    """What a price file did, or would do, for one fund."""

    symbol: str
    security_id: int
    navs: int = 0
    new: int = 0
    unchanged: int = 0
    revised: int = 0
    distributions: int = 0
    new_distributions: int = 0
    revised_distributions: int = 0
    #: Dates in the file that a vendor holds another value for (with ``revise``).
    vendor_kept: list[date] = field(default_factory=list)
    #: Dates an operator deleted or edited: `fafnir override` holds them.
    set_aside: list[date] = field(default_factory=list)
    first_date: Optional[date] = None
    last_date: Optional[date] = None
    #: The fund's last NAV and distribution on file after the load.
    last_nav: Optional[Decimal] = None
    last_nav_date: Optional[date] = None
    last_distribution: Optional[date] = None
    large_moves: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        def plain(v):
            if isinstance(v, date):
                return v.isoformat()
            if isinstance(v, Decimal):
                return str(v)
            if isinstance(v, list):
                return [plain(x) for x in v]
            if isinstance(v, dict):
                return {k: plain(x) for k, x in v.items()}
            return v

        return {k: plain(v) for k, v in self.__dict__.items()}


@dataclass
class PricesResult:
    dry_run: bool
    sha256: str
    ignored: list[str]
    funds: list[FundPrices] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "dry_run": self.dry_run,
            "sha256": self.sha256,
            "ignored_columns": self.ignored,
            "funds": [f.as_dict() for f in self.funds],
        }


def _by_day(
    symbol: str, rows: list[PriceRow], problems: list[str]
) -> tuple[dict[date, Decimal], dict[date, Decimal]]:
    """One NAV and one distribution per day. A day may have several rows (income on
    one, a gain on another), but one NAV, and the same payment only once."""
    navs: dict[date, Decimal] = {}
    paid: dict[date, Decimal] = {}
    seen: set[tuple[date, str, Decimal]] = set()
    for r in rows:
        if r.nav is not None:
            if r.day in navs:
                problems.append(f"line {r.line}: {symbol} has two NAVs for {r.day}")
            navs[r.day] = r.nav
        for column, amount in r.paid.items():
            if (r.day, column, amount) in seen:
                problems.append(
                    f"line {r.line}: {symbol} has the same {column} twice on {r.day}"
                )
            seen.add((r.day, column, amount))
            paid[r.day] = paid.get(r.day, Decimal(0)) + amount
    return navs, paid


def _plan_fund(
    db: Database,
    symbol: str,
    rows: list[PriceRow],
    *,
    revise: bool,
    any_precision: bool,
    today: date,
    problems: list[str],
) -> Optional[tuple[FundPrices, list[dict], dict[date, Decimal]]]:
    """Check one fund's rows against the calendar and what is stored: what to report,
    the bars to write and the distributions to write."""
    sid, called = _listed(db, symbol)
    if sid is None or not repo.is_manual_fund(db, sid):
        problems.append(
            f"{called} is not a fund loaded by hand: `fafnir fund add {called}` first"
        )
        return None
    found = repo.fund_security(db, sid)
    if found["vendor_fed"] and found["feed_frozen_on"] is None:
        problems.append(f"{called}: a vendor feeds its prices again")
        return None
    symbol = found["symbol"]
    result = FundPrices(symbol, sid)
    navs, paid = _by_day(symbol, rows, problems)
    days = sorted({*navs, *paid})

    for d in days:
        if d > today:
            problems.append(f"{symbol} {d}: has not happened yet")
    closed = dp.non_session_dates(db, found["exchange_code"], days)
    for d in sorted(closed):
        problems.append(f"{symbol} {d}: a {d:%A} the market was closed; no NAV")

    off = [d for d, v in navs.items() if off_cent(v)]
    if off and 2 * len(off) >= len(navs) and not any_precision:
        problems.append(
            f"{symbol}: {len(off)} of {len(navs)} NAVs are not whole cents (such as "
            f"{navs[min(off)]} on {min(off)}), so they look adjusted for "
            "distributions; load the NAVs as published, or say --any-precision"
        )

    bars: dict[date, dict] = {}
    for d, value in navs.items():
        if not off_cent(value):
            value = value.quantize(CENT)  # a float carried 18.13 as 18.129999
        bar, reason = dp._validate_bar(
            {"date": d.isoformat(), "close": value}, nav_only=True
        )
        if bar is None:
            problems.append(f"{symbol} {d}: {value} is not a NAV ({reason})")
            continue
        bars[d] = {**bar, "security_id": sid}

    held = repo.stored_bars_on(db, sid, sorted(bars))
    edited = repo.suppressed_price_dates(db, sid)
    deleted = {
        d for _, kind, d in repo.suppressed_action_keys(db, sid) if kind == "dividend"
    }
    write_bars: list[dict] = []
    for d in sorted(bars):
        old, new = held.get(d), bars[d]
        same = old is not None and abs(old["close"] - new["close"]) <= NAV_TOLERANCE
        if same:
            result.unchanged += 1
        elif d in edited:
            result.set_aside.append(d)
        elif old is None:
            result.new += 1
            write_bars.append(new)
        elif not revise:
            problems.append(
                f"{symbol} {d}: the file says {new['close']}, fafnir holds "
                f"{old['close'].normalize():f} from "
                + ("an earlier file" if old["source"] == SOURCE else old["source"])
            )
        elif old["source"] != SOURCE:
            result.vendor_kept.append(d)
        else:
            result.revised += 1
            write_bars.append(new)

    on_file = {
        a["ex_date"]: a
        for a in repo.corporate_actions_for(db, sid)
        if a["action_type"] == "dividend"
    }
    write_paid: dict[date, Decimal] = {}
    for d in sorted(paid):
        old, amount = on_file.get(d), paid[d]
        if (
            old is not None
            and abs(old["dividend_amount"] - amount) <= DISTRIBUTION_TOLERANCE
        ):
            continue
        if d in deleted:
            result.set_aside.append(d)
        elif old is None:
            result.new_distributions += 1
            write_paid[d] = amount
        elif not revise:
            problems.append(
                f"{symbol} {d}: the file says a distribution of {amount}, fafnir holds "
                f"{old['dividend_amount'].normalize():f} from "
                + ("an earlier file" if old["source"] == SOURCE else old["source"])
            )
        elif old["source"] != SOURCE:
            result.vendor_kept.append(d)
        else:
            result.revised_distributions += 1
            write_paid[d] = amount

    result.navs, result.distributions = len(navs), len(paid)
    result.first_date, result.last_date = days[0], days[-1]
    result.set_aside = sorted(set(result.set_aside))
    result.vendor_kept = sorted(set(result.vendor_kept))
    if bars:
        earlier = repo.last_nav_before(db, sid, min(bars))
        prior = earlier["close"] if earlier else None
        for d in sorted(bars):
            close = bars[d]["close"]
            if prior:
                move = (close + paid.get(d, Decimal(0))) / prior - 1
                if abs(move) >= LARGE_MOVE:
                    result.large_moves.append(
                        {"date": d, "from": prior, "to": close, "move": round(move, 4)}
                    )
            prior = close
    return result, write_bars, write_paid


def load_prices(
    db: Database,
    prices: PriceFile,
    *,
    filename: Optional[str] = None,
    revise: bool = False,
    any_precision: bool = False,
    dry_run: bool = False,
    today: Optional[date] = None,
) -> PricesResult:
    """Store a price file's NAVs and distributions, and recompute the funds' factors.

    Raises :class:`FileRefused`, with nothing written, for a file with any problem
    (module docstring). A distribution is dated on its ex-date, as everywhere.
    """
    today = today or eastern_today()
    by_fund: dict[str, list[PriceRow]] = {}
    for r in prices.rows:
        by_fund.setdefault(r.fund, []).append(r)
    problems: list[str] = []
    plans = [
        _plan_fund(
            db,
            symbol,
            rows,
            revise=revise,
            any_precision=any_precision,
            today=today,
            problems=problems,
        )
        for symbol, rows in by_fund.items()
    ]
    ids = Counter(p[0].security_id for p in plans if p)
    problems += [f"security {i} is in the file twice" for i, n in ids.items() if n > 1]
    if problems:
        raise FileRefused(problems)
    result = PricesResult(dry_run, prices.sha256, prices.ignored)
    result.funds = [p[0] for p in plans]

    def work(run_id: Optional[int]) -> None:
        for fund, bars, paid in plans:
            repo.upsert_daily_prices(db, bars, ingestion_run_id=run_id, source=SOURCE)
            currency = repo.fund_security(db, fund.security_id)["currency"]
            for day, amount in paid.items():
                repo.upsert_corporate_action(
                    db,
                    security_id=fund.security_id,
                    action_type="dividend",
                    ex_date=day,
                    dividend_amount=amount,
                    currency=currency,
                    ingestion_run_id=run_id,
                    source=SOURCE,
                )
            if bars or paid:
                adjustments.compute_for_security(db, fund.security_id)
            repo.mark_manual_feed(db, fund.security_id)
            now = repo.last_nav_before(db, fund.security_id, date.max)
            if now:
                fund.last_nav_date, fund.last_nav = now["trade_date"], now["close"]
            fund.last_distribution = max(
                (
                    a["ex_date"]
                    for a in repo.corporate_actions_for(db, fund.security_id)
                    if a["action_type"] == "dividend"
                ),
                default=None,
            )

    if dry_run:
        try:
            with db.transaction():
                work(None)
                raise _DryRun
        except _DryRun:
            return result
    first = min(f.first_date for f in result.funds)
    last = max(f.last_date for f in result.funds)
    params = {"file": filename, "sha256": prices.sha256, "revise": revise}
    with RunLog(
        db, SOURCE, PRICE_ENDPOINT, params=params, window_from=first, window_to=last
    ) as run:
        with db.transaction():
            work(run.run_id)
        run.symbols_requested = len(result.funds)
        run.rows_inserted = sum(
            f.new + f.revised + f.new_distributions + f.revised_distributions
            for f in result.funds
        )
        run.params["funds"] = [f.as_dict() for f in result.funds]
    return result


# ---------------------------------------------------------------------------
# 3. Splits by asset class, geography and sector
# ---------------------------------------------------------------------------
@dataclass
class Mix:
    """One split in a file, with ``weights`` as ``{label: (label given, share)}``."""

    fund: str
    dimension: str
    as_of_date: date
    weights: dict[str, tuple[str, Decimal]] = field(default_factory=dict)
    sources: set[str] = field(default_factory=set)
    published: set[date] = field(default_factory=set)
    #: Labels that are not one of fafnir's, where it has a list.
    unknown: list[str] = field(default_factory=list)

    @property
    def total(self) -> Decimal:
        return sum((w for _, w in self.weights.values()), Decimal(0))


@dataclass
class MixFile:
    mixes: list[Mix]
    sha256: str
    ignored: list[str]


def normal_label(dimension: str, label: str) -> tuple[str, bool]:
    """fafnir's label for one in a file, and whether it is one fafnir knows. Asset
    classes and regions have no list: any label is as good as another there."""
    text = " ".join(label.split())
    if dimension == "sector":
        known = _SECTOR_ALIASES.get(_words(text))
        return known or text, known is not None
    if dimension == "country":
        if re.fullmatch("[A-Z]{2}", text):
            return text, True
        known = _COUNTRY_CODES.get(_words(text))
        return known or text, known is not None
    return text, True


def parse_mix(
    content: bytes, *, fund: Optional[str] = None, as_of: Optional[date] = None
) -> MixFile:
    """A split file: one row per fund, date, dimension and label.

    The header says the unit: ``percent`` (35 is 35%) or ``weight`` (0.35 is 35%). It
    is never guessed from the numbers.
    """
    table = read_table(content)
    cols = {
        what: table.one(names, what.replace("_", " "), required=False)
        for what, names in _MIX_COLUMNS.items()
    }
    fund_col = table.one(_FUND_COLUMNS, "fund", required=False)
    percent = table.one(_PERCENT_COLUMNS, "percentage", required=False)
    weight = table.one(_WEIGHT_COLUMNS, "weight", required=False)
    problems = [
        f"no {what} column" for what in ("dimension", "label") if cols[what] is None
    ]
    if (percent is None) == (weight is None):
        problems.append(
            "name one column 'percent' (35 for 35%) or 'weight' (0.35 for 35%)"
        )
    for given, column, option, what in (
        (fund, fund_col, "--fund", "which fund it is for"),
        (as_of, cols["as_of"], "--as-of", "what date it is of"),
    ):
        if given and column:
            problems.append(f"the file has that column, and {option} is given too")
        if not given and not column:
            problems.append(f"the file does not say {what}: use {option} or a column")
    if problems:
        raise FileRefused(problems)

    mixes: dict[tuple, Mix] = {}
    for line, cells in table.rows:
        try:
            symbol = (fund or cells[fund_col]).strip().upper()
            if not symbol:
                raise ValueError("no fund")
            day = as_of or _date(cells[cols["as_of"]])
            dimension = _DIMENSION_NAMES.get(_words(cells[cols["dimension"]]))
            if dimension is None:
                raise ValueError(
                    f"not a dimension: {cells[cols['dimension']]!r} (one of "
                    + ", ".join(DIMENSIONS)
                    + ")"
                )
            given = " ".join(cells[cols["label"]].split())
            if not given:
                raise ValueError("no label")
            text = cells[percent or weight]
            if weight and "%" in text:
                raise ValueError(f"{text!r} in a 'weight' column: name it 'percent'")
            value = _number(text)
            share = value / 100 if percent else value
            if abs(share) > 10:
                raise ValueError(f"{text} is not a share of a fund")
            key = (symbol, dimension, day)
            mix = mixes.setdefault(key, Mix(*key))
            label, known = normal_label(dimension, given)
            if label in mix.weights:
                also = mix.weights[label][0]
                raise ValueError(
                    f"{symbol} has {given!r} twice for {day}"
                    + (f" ({also!r} is the same {dimension})" if also != given else "")
                )
            mix.weights[label] = (given, share)
            if not known:
                mix.unknown.append(given)
            if cols["source"] and cells[cols["source"]]:
                mix.sources.add(" ".join(cells[cols["source"]].split()))
            if cols["published"] and cells[cols["published"]]:
                mix.published.add(_date(cells[cols["published"]]))
        except ValueError as exc:
            problems.append(f"line {line}: {exc}")
    if problems:
        raise FileRefused(problems)
    read = {fund_col, percent, weight, *cols.values()}
    return MixFile(
        list(mixes.values()),
        table.sha256,
        [h for n, h in table.columns.items() if n not in read],
    )


@dataclass
class MixLoaded:
    symbol: str
    security_id: int
    dimension: str
    as_of_date: date
    labels: int
    total: Decimal
    #: ``new``, ``corrected`` (another split was stored for the date) or ``unchanged``.
    status: str
    unknown: list[str]

    def as_dict(self) -> dict:
        return {
            **self.__dict__,
            "as_of_date": self.as_of_date.isoformat(),
            "total": str(self.total),
        }


@dataclass
class MixResult:
    dry_run: bool
    sha256: str
    ignored: list[str]
    mixes: list[MixLoaded] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "dry_run": self.dry_run,
            "sha256": self.sha256,
            "ignored_columns": self.ignored,
            "mixes": [m.as_dict() for m in self.mixes],
        }


def load_mix(
    db: Database,
    file: MixFile,
    *,
    loaded_by: str,
    filename: Optional[str] = None,
    source: Optional[str] = None,
    published: Optional[date] = None,
    dry_run: bool = False,
    today: Optional[date] = None,
) -> MixResult:
    """Store a file's splits. Raises :class:`FileRefused`, with nothing written, for
    one with any problem.

    A split already stored as it is in the file is passed over. One that differs is
    stored beside it and is current from then on. ``source`` and ``published`` stand
    in where the file gives none.
    """
    today = today or eastern_today()
    problems: list[str] = []
    plans: list[tuple[MixLoaded, Mix, dict]] = []
    seen: dict[tuple, str] = {}
    for m in file.mixes:
        sid, called = _listed(db, m.fund)
        where = f"{called} {m.dimension} {m.as_of_date}"
        if sid is None:
            problems.append(f"fafnir has no {called}: `fafnir fund add {called}` first")
            continue
        found = repo.fund_security(db, sid)
        if not (found["is_etf"] or found["is_fund"] or found["asset_type"] == "fund"):
            problems.append(f"{called} is {found['name']}, which is not a fund")
            continue
        key = (sid, m.dimension, m.as_of_date)
        if key in seen:
            problems.append(f"{where}: also in the file as {seen[key]}")
        seen[key] = m.fund
        if m.as_of_date > today:
            problems.append(f"{where}: has not happened yet")
        if m.total > MIX_MAX:
            problems.append(f"{where}: adds up to {m.total:.2%}, over 100%")
        if len(m.sources) > 1 or len(m.published) > 1:
            problems.append(f"{where}: its rows give more than one source or date")
            continue
        origin = next(iter(m.sources), None) or (source or "").strip()
        if not origin:
            problems.append(f"{where}: no source: use --source or a column")
        on = next(iter(m.published), None) or published
        if on is not None and not m.as_of_date <= on <= today:
            problems.append(f"{where}: published {on}, before its date or after today")
        old = repo.current_fund_mix(db, sid, m.dimension, m.as_of_date)
        if old is None:
            status = "new"
        elif (
            {k: w for k, (_, w) in old["weights"].items()}
            == {k: w for k, (_, w) in m.weights.items()}
            and old["source"] == origin
            and old["published_on"] == on
        ):
            status = "unchanged"
        else:
            status = "corrected"
        loaded = MixLoaded(
            found["symbol"],
            sid,
            m.dimension,
            m.as_of_date,
            len(m.weights),
            m.total,
            status,
            m.unknown,
        )
        plans.append((loaded, m, {"source": origin, "published_on": on}))
    # The same unknown fund, once per split it has.
    problems = list(dict.fromkeys(problems))
    if problems:
        raise FileRefused(problems)
    result = MixResult(dry_run, file.sha256, file.ignored, [p[0] for p in plans])
    if dry_run:
        return result
    days = [p[1].as_of_date for p in plans]
    params = {"file": filename, "sha256": file.sha256}
    with RunLog(
        db,
        SOURCE,
        MIX_ENDPOINT,
        params=params,
        window_from=min(days),
        window_to=max(days),
    ) as run:
        with db.transaction():
            for loaded, m, about in plans:
                if loaded.status == "unchanged":
                    continue
                repo.add_fund_mix(
                    db,
                    loaded.security_id,
                    dimension=m.dimension,
                    as_of_date=m.as_of_date,
                    source_sha256=file.sha256,
                    loaded_by=loaded_by,
                    weights=m.weights,
                    ingestion_run_id=run.run_id,
                    **about,
                )
                run.rows_inserted += len(m.weights)
        run.symbols_requested = len({p[0].security_id for p in plans})
        run.params["mixes"] = [p[0].as_dict() for p in plans]
    return result
