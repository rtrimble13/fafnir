"""
SEC EDGAR: form indexes and filing headers, for the SIC code history (ADR 0028).

Four kinds of read, all public files under ``https://www.sec.gov/Archives/edgar/``:

``full-index/YYYY/QTRn/form.gz``
    Every filing of a quarter, by form type: form, company, CIK, filing date and
    the path of the full submission. The gzip of ``form.idx`` (5.7 MB against
    57 MB for 2024 Q1, measured 2026-12-03).
``daily-index/YYYY/QTRn/form.YYYYMMDD.idx``
    The same for one day, the date written ``YYYYMMDD``. Absent for a day EDGAR
    did not open, and for one not yet published.
``data/<cik>/<accession>.txt``
    A full submission. Only its SGML header is wanted, which ends within the
    first few kilobytes: the client asks for a byte range and stops reading at
    the header's end tag either way, so a server that ignores the range costs a
    connection closed early, not the file.
``data/<cik>/<accession without dashes>/<name>``
    One document of a submission, whole: a fund's N-PORT report (ADR 0045,
    :mod:`fafnir.sources.nport`).

A header names one or more parties (``FILER``, ``SUBJECT COMPANY``, ``FILED BY``,
``REPORTING-OWNER``), each a ``COMPANY DATA`` block with its own CIK and, for a
company, its ``STANDARD INDUSTRIAL CLASSIFICATION``. The code read is the one in
the block of the CIK the index listed the filing under, never the first block's:
a Form 144 lists the issuer, and its header carries the issuer's code beside an
individual who has none. Two layouts, both seen on 2026-12-03:

``bracketed``   ``STANDARD INDUSTRIAL CLASSIFICATION:  ELECTRONIC COMPUTERS [3571]``
``legacy``      ``STANDARD INDUSTRIAL CLASSIFICATION:  3571`` (1994 headers)

Headers of mid-2000 write the bracketed code with its ``]`` on the next line
(``STANDARD INDUSTRIAL CLASSIFICATION:\t [6022`` then ``]\t\tIRS NUMBER:``): an
open bracket ending the field reads as bracketed too (16,118 headers of 2000 were
landed with no code before 3.35.0; the build reads their code from the stored
description, :func:`code_of_landed`).

FAIR ACCESS. The SEC asks automated clients to declare who they are in the
User-Agent (a name and a contact address) and to stay under ten requests a second.
The client refuses to start without a User-Agent and throttles to ``rate_per_sec``
(8 by default). A 429 or a 5xx is retried with backoff, honouring Retry-After.

Nothing here imports the warehouse (ADR 0017).
"""

from __future__ import annotations

import gzip
import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

import requests

from fafnir.logging_config import get_logger
from fafnir.sources.base import (
    MAX_RETRY_AFTER_SECONDS,
    RateLimiter,
    SourceError,
    TransientSourceError,
)

logger = get_logger("sources.edgar")

BASE_URL = "https://www.sec.gov/Archives/edgar"
#: The SEC's stated ceiling is 10 a second; the default keeps under it.
DEFAULT_RATE_PER_SEC = 8
MAX_RATE_PER_SEC = 10
#: Bytes of a submission read at most, looking for the header's end tag. Headers
#: of filings with many parties run longer than the usual 2-4 kB.
HEADER_READ_LIMIT = 64 * 1024
_HEADER_END = re.compile(rb"</(?:SEC|IMS)-HEADER>", re.IGNORECASE)

#: The forms that make a filing the quarter's choice (ADR 0028 §1, amended by ADR
#: 0030): the reports that state a company's SEC filer status. A domestic filer's
#: annual and quarterly reports and their variants (10-K405, 10-KSB, 10-QSB, 10-KT,
#: /A), and a foreign private issuer's 20-F, 40-F and 6-K. Preferring the foreign
#: forms too means a foreign filer's quarter lands one of its own reports, not
#: whatever it happened to file first (a schedule, a registration), so the filer
#: status fu reads from the landed forms is dated by a filing that states it.
REPORT_FORMS = re.compile(r"^(10-?[KQ]|20-F|40-F|6-K)")

#: Forms whose filing date is not the day they became public, so they never date a
#: code (M0b review, 2026-12-11). SEC correspondence (``UPLOAD``, ``CORRESP``) is
#: released months later, and its header gives the company's details as of the
#: release: Petra Acquisition's UPLOAD dated 2021-10-25 already names it Revelation
#: Biosciences, a name taken 2022-01-11. A draft registration statement (``DRS``,
#: ``DRS/A``) and the letters about one (``DRSLTR``) are confidential when filed and
#: made public later. They are never chosen to read, and the build passes over any
#: landed before 3.35.0.
NOT_PUBLIC_FORMS = re.compile(r"^(UPLOAD|CORRESP|DRS(/A)?|DRSLTR)$")


def is_public_form(form_type: str) -> bool:
    """Whether a filing of ``form_type`` was public on its filing date."""
    return not NOT_PUBLIC_FORMS.match(form_type.strip().upper())


#: The index files a day or quarter is read from, in order. Each lists the same
#: filings, sorted another way. From 2026-12-07 EDGAR's daily indexes are
#: published as ``company`` only (``form``, ``master`` and ``crawler`` stop at
#: 2026-12-04; ``company.20261204.idx`` and ``form.20261204.idx`` list the same
#: 3,637 filings), and a missing ``form`` read as a holiday passed three days.
INDEX_NAMES = ("form", "company")

#: How EDGAR's archive answers for a file it does not hold: a 403 carrying its
#: storage's own "AccessDenied" error document, not a 404 (seen 2026-12-04 for a
#: holiday's daily index and for one not yet published). A client the SEC refuses
#: gets the SEC's HTML page instead, which stays an error.
_MISSING_OBJECT = b"<Code>AccessDenied</Code>"


class EdgarNotFound(SourceError):
    """The file is not on EDGAR: a day with no index, a withdrawn filing. A 404, or
    the archive's 403 for a file it does not hold (``_MISSING_OBJECT``)."""


@dataclass(frozen=True)
class IndexEntry:
    """One filing as a form index lists it."""

    form_type: str
    company: str
    cik: str  # ten digits, zero-padded
    filing_date: date
    path: str  # edgar/data/<cik>/<accession>.txt

    @property
    def accession_no(self) -> str:
        return accession_from_path(self.path)

    @property
    def is_report(self) -> bool:
        return bool(REPORT_FORMS.match(self.form_type))

    @property
    def is_public(self) -> bool:
        return is_public_form(self.form_type)


@dataclass(frozen=True)
class ParsedHeader:
    """What a header says about one CIK's industry."""

    sic_code: Optional[str]  # four digits, or None
    sic_description: Optional[str]
    layout: str  # bracketed | legacy | none
    cik_found: bool  # a COMPANY DATA block carried the CIK asked about


def pad_cik(value: str | int) -> str:
    """A CIK as ten digits, zero-padded; refuses anything else."""
    text = str(value).strip()
    if not text.isdigit() or len(text) > 10:
        raise ValueError(f"not a CIK: {value!r}")
    return text.zfill(10)


_ACCESSION = re.compile(r"(\d{10}-\d{2}-\d{6})\.txt$")


def accession_from_path(path: str) -> str:
    """``edgar/data/40545/0000040545-94-000003.txt`` -> ``0000040545-94-000003``."""
    match = _ACCESSION.search(path.strip())
    if not match:
        raise ValueError(f"no accession number in {path!r}")
    return match.group(1)


def _index_date(text: str) -> date:
    text = text.strip()
    fmt = "%Y%m%d" if len(text) == 8 else "%Y-%m-%d"
    return datetime.strptime(text, fmt).date()


def parse_form_index(text: str) -> list[IndexEntry]:
    """Read a quarterly or daily ``form.idx``, or a ``company.idx``.

    Lines after the dashed rule are fixed-width, but the columns move between
    the quarterly and daily files and a form type can hold a space (``SC 13D``),
    so a line is read from the right: path, date, CIK; what is left is the form
    type and the company. In a ``form.idx`` two or more spaces separate them. A
    ``company.idx`` (its column line starts with ``Company Name``) puts the company
    first, padded to the column its ``Form Type`` heading starts at: the form type
    is read from that column, since a company name may hold any spacing.

    Raises :class:`SourceError` when the text has no dashed rule, or a line does
    not read: an index that does not parse is not read partly.
    """
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.startswith("-----"))
    except StopIteration:
        raise SourceError("not an EDGAR form index: no dashed rule") from None
    form_column = _company_form_column(lines[:start])
    entries: list[IndexEntry] = []
    for number, line in enumerate(lines[start + 1 :], start=start + 2):
        if not line.strip():
            continue
        tokens = line.split()
        if len(tokens) < 4 or not tokens[-3].isdigit():
            raise SourceError(f"form index line {number} does not read: {line!r}")
        path, when, cik = tokens[-1], tokens[-2], tokens[-3]
        head = line[: line.rindex(path)]
        head = head[: head.rstrip().rindex(when)]
        head = head[: head.rstrip().rindex(cik)].rstrip()
        if form_column is not None:
            company, form = head[:form_column].strip(), head[form_column:].strip()
            if not form or not company or head[form_column - 1] != " ":
                raise SourceError(
                    f"company index line {number} does not read: {line!r}"
                )
        else:
            parts = re.split(r"\s{2,}", head.strip(), maxsplit=1)
            form = parts[0].strip()
            company = parts[1].strip() if len(parts) > 1 else ""
        try:
            entries.append(
                IndexEntry(
                    form_type=form,
                    company=company,
                    cik=pad_cik(cik),
                    filing_date=_index_date(when),
                    path=path,
                )
            )
        except ValueError as exc:
            raise SourceError(f"form index line {number}: {exc}") from None
    return entries


def _company_form_column(head: list[str]) -> Optional[int]:
    """In a ``company.idx``, the column its form types start at (that of the
    ``Form Type`` heading on the line starting ``Company Name``); None in a
    ``form.idx``."""
    for line in head:
        if line.startswith("Company Name") and "Form Type" in line:
            return line.index("Form Type")
    return None


def choose_per_cik(
    entries: list[IndexEntry], ciks: Optional[set[str]] = None
) -> dict[str, IndexEntry]:
    """The quarter's choice per CIK (ADR 0028 §1; ADR 0030): the first report of
    the quarter (:data:`REPORT_FORMS`: the 10-K and 10-Q family, 20-F, 40-F, 6-K),
    else the first filing of any form. "First" is the
    earliest filing date, then the lowest accession number, so the choice does
    not depend on the order of the index. ``ciks`` limits the CIKs considered.
    A form not public on its filing date (:data:`NOT_PUBLIC_FORMS`) is never
    chosen: a quarter with only those has no choice."""
    best: dict[str, IndexEntry] = {}
    for entry in entries:
        if ciks is not None and entry.cik not in ciks:
            continue
        if not entry.is_public:
            continue
        held = best.get(entry.cik)
        if held is None or _rank(entry) < _rank(held):
            best[entry.cik] = entry
    return best


def _rank(entry: IndexEntry) -> tuple:
    return (not entry.is_report, entry.filing_date, entry.accession_no)


_BLOCK = re.compile(r"COMPANY DATA:", re.IGNORECASE)
_CIK_LINE = re.compile(r"CENTRAL INDEX KEY:\s*(\d{1,10})", re.IGNORECASE)
_SIC_LINE = re.compile(r"STANDARD INDUSTRIAL CLASSIFICATION:[ \t]*([^\r\n]*)", re.I)
_BRACKETED = re.compile(r"\[\s*(\d{1,4})\s*\]")
#: The bracket left open at the field's end: its ``]`` is on the next line (2000).
_OPEN_BRACKET = re.compile(r"\[\s*(\d{1,4})\s*$")


def parse_sic_value(value: str) -> tuple[Optional[str], Optional[str], str]:
    """``(code, description, layout)`` from the classification field's text.

    ``DESCRIPTION [nnnn]`` is bracketed, and so is a field ending in an open
    bracket (``[nnnn``, its ``]`` on the next line); a field of the code alone is
    legacy. A code of fewer than four digits is zero-padded (``[100]`` is 0100).
    0000 is not a classification and reads as none, as does a field with no code.
    """
    text = value.strip()
    match = _BRACKETED.search(text) or _OPEN_BRACKET.search(text)
    if match:
        code = match.group(1).zfill(4)
        description = text[: match.start()].strip() or None
        layout = "bracketed"
    elif re.fullmatch(r"\d{1,4}", text):
        code, description, layout = text.zfill(4), None, "legacy"
    else:
        return None, text or None, "none"
    if code == "0000":
        return None, description, "none"
    return code, description, layout


def code_of_landed(
    sic_code: Optional[str], sic_description: Optional[str]
) -> Optional[str]:
    """The code of a landed header: its ``sic_code``, else the code the field's
    text stored as ``sic_description`` reads as now. A header landed with no code
    keeps the field's text, so one the parser of its day missed (the open bracket
    of 2000) is read again without fetching it."""
    if sic_code:
        return sic_code
    return parse_sic_value(sic_description or "")[0]


def parse_header(text: str, cik: str) -> ParsedHeader:
    """The SIC code a filing header gives ``cik``.

    The header is split into its ``COMPANY DATA`` blocks; the block whose
    ``CENTRAL INDEX KEY`` is ``cik`` is read. A header with no such block (an
    individual's filing, or a CIK the header does not name) gives nothing:
    ``cik_found`` False, layout ``none``.
    """
    wanted = int(pad_cik(cik))
    end = re.search(r"</(?:SEC|IMS)-HEADER>", text, re.IGNORECASE)
    header = text[: end.start()] if end else text
    starts = [m.start() for m in _BLOCK.finditer(header)]
    blocks = (
        [header[a:b] for a, b in zip(starts, starts[1:] + [len(header)])]
        if starts
        else [header]
    )
    for block in blocks:
        found = _CIK_LINE.search(block)
        if not found or int(found.group(1)) != wanted:
            continue
        sic = _SIC_LINE.search(block)
        if not sic:
            return ParsedHeader(None, None, "none", True)
        code, description, layout = parse_sic_value(sic.group(1))
        return ParsedHeader(code, description, layout, True)
    return ParsedHeader(None, None, "none", False)


class EdgarClient:
    """Throttled, retrying reads of EDGAR's public files."""

    name = "edgar"

    def __init__(
        self,
        user_agent: str,
        *,
        rate_per_sec: int = DEFAULT_RATE_PER_SEC,
        timeout: int = 30,
        max_retries: int = 4,
        session: Optional[requests.Session] = None,
        base_url: str = BASE_URL,
        sleep=time.sleep,
    ) -> None:
        if not (user_agent or "").strip():
            raise ValueError(
                "EDGAR needs a declared User-Agent (a name and a contact address): "
                "set [edgar] user_agent, or FAFNIR_EDGAR_USER_AGENT"
            )
        if not 1 <= rate_per_sec <= MAX_RATE_PER_SEC:
            raise ValueError(
                f"[edgar] rate_per_sec must be 1 to {MAX_RATE_PER_SEC} (the SEC's "
                f"fair-access limit), not {rate_per_sec}"
            )
        self.user_agent = user_agent.strip()
        self.limiter = RateLimiter(rate_per_sec, period=1.0)
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        self.base_url = base_url.rstrip("/")
        self._session = session or requests.Session()
        self._sleep = sleep
        self.request_count = 0
        self.bytes_downloaded = 0

    def pause(self, seconds: float) -> None:
        """Wait, with the client's clock (a test's is instant)."""
        self._sleep(seconds)

    # -- the three reads ------------------------------------------------------
    def quarterly_index(self, year: int, quarter: int) -> list[IndexEntry]:
        """Every filing of a quarter (``form.gz``, else ``company.gz``: see
        :data:`INDEX_NAMES`). Raises EdgarNotFound for a quarter EDGAR has no
        index of either kind for."""
        base = f"{self.base_url}/full-index/{year}/QTR{quarter}"
        url, raw = self._first_index([f"{base}/{name}.gz" for name in INDEX_NAMES])
        try:
            text = gzip.decompress(raw).decode("latin-1")
        except (OSError, EOFError) as exc:
            raise SourceError(f"{url}: not a gzip file ({exc})") from None
        return parse_form_index(text)

    def _first_index(self, urls: list[str]) -> tuple[str, bytes]:
        """The first of ``urls`` EDGAR holds, and its bytes. Raises EdgarNotFound
        when it holds none."""
        for url in urls:
            try:
                return url, self._get(url)
            except EdgarNotFound:
                if url == urls[-1]:
                    raise
        raise AssertionError("no index URL given")

    def daily_index(self, day: date) -> Optional[list[IndexEntry]]:
        """Every filing of one day (``form.idx``, else ``company.idx``: see
        :data:`INDEX_NAMES`), or None when EDGAR has no index of either kind for it
        (a weekend, a holiday, or a day not yet published)."""
        quarter = (day.month - 1) // 3 + 1
        base = f"{self.base_url}/daily-index/{day.year}/QTR{quarter}"
        try:
            _, raw = self._first_index(
                [f"{base}/{name}.{day:%Y%m%d}.idx" for name in INDEX_NAMES]
            )
        except EdgarNotFound:
            return None
        return parse_form_index(raw.decode("latin-1"))

    def filing_header(self, entry: IndexEntry) -> Optional[ParsedHeader]:
        """The SIC code ``entry``'s header gives its CIK, or None when the
        submission is not on EDGAR."""
        url = f"{self.base_url}/{entry.path.removeprefix('edgar/')}"
        try:
            raw = self._get(url, header_only=True)
        except EdgarNotFound:
            return None
        return parse_header(raw.decode("latin-1"), entry.cik)

    def header_text(self, entry: IndexEntry) -> str:
        """The SGML header of ``entry``'s submission, as written. Raises
        EdgarNotFound when the submission is not on EDGAR."""
        url = f"{self.base_url}/{entry.path.removeprefix('edgar/')}"
        return self._get(url, header_only=True).decode("latin-1")

    def filing_document(self, entry: IndexEntry, name: str) -> bytes:
        """One document of ``entry``'s submission, whole, from the filing's own
        folder: ``data/<cik>/<accession without dashes>/<name>``."""
        folder = entry.path.removeprefix("edgar/").rsplit("/", 1)[0]
        accession = entry.accession_no.replace("-", "")
        return self._get(f"{self.base_url}/{folder}/{accession}/{name}")

    # -- transport ------------------------------------------------------------
    def _get(self, url: str, *, header_only: bool = False) -> bytes:
        headers = {"User-Agent": self.user_agent}
        if header_only:
            headers["Range"] = f"bytes=0-{HEADER_READ_LIMIT - 1}"
        last: Optional[str] = None
        for attempt in range(self.max_retries):
            is_last = attempt == self.max_retries - 1
            self.limiter.acquire()
            try:
                resp = self._session.get(
                    url, headers=headers, timeout=self.timeout, stream=header_only
                )
            except requests.RequestException as exc:
                last = f"{type(exc).__name__}: {exc}"
                if not is_last:
                    self._backoff(attempt)
                continue
            self.request_count += 1
            try:
                status = resp.status_code
                if status == 404 or (
                    status == 403 and _MISSING_OBJECT in resp.content[:2048]
                ):
                    raise EdgarNotFound(f"{url}: not on EDGAR (HTTP {status})")
                if status == 429 or status >= 500:
                    last = f"HTTP {status}"
                    if not is_last:
                        wait = _retry_after(resp.headers.get("Retry-After"))
                        if wait is not None:
                            self._sleep(wait)
                        else:
                            self._backoff(attempt)
                    continue
                if status not in (200, 206):
                    raise SourceError(f"{url}: HTTP {status}")
                body = _read_header(resp) if header_only else resp.content
            finally:
                resp.close()
            self.bytes_downloaded += len(body)
            return body
        raise TransientSourceError(f"{url}: no answer after retries ({last})")

    def _backoff(self, attempt: int) -> None:
        self._sleep(min(60.0, 2.0**attempt))


def _retry_after(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    try:
        return max(0, min(int(float(value)), MAX_RETRY_AFTER_SECONDS))
    except ValueError:
        return None


def _read_header(resp) -> bytes:
    """Read a streamed submission until its header ends, at most
    ``HEADER_READ_LIMIT`` bytes. A body cut by the range request, or by stopping
    early, ends a compressed stream mid-way: what was decoded is kept."""
    body = bytearray()
    try:
        for chunk in resp.iter_content(chunk_size=4096):
            body.extend(chunk)
            if _HEADER_END.search(body) or len(body) >= HEADER_READ_LIMIT:
                break
    except requests.RequestException as exc:
        if not body:
            raise TransientSourceError(
                f"the submission broke off before its header: {type(exc).__name__}"
            ) from None
    return bytes(body[:HEADER_READ_LIMIT])
