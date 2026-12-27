"""
`fafnir ingest fundamentals`: Sharadar SF1's statements into ``core.income_statement``,
``core.balance_sheet`` and ``core.cash_flow_statement`` (#90; plan
``doc/plans/fundamentals-sf1.md`` §4.5-4.7 and §6; ADR 0018, ADR 0019).

Two modes, both reading the ledger (no API, no landing table):

- ``--backfill``: the ledger's current SF1 full file, one ticker's rows at a time
  (:func:`sharadar_ledger.select_by_ticker`). A key is read by the ticker the file
  files it under, not tonight's (:func:`sharadar_prices.tickers_as_of_file`, #238):
  SF1 rows carry no permaticker, and a key renamed since the file was fetched holds
  its rows there under its old ticker, while its new one may be another issuer's.
- **the nightly** (the default): the SF1 delta files recorded since the last nightly.
  Where two files hold a row, the one stamped later wins, and on the same stamp the
  later file's. The run's ``params.through`` names the last file applied, so a night
  that failed is read again the next, and the file prune reads it (#106, which also
  fetches the deltas). It applies them on top of a backfill: until one has succeeded
  and the statements hold rows, it waits, reads nothing and records no run
  (:func:`backfilled`), so the deltas stay pending for the night after it.

**Rows.** First-reported rows (ARQ, ARY) and restated rows (MRQ, MRY). SF1's trailing
rows (ART, MRT) are not read: TTM is the mart's, from quarters. A row's ticker is
SF1's ticker for a permaticker (``core.vendor_security``, ``fundamentals``), and the
permaticker resolves to the security whose Sharadar link covers the row's
``reportperiod``, else to its open link (§6.2). Never by bare ticker. A row of a key
fafnir does not link is outside the universe, and only counted.

**Versions** (ADR 0018). Per statement table and period, first-reported rows first:

1. A first-reported row is version 1, known from its filing (``filed``). Where
   version 1 is held and the row changed, the vendor corrected its record: the row is
   superseded on the load timeline and the corrected one inserted with the same
   version and knowledge interval (``fundamentals_vendor_correction``).
2. A restated row that differs from the version in force, compared in that version's
   share terms and without ``shares_outstanding``, is a new version known from the
   load day (``observed``). The previous version's ``known_to`` becomes that day
   (``fundamentals_restatement``). A restatement of a version known from the load
   day itself is known from the next day: an interval is never empty.
3. A restated row with nothing held for its period is version 1, known from the
   issuer's first filing for a period ending on or after it (``estimated``), or with
   none from the load day (``observed``).

**Re-dated periods.** SF1 sometimes corrects a period's ``reportperiod``: a
52/53-week year end moved by a few days (GAP's FY2012 from 2013-01-29 to 2013-02-02),
the filing unchanged. A period is keyed by its ``reportperiod``, so the corrected row
would be a second period beside the first, both in force. Before planning, an
incoming period is matched to a held one of the same key, period type and fiscal
label (``2012-FY``), at most :data:`REDATE_DAYS` apart, with the same first filing (or
neither filed), that this batch of rows does not also carry and that was last loaded
no later than the file was fetched (an older file never undoes a newer load). With
nothing held under the new date, the held period's versions are re-dated: copied to
it, intervals and values unchanged, and the originals superseded. With the new date
already held, a load before this rule kept both, and the old one is superseded
(retired). When the same file also corrects or restates the moved period, the copy it
corrects is discarded rather than superseded (it was written in this transaction and
seen by no one), and the corrected version takes its place. Both are vendor
corrections (``fundamentals_vendor_correction``, moving ``fiscal_date``). SF1 also
holds distinct periods under one label (a fiscal-year change, a transition year):
their filings differ, or they lie further apart, or one file holds both, and none of
them matches. :func:`retire_redated` retires the pairs
the loader kept before this rule, from the database alone.

**Share terms** (§4.7). A version is stored in the terms of its ``known_from``. SF1's
share counts are in today's terms, so they are divided by the product of Sharadar's
splits (ACTIONS, as exact ratios) with an ex-date after that day, and rounded to the
share. After a later split SF1 restates its history in the new terms, the recovered
counts come out as stored, and nothing is written. A count that moved by no more
than a recovery's rounding (1,000 shares, or a millionth of it) is unchanged, as the
price nightly leaves a bar recovered again after a split. ``shares_outstanding`` (the
cover count) comes from first-reported rows only: a restated version carries its
predecessor's, in its own terms (to the column's precision, a fraction of a share
where a deep reverse split lies between; None, never 0, where even that rounds
away), and an estimated one has none.

SF1's counts are whole shares, so where reverse splits outweigh forward ones since the
period, one of SF1's shares stands for many of the period's (:func:`resolution`, the
inverse of the divisor), and a recovered count is a multiple of it: APVO's 2016
count was SF1's 2 x 8,205,120. After one more reverse split SF1's count rounds to 0
(#491). So, where the resolution exceeds 1 (:func:`settle`, before any comparison,
hash or write):

- a count that moved by no more than the resolution is the vendor's rounding: the
  held count stands;
- SF1's 0 is never written: over a held count it is kept (a 0 or None held stays as
  it is); on a first load (a period with nothing held) it is stored as None, not
  recoverable;
- a count where a 0 or None was held is written, as is any move beyond the
  resolution.

A count kept stays the held version's when a correction or restatement is written
for another column (carried into a restated version's terms), and the run counts
it (``<statement>:shares_kept``; ``shares_unrecoverable`` for a first load's
None). ``--zero-shares`` (:func:`restore_zero_shares`) repairs the zeros loads before
the rule stored.

**A share correction held** (#515). A vendor correction of version 1 that moves a held
share count (neither 0 nor None) by :data:`SHARE_CORRECTION_HOLD` or more either way,
in the same terms, keeps the held count and writes the row's other values; it is
flagged for a person, once per open condition (``fundamentals_share_correction_held``,
warn, keyed by table, period, version and column). A count a person restored
(:func:`restore_replaced_shares`) therefore survives the vendor re-sending its error,
and a vendor's real fix is applied with ``--allow-share-corrections`` on a run for
those securities. Restatements are not held: they are new versions, and a restated
version carries its predecessor's cover count.

**The content hash** is SHA-256 over one table's typed values, quantized to their
columns, share counts to 1,000 shares, with ``None`` told from ``0``, and the filing
date. Equal hash, or equal values: nothing is written, not even ``loaded_at``.

**Validation** (§6.3). A row with a malformed period label, a value its column cannot
hold, a filing before its period ended, or a twin in the same file is quarantined
(``ops.data_quality_flag``, once per row), and the rest loads. A first-reported period
SF1 lists once per filing (a 10-K and its 10-K/A) is not a twin: its earliest filing
loads, and the later ones are counted (``later_filing``). SF1's metrics,
per-share values and ``*usd`` conversions go to the income row's ``extra``
(``vendor_metric``), and a column SF1 adds later to ``unmapped``: mart reads neither.

A vendor key is the unit of work: its periods and versions are written and committed
before the next. The watermark is ``(sharadar, SF1:<dimension>, security_id)``, the
latest ``reportperiod`` applied. Restatements and corrections are flagged once per
security and run (``warn`` from the nightly; ``info`` from a backfill, which observes
the whole of SF1's restated history in a day).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from pathlib import Path
from typing import Iterable, Iterator, Optional, Sequence

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.ingest import fundamentals_map as fm
from fafnir.ingest import sf1_probe
from fafnir.ingest import sharadar_actions as sa
from fafnir.ingest import sharadar_ledger as ledger
from fafnir.ingest import sharadar_map
from fafnir.ingest.runlog import RunLog
from fafnir.ingest.sharadar_master import SECURITY_TABLES
from fafnir.ingest.sharadar_prices import report_progress, tickers_as_of_file
from fafnir.logging_config import get_logger
from fafnir.sources import sharadar_files as sf

logger = get_logger("ingest.fundamentals")

VENDOR = "sharadar"
#: The ledger's and the master's name for SF1.
VENDOR_TABLE = "fundamentals"
ENDPOINT = "fundamentals"
#: The nightly's run: its ``params.through`` is the last SF1 delta applied.
NIGHTLY_ENDPOINT = "fundamentals:nightly"

FIRST_REPORTED = {"ARQ": "quarter", "ARY": "annual"}
RESTATED = {"MRQ": "quarter", "MRY": "annual"}
DIMENSIONS = {**FIRST_REPORTED, **RESTATED}
PERIODS = {
    "annual": ("annual",),
    "quarter": ("quarter",),
    "both": ("annual", "quarter"),
}
LABEL = re.compile(r"(\d{4})-(FY|Q[1-4])")

FILED, OBSERVED, ESTIMATED = "filed", "observed", "estimated"

# Quarantine checks (§6.3) and the flags the loader writes.
MISSING_LABEL = "fundamentals_missing_period_label"
FILED_EARLY = "fundamentals_filing_before_period"
OUT_OF_RANGE = "fundamentals_value_out_of_range"
DUPLICATE = "fundamentals_duplicate_period"
UNLINKED = "fundamentals_unlinked"
RESTATEMENT = "fundamentals_restatement"
CORRECTION = "fundamentals_vendor_correction"
ESTIMATED_FLAG = "fundamentals_estimated_knowledge_date"
SHARES_HELD = "fundamentals_share_correction_held"

#: SF1's columns that place a row rather than describe the company.
ROW_KEYS = (
    "ticker",
    "dimension",
    "calendardate",
    "date",
    "reportperiod",
    "fiscalperiod",
    "lastupdated",
)
TYPED = frozenset(i.vendor_field for items in fm.STATEMENTS.values() for i in items)
#: What goes to ``extra`` under ``vendor_metric`` (ADR 0019): every column the vendor
#: documents that is neither a row key nor typed.
VENDOR_METRIC_FIELDS = frozenset(sf1_probe.KNOWN) - set(ROW_KEYS) - TYPED

MONEY_QUANTUM = Decimal("0.01")
SHARE_QUANTUM = Decimal("0.0001")
#: Below these a value fits ``NUMERIC(24,2)`` and ``NUMERIC(24,4)``.
MONEY_LIMIT = Decimal(10) ** 22
SHARE_LIMIT = Decimal(10) ** 20
#: The content hash's share-count precision (decision 3).
HASH_SHARES = Decimal(1000)
#: A share count is unchanged within this many shares, or this share of itself (a
#: count recovered across a deep reverse split carries the vendor's rounding times
#: the ratio).
SHARE_TOLERANCE = Decimal(1000)
SHARE_RELATIVE = Decimal("0.000001")
#: The cover count: first-reported rows only, and never compared for a restatement.
COVER_COUNT = "shares_outstanding"
#: The furthest a period's end moves when SF1 re-dates it. On production
#: (2026-11-27) every re-dated pair lay within 6 days, and no two periods one file
#: holds under one label and filing lay within 14.
REDATE_DAYS = 14
#: A vendor correction that moves a held share count by this factor or more, either
#: way, is held for a person (#515): the count stays, and the row's other values are
#: corrected. SF1's nightly of 2026-12-04 replaced Time Warner's FY2003 cover count,
#: 4,381,685,547, with 80,000,000,001; 361 current rows of 43 securities then held
#: a correction beyond 5x, some of them fixes.
SHARE_CORRECTION_HOLD = 5
#: Entries a restatement or correction flag lists, the largest moves first.
FLAG_ENTRIES = 10
FLAG_FIELDS = 5


class FundamentalsError(RuntimeError):
    """The loader cannot run: a file or the master is missing, or a backfill read
    nothing."""


class Quarantined(ValueError):
    """A row the loader sets aside, under one of §6.3's checks."""

    def __init__(self, check: str, reason: str):
        super().__init__(reason)
        self.check = check
        self.reason = reason


# ---------------------------------------------------------------------------
# A row, typed
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Sf1Row:
    """One SF1 row the loader reads: its period, and its typed values per statement
    in SF1's terms (today's)."""

    ticker: str
    dimension: str
    period_type: str
    fiscal_date: date
    calendar_date: date
    fiscal_year: int
    fiscal_period: str
    filing_date: Optional[date]  # first-reported rows: SF1's `date`
    lastupdated: Optional[date]
    values: dict  # statement -> column -> Decimal | None
    vendor_metric: dict
    unmapped: dict

    @property
    def first_reported(self) -> bool:
        return self.dimension in FIRST_REPORTED

    @property
    def period(self) -> tuple[str, date]:
        return self.period_type, self.fiscal_date


def parse(row: dict) -> Sf1Row:
    """An SF1 row of ARQ, ARY, MRQ or MRY, checked and typed. Raises
    :class:`Quarantined` with the check it fails."""
    dim = row.get("dimension")
    period_type = DIMENSIONS[dim]
    first = dim in FIRST_REPORTED
    fiscal_date, calendar_date = row.get("reportperiod"), row.get("calendardate")
    if fiscal_date is None or calendar_date is None:
        raise Quarantined(MISSING_LABEL, "no reportperiod or calendardate")
    label = LABEL.fullmatch(row.get("fiscalperiod") or "")
    if label is None:
        raise Quarantined(
            MISSING_LABEL,
            f"fiscalperiod {row.get('fiscalperiod')!r} is not YYYY-FY or YYYY-Qn",
        )
    if (label.group(2) == "FY") != (period_type == "annual"):
        raise Quarantined(
            MISSING_LABEL, f"fiscalperiod {label.group(0)} on a {dim} row"
        )
    filing = row.get("date") if first else None
    if first and filing is None:
        raise Quarantined(MISSING_LABEL, "a first-reported row with no filing date")
    if first and filing < fiscal_date:
        raise Quarantined(
            FILED_EARLY, f"filed {filing}, before the period ended on {fiscal_date}"
        )
    values: dict[str, dict] = {}
    for statement, items in fm.STATEMENTS.items():
        values[statement] = {}
        for item in items:
            v = row.get(item.vendor_field)
            if v is not None:
                limit = SHARE_LIMIT if item.item_class == "share_count" else MONEY_LIMIT
                if not isinstance(v, Decimal) or not v.is_finite() or abs(v) >= limit:
                    raise Quarantined(
                        OUT_OF_RANGE,
                        f"{item.vendor_field} = {v} does not fit {item.sql_type}",
                    )
            values[statement][item.column] = v
    return Sf1Row(
        ticker=row["ticker"],
        dimension=dim,
        period_type=period_type,
        fiscal_date=fiscal_date,
        calendar_date=calendar_date,
        fiscal_year=int(label.group(1)),
        fiscal_period=label.group(2),
        filing_date=filing,
        lastupdated=row.get("lastupdated"),
        values=values,
        vendor_metric={
            k: v for k, v in row.items() if k in VENDOR_METRIC_FIELDS and v is not None
        },
        unmapped={
            k: v for k, v in row.items() if k not in sf1_probe.KNOWN and v is not None
        },
    )


# ---------------------------------------------------------------------------
# Share terms, the hash, the comparison
# ---------------------------------------------------------------------------


def split_product(splits: Sequence[tuple[date, Fraction]], day: date) -> Fraction:
    """The exact product of the splits with an ex-date after ``day``: what SF1's share
    counts for ``day`` were multiplied by. A split's own ex-date already trades in the
    new terms, so a filing on it is too."""
    product = Fraction(1)
    for ex_date, ratio in splits:
        if ex_date > day:
            product *= ratio
    return product


def _round_half_up(x: Fraction) -> int:
    return (
        math.floor(x + Fraction(1, 2)) if x >= 0 else -math.floor(-x + Fraction(1, 2))
    )


def _shares(value: Decimal, divisor: Fraction) -> Decimal:
    """A share count divided by ``divisor``, to the nearest share; as given when
    nothing divides it."""
    if divisor == 1:
        return value.quantize(SHARE_QUANTUM, rounding=ROUND_HALF_UP)
    return Decimal(_round_half_up(Fraction(value) / divisor)).quantize(SHARE_QUANTUM)


def in_terms(statement: str, values: dict, divisor: Fraction) -> dict:
    """One statement's SF1 values in the share terms ``divisor`` takes them to,
    quantized to their columns."""
    out = {}
    for item in fm.STATEMENTS[statement]:
        v = values.get(item.column)
        if v is None:
            out[item.column] = None
        elif item.item_class == "share_count":
            out[item.column] = _shares(v, divisor)
        else:
            out[item.column] = v.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    return out


def _text(v: Decimal) -> str:
    return format(v.copy_abs() if v == 0 else v, "f")


def content_hash(statement: str, values: dict, filing_date: Optional[date]) -> str:
    """SHA-256 over a version's typed values and filing date (§4.6)."""
    parts = []
    for item in fm.STATEMENTS[statement]:
        v = values.get(item.column)
        if v is not None and item.item_class == "share_count":
            v = (v / HASH_SHARES).quantize(Decimal(1), rounding=ROUND_HALF_UP)
            v *= HASH_SHARES
        parts.append(f"{item.column}={'None' if v is None else _text(v)}")
    parts.append(f"filing_date={filing_date.isoformat() if filing_date else 'None'}")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def moved(statement: str, held: dict, new: dict, *, skip: Iterable[str] = ()) -> dict:
    """``{column: (held, new)}`` for the columns whose values differ: money at the
    cent, share counts beyond a recovery's rounding (1,000 shares or a millionth;
    the callers first :func:`settle` a count within a coarse recovery's
    resolution), ``None`` told from ``0``."""
    skip = set(skip)
    out = {}
    for item in fm.STATEMENTS[statement]:
        c = item.column
        if c in skip:
            continue
        a, b = held.get(c), new.get(c)
        if a is None or b is None:
            if (a is None) != (b is None):
                out[c] = (a, b)
        elif item.item_class == "share_count":
            if _beyond_rounding(a, b):
                out[c] = (a, b)
        elif a != b:
            out[c] = (a, b)
    return out


def resolution(divisor: Fraction) -> Fraction:
    """How many of the period's shares one of SF1's (today's) shares stands for, where
    ``divisor`` takes SF1's counts to the period's terms: above 1 only where reverse
    splits outweigh forward ones since. SF1's counts are whole shares, so a recovered
    count is a multiple of it and carries up to half of it in the vendor's rounding:
    APVO's 16,410,240 shares of 2016 was SF1's 2 x 8,205,120 (#491)."""
    return 1 / divisor


def _beyond_rounding(a: Decimal, b: Decimal) -> bool:
    return abs(a - b) > max(SHARE_TOLERANCE, SHARE_RELATIVE * max(abs(a), abs(b)))


def _kept(held: Optional[Decimal], new: Optional[Decimal], res: Fraction) -> bool:
    """Whether a recovered share count ``new`` leaves the count held, ``held`` (None for
    a first load or none held), standing where the 1,000-share rule would write it
    (#491). Only where one of SF1's shares stands for more than one of the period's
    (``res`` > 1): a 0 is never written, since it says only that the count rounded
    away in today's terms (over a count it is kept; on a first load, None: not
    recoverable); and a move within ``res`` is the vendor's rounding."""
    if res <= 1 or new is None or new == held:
        return False
    if new == 0:
        return True
    if held is None or held == 0:
        return False  # a count where none was, or where a 0 was: written
    return _beyond_rounding(held, new) and abs(held - new) <= res


def settle(
    statement: str, values: dict, held: Optional[dict], res: Fraction
) -> tuple[dict, set]:
    """``values`` (recovered, in some version's terms) with each share count
    :func:`_kept` keeps put back to the held count (``held``: the held version's
    values in the same terms, or None for a first load), and the columns put back."""
    out, kept = dict(values), set()
    for item in fm.STATEMENTS[statement]:
        if item.item_class != "share_count" or item.column not in values:
            continue
        c = item.column
        a = None if held is None else held.get(c)
        if _kept(a, values[c], res):
            out[c] = a
            kept.add(c)
    return out, kept


def _carried(value: Optional[Decimal], ratio: Fraction) -> Optional[Decimal]:
    """A stored share count taken into other terms: x ``ratio``, the splits between, to
    the column's precision. A count with a deep reverse split between can be a fraction
    of a share in later terms (APVO's 2016 count is 0.2222 of today's shares), so it
    is not rounded to the share; one too small for the column is None, never 0."""
    if value is None or ratio == 1:
        return value
    out = Decimal(_round_half_up(Fraction(value) * ratio / Fraction(SHARE_QUANTUM)))
    out = (out * SHARE_QUANTUM).quantize(SHARE_QUANTUM)
    return None if out == 0 and value != 0 else out


def _carry_values(statement: str, values: dict, ratio: Fraction) -> dict:
    """A version's values with its share counts taken into other terms."""
    if ratio == 1:
        return values
    out = dict(values)
    for item in fm.STATEMENTS[statement]:
        if item.item_class == "share_count":
            out[item.column] = _carried(values.get(item.column), ratio)
    return out


# ---------------------------------------------------------------------------
# Planning: what one security's rows do to the versions it holds
# ---------------------------------------------------------------------------


@dataclass
class Version:
    """The current row of one version of a period, held or planned."""

    statement: str
    period_type: str
    fiscal_date: date
    version_no: int
    known_from: date
    known_to: Optional[date]
    knowledge_source: str
    filing_date: Optional[date]
    values: dict
    content_hash: str
    vendor_key: str
    calendar_date: Optional[date] = None
    fiscal_year: Optional[int] = None
    fiscal_period: Optional[str] = None
    reported_currency: Optional[str] = None
    extra: dict = field(default_factory=dict)
    #: When the row was written: held rows only.
    loaded_at: Optional[datetime] = None
    #: Planned by this run, not yet written: closing it sets its ``known_to``
    #: before the insert, rather than updating a row.
    planned: bool = False

    @property
    def period(self) -> tuple[str, date]:
        return self.period_type, self.fiscal_date

    @classmethod
    def from_row(cls, statement: str, row: dict) -> "Version":
        return cls(
            statement=statement,
            period_type=row["period_type"],
            fiscal_date=row["fiscal_date"],
            version_no=row["version_no"],
            known_from=row["known_from"],
            known_to=row["known_to"],
            knowledge_source=row["knowledge_source"],
            filing_date=row["filing_date"],
            values={i.column: row[i.column] for i in fm.STATEMENTS[statement]},
            content_hash=row["content_hash"],
            vendor_key=row["vendor_key"],
            calendar_date=row.get("calendar_date"),
            fiscal_year=row.get("fiscal_year"),
            fiscal_period=row.get("fiscal_period"),
            loaded_at=row.get("loaded_at"),
        )


@dataclass(frozen=True)
class Op:
    """One write: ``supersede`` a version's current row, ``close`` the version in
    force (set its ``known_to``), ``insert`` a row, ``redate`` a whole period (its
    current rows copied to ``to_date``, the originals superseded) or ``retire`` one
    (every current row superseded)."""

    kind: str
    version: Version
    known_to: Optional[date] = None
    to_date: Optional[date] = None
    calendar_date: Optional[date] = None


@dataclass
class Event:
    kind: str  # inserted, unchanged, corrected, restated, refused, other_key,
    # redated, retired
    statement: str
    period: tuple[str, date]
    version: Optional[Version] = None
    moved: dict = field(default_factory=dict)


class Book:
    """The current rows of one security's statements, as planning moves them."""

    def __init__(self, held: Iterable[Version] = ()):
        self._rows: dict[tuple, dict[int, Version]] = defaultdict(dict)
        for v in held:
            self.put(v)

    def put(self, v: Version) -> None:
        self._rows[(v.statement, v.period)][v.version_no] = v

    def versions(self, statement: str, period: tuple) -> dict[int, Version]:
        return self._rows.get((statement, period), {})

    def in_force(self, statement: str, period: tuple) -> Optional[Version]:
        open_ = [
            v for v in self.versions(statement, period).values() if v.known_to is None
        ]
        return max(open_, key=lambda v: v.version_no) if open_ else None

    def periods(self, statement: str) -> list[tuple]:
        return [
            p for (s, p), versions in self._rows.items() if s == statement and versions
        ]

    def drop(self, statement: str, period: tuple) -> dict[int, Version]:
        return self._rows.pop((statement, period), {})

    def filings(self) -> list[tuple[date, date]]:
        """``(fiscal_date, filing_date)`` of every filed version held."""
        return [
            (v.fiscal_date, v.filing_date)
            for versions in self._rows.values()
            for v in versions.values()
            if v.knowledge_source == FILED and v.filing_date is not None
        ]


def _extra(statement: str, row: Sf1Row) -> dict:
    if statement != "income":
        return {}
    out = {"vendor_metric": row.vendor_metric} if row.vendor_metric else {}
    if row.unmapped:
        out["unmapped"] = row.unmapped
    return out


def _version(
    statement: str,
    row: Sf1Row,
    *,
    version_no: int,
    known_from: date,
    source: str,
    values: dict,
    vendor_key: str,
    currency: Optional[str],
) -> Version:
    filing = row.filing_date if source == FILED else None
    return Version(
        statement=statement,
        period_type=row.period_type,
        fiscal_date=row.fiscal_date,
        version_no=version_no,
        known_from=known_from,
        known_to=None,
        knowledge_source=source,
        filing_date=filing,
        values=values,
        content_hash=content_hash(statement, values, filing),
        vendor_key=vendor_key,
        calendar_date=row.calendar_date,
        fiscal_year=row.fiscal_year,
        fiscal_period=row.fiscal_period,
        reported_currency=currency,
        extra=_extra(statement, row),
        planned=True,
    )


def plan(
    rows: Sequence[Sf1Row],
    book: Book,
    *,
    vendor_key: str,
    currency: Optional[str],
    splits: Sequence[tuple[date, Fraction]],
    as_of: date,
    file_time: Optional[datetime] = None,
    share_guard: bool = True,
) -> tuple[list[Op], list[Event]]:
    """What one security's rows write, in order, and why: re-dated periods first,
    then first-reported rows (corrections), then restated rows (restatements), per
    statement (§4.6). ``book`` is updated as it goes, so a restated row meets the
    version its first-reported twin just wrote. ``file_time`` is when the rows' file
    was fetched: a held period loaded after it is never re-dated or retired."""
    ops: list[Op] = []
    events: list[Event] = []
    stale: set[tuple] = set()
    for statement in fm.STATEMENTS:
        stale |= _redate(statement, rows, book, ops, events, vendor_key, file_time)
    if stale:
        # A file older than the load that re-dated these periods: its rows are the
        # date SF1 has since moved, and are not read (an older file never undoes a
        # newer load).
        events += [Event("stale_date", "statements", p) for p in sorted(stale)]
        rows = [r for r in rows if r.period not in stale]
    filings = sorted(
        {(r.fiscal_date, r.filing_date) for r in rows if r.first_reported}
        | set(book.filings())
    )

    def next_filing(fiscal_date: date) -> Optional[date]:
        later = [f for d, f in filings if d >= fiscal_date]
        return min(later) if later else None

    for row in sorted(rows, key=lambda r: (not r.first_reported, r.period)):
        for statement in fm.STATEMENTS:
            if row.first_reported:
                _first_reported(
                    statement,
                    row,
                    book,
                    ops,
                    events,
                    vendor_key,
                    currency,
                    splits,
                    share_guard=share_guard,
                )
            else:
                _restated(
                    statement,
                    row,
                    book,
                    ops,
                    events,
                    vendor_key,
                    currency,
                    splits,
                    as_of=as_of,
                    estimated_from=next_filing(row.fiscal_date),
                )
    return ops, events


def _label(versions: dict[int, Version]) -> tuple:
    v = next(iter(versions.values()))
    return v.fiscal_year, v.fiscal_period


def _v1_filing(versions: dict[int, Version]) -> Optional[date]:
    """Version 1's filing date when it was filed, else None."""
    v1 = versions.get(1)
    return v1.filing_date if v1 is not None and v1.knowledge_source == FILED else None


def _redate(statement, rows, book, ops, events, vendor_key, file_time) -> set[tuple]:
    """Match each incoming period to a held one SF1 has re-dated (the module's
    *Re-dated periods*), and re-date or retire it. Returns the incoming periods
    whose match was loaded after the rows' file was fetched: rows of a date SF1 has
    since moved."""
    stale: set[tuple] = set()
    incoming: dict[tuple, list[Sf1Row]] = defaultdict(list)
    for r in rows:
        incoming[r.period].append(r)
    claimed: set[tuple] = set()
    for period, group in sorted(incoming.items()):
        first = [r for r in group if r.first_reported]
        label = (group[0].fiscal_year, group[0].fiscal_period)
        calendar = (first or group)[0].calendar_date
        held_new = book.versions(statement, period)
        if any(v.vendor_key != vendor_key for v in held_new.values()):
            continue
        if first:
            filing = first[0].filing_date
        elif held_new:
            filing = _v1_filing(held_new)
        else:
            filing = None
        matches, newer = [], []
        for other in book.periods(statement):
            if other == period or other in incoming or other in claimed:
                continue
            if other[0] != period[0] or abs((other[1] - period[1]).days) > REDATE_DAYS:
                continue
            versions = book.versions(statement, other)
            if _label(versions) != label or _v1_filing(versions) != filing:
                continue
            if any(v.vendor_key != vendor_key for v in versions.values()):
                continue
            loaded = [v.loaded_at for v in versions.values() if v.loaded_at is not None]
            if file_time is not None and loaded and max(loaded) > file_time:
                newer.append(other)  # held from a newer file than these rows'
                continue
            matches.append(other)
        if newer and not held_new:
            stale.add(period)
            continue
        if len(matches) != 1:
            continue  # none, or no telling which
        (old,) = matches
        claimed.add(old)
        versions = book.drop(statement, old)
        force = max(versions.values(), key=lambda v: v.version_no)
        change = {"fiscal_date": (old[1], period[1])}
        if held_new:
            ops.append(Op("retire", force))
            events.append(Event("retired", statement, period, force, change))
            continue
        ops.append(Op("redate", force, to_date=period[1], calendar_date=calendar))
        for v in versions.values():
            book.put(replace(v, fiscal_date=period[1], calendar_date=calendar))
        events.append(Event("redated", statement, period, force, change))
    return stale


def _held_shares(statement: str, values: dict, there: dict) -> tuple[dict, dict]:
    """``values`` with each share count that moved from the held one (``there``, in
    the same terms) by :data:`SHARE_CORRECTION_HOLD` or more put back, and the moves
    held, ``{column: (held, vendor's)}``. A held 0 or None, or a vendor 0 or None, is
    never held here (:func:`settle` and the #491 rule decide those)."""
    out, held = dict(values), {}
    for item in fm.STATEMENTS[statement]:
        c = item.column
        if item.item_class != "share_count" or c not in values:
            continue
        a, b = there.get(c), values[c]
        if not a or not b:
            continue
        if max(a / b, b / a) >= SHARE_CORRECTION_HOLD:
            out[c] = a
            held[c] = (a, b)
    return out, held


def _first_reported(
    statement,
    row,
    book,
    ops,
    events,
    vendor_key,
    currency,
    splits,
    *,
    share_guard: bool = True,
):
    divisor = split_product(splits, row.filing_date)
    values = in_terms(statement, row.values[statement], divisor)
    held = book.versions(statement, row.period).get(1)
    there = None
    if held is not None and held.vendor_key == vendor_key:
        # The held version in these terms (a corrected filing date can move them).
        there = _carry_values(
            statement, held.values, split_product(splits, held.known_from) / divisor
        )
    values, kept = settle(statement, values, there, resolution(divisor))
    if held is None or there is not None:
        _note_kept(events, statement, row.period, kept, first=held is None)
    if share_guard and there is not None:
        values, moves = _held_shares(statement, values, there)
        if moves:
            events.append(Event("shares_held", statement, row.period, held, moves))
    new = _version(
        statement,
        row,
        version_no=1,
        known_from=row.filing_date,
        source=FILED,
        values=values,
        vendor_key=vendor_key,
        currency=currency,
    )
    if held is None:
        ops.append(Op("insert", new))
        book.put(new)
        events.append(Event("inserted", statement, row.period, new))
        return
    if held.vendor_key != vendor_key:
        events.append(Event("other_key", statement, row.period))
        return
    if held.content_hash == new.content_hash or (
        held.knowledge_source == FILED
        and held.filing_date == new.filing_date
        and not moved(statement, held.values, values)
    ):
        events.append(Event("unchanged", statement, row.period))
        return
    change = moved(statement, held.values, values)
    if held.filing_date != new.filing_date:
        change["filing_date"] = (held.filing_date, new.filing_date)
    new = replace(new, known_to=held.known_to)
    if new.known_to is not None and new.known_to <= new.known_from:
        # The corrected filing is no earlier than a restatement fafnir already dated:
        # the version cannot be re-dated without moving its successor. Left for a
        # person, in the correction flag.
        events.append(Event("refused", statement, row.period, held, change))
        return
    ops += [Op("supersede", held), Op("insert", new)]
    book.put(new)
    events.append(Event("corrected", statement, row.period, new, change))


def _note_kept(events, statement, period, kept, *, first=False) -> None:
    """An event for the share counts :func:`settle` kept: ``shares_kept`` over a held
    count, ``shares_unrecoverable`` for a 0 a first load stores as None (#491)."""
    if kept:
        kind = "shares_unrecoverable" if first else "shares_kept"
        events.append(Event(kind, statement, period, moved=dict.fromkeys(sorted(kept))))


def _restated(
    statement,
    row,
    book,
    ops,
    events,
    vendor_key,
    currency,
    splits,
    *,
    as_of: date,
    estimated_from: Optional[date],
):
    held = book.versions(statement, row.period)
    if not held:
        if estimated_from is not None:
            known_from, source = estimated_from, ESTIMATED
        else:
            known_from, source = as_of, OBSERVED
        divisor = split_product(splits, known_from)
        values = in_terms(statement, row.values[statement], divisor)
        values, kept = settle(statement, values, None, resolution(divisor))
        _note_kept(events, statement, row.period, kept - {COVER_COUNT}, first=True)
        if COVER_COUNT in values:
            values[COVER_COUNT] = None  # first-reported rows only
        new = _version(
            statement,
            row,
            version_no=1,
            known_from=known_from,
            source=source,
            values=values,
            vendor_key=vendor_key,
            currency=currency,
        )
        ops.append(Op("insert", new))
        book.put(new)
        events.append(Event("inserted", statement, row.period, new))
        return
    force = book.in_force(statement, row.period)
    if force is None or force.vendor_key != vendor_key:
        events.append(Event("other_key", statement, row.period))
        return
    then = split_product(splits, force.known_from)
    compared = in_terms(statement, row.values[statement], then)
    # Compared in the version's terms, where a count SF1 rounded away is kept.
    compared, kept = settle(statement, compared, force.values, resolution(then))
    kept.discard(COVER_COUNT)
    _note_kept(events, statement, row.period, kept)
    change = moved(statement, force.values, compared, skip=(COVER_COUNT,))
    if not change:
        events.append(Event("unchanged", statement, row.period))
        return
    known_from = max(as_of, force.known_from + timedelta(days=1))
    values = in_terms(
        statement, row.values[statement], split_product(splits, known_from)
    )
    ratio = then / split_product(splits, known_from)
    # A count kept, and the cover count, are the predecessor's in the new terms.
    for c in kept | ({COVER_COUNT} & set(values)):
        values[c] = _carried(force.values.get(c), ratio)
    new = _version(
        statement,
        row,
        version_no=max(held) + 1,
        known_from=known_from,
        source=OBSERVED,
        values=values,
        vendor_key=vendor_key,
        currency=currency,
    )
    if force.planned:
        force.known_to = known_from  # its insert carries it
        ops.append(Op("insert", new))
    else:
        ops += [Op("close", force, known_to=known_from), Op("insert", new)]
        book.put(replace(force, known_to=known_from))
    book.put(new)
    events.append(Event("restated", statement, row.period, new, change))


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _json(value) -> str:
    """JSON text with a Decimal written as the number it is, not a float."""
    if isinstance(value, dict):
        return (
            "{"
            + ",".join(f"{json.dumps(str(k))}:{_json(v)}" for k, v in value.items())
            + "}"
        )
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_json(v) for v in value) + "]"
    if isinstance(value, Decimal):
        return _text(value)
    if isinstance(value, date):
        return json.dumps(value.isoformat())
    return json.dumps(value)


def _write(db: Database, security_id: int, ops: Sequence[Op], run_id: int) -> int:
    """Apply one security's ops: the updates in order, then the inserts, one batch per
    table. An update touches only a row already written (a planned version is closed
    in its insert), so every update can go first; a re-dating, which copies a
    period's rows in SQL, is one of them, and precedes the updates to its copies.
    Returns rows inserted, a re-dating's copies included."""
    inserts: dict[str, list[dict]] = defaultdict(list)
    copied = 0
    for op in ops:
        v = op.version
        table = fm.TABLES[v.statement]
        where = dict(
            security_id=security_id,
            period_type=v.period_type,
            fiscal_date=v.fiscal_date,
            version_no=v.version_no,
        )
        if op.kind == "redate":
            copied += repo.redate_statement_period(
                db,
                table,
                security_id=security_id,
                period_type=v.period_type,
                from_date=v.fiscal_date,
                to_date=op.to_date,
                calendar_date=op.calendar_date,
                run_id=run_id,
            )
        elif op.kind == "retire":
            repo.retire_statement_period(
                db,
                table,
                security_id=security_id,
                period_type=v.period_type,
                fiscal_date=v.fiscal_date,
            )
        elif op.kind == "supersede":
            # A re-dating's copy that this load also corrects (SF1 moved the period
            # and changed it in one file: BKE's 1996 Q1, 2026-12-11) is discarded,
            # not superseded: both rows would be loaded at now() under one key.
            copied -= repo.discard_statement_copy(db, table, **where)
            repo.supersede_statement_row(db, table, **where)
        elif op.kind == "close":
            repo.close_statement_version(db, table, known_to=op.known_to, **where)
        else:
            inserts[table].append(
                {
                    **where,
                    "vendor_key": v.vendor_key,
                    "calendar_date": v.calendar_date,
                    "fiscal_year": v.fiscal_year,
                    "fiscal_period": v.fiscal_period,
                    "known_from": v.known_from,
                    "known_to": v.known_to,
                    "knowledge_source": v.knowledge_source,
                    "filing_date": v.filing_date,
                    "reported_currency": v.reported_currency,
                    **v.values,
                    "content_hash": v.content_hash,
                    "extra": _json(v.extra),
                    "source": VENDOR,
                    "ingestion_run_id": run_id,
                }
            )
    for table, rows in inserts.items():
        repo.insert_statement_rows(db, table, rows)
    return copied + sum(len(rows) for rows in inserts.values())


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------


class Links:
    """Every Sharadar link, by key and by security (§6.2)."""

    def __init__(self, rows: Iterable[dict]):
        self.by_key: dict[str, list[tuple[int, date, Optional[date]]]] = defaultdict(
            list
        )
        self.by_security: dict[int, list[tuple[str, date, Optional[date]]]] = (
            defaultdict(list)
        )
        for r in rows:
            sid = int(r["security_id"])
            self.by_key[r["vendor_key"]].append((sid, r["valid_from"], r["valid_to"]))
            self.by_security[sid].append(
                (r["vendor_key"], r["valid_from"], r["valid_to"])
            )

    @staticmethod
    def _covers(start: date, end: Optional[date], day: date) -> bool:
        return start <= day and (end is None or day <= end)

    def resolve(self, key: str, day: date) -> tuple[Optional[int], str]:
        """The security a key's period on ``day`` belongs to, and how: ``covered`` (a
        link of the key's spans the day) or ``open`` (the key's open link). None with
        ``outside_universe`` (no link), ``unlinked`` (none covers it and none is
        open) or ``other_key`` (another key's link to that security covers the day:
        the period is that key's)."""
        links = self.by_key.get(key)
        if not links:
            return None, "outside_universe"
        for sid, start, end in links:
            if self._covers(start, end, day):
                return sid, "covered"
        open_ = [sid for sid, _, end in links if end is None]
        if not open_:
            return None, "unlinked"
        sid = open_[0]
        for other, start, end in self.by_security[sid]:
            if other != key and self._covers(start, end, day):
                return None, "other_key"
        return sid, "open"


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


@dataclass
class FundamentalsResult:
    dry_run: bool
    backfill: bool
    run_id: Optional[int] = None
    keys: int = 0  # vendor keys in scope
    securities: int = 0  # securities written to, or that would be
    read: int = 0  # SF1 rows read for the keys in scope
    written: int = 0  # rows inserted
    counts: Counter = field(default_factory=Counter)
    #: Versions inserted, by the decade of their period and knowledge source (§7).
    by_decade: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    unmapped: set[str] = field(default_factory=set)
    files: list[int] = field(default_factory=list)
    through: Optional[int] = None
    #: The nightly before any backfill: nothing read, no run (:func:`backfilled`).
    waiting: bool = False


@dataclass
class _Key:
    vendor_key: str
    ticker: str
    currency: Optional[str]
    splits: list = field(default_factory=list)


def _splits_by_key(
    db: Database, bulk_dir: str | Path, keys: set[str], as_of: date
) -> dict[str, list[tuple[date, Fraction]]]:
    """Sharadar's splits per key, from the ledger's current ACTIONS file, as exact
    ratios, one per ex-date, none after ``as_of`` (SF1 cannot have applied it)."""
    actions = repo.current_sharadar_full(db, "actions")
    if actions is None or not keys:
        if keys:
            logger.warning("no current ACTIONS file: share counts are taken as given")
        return {}
    key_of = repo.vendor_keys_by_ticker(db, VENDOR, SECURITY_TABLES)
    found = sa.key_actions(ledger.rows(db, actions["file_id"], bulk_dir), keys, key_of)
    out = {}
    for key, kinds in found.items():
        by_date = {}
        for day, value in kinds.get("split", ()):
            if value and value > 0 and day <= as_of and day not in by_date:
                by_date[day] = Fraction(*sharadar_map.split_ratio(value))
        out[key] = sorted(by_date.items())
    return out


def backfilled(db: Database) -> bool:
    """Whether the nightly has statements to apply its deltas to: a backfill has
    finished and the statements hold rows (a reset empties them and keeps the
    runs). Before that a delta would load a security's latest filings alone, and
    the backfill (doc/backfill.md) would find them there. A backfill that
    quarantined rows ('partial') has finished: the rest of the file loaded."""
    if repo.last_completed_run(db, VENDOR, ENDPOINT) is None:
        return False
    return repo.statements_loaded(db)


def pending_deltas(db: Database) -> tuple[list[dict], int]:
    """The SF1 delta files the nightly has not applied, oldest first, and the file it
    was applied through: the last finished nightly's, or the full file the last
    whole backfill read if that is newer (a re-run from a fresh file takes over from
    the deltas before it, which the file holds); with neither, the current full
    file. A run that quarantined rows ('partial') counts: a quarantined row is
    flagged, and reading its file again would only quarantine it again."""
    last = repo.last_completed_run(db, VENDOR, NIGHTLY_ENDPOINT)
    applied = (((last or {}).get("params") or {}).get("through") or {}).get(
        VENDOR_TABLE
    )
    whole = repo.last_completed_run(db, VENDOR, ENDPOINT, params={"whole": True})
    read = (whole["params"].get("files") or [None])[0] if whole else None
    known = [f for f in (applied, read) if f is not None]
    if known:
        through = max(known)
    else:
        full = repo.current_sharadar_full(db, VENDOR_TABLE)
        through = full["file_id"] if full else 0
    return repo.sharadar_deltas_after(db, VENDOR_TABLE, through), through


def _twins(rows: Iterable[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """The rows of one file split on their (ticker, dimension, reportperiod) into
    those to load, the later filings of a first-reported period, and twins.

    SF1 lists a first-reported period once per filing that reported it: a 10-K and its
    10-K/A, a quarter filed again. The earliest filing is the first report and loads;
    the later ones are set apart and counted, since what they change reaches the
    period through its restated row. Rows that cannot be told apart are twins
    (§6.3: neither is loaded): a restated period listed twice, or two different first
    reports on the earliest day."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        groups[(r.get("ticker"), r.get("dimension"), r.get("reportperiod"))].append(r)
    alone, later, twins = [], [], []
    for (_, dim, _), group in groups.items():
        first = group[0] if len(group) == 1 else None
        if first is None and dim in FIRST_REPORTED:
            first = _first_filing(group)
        if first is None:
            twins.extend(group)
            continue
        alone.append(first)
        later.extend(r for r in group if r is not first)
    return alone, later, twins


def _first_filing(group: Sequence[dict]) -> Optional[dict]:
    """The earliest filing of a first-reported period listed more than once, or None
    where that is not one row: a filing date missing, or rows filed on the earliest
    day that differ in more than ``lastupdated``."""
    if not all(isinstance(r.get("date"), date) for r in group):
        return None
    day = min(r["date"] for r in group)
    earliest = [r for r in group if r["date"] == day]

    def content(r: dict) -> dict:
        return {k: v for k, v in r.items() if k != "lastupdated"}

    if any(content(r) != content(earliest[0]) for r in earliest[1:]):
        return None
    return earliest[0]


def _merged_deltas(
    db: Database, bulk_dir: str | Path, files: Sequence[dict], tickers: set[str]
) -> tuple[dict[str, list[dict]], list[dict], list[tuple[dict, int]]]:
    """``{ticker: rows}`` across the delta files, oldest first: where two files hold a
    row, the one stamped later wins, and on the same stamp the later file's. Later
    filings within one file are returned apart, to count, and twins, with their file,
    to quarantine (:func:`_twins`)."""
    wanted = {t: sf.ALL_DATES for t in tickers}
    held: dict[tuple, dict] = {}
    later: list[dict] = []
    twins: list[tuple[dict, int]] = []
    for f in files if wanted else ():
        alone, again, dup = _twins(ledger.select(db, f["file_id"], bulk_dir, wanted))
        later += again
        twins += [(r, f["file_id"]) for r in dup]
        for r in alone:
            k = (r["ticker"], r["dimension"], r["reportperiod"])
            stamp = r.get("lastupdated") or date.min
            if k not in held or stamp >= (held[k].get("lastupdated") or date.min):
                held[k] = r
    out: dict[str, list[dict]] = defaultdict(list)
    for (ticker, _, _), r in held.items():
        out[ticker].append(r)
    return dict(out), later, twins


def load(
    db: Database,
    bulk_dir: str | Path,
    *,
    backfill: bool,
    security_ids: Optional[Sequence[int]] = None,
    period: str = "both",
    limit: Optional[int] = None,
    dry_run: bool = False,
    as_of: Optional[date] = None,
    allow_share_corrections: bool = False,
) -> FundamentalsResult:
    """Load SF1's statements: the full file with ``backfill``, else the pending
    deltas. One run unless ``dry_run``; a vendor key's writes are committed
    together. ``allow_share_corrections`` writes the share corrections the loader
    otherwise holds (:data:`SHARE_CORRECTION_HOLD`), for ``security_ids`` only."""
    if allow_share_corrections and security_ids is None:
        raise ValueError("allow_share_corrections is for named securities only")
    if period not in PERIODS:
        raise ValueError(f"--period is annual, quarter or both, not {period!r}")
    as_of = as_of or date.today()
    result = FundamentalsResult(dry_run=dry_run, backfill=backfill)
    if not backfill and not backfilled(db):
        result.waiting = True
        return result
    links = Links(repo.vendor_links(db, VENDOR))
    listing = repo.vendor_table_rows(db, VENDOR, VENDOR_TABLE)
    if not listing:
        raise FundamentalsError(
            "core.vendor_security holds no fundamentals tickers: run "
            "`fafnir ingest sharadar-master` first"
        )
    if security_ids is not None:
        chosen = set(security_ids)
        keys = sorted(
            {k for sid in chosen for k, _, _ in links.by_security.get(sid, ())}
        )
    else:
        chosen = None
        keys = sorted(links.by_key)
    in_scope = [k for k in keys if k in listing]
    result.counts["key_without_fundamentals"] += len(keys) - len(in_scope)
    if limit is not None:
        in_scope = in_scope[:limit]
    tonight = {k: listing[k]["ticker"] for k in in_scope}
    result.keys = len(tonight)
    partial = security_ids is not None or limit is not None or period != "both"

    if backfill and not tonight:
        raise FundamentalsError(
            "no security in scope has a Sharadar link and a fundamentals ticker"
        )
    full = None
    if backfill:
        full = repo.current_sharadar_full(db, VENDOR_TABLE)
        if full is None:
            raise FundamentalsError(
                "the ledger holds no current SF1 file: "
                "`fafnir source sharadar-bulk --tables SF1` first"
            )
        result.files = [full["file_id"]]
        files, through = [], None
        file_time = full["fetched_at"]
    else:
        files, through = pending_deltas(db)
        result.files = [f["file_id"] for f in files]
        result.through = through if partial else max(result.files, default=through)
        # The earliest: a period loaded after any file tonight reads is not
        # re-dated by it.
        file_time = min((f["fetched_at"] for f in files), default=None)
    # By the ticker the file files each key's rows under: the full file's, through
    # the TICKERS file fetched with it; a delta's is tonight's (#238).
    targets = {
        ticker: _Key(k, listing[k]["ticker"], listing[k]["currency"])
        for k, ticker in tickers_as_of_file(
            db, bulk_dir, full, tonight, result.counts
        ).items()
    }

    splits = _splits_by_key(
        db, bulk_dir, {t.vendor_key for t in targets.values()}, as_of
    )
    for t in targets.values():
        t.splits = splits.get(t.vendor_key, [])

    def groups() -> (
        Iterator[tuple[str, list[dict], list[dict], list[tuple[dict, int]], int]]
    ):
        """``(ticker, rows, later, twins, file_id)``: one key's rows at a time."""
        if backfill:
            wanted = {ticker: sf.ALL_DATES for ticker in targets}
            file_id = result.files[0]
            for ticker, rows in ledger.select_by_ticker(db, file_id, bulk_dir, wanted):
                alone, later, dup = _twins(rows)
                yield ticker, alone, later, [(r, file_id) for r in dup], file_id
            return
        merged, later, twins = _merged_deltas(db, bulk_dir, files, set(targets))
        later_of: dict[str, list] = defaultdict(list)
        for r in later:
            later_of[r["ticker"]].append(r)
        twins_of: dict[str, list] = defaultdict(list)
        for r, f in twins:
            twins_of[r["ticker"]].append((r, f))
        last = result.files[-1] if result.files else None
        for ticker in sorted(set(merged) | set(later_of) | set(twins_of)):
            yield (
                ticker,
                merged.get(ticker, []),
                later_of.get(ticker, []),
                twins_of.get(ticker, []),
                last,
            )

    def scan(run: Optional[RunLog]) -> None:
        written_to: set[int] = set()
        last = time.monotonic()
        for done, (ticker, rows, later, twins, file_id) in enumerate(groups(), start=1):
            t = targets[ticker]
            result.read += len(rows) + len(later) + len(twins)
            sids = _load_key(
                db,
                t,
                rows,
                later,
                twins,
                file_id=file_id,
                links=links,
                chosen=chosen,
                periods=PERIODS[period],
                as_of=as_of,
                file_time=file_time,
                run=run,
                result=result,
                share_guard=not allow_share_corrections,
            )
            written_to |= sids
            if run is not None:
                run.rows_inserted = result.written
            last = report_progress(
                run,
                last,
                ticker=ticker,
                tickers_done=done,
                tickers=len(targets),
                read=result.read,
                written=result.written,
            )
        result.securities = len(written_to)
        if backfill and targets and result.read == 0:
            raise FundamentalsError(
                f"the backfill read no SF1 row for any of {len(targets)} keys in "
                f"file {result.files[0]}: is it the SF1 file?"
            )
        if run is None:
            return
        run.rows_inserted = result.written
        run.params.pop("progress", None)
        run.params.update(_summary(result))
        db.commit()

    if dry_run:
        scan(None)
        return result
    params = {"backfill": backfill, "period": period, "files": result.files}
    if allow_share_corrections:
        params["allow_share_corrections"] = sorted(chosen)
    if backfill:
        # Every key and period: the nightly takes over from its file.
        params["whole"] = not partial
    run = RunLog(
        db,
        source=VENDOR,
        endpoint=ENDPOINT if backfill else NIGHTLY_ENDPOINT,
        params=params,
    )
    with run:
        result.run_id = run.run_id
        scan(run)
    return result


#: The run of :func:`retire_redated`.
REDATED_ENDPOINT = "fundamentals:redated"


@dataclass
class RedatedResult:
    dry_run: bool
    run_id: Optional[int] = None
    #: ``(table, security_id, period_type, old_date, new_date)``, retired or to be.
    retired: list[tuple] = field(default_factory=list)
    #: Pairs left alone: an old period matched to two new ones, or the reverse.
    ambiguous: int = 0
    securities: int = 0


def retire_redated(
    db: Database,
    *,
    security_ids: Optional[Sequence[int]] = None,
    dry_run: bool = False,
) -> RedatedResult:
    """Retire the periods loads before the *Re-dated periods* rule kept twice: of two
    periods :func:`repo.redated_statement_pairs` pairs, the older, which SF1 no longer
    files under that date. Reads no file: the newer period is the later load, and
    the deltas are applied in the order SF1 wrote them. A vendor correction flag per
    security, as the loader writes. One run unless ``dry_run``."""
    result = RedatedResult(dry_run=dry_run)
    plan_: list[tuple] = []
    for statement, table in fm.TABLES.items():
        pairs = repo.redated_statement_pairs(
            db, table, max_days=REDATE_DAYS, security_ids=security_ids
        )
        olds = Counter(
            (p["security_id"], p["period_type"], p["old_date"]) for p in pairs
        )
        news = Counter(
            (p["security_id"], p["period_type"], p["new_date"]) for p in pairs
        )
        for p in pairs:
            o = (p["security_id"], p["period_type"], p["old_date"])
            n = (p["security_id"], p["period_type"], p["new_date"])
            if olds[o] > 1 or news[n] > 1:
                result.ambiguous += 1
                continue
            plan_.append((statement, table, p))
    result.retired = [
        (t, p["security_id"], p["period_type"], p["old_date"], p["new_date"])
        for _, t, p in plan_
    ]
    result.securities = len({p["security_id"] for _, _, p in plan_})
    if dry_run or not plan_:
        return result
    run = RunLog(
        db,
        source=VENDOR,
        endpoint=REDATED_ENDPOINT,
        params={"security_ids": list(security_ids) if security_ids else None},
    )
    with run:
        result.run_id = run.run_id
        by_security: dict[tuple, list[Event]] = defaultdict(list)
        for statement, table, p in plan_:
            repo.retire_statement_period(
                db,
                table,
                security_id=p["security_id"],
                period_type=p["period_type"],
                fiscal_date=p["old_date"],
            )
            by_security[(p["security_id"], p["vendor_key"])].append(
                Event(
                    "retired",
                    statement,
                    (p["period_type"], p["new_date"]),
                    moved={"fiscal_date": (p["old_date"], p["new_date"])},
                )
            )
        for (sid, key), events in sorted(by_security.items()):
            _flag(db, sid, _Key(key, "", None), events, run=run, backfill=False)
        run.rows_inserted = 0
        run.params.update(
            retired=len(plan_),
            ambiguous=result.ambiguous,
            securities=result.securities,
            by_table=dict(Counter(t for _, t, _ in plan_)),
        )
        db.commit()
    return result


#: The run of :func:`restore_zero_shares`.
SHARES_ENDPOINT = "fundamentals:shares"
#: Securities whose statement rows :func:`restore_zero_shares` reads at once.
SHARES_CHUNK = 200
#: Where a restored count came from.
EARLIER_LOAD, PREVIOUS_VERSION, UNRECOVERABLE = (
    "earlier_load",
    "previous_version",
    "not_recoverable",
)


@dataclass(frozen=True)
class ShareRepair:
    """One share count stored as 0 and what :func:`restore_zero_shares` puts there:
    ``value`` (None: NULL, not recoverable) and ``source``."""

    table: str
    security_id: int
    period_type: str
    fiscal_date: date
    version_no: int
    known_from: date
    column: str
    value: Optional[Decimal]
    source: str


@dataclass
class SharesResult:
    dry_run: bool
    run_id: Optional[int] = None
    repairs: list[ShareRepair] = field(default_factory=list)
    #: Zeros left as they are, by reason.
    left: Counter = field(default_factory=Counter)
    securities: int = 0
    rows: int = 0


def _share_columns(statement: str) -> list[str]:
    return [i.column for i in fm.STATEMENTS[statement] if i.item_class == "share_count"]


def _plan_zero_shares(
    statement: str,
    table: str,
    current: Sequence[dict],
    superseded: Sequence[dict],
    splits: dict[str, list],
    result: SharesResult,
) -> list[tuple[dict, dict]]:
    """``(row, {column: value})`` for the current rows of one table whose share counts
    stored as 0 the loader's rule (#491) would have kept: in version order per period,
    so a version restored from its predecessor reads the predecessor as restored."""
    columns = _share_columns(statement)
    earlier: dict[tuple, list[dict]] = defaultdict(list)
    for r in superseded:  # newest load first
        earlier[
            (r["security_id"], r["period_type"], r["fiscal_date"], r["version_no"])
        ].append(r)
    chains: dict[tuple, list[dict]] = defaultdict(list)
    for r in current:
        chains[(r["security_id"], r["period_type"], r["fiscal_date"])].append(r)
    out = []
    for (sid, period_type, fiscal_date), chain in sorted(chains.items()):
        prev: Optional[tuple[dict, dict]] = None  # (row, values as restored)
        for row in sorted(chain, key=lambda r: r["version_no"]):
            values = {c: row[c] for c in columns}
            sp = splits.get(row["vendor_key"], [])
            own = split_product(sp, row["known_from"])
            changes = {}
            for c in columns:
                if values[c] is None or values[c] != 0:
                    continue
                source, value = None, None
                if resolution(own) > 1:
                    for e in earlier.get(
                        (sid, period_type, fiscal_date, row["version_no"]), ()
                    ):
                        if e["known_from"] == row["known_from"] and e[c]:
                            source, value = EARLIER_LOAD, e[c]
                            break
                if source is None and prev is not None:
                    p_row, p_values = prev
                    then = split_product(sp, p_row["known_from"])
                    if resolution(then) > 1:
                        value = _carried(p_values[c], then / own)
                        source = (
                            PREVIOUS_VERSION if value is not None else UNRECOVERABLE
                        )
                if source is None and resolution(own) > 1:
                    source = UNRECOVERABLE
                if source is None:
                    result.left["no_reverse_split_since"] += 1
                    continue
                changes[c] = value
                values[c] = value
                result.repairs.append(
                    ShareRepair(
                        table,
                        sid,
                        period_type,
                        fiscal_date,
                        row["version_no"],
                        row["known_from"],
                        c,
                        value,
                        source,
                    )
                )
            if changes:
                out.append((row, changes))
            prev = (row, values)
    return out


def restore_zero_shares(
    db: Database,
    bulk_dir: str | Path,
    *,
    security_ids: Optional[Sequence[int]] = None,
    dry_run: bool = False,
    as_of: Optional[date] = None,
) -> SharesResult:
    """Repair the share counts loads before #491 stored as 0 where the loader's rule
    now keeps or refuses them (the module's *Share terms*): a current row's
    ``shares_outstanding``, ``weighted_average_shares`` or
    ``weighted_average_shares_diluted`` of 0, in terms where one of SF1's shares
    stands for more than one of the period's (Sharadar's splits since, from the
    ledger's ACTIONS file, as the loader reads them). Each takes, in order:

    1. ``earlier_load``: the count of the latest superseded row of the same version
       and knowledge date that held one (the row a vendor correction replaced);
    2. ``previous_version``: version n-1's count, as restored, carried into the
       version's terms (a restatement, and the cover count it carried), where the
       loader would have kept it;
    3. ``not_recoverable``: NULL, as a first load now stores a 0 under such terms.

    A 0 with no reverse split since is left (``left``). Each row repaired is
    superseded and a corrected copy inserted with its hash recomputed: the zero stays
    on the load timeline. One run (``fundamentals:shares``) unless ``dry_run``; no
    flag (the counts were the loader's, not the vendor's)."""
    as_of = as_of or date.today()
    result = SharesResult(dry_run=dry_run)
    tables = [
        (statement, table)
        for statement, table in fm.TABLES.items()
        if _share_columns(statement)
    ]
    sids = sorted(
        {
            sid
            for statement, table in tables
            for sid in repo.zero_share_security_ids(
                db, table, _share_columns(statement), security_ids
            )
        }
    )
    if not sids:
        return result
    keys = {k for _, t in tables for k in repo.statement_vendor_keys(db, t, sids)}
    splits = _splits_by_key(db, bulk_dir, keys, as_of)
    planned = []
    for i in range(0, len(sids), SHARES_CHUNK):  # a few securities' rows at a time
        chunk = sids[i : i + SHARES_CHUNK]
        for statement, table in tables:
            planned += [
                (statement, table, row, changes)
                for row, changes in _plan_zero_shares(
                    statement,
                    table,
                    repo.statement_rows(db, table, chunk),
                    repo.superseded_statement_rows(db, table, chunk),
                    splits,
                    result,
                )
            ]
    result.securities = len({row["security_id"] for _, _, row, _ in planned})
    result.rows = len(planned)
    if dry_run or not planned:
        return result
    run = RunLog(
        db,
        source=VENDOR,
        endpoint=SHARES_ENDPOINT,
        params={"security_ids": list(security_ids) if security_ids else None},
    )
    with run:
        result.run_id = run.run_id
        for statement, table, row, changes in planned:
            values = Version.from_row(statement, row).values
            values.update(changes)
            repo.replace_statement_row(
                db,
                table,
                security_id=row["security_id"],
                period_type=row["period_type"],
                fiscal_date=row["fiscal_date"],
                version_no=row["version_no"],
                loaded_at=row["loaded_at"],
                values=changes,
                content_hash=content_hash(statement, values, row["filing_date"]),
                run_id=run.run_id,
            )
        run.rows_inserted = len(planned)
        run.params.update(
            rows=len(planned),
            counts=len(result.repairs),
            securities=result.securities,
            by_source=dict(Counter(r.source for r in result.repairs)),
            by_table=dict(Counter(t for _, t, _, _ in planned)),
            left=dict(result.left),
        )
        db.commit()
    return result


#: The run of :func:`restore_replaced_shares`.
RESTORE_ENDPOINT = "fundamentals:restore-shares"


@dataclass(frozen=True)
class ShareRestore:
    """One share count :func:`restore_replaced_shares` puts back: ``old`` is the
    current row's, ``value`` the one the replaced row held."""

    table: str
    security_id: int
    period_type: str
    fiscal_date: date
    version_no: int
    known_from: date
    column: str
    old: Optional[Decimal]
    value: Optional[Decimal]


@dataclass
class RestoreResult:
    dry_run: bool
    run_id: Optional[int] = None
    restores: list[ShareRestore] = field(default_factory=list)
    #: Current rows of the periods named left as they are, by reason.
    left: Counter = field(default_factory=Counter)
    rows: int = 0


def restore_replaced_shares(
    db: Database,
    *,
    security_ids: Sequence[int],
    fiscal_dates: Sequence[date],
    from_run: int,
    note: str,
    columns: Optional[Sequence[str]] = None,
    dry_run: bool = False,
) -> RestoreResult:
    """Put back the share counts a vendor correction replaced (#515), from the rows
    run ``from_run`` wrote: for the named securities and period ends, each current
    row whose superseded predecessor of the same version and knowledge date was
    loaded by ``from_run``, and each share count (``shares_outstanding``,
    ``weighted_average_shares``, ``weighted_average_shares_diluted``) the two differ
    in beyond rounding takes the predecessor's (``columns``: only these). The same
    knowledge date is the same
    share terms, so nothing is carried. Other values stay as they are.

    Each row restored is superseded and a copy inserted with its hash recomputed, as
    :func:`restore_zero_shares` does: the vendor's count stays on the load timeline.
    One run (``fundamentals:restore-shares``, ``note`` in its params) unless
    ``dry_run``; a second run finds nothing. The loader then holds the vendor's count
    if it sends it again (:data:`SHARE_CORRECTION_HOLD`)."""
    if not security_ids or not fiscal_dates:
        raise ValueError("restore_replaced_shares names securities and period ends")
    if not note or not note.strip():
        raise ValueError("restore_replaced_shares needs a note: the evidence")
    known = {c for st in fm.STATEMENTS for c in _share_columns(st)}
    if columns is not None and (not columns or set(columns) - known):
        raise ValueError(f"columns are share counts: {', '.join(sorted(known))}")
    result = RestoreResult(dry_run=dry_run)
    days = set(fiscal_dates)
    planned = []
    for statement, table in fm.TABLES.items():
        cols = [c for c in _share_columns(statement) if columns is None or c in columns]
        if not cols:
            continue
        before: dict[tuple, dict] = {}
        for r in repo.superseded_statement_rows(db, table, security_ids):
            if r["ingestion_run_id"] != from_run or r["fiscal_date"] not in days:
                continue
            k = (r["security_id"], r["period_type"], r["fiscal_date"], r["version_no"])
            before.setdefault(k, r)  # newest load first
        for row in repo.statement_rows(db, table, security_ids):
            if row["fiscal_date"] not in days:
                continue
            k = (
                row["security_id"],
                row["period_type"],
                row["fiscal_date"],
                row["version_no"],
            )
            e = before.get(k)
            if e is None:
                result.left["not_replaced_from_that_run"] += 1
                continue
            if e["known_from"] != row["known_from"]:
                result.left["knowledge_date_moved"] += 1
                continue
            changes = {}
            for c in cols:
                a, b = row[c], e[c]
                if a == b or (
                    a is not None and b is not None and not _beyond_rounding(a, b)
                ):
                    continue
                changes[c] = b
                result.restores.append(
                    ShareRestore(
                        table,
                        row["security_id"],
                        row["period_type"],
                        row["fiscal_date"],
                        row["version_no"],
                        row["known_from"],
                        c,
                        a,
                        b,
                    )
                )
            if changes:
                planned.append((statement, table, row, changes))
            else:
                result.left["shares_unchanged"] += 1
    result.rows = len(planned)
    if dry_run or not planned:
        return result
    run = RunLog(
        db,
        source=VENDOR,
        endpoint=RESTORE_ENDPOINT,
        params={
            "security_ids": sorted(security_ids),
            "fiscal_dates": sorted(d.isoformat() for d in days),
            "from_run": from_run,
            "columns": sorted(columns) if columns is not None else None,
            "note": note,
        },
    )
    with run:
        result.run_id = run.run_id
        for statement, table, row, changes in planned:
            values = Version.from_row(statement, row).values
            values.update(changes)
            done = repo.replace_statement_row(
                db,
                table,
                security_id=row["security_id"],
                period_type=row["period_type"],
                fiscal_date=row["fiscal_date"],
                version_no=row["version_no"],
                loaded_at=row["loaded_at"],
                values=changes,
                content_hash=content_hash(statement, values, row["filing_date"]),
                run_id=run.run_id,
            )
            if not done:
                raise FundamentalsError(
                    f"{table} {row['security_id']} {row['period_type']} "
                    f"{row['fiscal_date']} v{row['version_no']} changed while "
                    "restoring: nothing written"
                )
        run.rows_inserted = len(planned)
        run.params.update(
            rows=len(planned),
            counts=len(result.restores),
            by_table=dict(Counter(t for _, t, _, _ in planned)),
            left=dict(result.left),
        )
        db.commit()
    return result


def _summary(result: FundamentalsResult) -> dict:
    out = {
        "keys": result.keys,
        "securities": result.securities,
        "read": result.read,
        "written": result.written,
        "counts": dict(sorted(result.counts.items())),
        "by_decade": {d: dict(c) for d, c in sorted(result.by_decade.items())},
    }
    if result.unmapped:
        out["unmapped"] = sorted(result.unmapped)
    if not result.backfill:
        out["through"] = {VENDOR_TABLE: result.through}
    return out


def _quarantine(
    db: Database,
    run: Optional[RunLog],
    result: FundamentalsResult,
    row: dict,
    check: str,
    reason: str,
    *,
    security_id: Optional[int],
    file_id: Optional[int],
) -> None:
    result.counts[f"quarantined:{check}"] += 1
    if run is None:
        return
    run.rows_quarantined += 1
    period = row.get("reportperiod")
    repo.add_dq_flag_once(
        db,
        check_name=check,
        severity="warn",
        security_id=security_id,
        table_name="landing.sharadar_file",
        record_key={
            "ticker": row.get("ticker"),
            "dimension": row.get("dimension"),
            "reportperiod": period.isoformat() if isinstance(period, date) else period,
        },
        detail={
            "reason": reason,
            "file_id": file_id,
            "fiscalperiod": row.get("fiscalperiod"),
        },
        ingestion_run_id=run.run_id,
    )


def _load_key(
    db: Database,
    key: _Key,
    rows: Sequence[dict],
    later: Sequence[dict],
    twins: Sequence[tuple[dict, int]],
    *,
    file_id: Optional[int],
    links: Links,
    chosen: Optional[set[int]],
    periods: Sequence[str],
    as_of: date,
    file_time: Optional[datetime] = None,
    run: Optional[RunLog],
    result: FundamentalsResult,
    share_guard: bool = True,
) -> set[int]:
    """One vendor key's rows: checked, resolved, planned per security and, with
    ``run``, written and committed. The securities written to."""
    counts = result.counts
    by_security: dict[int, list[Sf1Row]] = defaultdict(list)
    unlinked: list[dict] = []

    def wanted(r: dict) -> bool:
        dim = r.get("dimension")
        if dim not in DIMENSIONS:
            counts["trailing_or_other_dimension"] += 1
            return False
        if DIMENSIONS[dim] not in periods:
            counts["other_period"] += 1
            return False
        return True

    counts["later_filing"] += sum(1 for r in later if wanted(r))
    for r, f in twins:
        if wanted(r):
            sid = None
            if isinstance(r.get("reportperiod"), date):
                sid = links.resolve(key.vendor_key, r["reportperiod"])[0]
            _quarantine(
                db,
                run,
                result,
                r,
                DUPLICATE,
                "two rows for one ticker, dimension and period in one file",
                security_id=sid,
                file_id=f,
            )
    for r in rows:
        if not wanted(r):
            continue
        day = r.get("reportperiod")
        sid, how = (
            links.resolve(key.vendor_key, day)
            if isinstance(day, date)
            else (None, "no_period")
        )
        try:
            parsed = parse(r)
        except Quarantined as q:
            _quarantine(
                db, run, result, r, q.check, q.reason, security_id=sid, file_id=file_id
            )
            continue
        if parsed.unmapped:
            result.unmapped |= set(parsed.unmapped)
        if (parsed.filing_date or parsed.fiscal_date) > as_of:
            counts["future"] += 1
            continue
        if sid is None:
            counts[how] += 1
            if how == "unlinked":
                unlinked.append(r)
            continue
        if chosen is not None and sid not in chosen:
            counts["outside_selection"] += 1
            continue
        by_security[sid].append(parsed)

    if unlinked and run is not None:
        repo.add_dq_flag_once(
            db,
            check_name=UNLINKED,
            severity="info",
            table_name="core.security_vendor_xref",
            record_key={"vendor": VENDOR, "vendor_key": key.vendor_key},
            detail={
                "ticker": key.ticker,
                "rows": len(unlinked),
                "first": min(r["reportperiod"] for r in unlinked).isoformat(),
                "last": max(r["reportperiod"] for r in unlinked).isoformat(),
            },
            ingestion_run_id=run.run_id,
        )

    written_to: set[int] = set()
    for sid, parsed in sorted(by_security.items()):
        book = Book(
            Version.from_row(statement, row)
            for statement, table in fm.TABLES.items()
            for row in repo.statement_rows(db, table, [sid])
        )
        ops, events = plan(
            parsed,
            book,
            vendor_key=key.vendor_key,
            currency=key.currency,
            splits=key.splits,
            as_of=as_of,
            file_time=file_time,
            share_guard=share_guard,
        )
        _count(result, events)
        if ops:
            written_to.add(sid)
        if run is None:
            continue
        result.written += _write(db, sid, ops, run.run_id)
        _flag(db, sid, key, events, run=run, backfill=result.backfill)
        for dim in sorted({p.dimension for p in parsed}):
            repo.set_watermark(
                db,
                VENDOR,
                f"SF1:{dim}",
                max(p.fiscal_date for p in parsed if p.dimension == dim),
                sid,
            )
    if run is not None:
        db.commit()
    return written_to


def _count(result: FundamentalsResult, events: Sequence[Event]) -> None:
    for e in events:
        result.counts[f"{e.statement}:{e.kind}"] += 1
        if e.kind in ("inserted", "corrected", "restated") and e.version is not None:
            decade = f"{e.period[1].year // 10 * 10}s"
            result.by_decade[decade][e.version.knowledge_source] += 1


def _magnitude(change: dict) -> Decimal:
    """The largest relative move among a change's values (1 where one appeared or
    vanished, or moved off zero)."""
    worst = Decimal(0)
    for a, b in change.values():
        if not isinstance(a, Decimal) or not isinstance(b, Decimal):
            worst = max(worst, Decimal(1))
        elif a == 0:
            worst = max(worst, Decimal(1) if b != 0 else Decimal(0))
        else:
            worst = max(worst, abs((b - a) / a))
    return worst


def _entry(e: Event) -> dict:
    fields = sorted(
        e.moved.items(), key=lambda kv: _magnitude({kv[0]: kv[1]}), reverse=True
    )
    entry = {
        "table": fm.TABLES[e.statement],
        "period_type": e.period[0],
        "fiscal_date": e.period[1].isoformat(),
        "moved": {
            c: [None if a is None else str(a), None if b is None else str(b)]
            for c, (a, b) in fields[:FLAG_FIELDS]
        },
    }
    if e.version is not None:
        entry.update(
            version_no=e.version.version_no, known_from=e.version.known_from.isoformat()
        )
    return entry


def _flag(
    db: Database,
    security_id: int,
    key: _Key,
    events: Sequence[Event],
    *,
    run: RunLog,
    backfill: bool,
) -> None:
    """One flag per security and run for its restatements, one for its corrections,
    and one (standing) for its estimated knowledge dates."""
    for check, kinds, severity in (
        (RESTATEMENT, ("restated",), "info" if backfill else "warn"),
        (CORRECTION, ("corrected", "refused", "redated", "retired"), "info"),
    ):
        hits = [e for e in events if e.kind in kinds]
        if not hits:
            continue
        hits.sort(key=lambda e: _magnitude(e.moved), reverse=True)
        repo.add_dq_flag_once(
            db,
            check_name=check,
            severity=severity,
            security_id=security_id,
            record_key={"ingestion_run_id": run.run_id},
            detail={
                "mode": "backfill" if backfill else "nightly",
                "vendor_key": key.vendor_key,
                "by_table": dict(Counter(fm.TABLES[e.statement] for e in hits)),
                "refused": sum(1 for e in hits if e.kind == "refused"),
                "redated": sum(1 for e in hits if e.kind in ("redated", "retired")),
                "largest": [_entry(e) for e in hits[:FLAG_ENTRIES]],
            },
            ingestion_run_id=run.run_id,
        )
    for e in events:
        if e.kind != "shares_held":
            continue
        for column, (held, vendor) in sorted(e.moved.items()):
            repo.add_dq_flag_once(
                db,
                check_name=SHARES_HELD,
                severity="warn",
                security_id=security_id,
                table_name=fm.TABLES[e.statement],
                record_key={
                    "period_type": e.period[0],
                    "fiscal_date": e.period[1].isoformat(),
                    "version_no": e.version.version_no,
                    "column": column,
                },
                detail={
                    "mode": "backfill" if backfill else "nightly",
                    "vendor_key": key.vendor_key,
                    "known_from": e.version.known_from.isoformat(),
                    "held": str(held),
                    "vendor": str(vendor),
                    "ratio": float(Decimal(vendor) / Decimal(held)),
                },
                ingestion_run_id=run.run_id,
            )
    estimated = sorted(
        {
            e.period
            for e in events
            if e.kind == "inserted" and e.version.knowledge_source == ESTIMATED
        }
    )
    if estimated:
        repo.add_dq_flag_once(
            db,
            check_name=ESTIMATED_FLAG,
            severity="info",
            security_id=security_id,
            record_key={"vendor": VENDOR, "vendor_key": key.vendor_key},
            detail={
                "periods": len(estimated),
                "first": estimated[0][1].isoformat(),
                "last": estimated[-1][1].isoformat(),
            },
            ingestion_run_id=run.run_id,
        )
