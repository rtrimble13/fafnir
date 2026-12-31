"""
What the followed funds held, from SEC Form N-PORT (ADR 0045, migration 0076).

One quarter of EDGAR filings at a time, for the funds listed in
``ref.holdings_fund``:

1. The quarter's form index gives every N-PORT filing of those funds' trusts. The
   index names the trust, not the fund, so each filing's header is read and landed
   (``landing.nport_filing``): its series, its classes and their tickers, and when
   the SEC accepted it.
2. Each fund's link to its SEC series is rebuilt from the landed headers
   (``core.fund_identity``): the class whose ticker is the one the fund traded under
   on the filing date, under the fund's own CIK. A filer with no series is its CIK.
   Nothing is matched by name; a fund with no link is reported.
3. The filings of the linked funds have their report read, landed compressed, and
   written to ``core.fund_report`` and ``core.fund_holding``, each position resolved
   to a security by CUSIP or ISIN. A position that resolves to none is kept.
4. Every position's issuer is set (``repo.refresh_issuers``): the CIK of its
   security, else the one its LEI or its CUSIP's issuer part belongs to, so that a
   company's share classes and its bonds add up across funds and with stocks held
   directly.

A filing never changes once accepted (an amendment is a filing of its own), so a
header or report already landed is not read again: running a quarter twice does
nothing the second time, and a run that stopped goes on where it was.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional, Sequence

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.ingest.classification import (
    _DryRun,
    _NoRun,
    quarter_end,
    quarter_start,
)
from fafnir.ingest.runlog import RunLog
from fafnir.ingest.vendor_link import isin_cusip, ticker_key
from fafnir.logging_config import get_logger
from fafnir.sources.base import SourceError, TransientSourceError
from fafnir.sources.edgar import EdgarClient, EdgarNotFound, IndexEntry
from fafnir.sources.nport import (
    DOCUMENT,
    NportHolding,
    is_nport,
    parse_nport,
    parse_nport_header,
)

logger = get_logger("ingest.holdings")

SOURCE = "edgar"
ENDPOINT = "nport"

#: Public N-PORT filings start here: the first reports were due for the quarter
#: ending 2019-09-30.
FIRST_QUARTER = (2019, 4)

#: Headers landed between commits.
BATCH = 100
#: Filings EDGAR leaves unanswered in a row before the run ends: EDGAR is down.
UNANSWERED_IN_A_ROW = 10

#: Derivatives. The CUSIP a filer gives one is the contract's, or at worst the
#: underlying's: read as a holding it would count a swap on a share as the share.
DERIVATIVES = frozenset({"DCO", "DCR", "DE", "DFE", "DIR", "DO"})

#: A fund with at least this share of net assets in US common stock is a US-equity
#: fund to the trial, and VM-B5 needs this much of one resolved.
US_EQUITY_MIN = Decimal(80)
COVERED_MIN = Decimal(95)


@dataclass
class HoldingsResult:
    quarter: Optional[str]
    dry_run: bool
    funds: int = 0
    trusts: int = 0
    index_filings: int = 0
    headers_landed: int = 0
    headers_already_landed: int = 0
    documents_landed: int = 0
    reports_written: int = 0
    reports_already_loaded: int = 0
    holdings_written: int = 0
    issuer_links: int = 0
    unlinked: list[str] = field(default_factory=list)
    without_cik: list[str] = field(default_factory=list)
    unanswered: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    trial: Optional[dict] = None

    def as_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# The identity map
# ---------------------------------------------------------------------------
def fund_key(cik: str, series_id: Optional[str]) -> str:
    return series_id or f"cik:{cik}"


def tickers_on(periods: Sequence[dict], symbol: str, day: date) -> set[str]:
    """The tickers a security traded under on ``day`` (:func:`ticker_key`
    spelling); its ``symbol`` when no period covers the day."""
    found = {
        ticker_key(p["symbol"])
        for p in periods
        if p["valid_from"] <= day and (p["valid_to"] is None or p["valid_to"] >= day)
    }
    return found or {ticker_key(symbol)}


def build_identity(
    headers: Sequence[dict],
    *,
    cik: str,
    symbol: str,
    periods: Sequence[dict],
    sole_fund_of_cik: bool,
) -> list[dict]:
    """A fund's links to the SEC, from the landed headers of its trust.

    ``headers`` are those filed under ``cik``, in filing order. A header links the
    fund when exactly one of its classes has the fund's ticker of that day, or when
    it names no series and the fund is the only followed one of the CIK. A header
    that says neither changes nothing. A different link closes the one before on
    the day before its filing date; of two on one day the later filing stands.
    """
    out: list[dict] = []
    for h in headers:
        if h["cik"] != cik:
            continue
        if h["series_id"] is None:
            if not sole_fund_of_cik:
                continue
            class_id, method = None, "cik"
        else:
            mine = tickers_on(periods, symbol, h["filing_date"])
            hits = {
                c["class_id"]
                for c in h["classes"]
                if c.get("ticker") and ticker_key(c["ticker"]) in mine
            }
            if len(hits) != 1:
                continue
            class_id, method = hits.pop(), "class_ticker"
        link = {
            "valid_from": h["filing_date"],
            "valid_to": None,
            "fund_key": fund_key(cik, h["series_id"]),
            "cik": cik,
            "series_id": h["series_id"],
            "class_id": class_id,
            "match_method": method,
            "source_ref": h["accession_no"],
        }
        if out:
            last = out[-1]
            if (last["fund_key"], last["class_id"]) == (link["fund_key"], class_id):
                continue
            if last["valid_from"] == link["valid_from"]:
                out.pop()
            else:
                last["valid_to"] = link["valid_from"] - timedelta(days=1)
        out.append(link)
    return out


def _link_on(links: Sequence[dict], day: date) -> Optional[dict]:
    for link in links:
        if link["valid_from"] <= day and (
            link["valid_to"] is None or link["valid_to"] >= day
        ):
            return link
    return None


# ---------------------------------------------------------------------------
# Positions to securities
# ---------------------------------------------------------------------------
def _settle(candidates: Sequence[dict], day: date) -> tuple[Optional[int], bool]:
    """``(security_id, several)``: the one candidate, or the one of several that
    was trading on ``day``."""
    ids = {c["security_id"] for c in candidates}
    if len(ids) == 1:
        return ids.pop(), False
    trading = {
        c["security_id"]
        for c in candidates
        if c["first_trade_date"] is not None
        and c["first_trade_date"] <= day <= c["last_trade_date"]
    }
    if len(trading) == 1:
        return trading.pop(), False
    return None, bool(ids)


def resolve_holdings(
    db: Database, holdings: Sequence[NportHolding], report_date: date
) -> list[dict]:
    """Each position as a ``core.fund_holding`` row: its fields, ``security_id``
    and ``resolution``. CUSIP first, then ISIN, then the CUSIPs Sharadar lists; a US
    or Canadian ISIN supplies the CUSIP where the filing leaves it out."""

    def cusip_of(h: NportHolding) -> Optional[str]:
        return h.cusip or isin_cusip(h.isin)

    direct = [h for h in holdings if h.asset_category not in DERIVATIVES]
    found = repo.holding_candidates(
        db,
        cusips=sorted({c for h in direct if (c := cusip_of(h))}),
        isins=sorted({h.isin for h in direct if h.isin}),
    )
    rows = []
    for h in holdings:
        security_id, resolution = None, "none"
        if h.asset_category not in DERIVATIVES:
            cusip = cusip_of(h)
            for how, value in (
                ("cusip", cusip),
                ("isin", h.isin),
                ("vendor_cusip", cusip),
            ):
                security_id, several = _settle(
                    found.get((how, value), ()) if value else (), report_date
                )
                if security_id is not None:
                    resolution = how
                    break
                if several:
                    resolution = "ambiguous"
        rows.append({**vars(h), "security_id": security_id, "resolution": resolution})
    return rows


# ---------------------------------------------------------------------------
# The load
# ---------------------------------------------------------------------------
def _followed(db: Database, only: Optional[Sequence[int]]) -> tuple[list, list]:
    """The funds that file N-PORT (those of ``only`` when given), and all of them."""
    every = [f for f in repo.holdings_funds(db) if f["files_nport"]]
    if only is None:
        return every, every
    return [f for f in every if f["security_id"] in set(only)], every


def _read_headers(
    db: Database, client: EdgarClient, run, result: HoldingsResult, entries
) -> None:
    held = {
        f["accession_no"]
        for f in repo.nport_filings(db, accessions=[e.accession_no for e in entries])
    }
    in_a_row = 0
    for n, entry in enumerate(entries, start=1):
        if entry.accession_no in held:
            result.headers_already_landed += 1
            continue
        try:
            header = parse_nport_header(client.header_text(entry))
        except TransientSourceError as exc:
            in_a_row += 1
            result.unanswered.append(entry.accession_no)
            logger.warning("EDGAR did not answer for %s: %s", entry.accession_no, exc)
            if in_a_row >= UNANSWERED_IN_A_ROW:
                raise TransientSourceError(
                    f"EDGAR left {in_a_row} filings in a row unanswered; the last: "
                    f"{exc}"
                ) from exc
            continue
        except SourceError as exc:
            in_a_row = 0
            _refuse(run, result, entry.accession_no, exc)
            continue
        in_a_row = 0
        landed = repo.land_nport_header(
            db,
            {
                "accession_no": entry.accession_no,
                "cik": entry.cik,
                "form_type": entry.form_type.strip().upper(),
                "filing_date": entry.filing_date,
                "path": entry.path,
                "accepted_at": header.accepted_at,
                "period_end": header.period_end,
                "series_id": header.series_id,
                "series_name": header.series_name,
                "classes": [c.as_dict() for c in header.classes],
            },
            ingestion_run_id=run.run_id,
        )
        result.headers_landed += landed
        run.rows_inserted += landed
        if n % BATCH == 0:
            run.bytes_downloaded = client.bytes_downloaded
            run.checkpoint()
    run.bytes_downloaded = client.bytes_downloaded
    run.checkpoint()


def _refuse(run, result: HoldingsResult, accession_no: str, exc: Exception) -> None:
    result.refused.append(f"{accession_no}: {exc}")
    run.rows_quarantined += 1
    logger.warning("N-PORT filing %s not loaded: %s", accession_no, exc)


def _build_identities(
    db: Database, run, result: HoldingsResult, funds, every
) -> dict[int, list[dict]]:
    per_cik: dict[str, int] = {}
    for f in every:
        if f["cik"]:
            per_cik[f["cik"]] = per_cik.get(f["cik"], 0) + 1
    by_cik: dict[str, list[dict]] = {}
    for h in repo.nport_filings(db, ciks=sorted({f["cik"] for f in funds if f["cik"]})):
        by_cik.setdefault(h["cik"], []).append(h)
    links = {}
    for f in funds:
        if not f["cik"]:
            result.without_cik.append(f["symbol"])
            continue
        sid = f["security_id"]
        wanted = build_identity(
            by_cik.get(f["cik"], []),
            cik=f["cik"],
            symbol=f["symbol"],
            periods=repo.symbol_periods(db, sid),
            sole_fund_of_cik=per_cik[f["cik"]] == 1,
        )
        if not wanted:
            result.unlinked.append(f["symbol"])
        links[sid] = wanted
        stored = [
            {k: v for k, v in r.items() if k != "security_id"}
            for r in repo.fund_identity_rows(db, sid)
        ]
        if stored != wanted:
            with db.transaction():
                repo.replace_fund_identity(db, sid, wanted, ingestion_run_id=run.run_id)
    return links


def _write_report(db: Database, run, result, filing: dict, document: bytes) -> None:
    """Parse a report, resolve it and write it. Raises SourceError when it does not
    read, or is not the fund its header names."""
    report = parse_nport(document)
    if report.series_id != filing["series_id"] and (
        report.series_id and filing["series_id"]
    ):
        raise SourceError(
            f"the report is for {report.series_id}, its header for "
            f"{filing['series_id']}"
        )
    if not report.holdings:
        raise SourceError("the report lists no position")
    rows = resolve_holdings(db, report.holdings, report.report_date)
    repo.replace_fund_report(
        db,
        {
            "accession_no": filing["accession_no"],
            "fund_key": fund_key(filing["cik"], filing["series_id"]),
            "cik": filing["cik"],
            "series_id": filing["series_id"],
            "series_name": filing["series_name"] or report.series_name,
            "report_date": report.report_date,
            "fiscal_year_end": report.fiscal_year_end,
            "is_amendment": filing["form_type"].endswith("/A"),
            "filing_date": filing["filing_date"],
            "accepted_at": filing["accepted_at"],
            "total_assets": report.total_assets,
            "total_liabilities": report.total_liabilities,
            "net_assets": report.net_assets,
            "positions": len(rows),
        },
        rows,
        ingestion_run_id=run.run_id,
    )
    result.reports_written += 1
    result.holdings_written += len(rows)
    run.rows_inserted += 1 + len(rows)


def _load_reports(
    db: Database,
    client: EdgarClient,
    run,
    result: HoldingsResult,
    links: dict[int, list[dict]],
    q: tuple[int, int],
) -> None:
    wanted = [
        f
        for f in repo.nport_filings(
            db, ciks=sorted({i["cik"] for group in links.values() for i in group})
        )
        if quarter_start(q) <= f["filing_date"] <= quarter_end(q)
        and any(
            link and link["fund_key"] == fund_key(f["cik"], f["series_id"])
            for link in (_link_on(g, f["filing_date"]) for g in links.values())
        )
    ]
    loaded = repo.loaded_fund_reports(db, [f["accession_no"] for f in wanted])
    for f in wanted:
        accession = f["accession_no"]
        if accession in loaded:
            result.reports_already_loaded += 1
            continue
        entry = IndexEntry(f["form_type"], "", f["cik"], f["filing_date"], f["path"])
        try:
            if f["has_document"]:
                document = gzip.decompress(repo.nport_document(db, accession))
            else:
                document = client.filing_document(entry, DOCUMENT)
        except TransientSourceError as exc:
            result.unanswered.append(accession)
            logger.warning("EDGAR did not answer for %s: %s", accession, exc)
            continue
        except EdgarNotFound as exc:
            _refuse(run, result, accession, exc)
            continue
        # Landed before it is parsed: a report the parser refuses is there for the
        # corrected parser to read (--rebuild).
        if not f["has_document"]:
            repo.land_nport_document(
                db,
                accession,
                compressed=gzip.compress(document, mtime=0),
                size=len(document),
                sha256=hashlib.sha256(document).hexdigest(),
            )
            result.documents_landed += 1
        try:
            with db.transaction():
                _write_report(db, run, result, f, document)
        except SourceError as exc:
            _refuse(run, result, accession, exc)
        run.bytes_downloaded = client.bytes_downloaded
        run.checkpoint()


def _set_issuers(db: Database, run, result: HoldingsResult) -> None:
    with db.transaction():
        done = repo.refresh_issuers(db, ingestion_run_id=run.run_id)
    result.issuer_links = done["issuer_links"]


def quarter_label(q: tuple[int, int]) -> str:
    return f"{q[0]}Q{q[1]}"


def load_holdings(
    db: Database,
    client: EdgarClient,
    quarter: tuple[int, int],
    *,
    security_ids: Optional[Sequence[int]] = None,
    dry_run: bool = False,
) -> HoldingsResult:
    """Load the reports the followed funds filed in ``quarter``.

    ``security_ids`` limits it to some of them. A filing EDGAR does not answer for
    is listed in ``unanswered`` and read by the next run of the quarter; many in a
    row end the run with TransientSourceError. A report that does not read is
    ``refused``, with its document landed. A dry run reads everything and writes
    nothing: the same work in one transaction, rolled back.
    """
    if quarter < FIRST_QUARTER:
        raise ValueError(
            f"public N-PORT filings start in {quarter_label(FIRST_QUARTER)}"
        )
    result = HoldingsResult(quarter_label(quarter), dry_run)
    params: dict = {"quarter": result.quarter, "security_ids": security_ids}
    log = _NoRun() if dry_run else RunLog(db, SOURCE, ENDPOINT, params=params)
    outer = db.transaction() if dry_run else contextlib.nullcontext()
    funds, every = _followed(db, security_ids)
    if not funds:
        raise ValueError(
            "no fund to load: list them with `fafnir holdings funds add`"
            if not every
            else "none of the funds named is followed, or files N-PORT"
        )
    try:
        with log as run, outer:
            ciks = {f["cik"] for f in funds if f["cik"]}
            result.funds, result.trusts = len(funds), len(ciks)
            try:
                index = client.quarterly_index(*quarter)
            except EdgarNotFound as exc:
                raise SourceError(f"EDGAR has no index for {result.quarter}") from exc
            entries = sorted(
                {
                    e.accession_no: e
                    for e in index
                    if e.cik in ciks and is_nport(e.form_type)
                }.values(),
                key=lambda e: (e.cik, e.filing_date, e.accession_no),
            )
            result.index_filings = len(entries)
            run.symbols_requested = len(funds)
            _read_headers(db, client, run, result, entries)
            links = _build_identities(db, run, result, funds, every)
            _load_reports(db, client, run, result, links, quarter)
            _set_issuers(db, run, result)
            result.trial = trial(db, quarter, security_ids=security_ids)
            params["result"] = {
                k: v for k, v in result.as_dict().items() if k != "trial"
            }
            run.params = params
            if dry_run:
                raise _DryRun()
    except _DryRun:
        pass
    return result


def rebuild_holdings(db: Database, *, dry_run: bool = False) -> HoldingsResult:
    """Write every report again from its landed document: after a parser or
    resolution change, or a correction of the security master. Reads nothing from
    EDGAR. The links are rebuilt from the landed headers first."""
    result = HoldingsResult(None, dry_run)
    params: dict = {"mode": "rebuild"}
    log = _NoRun() if dry_run else RunLog(db, SOURCE, ENDPOINT, params=params)
    outer = db.transaction() if dry_run else contextlib.nullcontext()
    try:
        with log as run, outer:
            funds, every = _followed(db, None)
            result.funds = len(funds)
            _build_identities(db, run, result, funds, every)
            for f in repo.nport_filings(db, with_document=True):
                document = gzip.decompress(repo.nport_document(db, f["accession_no"]))
                try:
                    with db.transaction():
                        _write_report(db, run, result, f, document)
                except SourceError as exc:
                    _refuse(run, result, f["accession_no"], exc)
                run.checkpoint()
            _set_issuers(db, run, result)
            params["result"] = result.as_dict()
            run.params = params
            if dry_run:
                raise _DryRun()
    except _DryRun:
        pass
    return result


# ---------------------------------------------------------------------------
# The trial's report
# ---------------------------------------------------------------------------
def trial(
    db: Database,
    quarter: tuple[int, int],
    *,
    security_ids: Optional[Sequence[int]] = None,
) -> dict:
    """What a quarter's load gave each followed fund, measured from what is stored
    (ADR 0045 §7). ``status`` is ``loaded``, ``no_filing`` (linked, nothing filed in
    the quarter), ``unlinked``, or ``exception`` (files no N-PORT)."""
    reports: dict[str, dict] = {}
    for r in repo.fund_reports_filed(db, quarter_start(quarter), quarter_end(quarter)):
        held = reports.get(r["fund_key"])
        # The latest report date, as its last filing states it.
        if held is None or (r["report_date"], r["accepted_at"]) >= (
            held["report_date"],
            held["accepted_at"],
        ):
            reports[r["fund_key"]] = r
    funds = []
    for f in repo.holdings_funds(db):
        if security_ids is not None and f["security_id"] not in set(security_ids):
            continue
        row = {
            "security_id": f["security_id"],
            "symbol": f["symbol"],
            "purpose": f["purpose"],
            "note": f["note"],
        }
        links = repo.fund_identity_rows(db, f["security_id"])
        report = next(
            (
                reports[link["fund_key"]]
                for link in reversed(links)
                if link["fund_key"] in reports
            ),
            None,
        )
        if not f["files_nport"]:
            row["status"] = "exception"
        elif report is not None:
            row["status"] = "loaded"
            row.update(report)
            row["days_to_public"] = (
                report["accepted_at"].date() - report["report_date"]
            ).days
            row["us_equity_fund"] = report["us_equity_weight"] >= US_EQUITY_MIN
            row["covered"] = report["weight_resolved"] >= COVERED_MIN
        else:
            row["status"] = "no_filing" if links else "unlinked"
        funds.append(row)
    loaded = [f for f in funds if f["status"] == "loaded"]
    equity = [f for f in loaded if f["us_equity_fund"]]
    return {
        "quarter": quarter_label(quarter),
        "funds": funds,
        "linked": sum(f["status"] in ("loaded", "no_filing") for f in funds),
        "loaded": len(loaded),
        "unlinked": sum(f["status"] == "unlinked" for f in funds),
        "exceptions": sum(f["status"] == "exception" for f in funds),
        "us_equity_funds": len(equity),
        "us_equity_covered": sum(f["covered"] for f in equity),
        "covered_min_pct": COVERED_MIN,
        "size": repo.fund_store_size(db),
    }
