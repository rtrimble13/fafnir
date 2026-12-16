"""
Point-in-time SIC history from SEC EDGAR filing headers (ADR 0028, migration 0052).

Three steps, each runnable alone:

1. **Select.** Read a form index (a quarter's, or a day's) and keep the filings
   of CIKs fafnir knows: a security's, through its Sharadar row or the master,
   or a Sharadar common-stock or fundamentals row's. Per CIK and quarter, the
   first report (a 10-K or 10-Q or a variant, or a 20-F, 40-F or 6-K; ADR 0030),
   else the first filing of any form public on its filing date (never SEC
   correspondence or a draft registration statement: ``NOT_PUBLIC_FORMS``).
2. **Fetch.** Read each chosen filing's header and land the SIC code it gives
   that CIK in ``landing.edgar_filing_header``. A header already landed is not
   read again, so a run that stops resumes where it stopped.
3. **Build.** Per CIK, from every header landed for it of a form public on its
   filing date (:func:`dating_header`), the intervals of each
   code (:func:`build_intervals`), copied to every security with that CIK and,
   where a security traded before its first matched filing, the earliest code
   carried back to its first trade date and marked ``carried_back``. A
   security's intervals are replaced whole when they differ, and left alone
   when they do not, so building twice changes nothing.

The backfill's watermark, ``ops.load_watermark('edgar', 'filing-headers', 0)``,
is the last day of the last quarter completed; the nightly's,
``('edgar', 'daily-index', 0)``, the last day whose index was read. Both only
move forward: a run over an earlier quarter (``--from``/``--to``) or an earlier
day (``--date``) reads it and leaves the watermark where it was.

EDGAR serves an EMPTY quarterly index for some quarters: 2012 Q2, Q3 and Q4
(``form.gz``, ``form.idx``, ``master`` and ``company`` hold only their header,
checked 2026-12-09), while every daily index of those quarters is there. A
quarter whose index lists no filing is read from its daily indexes instead
(:func:`_quarter_from_days`); one with neither is an error, never a quarter
passed over.

POINT IN TIME. An interval starts on the filing date at which a code first
appears, and a later filing only closes the interval before it on the day before
its own date. So a filing dated after D never changes the code in force on D,
except where nothing was filed before D: that stretch is carried back, and marked.
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Iterable, Optional, Sequence

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.ingest.runlog import RunLog
from fafnir.logging_config import get_logger
from fafnir.sources.base import SourceError, TransientSourceError
from fafnir.sources.edgar import (
    REPORT_FORMS,
    EdgarClient,
    EdgarNotFound,
    IndexEntry,
    choose_per_cik,
    code_of_landed,
    is_public_form,
)

logger = get_logger("ingest.classification")

SOURCE = "edgar"
ENDPOINT_BACKFILL = "filing-headers"
ENDPOINT_NIGHTLY = "daily-index"
#: EDGAR's full-text indexes start here.
FIRST_QUARTER = (1993, 1)
#: Headers landed per commit: the unit a stopped backfill loses at most.
BATCH = 200
#: The nightly runs at about 03:30 UTC, the evening before in New York, when the
#: index of the day before ``today`` may not be published yet. A day this recent
#: with no index is waited for (the watermark stops before it), never taken for a
#: holiday and passed over.
UNPUBLISHED_DAYS = 1
#: EDGAR is closed on federal holidays, two weekdays in a row at most (Christmas
#: Eve and Day when a holiday is declared). More published weekdays than this with
#: no index of any kind is EDGAR no longer publishing the index the nightly reads,
#: as on 2026-12-07 when the daily ``form`` index stopped: the nightly fails there
#: instead of waiting quietly. The watermark has stayed before the first of them.
MISSING_WEEKDAYS = 3
#: A header EDGAR will not serve after the client's retries (a 502 or 504, say)
#: is passed over and read once more at the end of its quarter or day, after this
#: pause. One that still goes unanswered is recorded in the run, not fatal (#322):
#: on 2026-12-04 a single such file ended a backfill run every 5 to 75 minutes.
UNANSWERED_PAUSE = 30.0
#: This many unanswered in a row is EDGAR out of reach, not one bad file: the run
#: ends with TransientSourceError (the CLI's exit 75), as before #322.
UNANSWERED_IN_A_ROW = 10
#: Nor may more than this share of a quarter's or day's reads (and at least
#: UNANSWERED_IN_A_ROW of them) stay unanswered after the second pass.
UNANSWERED_SHARE = 0.02


# ---------------------------------------------------------------------------
# Quarters
# ---------------------------------------------------------------------------
def quarter_of(day: date) -> tuple[int, int]:
    return day.year, (day.month - 1) // 3 + 1


def quarter_start(q: tuple[int, int]) -> date:
    return date(q[0], 3 * q[1] - 2, 1)


def quarter_end(q: tuple[int, int]) -> date:
    nxt = next_quarter(q)
    return quarter_start(nxt) - timedelta(days=1)


def next_quarter(q: tuple[int, int]) -> tuple[int, int]:
    return (q[0] + 1, 1) if q[1] == 4 else (q[0], q[1] + 1)


def parse_quarter(text: str) -> tuple[int, int]:
    """``1994Q1`` (or ``1994q1``) as ``(1994, 1)``."""
    match = re.fullmatch(r"(\d{4})[Qq]([1-4])", text.strip())
    if not match:
        raise ValueError(f"not a quarter: {text!r} (write it 1994Q1)")
    q = (int(match.group(1)), int(match.group(2)))
    if q < FIRST_QUARTER:
        raise ValueError(f"EDGAR's indexes start in {FIRST_QUARTER[0]}Q1")
    return q


def quarter_label(q: tuple[int, int]) -> str:
    return f"{q[0]}Q{q[1]}"


# ---------------------------------------------------------------------------
# Building intervals (pure; the tests' main subject)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Interval:
    code: str
    valid_from: date
    valid_to: Optional[date]
    knowledge_source: str  # filed | carried_back
    source_ref: str

    def as_row(self) -> tuple:
        return (
            self.code,
            self.valid_from,
            self.valid_to,
            self.knowledge_source,
            self.source_ref,
        )


def build_intervals(
    headers: Iterable[tuple[date, str, Optional[str]]],
) -> list[Interval]:
    """Intervals from one CIK's headers, ``(filing_date, accession_no, sic_code)``.

    A header with no code is passed over. A run of the same code is one
    interval; a new code opens an interval on its filing date and closes the one
    before on the day before. Headers of one day that disagree change the code
    only if none of them shows the code in force: a change is dated at the
    first day every header shows it, or, failing that, the day's most frequent
    code (the lowest on a tie) takes over. ``source_ref`` is the accession
    number of the earliest header showing the interval's code on its first day.
    """
    by_day: dict[date, list[tuple[str, str]]] = {}
    for filed, accession, code in headers:
        if code:
            by_day.setdefault(filed, []).append((code, accession))
    out: list[Interval] = []
    for day in sorted(by_day):
        seen = by_day[day]
        codes = Counter(code for code, _ in seen)
        current = out[-1].code if out else None
        if current in codes:
            continue
        code = sorted(codes, key=lambda c: (-codes[c], c))[0]
        ref = min(acc for c, acc in seen if c == code)
        if out:
            last = out[-1]
            out[-1] = Interval(
                last.code,
                last.valid_from,
                day - timedelta(days=1),
                last.knowledge_source,
                last.source_ref,
            )
        out.append(Interval(code, day, None, "filed", ref))
    return out


def for_security(
    intervals: Sequence[Interval], first_trade_date: Optional[date]
) -> list[Interval]:
    """A CIK's intervals for one of its securities: carried back to the
    security's first trade date when it traded before the first filing."""
    out = list(intervals)
    if out and first_trade_date and first_trade_date < out[0].valid_from:
        first = out[0]
        out.insert(
            0,
            Interval(
                first.code,
                first_trade_date,
                first.valid_from - timedelta(days=1),
                "carried_back",
                first.source_ref,
            ),
        )
    return out


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------
@dataclass
class ClassificationResult:
    mode: str
    dry_run: bool
    quarters: list[str] = field(default_factory=list)
    #: Quarters whose quarterly index was empty, read from their daily indexes.
    quarters_from_days: list[str] = field(default_factory=list)
    days: list[str] = field(default_factory=list)
    #: Nightly: the published weekdays in a row with no index that stopped it
    #: (more than MISSING_WEEKDAYS). The run fails, after building what it read.
    index_missing: list[str] = field(default_factory=list)
    index_filings: int = 0
    chosen: int = 0
    already_landed: int = 0
    fetched: int = 0
    landed: int = 0
    no_code: int = 0
    cik_absent: int = 0
    not_on_edgar: int = 0
    #: ``cik/accession`` of headers EDGAR did not serve on either pass (#322).
    unanswered: list[str] = field(default_factory=list)
    limited: bool = False
    ciks_built: int = 0
    securities_with_cik: int = 0
    securities_changed: int = 0
    securities_unchanged: int = 0
    securities_without_headers: int = 0
    securities_without_cik: int = 0
    carried_back: int = 0
    cik_conflicts: int = 0
    watermark: Optional[date] = None
    layouts: Counter = field(default_factory=Counter)

    def as_dict(self) -> dict:
        return {
            "mode": self.mode,
            "dry_run": self.dry_run,
            "quarters": self.quarters,
            "quarters_from_days": self.quarters_from_days,
            "days": self.days,
            "index_missing": self.index_missing,
            "index_filings": self.index_filings,
            "chosen": self.chosen,
            "already_landed": self.already_landed,
            "fetched": self.fetched,
            "landed": self.landed,
            "headers_without_code": self.no_code,
            "headers_without_the_cik": self.cik_absent,
            "not_on_edgar": self.not_on_edgar,
            "unanswered": len(self.unanswered),
            "unanswered_filings": self.unanswered,
            "stopped_at_limit": self.limited,
            "layouts": dict(sorted(self.layouts.items())),
            "ciks_built": self.ciks_built,
            "securities_with_cik": self.securities_with_cik,
            "securities_changed": self.securities_changed,
            "securities_unchanged": self.securities_unchanged,
            "securities_without_headers": self.securities_without_headers,
            "securities_without_cik": self.securities_without_cik,
            "securities_carried_back": self.carried_back,
            "cik_conflicts": self.cik_conflicts,
            "watermark": self.watermark,
        }


class _DryRun(Exception):
    """Raised at the end of a dry run to roll every write back."""


class _NoRun:
    """A dry run's stand-in for :class:`RunLog`: counts, and records nothing."""

    run_id = None

    def __init__(self) -> None:
        self.rows_inserted = 0
        self.rows_quarantined = 0
        self.symbols_requested = 0
        self.bytes_downloaded = 0
        self.params: dict = {}

    def __enter__(self) -> "_NoRun":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def checkpoint(self) -> None:
        return None


# ---------------------------------------------------------------------------
# The steps
# ---------------------------------------------------------------------------
def _known_ciks(db: Database) -> tuple[set[str], list[dict]]:
    securities = repo.classification_securities(db)
    ciks = {s["cik"] for s in securities} | repo.classification_vendor_ciks(db)
    return ciks, securities


def _fetch(
    db: Database,
    client: EdgarClient,
    run,
    chosen: Sequence[IndexEntry],
    result: ClassificationResult,
    *,
    limit: Optional[int],
) -> set[str]:
    """Read and land the headers of ``chosen`` not landed yet. Returns the CIKs
    a header was landed for. Stops at ``limit`` reads in all (``result.limited``).

    A header EDGAR does not serve after the client's retries is passed over, then
    read once more after ``UNANSWERED_PAUSE``; one that fails again is recorded in
    ``result.unanswered`` and the rest of the work stands. ``UNANSWERED_IN_A_ROW``
    failures in a row, or more than ``UNANSWERED_SHARE`` of the reads still
    unanswered, raise TransientSourceError: EDGAR is down, not one file. Whatever
    ends the reading with a SourceError, the headers already read are landed
    first."""
    landed = repo.landed_edgar_accessions(db, [(e.cik, e.accession_no) for e in chosen])
    touched: set[str] = set()
    batch: list[dict] = []

    def flush() -> None:
        if batch:
            n = repo.land_edgar_headers(db, batch, ingestion_run_id=run.run_id)
            result.landed += n
            run.rows_inserted += n
            batch.clear()
            run.bytes_downloaded = client.bytes_downloaded
            run.checkpoint()

    def take(entry: IndexEntry, header) -> None:
        result.fetched += 1
        if header is None:
            result.not_on_edgar += 1
            return
        if not header.cik_found:
            result.cik_absent += 1
        if header.sic_code is None:
            result.no_code += 1
        result.layouts[header.layout] += 1
        batch.append(
            {
                "cik": entry.cik,
                "accession_no": entry.accession_no,
                "form_type": entry.form_type,
                "filing_date": entry.filing_date,
                "sic_code": header.sic_code,
                "sic_description": header.sic_description,
                "header_layout": header.layout,
            }
        )
        touched.add(entry.cik)
        if len(batch) >= BATCH:
            flush()

    passed_over: list[IndexEntry] = []
    tried = in_a_row = 0
    try:
        for entry in sorted(
            chosen, key=lambda e: (e.cik, e.filing_date, e.accession_no)
        ):
            if (entry.cik, entry.accession_no) in landed:
                result.already_landed += 1
                continue
            if limit is not None and result.fetched >= limit:
                result.limited = True
                break
            tried += 1
            try:
                header = client.filing_header(entry)
            except TransientSourceError as exc:
                in_a_row += 1
                if in_a_row >= UNANSWERED_IN_A_ROW:
                    raise TransientSourceError(
                        f"EDGAR left {in_a_row} filings in a row unanswered; "
                        f"the last: {exc}"
                    ) from exc
                passed_over.append(entry)
                logger.warning(
                    "EDGAR did not answer for %s; reading it again at the end: %s",
                    entry.accession_no,
                    exc,
                )
                continue
            in_a_row = 0
            take(entry, header)
        if passed_over:
            client.pause(UNANSWERED_PAUSE)
            still: list[tuple[IndexEntry, TransientSourceError]] = []
            for entry in passed_over:
                try:
                    header = client.filing_header(entry)
                except TransientSourceError as exc:
                    still.append((entry, exc))
                    continue
                take(entry, header)
            ceiling = max(UNANSWERED_IN_A_ROW, int(UNANSWERED_SHARE * tried))
            if len(still) > ceiling:
                raise TransientSourceError(
                    f"EDGAR left {len(still)} of {tried} filings unanswered on a "
                    f"second read (more than {ceiling}); the last: {still[-1][1]}"
                )
            for entry, exc in still:
                result.unanswered.append(f"{entry.cik}/{entry.accession_no}")
                logger.warning(
                    "EDGAR did not answer for %s on a second read either; passed "
                    "over and recorded: %s",
                    entry.accession_no,
                    exc,
                )
        flush()
    except SourceError:
        flush()  # land what was read before the run ends
        raise
    return touched


def dating_header(row: dict) -> Optional[tuple[date, str, Optional[str]]]:
    """A landed header as :func:`build_intervals` takes it, ``(filing_date,
    accession_no, sic_code)``, or None for a form not public on its filing date
    (:data:`~fafnir.sources.edgar.NOT_PUBLIC_FORMS`), which never dates a code.
    The code is read again from the stored field's text when none was landed
    (:func:`~fafnir.sources.edgar.code_of_landed`)."""
    if not is_public_form(row["form_type"]):
        return None
    return (
        row["filing_date"],
        row["accession_no"],
        code_of_landed(row["sic_code"], row.get("sic_description")),
    )


def build(
    db: Database,
    run,
    result: ClassificationResult,
    *,
    ciks: Optional[set[str]] = None,
    securities: Optional[list[dict]] = None,
) -> None:
    """Step 3 for the securities of ``ciks`` (every security with a CIK when None)."""
    securities = (
        securities if securities is not None else repo.classification_securities(db)
    )
    if ciks is not None:
        securities = [s for s in securities if s["cik"] in ciks]
    result.securities_with_cik += len(securities)
    result.cik_conflicts += sum(1 for s in securities if s["cik_conflict"])
    by_cik: dict[str, list[int]] = {}
    for s in securities:
        by_cik.setdefault(s["cik"], []).append(s["security_id"])
    headers: dict[str, list[tuple]] = {}
    for h in repo.edgar_headers(db, sorted(by_cik)):
        dated = dating_header(h)
        if dated is not None:
            headers.setdefault(h["cik"], []).append(dated)
    ids = [sid for group in by_cik.values() for sid in group]
    firsts = repo.first_trade_dates(db, ids)
    stored = repo.classification_rows(db, ids)
    for cik, sids in sorted(by_cik.items()):
        intervals = build_intervals(headers.get(cik, []))
        result.ciks_built += 1
        for sid in sids:
            wanted = for_security(intervals, firsts.get(sid))
            if not wanted:
                result.securities_without_headers += 1
            if wanted and wanted[0].knowledge_source == "carried_back":
                result.carried_back += 1
            rows = [i.as_row() for i in wanted]
            if rows == stored.get(sid, []):
                result.securities_unchanged += 1
                continue
            repo.replace_classification(db, sid, rows, ingestion_run_id=run.run_id)
            result.securities_changed += 1
            run.rows_inserted += len(rows)


def load_classification(
    db: Database,
    client: Optional[EdgarClient],
    *,
    mode: str,
    from_quarter: Optional[tuple[int, int]] = None,
    to_quarter: Optional[tuple[int, int]] = None,
    days: Optional[Sequence[date]] = None,
    today: Optional[date] = None,
    ciks: Optional[Sequence[str]] = None,
    limit: Optional[int] = None,
    dry_run: bool = False,
) -> ClassificationResult:
    """Run one mode of the loader and return what it did.

    ``backfill``
        Quarters from ``from_quarter`` (default: the quarter after the watermark,
        else 1993Q1) to ``to_quarter`` (default: the last complete quarter before
        ``today``). The watermark advances only over a quarter read whole: not
        with ``ciks`` or a ``limit`` that stopped the run, and never backwards. A
        quarter whose quarterly index is empty is read from its daily indexes
        (``result.quarters_from_days``).
    ``nightly``
        The daily indexes from the day after the watermark (or ``days``) to
        ``today``; with no watermark yet, from the first day of ``today``'s
        quarter, the one the backfill leaves to it. Per CIK, a filing is read when
        the CIK has no header landed for the filing's quarter yet, or it is a report
        (``REPORT_FORMS``) and none of the quarter's is. A weekday with no index is a
        holiday when it is older than ``UNPUBLISHED_DAYS`` before ``today``, and not
        yet published otherwise: the watermark stops before it.
    ``rebuild``
        Step 3 alone, from the landed headers; no request is made.

    Every mode ends with step 3 for the CIKs it landed a header for (all of them
    in ``rebuild``). A dry run fetches what it would and writes nothing at all:
    not a header, an interval, a watermark or a run.

    A header EDGAR does not serve on two reads is passed over (#322): the quarter
    or day still counts as read, and the header is listed in
    ``result.unanswered`` and in the run's ``params``. Each CIK has at most one
    chosen filing a quarter, so a missing header only means a change of code is
    seen at that CIK's next filing. A later run reads it, if EDGAR serves it then,
    only with ``--from``/``--to`` over its quarter; the watermark has moved past
    it. Many unanswered (:func:`_fetch`) still end the run with
    TransientSourceError.
    """
    if mode not in ("backfill", "nightly", "rebuild"):
        raise ValueError(f"not a mode: {mode}")
    if mode != "rebuild" and client is None:
        raise ValueError(f"{mode} reads EDGAR: it needs a client")
    today = today or date.today()
    only = {c.zfill(10) for c in ciks} if ciks else None
    result = ClassificationResult(mode=mode, dry_run=dry_run)
    params: dict = {
        "mode": mode,
        "ciks": sorted(only) if only else None,
        "limit": limit,
    }
    endpoint = ENDPOINT_NIGHTLY if mode == "nightly" else ENDPOINT_BACKFILL
    log = _NoRun() if dry_run else RunLog(db, SOURCE, endpoint, params=params)
    # A real run commits at each landed batch (RunLog.checkpoint) and at its end;
    # a dry run is one transaction, rolled back.
    outer = db.transaction() if dry_run else contextlib.nullcontext()
    try:
        with log as run, outer:
            known, securities = _known_ciks(db)
            if only:
                known &= only
            touched: Optional[set[str]] = set()
            if mode == "backfill":
                touched = _backfill(
                    db,
                    client,
                    run,
                    result,
                    known,
                    from_quarter,
                    to_quarter,
                    today,
                    partial=bool(only) or limit is not None,
                    limit=limit,
                    dry_run=dry_run,
                )
            elif mode == "nightly":
                touched = _nightly(
                    db,
                    client,
                    run,
                    result,
                    known,
                    days,
                    today,
                    partial=bool(only) or limit is not None,
                    limit=limit,
                    dry_run=dry_run,
                )
            else:
                touched = only
            build(db, run, result, ciks=touched, securities=securities)
            result.securities_without_cik = _securities_without_cik(db, securities)
            params["result"] = result.as_dict()
            run.params = params
            if result.index_missing:
                run.checkpoint()  # keep the build: a failing RunLog rolls back
                first, last = result.index_missing[0], result.index_missing[-1]
                raise SourceError(
                    f"EDGAR has no daily index for {len(result.index_missing)} "
                    f"weekdays in a row, {first} to {last}: no longer published as "
                    f"the nightly reads it? The watermark stays before {first}."
                )
            if dry_run:
                raise _DryRun()
    except _DryRun:
        pass
    return result


def _securities_without_cik(db: Database, securities: list[dict]) -> int:
    total = db.fetchval("SELECT count(*) FROM core.security") or 0
    return int(total) - len(securities)


def _backfill(
    db, client, run, result, known, from_q, to_q, today, *, partial, limit, dry_run
) -> set[str]:
    last_complete = quarter_of(today)
    last_complete = (
        (last_complete[0] - 1, 4)
        if last_complete[1] == 1
        else (last_complete[0], last_complete[1] - 1)
    )
    if from_q is None:
        mark = repo.get_watermark(db, SOURCE, ENDPOINT_BACKFILL)
        from_q = next_quarter(quarter_of(mark)) if mark else FIRST_QUARTER
    to_q = to_q or last_complete
    touched: set[str] = set()
    q = from_q
    while q <= to_q and not result.limited:
        try:
            entries = client.quarterly_index(*q)
        except EdgarNotFound as exc:
            raise SourceError(f"EDGAR has no index for {quarter_label(q)}") from exc
        if not entries:
            entries = _quarter_from_days(client, q)
            result.quarters_from_days.append(quarter_label(q))
        chosen = list(choose_per_cik(entries, known).values())
        result.quarters.append(quarter_label(q))
        result.index_filings += len(entries)
        result.chosen += len(chosen)
        run.symbols_requested += len(chosen)
        touched |= _fetch(db, client, run, chosen, result, limit=limit)
        complete = not result.limited and not partial and q <= last_complete
        if complete and not dry_run:
            if _advance(db, ENDPOINT_BACKFILL, quarter_end(q)):
                result.watermark = quarter_end(q)
        run.checkpoint()
        q = next_quarter(q)
    return touched


def _quarter_from_days(client: EdgarClient, q: tuple[int, int]) -> list[IndexEntry]:
    """Every filing of quarter ``q`` from its daily indexes: the stand-in for a
    quarterly index EDGAR serves empty (2012 Q2-Q4). A weekday with no index is a
    holiday. A quarter with no daily index either raises SourceError: the backfill
    stops there rather than pass the quarter over and move its watermark."""
    entries: list[IndexEntry] = []
    day, end = quarter_start(q), quarter_end(q)
    while day <= end:
        if day.weekday() < 5:
            entries.extend(client.daily_index(day) or [])
        day += timedelta(days=1)
    if not entries:
        raise SourceError(
            f"EDGAR's index for {quarter_label(q)} lists no filing, "
            "and neither do its daily indexes"
        )
    logger.warning(
        "EDGAR's quarterly index for %s is empty: read %d filings from its "
        "daily indexes",
        quarter_label(q),
        len(entries),
    )
    return entries


def _advance(db: Database, endpoint: str, day: date) -> bool:
    """Move a watermark to ``day`` if that is forward; never back. A run over an
    earlier quarter or day reads it without unwinding the watermark (a nightly
    that started again from 2012 would read fourteen years of daily indexes)."""
    mark = repo.get_watermark(db, SOURCE, endpoint)
    if mark is not None and day <= mark:
        return False
    repo.set_watermark(db, SOURCE, endpoint, day)
    return True


def _nightly(
    db, client, run, result, known, days, today, *, partial, limit, dry_run
) -> set[str]:
    if not days:
        mark = repo.get_watermark(db, SOURCE, ENDPOINT_NIGHTLY)
        # Without a watermark, ``today`` alone was read: never published at the
        # nightly's hour, so the watermark never started (2026-12-04).
        start = mark + timedelta(days=1) if mark else quarter_start(quarter_of(today))
        days = [start + timedelta(days=n) for n in range((today - start).days + 1)]
    touched: set[str] = set()
    missing: list[date] = []
    for day in days:
        if result.limited:
            break
        if day.weekday() >= 5:
            continue
        entries = client.daily_index(day)
        if entries is None:
            if day >= today - timedelta(days=UNPUBLISHED_DAYS):
                break  # not published yet: a later run reads it
            # A holiday, most likely, but the watermark passes it only with a later
            # day that has an index: if EDGAR stops publishing an index the nightly
            # reads, it waits at the first day missing instead of passing each in
            # turn (2026-12-07 to 12-09, when ``form`` stopped).
            result.days.append(f"{day} (no index)")
            missing.append(day)
            if len(missing) > MISSING_WEEKDAYS:
                result.index_missing = [d.isoformat() for d in missing]
                break  # load_classification fails the run, after its build
            continue
        missing = []
        result.days.append(day.isoformat())
        result.index_filings += len(entries)
        q = quarter_of(day)
        mine = [e for e in entries if e.cik in known]
        held = repo.edgar_quarter_headers(
            db, sorted({e.cik for e in mine}), quarter_start(q), quarter_end(q)
        )
        chosen = []
        for entry in choose_per_cik(mine).values():
            # A quarter holding only headers that never date a code holds none.
            forms = [f for f in held.get(entry.cik, []) if is_public_form(f)] or None
            has_report = any(REPORT_FORMS.match(f) for f in forms or [])
            if forms is None or (entry.is_report and not has_report):
                chosen.append(entry)
        result.chosen += len(chosen)
        run.symbols_requested += len(chosen)
        touched |= _fetch(db, client, run, chosen, result, limit=limit)
        if not result.limited and not partial and not dry_run:
            if _advance(db, ENDPOINT_NIGHTLY, day):
                result.watermark = day
        run.checkpoint()
    return touched


# ---------------------------------------------------------------------------
# The industry map
# ---------------------------------------------------------------------------
@dataclass
class MapFile:
    rows: list[tuple[str, int, str, str]]
    industries: int


_FRENCH_INDUSTRY = re.compile(r"^\s*(\d{1,2})\s+(\S+)\s+(.+?)\s*$")
_FRENCH_RANGE = re.compile(r"^\s*(\d{4})-(\d{4})\b")


def parse_french_siccodes(text: str, *, industries: int = 49) -> MapFile:
    """Read Kenneth French's ``SiccodesNN.txt``: an industry line (number, short
    name, long name) followed by its SIC ranges (``0100-0199 description``).

    Strict, because the format here is as documented in ADR 0028's plan and has
    not been checked against the published file in this build: a line that is
    neither is refused, every industry from 1 to ``industries`` must appear once,
    a range must lie inside 0000-9999 and run upward, and no SIC code may fall in
    two industries. Each range is expanded to its codes.
    """
    rows: dict[str, tuple[int, str]] = {}
    seen: dict[int, str] = {}
    current: Optional[tuple[int, str]] = None
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        span = _FRENCH_RANGE.match(line)
        if span:
            if current is None:
                raise ValueError(f"line {number}: a SIC range before any industry")
            low, high = int(span.group(1)), int(span.group(2))
            if high < low:
                raise ValueError(f"line {number}: range runs downward: {line.strip()}")
            for value in range(low, high + 1):
                code = f"{value:04d}"
                held = rows.get(code)
                if held and held[0] != current[0]:
                    raise ValueError(
                        f"line {number}: SIC {code} is in industry {held[0]} and "
                        f"{current[0]}"
                    )
                rows[code] = current
            continue
        head = _FRENCH_INDUSTRY.match(line)
        if head:
            ff = int(head.group(1))
            if not 1 <= ff <= industries:
                raise ValueError(f"line {number}: industry {ff} is not 1-{industries}")
            if ff in seen:
                raise ValueError(f"line {number}: industry {ff} appears twice")
            seen[ff] = head.group(2)
            current = (ff, head.group(2))
            continue
        raise ValueError(f"line {number} does not read: {line.strip()!r}")
    missing = sorted(set(range(1, industries + 1)) - set(seen))
    if missing:
        raise ValueError(f"industries missing from the file: {missing}")
    out = [(code, ff, name, name) for code, (ff, name) in sorted(rows.items())]
    return MapFile(rows=out, industries=len(seen))


def parse_map_csv(text: str) -> MapFile:
    """A map as CSV with a header ``code,ff49_code,ff49_name,model_industry``:
    the form ``fu`` writes a grouped version in (M4)."""
    reader = csv.DictReader(io.StringIO(text))
    need = {"code", "ff49_code", "ff49_name", "model_industry"}
    if set(reader.fieldnames or []) != need:
        raise ValueError(f"the header must be exactly {sorted(need)}")
    rows: dict[str, tuple[str, int, str, str]] = {}
    for number, row in enumerate(reader, start=2):
        code = (row["code"] or "").strip()
        if not re.fullmatch(r"\d{4}", code):
            raise ValueError(f"row {number}: not a four-digit SIC code: {code!r}")
        if code in rows:
            raise ValueError(f"row {number}: SIC {code} appears twice")
        try:
            ff = int(row["ff49_code"])
        except ValueError:
            raise ValueError(f"row {number}: ff49_code is not a number") from None
        if not 1 <= ff <= 49:
            raise ValueError(f"row {number}: ff49_code {ff} is not 1-49")
        name, industry = row["ff49_name"].strip(), row["model_industry"].strip()
        if not name or not industry:
            raise ValueError(f"row {number}: ff49_name and model_industry are required")
        rows[code] = (code, ff, name, industry)
    return MapFile(
        rows=[rows[c] for c in sorted(rows)],
        industries=len({r[1] for r in rows.values()}),
    )


@dataclass
class MapLoadResult:
    map_version: str
    provenance: str
    codes: int
    industries: int
    source_sha256: str
    already_loaded: bool
    dry_run: bool

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def load_map(
    db: Database,
    *,
    content: bytes,
    source_file: str,
    map_version: str,
    file_format: str,
    provenance: str,
    description: str = "",
    dry_run: bool = False,
) -> MapLoadResult:
    """Store a map version from a file. A version is immutable: loading the same
    file under its version again does nothing, and any other file under it is
    refused (``ValueError``)."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,62}", map_version):
        raise ValueError(f"not a map version name: {map_version!r} (e.g. ff49-v1)")
    if provenance not in ("published", "grouped", "draft"):
        raise ValueError(f"not a provenance: {provenance}")
    text = content.decode("utf-8-sig", errors="strict")
    if file_format == "french":
        parsed = parse_french_siccodes(text)
    elif file_format == "csv":
        parsed = parse_map_csv(text)
    else:
        raise ValueError(f"not a map file format: {file_format}")
    digest = hashlib.sha256(content).hexdigest()
    held = repo.industry_map_version(db, map_version)
    if held is not None:
        if held["source_sha256"] != digest:
            raise ValueError(
                f"map version {map_version} is loaded from another file "
                f"(sha256 {held['source_sha256'][:12]}...): a version never changes; "
                "load the new file as a new version"
            )
        return MapLoadResult(
            map_version,
            held["provenance"],
            held["codes"],
            parsed.industries,
            digest,
            True,
            dry_run,
        )
    result = MapLoadResult(
        map_version,
        provenance,
        len(parsed.rows),
        parsed.industries,
        digest,
        False,
        dry_run,
    )
    try:
        with db.transaction():
            repo.write_industry_map(
                db,
                map_version=map_version,
                provenance=provenance,
                source_file=source_file,
                source_sha256=digest,
                description=description,
                rows=parsed.rows,
                ingestion_run_id=None,
            )
            if dry_run:
                raise _DryRun()
    except _DryRun:
        pass
    return result
