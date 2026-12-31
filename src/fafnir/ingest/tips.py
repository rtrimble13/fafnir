"""
Treasury inflation-protected securities into ``core.tips_*`` (ADR 0046, migration
0078).

Two loads:

:func:`load_tips` (``fafnir ingest tips``, nightly)
    Every TIPS' terms and auctions, read whole each time (a few hundred rows), and
    the daily reference CPI from the day after the last one stored: a month at a
    time, on the night of the CPI release. A table that holds none is loaded whole.
:func:`load_prices` (``fafnir ingest tips-prices``, by hand)
    One day's prices from a file a person saved from Treasury's price page. Nothing
    here asks that site for anything (``fafnir.sources.fedinvest`` says why).

WHAT IS CHECKED BEFORE A REFERENCE CPI IS STORED. Treasury repeats a day's figure on
the row of each outstanding issue, with that issue's index ratio. All the figures
must agree, every ratio must be the one fafnir computes from the figure and the
issue's own base, and the days must run on without a gap. The first day that fails
stops the series there: it is flagged, nothing from it on is stored, and the next
night asks again.

NOTHING STORED IS REWRITTEN. Treasury does not revise an issue's terms, an auction's
result or a reference CPI. If it ever sends another value for one that is held, the
held value stays and a ``tips_rejected`` flag records both. A price is the same,
except that a value missing from the day's first file (the closing price, before it
is posted) is filled by a later one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import groupby
from typing import Iterable, Iterator, Optional

from duk.tips_math import index_ratio
from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.ingest.rates import eastern_today
from fafnir.ingest.runlog import RunLog
from fafnir.logging_config import get_logger
from fafnir.sources.fedinvest import PriceFile
from fafnir.sources.fiscaldata import Auction, FiscalDataClient, IndexRow

logger = get_logger("ingest.tips")

SOURCE = "fiscaldata"
ENDPOINT = "tips"
PRICE_SOURCE = "fedinvest"
PRICE_ENDPOINT = "tips-prices"

#: The first day of Treasury's reference CPI feed.
INDEX_FROM = date(2008, 5, 1)
#: The last day of the table Treasury is retiring; its successor carries on.
RETIRING_TO = date(2026, 11, 30)

_TERMS = ("coupon_pct", "maturity_date", "ref_cpi_dated_date")


@dataclass
class TipsResult:
    dry_run: bool
    securities: int = 0
    new_securities: int = 0
    auctions: int = 0
    new_auctions: int = 0
    index_days: int = 0
    index_ratios_checked: int = 0
    index_first: Optional[date] = None
    index_last: Optional[date] = None
    rejected: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            k: v.isoformat() if isinstance(v, date) else v
            for k, v in self.__dict__.items()
        }


@dataclass
class PricesResult:
    price_date: date
    dry_run: bool
    securities_in_file: int
    tips: int
    new: int = 0
    filled: int = 0
    unchanged: int = 0
    #: Outstanding issues the file has no price for.
    missing: list[str] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {**self.__dict__, "price_date": self.price_date.isoformat()}


class _DryRun(Exception):
    """Ends a dry run's transaction, so everything it did is rolled back."""


def _securities(auctions: list[Auction], reject) -> tuple[list[dict], list[Auction]]:
    """The issues and the auctions that can be stored: an issue with one original
    auction whose reopenings all state its coupon, maturity and base."""
    issues, kept = [], []
    by_cusip = sorted(auctions, key=lambda a: (a.cusip, a.issue_date))
    for cusip, group in groupby(by_cusip, key=lambda a: a.cusip):
        rows = list(group)
        originals = [a for a in rows if not a.is_reopening]
        if len(originals) != 1:
            reject(
                "core.tips_security",
                {"cusip": cusip},
                f"{len(originals)} original auctions, not one",
            )
            continue
        first = originals[0]
        for a in rows:
            differs = [t for t in _TERMS if getattr(a, t) != getattr(first, t)]
            if differs:
                reject(
                    "core.tips_auction",
                    {"cusip": cusip, "issue_date": a.issue_date.isoformat()},
                    "the reopening states other terms than the original auction",
                    **{t: str(getattr(a, t)) for t in differs},
                )
            else:
                kept.append(a)
        issues.append(
            {
                "cusip": cusip,
                "security_type": first.security_type,
                "original_term": first.original_term,
                "coupon_pct": first.coupon_pct,
                "dated_date": first.dated_date,
                "original_issue_date": first.issue_date,
                "maturity_date": first.maturity_date,
                "ref_cpi_dated_date": first.ref_cpi_dated_date,
                "first_known_on": first.auction_date,
            }
        )
    return issues, kept


def _index_rows(client: FiscalDataClient, start: date) -> Iterator[IndexRow]:
    """Reference CPI rows from ``start``: Treasury's current table, and the one it is
    retiring for the days before the current one begins."""
    current = list(client.tips_index(start=start))
    begins = current[0].index_date if current else RETIRING_TO + timedelta(days=1)
    if start < begins and start <= RETIRING_TO:
        yield from client.tips_index(start=start, before=begins, retiring=True)
    yield from current


def _checked_days(
    rows: Iterable[IndexRow], start: date, bases: dict, result: TipsResult, reject
) -> Iterator[IndexRow]:
    """One row per day that passes every check, up to the first that does not."""
    expected = start
    for day, group in groupby(rows, key=lambda r: r.index_date):
        same_day = list(group)
        first = same_day[0]
        why, detail = None, {}
        if day != expected:
            why = f"the day after {expected - timedelta(days=1)} is missing"
        elif len({(r.ref_cpi, r.source_file) for r in same_day}) != 1:
            why = "the issues' rows give different reference CPIs"
            detail = {"values": sorted({str(r.ref_cpi) for r in same_day})}
        else:
            for r in same_day:
                base = bases.get(r.cusip)
                ours = None if base is None else index_ratio(r.ref_cpi, base)
                if ours != r.index_ratio:
                    why = (
                        "an index ratio is not the reference CPI over the issue's base"
                    )
                    detail = {
                        "cusip": r.cusip,
                        "published": str(r.index_ratio),
                        "computed": None if ours is None else str(ours),
                    }
                    break
        if why:
            reject(
                "core.tips_reference_cpi",
                {"index_date": expected.isoformat()},
                why + "; nothing from this day on was stored",
                **detail,
            )
            return
        result.index_ratios_checked += len(same_day)
        expected = day + timedelta(days=1)
        yield first


def load_tips(
    db: Database,
    client: FiscalDataClient,
    *,
    backfill: bool = False,
    dry_run: bool = False,
) -> TipsResult:
    """Load the issues, their auctions and the reference CPI (module docstring).

    ``backfill`` reads the reference CPI from its first day whatever is stored, so
    every held day is compared with the source again. A dry run asks Treasury, runs
    every check, and writes nothing: not a row, not a flag, not a run.
    """
    result = TipsResult(dry_run)
    held_to = repo.tips_reference_cpi_last(db)
    start = INDEX_FROM if backfill or held_to is None else held_to + timedelta(days=1)

    def work(run_id: Optional[int]) -> None:
        def reject(table: str, key: dict, reason: str, **detail) -> None:
            result.rejected.append({"table": table, **key, "reason": reason, **detail})
            repo.add_dq_flag_once(
                db,
                check_name="tips_rejected",
                severity="error",
                table_name=table,
                record_key=key,
                detail={"reason": reason, **detail},
                ingestion_run_id=run_id,
            )

        issues, auctions = _securities(client.tips_auctions(), reject)
        result.securities, result.auctions = len(issues), len(auctions)
        result.new_securities, differ = repo.write_tips_securities(
            db, issues, source=SOURCE, ingestion_run_id=run_id
        )
        for row in differ:
            reject(
                "core.tips_security",
                {"cusip": row["cusip"]},
                "the source now states other terms than the ones held",
                held=row["held"],
                sent=row["sent"],
            )
        result.new_auctions, differ = repo.write_tips_auctions(
            db, auctions, source=SOURCE, ingestion_run_id=run_id
        )
        for row in differ:
            reject(
                "core.tips_auction",
                {"cusip": row["cusip"], "issue_date": row["issue_date"].isoformat()},
                "the source now states another result than the one held",
                held=row["held"],
                sent=row["sent"],
            )
        bases = {i["cusip"]: i["ref_cpi_dated_date"] for i in issues}
        days = list(
            _checked_days(_index_rows(client, start), start, bases, result, reject)
        )
        result.index_days, differ = repo.write_tips_reference_cpi(
            db, days, source=SOURCE, ingestion_run_id=run_id
        )
        if days:
            result.index_first, result.index_last = (
                days[0].index_date,
                days[-1].index_date,
            )
        for row in differ:
            reject(
                "core.tips_reference_cpi",
                {"index_date": row["index_date"].isoformat()},
                "the source now states another value than the one held",
                held=row["held"],
                sent=row["sent"],
            )

    if dry_run:
        try:
            with db.transaction():
                work(None)
                raise _DryRun
        except _DryRun:
            return result
    params = {"backfill": backfill, "index_from": start.isoformat()}
    with RunLog(db, SOURCE, ENDPOINT, params=params, window_from=start) as run:
        with db.transaction():
            work(run.run_id)
        run.rows_inserted = (
            result.new_securities + result.new_auctions + result.index_days
        )
        run.rows_quarantined = len(result.rejected)
        run.bytes_downloaded = client.bytes_downloaded
        run.params.update(result.as_dict())
        last = repo.tips_reference_cpi_last(db)
        if last is not None:
            repo.set_watermark(db, SOURCE, ENDPOINT, last)
    return result


def load_prices(
    db: Database,
    prices: PriceFile,
    *,
    today: Optional[date] = None,
    dry_run: bool = False,
) -> PricesResult:
    """Store one day's TIPS prices.

    Raises ``ValueError``, with nothing written, for a file that cannot be that day's:
    a weekend or a day to come, an issue fafnir does not hold or holds on other
    terms, one not yet auctioned or already matured that day, or a CSV whose very
    bytes are already loaded under another day.
    """
    day = prices.price_date
    result = PricesResult(day, dry_run, prices.securities, len(prices.tips))
    if day > (today or eastern_today()):
        raise ValueError(f"{day} has not happened yet")
    if day.weekday() >= 5:
        raise ValueError(f"{day} is a {day:%A}: Treasury posts no prices then")
    other = repo.tips_price_file_day(db, prices.sha256)
    if other is not None and other != day:
        raise ValueError(f"this very file is already loaded, as the prices of {other}")
    held = repo.tips_terms(db)
    if not held:
        raise ValueError("no TIPS are loaded yet: run `fafnir ingest tips` first")
    for row in prices.tips:
        terms = held.get(row.cusip)
        if terms is None:
            raise ValueError(
                f"{row.cusip} is not a TIPS fafnir holds: run `fafnir ingest tips`"
            )
        stated = (row.coupon_pct, row.maturity_date)
        if stated != (terms["coupon_pct"], terms["maturity_date"]):
            raise ValueError(
                f"{row.cusip}: the file says {stated[0]}% due {stated[1]}; fafnir "
                f"holds {terms['coupon_pct']}% due {terms['maturity_date']}"
            )
        if not terms["first_known_on"] <= day < terms["maturity_date"]:
            raise ValueError(
                f"{row.cusip} was not outstanding on {day}: is that the file's day?"
            )
    priced = {r.cusip for r in prices.tips}
    result.missing = sorted(
        c
        for c, t in held.items()
        if t["original_issue_date"] <= day < t["maturity_date"] and c not in priced
    )

    def work(run_id: Optional[int]) -> None:
        counts = repo.write_tips_prices(
            db,
            day,
            prices.tips,
            source=PRICE_SOURCE,
            sha256=prices.sha256,
            ingestion_run_id=run_id,
        )
        result.new, result.filled, result.unchanged, differ = counts
        for row in differ:
            key = {"cusip": row["cusip"], "price_date": day.isoformat()}
            detail = {
                "reason": "the file gives another price than the one held",
                "held": row["held"],
                "sent": row["sent"],
            }
            result.rejected.append({"table": "core.tips_price", **key, **detail})
            repo.add_dq_flag_once(
                db,
                check_name="tips_rejected",
                severity="error",
                table_name="core.tips_price",
                record_key=key,
                detail=detail,
                ingestion_run_id=run_id,
            )

    if dry_run:
        try:
            with db.transaction():
                work(None)
                raise _DryRun
        except _DryRun:
            return result
    params = {"price_date": day.isoformat(), "sha256": prices.sha256}
    with RunLog(
        db, PRICE_SOURCE, PRICE_ENDPOINT, params=params, window_from=day, window_to=day
    ) as run:
        with db.transaction():
            work(run.run_id)
        run.rows_inserted = result.new + result.filled
        run.rows_quarantined = len(result.rejected)
        run.params.update(result.as_dict())
    return result
