"""Data-source dispatch and shared shaping helpers."""

from __future__ import annotations

from typing import Optional

from duk._deferred import pandas as pd


class DataSourceError(Exception):
    """Raised when a requested data source is unavailable or misconfigured."""


class ApiAddress(str):
    """Where the warehouse is, when that is its HTTP API and not a libpq DSN
    (ADR 0021): the API's base URL, carrying the key that authenticates to it.

    A ``str``, so it travels wherever a DSN does -- ``cfg.dsn``, every ``dsn=``
    argument -- and ``duk.datasource.db`` tells the two apart by type, never by
    looking at the text. The key is an attribute and not part of the string, so
    printing or logging the address shows the URL alone.
    """

    api_key: str

    def __new__(cls, url: str, api_key: str = "") -> "ApiAddress":
        self = super().__new__(cls, url.strip().rstrip("/"))
        self.api_key = api_key
        return self


# The sources duk can read from. `db` is the warehouse and the default; the two
# vendor names read a vendor's API directly, which is how a series gets checked
# against the warehouse (scripts/reconcile.sh) or read before it is loaded.
# `live` is the pre-1.6 spelling of the FMP source and is kept as an alias so
# existing shell history, ~/.dukrc files and scripts keep working.
class Panel:
    """A bulk read's answer (fafnir ADR 0025): an Arrow table and its lineage block.

    It unpacks as ``table, lineage = duk.datasource.db.panel_prices(...)``.
    ``extras`` holds a read's supporting tables by name (``panel_statements``'
    ``splits``); it is empty for most reads. The same object arrives over a DSN and
    over the HTTP API (``duk.datasource.wire``'s ``$panel`` tag).
    """

    __slots__ = ("table", "lineage", "extras")

    def __init__(self, table, lineage: dict, extras: Optional[dict] = None):
        self.table = table
        self.lineage = lineage
        self.extras = dict(extras or {})

    def __iter__(self):
        return iter((self.table, self.lineage))

    def __eq__(self, other):
        if not isinstance(other, Panel):
            return NotImplemented
        return (
            self.table.equals(other.table)
            and self.lineage == other.lineage
            and self.extras.keys() == other.extras.keys()
            and all(self.extras[k].equals(other.extras[k]) for k in self.extras)
        )

    def __repr__(self):
        return (
            f"Panel({self.lineage.get('read')!r}, {self.table.num_rows} rows, "
            f"extras={sorted(self.extras)})"
        )


SOURCES = ("db", "fmp", "sharadar")
SOURCE_ALIASES = {"live": "fmp"}
DEFAULT_SOURCE = "db"


def resolve_source(requested: Optional[str], default_source: Optional[str]) -> str:
    """Normalise the requested source against the configured default.

    Returns one of ``SOURCES``. ``live`` is accepted and canonicalised to ``fmp``
    so every branch downstream tests one spelling. An empty default means the
    warehouse: duk reads fafnir unless told otherwise.
    """
    source = (requested or default_source or DEFAULT_SOURCE).strip().lower()
    source = SOURCE_ALIASES.get(source, source)
    if source not in SOURCES:
        raise DataSourceError(
            f"Unknown source '{source}'. Use 'db' (the fafnir warehouse), "
            "'fmp' or 'sharadar' (a vendor's API directly)."
        )
    return source


# Aggregation map shared by live and db frequency resampling. A market cap is a
# level, as of the period's last bar, like the close.
_AGG = {
    "open": "first",
    "high": "max",
    "low": "min",
    "close": "last",
    "volume": "sum",
    "market_cap": "last",
}
RESAMPLE_RULES = {
    "day": None,
    "week": "W",
    "month": "ME",
    "quarter": "QE",
    "semi-annual": "6ME",
    "annual": "YE",
}


def shape_price_dataframe(
    df: pd.DataFrame,
    frequency: str = "day",
    limit: Optional[int] = None,
    fields: Optional[list[str]] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> pd.DataFrame:
    """Resample to frequency, select fields, and apply limit.

    Mirrors the live (FMP) shaping so db-mode output is identical. Input is a
    date-indexed OHLCV DataFrame (ascending).

    The ``limit`` head/tail rule matches ``fmp_api.get_price_history`` exactly: keep
    the first ``limit`` rows only when a start date was given without an end date,
    otherwise keep the last ``limit`` rows. (This keys off the supplied date
    arguments, not the frequency.)
    """
    if df.empty:
        return df
    rule = RESAMPLE_RULES.get(frequency)
    if rule is not None:
        agg = {c: _AGG[c] for c in df.columns if c in _AGG}
        df = df.resample(rule).agg(agg).dropna(how="all")
    if fields:
        keep = [c for c in fields if c in df.columns]
        if keep:
            df = df[keep]
    if limit is not None and limit > 0:
        if start_date is not None and end_date is None:
            df = df.head(limit)
        else:
            df = df.tail(limit)
    return df
