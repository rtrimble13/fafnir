"""
Database data source: the fafnir PostgreSQL warehouse.

Reads the ``mart`` schema -- and only ``mart`` -- returning the same DataFrame
contracts as the live (FMP) path, so the CLI output and the pure compute modules
behave identically regardless of source. psycopg is imported lazily so duk remains
usable in live mode without it installed.

``mart`` is the whole of it by design: ADR 0008 makes every per-person and per-agent
role a member of ``fafnir_app``, which holds SELECT on ``mart`` and ``ref`` and
nothing else. A read added here against ``core`` or ``ops`` will work for whoever
writes it (loaders run as ``fafnir_ingest``) and fail for every laptop and MCP
client -- which is exactly how ``ph`` was broken for the ``fafnir_app`` path before
migration 0020. Add a ``mart`` view instead.
"""

from __future__ import annotations

import difflib
import functools
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional

from duk import identifiers
from duk._deferred import pandas as pd
from duk.datasource.base import (
    RESAMPLE_RULES,
    ApiAddress,
    DataSourceError,
    shape_price_dataframe,
)
from duk.date_utils import get_api_date_range

#: Every read of this module by name, as written below (no dispatch): what the
#: fafnir HTTP API serves, and all it serves (ADR 0021). Filled by :func:`_served`.
SERVED_READS: dict[str, Callable] = {}


def _served(
    fn: Optional[Callable] = None,
    *,
    guard: Optional[Callable[[dict], None]] = None,
    check: Optional[Callable[[Any], None]] = None,
) -> Callable:
    """Mark a read as one the warehouse answers over either transport.

    Called with a libpq DSN, the read runs here, against PostgreSQL. Called with
    an :class:`ApiAddress`, the same call is made of the host's HTTP API, which
    runs this same function there and returns what it returned
    (``duk.datasource.remote``). So a command reads identically over both, and a
    read added to this module is served by decorating it: the server's surface is
    this registry, and cannot differ from what the client asks for.

    ``guard``, given the call's arguments, raises DataSourceError for a call the
    warehouse answers only over a direct connection. The registry holds the read
    behind it, so the API refuses such a call whoever sends it; the client runs it
    too, before anything crosses the network. A DSN call never meets it.

    ``check``, given what the read returned, raises DataSourceError for an answer
    the API will not send (one too large to build as a JSON body, when its size
    cannot be told from the arguments). The registry holds it, so it runs on the
    server only, after the read and before anything is encoded; neither a DSN
    call nor the client meets it.

    Only whole reads are marked. The helpers that take a cursor stay local to
    whichever side is holding the connection.
    """
    if fn is None:
        return lambda f: _served(f, guard=guard, check=check)

    if guard is None and check is None:
        SERVED_READS[fn.__name__] = fn
    else:

        @functools.wraps(fn)
        def guarded(**kwargs):
            if guard is not None:
                guard(kwargs)
            result = fn(**kwargs)
            if check is not None:
                check(result)
            return result

        SERVED_READS[fn.__name__] = guarded

    @functools.wraps(fn)
    def read(*, dsn: str, **kwargs):
        if isinstance(dsn, ApiAddress):
            from duk.datasource import remote

            if guard is not None:
                guard(kwargs)
            return remote.call(dsn, fn.__name__, kwargs)
        return fn(dsn=dsn, **kwargs)

    return read


def _parse_date(value: Optional[str | date], label: str) -> Optional[date]:
    """Coerce a ``YYYY-MM-DD`` CLI string to a ``date``.

    ``get_api_date_range`` does date arithmetic (start + limit * frequency), so it
    must never see a raw string. The live path parses in
    ``fmp_api.get_price_history``; the db path parses here so both sources agree.
    """
    if value is None or isinstance(value, date):
        return value
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise DataSourceError(
            f"Invalid {label} '{value}': expected YYYY-MM-DD"
        ) from exc


def _connect(dsn: str):
    if not dsn:
        raise DataSourceError(
            "db source selected but no warehouse configured. Set FAFNIR_DSN or "
            "[database].dsn in ~/.dukrc (or FAFNIR_API_URL / [api].fafnir_url for "
            "the HTTP API), or use --source fmp."
        )
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:  # pragma: no cover
        raise DataSourceError(
            "db source requires psycopg. Install with: pip install 'psycopg[binary]'"
        ) from exc
    return psycopg.connect(dsn, row_factory=dict_row)


# The resolution ladder. Its PREDICATES AND ORDERING must stay identical to
# fafnir.db.repository.resolve_security_id (XREF_RESOLVE_SQL / PRIMARY_RESOLVE_SQL /
# HISTORICAL_XREF_RESOLVE_SQL) so the read path resolves a ticker to the same
# security_id the loader used. Duplicated (not imported) to keep duk's db datasource
# free of a hard fafnir/psycopg import at module load.
#
# The RELATIONS deliberately differ. fafnir runs as fafnir_ingest and reads core;
# duk reads the `mart` seam, because ADR 0008 makes every per-person and per-agent
# role a member of fafnir_app, which has no USAGE on core at all. mart.v_symbol_lookup
# is a passthrough of core.symbol_xref and mart.v_security_profile exposes
# core.security's primary_symbol/source/delisted_date under the alias `symbol`, so
# the rows and their order are the same -- asserted by an integration test rather
# than trusted (test_db_company_summary.py).
_XREF_RESOLVE_SQL = (
    "SELECT security_id FROM mart.v_symbol_lookup "
    "WHERE symbol = %s AND valid_to IS NULL "
    "ORDER BY is_primary DESC, valid_from DESC LIMIT 1"
)
_PRIMARY_RESOLVE_SQL = (
    "SELECT security_id FROM mart.v_security_profile WHERE symbol = %s "
    "ORDER BY (source = %s) DESC, (delisted_date IS NULL) DESC, security_id ASC "
    "LIMIT 1"
)
# A ticker the security used to trade under, before a rename moved it. Last, so a
# live owner of a reused ticker and a delisted issuer both win over it.
_HISTORICAL_XREF_RESOLVE_SQL = (
    "SELECT security_id FROM mart.v_symbol_lookup "
    "WHERE symbol = %s AND valid_to IS NOT NULL "
    "ORDER BY valid_to DESC, valid_from DESC LIMIT 1"
)

# The security that traded under the ticker on a date (#80): AS_OF_RESOLVE_SQL,
# on the mart seam. Not a rung of the ladder above -- a caller who named a date is
# answered for that date or not at all.
_AS_OF_RESOLVE_SQL = (
    "SELECT x.security_id FROM mart.v_symbol_lookup x "
    "WHERE x.symbol = %s AND x.valid_from <= %s "
    "AND (x.valid_to IS NULL OR x.valid_to >= %s) "
    "AND (x.valid_from > DATE '1900-01-01' OR EXISTS ("
    "SELECT 1 FROM mart.v_daily_price_raw p "
    "WHERE p.security_id = x.security_id AND p.trade_date <= %s)) "
    "ORDER BY x.valid_from DESC, x.is_primary DESC, x.security_id ASC LIMIT 1"
)


def _resolve_security_id(
    cur, symbol: str, source: str = "fmp", as_of: Optional[date] = None
) -> Optional[int]:
    if as_of is not None:
        cur.execute(_AS_OF_RESOLVE_SQL, (symbol, as_of, as_of, as_of))
        row = cur.fetchone()
        return int(row["security_id"]) if row else None
    cur.execute(_XREF_RESOLVE_SQL, (symbol,))
    row = cur.fetchone()
    if row:
        return int(row["security_id"])
    cur.execute(_PRIMARY_RESOLVE_SQL, (symbol, source))
    row = cur.fetchone()
    if row:
        return int(row["security_id"])
    cur.execute(_HISTORICAL_XREF_RESOLVE_SQL, (symbol,))
    row = cur.fetchone()
    return int(row["security_id"]) if row else None


# ---------------------------------------------------------------------------
# Identifier resolution (`cik:` / `isin:` / `cusip:`)
# ---------------------------------------------------------------------------

# Deliberately NOT a rung of the ticker ladder above. That ladder is a precedence
# duplicated from fafnir.db.repository.resolve_security_id and asserted to match it
# (test_mart_read_seam.py); an identifier reaches a security by a different key and
# with a different failure mode (a CIK is an ISSUER, so it can legitimately match
# several securities), so it resolves separately and returns candidates rather than
# one id.
#
# All three predicates compare NORMALISED forms on both sides, because the vendor's
# spelling and the user's differ in ways that carry no information: the SEC writes
# CIK 0000051143 and people type 51143, and an ISIN or CUSIP is pasted in whatever
# case and grouping it was copied from. duk.identifiers normalises the typed value;
# these expressions normalise the stored one. Migration 0023 indexes exactly these
# expressions, so they must not drift from it.
_IDENT_COLUMNS = (
    "security_id, symbol, company_name, exchange_code, exchange_name, "
    "is_actively_trading, delisted_date"
)
# Candidate order, when there is more than one: listed before delisted, then by
# ticker. It orders the did-you-mean table; it never picks a winner.
_IDENT_ORDER = (
    " ORDER BY (delisted_date IS NULL) DESC, is_actively_trading DESC, symbol ASC"
)

_IDENT_BY_ID_SQL = (
    f"SELECT {_IDENT_COLUMNS} FROM mart.v_security_profile WHERE security_id = %s"
)
_CIK_RESOLVE_SQL = (
    f"SELECT {_IDENT_COLUMNS} FROM mart.v_security_profile "
    "WHERE ltrim(btrim(cik), '0') = %s" + _IDENT_ORDER
)
_ISIN_RESOLVE_SQL = (
    f"SELECT {_IDENT_COLUMNS} FROM mart.v_security_profile "
    "WHERE upper(btrim(isin)) = %s" + _IDENT_ORDER
)
_CUSIP_RESOLVE_SQL = (
    f"SELECT {_IDENT_COLUMNS} FROM mart.v_security_profile "
    "WHERE upper(btrim(cusip)) = %s" + _IDENT_ORDER
)
# An 8-character CUSIP is the same issue without its check digit; match on the
# stored value's first eight.
_CUSIP8_RESOLVE_SQL = (
    f"SELECT {_IDENT_COLUMNS} FROM mart.v_security_profile "
    "WHERE left(upper(btrim(cusip)), 8) = %s" + _IDENT_ORDER
)
# Second rung for both CUSIP and ISIN: a North American ISIN is literally
# `country || CUSIP || check digit`, so each identifier still finds the security
# when the vendor filled in only the other column. Not a guess -- the two encode
# the same issue -- and only reached when the direct match found nothing.
_CUSIP_VIA_ISIN_SQL = (
    f"SELECT {_IDENT_COLUMNS} FROM mart.v_security_profile "
    "WHERE left(upper(btrim(isin)), 2) IN ('US', 'CA') "
    "AND substring(upper(btrim(isin)) from 3 for %s) = %s" + _IDENT_ORDER
)


def _rows(cur, sql: str, params: tuple) -> list[dict]:
    cur.execute(sql, params)
    return [dict(r) for r in cur.fetchall()]


def _resolve_by_identifier(cur, ident: identifiers.Identifier) -> list[dict]:
    """Candidate securities carrying an identifier. Empty, one, or several.

    Several is a real answer, not a failure of the query: one CIK is one SEC filer,
    and a filer can have several listed classes (GOOG and GOOGL share one). The
    caller shows a did-you-mean rather than picking, for the same reason the name
    search does -- answering confidently about the wrong share class is the failure
    that cannot be spotted from the output.
    """
    if ident.scheme == identifiers.TICKER_AT:
        sec_id = _resolve_security_id(cur, ident.value, as_of=ident.as_of)
        if sec_id is None:
            return []
        return _rows(cur, _IDENT_BY_ID_SQL, (sec_id,))
    if ident.scheme == identifiers.SECURITY_ID:
        return _rows(cur, _IDENT_BY_ID_SQL, (int(ident.value),))
    if ident.scheme == identifiers.CIK:
        return _rows(cur, _CIK_RESOLVE_SQL, (ident.value,))
    if ident.scheme == identifiers.ISIN:
        found = _rows(cur, _ISIN_RESOLVE_SQL, (ident.value,))
        if found:
            return found
        cusip = identifiers.cusip_from_isin(ident.value)
        return _rows(cur, _CUSIP_RESOLVE_SQL, (cusip,)) if cusip else []
    if ident.scheme == identifiers.CUSIP:
        sql = _CUSIP_RESOLVE_SQL if len(ident.value) == 9 else _CUSIP8_RESOLVE_SQL
        found = _rows(cur, sql, (ident.value,))
        if found:
            return found
        return _rows(cur, _CUSIP_VIA_ISIN_SQL, (len(ident.value), ident.value))
    raise DataSourceError(  # pragma: no cover -- tickers never reach here
        f"{ident.label} is not resolvable as an identifier"
    )


# Every security that has traded under a ticker, newest first, with the last day of
# its period under it (today for an open one): the candidates a bare ticker could
# mean when the ticker was reused (#80).
_TICKER_PERIODS_SQL = """
    SELECT p.security_id, p.symbol, p.company_name, p.exchange_code,
           p.exchange_name, p.is_actively_trading, p.delisted_date,
           max(COALESCE(x.valid_to, CURRENT_DATE)) AS last_day
      FROM mart.v_symbol_lookup x
      JOIN mart.v_security_profile p ON p.security_id = x.security_id
     WHERE x.symbol = %s
     GROUP BY p.security_id, p.symbol, p.company_name, p.exchange_code,
              p.exchange_name, p.is_actively_trading, p.delisted_date
     ORDER BY last_day DESC, p.security_id
"""


@_served
def ticker_periods(*, dsn: str, symbol: str) -> list[dict]:
    """The securities that have traded under ``symbol``, newest first."""
    with _connect(dsn) as conn, conn.cursor() as cur:
        return _rows(cur, _TICKER_PERIODS_SQL, (symbol.upper(),))


@_served
def resolve_identifier(*, dsn: str, identifier: identifiers.Identifier) -> list[dict]:
    """`_resolve_by_identifier` with its own connection, for callers outside a cursor."""
    with _connect(dsn) as conn, conn.cursor() as cur:
        return _resolve_by_identifier(cur, identifier)


#: A daily bar's columns, in the order a bar is printed.
BAR_COLUMNS = ("open", "high", "low", "close", "volume")


def _daily_bars(
    cur, symbol, security_id, start, end, adjusted, market_cap=False
) -> list[dict]:
    """One security's daily bars from ``start`` to ``end`` (None: unbounded), raw or
    adjusted, oldest first, as psycopg returns them: ``Decimal`` prices. With
    ``market_cap`` each bar also carries the day's market cap (None where none can
    be derived), which no price adjustment touches."""
    sec_id = security_id
    if sec_id is None:
        sec_id = _resolve_security_id(cur, symbol.upper())
    if sec_id is None:
        return []
    relation = "mart.v_daily_price_adjusted" if adjusted else "mart.v_daily_price_raw"
    clauses = ["security_id = %s"]
    params: list[Any] = [sec_id]
    if start is not None:
        clauses.append("trade_date >= %s")
        params.append(start)
    if end is not None:
        clauses.append("trade_date <= %s")
        params.append(end)
    cur.execute(
        f"SELECT trade_date AS date, open, high, low, close, volume "
        f"FROM {relation} WHERE {' AND '.join(clauses)} ORDER BY trade_date ASC",
        params,
    )
    rows = [dict(r) for r in cur.fetchall()]
    if market_cap and rows:
        caps = {
            r["date"]: r["market_cap"]
            for r in _market_caps(cur, [sec_id], rows[0]["date"], rows[-1]["date"])
        }
        for r in rows:
            r["market_cap"] = caps.get(r["date"])
    return rows


@_served
def exact_bars(
    *,
    dsn: str,
    symbol: Optional[str] = None,
    security_id: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
    fields: Optional[list[str]] = None,
    adjusted: bool = False,
    market_cap: bool = False,
) -> list[dict]:
    """Daily bars exactly as stored, as plain rows: `ph --exact`.

    Each row is ``{"date": date, <field>: Decimal | int | None, ...}``, with no
    pandas anywhere on the way -- nothing to turn a NUMERIC into a float, a NULL
    volume into NaN, or a process into one that pays to load it. Shaped as
    :func:`price_history` shapes a daily series: ``fields`` keeps those columns
    (all of them when none is a bar column), and ``limit`` keeps the first rows
    when only ``start_date`` was given, else the last.
    """
    if security_id is None and not symbol:
        raise DataSourceError("exact_bars needs either a symbol or a security_id")
    start, end = get_api_date_range(
        _parse_date(start_date, "start date"),
        _parse_date(end_date, "end date"),
        limit,
        "day",
    )
    with _connect(dsn) as conn, conn.cursor() as cur:
        rows = _daily_bars(cur, symbol, security_id, start, end, adjusted, market_cap)
    keep = [c for c in (fields or ()) if c in BAR_COLUMNS] or list(BAR_COLUMNS)
    if market_cap:
        keep.append("market_cap")
    rows = [{"date": r["date"], **{c: r[c] for c in keep}} for r in rows]
    if limit is not None and limit > 0:
        rows = (
            rows[:limit]
            if start_date is not None and end_date is None
            else (rows[-limit:])
        )
    return rows


@_served
def price_history(
    *,
    dsn: str,
    symbol: Optional[str] = None,
    start_date: Optional[str],
    end_date: Optional[str],
    frequency: str = "day",
    limit: Optional[int] = None,
    fields: Optional[list[str]] = None,
    adjusted: bool = False,
    security_id: Optional[int] = None,
    exact: bool = False,
    market_cap: bool = False,
) -> pd.DataFrame:
    """Return a date-indexed OHLCV DataFrame from fafnir, shaped like the live path.

    With ``market_cap`` the frame gains a ``market_cap`` column (`ph --mcap`): the
    day's derived cap (:func:`market_cap_rows`), never adjusted, the last of each
    period when resampled.

    With ``exact`` the prices stay the ``Decimal`` values the warehouse stores
    (object columns) instead of becoming floats, for a caller that must not
    read a price through one (`ph --exact`). Daily frequency only: resampling
    is arithmetic, and the float path is the one that does it.

    Give ``symbol`` to resolve a ticker through the ladder, or ``security_id`` when
    the caller already holds the identity -- which is not merely a saved query. A
    caller that resolved by CIK/ISIN/CUSIP, or that is reporting on a security it
    already has in hand, must not round-trip through ``primary_symbol``: a reused
    ticker resolves to whoever owns it NOW, so the round trip can hand back a
    different security's prices under the right-looking name.
    """
    if security_id is None and not symbol:
        raise DataSourceError("price_history needs either a symbol or a security_id")
    start, end = get_api_date_range(
        _parse_date(start_date, "start date"),
        _parse_date(end_date, "end date"),
        limit,
        frequency,
    )

    if exact:
        if frequency.lower() != "day":
            raise DataSourceError(
                "exact prices are daily bars; frequency must be 'day'"
            )
        # One implementation of the exact read: exact_bars, here put in a frame.
        bars = exact_bars(
            dsn=dsn,
            symbol=symbol,
            security_id=security_id,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            fields=fields,
            adjusted=adjusted,
            market_cap=market_cap,
        )
        if not bars:
            return pd.DataFrame()
        df = pd.DataFrame(bars)
        df["date"] = pd.to_datetime(df["date"])
        return df.set_index("date")

    with _connect(dsn) as conn, conn.cursor() as cur:
        rows = _daily_bars(cur, symbol, security_id, start, end, adjusted, market_cap)

    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date").sort_index()
    # Prices: exact decimals -> float for downstream numeric ops (matches live).
    for col in ("open", "high", "low", "close", "market_cap"):
        if col in df.columns:
            df[col] = df[col].astype(float)
    if market_cap and fields and "market_cap" not in fields:
        fields = [*fields, "market_cap"]
    # Volume stays integer to match the live path's int64 dtype (the adjusted view
    # rounds to whole shares as unconstrained numeric, so coerce Decimal/int ->
    # int64). Adjusted volume can legitimately exceed int64 -- a deep forward-split
    # history back-adjusts volume by the cumulative split ratio -- so fall back to
    # exact Python ints (object dtype) rather than overflow-crashing.
    if "volume" in df.columns:
        try:
            df["volume"] = df["volume"].astype("int64")
        except (OverflowError, TypeError):
            df["volume"] = df["volume"].map(int)
    return shape_price_dataframe(
        df,
        frequency=frequency,
        limit=limit,
        fields=fields,
        start_date=start_date,
        end_date=end_date,
    )


# ---------------------------------------------------------------------------
# Daily market cap (`duk mc`, `ph --mcap`; migration 0042, ADR 0019 §5)
# ---------------------------------------------------------------------------

#: What `mc` reports for each bar, after its date, in this order. ``close_raw`` is
#: the close as traded, whatever ``ph --adj`` would print: the cap is a dollar
#: amount, and no adjustment applies to it.
MARKET_CAP_COLUMNS = (
    "close_raw",
    "shares_outstanding",
    "share_factor",
    "market_cap",
    "currency",
    "fiscal_date",
    "known_from",
)
_MARKET_CAP_NUMBERS = ("close_raw", "shares_outstanding", "share_factor", "market_cap")

_MARKET_CAP_SQL = (
    "SELECT security_id, trade_date AS date, "
    + ", ".join(MARKET_CAP_COLUMNS)
    + " FROM mart.fn_daily_market_cap(%s::bigint[], %s, %s)"
)


def _market_caps(cur, security_ids, start, end) -> list[dict]:
    """Every bar of ``security_ids`` from ``start`` to ``end`` (None: open), with
    its cap or None, ordered by security then date: the function's rows. Raises
    DataSourceError naming migration 0042 on a warehouse that predates it."""
    try:
        cur.execute(_MARKET_CAP_SQL, (list(security_ids), start, end))
    except Exception as exc:  # noqa: BLE001 -- one case is translated
        if getattr(exc, "sqlstate", None) == "42883":
            raise DataSourceError(
                "this warehouse has no mart.fn_daily_market_cap: it arrives with "
                "fafnir migration 0042 (`fafnir db migrate` on the host)"
            ) from exc
        raise
    return [dict(r) for r in cur.fetchall()]


@_served
def resolve_symbols(*, dsn: str, symbols: list[str]) -> dict[str, Optional[int]]:
    """Each ticker's ``security_id`` by the resolution ladder (None: not found), on
    one connection: a constituent list is hundreds of tickers."""
    out: dict[str, Optional[int]] = {}
    with _connect(dsn) as conn, conn.cursor() as cur:
        for symbol in symbols:
            out[symbol] = _resolve_security_id(cur, symbol.upper())
    return out


def _limited(rows: list, limit: Optional[int], start_date, end_date) -> list:
    """`ph`'s ``limit`` rule: the first rows when only a start was given, else the
    last."""
    if limit is None or limit <= 0:
        return rows
    return (
        rows[:limit] if start_date is not None and end_date is None else rows[-limit:]
    )


@_served
def market_cap_rows(
    *,
    dsn: str,
    security_ids: list[int],
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
    frequency: str = "day",
) -> list[dict]:
    """The days each security has a market cap, as stored values (`mc --exact`).

    Each row is ``{"security_id", "date", <MARKET_CAP_COLUMNS>}``: ``Decimal``
    numbers, ``date`` dates, oldest first within each security, the securities in
    the order given. A bar with no cap (no SF1 count in force: a fund, an ETF, a
    secondary share class, before the first filing, a stale balance sheet) is left
    out. ``limit`` applies to each security, as `ph` applies it; ``frequency``
    only widens the read for it (resampling is :func:`market_cap_history`'s).
    """
    if not security_ids:
        return []
    start, end = get_api_date_range(
        _parse_date(start_date, "start date"),
        _parse_date(end_date, "end date"),
        limit,
        frequency,
    )
    with _connect(dsn) as conn, conn.cursor() as cur:
        found = _market_caps(cur, security_ids, start, end)
    by_security: dict[int, list[dict]] = {int(sid): [] for sid in security_ids}
    for row in found:
        if row["market_cap"] is not None:
            by_security.setdefault(int(row["security_id"]), []).append(row)
    out: list[dict] = []
    for sid in dict.fromkeys(int(s) for s in security_ids):
        out += _limited(by_security.get(sid, []), limit, start_date, end_date)
    return out


@_served
def market_cap_history(
    *,
    dsn: str,
    security_ids: list[int],
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    frequency: str = "day",
    limit: Optional[int] = None,
) -> pd.DataFrame:
    """:func:`market_cap_rows` as a frame for `mc`: columns ``security_id``,
    ``date`` and :data:`MARKET_CAP_COLUMNS`, numbers as floats.

    Resampled per security to ``frequency`` as `ph` resamples a close: each period's
    last bar, labelled with the period's end, so `mc -f month` joins `ph -f month`
    on the date. ``limit`` then keeps each security's first or last periods by
    `ph`'s rule.
    """
    rows = market_cap_rows(
        dsn=dsn,
        security_ids=security_ids,
        start_date=start_date,
        end_date=end_date,
        frequency=frequency,
    )
    columns = ["security_id", "date", *MARKET_CAP_COLUMNS]
    if not rows:
        return pd.DataFrame(columns=columns)
    df = pd.DataFrame(rows, columns=columns)
    for col in _MARKET_CAP_NUMBERS:
        df[col] = df[col].astype(float)
    df["date"] = pd.to_datetime(df["date"])
    rule = RESAMPLE_RULES.get(frequency.lower())
    pieces = []
    for sid in dict.fromkeys(int(s) for s in security_ids):
        one = df[df["security_id"] == sid].set_index("date").sort_index()
        if one.empty:
            continue
        if rule is not None:
            # A bar's columns belong together: the period's last bar, whole.
            one = one.resample(rule).last().dropna(subset=["market_cap"])
            one["security_id"] = sid
        pieces.append(_limited(one, limit, start_date, end_date).reset_index())
    if not pieces:
        return pd.DataFrame(columns=columns)
    return pd.concat(pieces, ignore_index=True)[columns]


@_served
def issuer_class(*, dsn: str, security_id: int) -> Optional[dict]:
    """The issuer's share class that holds the statements, when ``security_id``
    holds none of its own (a secondary class: GOOG answered by GOOGL), else None.
    Its market cap counts every class's shares (ADR 0019 §5)."""
    with _connect(dsn) as conn, conn.cursor() as cur:
        return _statements_of(cur, security_id)


#: Screen filters the warehouse cannot honour. ``mart.security_latest`` carries no
#: dividend column, and a filter dropped silently answers a different question
#: with a confident list, so each is refused by name instead.
UNSUPPORTED_SCREEN_FILTERS = {
    "dividendMoreThan": "--dividend",
    "dividendLowerThan": "--dividend",
}


def _norm_name(value: str) -> str:
    """A sector or industry name as compared: case and spacing carry no meaning."""
    return " ".join(str(value).split()).lower()


def _screen_clauses(
    *,
    sector: Optional[list[str]] = None,
    industry: Optional[list[str]] = None,
    exchange: Optional[str] = None,
    country: Optional[str] = None,
    marketCapMoreThan: Optional[float] = None,
    marketCapLowerThan: Optional[float] = None,
    priceMoreThan: Optional[float] = None,
    priceLowerThan: Optional[float] = None,
    betaMoreThan: Optional[float] = None,
    betaLowerThan: Optional[float] = None,
    volumeMoreThan: Optional[int] = None,
    volumeLowerThan: Optional[int] = None,
    isEtf: Optional[bool] = None,
    isFund: Optional[bool] = None,
    isActivelyTrading: Optional[bool] = None,
    includeDelisted: bool = False,
    **ignored,
) -> tuple[list[str], list[Any]]:
    """The WHERE clauses of a screen over ``mart.security_latest``, and their
    parameters. Shared by :func:`screen` and the counted lists, so a count is the
    number of rows the same screen returns.

    Text filters compare case- and space-insensitively: ``energy``, ``Energy``
    and ``ENERGY`` are one sector, ``nyse`` one exchange.
    """
    for key, flag in UNSUPPORTED_SCREEN_FILTERS.items():
        if ignored.get(key) is not None:
            raise DataSourceError(
                f"{flag} cannot be screened in the warehouse: mart.security_latest "
                "carries no dividend. Screen the factor panel's trailing yield "
                'instead: duk sc --where "dividend_yield_ttm > 0.03".'
            )
    clauses: list[str] = ["1=1"]
    params: list[Any] = []

    def add(cond: str, value):
        clauses.append(cond)
        params.append(value)

    norm = "lower(regexp_replace(btrim({col}), '\\s+', ' ', 'g'))"
    if sector:
        add(
            f"{norm.format(col='sector_name')} = ANY(%s)",
            [_norm_name(v) for v in sector],
        )
    if industry:
        add(
            f"{norm.format(col='industry_name')} = ANY(%s)",
            [_norm_name(v) for v in industry],
        )
    if exchange:
        add("upper(btrim(exchange_code)) = %s", exchange.strip().upper())
    if country:
        add("upper(btrim(country)) = %s", country.strip().upper())
    if marketCapMoreThan is not None:
        add("market_cap_usd > %s", marketCapMoreThan)
    if marketCapLowerThan is not None:
        add("market_cap_usd < %s", marketCapLowerThan)
    if priceMoreThan is not None:
        add("last_close > %s", priceMoreThan)
    if priceLowerThan is not None:
        add("last_close < %s", priceLowerThan)
    if betaMoreThan is not None:
        add("beta > %s", betaMoreThan)
    if betaLowerThan is not None:
        add("beta < %s", betaLowerThan)
    if volumeMoreThan is not None:
        add("last_volume > %s", volumeMoreThan)
    if volumeLowerThan is not None:
        add("last_volume < %s", volumeLowerThan)
    if isEtf is not None:
        add("is_etf = %s", isEtf)
    if isFund is not None:
        add("is_fund = %s", isFund)
    if isActivelyTrading is not None:
        add("is_actively_trading = %s", isActivelyTrading)
    elif not includeDelisted:
        clauses.append("is_actively_trading")
    return clauses, params


@_served
def screen(*, dsn: str, limit: Optional[int] = None, **filters) -> pd.DataFrame:
    """Screen securities from mart.security_latest. Mirrors the live screener columns.

    Actively trading securities only, unless ``includeDelisted`` or an explicit
    ``isActivelyTrading``: the warehouse keeps every security that stopped trading,
    the dead issuers minted from Sharadar among them (#79), and a screen without
    the filter returns several times the rows of the market as it trades now.

    Sector, industry, exchange and country match case-insensitively. A dividend
    filter is refused (:data:`UNSUPPORTED_SCREEN_FILTERS`), not ignored.
    """
    clauses, params = _screen_clauses(**filters)
    # feedFrozenOn is fafnir's own column (ADR 0020): the last session the
    # warehouse holds for a security no vendor feeds. Read through the profile
    # view, which the screener's role can see; the snapshot has no such column.
    sql = (
        'SELECT symbol, company_name AS "companyName", market_cap_usd AS "marketCap", '
        "sector_name AS sector, industry_name AS industry, beta, last_close AS price, "
        "last_volume AS volume, exchange_code AS exchange, country, "
        'fz.feed_frozen_on AS "feedFrozenOn" '
        "FROM mart.security_latest "
        "LEFT JOIN (SELECT security_id, feed_frozen_on FROM mart.v_security_profile) fz "
        f"USING (security_id) WHERE {' AND '.join(clauses)} ORDER BY symbol"
    )
    if limit:
        sql += f" LIMIT {int(limit)}"

    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    return pd.DataFrame(rows)


@_served
def sector_names(*, dsn: str) -> list[str]:
    """Every sector name the warehouse knows (``ref.sector``), alphabetically."""
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("SELECT sector_name FROM ref.sector ORDER BY sector_name")
        return [r["sector_name"] for r in cur.fetchall()]


@_served
def industry_names(*, dsn: str) -> list[str]:
    """Every industry name the warehouse knows (``ref.industry``), alphabetically."""
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("SELECT industry_name FROM ref.industry ORDER BY industry_name")
        return [r["industry_name"] for r in cur.fetchall()]


# Counted over the same rows a screen with these filters returns (the screen's
# WHERE), from the refresh-lagged snapshot. Every sector in ref.sector is listed,
# with 0 where no security falls in it -- unless an industry filter scopes the
# list, when only the sectors holding that industry are.
_SECTOR_COUNT_SQL = """
    WITH counted AS (
        SELECT sector_name, count(*) AS n
          FROM mart.security_latest
         WHERE {where}
         GROUP BY sector_name
    )
    SELECT s.sector_id, s.sector_name, COALESCE(c.n, 0)::bigint AS security_count
      FROM ref.sector s
      LEFT JOIN counted c ON c.sector_name = s.sector_name
     WHERE %s IS FALSE OR c.n IS NOT NULL
     ORDER BY s.sector_name
"""
# ref.industry carries no sector: an industry's sector is the one its securities
# are classified in. One that spans two sectors is listed once under each, with
# its count in each; one holding no security has no sector to name (NULL, and 0).
_INDUSTRY_COUNT_SQL = """
    WITH counted AS (
        SELECT industry_name, sector_name, count(*) AS n
          FROM mart.security_latest
         WHERE {where} AND industry_name IS NOT NULL
         GROUP BY industry_name, sector_name
    )
    SELECT i.industry_id, i.industry_name, c.sector_name,
           COALESCE(c.n, 0)::bigint AS security_count
      FROM ref.industry i
      LEFT JOIN counted c ON c.industry_name = i.industry_name
     WHERE %s IS FALSE OR c.n IS NOT NULL
     ORDER BY i.industry_name, c.sector_name NULLS LAST
"""
_UNCLASSIFIED_SQL = (
    "SELECT count(*) AS n FROM mart.security_latest WHERE {where} AND {column} IS NULL"
)


def _counted(
    dsn: str, sql: str, column: str, scoped: bool, filters: dict
) -> pd.DataFrame:
    clauses, params = _screen_clauses(**filters)
    where = " AND ".join(clauses)
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(sql.format(where=where), [*params, scoped])
        frame = pd.DataFrame(cur.fetchall())
        cur.execute(_UNCLASSIFIED_SQL.format(where=where, column=column), params)
        unclassified = int(cur.fetchone()["n"])
    # Securities the screen matched that carry no sector (industry): not a row,
    # since there is no name to list them under, but not dropped from the count
    # either -- the table's footer says how many.
    frame.attrs["unclassified"] = unclassified
    return frame


@_served
def list_sectors(*, dsn: str, **filters) -> pd.DataFrame:
    """Sectors with ``security_count``: how many securities a screen with
    ``filters`` returns in each (actively trading by default, as :func:`screen`).

    ``frame.attrs["unclassified"]`` is how many of the screened securities have no
    sector at all.
    """
    scoped = bool(filters.get("industry"))
    return _counted(dsn, _SECTOR_COUNT_SQL, "sector_name", scoped, filters)


@_served
def list_industries(*, dsn: str, **filters) -> pd.DataFrame:
    """Industries with the ``sector_name`` their securities are classified in and
    ``security_count``, scoped by ``filters`` as :func:`list_sectors` is. With a
    sector filter, only the industries holding a security in it."""
    scoped = bool(filters.get("sector"))
    return _counted(dsn, _INDUSTRY_COUNT_SQL, "industry_name", scoped, filters)


@_served
def list_actively_trading(*, dsn: str, limit: Optional[int] = None) -> pd.DataFrame:
    sql = (
        "SELECT symbol, company_name AS name FROM mart.security_latest "
        "WHERE is_actively_trading ORDER BY symbol"
    )
    if limit:
        sql += f" LIMIT {int(limit)}"
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(sql)
        return pd.DataFrame(cur.fetchall())


# ---------------------------------------------------------------------------
# Company summary (`duk ls <query>`)
# ---------------------------------------------------------------------------

# Name search is the LAST rung of the resolution ladder, after the three ticker
# queries above. A ticker is an exact, unambiguous intent and must never lose to a
# substring name match -- "CAT" is Caterpillar, not every company with "cat" in its
# name.
#
# Plain ILIKE, no trigram index: core.security is ~21k rows, so this is a sub-10ms
# sequential scan, and pg_trgm needs a superuser to install -- which the migrator
# deliberately is not. Revisit if the universe grows an order of magnitude.
#
# Ordering: exact match, then prefix match, then alphabetical. `lower(x) = lower(y)`
# rather than ILIKE for the exact rung, since a name may legitimately contain the
# LIKE metacharacters % and _.
_NAME_SEARCH_SQL = """
    SELECT security_id, symbol, company_name, exchange_code, exchange_name,
           is_actively_trading, delisted_date
      FROM mart.v_security_profile
     WHERE company_name ILIKE %(pattern)s OR lower(company_name) = lower(%(query)s)
     ORDER BY (lower(company_name) = lower(%(query)s)) DESC,
              (company_name ILIKE %(prefix)s) DESC,
              company_name ASC
     LIMIT %(limit)s
"""

_PROFILE_BY_ID_SQL = """
    SELECT * FROM mart.v_security_profile WHERE security_id = %s
"""

# The ticker a security used to trade under, when THAT is what the user typed.
# Reported so a summary reached through a rename says so, rather than silently
# answering about a different-looking company.
_FORMER_TICKER_SQL = """
    SELECT symbol, valid_to FROM mart.v_symbol_lookup
     WHERE security_id = %s AND symbol = %s AND valid_to IS NOT NULL
     ORDER BY valid_to DESC LIMIT 1
"""

# Candidates shown when a name matches more than one company. 20 is a screenful;
# past that the query is too vague to disambiguate by reading anyway.
NAME_CANDIDATE_LIMIT = 20

# How far back the adjusted series is pulled for the return statistics. Five years
# covers every trailing window reported (the longest is 1Y, plus headroom for
# annualised volatility) without dragging 8,000 rows across the wire for a
# thirty-year name.
_STATS_LOOKBACK_DAYS = 5 * 366


@_served
def resolve_company(*, dsn: str, query: str) -> list[dict]:
    """Resolve a ticker, an identifier or a company name to candidate securities.

    Returns [] for no match, one dict for an unambiguous match, several for an
    ambiguous name or an identifier shared by more than one security. A ticker hit
    always returns exactly one candidate -- the ladder is a precedence, not a
    search.

    ``cik:``/``isin:``/``cusip:`` short-circuits the ladder entirely: the user named
    a key, so neither the ticker rungs nor the name search below can improve on the
    answer, and running them would let ``cik:51143`` fall through to a name search
    for the string "cik:51143".

    Raises :class:`duk.identifiers.IdentifierError` for a malformed identifier.
    """
    query = (query or "").strip()
    if not query:
        return []
    ident = identifiers.parse(query)

    with _connect(dsn) as conn, conn.cursor() as cur:
        if not ident.is_ticker:
            return _resolve_by_identifier(cur, ident)

        sec_id = _resolve_security_id(cur, ident.value)
        if sec_id is not None:
            cur.execute(_PROFILE_BY_ID_SQL, (sec_id,))
            row = cur.fetchone()
            if row is not None:
                row = dict(row)
                cur.execute(_FORMER_TICKER_SQL, (sec_id, ident.value))
                former = cur.fetchone()
                # Only when the *typed* ticker is the retired one. Resolving AAPL
                # to a security that also once traded as APPL is not a rename hit.
                row["matched_former_symbol"] = former["symbol"] if former else None
                row["matched_former_valid_to"] = former["valid_to"] if former else None
                return [row]

        if ident.explicit:
            # `ticker:`/`symbol:` is an assertion about what the argument IS. A name
            # search on it would answer a question the user explicitly did not ask.
            return []

        cur.execute(
            _NAME_SEARCH_SQL,
            {
                "query": query,
                "pattern": f"%{query}%",
                "prefix": f"{query}%",
                "limit": NAME_CANDIDATE_LIMIT,
            },
        )
        return [dict(r) for r in cur.fetchall()]


def _fundamentals(cur, security_id: int) -> Optional[dict]:
    """The fundamentals row, when that milestone has landed.

    A capability probe rather than a stub: fundamentals are not in the warehouse
    yet, and when they arrive as `mart.v_security_fundamentals_latest` this starts
    reporting them with no duk release. `to_regclass` returns NULL rather than
    raising for an absent relation, which is what makes the probe cheap.
    """
    cur.execute("SELECT to_regclass('mart.v_security_fundamentals_latest') AS rel")
    row = cur.fetchone()
    if row is None or row["rel"] is None:
        return None
    cur.execute(
        "SELECT * FROM mart.v_security_fundamentals_latest WHERE security_id = %s",
        (security_id,),
    )
    found = cur.fetchone()
    return dict(found) if found else None


@_served
def company_summary(*, dsn: str, security_id: int) -> dict:
    """Assemble the raw facts behind `duk ls <company>`.

    Returns plain dicts, dates and Decimals -- no formatting and no click. The
    derived statistics (trailing returns, volatility, drawdown) are computed by
    :mod:`duk.company_summary` from ``adjusted_prices``, because those formulas
    already live in ``duk.return_utils`` and are already tested there.
    """
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(_PROFILE_BY_ID_SQL, (security_id,))
        profile = cur.fetchone()
        if profile is None:
            raise DataSourceError(f"No security with security_id {security_id}")

        cur.execute(
            "SELECT * FROM mart.v_security_price_coverage WHERE security_id = %s",
            (security_id,),
        )
        coverage = cur.fetchone()

        cur.execute(
            "SELECT * FROM mart.v_security_action_summary WHERE security_id = %s",
            (security_id,),
        )
        actions = cur.fetchone()

        # Last bar comes from the raw series: `last_close` is what the security
        # actually traded at, not a back-adjusted figure.
        cur.execute(
            "SELECT trade_date, close, volume FROM mart.v_daily_price_raw "
            "WHERE security_id = %s ORDER BY trade_date DESC LIMIT 1",
            (security_id,),
        )
        last_bar = cur.fetchone()

        cur.execute(
            "SELECT check_name, severity, record_key, detected_at "
            "FROM mart.v_security_dq_open WHERE security_id = %s "
            "ORDER BY check_name, detected_at",
            (security_id,),
        )
        dq_flags = [dict(r) for r in cur.fetchall()]

        fundamentals = _fundamentals(cur, security_id)

    adjusted = pd.DataFrame()
    if last_bar is not None:
        start = last_bar["trade_date"] - timedelta(days=_STATS_LOOKBACK_DAYS)
        adjusted = price_history(
            dsn=dsn,
            security_id=security_id,
            start_date=start.isoformat(),
            end_date=last_bar["trade_date"].isoformat(),
            frequency="day",
            limit=None,
            fields=["close"],
            adjusted=True,
        )

    return {
        "profile": dict(profile),
        "coverage": dict(coverage) if coverage else None,
        "actions": dict(actions) if actions else None,
        "last_bar": dict(last_bar) if last_bar else None,
        "dq_flags": dq_flags,
        "fundamentals": fundamentals,
        "adjusted_prices": adjusted,
    }


# ---------------------------------------------------------------------------
# Fundamentals (`duk fs` / `duk fa`, #107)
# ---------------------------------------------------------------------------

#: `--statement` and the mart view of every version of that statement (0036).
STATEMENT_VIEWS = {
    "income": "mart.v_income_statement_versions",
    "balance": "mart.v_balance_sheet_versions",
    "cash": "mart.v_cash_flow_statement_versions",
}
STATEMENT_PERIODS = ("annual", "quarter")

# A version in force at D, the rule each view's comment states and
# mart.fn_statements_as_of applies: current on the load timeline, known at D on the
# knowledge timeline. That function answers each security's latest period only; a
# statement is every period, so it is read here from the view by the same rule.
_STATEMENT_SQL = """
    SELECT * FROM {view}
     WHERE security_id = %(sid)s AND period_type = %(period)s
       AND superseded_at IS NULL AND known_from <= %(as_of)s
       AND (known_to IS NULL OR %(as_of)s < known_to)
     ORDER BY fiscal_date DESC
"""
# What a point-in-time read leaves out: what the caller already named, and the later
# dates of both timelines. A version's known_to is when it stopped being in force,
# which seen from an --as-of date is the future (ADR 0018).
_STATEMENT_HIDDEN = frozenset(
    {"security_id", "period_type", "known_to", "loaded_at", "superseded_at"}
)

# Decision 5 (plan fundamentals-sf1.md): SF1 files an issuer's statements under its
# primary share class only. A class holding none of its own is answered with the
# one other class under its CIK that does hold them, and never with a guess among
# several.
_HOLDS_STATEMENTS_SQL = (
    "SELECT EXISTS (SELECT 1 FROM mart.v_income_statement_versions "
    "WHERE security_id = %s) AS held"
)
_ISSUER_CLASS_SQL = """
    SELECT p.security_id, p.symbol, p.cik
      FROM mart.v_security_profile me
      JOIN mart.v_security_profile p
        ON ltrim(btrim(p.cik), '0') = ltrim(btrim(me.cik), '0')
       AND p.security_id <> me.security_id
     WHERE me.security_id = %s
       AND NULLIF(ltrim(btrim(me.cik), '0'), '') IS NOT NULL
       AND EXISTS (SELECT 1 FROM mart.v_income_statement_versions v
                    WHERE v.security_id = p.security_id)
"""

# The factor row (0037, 0038). Without a date, the latest snapshot; with one, the
# panel's month-end on or before it. Both are materialized: unrefreshed, PostgreSQL
# refuses the read with SQLSTATE 55000.
_LATEST_FACTORS_SQL = (
    "SELECT * FROM mart.security_fundamentals_latest WHERE security_id = %s"
)
_LATEST_AS_OF_SQL = "SELECT max(as_of_date) AS d FROM mart.security_fundamentals_latest"
_PANEL_MONTH_END_SQL = (
    "SELECT max(as_of_date) AS d FROM mart.fundamental_panel WHERE as_of_date <= %s"
)
_PANEL_ROW_SQL = (
    "SELECT * FROM mart.fundamental_panel WHERE security_id = %s AND as_of_date = %s"
)
_NOT_POPULATED = "55000"


def _sec_id(cur, symbol: Optional[str], security_id: Optional[int]) -> Optional[int]:
    if security_id is not None:
        return security_id
    if not symbol:
        raise DataSourceError("a symbol or a security_id is required")
    return _resolve_security_id(cur, symbol.upper())


def _statements_of(cur, security_id: int) -> Optional[dict]:
    """The issuer's class whose statements stand for ``security_id``'s, or None
    when it holds its own (or no single other class does)."""
    cur.execute(_HOLDS_STATEMENTS_SQL, (security_id,))
    if cur.fetchone()["held"]:
        return None
    found = _rows(cur, _ISSUER_CLASS_SQL, (security_id,))
    return found[0] if len(found) == 1 else None


@_served
def statements(
    *,
    dsn: str,
    symbol: Optional[str] = None,
    security_id: Optional[int] = None,
    statement: str = "income",
    period: str = "annual",
    as_of: Optional[str | date] = None,
    limit: Optional[int] = None,
) -> dict:
    """One statement of one security, every period as known at ``as_of``.

    Each period is at its version in force on ``as_of`` (default today): a period
    filed later is absent, and a restatement after ``as_of`` does not show. Values
    stay the exact decimals the warehouse stores; share counts are in the share
    terms of each version's ``known_from`` (ADR 0019).

    Returns ``security_id`` (None: no such security), ``as_of``, ``statements_of``
    (the issuer's class read instead, decision 5, else None) and ``rows``, oldest
    first; ``limit`` keeps the latest periods.
    """
    if statement not in STATEMENT_VIEWS:
        raise DataSourceError(
            f"Unknown statement '{statement}': expected one of "
            f"{', '.join(STATEMENT_VIEWS)}"
        )
    if period not in STATEMENT_PERIODS:
        raise DataSourceError(f"Unknown period '{period}': expected annual or quarter")
    if limit is not None and limit < 1:
        raise DataSourceError("limit must be at least 1")
    day = _parse_date(as_of, "as-of date")

    with _connect(dsn) as conn, conn.cursor() as cur:
        sec_id = _sec_id(cur, symbol, security_id)
        cur.execute("SELECT COALESCE(%s::date, current_date) AS d", (day,))
        day = cur.fetchone()["d"]
        out = {"security_id": sec_id, "as_of": day, "statements_of": None, "rows": []}
        if sec_id is None:
            return out
        issuer = _statements_of(cur, sec_id)
        sql = _STATEMENT_SQL.format(view=STATEMENT_VIEWS[statement])
        if limit:
            sql += f" LIMIT {int(limit)}"
        cur.execute(
            sql,
            {
                "sid": issuer["security_id"] if issuer else sec_id,
                "period": period,
                "as_of": day,
            },
        )
        rows = [
            {k: v for k, v in r.items() if k not in _STATEMENT_HIDDEN}
            for r in cur.fetchall()
        ]
    rows.reverse()
    out.update(statements_of=issuer, rows=rows)
    return out


@_served
def factor_row(
    *,
    dsn: str,
    symbol: Optional[str] = None,
    security_id: Optional[int] = None,
    as_of: Optional[str | date] = None,
) -> dict:
    """The factor panel's row for one security.

    Without ``as_of``, ``mart.security_fundamentals_latest``: the factors as of the
    last `fafnir db refresh-marts`. With it, ``mart.fundamental_panel`` at the last
    month-end on or before ``as_of``, every input as known then. A secondary class
    is answered with its issuer's class, as :func:`statements` is.

    Returns ``security_id``, ``source``, ``as_of_date`` (the snapshot's or the
    month-end's; None before the panel's first), ``statements_of`` and ``row``
    (None: the security did not trade in the week to that date).
    """
    day = _parse_date(as_of, "as-of date")
    with _connect(dsn) as conn, conn.cursor() as cur:
        sec_id = _sec_id(cur, symbol, security_id)
        source = (
            "mart.security_fundamentals_latest"
            if day is None
            else "mart.fundamental_panel"
        )
        out = {
            "security_id": sec_id,
            "source": source,
            "as_of_date": None,
            "statements_of": None,
            "row": None,
        }
        if sec_id is None:
            return out
        issuer = _statements_of(cur, sec_id)
        read_id = issuer["security_id"] if issuer else sec_id
        try:
            if day is None:
                cur.execute(_LATEST_AS_OF_SQL)
                when = cur.fetchone()["d"]
                cur.execute(_LATEST_FACTORS_SQL, (read_id,))
            else:
                cur.execute(_PANEL_MONTH_END_SQL, (day,))
                when = cur.fetchone()["d"]
                cur.execute(_PANEL_ROW_SQL, (read_id, when))
            row = cur.fetchone()
        except Exception as exc:  # noqa: BLE001 -- one case is translated
            if getattr(exc, "sqlstate", None) == _NOT_POPULATED:
                raise DataSourceError(
                    f"{source} has not been refreshed yet: run "
                    "`fafnir db refresh-marts`"
                ) from exc
            raise
    out.update(
        as_of_date=when,
        statements_of=issuer,
        row=dict(row) if row else None,
    )
    return out


# ---------------------------------------------------------------------------
# The cross-sectional screen (`duk sc`, MCP `factor_screen`; doc/plans/duk-screen.md)
# ---------------------------------------------------------------------------

#: How a screen may use a column. Every column it can return is exactly one of:
#: returned, sorted and selected but never compared (``identity``); a number to
#: filter, rank and sort on (``filterable``); or today's state, shown always but
#: filtered or sorted on only in the latest snapshot (``context``), because a
#: historical screen that selected on it would select on the future.
IDENTITY = "identity"
FILTERABLE = "filterable"
CONTEXT = "context"

#: Every column of ``mart.fn_fundamental_snapshot``, in the function's order. A test
#: reads the function's columns from the catalog and fails while one is not here,
#: and while one here is not there: a new panel column cannot reach a screen, or be
#: missing from one, unnoticed.
PANEL_COLUMNS: dict[str, str] = {
    "security_id": IDENTITY,
    "as_of_date": IDENTITY,
    "exchange_code": IDENTITY,
    "sector_name": IDENTITY,
    "industry_name": IDENTITY,
    "trading_currency": IDENTITY,
    "reported_currency": IDENTITY,
    "currency_mismatch": IDENTITY,
    "basis": IDENTITY,
    "fiscal_date": IDENTITY,
    "fiscal_year": IDENTITY,
    "fiscal_period": IDENTITY,
    "known_from": IDENTITY,
    "knowledge_source": IDENTITY,
    "days_since_filing": FILTERABLE,
    "ttm_quarters_used": IDENTITY,
    "price_date": IDENTITY,
    "close_raw": FILTERABLE,
    # A back-adjusted close moves with every later split and dividend: as a level
    # it means nothing across securities, so it is shown, never compared.
    "close_adjusted": IDENTITY,
    "shares_outstanding_as_of": IDENTITY,
    "market_cap": FILTERABLE,
    "enterprise_value": FILTERABLE,
    "earnings_yield": FILTERABLE,
    "book_to_price": FILTERABLE,
    "sales_to_price": FILTERABLE,
    "cash_flow_to_price": FILTERABLE,
    "fcf_yield": FILTERABLE,
    "ev_to_ebitda": FILTERABLE,
    "ev_to_sales": FILTERABLE,
    "ev_to_ebit": FILTERABLE,
    "ev_to_fcf": FILTERABLE,
    "roe": FILTERABLE,
    "roa": FILTERABLE,
    "roic": FILTERABLE,
    "gross_profitability": FILTERABLE,
    "gross_margin": FILTERABLE,
    "operating_margin": FILTERABLE,
    "net_margin": FILTERABLE,
    "asset_turnover": FILTERABLE,
    "accruals": FILTERABLE,
    "net_operating_assets": FILTERABLE,
    "debt_to_equity": FILTERABLE,
    "net_debt_to_ebitda": FILTERABLE,
    "interest_coverage": FILTERABLE,
    "current_ratio": FILTERABLE,
    "quick_ratio": FILTERABLE,
    "altman_z": FILTERABLE,
    "piotroski_f": FILTERABLE,
    "revenue_growth_yoy": FILTERABLE,
    "eps_growth_yoy": FILTERABLE,
    "revenue_cagr_3y": FILTERABLE,
    "net_income_growth_yoy": FILTERABLE,
    "asset_growth_1y": FILTERABLE,
    "capex_to_sales": FILTERABLE,
    "net_share_issuance_1y": FILTERABLE,
    "dividend_yield_ttm": FILTERABLE,
    "buyback_yield_ttm": FILTERABLE,
    "shareholder_yield": FILTERABLE,
    "share_factor": IDENTITY,
}

#: Joined to the panel's rows from the security master and the DQ queue.
JOINED_COLUMNS: dict[str, str] = {
    "symbol": IDENTITY,  # the ticker the security traded under on as_of_date
    "primary_symbol": IDENTITY,  # today's ticker, for recognition
    "company_name": IDENTITY,  # today's name
    "is_actively_trading": CONTEXT,
    "delisted_date": CONTEXT,
    "feed_frozen_on": CONTEXT,  # ADR 0020
    "dq_open_flags": CONTEXT,  # open flags in today's queue
}

#: Everything a screen can return, by name.
SCREEN_COLUMNS: dict[str, str] = {**PANEL_COLUMNS, **JOINED_COLUMNS}

#: Returned by every screen, in this order: which security, at which price and
#: date, from which statements known when, and what is known about it today.
SCREEN_ALWAYS = (
    "security_id",
    "symbol",
    "primary_symbol",
    "company_name",
    "as_of_date",
    "price_date",
    "close_raw",
    "market_cap",
    "trading_currency",
    "sector_name",
    "industry_name",
    "exchange_code",
    "basis",
    "fiscal_date",
    "known_from",
    "knowledge_source",
    "days_since_filing",
    "currency_mismatch",
    "dq_open_flags",
    "feed_frozen_on",
)

#: Context columns compared as dates; the rest of the comparable ones are numbers.
_SCREEN_DATE_COLUMNS = frozenset({"delisted_date", "feed_frozen_on"})
#: A flag has no order: it is shown, never compared.
_SCREEN_UNCOMPARABLE = frozenset({"is_actively_trading"})
#: Computed per returned row, after the limit, so nothing can sort on it.
_SCREEN_UNSORTABLE = frozenset({"symbol"})

SCREEN_OPERATORS = (">", ">=", "<", "<=")
SCREEN_WITHIN = ("sector", "industry", "universe")
#: The universe filters, in the order they apply and the funnel lists them.
SCREEN_UNIVERSE_KEYS = (
    "sector",
    "industry",
    "exchange",
    "currency",
    "min_mcap",
    "max_mcap",
    "exclude_currency_mismatch",
    "exclude_estimated",
    "exclude_dq",
)
#: The universe filters that read today's state.
_SCREEN_CONTEXT_UNIVERSE = frozenset({"exclude_dq"})
#: The panel starts at January 1998's month-end (SF1's first year).
PANEL_FIRST_DAY = date(1998, 1, 1)
#: The suffix of a percentile column: ``roic`` ranked is ``roic_pct``.
PCT_SUFFIX = "_pct"
#: A group with fewer non-NULL values than this has no ranks, as
#: mart.v_industry_fundamentals has no quartiles: two companies are not a norm.
PCT_MIN_GROUP = 3

_SCREEN_SOURCES = {
    "latest": "mart.security_fundamentals_latest",
    "panel": "mart.fundamental_panel",
    "lagged": "mart.fn_fundamental_panel",
    "exact": "mart.fn_fundamental_snapshot",
}


def _did_you_mean(name: str, candidates) -> str:
    close = difflib.get_close_matches(name, sorted(candidates), n=3, cutoff=0.6)
    return f" Did you mean: {', '.join(close)}?" if close else ""


def _screen_value(column: str, value: Any, *, label: str) -> Any:
    """A filter's value as the column compares it: a Decimal, or a date."""
    if column in _SCREEN_DATE_COLUMNS:
        try:
            return _parse_date(
                value if isinstance(value, date) else str(value).strip(), label
            )
        except DataSourceError:
            raise DataSourceError(
                f"{label}: {column} is a date; expected YYYY-MM-DD, got {value!r}"
            ) from None
    if isinstance(value, bool):
        raise DataSourceError(f"{label}: expected a number, got {value!r}")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise DataSourceError(f"{label}: expected a number, got {value!r}") from None
    if not number.is_finite():
        raise DataSourceError(f"{label}: expected a finite number, got {value!r}")
    return number


def _screen_column(name: Any, *, allowed, label: str) -> str:
    column = str(name or "").strip().lower()
    if column not in allowed:
        raise DataSourceError(
            f"{label}: '{name}' is not a column a screen can use."
            + _did_you_mean(column, allowed)
        )
    return column


def _lookahead(column: str, as_of: date, verb: str) -> DataSourceError:
    return DataSourceError(
        f"`{column}` is today's state; {verb} a screen as of {as_of.isoformat()} on "
        "it is look-ahead"
    )


def _screen_request(
    *,
    as_of,
    exact_date,
    lag_days,
    universe,
    where,
    pct,
    within,
    columns,
    sort,
    limit,
) -> dict:
    """The request checked and normalized, before any connection: every column
    against the allowlist, every value parsed, and nothing that would read the
    future. Raises DataSourceError naming the first problem."""
    day = _parse_date(as_of, "as-of date")
    if day is not None and day < PANEL_FIRST_DAY:
        raise DataSourceError(
            f"--as-of {day.isoformat()} is before the factor panel, which starts at "
            f"January {PANEL_FIRST_DAY.year}'s month-end"
        )
    if exact_date and day is None:
        raise DataSourceError(
            "--exact-date needs --as-of: the latest snapshot is already today's"
        )
    if isinstance(lag_days, bool) or not isinstance(lag_days, int):
        raise DataSourceError(f"lag days must be a whole number, got {lag_days!r}")
    if lag_days < 0:
        raise DataSourceError("lag days must be 0 or more: a negative lag reads ahead")
    if lag_days and day is None:
        raise DataSourceError(
            "--lag needs --as-of: the latest snapshot is lag 0 by construction"
        )
    if within not in SCREEN_WITHIN:
        raise DataSourceError(
            f"within must be one of {', '.join(SCREEN_WITHIN)}, got {within!r}"
        )
    if limit is not None and (
        isinstance(limit, bool) or not isinstance(limit, int) or limit < 1
    ):
        raise DataSourceError(f"limit must be a whole number of 1 or more: {limit!r}")

    # Universe filters.
    universe = dict(universe or {})
    unknown = [k for k in universe if k not in SCREEN_UNIVERSE_KEYS]
    if unknown:
        raise DataSourceError(
            f"unknown universe filter '{unknown[0]}': expected one of "
            + ", ".join(SCREEN_UNIVERSE_KEYS)
        )
    uni: dict[str, Any] = {}
    for key in ("sector", "industry"):
        names = universe.get(key)
        if isinstance(names, str):
            names = [names]
        names = [str(n) for n in (names or []) if str(n).strip()]
        if names:
            uni[key] = names
    for key in ("exchange", "currency"):
        text = universe.get(key)
        if text is not None and str(text).strip():
            uni[key] = str(text).strip().upper()
    for key in ("min_mcap", "max_mcap"):
        if universe.get(key) is not None:
            uni[key] = _screen_value("market_cap", universe[key], label=key)
    for key in ("exclude_currency_mismatch", "exclude_estimated", "exclude_dq"):
        if universe.get(key):
            uni[key] = True
    if day is not None:
        for key in _SCREEN_CONTEXT_UNIVERSE:
            if uni.get(key):
                raise DataSourceError(
                    f"--{key.replace('_', '-')} reads today's DQ queue; filtering a "
                    f"screen as of {day.isoformat()} on it is look-ahead"
                )

    # Ranks: numbers only, each named once.
    rankable = {c for c, k in PANEL_COLUMNS.items() if k == FILTERABLE}
    ranked = list(
        dict.fromkeys(
            _screen_column(c, allowed=rankable, label="--pct") for c in (pct or [])
        )
    )
    pct_columns = {f"{c}{PCT_SUFFIX}": c for c in ranked}

    comparable = {
        c
        for c, k in SCREEN_COLUMNS.items()
        if k in (FILTERABLE, CONTEXT) and c not in _SCREEN_UNCOMPARABLE
    } | set(pct_columns)
    filters = []
    for i, f in enumerate(where or [], start=1):
        if not isinstance(f, dict):
            raise DataSourceError(
                f"filter {i}: expected {{column, op, value}}, got {f!r}"
            )
        name = str(f.get("column") or "").strip().lower()
        if name in SCREEN_COLUMNS and name not in comparable:
            why = (
                "a flag, with no order"
                if name in _SCREEN_UNCOMPARABLE
                else "identity, not a factor"
            )
            raise DataSourceError(
                f"filter {i}: '{name}' is {why}; it cannot be compared"
            )
        if name.endswith(PCT_SUFFIX) and name not in pct_columns:
            base = name[: -len(PCT_SUFFIX)]
            if base in rankable:
                raise DataSourceError(
                    f"filter {i}: '{name}' is a rank; add --pct {base} to compute it"
                )
        column = _screen_column(name, allowed=comparable, label=f"filter {i}")
        op = str(f.get("op") or "").strip()
        if op not in SCREEN_OPERATORS:
            raise DataSourceError(
                f"filter {i}: operator {op!r} is not one of "
                f"{', '.join(SCREEN_OPERATORS)} (a range is two filters on one "
                "column; there is no OR: run two screens)"
            )
        if day is not None and SCREEN_COLUMNS.get(column) == CONTEXT:
            raise _lookahead(column, day, "filtering")
        value = _screen_value(
            pct_columns.get(column, column), f.get("value"), label=f"filter {i}"
        )
        filters.append({"column": column, "op": op, "value": value})

    sortable = (set(SCREEN_COLUMNS) - _SCREEN_UNSORTABLE) | set(pct_columns)
    order = []
    for s in sort or [{"column": "market_cap", "descending": True}]:
        if not isinstance(s, dict):
            raise DataSourceError(f"sort: expected {{column, descending}}, got {s!r}")
        column = _screen_column(s.get("column"), allowed=sortable, label="--sort")
        if day is not None and SCREEN_COLUMNS.get(column) == CONTEXT:
            # A sort with a limit is a selection.
            raise _lookahead(column, day, "sorting")
        order.append((column, bool(s.get("descending"))))

    extra: list[str] = []
    for name in columns or []:
        if str(name).strip().lower() == "all":
            extra += [c for c, k in PANEL_COLUMNS.items() if k == FILTERABLE]
        else:
            extra.append(
                _screen_column(name, allowed=SCREEN_COLUMNS, label="--columns")
            )
    out = list(
        dict.fromkeys(
            [
                *SCREEN_ALWAYS,
                *extra,
                *(f["column"] for f in filters if f["column"] not in pct_columns),
                *(c for c, _ in order if c not in pct_columns),
                *pct_columns,
            ]
        )
    )
    return {
        "as_of": day,
        "exact_date": bool(exact_date),
        "lag_days": lag_days,
        "universe": uni,
        "where": filters,
        "pct": ranked,
        "within": within,
        "order": order,
        "limit": limit,
        "columns": out,
    }


_NORM_SQL = "lower(regexp_replace(btrim({col}), '\\s+', ' ', 'g'))"
_RANK_GROUPS = {
    "sector": ("f.sector_name",),
    "industry": ("f.sector_name", "f.industry_name"),
    "universe": (),
}


def _universe_steps(uni: dict) -> list[dict]:
    """Each universe filter as ``{label, sql, null, params}`` over ``b``, in order.
    ``null`` is the expression whose NULL removes a row on that step: the funnel
    counts those apart, so "n.m." is not "fell to the filter"."""
    steps = []
    for key in SCREEN_UNIVERSE_KEYS:
        if key not in uni:
            continue
        value = uni[key]
        p = f"u_{key}"
        if key in ("sector", "industry"):
            col = f"b.{key}_name"
            steps.append(
                {
                    "label": f"{key} in ({', '.join(value)})",
                    "sql": f"{_NORM_SQL.format(col=col)} = ANY(%({p})s)",
                    "null": col,
                    "params": {p: [_norm_name(v) for v in value]},
                }
            )
        elif key == "exchange":
            steps.append(
                {
                    "label": f"exchange_code = {value}",
                    "sql": f"upper(btrim(b.exchange_code)) = %({p})s",
                    "null": "b.exchange_code",
                    "params": {p: value},
                }
            )
        elif key == "currency":
            steps.append(
                {
                    "label": f"trading_currency = {value}",
                    "sql": f"upper(btrim(b.trading_currency)) = %({p})s",
                    "null": "b.trading_currency",
                    "params": {p: value},
                }
            )
        elif key in ("min_mcap", "max_mcap"):
            op = ">=" if key == "min_mcap" else "<="
            steps.append(
                {
                    "label": f"market_cap {op} {_value_text(value)}",
                    "sql": f"b.market_cap {op} %({p})s",
                    "null": "b.market_cap",
                    "params": {p: value},
                }
            )
        elif key == "exclude_currency_mismatch":
            steps.append(
                {
                    "label": "currency mismatch excluded",
                    "sql": "NOT b.currency_mismatch",
                    "null": "b.currency_mismatch",
                    "params": {},
                }
            )
        elif key == "exclude_estimated":
            steps.append(
                {
                    "label": "estimated knowledge dates excluded",
                    "sql": "b.knowledge_source IS DISTINCT FROM 'estimated'",
                    "null": None,
                    "params": {},
                }
            )
        elif key == "exclude_dq":
            steps.append(
                {
                    "label": "open DQ flags excluded (today's queue)",
                    "sql": "b.dq_open_flags = 0",
                    "null": None,
                    "params": {},
                }
            )
    return steps


def _value_text(value: Any) -> str:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def _screen_sql(spec: dict, source_sql: str) -> tuple[str, dict, list[dict]]:
    """The screen as one statement, its parameters, and its funnel's steps.

    One scan of the source: the universe filters become flags on every row, the
    ranks are window functions over the rows that pass them all, and the funnel
    is one aggregate of ``count(*) FILTER`` per cumulative step. The rows ride on
    the funnel's one row through a LEFT JOIN, so an empty screen still answers
    with its funnel, and the source -- the expensive part on the function paths
    -- is computed once. Column names are only ever interpolated from the
    allowlist; every value is a bound parameter.
    """
    params: dict[str, Any] = {"limit": spec["limit"]}
    steps: list[dict] = []

    universe = _universe_steps(spec["universe"])
    flags = []
    for i, step in enumerate(universe, start=1):
        params.update(step["params"])
        flags.append(f"coalesce({step['sql']}, false) AS _u{i}")
        steps.append({"kind": "universe", "label": step["label"], "null": step["null"]})
    inside = " AND ".join(f"_u{i}" for i in range(1, len(universe) + 1)) or "true"

    group = _RANK_GROUPS[spec["within"]]
    ranks = []
    for col in spec["pct"]:
        by = ", ".join(("f._in", *group))
        known = " AND ".join(
            ["f._in", f"f.{col} IS NOT NULL", *(f"{g} IS NOT NULL" for g in group)]
        )
        ranks.append(
            f"CASE WHEN {known} AND count(f.{col}) OVER (PARTITION BY {by}) "
            f">= {PCT_MIN_GROUP} THEN percent_rank() OVER (PARTITION BY {by}, "
            f"(f.{col} IS NULL) ORDER BY f.{col}) END AS {col}{PCT_SUFFIX}"
        )

    conds = []
    for i, f in enumerate(spec["where"], start=1):
        params[f"w{i}"] = f["value"]
        conds.append(f"coalesce(r.{f['column']} {f['op']} %(w{i})s, false)")
        steps.append(
            {
                "kind": "filter",
                "label": f"{f['column']} {f['op']} {_value_text(f['value'])}",
                "null": f"r.{f['column']}",
            }
        )

    # The funnel: cumulative counts, and on each step how many it removed for
    # holding NULL. Universe steps read b's columns through r, which carries them.
    counts = ["count(*) AS _n0"]
    before = ["true"]
    for i, step in enumerate(steps, start=1):
        if step["kind"] == "universe":
            this = f"r._u{i}"
        else:
            this = conds[i - len(universe) - 1]
            if i == len(universe) + 1:
                before = ["r._in"]
        upto = " AND ".join([*before, this])
        counts.append(f"count(*) FILTER (WHERE {upto}) AS _n{i}")
        if step["null"]:
            null = step["null"].replace("b.", "r.", 1)
            counts.append(
                f"count(*) FILTER (WHERE {' AND '.join(before)} AND {null} IS NULL) "
                f"AS _z{i}"
            )
        before.append(this)
    matched = " AND ".join(["r._in", *conds])

    order = ", ".join(
        f"r.{c} {'DESC' if desc else 'ASC'} NULLS LAST" for c, desc in spec["order"]
    )
    order = f"{order}, r.security_id ASC" if order else "r.security_id ASC"
    picked = [c for c in spec["columns"] if c != "symbol"]

    sql = f"""
WITH src AS MATERIALIZED (
    {source_sql}
),
base AS MATERIALIZED (
    SELECT s.*, p.symbol AS primary_symbol, p.company_name, p.is_actively_trading,
           p.delisted_date, p.feed_frozen_on,
           coalesce(dq.n, 0)::integer AS dq_open_flags
      FROM src s
      LEFT JOIN mart.v_security_profile p ON p.security_id = s.security_id
      LEFT JOIN (SELECT security_id, count(*) AS n FROM mart.v_security_dq_open
                  GROUP BY security_id) dq ON dq.security_id = s.security_id
),
flagged AS (
    SELECT b.*{''.join(', ' + f for f in flags)}
      FROM base b
),
scoped AS (
    SELECT g.*, ({inside}) AS _in FROM flagged g
),
ranked AS MATERIALIZED (
    SELECT f.*{''.join(', ' + r for r in ranks)}
      FROM scoped f
),
funnel AS (
    SELECT {', '.join(counts)}, count(*) FILTER (WHERE {matched}) AS _matched
      FROM ranked r
),
picked AS (
    SELECT {', '.join('r.' + c for c in picked)},
           row_number() OVER (ORDER BY {order}) AS _ord
      FROM ranked r
     WHERE {matched}
     ORDER BY {order}
     LIMIT %(limit)s
)
SELECT fu.*, x.*
  FROM funnel fu
  LEFT JOIN LATERAL (
        SELECT k.*,
               (SELECT l.symbol FROM mart.v_symbol_lookup l
                 WHERE l.security_id = k.security_id AND l.valid_from <= k.as_of_date
                   AND (l.valid_to IS NULL OR l.valid_to >= k.as_of_date)
                 ORDER BY l.is_primary DESC, l.valid_from DESC LIMIT 1) AS symbol
          FROM picked k) x ON true
 ORDER BY x._ord
"""
    return sql, params, steps


def _screen_names(cur, key: str, typed: list[str]) -> list[str]:
    """Sector or industry names as the warehouse spells them; one it does not know
    is refused with the nearest, since screening on it answers "nothing"."""
    table, column = (
        ("ref.sector", "sector_name")
        if key == "sector"
        else (
            "ref.industry",
            "industry_name",
        )
    )
    cur.execute(f"SELECT {column} AS name FROM {table}")
    known = {_norm_name(r["name"]): r["name"] for r in cur.fetchall()}
    out = []
    for name in typed:
        hit = known.get(_norm_name(name))
        if hit is None:
            close = difflib.get_close_matches(
                _norm_name(name), list(known), n=3, cutoff=0.6
            )
            hint = (
                " Did you mean: " + ", ".join(known[c] for c in close) + "?"
                if close
                else ""
            )
            raise DataSourceError(f"Unknown {key} '{name}'.{hint}")
        out.append(hit)
    return list(dict.fromkeys(out))


def _screen_source(cur, spec: dict) -> tuple[str, str, Any, Any, dict]:
    """``(source name, source SQL, as_of_date, refreshed_as_of, params)``: which
    rows the screen reads, resolved against the warehouse."""
    cols = ", ".join(PANEL_COLUMNS)
    day = spec["as_of"]
    if day is None:
        cur.execute(_LATEST_AS_OF_SQL)
        when = cur.fetchone()["d"]
        return (
            _SCREEN_SOURCES["latest"],
            f"SELECT {cols} FROM mart.security_fundamentals_latest",
            when,
            when,
            {},
        )
    if spec["exact_date"]:
        return (
            _SCREEN_SOURCES["exact"],
            f"SELECT {cols} FROM mart.fn_fundamental_snapshot(%(src_day)s::date, "
            "%(src_lag)s::integer)",
            day,
            None,
            {"src_day": day, "src_lag": spec["lag_days"]},
        )
    cur.execute(_PANEL_MONTH_END_SQL, (day,))
    when = cur.fetchone()["d"]
    if when is None:
        cur.execute("SELECT min(as_of_date) AS d FROM mart.fundamental_panel")
        first = cur.fetchone()["d"]
        if first is None:
            raise DataSourceError(
                "mart.fundamental_panel is empty: run `fafnir db refresh-marts`"
            )
        raise DataSourceError(
            f"--as-of {day.isoformat()} is before the panel's first month-end, "
            f"{first.isoformat()}"
        )
    cur.execute("SELECT max(as_of_date) AS d FROM mart.fundamental_panel")
    newest = cur.fetchone()["d"]
    if spec["lag_days"]:
        return (
            _SCREEN_SOURCES["lagged"],
            f"SELECT {cols} FROM mart.fn_fundamental_panel(ARRAY[%(src_day)s::date], "
            "%(src_lag)s::integer)",
            when,
            newest,
            {"src_day": when, "src_lag": spec["lag_days"]},
        )
    return (
        _SCREEN_SOURCES["panel"],
        f"SELECT {cols} FROM mart.fundamental_panel WHERE as_of_date = %(src_day)s",
        when,
        newest,
        {"src_day": when},
    )


def _funnel(row: dict, steps: list[dict], source: str, when, limit, returned) -> list:
    """The funnel's rows from the statement's counts."""
    universe = int(row["_n0"])
    out = [
        {
            "step": f"universe ({source} {_value_text(when) if when else '-'})",
            "kind": "universe",
            "remaining": universe,
            "removed": None,
            "removed_null": None,
        }
    ]
    remaining = universe
    for i, step in enumerate(steps, start=1):
        now = int(row[f"_n{i}"])
        out.append(
            {
                "step": step["label"],
                "kind": step["kind"],
                "remaining": now,
                "removed": remaining - now,
                "removed_null": int(row[f"_z{i}"]) if step["null"] else None,
            }
        )
        remaining = now
    matched = int(row["_matched"])
    out.append(
        {
            "step": "matched",
            "kind": "matched",
            "remaining": matched,
            "removed": None,
            "removed_null": None,
        }
    )
    out.append(
        {
            "step": f"returned (limit {limit:,})" if limit else "returned",
            "kind": "returned",
            "remaining": returned,
            "removed": None,
            "removed_null": None,
        }
    )
    return out


#: Why a served screen cannot be exact-date or lagged. Both run the panel's
#: function over the whole universe on read: 2.0-2.6 s on a synthetic thousand
#: securities, an estimated 15-20 s on production's, against a 30 s
#: statement_timeout (doc/plans/duk-screen.md, open question 1). A month-end and
#: the latest snapshot read materialized views in milliseconds.
_ON_DEMAND_REFUSAL = (
    "{what} computes the whole cross-section on read, so the warehouse answers it "
    "over a direct database connection (a DSN) only, not over its HTTP API or MCP. "
    "Screen a month-end (as-of without it), or connect with a DSN."
)


def _refuse_on_demand(kwargs: dict) -> None:
    """The served screen's guard: no exact-date and no lagged screens."""
    if kwargs.get("exact_date"):
        raise DataSourceError(_ON_DEMAND_REFUSAL.format(what="An exact-date screen"))
    if kwargs.get("lag_days"):
        raise DataSourceError(_ON_DEMAND_REFUSAL.format(what="A lagged screen"))


@_served(guard=_refuse_on_demand)
def cross_section(
    *,
    dsn: str,
    as_of: Optional[str | date] = None,
    exact_date: bool = False,
    lag_days: int = 0,
    universe: Optional[dict] = None,
    where: Optional[list[dict]] = None,
    pct: Optional[list[str]] = None,
    within: str = "sector",
    columns: Optional[list[str]] = None,
    sort: Optional[list[dict]] = None,
    limit: Optional[int] = None,
) -> dict:
    """Screen the whole universe on the factor panel, as known on a date.

    The rows are the source's: every security with statements that traded in the
    week to the date, the dead included (survivorship-free). Without ``as_of``,
    ``mart.security_fundamentals_latest``; with it, the panel's month-end on or
    before it (``mart.fundamental_panel``), or with ``lag_days`` that month-end
    from ``mart.fn_fundamental_panel``, or with ``exact_date`` the date itself
    from ``mart.fn_fundamental_snapshot``.

    In order: ``universe`` filters (sector, industry, exchange, currency, market
    cap, exclusions), then ``pct`` ranks within ``within`` over that universe,
    then ``where`` filters (``[{"column", "op", "value"}]``, ANDed, a NULL never
    passing), then ``sort`` (``[{"column", "descending"}]``, NULLs last,
    ``security_id`` breaking ties; default market cap, largest first) and
    ``limit``. Columns come only from the allowlist (:data:`SCREEN_COLUMNS`);
    today's state (:data:`CONTEXT`) is refused as a filter or sort with ``as_of``.
    Selection only: no scores. ``exact_date`` and ``lag_days`` compute on read and
    are answered over a DSN only: the HTTP API refuses them.

    Returns ``as_of_date``, ``source``, ``lag_days``, ``exact_date``,
    ``refreshed_as_of`` (the materialized source's newest date, None for a
    function read on demand), ``funnel`` (a row per step: ``step``, ``kind``,
    ``remaining``, ``removed``, ``removed_null``), ``matched`` (before the limit),
    ``columns`` and ``frame``: money as ``Decimal``, ratios as floats.
    """
    spec = _screen_request(
        as_of=as_of,
        exact_date=exact_date,
        lag_days=lag_days,
        universe=universe,
        where=where,
        pct=pct,
        within=within,
        columns=columns,
        sort=sort,
        limit=limit,
    )
    with _connect(dsn) as conn, conn.cursor() as cur:
        for key in ("sector", "industry"):
            if key in spec["universe"]:
                spec["universe"][key] = _screen_names(cur, key, spec["universe"][key])
        source = _SCREEN_SOURCES["latest" if spec["as_of"] is None else "panel"]
        try:
            source, source_sql, when, refreshed, src_params = _screen_source(cur, spec)
            sql, params, steps = _screen_sql(spec, source_sql)
            cur.execute(sql, {**params, **src_params})
            rows = [dict(r) for r in cur.fetchall()]
        except Exception as exc:  # noqa: BLE001 -- one case is translated
            if getattr(exc, "sqlstate", None) == _NOT_POPULATED:
                raise DataSourceError(
                    f"{source} has not been refreshed yet: run "
                    "`fafnir db refresh-marts`"
                ) from exc
            raise
    found = [r for r in rows if r.get("_ord") is not None]
    frame = pd.DataFrame(
        [{c: r[c] for c in spec["columns"]} for r in found], columns=spec["columns"]
    )
    funnel = _funnel(rows[0], steps, source, when, spec["limit"], len(found))
    return {
        "as_of_date": when,
        "source": source,
        "lag_days": spec["lag_days"],
        "exact_date": spec["exact_date"],
        "refreshed_as_of": refreshed,
        "funnel": funnel,
        "matched": int(rows[0]["_matched"]),
        "columns": spec["columns"],
        "frame": frame,
    }


# ---------------------------------------------------------------------------
# Ticker history, corporate actions, trading calendar (`duk th` / `ca` / `tc`)
#
# The reads a client keeping its own books needs besides prices: which security
# a ticker named on each day, the splits and dividends at event grain, and the
# venue's sessions. portable reads all three through these commands (its ADR
# 0032), so they return the warehouse's rows as they are -- no resolution ladder,
# no fallback, no rounding -- and leave the policy to the caller.
# ---------------------------------------------------------------------------

# Each period during which a ticker named a security, with the security it named
# as it is described now. `valid_to` is the period's last day (NULL: still open);
# a period starting 1900-01-01 is the "first seen" fallback for a ticker whose
# start fafnir never learned. Periods overlap only where the xref records both.
_TICKER_HISTORY_SQL = """
    SELECT x.symbol, x.security_id, x.valid_from, x.valid_to, x.is_primary,
           p.symbol AS primary_symbol, p.company_name, p.asset_type,
           p.exchange_code, p.currency, p.country, p.cik, p.isin, p.cusip,
           p.is_actively_trading, p.delisted_date
      FROM mart.v_symbol_lookup x
      JOIN mart.v_security_profile p ON p.security_id = x.security_id
     WHERE {who}
       AND (%(end)s::date IS NULL OR x.valid_from <= %(end)s::date)
       AND (%(start)s::date IS NULL OR x.valid_to IS NULL
            OR x.valid_to >= %(start)s::date)
     ORDER BY {order}
"""


@_served
def ticker_history(
    *,
    dsn: str,
    symbol: Optional[str] = None,
    symbols: Optional[list[str]] = None,
    security_ids: Optional[list[int]] = None,
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
) -> list[dict]:
    """The periods of tickers' histories, or of the given securities' tickers.

    With ``symbol`` or ``symbols``, every security each ticker has named
    (matched in any case), the tickers in the order given and each one's
    periods oldest first -- so one read answers for a whole portfolio. With
    ``security_ids``, every ticker those securities have held, oldest first.
    ``start_date`` / ``end_date`` keep the periods that overlap the range.
    """
    tickers = [symbol] if symbol is not None else symbols
    if (tickers is None) == (security_ids is None):
        raise DataSourceError("ticker_history needs symbols or security_ids")
    start = _parse_date(start_date, "start date")
    end = _parse_date(end_date, "end date")
    if start and end and end < start:
        raise DataSourceError(f"the range ends ({end}) before it starts ({start})")
    if tickers is not None:
        value = list(dict.fromkeys(t.strip().upper() for t in tickers))
        who = "upper(x.symbol) = ANY(%(who)s::text[])"
        order = (
            "array_position(%(who)s::text[], upper(x.symbol)), "
            "x.valid_from, x.security_id"
        )
    else:
        value = [int(i) for i in security_ids]
        who = "x.security_id = ANY(%(who)s)"
        order = "x.valid_from, x.security_id, x.symbol"
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            _TICKER_HISTORY_SQL.format(who=who, order=order),
            {"who": value, "start": start, "end": end},
        )
        return [dict(r) for r in cur.fetchall()]


_CORPORATE_ACTIONS_SQL = """
    SELECT ex_date, action_type, split_numerator, split_denominator,
           dividend_amount, currency, record_date, payment_date, declaration_date,
           corporate_action_id, security_id, source, split_kind
      FROM mart.v_corporate_action
     WHERE security_id = %(sid)s
       AND (%(start)s::date IS NULL OR ex_date >= %(start)s::date)
       AND (%(end)s::date IS NULL OR ex_date <= %(end)s::date)
       AND (%(kind)s::text IS NULL OR action_type = %(kind)s::text)
     ORDER BY ex_date, action_type, corporate_action_id
"""
ACTION_TYPES = ("split", "dividend")


@_served
def corporate_actions(
    *,
    dsn: str,
    symbol: Optional[str] = None,
    security_id: Optional[int] = None,
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
    action_type: Optional[str] = None,
) -> dict:
    """One security's splits and cash dividends, one row per event, by ex-date.

    Amounts and ratios stay the ``NUMERIC`` the warehouse stores (``Decimal``).
    Returns ``security_id`` (None: no such security) and ``rows``.

    Raises DataSourceError naming fafnir migration 0033 when the warehouse has no
    ``mart.v_corporate_action`` yet.
    """
    if action_type is not None and action_type not in ACTION_TYPES:
        raise DataSourceError(
            f"Unknown action type '{action_type}': expected split or dividend"
        )
    start = _parse_date(start_date, "start date")
    end = _parse_date(end_date, "end date")
    with _connect(dsn) as conn, conn.cursor() as cur:
        sec_id = _sec_id(cur, symbol, security_id)
        out: dict = {"security_id": sec_id, "rows": []}
        if sec_id is None:
            return out
        try:
            cur.execute(
                _CORPORATE_ACTIONS_SQL,
                {"sid": sec_id, "start": start, "end": end, "kind": action_type},
            )
        except Exception as exc:  # noqa: BLE001 -- one case is translated
            if getattr(exc, "sqlstate", None) == "42P01":
                raise DataSourceError(
                    "this warehouse has no mart.v_corporate_action: it arrives with "
                    "fafnir migration 0033 (`fafnir db migrate` on the host)"
                ) from exc
            raise
        out["rows"] = [dict(r) for r in cur.fetchall()]
    return out


# Every venue with a calendar, and the span it holds. fafnir seeds open days only;
# a closure no rule predicts is a row with is_open false (migration 0022), so a day
# with no row inside the span is a closed day and outside it is unknown.
_CALENDAR_SUMMARY_SQL = """
    SELECT c.exchange_code, x.exchange_name,
           min(c.trade_date) AS first_date, max(c.trade_date) AS last_date,
           count(*) FILTER (WHERE c.is_open) AS open_days,
           count(*) FILTER (WHERE NOT c.is_open) AS closed_days
      FROM ref.trading_calendar c
      LEFT JOIN ref.exchange x ON x.exchange_code = c.exchange_code
     GROUP BY c.exchange_code, x.exchange_name
     ORDER BY c.exchange_code
"""
_CALENDAR_DAYS_SQL = """
    SELECT trade_date AS date, is_open, session_note
      FROM ref.trading_calendar
     WHERE upper(exchange_code) = %(exchange)s
       AND (%(start)s::date IS NULL OR trade_date >= %(start)s::date)
       AND (%(end)s::date IS NULL OR trade_date <= %(end)s::date)
     ORDER BY trade_date
"""

#: What identifies the state of one venue's calendar. ``ref.trading_calendar`` is
#: seeded and corrected by migrations, not loaded by an ingestion run, so it has no
#: run or load time: its state is its content, stated as counts, a span and a
#: SHA-256 over every row (``panel_calendar``'s lineage block, fafnir#396).
_CALENDAR_STATE_SQL = """
    SELECT count(*) AS rows,
           count(*) FILTER (WHERE is_open) AS open_days,
           count(*) FILTER (WHERE NOT is_open) AS closed_days,
           min(trade_date) AS first_date, max(trade_date) AS last_date,
           encode(sha256(convert_to(coalesce(string_agg(
               trade_date::text || '|' || is_open::text || '|'
                   || coalesce(session_note, ''),
               E'\\n' ORDER BY trade_date), ''), 'UTF8')), 'hex') AS content_sha256
      FROM ref.trading_calendar
     WHERE upper(exchange_code) = %(exchange)s
"""


@_served
def calendars(*, dsn: str) -> list[dict]:
    """Each venue's calendar: its span, and how many open and closed days it marks."""
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(_CALENDAR_SUMMARY_SQL)
        return [dict(r) for r in cur.fetchall()]


@_served
def calendar_days(
    *,
    dsn: str,
    exchange: str,
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
) -> list[dict]:
    """``exchange``'s calendar rows from ``start_date`` to ``end_date``: each day it
    marks, open or (an ad-hoc closure) not. No fallback to another venue."""
    start = _parse_date(start_date, "start date")
    end = _parse_date(end_date, "end date")
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            _CALENDAR_DAYS_SQL,
            {"exchange": exchange.strip().upper(), "start": start, "end": end},
        )
        return [dict(r) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# Treasury rates (fafnir migration 0050, ADR 0027)
# ---------------------------------------------------------------------------
_TREASURY_RATES_SQL = """
    WITH rates AS (
        SELECT series_code, yc_tenor, tenor_months, obs_date, value,
               vintage_date, vintage_source
          FROM {relation}
         WHERE yc_tenor IS NOT NULL
           AND (%(start)s::date IS NULL OR obs_date >= %(start)s::date)
           AND (%(end)s::date IS NULL OR obs_date <= %(end)s::date)
    ),
    days AS (
        SELECT obs_date,
               row_number() OVER (ORDER BY obs_date) AS from_first,
               row_number() OVER (ORDER BY obs_date DESC) AS from_last
          FROM (SELECT DISTINCT obs_date FROM rates) d
    )
    SELECT r.obs_date AS date, r.yc_tenor AS tenor, r.tenor_months,
           r.series_code, r.value, r.vintage_date, r.vintage_source
      FROM rates r
      JOIN days d USING (obs_date)
     WHERE %(limit)s::int IS NULL
        OR (%(first)s AND d.from_first <= %(limit)s::int)
        OR (NOT %(first)s AND d.from_last <= %(limit)s::int)
     ORDER BY r.obs_date, r.tenor_months
"""
_TREASURY_TENORS_SQL = """
    SELECT yc_tenor AS tenor, series_code, observations, first_obs_date,
           last_obs_date
      FROM mart.v_treasury_rate_state
     WHERE yc_tenor IS NOT NULL
     ORDER BY tenor_months
"""
_RISK_FREE_SQL = """
    SELECT trade_date AS date, series_code, rate_pct, rate_obs_date, vintage_date,
           vintage_source, rate_carried, days, rf_return
      FROM mart.fn_risk_free(%(start)s::date, %(end)s::date)
     ORDER BY trade_date
"""
_TREASURY_STATE_SQL = """
    SELECT relation,
           max(max_ingestion_run_id) AS max_ingestion_run_id,
           max(latest_loaded_at) AS latest_loaded_at,
           coalesce(sum(observations), 0) AS observations
      FROM mart.v_treasury_rate_state
     GROUP BY relation
     ORDER BY relation
"""


# ---------------------------------------------------------------------------
# The lineage block of a bulk read (ADR 0025 §3)
#
# Every bulk read builds its block here, from a declared list of relations and
# the state of the fact tables behind them, so the block has one shape: the one
# doc/schemas/factor-manifest.schema.json's lineage_block validates, and the one
# fu copies into a run manifest.
# ---------------------------------------------------------------------------
_INPUT_STATE_SQL = """
    SELECT relation, max_ingestion_run_id, latest_loaded_at, row_count
      FROM mart.v_panel_input_state
     WHERE relation = ANY(%(relations)s)
     ORDER BY relation
"""


def _lineage_source(
    relation: str, max_ingestion_run_id, latest_loaded_at, **counts
) -> dict:
    """One fact table's state: its highest ingestion run and latest load (either
    may be None: a table that records no run, or holds nothing), and any counts."""
    return {
        "relation": relation,
        "max_ingestion_run_id": (
            None if max_ingestion_run_id is None else int(max_ingestion_run_id)
        ),
        "latest_loaded_at": (
            None if latest_loaded_at is None else latest_loaded_at.isoformat()
        ),
        **{k: (None if v is None else int(v)) for k, v in counts.items()},
    }


def _input_state(cur, relations: list[str]) -> list[dict]:
    """The state of fact tables a read depends on as a whole, from
    ``mart.v_panel_input_state`` (migration 0053), as lineage sources."""
    cur.execute(_INPUT_STATE_SQL, {"relations": list(relations)})
    return [
        _lineage_source(
            r["relation"],
            r["max_ingestion_run_id"],
            r["latest_loaded_at"],
            rows=r["row_count"],
        )
        for r in cur.fetchall()
    ]


def _lineage(
    read: str, relations: list[str], sources: list[dict], args: dict, **extra
) -> dict:
    """A bulk read's lineage block: the relations it read, the state of each fact
    table behind them, when it ran, the fafnir that served it and its arguments.
    ``extra`` adds read-specific keys (the classification read's map version)."""
    from datetime import timezone

    from fafnir import __version__ as fafnir_version

    return {
        "read": read,
        "relations": list(relations),
        "sources": list(sources),
        **extra,
        "read_at": datetime.now(timezone.utc).isoformat(),
        "fafnir_version": fafnir_version,
        "args": args,
    }


def _no_treasury_rates(exc: Exception) -> Optional[DataSourceError]:
    """A warehouse older than migration 0050 has none of these relations."""
    if getattr(exc, "sqlstate", None) in ("42P01", "42883"):
        return DataSourceError(
            "this warehouse holds no treasury rates: they arrive with fafnir "
            "migration 0050 (`fafnir db migrate`, then `fafnir ingest rates "
            "--backfill`, on the host). `duk -S fmp yc` reads FMP's curve"
        )
    return None


@_served
def treasury_rates(
    *,
    dsn: str,
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
    limit: Optional[int] = None,
    as_of: Optional[str | date] = None,
) -> dict:
    """The stored Treasury curve: constant-maturity yields, percent per annum.

    ``rows`` is one row per observation date and tenor that holds a value:
    ``date``, ``tenor`` (the name ``duk yc`` prints), ``tenor_months``,
    ``series_code``, ``value`` (the decimal as published), ``vintage_date`` and
    ``vintage_source``. ``tenors`` says what the warehouse holds for each tenor,
    so a caller can tell a tenor that is absent from one with no value that day.

    ``limit`` keeps that many observation dates: the first with a start date and
    no end date, else the last (as ``yc`` does on FMP). ``as_of`` reads the curve
    as it was known on that date: each value at its latest vintage published on
    or before it, and no observation first published after it. Without it, the
    latest vintage of everything.
    """
    start = _parse_date(start_date, "start date")
    end = _parse_date(end_date, "end date")
    known = _parse_date(as_of, "as-of date")
    if limit is not None and limit <= 0:
        raise DataSourceError("limit must be a positive number of dates")
    with _connect(dsn) as conn, conn.cursor() as cur:
        source, rows, tenors, _ = _read_treasury_curve(
            cur, start=start, end=end, limit=limit, as_of=known
        )
    return {
        "source": source,
        "as_of": known,
        "rows": rows,
        "tenors": tenors,
    }


def _read_treasury_curve(
    cur,
    *,
    start: Optional[date],
    end: Optional[date],
    limit: Optional[int] = None,
    as_of: Optional[date] = None,
    state: bool = False,
) -> tuple[str, list[dict], list[dict], list[dict]]:
    """The curve's rows and what each tenor holds, in one transaction: the relation
    read (``mart.v_treasury_rate``, or ``mart.fn_treasury_rate_as_of`` with
    ``as_of``), the rows, the tenors and, with ``state``, the stored observations'
    state as lineage sources (``panel_treasury_rates``' block). The reads behind
    :func:`treasury_rates` and ``duk.datasource.panels.panel_treasury_rates``."""
    relation = (
        "mart.fn_treasury_rate_as_of(%(as_of)s::date)"
        if as_of is not None
        else "mart.v_treasury_rate"
    )
    params = {
        "start": start,
        "end": end,
        "limit": limit,
        "first": start is not None and end is None,
        "as_of": as_of,
    }
    try:
        cur.execute(_TREASURY_RATES_SQL.format(relation=relation), params)
        rows = [dict(r) for r in cur.fetchall()]
        cur.execute(_TREASURY_TENORS_SQL)
        tenors = [dict(r) for r in cur.fetchall()]
        sources = []
        if state:
            cur.execute(_TREASURY_STATE_SQL)
            sources = [
                _lineage_source(
                    s["relation"],
                    s["max_ingestion_run_id"],
                    s["latest_loaded_at"],
                    observations=s["observations"],
                )
                for s in cur.fetchall()
            ]
    except Exception as exc:  # noqa: BLE001 -- one case is translated
        refusal = _no_treasury_rates(exc)
        if refusal is not None:
            raise refusal from exc
        raise
    return relation.split("(")[0], rows, tenors, sources


@_served
def rates(
    *,
    dsn: str,
    start_date: str | date,
    end_date: str | date,
) -> dict:
    """The daily risk-free rate and return per NYSE session, with a lineage block.

    The bulk read ``fu`` takes its risk-free series from (fafnir ADR 0025).
    ``rows``: ``date``, ``series_code``, ``rate_pct`` (the bill's discount rate,
    percent), ``rate_obs_date`` and ``vintage_date`` (the observation used and
    when it was published: always before ``date``), ``vintage_source``,
    ``rate_carried`` (the observation is more than two sessions old), ``days``
    (calendar days from the previous session) and ``rf_return`` (the session's
    simple return, a decimal fraction). A session with no rate published before
    it has NULL rate and return, never zero.

    ``lineage`` names the relations read and what identifies the state of the
    stored observations (their highest ingestion run and latest load), the time of
    the read, the fafnir that served it and the arguments.
    """
    start = _parse_date(start_date, "start date")
    end = _parse_date(end_date, "end date")
    if start is None or end is None:
        raise DataSourceError("rates needs a start date and an end date")
    if end < start:
        raise DataSourceError(f"end date {end} precedes start date {start}")
    with _connect(dsn) as conn, conn.cursor() as cur:
        try:
            cur.execute(_RISK_FREE_SQL, {"start": start, "end": end})
            rows = [dict(r) for r in cur.fetchall()]
            cur.execute(_TREASURY_STATE_SQL)
            state = [dict(r) for r in cur.fetchall()]
        except Exception as exc:  # noqa: BLE001 -- one case is translated
            refusal = _no_treasury_rates(exc)
            if refusal is not None:
                raise refusal from exc
            raise
    return {
        "rows": rows,
        "lineage": _lineage(
            "rates",
            [
                "mart.fn_risk_free",
                "mart.v_treasury_rate_vintage",
                "mart.v_treasury_rate_state",
                "ref.trading_calendar",
            ],
            # The fact tables behind the read, as the warehouse names them: this
            # module connects as a mart-only role and reads their state from mart.
            [
                _lineage_source(
                    s["relation"],
                    s["max_ingestion_run_id"],
                    s["latest_loaded_at"],
                    observations=s["observations"],
                )
                for s in state
            ],
            {"start_date": start.isoformat(), "end_date": end.isoformat()},
        ),
    }


_CLASSIFICATION_AS_OF_SQL = """
    SELECT c.security_id, 'sic'::text AS scheme, c.sic_code AS code, c.valid_from,
           c.knowledge_source, c.source_ref, c.ff49_code, c.ff49_name,
           c.model_industry
      FROM mart.fn_classification_as_of(%(as_of)s, %(map_version)s) c
     WHERE %(ids)s::bigint[] IS NULL OR c.security_id = ANY(%(ids)s::bigint[])
     ORDER BY c.security_id
"""

_CLASSIFICATION_INTERVALS_SQL = """
    SELECT h.security_id, h.scheme, h.code, h.valid_from, h.valid_to,
           h.knowledge_source, h.source_ref, m.ff49_code, m.ff49_name,
           m.model_industry
      FROM mart.v_classification_history h
      LEFT JOIN ref.industry_map m
        ON m.map_version = %(map_version)s AND m.scheme = h.scheme
       AND m.code = h.code
     WHERE %(ids)s::bigint[] IS NULL OR h.security_id = ANY(%(ids)s::bigint[])
     ORDER BY h.security_id, h.scheme, h.valid_from
"""

_CLASSIFICATION_STATE_SQL = """
    SELECT relation, intervals, securities, max_ingestion_run_id, latest_loaded_at
      FROM mart.v_classification_state
"""

_INDUSTRY_MAP_VERSION_SQL = """
    SELECT map_version, provenance, source_sha256, codes, loaded_at
      FROM mart.v_industry_map_version
     WHERE map_version = %(map_version)s
"""


def _no_classification(exc: Exception) -> Optional[DataSourceError]:
    """A warehouse older than migration 0052 has none of these relations."""
    if getattr(exc, "sqlstate", None) in ("42P01", "42883"):
        return DataSourceError(
            "this warehouse holds no classification history: it arrives with "
            "fafnir migration 0052 (`fafnir db migrate`, then `fafnir ingest "
            "classification --backfill`, on the host)"
        )
    return None


@_served
def classification(
    *,
    dsn: str,
    as_of: Optional[str | date] = None,
    security_ids: Optional[list[int]] = None,
    map_version: Optional[str] = None,
) -> dict:
    """Industry classification intervals from SEC EDGAR, with a lineage block.

    The read ``fu`` takes its industries from (fafnir ADR 0025, 0028). ``rows``:
    ``security_id``, ``scheme`` (``sic``), ``code``, ``valid_from`` and
    ``valid_to`` (inclusive; None while open; whole history only),
    ``knowledge_source``
    (``filed``; ``carried_back`` for the stretch before a security's first
    matched filing, known only from a later one), ``source_ref`` (the filing's
    accession number) and, with ``map_version``, ``ff49_code``, ``ff49_name`` and
    ``model_industry`` (None where the version does not map the code).

    Without ``as_of``, every interval: the whole history, for a caller that joins
    as of each date itself. With it, the one interval in force on that date per
    security, without ``valid_to``: when it ends is known only after the date, and
    an as-of answer must not carry it. A security with none is absent.
    ``security_ids`` narrows either.

    ``lineage`` names the relations read, what identifies the state of the
    history (its size, highest ingestion run and latest load), the map version's
    provenance and file hash when one is named, the time of the read, the fafnir
    that served it and the arguments. A map version that is not loaded is refused,
    never read as all-unmapped.
    """
    known = _parse_date(as_of, "as-of date")
    ids = None
    if security_ids is not None:
        try:
            ids = sorted({int(i) for i in security_ids})
        except (TypeError, ValueError):
            raise DataSourceError("security_ids must be whole numbers") from None
    params = {"as_of": known, "map_version": map_version, "ids": ids}
    sql = _CLASSIFICATION_AS_OF_SQL if known else _CLASSIFICATION_INTERVALS_SQL
    with _connect(dsn) as conn, conn.cursor() as cur:
        try:
            mapping = None
            if map_version is not None:
                cur.execute(_INDUSTRY_MAP_VERSION_SQL, params)
                mapping = cur.fetchone()
                if mapping is None:
                    raise DataSourceError(
                        f"no industry map version {map_version!r} is loaded "
                        "(`fafnir classification map load`)"
                    )
            cur.execute(sql, params)
            rows = [dict(r) for r in cur.fetchall()]
            cur.execute(_CLASSIFICATION_STATE_SQL)
            state = [dict(r) for r in cur.fetchall()]
        except DataSourceError:
            raise
        except Exception as exc:  # noqa: BLE001 -- one case is translated
            refusal = _no_classification(exc)
            if refusal is not None:
                raise refusal from exc
            raise
    relations = (
        ["mart.fn_classification_as_of", "mart.v_classification_history"]
        if known
        else ["mart.v_classification_history"]
    )
    relations += ["mart.v_classification_state"]
    if map_version is not None:
        relations += ["ref.industry_map", "mart.v_industry_map_version"]
    return {
        "rows": rows,
        "lineage": _lineage(
            "classification",
            relations,
            [
                _lineage_source(
                    s["relation"],
                    s["max_ingestion_run_id"],
                    s["latest_loaded_at"],
                    intervals=s["intervals"],
                    securities=s["securities"],
                )
                for s in state
            ],
            {
                "as_of": None if known is None else known.isoformat(),
                "security_ids": ids,
                "map_version": map_version,
            },
            map=(
                None
                if mapping is None
                else {
                    "map_version": mapping["map_version"],
                    "provenance": mapping["provenance"],
                    "source_sha256": mapping["source_sha256"],
                    "codes": int(mapping["codes"]),
                }
            ),
        ),
    }


# The duk factor API (roadmap M7) likewise, and the indicator reads (EI-6): their
# reads register themselves here.
# The bulk panel reads (ADR 0025) live in their own module and register themselves
# in SERVED_READS when it loads. Loaded here, last, so that every importer of this
# module, the HTTP API's server among them, serves them.
from duk.datasource import factors as _factors  # noqa: E402
from duk.datasource import forecasts as _forecasts  # noqa: E402
from duk.datasource import funds as _funds  # noqa: E402
from duk.datasource import macro as _macro  # noqa: E402
from duk.datasource import panels as _panels  # noqa: E402
from duk.datasource import tips as _tips  # noqa: E402


def __getattr__(name: str):
    """``db.panel_prices``, ``db.factor_exposures`` and the other reads that live
    in their own modules, as every served read is reached here (``getattr(db,
    name)`` for a name in :data:`SERVED_READS`). Looked up on use: those modules
    may still be loading when this one finishes."""
    if name in SERVED_READS:
        for module in (_panels, _factors, _forecasts, _macro, _tips, _funds):
            if hasattr(module, name):
                return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
