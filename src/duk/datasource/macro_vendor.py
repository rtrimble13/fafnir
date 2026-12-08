"""
The indicator vendor modes: ``duk -S fred|bls|bea macro ...`` (fafnir ADR 0033 §6,
ADR 0034).

These read FRED (and ALFRED), BLS or BEA **live**, by running the owner's
``dismal`` command through the clients in ``fafnir.sources`` (``FredClient``,
``BlsClient``, ``BeaClient``), the ones the indicator loader uses: duk keeps no
vendor client and makes no request of its own (ADR 0017 §2), and every document
is checked against the dismal contract and version fafnir reads, as the loader
checks it.

**They store nothing.** Nothing here imports the warehouse's reads or opens a
database connection (``test/duk/test_macro_vendor.py`` holds the imports to
that), nothing is landed, and no ingestion run is recorded. Every answer says so:
its lineage block has ``stored: false`` and ``fafnir_lineage: null``, its
``basis`` says it is live vendor data, and the CLI prints that on stderr. Such a
read is not fafnir's data: it has no availability dates, no session rule and no
DQ, so it is never a stand-in for an as-of read of the warehouse.

What each vendor can answer:

- **FRED**: ``fred_info`` (FRED's description of a series), ``fred_latest``
  (every observation's current value, from ALFRED's periods), ``fred_vintages``
  (every ALFRED real-time period: the revision history as ALFRED dates it) and
  ``fred_calendar`` (a release's dates in an explicit range).
- **BLS** and **BEA**: ``bls_values`` and ``bea_values``, current values in an
  explicit window. They keep no vintages.

Values are the vendor's text: ``value_text`` exactly as sent, and ``value`` the
same digits as decimal text (BEA's thousands separators removed), null for
anything that is not a number (``"."``, FRED's missing marker, or a BEA marker).
Nothing becomes a float here.

The command is ``dismal`` on PATH, or ``FAFNIR_DISMAL_PATH`` / ``[dismal].path``
in ``~/.dukrc``. Its keys are dismal's own (``FRED_API_KEY``, ``BLS_API_KEY``,
``BEA_API_KEY``, from the environment).
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Callable, Optional

from duk.datasource.base import DataSourceError, Panel

#: The vendors these modes read, as ``-S`` names them.
VENDORS = ("fred", "bls", "bea")

#: What every vendor answer is, in its lineage block and on stderr.
BASIS = (
    "live vendor data through dismal: nothing stored in fafnir, no fafnir lineage "
    "(no availability dates, session rule or DQ)"
)

#: ``subprocess.run`` unless a test supplies a stand-in (no test reaches a vendor).
RUNNER: Optional[Callable[..., Any]] = None

#: ALFRED's open end of a real-time period: the value is still current.
_OPEN = date(9999, 12, 31)


def _client(kind: str, dismal_path: str):
    """The ``fafnir.sources`` client for ``kind``, running ``dismal_path``."""
    from fafnir.sources import bea, bls, fred

    cls = {"fred": fred.FredClient, "bls": bls.BlsClient, "bea": bea.BeaClient}[kind]
    return cls(dismal_path or "dismal", runner=RUNNER)


def _run(call: Callable[[], Any]):
    """``call()``, with a source's failure as the DataSourceError a command
    reports in one line."""
    from fafnir.sources.base import SourceError

    try:
        return call()
    except SourceError as exc:
        raise DataSourceError(str(exc)) from exc


def _lineage(read: str, source: str, document, args: dict, **extra) -> dict:
    """A vendor answer's lineage block: what was read and that nothing of it is
    fafnir's."""
    from fafnir import __version__ as fafnir_version

    block = {
        "read": read,
        "source": source,
        "stored": False,
        "fafnir_lineage": None,
        "basis": BASIS,
        **extra,
        "read_at": datetime.now(timezone.utc).isoformat(),
        "fafnir_version": fafnir_version,
        "args": args,
    }
    if document is not None:
        block.update(
            contract=document.contract,
            contract_version=document.contract_version,
            dismal_version=document.dismal_version,
            payload_sha256=document.sha256,
        )
    return block


def _table(columns, rows: list[dict]):
    import pyarrow as pa

    return pa.Table.from_pylist(rows, schema=pa.schema(columns))


#: A decimal as a vendor writes one: digits, optionally grouped by commas in
#: threes (BEA's ``DataValue``), an optional fraction.
_DECIMAL = re.compile(r"^-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?$")


def _value(text: str) -> Optional[str]:
    """The vendor's text as decimal text: its digits as sent, thousands separators
    removed. None for anything that is not a decimal (FRED's ``.``, a BEA marker
    such as ``(NA)``): ``value_text`` keeps what was sent, so a missing value is
    shown, never read as a number."""
    if not isinstance(text, str) or not _DECIMAL.match(text.strip()):
        return None
    return text.strip().replace(",", "")


def _in(day: date, start: Optional[date], end: Optional[date]) -> bool:
    return (start is None or day >= start) and (end is None or day <= end)


# ---------------------------------------------------------------------------
# FRED and ALFRED
# ---------------------------------------------------------------------------
def fred_info(*, code: str, dismal_path: str = "dismal") -> Panel:
    """FRED's description of ``code``: one row of title, units, frequency, seasonal
    adjustment and the observation range FRED states."""
    import pyarrow as pa

    info = _run(lambda: _client("fred", dismal_path).series_info(code))
    table = _table(
        [
            ("code", pa.string()),
            ("title", pa.string()),
            ("units", pa.string()),
            ("frequency", pa.string()),
            ("seasonal_adjustment", pa.string()),
            ("observation_start", pa.date32()),
            ("observation_end", pa.date32()),
        ],
        [
            {
                "code": code,
                "title": info.title,
                "units": info.units,
                "frequency": info.frequency,
                "seasonal_adjustment": info.seasonal_adjustment,
                "observation_start": info.observation_start,
                "observation_end": info.observation_end,
            }
        ],
    )
    return Panel(
        table,
        _lineage("fred_info", "fred", None, {"code": code}, as_of="latest"),
    )


def _fred_rows(code: str, dismal_path: str):
    from fafnir.sources import fred

    document = _run(lambda: _client("fred", dismal_path).vintages(code))
    return document, _run(lambda: fred.parse_vintages(document.payload, code))


def fred_latest(
    *,
    code: str,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    dismal_path: str = "dismal",
) -> Panel:
    """Every observation of ``code`` from ``start_date`` to ``end_date`` (each
    optional) at its current value: the ALFRED period that is still open
    (``realtime_end`` 9999-12-31). The revised history, labelled ``latest
    (revised)``. One row per observation: ``code``, ``obs_date``,
    ``realtime_start`` (when that value became current, as ALFRED dates it),
    ``value`` (the text, null where FRED has none) and ``value_text`` (as sent,
    ``.`` kept)."""
    import pyarrow as pa

    document, parsed = _fred_rows(code, dismal_path)
    rows = [
        {
            "code": code,
            "obs_date": r.obs_date,
            "realtime_start": r.realtime_start,
            "value": _value(r.value_text),
            "value_text": r.value_text,
        }
        for r in parsed.rows
        if r.realtime_end == _OPEN and _in(r.obs_date, start_date, end_date)
    ]
    table = _table(
        [
            ("code", pa.string()),
            ("obs_date", pa.date32()),
            ("realtime_start", pa.date32()),
            ("value", pa.string()),
            ("value_text", pa.string()),
        ],
        rows,
    )
    return Panel(
        table,
        _lineage(
            "fred_latest",
            "fred",
            document,
            {
                "code": code,
                "start_date": None if start_date is None else start_date.isoformat(),
                "end_date": None if end_date is None else end_date.isoformat(),
            },
            as_of="latest",
            read_basis="latest (revised)",
        ),
    )


def fred_vintages(
    *,
    code: str,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    dismal_path: str = "dismal",
) -> Panel:
    """Every ALFRED real-time period of ``code``'s observations from
    ``start_date`` to ``end_date``: ``obs_date``, ``realtime_start`` and
    ``realtime_end`` (9999-12-31 while current), ``value`` and ``value_text``.

    ALFRED's dates, not fafnir's: a value is in a period from the day FRED dates
    it, where fafnir counts it known only from the session after it is available
    (ADR 0032 §3). Read the warehouse for an as-of value."""
    import pyarrow as pa

    document, parsed = _fred_rows(code, dismal_path)
    rows = [
        {
            "code": code,
            "obs_date": r.obs_date,
            "realtime_start": r.realtime_start,
            "realtime_end": r.realtime_end,
            "value": _value(r.value_text),
            "value_text": r.value_text,
        }
        for r in parsed.rows
        if _in(r.obs_date, start_date, end_date)
    ]
    table = _table(
        [
            ("code", pa.string()),
            ("obs_date", pa.date32()),
            ("realtime_start", pa.date32()),
            ("realtime_end", pa.date32()),
            ("value", pa.string()),
            ("value_text", pa.string()),
        ],
        rows,
    )
    return Panel(
        table,
        _lineage(
            "fred_vintages",
            "fred",
            document,
            {
                "code": code,
                "start_date": None if start_date is None else start_date.isoformat(),
                "end_date": None if end_date is None else end_date.isoformat(),
            },
            as_of="latest",
            read_basis="every ALFRED real-time period, as ALFRED dates it",
        ),
    )


def fred_calendar(
    *, release_id: int, start_date: date, end_date: date, dismal_path: str = "dismal"
) -> Panel:
    """FRED release ``release_id``'s dates from ``start_date`` to ``end_date``, both
    required: nothing is counted from today. A date is FRED's schedule, not a
    guarantee that data is available on it."""
    import pyarrow as pa

    from fafnir.sources import fred

    if start_date is None or end_date is None:
        raise DataSourceError("a FRED release calendar needs a start and an end date")
    if end_date < start_date:
        raise DataSourceError(f"end date {end_date} precedes start date {start_date}")
    document = _run(
        lambda: _client("fred", dismal_path).release_calendar(
            release_id, start_date, end_date
        )
    )
    calendar = _run(lambda: fred.parse_release_calendar(document.payload, release_id))
    table = _table(
        [
            ("release_date", pa.date32()),
            ("source", pa.string()),
            ("source_release_id", pa.string()),
        ],
        [
            {"release_date": d, "source": "fred", "source_release_id": str(release_id)}
            for d in calendar.dates
        ],
    )
    return Panel(
        table,
        _lineage(
            "fred_calendar",
            "fred",
            document,
            {
                "release_id": release_id,
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
            },
            as_of="latest",
        ),
    )


# ---------------------------------------------------------------------------
# BLS and BEA: current values only
# ---------------------------------------------------------------------------
def _period_table(code: str, values) -> Any:
    import pyarrow as pa

    return _table(
        [
            ("code", pa.string()),
            ("obs_date", pa.date32()),
            ("frequency", pa.string()),
            ("period", pa.string()),
            ("value", pa.string()),
            ("value_text", pa.string()),
        ],
        [
            {
                "code": code,
                "obs_date": v.obs_date,
                "frequency": v.frequency,
                "period": v.period,
                "value": _value(v.value_text),
                "value_text": v.value_text,
            }
            for v in values
        ],
    )


def _window(start_date: Optional[date], end_date: Optional[date], who: str):
    if start_date is None or end_date is None:
        raise DataSourceError(
            f"{who} reads an explicit window: give a start and an end date "
            "(nothing is counted from today)"
        )
    if end_date < start_date:
        raise DataSourceError(f"end date {end_date} precedes start date {start_date}")


def bls_values(
    *,
    code: str,
    start_date: date,
    end_date: date,
    dismal_path: str = "dismal",
) -> Panel:
    """BLS series ``code``'s current values for the months from ``start_date``'s to
    ``end_date``'s: ``obs_date`` (the period's first day), ``frequency`` (``M``,
    ``Q``, or ``A``/``S`` for the annual and semiannual rows BLS also sends),
    ``period`` as BLS labels it, and the value as BLS's text. BLS keeps no
    vintages: these are today's values."""
    from fafnir.sources import bls

    _window(start_date, end_date, "BLS")
    start, end = start_date.strftime("%Y-%m"), end_date.strftime("%Y-%m")
    document = _run(lambda: _client("bls", dismal_path).values(code, start, end))
    values = _run(lambda: bls.parse_values(document.payload, code))
    return Panel(
        _period_table(code, values),
        _lineage(
            "bls_values",
            "bls",
            document,
            {"code": code, "start": start, "end": end},
            as_of="latest",
            read_basis="latest (revised): BLS's current values; it keeps no vintages",
        ),
    )


def bea_values(
    *,
    code: str,
    frequency: str,
    start_date: date,
    end_date: date,
    dismal_path: str = "dismal",
) -> Panel:
    """One BEA series' current values at ``frequency`` (``M`` or ``Q``) for the
    years from ``start_date``'s to ``end_date``'s. ``code`` is
    ``DATASET/TABLE/SERIES_KEY`` (``NIPA/T10106/A191RX``), as the registry's
    ``source_code`` names a BEA series. BEA keeps no vintages: these are today's
    values."""
    from fafnir.sources import bea

    _window(start_date, end_date, "BEA")
    if frequency not in ("M", "Q"):
        raise DataSourceError(f"a BEA frequency is M or Q, not {frequency!r}")
    try:
        dataset, table, key = bea.split_source_code(code)
    except ValueError as exc:
        raise DataSourceError(str(exc)) from exc
    start, end = str(start_date.year), str(end_date.year)
    document = _run(
        lambda: _client("bea", dismal_path).values(
            dataset, table, frequency, start, end
        )
    )
    values = _run(lambda: bea.parse_values(document.payload, key))
    return Panel(
        _period_table(code, values),
        _lineage(
            "bea_values",
            "bea",
            document,
            {"code": code, "frequency": frequency, "start": start, "end": end},
            as_of="latest",
            read_basis="latest (revised): BEA's current values; it keeps no vintages",
        ),
    )
