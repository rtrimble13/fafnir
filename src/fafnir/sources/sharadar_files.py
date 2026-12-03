"""
Read a downloaded Sharadar file as typed rows (plan SA-0203, #50).

Plan v2 keeps Sharadar's files on disk, recorded in ``landing.sharadar_file``, and
loads ``core`` straight from them: there are no typed landing tables, and nothing is
COPYed into the database. This module is the one place a file becomes rows, so
every loader (#52's downloader checks headers with it; #55, #58, #75 read with it,
through :mod:`fafnir.ingest.sharadar_ledger`) types a value the same way. Nothing
here touches the database: this module is vendor code (ADR 0017), and the ledger
that says which file to read is the warehouse's.

* **Containers.** A bulk file is a zip holding one CSV (measured 2026-10-19:
  ``/bulk-sharadar/<table>.csv.zip`` holding ``<modern name>.csv``; a zip with
  exactly one ``.csv`` member needs none named). A slice saved from the API
  may be a plain or gzipped CSV. All are streamed: a 45M-row SEP is never in
  memory.
* **Types** follow Sharadar's own schemas (``GET /v1.0/schema/<table>``,
  2026-08-18): ``date`` -> :class:`datetime.date`, ``double precision`` ->
  :class:`decimal.Decimal` (from the text, so the 3 decimals stored are the 3
  decimals read; never a float), ``bigint`` -> ``int``, ``text`` -> ``str``. An
  empty field is ``None``: the probe found nulls and zeros distinct (#49, item
  10), and a zero stays a zero.
* **A value that does not parse is an error**, naming the file, line and column.
  A loader that skipped it would load a table with a silent hole.
* A column the schema does not know is kept as text; :func:`unknown_columns` lists
  them, for #52's header-drift check.
"""

from __future__ import annotations

import csv
import gzip
import io
import tempfile
import zipfile
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Collection, Iterator, Mapping, Optional, Sequence

#: Legacy codes Sharadar still accepts in its paths, to the modern names the ledger
#: stores (``landing.sharadar_file.vendor_table``).
LEGACY_NAMES = {
    "SEP": "stocks",
    "SFP": "funds",
    "SF1": "fundamentals",
    "SF2": "insiders",
    "SF3": "holdings",
    "SF3A": "holdings_ticker",
    "SF3B": "holdings_investor",
}

_PRICES = {
    "ticker": "text",
    "date": "date",
    "open": "double",
    "high": "double",
    "low": "double",
    "close": "double",
    "volume": "double",  # split-adjusted, so not always whole (#49, item 2)
    "closeadj": "double",
    "closeunadj": "double",
    "lastupdated": "date",
}

#: Column types per table, from Sharadar's schemas. Fundamentals has 105 columns:
#: its text and date columns are listed, and every other column is numeric.
SCHEMAS: dict[str, dict[str, str]] = {
    "stocks": _PRICES,
    "funds": _PRICES,
    "actions": {
        "date": "date",
        "action": "text",
        "ticker": "text",
        "name": "text",
        "value": "double",
        "contraticker": "text",
        "contraname": "text",
    },
    "tickers": {
        "table": "text",
        "permaticker": "bigint",
        "ticker": "text",
        "name": "text",
        "exchange": "text",
        "isdelisted": "text",
        "category": "text",
        "cusips": "text",
        "siccode": "bigint",
        "sicsector": "text",
        "sicindustry": "text",
        "figi": "text",
        "famaindustry": "text",
        "sector": "text",
        "industry": "text",
        "scalemarketcap": "text",
        "scalerevenue": "text",
        "relatedtickers": "text",
        "currency": "text",
        "location": "text",
        "lastupdated": "date",
        "firstadded": "date",
        "firstpricedate": "date",
        "lastpricedate": "date",
        "firstquarter": "text",
        "lastquarter": "text",
        "secfilings": "text",
        "companysite": "text",
    },
    "daily": {
        "ticker": "text",
        "date": "date",
        "lastupdated": "date",
        **{
            c: "double"
            for c in ("ev", "evebit", "evebitda", "marketcap", "pb", "pe", "ps")
        },
    },
    "fundamentals": {
        "ticker": "text",
        "dimension": "text",
        "calendardate": "date",
        "date": "date",
        "reportperiod": "date",
        "fiscalperiod": "text",
        "lastupdated": "date",
    },
}
#: Tables whose unlisted columns are numeric rather than unknown.
NUMERIC_BY_DEFAULT = {"fundamentals"}


def canonical_table(name: str) -> str:
    """``SEP`` -> ``stocks``; a modern name in lower case (``TICKERS`` -> ``tickers``).
    The API takes any of these spellings (2026-10-19); the ledger and the vendor
    tables store the modern, lower-case name."""
    return LEGACY_NAMES.get(name.upper(), name.lower())


def _to_date(text: str) -> date:
    return date.fromisoformat(text)


def _to_decimal(text: str) -> Decimal:
    value = Decimal(text)
    if not value.is_finite():
        raise ValueError(f"not a finite number: {text!r}")
    return value


def _to_int(text: str) -> int:
    # A bigint written as "123.0" by a float-minded exporter is still a whole
    # number; "123.5" is not one, and fails.
    value = Decimal(text)
    if value != value.to_integral_value():
        raise ValueError(f"not a whole number: {text!r}")
    return int(value)


_CONVERTERS: dict[str, Callable[[str], object]] = {
    "date": _to_date,
    "double": _to_decimal,
    "bigint": _to_int,
    "text": str,
}


def column_type(table: str, column: str) -> Optional[str]:
    """The column's type, or ``None`` when the schema does not know it."""
    schema = SCHEMAS.get(canonical_table(table), {})
    if column in schema:
        return schema[column]
    if canonical_table(table) in NUMERIC_BY_DEFAULT:
        return "double"
    return None


class SharadarFileError(ValueError):
    """A file that cannot be read as the table it claims to hold."""


@contextmanager
def open_text(
    path: str | Path, member: Optional[str] = None
) -> Iterator[io.TextIOBase]:
    """The file's CSV text, streamed: a zip's member, a gzip, or a plain file."""
    p = Path(path)
    if zipfile.is_zipfile(p):
        with zipfile.ZipFile(p) as zf:
            name = member or _only_csv(zf, p)
            with zf.open(name) as raw:
                yield io.TextIOWrapper(raw, encoding="utf-8", newline="")
        return
    if member is not None:
        raise SharadarFileError(
            f"{p.name}: a member ({member}) was named, but it is not a zip"
        )
    with p.open("rb") as fh:
        gz = fh.read(2) == b"\x1f\x8b"
    if gz:
        with gzip.open(p, "rt", encoding="utf-8", newline="") as fh:
            yield fh
    else:
        with p.open("r", encoding="utf-8", newline="") as fh:
            yield fh


def _only_csv(zf: zipfile.ZipFile, p: Path) -> str:
    names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
    if len(names) != 1:
        raise SharadarFileError(
            f"{p.name}: expected one .csv member, found {names or zf.namelist()}; "
            "name the member"
        )
    return names[0]


def header(path: str | Path, member: Optional[str] = None) -> list[str]:
    """The CSV's column names, as written."""
    with open_text(path, member) as fh:
        row = next(csv.reader(fh), None)
    if not row:
        raise SharadarFileError(f"{Path(path).name}: empty file, no header")
    return [c.strip() for c in row]


def unknown_columns(table: str, columns: list[str]) -> list[str]:
    """The columns the table's schema does not know (kept as text when read)."""
    return [c for c in columns if column_type(table, c) is None]


def iter_rows(
    path: str | Path, table: str, *, member: Optional[str] = None
) -> Iterator[dict]:
    """Every data row of the file as a dict of typed values, in file order.

    Raises :class:`SharadarFileError` on a value that does not parse as its column's
    type, or a row with the wrong number of fields, naming the line and column.
    """
    name = Path(path).name
    with open_text(path, member) as fh:
        reader = csv.reader(fh)
        cols = [c.strip() for c in next(reader, [])]
        if not cols:
            raise SharadarFileError(f"{name}: empty file, no header")
        convert = [_CONVERTERS.get(column_type(table, c) or "text", str) for c in cols]
        for line, fields in enumerate(reader, start=2):
            if not fields:
                continue  # a trailing blank line
            if len(fields) != len(cols):
                raise SharadarFileError(
                    f"{name} line {line}: {len(fields)} fields, the header has {len(cols)}"
                )
            row = {}
            for col, conv, text in zip(cols, convert, fields):
                if text == "":
                    row[col] = None
                    continue
                try:
                    row[col] = conv(text)
                except (ValueError, InvalidOperation) as exc:
                    raise SharadarFileError(
                        f"{name} line {line}, column {col}: {text!r} is not a "
                        f"{column_type(table, col)} ({exc})"
                    ) from None
            yield row


def type_row(table: str, row: Mapping[str, object]) -> dict:
    """An API row (JSON values) typed as :func:`iter_rows` types the same row read
    from a file, so a reader of either sees the same values. A JSON number becomes
    a :class:`~decimal.Decimal` through its text (``0.52`` stays ``0.52``), and an
    empty string or ``None`` is ``None``. Raises :class:`SharadarFileError` on a
    value that does not parse as its column's type."""
    out = {}
    for col, value in row.items():
        if value is None or value == "":
            out[col] = None
            continue
        conv = _CONVERTERS.get(column_type(table, col) or "text", str)
        text = value if isinstance(value, str) else repr(value)
        try:
            out[col] = conv(text[:10] if conv is _to_date else text)
        except (ValueError, InvalidOperation) as exc:
            raise SharadarFileError(
                f"{table} column {col}: {value!r} is not a "
                f"{column_type(table, col)} ({exc})"
            ) from None
    return out


def count_rows(path: str | Path, member: Optional[str] = None) -> int:
    """Data rows in the file (the header excluded), for the ledger's ``rows``."""
    with open_text(path, member) as fh:
        reader = csv.reader(fh)
        next(reader, None)
        return sum(1 for fields in reader if fields)


class _AllDates:
    """A date collection holding every date: :func:`select` a ticker's whole
    history with ``{ticker: ALL_DATES}``."""

    def __contains__(self, _date: object) -> bool:
        return True


ALL_DATES = _AllDates()

#: The bucket files :func:`group_by_ticker` spreads a file's rows over. Memory holds
#: one bucket, so about 1/256 of the rows wanted: some 180k of SEP's 45M.
SORT_BUCKETS = 256


def _matching(
    reader, name: str, wanted: Mapping[str, Collection[str]]
) -> tuple[list[str], int, int, Iterator[tuple[int, list[str]]]]:
    """The header of a price-shaped CSV, the positions of its ticker and date, and
    ``(line, fields)`` for each data row whose ticker is a key of ``wanted`` and
    whose date is in that key's collection, both tested on the raw text."""
    cols = [c.strip() for c in next(reader, [])]
    if "ticker" not in cols or "date" not in cols:
        raise SharadarFileError(f"{name}: needs ticker and date columns")
    t, d = cols.index("ticker"), cols.index("date")
    width = len(cols)

    def rows() -> Iterator[tuple[int, list[str]]]:
        for line, fields in enumerate(reader, start=2):
            if len(fields) != width:
                if fields:
                    raise SharadarFileError(
                        f"{name} line {line}: {len(fields)} fields, the header has "
                        f"{width}"
                    )
                continue
            dates = wanted.get(fields[t])
            if dates is None or fields[d] not in dates:
                continue
            yield line, fields

    return cols, t, d, rows()


def _typer(table: str, cols: list[str], name: str) -> Callable[[int, list], dict]:
    """Converts one row's text fields to typed values, naming the file's line on a
    value that does not parse."""
    convert = [_CONVERTERS.get(column_type(table, c) or "text", str) for c in cols]

    def typed(line: int, fields: list[str]) -> dict:
        row = {}
        for col, conv, text in zip(cols, convert, fields):
            try:
                row[col] = None if text == "" else conv(text)
            except (ValueError, InvalidOperation) as exc:
                raise SharadarFileError(
                    f"{name} line {line}, column {col}: {text!r} is not a "
                    f"{column_type(table, col)} ({exc})"
                ) from None
        return row

    return typed


def select_rows(
    path: str | Path,
    table: str,
    wanted: Mapping[str, Collection[str]],
    *,
    member: Optional[str] = None,
) -> Iterator[dict]:
    """The typed rows of a file whose ``ticker`` is a key of ``wanted`` and whose
    ``date`` (``YYYY-MM-DD``) is in that key's collection, in file order.

    Both are tested on the raw text, and only a row that passes is converted. A
    price table is 45M rows, and a caller that wants a few dates for each of
    thousands of tickers would otherwise parse most of them. The loaders reach this
    through :func:`fafnir.ingest.sharadar_ledger.select`, which names the file.
    """
    path = Path(path)
    with open_text(path, member) as fh:
        cols, _, _, rows = _matching(csv.reader(fh), path.name, wanted)
        typed = _typer(table, cols, path.name)
        for line, fields in rows:
            yield typed(line, fields)


def group_by_ticker(
    path: str | Path,
    table: str,
    wanted: Mapping[str, Collection[str]],
    *,
    member: Optional[str] = None,
    scratch_dir: Optional[str | Path] = None,
    buckets: int = SORT_BUCKETS,
) -> Iterator[tuple[str, list[dict]]]:
    """The rows :func:`select` would yield, as ``(ticker, rows)`` once per ticker, in
    ticker order, each ticker's rows in date order, whatever order the file holds
    them in.

    A bulk file is not sorted by ticker. SEP is largely date-major, one row per
    ticker per date (run 403, 2026-10-21), so a loader that wrote each run of one
    ticker's rows as a batch made a batch of nearly every row, and needed days. Here
    the rows wanted are first written, as read, to ``buckets`` files under a new
    directory in ``scratch_dir``, each bucket a contiguous range of the sorted
    tickers. Each bucket is then read back alone, grouped, typed and deleted.

    Memory holds one bucket. Disk holds every row wanted once, as uncompressed
    CSV: about 4 GB for SEP, so ``scratch_dir`` needs about four times the zip's
    size free. The directory is removed when the rows run out, the caller stops
    early, or either fails. A process killed outright leaves it, named
    ``.sharadar-sort-*``, to delete. A value that does not parse still names the
    file's own line.
    """
    name = Path(path).name
    tickers = sorted(wanted)
    if not tickers:
        return
    n = min(buckets, len(tickers))
    bucket_of = {ticker: i * n // len(tickers) for i, ticker in enumerate(tickers)}
    with tempfile.TemporaryDirectory(prefix=".sharadar-sort-", dir=scratch_dir) as tmp:
        parts = [Path(tmp) / f"{i:04d}.csv" for i in range(n)]
        with open_text(path, member) as fh, ExitStack() as stack:
            cols, t, d, rows = _matching(csv.reader(fh), name, wanted)
            writers = [
                csv.writer(
                    stack.enter_context(p.open("w", newline="", encoding="utf-8"))
                )
                for p in parts
            ]
            for line, fields in rows:
                writers[bucket_of[fields[t]]].writerow([line, *fields])
        typed = _typer(table, cols, name)
        for part in parts:
            runs: dict[str, list[tuple[int, list[str]]]] = defaultdict(list)
            with part.open(newline="", encoding="utf-8") as fh:
                for line, *fields in csv.reader(fh):
                    runs[fields[t]].append((int(line), fields))
            part.unlink()
            for ticker in sorted(runs):
                ordered = sorted(runs.pop(ticker), key=lambda r: r[1][d])
                yield ticker, [typed(line, fields) for line, fields in ordered]


def group_merged_by_ticker(
    sources: Sequence[tuple[str | Path, Optional[str], Mapping[str, Collection[str]]]],
    table: str,
    *,
    scratch_dir: Optional[str | Path] = None,
    buckets: int = SORT_BUCKETS,
) -> Iterator[tuple[str, dict[date, dict]]]:
    """``(ticker, {date: row})`` once per ticker, in ticker order, across several
    files: each source is ``(path, member, wanted)``, oldest first, and reads the
    rows :func:`select_rows` would. Where two rows hold one ticker's date, the one
    stamped later (``lastupdated``) wins, and on the same stamp the later file's,
    or the later line's in one file.

    :func:`group_by_ticker` for several files at once, with the same bound: the rows
    wanted are written to ``buckets`` files under a ``.sharadar-sort-*`` directory in
    ``scratch_dir``, each a contiguous range of the sorted tickers, and memory holds
    one bucket. The price nightly reads its deltas this way (2026-12-03): since
    2026-11-20 one night's SEP or SFP delta can hold a million rows of re-stamped
    history, and merging them in memory took the host's whole 3.8 GB. The files may
    order or extend their columns differently; each row is typed by its own file's
    header.
    """
    tickers = sorted({k for _, _, wanted in sources for k in wanted})
    if not tickers:
        return
    n = min(buckets, len(tickers))
    bucket_of = {ticker: i * n // len(tickers) for i, ticker in enumerate(tickers)}
    with tempfile.TemporaryDirectory(prefix=".sharadar-sort-", dir=scratch_dir) as tmp:
        parts = [Path(tmp) / f"{i:04d}.csv" for i in range(n)]
        typers, dates = [], []
        with ExitStack() as stack:
            writers = [
                csv.writer(
                    stack.enter_context(p.open("w", newline="", encoding="utf-8"))
                )
                for p in parts
            ]
            for index, (path, member, wanted) in enumerate(sources):
                name = Path(path).name
                with open_text(path, member) as fh:
                    cols, t, d, rows = _matching(csv.reader(fh), name, wanted)
                    typers.append(_typer(table, cols, name))
                    dates.append(d)
                    for line, fields in rows:
                        writers[bucket_of[fields[t]]].writerow(
                            [index, line, fields[t], *fields]
                        )
        for part in parts:
            runs: dict[str, list[tuple[int, int, list[str]]]] = defaultdict(list)
            with part.open(newline="", encoding="utf-8") as fh:
                for index, line, ticker, *fields in csv.reader(fh):
                    runs[ticker].append((int(index), int(line), fields))
            part.unlink()
            for ticker in sorted(runs):
                merged: dict[date, dict] = {}
                for index, line, fields in sorted(
                    runs.pop(ticker), key=lambda r: (r[0], r[1])
                ):
                    row = typers[index](line, fields)
                    held = merged.get(row["date"])
                    stamp = row.get("lastupdated") or date.min
                    if held is None or stamp >= (held.get("lastupdated") or date.min):
                        merged[row["date"]] = row
                yield ticker, merged
