"""
The tool implementations, free of any MCP SDK import.

Every function here takes plain arguments and returns a plain dict, so the whole
surface -- argument validation, row caps, truncation, error wording -- is testable
without an SDK installed and without a database for most of it. :mod:`fafnir_mcp.server`
is the adapter that registers these; it holds no logic of its own.

Reads reuse ``duk.datasource.db`` wherever one exists there, exactly as
``extending.md`` prescribes and ADR 0008 repeats: *"reuse fafnir.db.repository read
functions or the duk.datasource.db adapters rather than re-implementing SQL."* An
agent and a person asking for the same series must get the same rows, and the only
way to guarantee that is for it to be the same query.

The ops-profile tools have no ``duk`` counterpart -- ``duk`` reads ``mart`` and
these read ``ops`` and ``landing`` -- so their SQL is here, parameterized, with the
relation names fixed in the source rather than assembled from arguments.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Optional

from fafnir_mcp.errors import ToolError, connection_error
from fafnir_mcp.results import (
    DEFAULT_MAX_ROWS,
    SQL_MAX_ROWS,
    clamp_limit,
    envelope,
    jsonable,
)
from fafnir_mcp.sqlguard import validate_select

# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


def _connect(dsn: str, *, read_only: bool = False):
    """Open a psycopg connection, translating failure into a ToolError.

    One connection per call, matching ``duk.datasource.db``. A pool would save a
    few milliseconds over a Unix socket and cost a lifecycle to get wrong: a
    connection held across calls can sit in an aborted transaction, which is
    exactly what ``idle_in_transaction_session_timeout`` on the role exists to
    reap. Cheap and stateless is the better trade here.
    """
    if not dsn:
        raise ToolError(
            "no DSN configured. Set FAFNIR_DSN in the MCP server's environment "
            "(see doc/agent.md), or [database].dsn in ~/.fafnirrc."
        )
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:  # pragma: no cover
        raise ToolError(
            "the fafnir MCP server requires psycopg. Install with: "
            "pip install 'fafnir[mcp]'"
        ) from exc
    try:
        conn = psycopg.connect(dsn, row_factory=dict_row)
    except Exception as exc:  # noqa: BLE001 -- re-raised as a structured message
        raise connection_error(exc, dsn) from None
    if read_only:
        # The second of the two independent write barriers (ADR 0010). The first is
        # the role itself, which holds no write privilege; this one also catches the
        # statements that write while looking like reads -- SELECT ... INTO, a
        # data-modifying CTE -- which no lexer should be trusted to spot.
        conn.read_only = True
    return conn


def _parse_date(value: Optional[str], label: str) -> Optional[dt.date]:
    """ISO in, ``date`` out. ADR 0008: dates in, dates out, ISO."""
    if value is None or value == "":
        return None
    if isinstance(value, dt.date):
        return value
    try:
        return dt.datetime.strptime(str(value), "%Y-%m-%d").date()
    except ValueError:
        raise ToolError(
            f"{label} must be an ISO date (YYYY-MM-DD), got {value!r}"
        ) from None


def _require_symbol(symbol: str) -> str:
    if not symbol or not str(symbol).strip():
        raise ToolError("symbol is required")
    return str(symbol).strip().upper()


def _resolve_or_raise(dsn: str, symbol: str) -> int:
    """The security_id for a ticker or identifier. See :func:`_resolve_named`."""
    return _resolve_named(dsn, symbol)[1]


def _resolve_named(dsn: str, symbol: str) -> tuple[str, int]:
    """Resolve a ticker or identifier to ``(ticker, security_id)``, or say why not.

    ``cik:``/``isin:``/``cusip:`` is accepted here for the same reason ``duk`` takes
    it: an agent reading a filing or a holdings file has the identifier and not the
    ticker. It is also the only way this stays consistent -- ``resolve_symbol`` goes
    through ``duk.datasource.db.resolve_company``, which understands the prefixes,
    so a surface that took ``cik:51143`` for one tool and not the next would be an
    accident rather than a decision.
    """
    from duk import identifiers
    from duk.datasource.db import _connect as _duk_connect
    from duk.datasource.db import _resolve_by_identifier, _resolve_security_id

    symbol = _require_symbol(symbol)
    try:
        identifier = identifiers.parse(symbol)
    except identifiers.IdentifierError as exc:
        raise ToolError(str(exc)) from None

    resolved = identifier.value
    try:
        with _duk_connect(dsn) as conn, conn.cursor() as cur:
            if identifier.is_ticker:
                sec_id = _resolve_security_id(cur, identifier.value)
            else:
                match = _one_candidate(
                    identifier, _resolve_by_identifier(cur, identifier)
                )
                resolved, sec_id = str(match["symbol"]), int(match["security_id"])
    except (ToolError, KeyboardInterrupt):
        raise
    except Exception as exc:  # noqa: BLE001
        raise connection_error(exc, dsn) from None
    if sec_id is None:
        raise ToolError(
            f"no security matches '{symbol}'. The resolver tries the live ticker, "
            f"then the primary symbol, then a ticker the security used to trade "
            f"under -- so this symbol is in none of them. Check the spelling, or "
            f"use screen_securities to find it by name."
        )
    return resolved, sec_id


def _one_candidate(identifier, candidates: list[dict]) -> dict:
    """The single security an identifier names, or an error naming the choice.

    Never the first of several. A CIK identifies an ISSUER, so two share classes
    under one CIK is the ordinary case; picking one would answer about GOOG when
    the caller meant GOOGL, and an agent has no way to notice.
    """
    if not candidates and identifier.scheme == "ticker_at":
        raise ToolError(
            f"no security traded as {identifier.value} on "
            f"{identifier.as_of.isoformat()}. The plain ticker means its holder now."
        )
    if not candidates:
        raise ToolError(
            f"no security carries {identifier.describe()}. The warehouse loads "
            f"CIK/ISIN/CUSIP from the vendor profile, so a security it has never "
            f"profiled carries none of them -- try the ticker."
        )
    if len(candidates) > 1:
        tickers = ", ".join(str(c.get("symbol")) for c in candidates)
        raise ToolError(
            f"{identifier.describe()} matches {len(candidates)} securities "
            f"({tickers}). Call again with one of those tickers."
        )
    return candidates[0]


def _last_trade_date(dsn: str, security_id: int) -> Optional[dt.date]:
    """The most recent bar the warehouse holds for a security, or None.

    Read from the raw view: the adjusted view derives from it and spans the same
    dates, so one query answers for both series.
    """
    rows = _query(
        dsn,
        "SELECT max(trade_date) AS last_date FROM mart.v_daily_price_raw "
        "WHERE security_id = %s",
        (security_id,),
    )
    return rows[0]["last_date"] if rows else None


def _dataframe_rows(df) -> list[dict]:
    """A duk DataFrame as row dicts, without the two pandas artifacts.

    ``reset_index`` is the obvious way to turn a duk frame into records and gets
    both of these wrong, so neither is theoretical:

    * **An unnamed index becomes a column called ``index``.** duk's price frames
      are date-indexed and reset cleanly to a ``date`` column, but ``screen`` and
      the ``list_*`` frames carry a default RangeIndex -- which arrives at an agent
      as ``"index": 0``, a field that means nothing and invites being cited.
      Reset only when the index is named, i.e. when it carries information.
    * **A daily bar's date becomes a midnight timestamp.** ``price_history`` builds
      its index with ``pd.to_datetime``, so a trade date serialises as
      ``2024-01-02T00:00:00``. That is not what ADR 0008 means by ISO dates, and
      the false precision is worse than ugly: a bar is a session, not an instant,
      and an agent doing date arithmetic on it across a timezone would be wrong.
      Coerced back to ``date`` here rather than in :func:`jsonable`, which must not
      assume every midnight timestamp is really a date.
    """
    if df is None or getattr(df, "empty", True):
        return []

    frame = df
    if frame.index.name is not None:
        frame = frame.reset_index()
        if hasattr(frame[frame.columns[0]], "dt"):
            first = frame.columns[0]
            try:
                frame[first] = frame[first].dt.date
            except (AttributeError, TypeError):  # pragma: no cover -- not datetimes
                pass

    return [
        {str(k): jsonable(v) for k, v in record.items()}
        for record in frame.to_dict(orient="records")
    ]


# ---------------------------------------------------------------------------
# read profile -- mart and ref only, backed by duk.datasource.db
# ---------------------------------------------------------------------------


def resolve_symbol(*, dsn: str, symbol: str, as_of: Optional[str] = None) -> dict:
    """Resolve a ticker to a security, reporting a rename when that is the hit.

    With ``as_of``, the security that traded under the ticker on that date (#80):
    a ticker is reused across issuers, and the bare ticker means its holder now.
    Spelled ``symbol="CC@2008-06-30"`` it means the same, and every tool that takes
    a symbol accepts that form.
    """
    from duk import identifiers
    from duk.datasource.db import resolve_company

    symbol = _require_symbol(symbol)
    if as_of:
        day = _parse_date(as_of, "as_of")
        if "@" in symbol or ":" in symbol:
            raise ToolError("as_of takes a plain ticker, e.g. symbol='CC'")
        symbol = f"{symbol}@{day.isoformat()}"
    try:
        candidates = resolve_company(dsn=dsn, query=symbol)
    except identifiers.IdentifierError as exc:
        raise ToolError(str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise connection_error(exc, dsn) from None
    if not candidates:
        if "@" in symbol:
            raise ToolError(f"no security traded as {symbol.replace('@', ' on ')}")
        raise ToolError(f"no security matches '{symbol}'")
    return envelope(candidates, matched=symbol)


def price_history(
    *,
    dsn: str,
    symbol: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    adjusted: bool = False,
    limit: Optional[int] = None,
) -> dict:
    """Daily OHLCV for one security, raw (as traded) or split/dividend adjusted.

    ``adjusted`` is a required decision rather than a default, and the returned
    envelope repeats it: a raw series shows a split as a real jump (ADR 0001,
    ADR 0004), and an agent that mistakes one for the other reports a 4:1 split as
    a 75% crash. Saying which series this is, in the payload, is cheap insurance.
    """
    from duk.datasource.db import price_history as _duk_price_history

    symbol = _require_symbol(symbol)
    start = _parse_date(start_date, "start_date")
    end = _parse_date(end_date, "end_date")
    if start and end and start > end:
        raise ToolError(f"start_date {start} is after end_date {end}")

    # Every argument is validated before the database is touched. Cheap, but also
    # the difference between "limit must be at least 1" and a connection error from
    # a resolve that should never have been attempted -- and an agent reading the
    # second one will go looking at the warehouse instead of at its own call.
    requested = clamp_limit(limit, DEFAULT_MAX_ROWS) if limit is not None else None

    # Resolve first, so an unknown ticker is an ERROR that explains the ladder
    # rather than an empty result set. duk returns an empty frame for a symbol it
    # cannot resolve -- right for a CLI, where the user can see they typed ABCD and
    # there is no ABCD, and wrong here: "rows: []" reads as "the warehouse holds no
    # bars for this security", which is a different and much more alarming claim.
    # The resolved id is reused below rather than resolved twice -- and handed to
    # duk instead of the argument, so an identifier does not get re-resolved as if
    # it were a ticker, and a reused ticker cannot land on its current owner.
    symbol, sec_id = _resolve_named(dsn, symbol)

    # `limit` is handed to duk rather than applied to the result, so it means the
    # MOST RECENT n bars. Capping the envelope instead would return the EARLIEST n,
    # which for a price series is not a smaller answer but a different and usually
    # useless one: "the last 10 bars of AAPL" would come back as ten days from 1985.
    # ...and when no end_date is given, the window is anchored to the security's
    # OWN last bar rather than to today. This is a deliberate divergence from
    # `duk -S db ph -n`, which defaults end_date to today because it was designed
    # against a live API where today is always the last bar.
    #
    # Against a warehouse that is not true, and the cases where it is false are
    # exactly the ones being investigated: a delisted security whose last bar is
    # from 2019, or a `stale` flag on a security that stopped updating three weeks
    # ago. duk returns an empty frame for both -- correct by its own contract and
    # useless here, since "no rows" reads as "no data held" when the truth is "no
    # data in the last fifteen calendar days". An agent triaging staleness needs
    # the final bars, which is what makes this the right default for this surface.
    #
    # Parity with duk on an explicit date range is untouched, and is what the
    # integration test asserts (ADR 0008 implementation note 3).
    if requested is not None and end is None:
        anchor = _last_trade_date(dsn, sec_id)
        if anchor is None:
            return envelope(
                [],
                symbol=symbol,
                series="adjusted" if adjusted else "raw",
                note="the warehouse holds no bars for this security",
            )
        end = anchor

    try:
        df = _duk_price_history(
            dsn=dsn,
            symbol=symbol,
            security_id=sec_id,
            start_date=start.isoformat() if start else None,
            end_date=end.isoformat() if end else None,
            frequency="day",
            limit=requested,
            fields=None,
            adjusted=bool(adjusted),
        )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None

    rows = _dataframe_rows(df)
    return envelope(
        rows,
        max_rows=DEFAULT_MAX_ROWS,
        symbol=symbol,
        series="adjusted" if adjusted else "raw",
        note=(
            "Split/dividend adjusted, point-in-time stable."
            if adjusted
            else "UNADJUSTED, as traded -- a split shows as a real jump."
        ),
    )


#: The most securities one market_cap_history call reads: an index's constituents,
#: not the universe.
MAX_MARKET_CAP_SYMBOLS = 1000


def market_cap_history(
    *,
    dsn: str,
    symbols: list[str] | str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """Daily market cap for one or more securities -- ``duk mc --exact``'s rows.

    Derived on read (migration 0042, ADR 0019 §5): the raw close x the shares of the
    latest balance sheet in force that day, in that day's share terms, x SF1's
    share factor. Numbers are exact decimal strings (:func:`jsonable`). A day with
    no count in force is left out, and a security with none at all is named in
    ``missing``. As in :func:`price_history`, ``limit`` without an ``end_date``
    counts back from the securities' last bar, not from today.
    """
    from duk import identifiers
    from duk.datasource.db import market_cap_rows, resolve_symbols

    if isinstance(symbols, str):
        symbols = [symbols]
    wanted = list(dict.fromkeys(_require_symbol(s) for s in (symbols or [])))
    if not wanted:
        raise ToolError("symbols is required: one or more tickers or identifiers")
    if len(wanted) > MAX_MARKET_CAP_SYMBOLS:
        raise ToolError(
            f"at most {MAX_MARKET_CAP_SYMBOLS} symbols per call, got {len(wanted)}"
        )
    start = _parse_date(start_date, "start_date")
    end = _parse_date(end_date, "end_date")
    if start and end and start > end:
        raise ToolError(f"start_date {start} is after end_date {end}")
    requested = clamp_limit(limit, DEFAULT_MAX_ROWS) if limit is not None else None

    # Tickers on one connection (a constituent list is hundreds); an identifier
    # through _resolve_named, which explains an ambiguous or unknown one.
    tickers = []
    for s in wanted:
        try:
            if identifiers.parse(s).is_ticker:
                tickers.append(s)
        except identifiers.IdentifierError as exc:
            raise ToolError(str(exc)) from None
    try:
        by_ticker = resolve_symbols(dsn=dsn, symbols=tickers) if tickers else {}
    except Exception as exc:  # noqa: BLE001
        raise connection_error(exc, dsn) from None
    unknown = [t for t in tickers if by_ticker.get(t) is None]
    if unknown:
        raise ToolError(
            f"no security matches {', '.join(unknown)}. The resolver tries the live "
            "ticker, then the primary symbol, then a former ticker; use "
            "resolve_symbol or screen_securities to find one by name."
        )
    named: dict[int, str] = {}
    for s in wanted:
        name, sid = (s, by_ticker[s]) if s in by_ticker else _resolve_named(dsn, s)
        named.setdefault(int(sid), name)

    if requested is not None and end is None:
        anchors = [d for d in (_last_trade_date(dsn, sid) for sid in named) if d]
        if not anchors:
            return envelope(
                [],
                securities=_named_list(named),
                missing=list(named.values()),
                note="the warehouse holds no bars for these securities",
            )
        end = max(anchors)

    try:
        found = market_cap_rows(
            dsn=dsn,
            security_ids=list(named),
            start_date=start.isoformat() if start else None,
            end_date=end.isoformat() if end else None,
            limit=requested,
        )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    rows = [{"symbol": named[int(r["security_id"])], **r} for r in found]
    held = {int(r["security_id"]) for r in found}
    return envelope(
        rows,
        max_rows=DEFAULT_MAX_ROWS,
        securities=_named_list(named),
        missing=[name for sid, name in named.items() if sid not in held],
        note=(
            "Market cap = the RAW close x shares_outstanding (the latest balance "
            "sheet in force that day, filed within two years, in that day's share "
            "terms) x share_factor (SF1's: an ADR's ratio, a multi-class issuer's "
            "primary class). In the trading currency; never adjusted. fiscal_date "
            "and known_from name the balance sheet. A fund, an ETF or a secondary "
            "share class has none: its issuer's primary class counts every class."
        ),
    )


def _named_list(named: dict[int, str]) -> list[dict]:
    return [{"symbol": name, "security_id": sid} for sid, name in named.items()]


def screen_securities(
    *,
    dsn: str,
    sector: Optional[list[str]] = None,
    industry: Optional[list[str]] = None,
    exchange: Optional[str] = None,
    country: Optional[str] = None,
    market_cap_more_than: Optional[float] = None,
    market_cap_less_than: Optional[float] = None,
    is_etf: Optional[bool] = None,
    is_fund: Optional[bool] = None,
    is_actively_trading: Optional[bool] = None,
    include_delisted: bool = False,
    limit: Optional[int] = None,
) -> dict:
    """Screen securities from ``mart.security_latest``.

    Two properties of that relation an agent has to know, so they are in the
    envelope rather than only in the docs: it is a MATERIALIZED view refreshed by
    ``fafnir db refresh-marts``, so it lags the last load; and delisted securities
    are retained by design (no survivorship bias). The screen returns actively
    trading securities unless ``include_delisted`` (both) or ``is_actively_trading``
    (false: only those that stopped) says otherwise (#79).
    """
    from duk.datasource.db import screen

    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    try:
        df = screen(
            dsn=dsn,
            sector=sector,
            industry=industry,
            exchange=exchange,
            country=country,
            marketCapMoreThan=market_cap_more_than,
            marketCapLowerThan=market_cap_less_than,
            isEtf=is_etf,
            isFund=is_fund,
            isActivelyTrading=is_actively_trading,
            includeDelisted=include_delisted,
            limit=cap + 1,
        )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None

    return envelope(
        _dataframe_rows(df),
        max_rows=cap,
        source="mart.security_latest",
        note=(
            "Refresh-lagged (materialized; refreshed by `fafnir db refresh-marts`). "
            "Actively trading securities only unless include_delisted=true; the "
            "warehouse retains every delisted security."
        ),
    )


#: ``factor_screen``'s limit when none is given: a screen's purpose is a shortlist,
#: and context is finite. ``matched`` and ``truncated`` say when there were more.
SCREEN_DEFAULT_LIMIT = 50


def _plain_float(value: Any) -> Any:
    """NaN is a missing value in a frame, and has no JSON literal: null."""
    if isinstance(value, float) and value != value:
        return None
    return value


def factor_screen(
    *,
    dsn: str,
    as_of: Optional[str] = None,
    sector: Optional[list[str]] = None,
    industry: Optional[list[str]] = None,
    exchange: Optional[str] = None,
    currency: Optional[str] = None,
    min_market_cap: Optional[float | str] = None,
    max_market_cap: Optional[float | str] = None,
    exclude_currency_mismatch: bool = False,
    exclude_estimated: bool = False,
    exclude_dq: bool = False,
    where: Optional[list[dict]] = None,
    pct: Optional[list[str]] = None,
    within: str = "sector",
    columns: Optional[list[str]] = None,
    sort: Optional[list[dict]] = None,
    limit: Optional[int] = None,
) -> dict:
    """Screen the whole universe on the factor panel, as known on a date.

    ``duk sc``'s read (``duk.datasource.db.cross_section``), so an agent and a
    person screening alike get the same rows: universe filters, then ranks
    (``pct`` within ``within``), then ``where`` filters (``{column, op, value}``),
    then ``sort`` (``{column, descending}``) and the limit. Arguments are checked
    before any connection is opened.

    No exact-date or lagged screens: they compute the whole cross-section on read,
    so the warehouse answers them over a direct connection only (``duk sc`` with a
    DSN). An agent screens the latest snapshot or a month-end.
    """
    from duk.datasource.db import cross_section

    cap = clamp_limit(
        SCREEN_DEFAULT_LIMIT if limit is None else limit, DEFAULT_MAX_ROWS
    )
    day = _parse_date(as_of, "as_of")
    if where is not None and not isinstance(where, list):
        raise ToolError("where must be a list of {column, op, value} objects")
    if sort is not None and not isinstance(sort, list):
        raise ToolError("sort must be a list of {column, descending} objects")
    universe = {
        "sector": sector,
        "industry": industry,
        "exchange": exchange,
        "currency": currency,
        "min_mcap": min_market_cap,
        "max_mcap": max_market_cap,
        "exclude_currency_mismatch": exclude_currency_mismatch,
        "exclude_estimated": exclude_estimated,
        "exclude_dq": exclude_dq,
    }
    try:
        found = cross_section(
            dsn=dsn,
            as_of=day,
            universe={k: v for k, v in universe.items() if v not in (None, False)},
            where=where,
            pct=pct,
            within=within,
            columns=columns,
            sort=sort,
            limit=cap + 1,
        )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None

    rows = [
        {k: _plain_float(v) for k, v in row.items()}
        for row in _dataframe_rows(found["frame"])
    ]
    when = found["as_of_date"]
    refreshed = found["refreshed_as_of"]
    funnel = found["funnel"]
    if len(rows) > cap:
        # The read ran with cap + 1 to learn whether there were more; the funnel
        # reports what this envelope returns.
        funnel = [
            (
                {**f, "step": f"returned (limit {cap:,})", "remaining": cap}
                if f["kind"] == "returned"
                else f
            )
            for f in funnel
        ]
    note = (
        "Every factor as known at as_of_date; a NULL never passes a filter and "
        "ranks are within the universe filters only. Classification "
        "(sector_name, industry_name) and the open DQ flags are today's, as are "
        "feed_frozen_on and delisted_date. matched is the count before the "
        "limit. Values are the panel's, unscored and unwinsorized (ADR 0019)."
    )
    return envelope(
        rows,
        max_rows=cap,
        as_of_date=when.isoformat() if when else None,
        source=found["source"],
        lag_days=found["lag_days"],
        exact_date=found["exact_date"],
        refreshed_as_of=refreshed.isoformat() if refreshed else None,
        matched=found["matched"],
        funnel=funnel,
        note=note,
    )


def list_sectors(*, dsn: str) -> dict:
    from duk.datasource.db import list_sectors as _duk

    try:
        return envelope(_dataframe_rows(_duk(dsn=dsn)))
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None


def list_industries(*, dsn: str) -> dict:
    from duk.datasource.db import list_industries as _duk

    try:
        return envelope(_dataframe_rows(_duk(dsn=dsn)))
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None


def security_profile(*, dsn: str, symbol: str) -> dict:
    """The full company summary duk assembles for ``duk ls <ticker>``.

    Profile, coverage, corporate-action summary, last raw bar and open DQ flags in
    one call, because those are the five things needed to answer "what does the
    warehouse hold on this, and can I trust it?" and five round trips to ask it is
    four too many.
    """
    from duk.datasource.db import company_summary

    sec_id = _resolve_or_raise(dsn, symbol)
    try:
        summary = company_summary(dsn=dsn, security_id=sec_id)
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None

    # adjusted_prices is a DataFrame of up to five years of bars -- duk computes
    # trailing statistics from it. Returning it here would blow the context budget
    # for a profile lookup; an agent that wants the series calls price_history.
    summary.pop("adjusted_prices", None)
    return {
        "profile": jsonable(summary.get("profile")),
        "coverage": jsonable(summary.get("coverage")),
        "actions": jsonable(summary.get("actions")),
        "last_bar": jsonable(summary.get("last_bar")),
        "open_dq_flags": jsonable(summary.get("dq_flags") or []),
        "fundamentals": jsonable(summary.get("fundamentals")),
        "note": (
            "open_dq_flags is the mart window: counts, keys and dates, never "
            "`detail`. Use dq_queue (ops profile) for detail and resolution history."
        ),
    }


def dq_summary(*, dsn: str, symbol: str) -> dict:
    """Open data-quality flags for one security, from the mart window.

    ADR 0008's reason for putting this on the read surface at all: *"a model
    reasoning over a price series should be able to see that the series carries two
    open gap flags, rather than treating every bar as equally sound."*
    """
    sec_id = _resolve_or_raise(dsn, symbol)
    sql = (
        "SELECT dq_flag_id, check_name, severity, table_name, record_key, "
        "detected_at FROM mart.v_security_dq_open WHERE security_id = %s "
        "ORDER BY check_name, detected_at"
    )
    rows = _query(dsn, sql, (sec_id,))
    by_check: dict[str, int] = {}
    for row in rows:
        by_check[row["check_name"]] = by_check.get(row["check_name"], 0) + 1
    return envelope(
        rows,
        symbol=_require_symbol(symbol),
        security_id=sec_id,
        open_by_check=by_check,
        note=(
            "Open flags only, without `detail`. price_* checks repeat by design; "
            "every other check is one row per open condition."
        ),
    )


def _issuer_note(symbol: str, issuer: Optional[dict]) -> Optional[str]:
    """Decision 5 (plan fundamentals-sf1.md), said in the payload."""
    if not issuer:
        return None
    return (
        f"{symbol} holds no statements of its own: SF1 files its issuer's under "
        f"{issuer['symbol']} (CIK {issuer['cik']}), and these are {issuer['symbol']}'s."
    )


def statements_as_of(
    *,
    dsn: str,
    symbol: str,
    statement: str = "income",
    period: str = "annual",
    as_of: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """One statement of one security, every period as known on ``as_of``.

    The same rows as ``duk fs``: each period at its version in force on ``as_of``
    (default today), so a period filed later is absent and a later restatement
    does not show. Amounts are the exact decimals as strings (:func:`jsonable`);
    ``limit`` keeps the latest periods.
    """
    from duk.datasource.db import STATEMENT_PERIODS, STATEMENT_VIEWS
    from duk.datasource.db import statements as _duk_statements

    symbol = _require_symbol(symbol)
    statement = (statement or "").strip().lower()
    period = (period or "").strip().lower()
    if statement not in STATEMENT_VIEWS:
        raise ToolError(
            f"statement must be one of {', '.join(STATEMENT_VIEWS)}, got {statement!r}"
        )
    if period not in STATEMENT_PERIODS:
        raise ToolError(f"period must be annual or quarter, got {period!r}")
    day = _parse_date(as_of, "as_of")
    requested = clamp_limit(limit, DEFAULT_MAX_ROWS) if limit is not None else None
    symbol, sec_id = _resolve_named(dsn, symbol)
    try:
        found = _duk_statements(
            dsn=dsn,
            security_id=sec_id,
            statement=statement,
            period=period,
            as_of=day,
            limit=requested,
        )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None

    issuer = found["statements_of"]
    note = (
        f"Each {period} period at its version in force on "
        f"{found['as_of'].isoformat()}: a period filed later is absent, and a later "
        "restatement does not show. known_from and knowledge_source (filed, "
        "observed, estimated) say when each became known. Share counts are in the "
        "share terms of known_from (ADR 0019)."
    )
    return envelope(
        found["rows"],
        max_rows=DEFAULT_MAX_ROWS,
        symbol=symbol,
        security_id=sec_id,
        statement=statement,
        period=period,
        as_of=found["as_of"].isoformat(),
        statements_of=issuer["symbol"] if issuer else None,
        note=" ".join(filter(None, [note, _issuer_note(symbol, issuer)])),
    )


def factor_row(*, dsn: str, symbol: str, as_of: Optional[str] = None) -> dict:
    """One security's row of the factor panel, as ``duk fa`` prints it.

    Without ``as_of``, the latest snapshot (as of the last mart refresh); with it,
    the panel's month-end on or before ``as_of``, every input as known then.
    ``factors`` is None when the security did not trade in the week to that date.
    """
    from duk.datasource.db import factor_row as _duk_factor_row

    symbol = _require_symbol(symbol)
    day = _parse_date(as_of, "as_of")
    symbol, sec_id = _resolve_named(dsn, symbol)
    try:
        found = _duk_factor_row(dsn=dsn, security_id=sec_id, as_of=day)
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None

    issuer = found["statements_of"]
    when = found["as_of_date"]
    if found["row"] is None and when:
        note = f"No row: {symbol} did not trade in the week to {when.isoformat()}."
    elif found["row"] is None and day:
        note = f"No row: the panel's first month-end is after {day.isoformat()}."
    elif found["row"] is None:
        note = f"No row: {found['source']} is empty."
    else:
        note = (
            "Every input as known at as_of_date (ADR 0018). A ratio is null where "
            "its denominator is missing, zero or negative; nothing is winsorized "
            "or filled (ADR 0019)."
        )
    return {
        "symbol": symbol,
        "security_id": sec_id,
        "source": found["source"],
        "as_of_date": when.isoformat() if when else None,
        "statements_of": issuer["symbol"] if issuer else None,
        "factors": jsonable(found["row"]),
        "note": " ".join(filter(None, [note, _issuer_note(symbol, issuer)])),
    }


def ticker_history(
    *,
    dsn: str,
    symbol: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """Which security a ticker named, and when -- the rows ``duk th`` prints.

    A ticker lists every security that has traded under it; an identifier
    (``cik:``, ``isin:``, ``cusip:``, ``sid:``, ``TICKER@DATE``) every ticker the
    security has held. Each row carries the security's ``security_id`` and master
    record. Nothing is picked: where two periods cover one day, both are rows.
    """
    from duk import identifiers
    from duk.datasource.db import resolve_identifier
    from duk.datasource.db import ticker_history as _duk_ticker_history

    symbol = _require_symbol(symbol)
    start = _parse_date(start_date, "start_date")
    end = _parse_date(end_date, "end_date")
    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    try:
        identifier = identifiers.parse(symbol)
    except identifiers.IdentifierError as exc:
        raise ToolError(str(exc)) from None
    try:
        if identifier.is_ticker:
            rows = _duk_ticker_history(
                dsn=dsn, symbol=identifier.value, start_date=start, end_date=end
            )
        else:
            candidates = resolve_identifier(dsn=dsn, identifier=identifier)
            if not candidates:
                raise ToolError(f"no security carries {identifier.describe()}")
            rows = _duk_ticker_history(
                dsn=dsn,
                security_ids=[int(c["security_id"]) for c in candidates],
                start_date=start,
                end_date=end,
            )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    return envelope(
        rows,
        max_rows=cap,
        symbol=symbol,
        note=(
            "One row per period of a ticker naming a security, valid_from to "
            "valid_to inclusive; valid_to null means still open. valid_from "
            "1900-01-01 is fafnir's 'first seen' fallback, not a listing date. "
            "Overlapping periods are all listed: choosing between them is the "
            "caller's decision. Name a security to the other tools by "
            "'sid:<security_id>' to be sure which one you mean."
        ),
    )


def corporate_actions(
    *,
    dsn: str,
    symbol: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    action_type: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """One security's splits and cash dividends, by ex-date -- ``duk ca``'s rows.

    Amounts and ratios are the stored decimals as strings (:func:`jsonable`), so
    nothing is rounded on the way to the agent.
    """
    from duk.datasource.db import ACTION_TYPES
    from duk.datasource.db import corporate_actions as _duk_corporate_actions

    symbol = _require_symbol(symbol)
    start = _parse_date(start_date, "start_date")
    end = _parse_date(end_date, "end_date")
    kind = (action_type or "").strip().lower() or None
    if kind is not None and kind not in ACTION_TYPES:
        raise ToolError(f"action_type must be split or dividend, got {action_type!r}")
    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    symbol, sec_id = _resolve_named(dsn, symbol)
    try:
        found = _duk_corporate_actions(
            dsn=dsn,
            security_id=sec_id,
            start_date=start,
            end_date=end,
            action_type=kind,
        )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    return envelope(
        found["rows"],
        max_rows=cap,
        symbol=symbol,
        security_id=sec_id,
        note=(
            "Splits and cash dividends only, one row per event. Entitlement is the "
            "ex_date; the cash arrives on payment_date. A split is "
            "split_numerator-for-split_denominator. A split with split_kind "
            "spin_factor is a spin-off: its ratio is the inverse of the total-return "
            "factor, which adjusts prices and is no change in the share count. "
            "Mergers and renames are not corporate actions here: a rename is a "
            "ticker period (ticker_history)."
        ),
    )


def trading_calendar(
    *,
    dsn: str,
    exchange: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """A venue's sessions, or which venues have a calendar -- ``duk tc``'s rows.

    Never another venue's answer for the one asked: falling back to a
    neighbouring venue's calendar is the caller's decision, and the note says so.
    """
    from duk.datasource.db import calendar_days, calendars

    start = _parse_date(start_date, "start_date")
    end = _parse_date(end_date, "end_date")
    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    venue = (exchange or "").strip().upper() or None
    if venue is None and (start or end):
        raise ToolError("start_date and end_date select one venue's days: name it")
    try:
        if venue is None:
            rows = calendars(dsn=dsn)
        else:
            rows = calendar_days(
                dsn=dsn, exchange=venue, start_date=start, end_date=end
            )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    note = (
        "Every venue with a calendar, its span, and how many open and closed days "
        "it marks."
        if venue is None
        else (
            "fafnir seeds open days only: inside the calendar's span a weekday with "
            "no row was not a session, and a closure no rule predicts is a row with "
            "is_open false. Outside the span nothing is known. No other venue's "
            "calendar is substituted; with no rows, call without exchange to see "
            "which venues have one."
        )
    )
    return envelope(rows, max_rows=cap, exchange=venue, note=note)


def treasury_rates(
    *,
    dsn: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    as_of: Optional[str] = None,
    risk_free: bool = False,
    limit: Optional[int] = None,
) -> dict:
    """The stored Treasury curve, or the daily risk-free return (ADR 0027).

    The curve is ``duk yc -S db``'s rows, long: one per date and tenor that holds a
    value. ``risk_free`` gives one row per NYSE session instead: the 3-month bill
    rate published before the session and the session's return.
    """
    from duk.datasource.db import rates
    from duk.datasource.db import treasury_rates as read_curve

    start = _parse_date(start_date, "start_date")
    end = _parse_date(end_date, "end_date")
    known = _parse_date(as_of, "as_of")
    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    try:
        if risk_free:
            if known is not None:
                raise ToolError(
                    "as_of applies to the curve; a risk-free row already reads only "
                    "what was published before its session"
                )
            if start is None or end is None:
                raise ToolError("risk_free needs start_date and end_date")
            answer = rates(dsn=dsn, start_date=start, end_date=end)
            return envelope(
                answer["rows"],
                max_rows=cap,
                lineage=answer["lineage"],
                note=(
                    "rate_pct is the 3-month bill's discount rate in percent, "
                    "observed on rate_obs_date and published on vintage_date, which "
                    "is always before the session. rf_return is the session's simple "
                    "return as a decimal fraction, (1/P)^(days/91) - 1 with "
                    "P = 1 - rate_pct/100 * 91/360 and days the calendar days from "
                    "the previous session. rate_carried marks an observation more "
                    "than two sessions old (the bond market was closed, or a load "
                    "was late). A null rate means none had been published: it is "
                    "not zero."
                ),
            )
        answer = read_curve(dsn=dsn, start_date=start, end_date=end, as_of=known)
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    return envelope(
        answer["rows"],
        max_rows=cap,
        source=answer["source"],
        as_of=known.isoformat() if known else None,
        tenors=[jsonable(t) for t in answer["tenors"]],
        note=(
            "Constant-maturity par yields from FRED, percent per annum, as "
            "published. One row per date and tenor that holds a value: a tenor "
            "missing on a date had none (its series starts later, or the bond "
            "market was closed), and `tenors` lists what the warehouse holds. "
            "Without as_of each value is at its latest vintage; with it, at the "
            "latest published on or before that date. vintage_source is observed "
            "(fafnir saw it published) or estimated (the next weekday, for values "
            "loaded in a backfill)."
        ),
    )


# ---------------------------------------------------------------------------
# The factor API (roadmap M7): the reads behind `duk factor`
# ---------------------------------------------------------------------------
_FACTOR_NOTE = (
    "Floating-point estimates of a statistical model; there is no exact form. "
    "provenance names the model version (name, version, status, config_hash), the "
    "dates read, the run ids the rows came from, and notes on what the rows cannot "
    "say: read them before using the numbers."
)


def _factor_envelope(panel, cap: int, **extra) -> dict:
    rows = [
        {k: _plain_float(v) for k, v in row.items()} for row in panel.table.to_pylist()
    ]
    return envelope(
        rows,
        max_rows=cap,
        provenance=jsonable(panel.lineage),
        note=_FACTOR_NOTE,
        **extra,
    )


# ---------------------------------------------------------------------------
# The forecast API (VM-A9): the reads behind `duk forecast`
# ---------------------------------------------------------------------------
_FORECAST_NOTE = (
    "Floating-point estimates of statistical models; there is no exact form. "
    "provenance names the model version (name, version, status, config_hash, the "
    "method), the runs the rows came from, the as-of and provenance rules applied, "
    "and notes on what the rows cannot say: read them before using the numbers. "
    "Live and backfilled rows are never pooled; provenance is a column. A read with "
    "nothing to return is an error saying why, never an empty list."
)
#: The most accuracy rows a tool returns; it says what was cut.
FORECAST_ACCURACY_CAP = 5000


def _forecast(read_name: str, cap: int, **kwargs) -> dict:
    from duk.datasource import forecasts

    dsn = kwargs.pop("dsn")
    try:
        panel = forecasts.READS[read_name](dsn=dsn, **kwargs)
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    rows = [
        {k: _plain_float(v) for k, v in row.items()} for row in panel.table.to_pylist()
    ]
    return envelope(
        rows, max_rows=cap, provenance=jsonable(panel.lineage), note=_FORECAST_NOTE
    )


def forecast_models(
    *, dsn: str, model: Optional[str] = None, status: Optional[str] = None
) -> dict:
    """The forecast registry, as ``duk forecast models``."""
    return _forecast("models", DEFAULT_MAX_ROWS, dsn=dsn, model=model, status=status)


def forecast_series(
    *,
    dsn: str,
    model: Optional[str] = None,
    status: Optional[str] = None,
    target: Optional[str] = None,
) -> dict:
    """Series definitions, as ``duk forecast series``."""
    return _forecast(
        "series", DEFAULT_MAX_ROWS, dsn=dsn, model=model, status=status, target=target
    )


def forecast_runs(
    *, dsn: str, model: Optional[str] = None, since: Optional[str] = None
) -> dict:
    """Loaded forecast runs, as ``duk forecast runs``."""
    return _forecast("runs", DEFAULT_MAX_ROWS, dsn=dsn, model=model, since=since)


#: The most value rows (realized, vol, var, returns) a tool returns; it says what was cut.
FORECAST_VALUES_CAP = 5000


def _forecast_named(
    read_name: str, cap: int, *, dsn: str, symbols, limit, **kwargs
) -> dict:
    """A value read for the securities ``symbols`` names (all, for none), at most
    ``limit`` (else ``cap``) rows."""
    named = [_resolve_named(dsn, s) for s in symbols or []]
    if named:
        kwargs["security_ids"] = [sid for _, sid in named]
    return _forecast(read_name, clamp_limit(limit, cap), dsn=dsn, **kwargs)


def forecast_realized(
    *, dsn: str, symbols: Optional[list[str]] = None, limit=None, **kwargs
) -> dict:
    """The realized set, as ``duk forecast realized``: trailing returns and realized
    variances, or with targets the realized targets (pending ones as pending)."""
    return _forecast_named(
        "realized", FORECAST_VALUES_CAP, dsn=dsn, symbols=symbols, limit=limit,
        **kwargs,
    )  # fmt: skip


def forecast_vol(
    *, dsn: str, symbols: Optional[list[str]] = None, limit=None, **kwargs
) -> dict:
    """Volatility forecasts, as ``duk forecast vol``."""
    return _forecast_named(
        "vol", FORECAST_VALUES_CAP, dsn=dsn, symbols=symbols, limit=limit, **kwargs
    )


def forecast_var(
    *, dsn: str, symbols: Optional[list[str]] = None, limit=None, **kwargs
) -> dict:
    """Value at risk and expected shortfall, as ``duk forecast var``."""
    return _forecast_named(
        "var", FORECAST_VALUES_CAP, dsn=dsn, symbols=symbols, limit=limit, **kwargs
    )


def forecast_returns(
    *, dsn: str, symbols: Optional[list[str]] = None, limit=None, **kwargs
) -> dict:
    """Expected security returns, as ``duk forecast returns``."""
    return _forecast_named(
        "returns", FORECAST_VALUES_CAP, dsn=dsn, symbols=symbols, limit=limit, **kwargs
    )


def forecast_accuracy(*, dsn: str, **kwargs) -> dict:
    """Accuracy aggregates, as ``duk forecast accuracy``; at most
    :data:`FORECAST_ACCURACY_CAP` rows, and the envelope says what was cut."""
    return _forecast("accuracy", FORECAST_ACCURACY_CAP, dsn=dsn, **kwargs)


def forecast_cma(*, dsn: str, **kwargs) -> dict:
    """Capital market assumptions, as ``duk forecast cma``."""
    return _forecast("cma", DEFAULT_MAX_ROWS, dsn=dsn, **kwargs)


def forecast_covariance(*, dsn: str, **kwargs) -> dict:
    """The asset-class covariance at one month-end, as ``duk forecast
    covariance``."""
    return _forecast("covariance", DEFAULT_MAX_ROWS, dsn=dsn, **kwargs)


def forecast_diagnostics(*, dsn: str, **kwargs) -> dict:
    """Diagnostics and their thresholds, as ``duk forecast diagnostics``."""
    return _forecast("diagnostics", DEFAULT_MAX_ROWS, dsn=dsn, **kwargs)


def factor_models(*, dsn: str, model: Optional[str] = None) -> dict:
    """The factor registry, as ``duk factor models``: one row per model version and
    factor, in position order, with each factor's first fully observed date."""
    from duk.datasource.factors import factor_models as read

    try:
        panel = read(dsn=dsn, model=model)
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    return _factor_envelope(panel, DEFAULT_MAX_ROWS)


def factor_exposures(
    *,
    dsn: str,
    symbols: Optional[list[str]] = None,
    date: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    model: Optional[str] = None,
    raw: bool = False,
    limit: Optional[int] = None,
) -> dict:
    """Exposures per security and session, as ``duk factor exposures``: symbols
    over start_date..end_date, or a date for a cross-section (symbols narrow it).
    Each style's final exposure, its transformed exposure by the model's declared
    rule, and whether it was imputed."""
    from duk.datasource.factors import factor_exposures as read

    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    named = [_resolve_named(dsn, s) for s in symbols or []]
    labels = {sid: label for label, sid in named}
    try:
        panel = read(
            dsn=dsn,
            model=model,
            security_ids=[sid for _, sid in named] or None,
            date=_parse_date(date, "date"),
            start_date=_parse_date(start_date, "start_date"),
            end_date=_parse_date(end_date, "end_date"),
            raw=raw,
        )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    answer = _factor_envelope(panel, cap)
    if labels:
        for row in answer["rows"]:
            row["symbol"] = labels.get(row.get("security_id"))
    return answer


def factor_returns(
    *,
    dsn: str,
    start_date: str,
    end_date: str,
    model: Optional[str] = None,
    factors: Optional[list[str]] = None,
    cumulative: bool = False,
    limit: Optional[int] = None,
) -> dict:
    """Factor returns per session, as ``duk factor returns``: decimal, with
    standard errors and t-statistics, and the compounded return with cumulative."""
    from duk.datasource.factors import factor_returns as read

    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    try:
        panel = read(
            dsn=dsn,
            model=model,
            start_date=_parse_date(start_date, "start_date"),
            end_date=_parse_date(end_date, "end_date"),
            factors=factors,
            cumulative=cumulative,
        )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    return _factor_envelope(panel, cap)


def factor_covariance(
    *,
    dsn: str,
    date: str,
    model: Optional[str] = None,
    correlation: bool = False,
) -> dict:
    """The factor covariance (or correlation) matrix in force on a date, as
    ``duk factor covariance``: one row per factor, one column per factor."""
    from duk.datasource.factors import factor_covariance as read

    try:
        panel = read(
            dsn=dsn,
            model=model,
            date=_parse_date(date, "date"),
            correlation=correlation,
        )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    return _factor_envelope(panel, DEFAULT_MAX_ROWS)


# ---------------------------------------------------------------------------
# Economic indicators (EI-6; fafnir ADR 0033 §6, ADR 0034 §4): `duk macro`'s reads
# ---------------------------------------------------------------------------
_MACRO_NOTE = (
    "Every value is decimal text exactly as stored, never a float. lineage.as_of is "
    "the date the read was made as of, or 'latest' (the revised history: today's "
    "knowledge, never a backtest's); check it against what you asked. Flags: "
    "strict_gap (nothing known then: a gap, not a zero), dated_by_rule (back "
    "history dated by the series' lag rule), hindsight (a recession label no "
    "announced turn decided). lineage.withheld lists third_party series this "
    "server is not served (ADR 0034): say so, never treat them as missing data."
)


def _macro_when(as_of, latest) -> dict:
    """An indicator read states its time: as_of or latest, not neither and not
    both. No default here: an agent that does not say is refused."""
    if latest not in (True, False):
        raise ToolError("latest is true or false")
    if bool(as_of) == bool(latest):
        raise ToolError(
            "say when: give as_of (YYYY-MM-DD: what was known before that "
            "session) or latest=true (the revised history), not both and not "
            "neither (fafnir ADR 0032 §4)"
        )
    if latest:
        return {"latest": True}
    return {"as_of": _parse_date(as_of, "as_of")}


def _macro_envelope(panel, cap: int, **extra) -> dict:
    from duk.macro_rows import exact_rows

    return envelope(
        exact_rows(panel.table),
        max_rows=cap,
        lineage=jsonable(panel.lineage),
        note=_MACRO_NOTE,
        **extra,
    )


def macro_catalogue(
    *, dsn: str, codes: Optional[list[str]] = None, details: bool = False
) -> dict:
    """The indicator registry, as ``duk macro series``: each series' title, units,
    frequency, classification and lifecycle now, coverage and licence. details
    adds every classification record (with the empirical evidence: leads and
    lags measured on revised data) and lifecycle record."""
    from duk.datasource.macro import indicator_series as read
    from duk.macro_rows import exact_rows

    try:
        panel = read(dsn=dsn, codes=codes or None)
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    extra = {}
    if details:
        extra = {
            "classification": exact_rows(panel.extras["classification"]),
            "lifecycle": exact_rows(panel.extras["lifecycle"]),
        }
    return _macro_envelope(panel, DEFAULT_MAX_ROWS, **extra)


def macro_panel(
    *,
    dsn: str,
    panel: Optional[str] = None,
    codes: Optional[list[str]] = None,
    as_of: Optional[str] = None,
    latest: bool = False,
    real_time: Optional[str] = None,
    grid: str = "native",
    transform: str = "level",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
    withhold_third_party: bool = True,
) -> dict:
    """A panel's members (and any codes) as of a date or latest, on a grid,
    transformed, as ``duk macro panel``."""
    from duk.datasource.macro import panel_indicators as read

    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    try:
        answer = read(
            dsn=dsn,
            panel=panel,
            codes=codes or None,
            real_time=real_time,
            grid=grid,
            transform=transform,
            start_date=_parse_date(start_date, "start_date"),
            end_date=_parse_date(end_date, "end_date"),
            withhold_third_party=withhold_third_party,
            **_macro_when(as_of, latest),
        )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    return _macro_envelope(answer, cap)


def macro_series(
    *,
    dsn: str,
    code: str,
    as_of: Optional[str] = None,
    latest: bool = False,
    real_time: Optional[str] = None,
    grid: str = "native",
    transform: str = "level",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    vintages: bool = False,
    limit: Optional[int] = None,
    withhold_third_party: bool = True,
) -> dict:
    """One series as of a date or latest (``duk macro obs``), or with vintages=true
    its revision history (``duk macro vintages``): every vintage known as of the
    date, or every vintage."""
    from duk.datasource import macro as ds_macro

    if not code or not str(code).strip():
        raise ToolError("code is required")
    when = _macro_when(as_of, latest)
    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    start = _parse_date(start_date, "start_date")
    end = _parse_date(end_date, "end_date")
    try:
        if vintages:
            if real_time is not None or grid != "native" or transform != "level":
                raise ToolError(
                    "vintages=true reads stored vintages: no real_time, grid or "
                    "transform"
                )
            answer = ds_macro.panel_indicator_vintages(
                dsn=dsn,
                codes=[str(code).strip()],
                start_date=start,
                end_date=end,
                withhold_third_party=withhold_third_party,
                **when,
            )
        else:
            answer = ds_macro.panel_indicators(
                dsn=dsn,
                codes=[str(code).strip()],
                real_time=real_time,
                grid=grid,
                transform=transform,
                start_date=start,
                end_date=end,
                withhold_third_party=withhold_third_party,
                **when,
            )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    return _macro_envelope(answer, cap)


def macro_calendar(
    *,
    dsn: str,
    start_date: str,
    end_date: str,
    codes: Optional[list[str]] = None,
    limit: Optional[int] = None,
) -> dict:
    """Release dates in an explicit range, as ``duk macro calendar``."""
    from duk.datasource.macro import indicator_calendar as read

    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    start = _parse_date(start_date, "start_date")
    end = _parse_date(end_date, "end_date")
    if start is None or end is None:
        raise ToolError("start_date and end_date are both required")
    try:
        answer = read(dsn=dsn, start_date=start, end_date=end, codes=codes or None)
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    from duk.macro_rows import exact_rows

    return envelope(
        exact_rows(answer.table),
        max_rows=cap,
        lineage=jsonable(answer.lineage),
        note=(
            "A date is the source's schedule, not a guarantee that data is "
            "available on it. kind (regular, annual, benchmark) is set only where a "
            "reviewed file says so; null means nobody has."
        ),
    )


#: What macro_regime's rows are, said in its answer and its description (fafnir
#: ADR 0036 §6): never a forecast (EI-R15).
REGIME_NOTE = (
    "Filtered probability; not a forecast. Each row is the probability of a state "
    "(contraction, expansion) for reference_month, the last month the coincident "
    "composite had at as_of, from a model estimated then on data known then. It "
    "classifies a month already observed: never apply the fitted transition "
    "probabilities forward to say what comes next (EI-R15). probability is "
    "decimal text. lineage.as_of is the date read as of, or 'latest'."
)


def macro_regime(
    *,
    dsn: str,
    as_of: Optional[str] = None,
    latest: bool = False,
    path: str = "realtime",
    model: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """The regime model's filtered probabilities, as ``duk macro regime``."""
    from duk.datasource.macro import regime_probabilities as read

    when = _macro_when(as_of, latest)
    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    try:
        answer = read(
            dsn=dsn,
            path=path,
            model=model,
            start_date=_parse_date(start_date, "start_date"),
            end_date=_parse_date(end_date, "end_date"),
            **when,
        )
    except Exception as exc:  # noqa: BLE001
        raise _wrap(exc, dsn) from None
    from duk.macro_rows import exact_rows

    return envelope(
        exact_rows(answer.table),
        max_rows=cap,
        lineage=jsonable(answer.lineage),
        note=REGIME_NOTE,
    )


# ---------------------------------------------------------------------------
# ops profile -- the operational record (migration 0021, ADR 0010)
# ---------------------------------------------------------------------------


def dq_queue(
    *,
    dsn: str,
    check_name: Optional[str] = None,
    severity: Optional[str] = None,
    symbol: Optional[str] = None,
    state: str = "open",
    since: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """The DQ queue **with** ``detail`` and resolution history.

    This is the tool the ops tier exists for: ``mart.v_security_dq_open`` withholds
    ``detail``, resolved rows, ``resolved_by`` and ``resolution_note`` by design
    (ADR 0009), and triage needs all four -- the measured move, what was decided
    about this condition last time, and by whom.

    ``check_name`` accepts a trailing ``*`` to glob a family (``price_*``), matching
    ``fafnir dq list``, so a person and an agent narrow the queue the same way.
    """
    if state not in ("open", "resolved", "all"):
        raise ToolError("state must be one of: open, resolved, all")

    clauses: list[str] = ["1=1"]
    params: list[Any] = []

    if check_name:
        pattern = str(check_name).strip()
        if pattern.endswith("*"):
            clauses.append("f.check_name LIKE %s")
            params.append(pattern[:-1] + "%")
        else:
            clauses.append("f.check_name = %s")
            params.append(pattern)
    if severity:
        if severity not in ("info", "warn", "error"):
            raise ToolError("severity must be one of: info, warn, error")
        clauses.append("f.severity = %s")
        params.append(severity)
    if symbol:
        clauses.append("f.security_id = %s")
        params.append(_resolve_or_raise(dsn, symbol))
    if state == "open":
        clauses.append("f.resolved_at IS NULL")
    elif state == "resolved":
        clauses.append("f.resolved_at IS NOT NULL")
    since_date = _parse_date(since, "since")
    if since_date:
        clauses.append("f.detected_at >= %s")
        params.append(since_date)

    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    params.append(cap + 1)  # one extra, so `truncated` can be honest

    sql = (
        "SELECT f.dq_flag_id, f.check_name, f.severity, f.security_id, "
        "       s.primary_symbol AS symbol, f.table_name, f.record_key, f.detail, "
        "       f.ingestion_run_id, f.detected_at, f.resolved_at, "
        "       f.resolved_by, f.resolution_note "
        "  FROM ops.data_quality_flag f "
        "  LEFT JOIN core.security s ON s.security_id = f.security_id "
        f" WHERE {' AND '.join(clauses)} "
        " ORDER BY f.detected_at DESC, f.dq_flag_id DESC LIMIT %s"
    )
    return envelope(
        _query(dsn, sql, tuple(params)),
        max_rows=cap,
        state=state,
        note=(
            "Resolving is a judgement, not a repair: closing a flag frees its slot "
            "in ux_dq_flag_open_condition, so if the defect is still in the data "
            "the next `fafnir dq run` flags it again. Repair first."
        ),
    )


#: Checks a proactive sweep may never close, whatever the evidence looks like.
#:
#: This is a floor, not a judgement. It exists in code because a sweep works a
#: queue in bulk, and bulk is exactly where "this one looks like the others" stops
#: being reasoning. Each entry is a playbook line, not a preference:
#:
#: * ``price_scale_collapse``     -- the bar STORED, flattened. Resolving deletes
#:                                   the only record of the lost high/low.
#: * ``corporate_action_drift``   -- the data is already repaired; the flag is
#:                                   evidence about the market-wide sweep, and
#:                                   closing it silently discards that evidence.
#: * ``symbol_change_conflict``   -- `dq resolve` changes nothing here. The nightly
#:                                   sweep re-detects it; the terminal state lives
#:                                   in core.symbol_change via merge-rename or
#:                                   dismiss-rename.
#: * ``price_price_out_of_range`` -- a real quote NUMERIC(20,6) cannot hold.
#: * ``price_subresolution_price``-- below the 5e-7 quantize cliff. Same verdict.
#:
#: * ``dorq_scale_shift``         -- an era at the wrong scale. The repair is
#:                                   `prices rescale` over the whole era; closing
#:                                   one flag leaves the rest of it wrong.
#: * ``dorq_split_without_jump``  -- a split on file the bars never show: either
#:                                   the split is not real (delete it) or it is
#:                                   already in the bars (the adjusted series is
#:                                   then wrong). Both are repairs; neither is a
#:                                   resolve.
#: * ``dorq_split_double_applied``-- the bars apply a split twice. Every adjusted
#:                                   price before it is off by the ratio.
#: * ``dorq_statement_key``       -- a statement period whose versions do not
#:                                   chain (DQ901): a write went around the
#:                                   loader, and the repair is made on the host,
#:                                   as ``fundamentals_version_chain``'s is.
#:
#: The first three are the skill's standing rule 5 verbatim; the price_ pair are
#: the playbooks' "report, do not resolve"; the bars' dorq_ three are dorq plan
#: §7.6, and ``dorq_statement_key`` its fundamentals plan §5.6.
#: ``test_never_auto_matches_the_skill``
#: parses SKILL.md and asserts the two lists agree, so this cannot drift into
#: being a second, quieter policy.
NEVER_AUTO_RESOLVE = frozenset(
    {
        "price_scale_collapse",
        "corporate_action_drift",
        "symbol_change_conflict",
        "price_price_out_of_range",
        "price_subresolution_price",
        "security_duplicate_identity",
        "dorq_scale_shift",
        "dorq_split_without_jump",
        "dorq_split_double_applied",
        "dorq_statement_key",
    }
)


def dq_triage(
    *,
    dsn: str,
    check_name: Optional[str] = None,
    since: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """Open flags with the corroborating evidence a *proactive* sweep needs.

    ``dq_queue`` answers "what is open"; this answers "what else is true about it",
    which is the difference between triage and guessing when the queue is being
    worked in bulk rather than one flag at a time.

    Three columns carry that difference, and each one is a playbook step that would
    otherwise be a hand-written correlation query per check:

    ``cohort_size``
        How many distinct securities carry this same ``check_name`` on this same
        ``record_key->>'trade_date'``. This is the single most important number in
        the whole sweep: **one security with a gap is a market fact; two hundred
        securities with a gap on the same date is a missed load.** Resolving the
        second case flag-by-flag is the wrong answer to one problem, and it is the
        mistake a bulk sweep is most likely to make quickly.

    ``prior_resolutions``
        How many times this ``(check_name, security_id)`` pair has already been
        closed. A condition resolved three times and back again is not a market
        fact being re-observed -- it is a defect nobody has repaired, and closing
        it a fourth time is the queue churn ADR 0010 names as the likeliest quiet
        damage. Non-zero here means read ``last_resolution_note`` before deciding.

    ``never_auto_resolve``
        Whether this check is on :data:`NEVER_AUTO_RESOLVE`. Surfaced per row so it
        is in front of the decision at the moment it is made, rather than something
        to have remembered from the skill.

    Plus ``is_actively_trading``/``delisted_date``/``is_fund``, which are what the
    ``stale`` playbook's three-way split turns on.

    Reads only. Nothing here resolves anything: effects go through
    ``fafnir dq resolve`` under ``sudo -u fafnir``, where the CLI's guards already
    live (ADR 0010 §4).
    """
    # The CTE already restricts to open flags, so the outer filter starts empty.
    clauses: list[str] = ["1=1"]
    params: list[Any] = []

    if check_name:
        pattern = str(check_name).strip()
        if pattern.endswith("*"):
            clauses.append("f.check_name LIKE %s")
            params.append(pattern[:-1] + "%")
        else:
            clauses.append("f.check_name = %s")
            params.append(pattern)
    since_date = _parse_date(since, "since")
    if since_date:
        clauses.append("f.detected_at >= %s")
        params.append(since_date)

    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    params.append(cap + 1)

    # cohort is aggregated over the WHOLE open queue, in its own CTE, then joined
    # back -- not computed as a window over the returned page. A cohort counted
    # after LIMIT shrinks with the page size, which would make a missed load look
    # like a market fact at limit=20: the exact error this column exists to prevent.
    #
    # It is a separate CTE rather than `count(DISTINCT ...) OVER (...)` because
    # Postgres does not implement DISTINCT for window functions.
    sql = (
        "WITH open_flags AS ("
        "  SELECT f.dq_flag_id, f.check_name, f.severity, f.security_id,"
        "         f.record_key, f.detail, f.ingestion_run_id, f.detected_at,"
        "         (f.record_key->>'trade_date') AS trade_date"
        "    FROM ops.data_quality_flag f"
        "   WHERE f.resolved_at IS NULL"
        "), cohort AS ("
        "  SELECT check_name, (record_key->>'trade_date') AS trade_date,"
        "         count(*) AS cohort_flags,"
        "         count(DISTINCT security_id) AS cohort_size"
        "    FROM ops.data_quality_flag"
        "   WHERE resolved_at IS NULL"
        "   GROUP BY 1, 2"
        "), prior AS ("
        "  SELECT check_name, security_id, count(*) AS prior_resolutions,"
        "         max(resolved_at) AS last_resolved_at,"
        "         (array_agg(resolution_note ORDER BY resolved_at DESC))[1]"
        "             AS last_resolution_note,"
        "         (array_agg(resolved_by ORDER BY resolved_at DESC))[1]"
        "             AS last_resolved_by"
        "    FROM ops.data_quality_flag"
        "   WHERE resolved_at IS NOT NULL"
        "   GROUP BY check_name, security_id"
        ") "
        "SELECT f.dq_flag_id, f.check_name, f.severity, f.security_id,"
        "       s.primary_symbol AS symbol, f.record_key, f.detail,"
        "       f.ingestion_run_id, f.detected_at, f.trade_date,"
        "       c.cohort_size, c.cohort_flags,"
        "       coalesce(p.prior_resolutions, 0) AS prior_resolutions,"
        "       p.last_resolved_at, p.last_resolved_by, p.last_resolution_note,"
        "       s.is_actively_trading, s.delisted_date, s.is_fund, s.feed_frozen_on,"
        "       (f.check_name = ANY(%s)) AS never_auto_resolve"
        "  FROM open_flags f"
        "  LEFT JOIN core.security s ON s.security_id = f.security_id"
        # IS NOT DISTINCT FROM, not =: checks whose record_key carries no
        # trade_date (symbol_change_conflict, adjustment_failed) have a NULL here,
        # and `NULL = NULL` would drop their cohort row and null the count.
        "  LEFT JOIN cohort c ON c.check_name = f.check_name"
        "                    AND c.trade_date IS NOT DISTINCT FROM f.trade_date"
        "  LEFT JOIN prior p ON p.check_name = f.check_name"
        "                   AND p.security_id = f.security_id"
        f" WHERE {' AND '.join(clauses)} "
        " ORDER BY c.cohort_size DESC NULLS LAST, f.check_name,"
        "          f.detected_at DESC, f.dq_flag_id DESC LIMIT %s"
    )
    rows = _query(dsn, sql, (sorted(NEVER_AUTO_RESOLVE), *params))
    return envelope(
        rows,
        max_rows=cap,
        never_auto_resolve=sorted(NEVER_AUTO_RESOLVE),
        note=(
            "cohort_size is the decisive number: one security is a market fact, "
            "many securities sharing a date is one missed load and must be "
            "repaired, not resolved. prior_resolutions > 0 means this condition "
            "was closed before and came back -- read last_resolution_note before "
            "closing it again. Nothing here resolves anything; effects go through "
            "`sudo -u fafnir fafnir dq resolve`."
        ),
    )


def dq_totals(*, dsn: str, state: str = "open") -> dict:
    """Counts per check and severity -- the shape of the queue before its contents.

    ``price_*`` is counted separately because those flags repeat by design (one row
    per detection, so a persistently bad bar accumulates them), while every other
    check is one row per open condition. Mixing them makes a stuck symbol look like
    a spreading problem.
    """
    if state not in ("open", "resolved", "all"):
        raise ToolError("state must be one of: open, resolved, all")
    where = {
        "open": "WHERE resolved_at IS NULL",
        "resolved": "WHERE resolved_at IS NOT NULL",
        "all": "",
    }[state]
    rows = _query(
        dsn,
        f"SELECT check_name, severity, count(*) AS flags, "
        f"       count(DISTINCT security_id) AS securities, "
        f"       min(detected_at) AS first_detected, "
        f"       max(detected_at) AS last_detected "
        f"  FROM ops.data_quality_flag {where} "
        f" GROUP BY check_name, severity ORDER BY count(*) DESC",
        (),
    )
    repeating = sum(
        r["flags"] for r in rows if str(r["check_name"]).startswith("price_")
    )
    distinct = sum(
        r["flags"] for r in rows if not str(r["check_name"]).startswith("price_")
    )
    return envelope(
        rows,
        state=state,
        distinct_condition_flags=distinct,
        repeating_price_flags=repeating,
        note=(
            "price_* flags repeat per detection by design; the rest are one row "
            "per open condition. distinct_condition_flags is the count of problems."
        ),
    )


def ingestion_runs(
    *,
    dsn: str,
    status: Optional[str] = None,
    endpoint: Optional[str] = None,
    since: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """The lineage log: one row per load, with timings, rows and bytes.

    The two questions this answers that nothing else can: which step dominated last
    night's window, and what failed. ``bytes_downloaded`` is also the FMP bandwidth
    meter -- the 50 GB/month budget is summed from this column.
    """
    clauses = ["1=1"]
    params: list[Any] = []
    if status:
        if status not in ("started", "success", "partial", "failed"):
            raise ToolError("status must be one of: started, success, partial, failed")
        clauses.append("status = %s")
        params.append(status)
    if endpoint:
        clauses.append("endpoint = %s")
        params.append(str(endpoint))
    since_date = _parse_date(since, "since")
    if since_date:
        clauses.append("started_at >= %s")
        params.append(since_date)

    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    params.append(cap + 1)
    sql = (
        "SELECT ingestion_run_id, source, endpoint, params, window_from, window_to, "
        "       symbols_requested, rows_inserted, rows_updated, rows_quarantined, "
        "       bytes_downloaded, status, error_message, started_at, finished_at, "
        "       (finished_at - started_at) AS duration "
        "  FROM ops.ingestion_run "
        f" WHERE {' AND '.join(clauses)} "
        " ORDER BY started_at DESC LIMIT %s"
    )
    return envelope(_query(dsn, sql, tuple(params)), max_rows=cap)


def watermarks(
    *, dsn: str, symbol: Optional[str] = None, limit: Optional[int] = None
) -> dict:
    """Per source/endpoint/security incremental high-water marks.

    Worth reading during triage for a reason that is not obvious: a persistently
    quarantined bar HOLDS the price watermark (up to ``MAX_QUARANTINE_HOLDS = 5``
    runs) before the loader steps past it. A symbol accumulating ``price_*`` flags
    is therefore usually also a symbol that has stopped advancing, and the
    watermark is where that shows.
    """
    clauses = ["1=1"]
    params: list[Any] = []
    if symbol:
        clauses.append("w.security_id = %s")
        params.append(_resolve_or_raise(dsn, symbol))
    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    params.append(cap + 1)
    sql = (
        "SELECT w.source, w.endpoint, w.security_id, s.primary_symbol AS symbol, "
        "       w.last_loaded_date, w.last_run_at, w.updated_at "
        "  FROM ops.load_watermark w "
        "  LEFT JOIN core.security s ON s.security_id = w.security_id "
        f" WHERE {' AND '.join(clauses)} "
        " ORDER BY w.updated_at DESC LIMIT %s"
    )
    return envelope(_query(dsn, sql, tuple(params)), max_rows=cap)


def landing_payload(*, dsn: str, endpoint: str, symbol: Optional[str] = None) -> dict:
    """The most recent raw vendor payload for an endpoint (and symbol).

    **Exactly one row, never a scan.** ``landing.fmp_raw.payload`` is unbounded
    vendor JSON; an unfiltered read of that table is the single worst thing on this
    surface for both context and I/O, so the tool cannot express one.

    This is ground truth when a field's meaning surprises you -- "what did FMP
    actually send for this bar?" is the question that separates a loader bug from a
    feed change.
    """
    if not endpoint or not str(endpoint).strip():
        raise ToolError(
            "endpoint is required -- landing_payload returns one payload, not a "
            "scan of the landing table. Use ingestion_runs to find the endpoint "
            "names in play."
        )
    clauses = ["endpoint = %s"]
    params: list[Any] = [str(endpoint).strip()]
    if symbol:
        clauses.append("symbol = %s")
        params.append(_require_symbol(symbol))
    rows = _query(
        dsn,
        "SELECT raw_id, ingestion_run_id, endpoint, params, symbol, http_status, "
        "       payload_hash, bytes, fetched_at, payload "
        f"  FROM landing.fmp_raw WHERE {' AND '.join(clauses)} "
        "ORDER BY fetched_at DESC LIMIT 1",
        tuple(params),
    )
    if not rows:
        raise ToolError(
            f"no landing payload for endpoint={endpoint!r}"
            + (f" symbol={symbol!r}" if symbol else "")
            + ". Check the endpoint name against ingestion_runs."
        )
    return {"payload": jsonable(rows[0])}


#: The legacy codes Sharadar's API still takes, to the modern names the file ledger
#: stores (``fafnir.sources.sharadar_files.LEGACY_NAMES``, the price and
#: fundamentals half; this package does not import fafnir).
_SHARADAR_LEGACY = {"SEP": "stocks", "SFP": "funds", "SF1": "fundamentals"}


def sharadar_files(
    *,
    dsn: str,
    table: Optional[str] = None,
    kind: Optional[str] = None,
    status: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """The Sharadar file ledger, newest first: which files landed, when, from what
    request, with how many rows and bytes, and whether they are still current.

    ``landing.sharadar_file`` records each file under ``[sharadar] bulk_dir``: a
    whole table (``kind = full``) or a nightly slice by ``lastupdated`` (``delta``).
    The rows themselves are in the files, not the database, so this answers "did
    tonight's delta land, and how big was it?", never "what did Sharadar say about
    a bar?" (#118).
    """
    clauses = ["1=1"]
    params: list[Any] = []
    if table:
        name = str(table).strip()
        clauses.append("vendor_table = %s")
        params.append(_SHARADAR_LEGACY.get(name.upper(), name.lower()))
    if kind:
        if kind not in ("full", "delta"):
            raise ToolError("kind must be one of: full, delta")
        clauses.append("kind = %s")
        params.append(kind)
    if status:
        if status not in ("downloaded", "superseded", "deleted"):
            raise ToolError("status must be one of: downloaded, superseded, deleted")
        clauses.append("status = %s")
        params.append(status)
    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    params.append(cap + 1)
    sql = (
        "SELECT file_id, vendor_table, kind, filters, path, member, rows, bytes, "
        "       status, fetched_at, status_at, ingestion_run_id "
        "  FROM landing.sharadar_file "
        f" WHERE {' AND '.join(clauses)} "
        " ORDER BY fetched_at DESC, file_id DESC LIMIT %s"
    )
    return envelope(_query(dsn, sql, tuple(params)), max_rows=cap)


def schema_state(*, dsn: str) -> dict:
    """Applied migrations -- is this host running the schema the repo expects?

    An operations question with an operations answer, which is why ``meta`` is in
    the ops tier's grants at all.
    """
    return envelope(
        _query(
            dsn,
            "SELECT version, name, checksum, applied_at FROM meta.schema_migration "
            "ORDER BY version",
            (),
        )
    )


def sql_read(*, dsn: str, sql: str, limit: Optional[int] = None) -> dict:
    """Run an arbitrary read-only ``SELECT``. Ops profile only.

    ADR 0010 argues this exception and states its boundary: ops profile, on-host, a
    read-only role, a read-only transaction with a statement allowlist, and a row
    cap. All five hold here -- :func:`fafnir_mcp.sqlguard.validate_select` is the
    allowlist, ``read_only=True`` is the transaction, ``SQL_MAX_ROWS`` is the cap,
    and the role is the deployment's. Drop any one and this is no longer the tool
    that was argued for.

    It exists because investigation is not a fixed set of tool signatures: "which
    securities have three or more open gap flags on dates when most of the universe
    also has no bar?" is the query that separates a holiday from a broken loader,
    and no parameterized tool asks it.
    """
    statement = validate_select(sql)
    cap = clamp_limit(limit, SQL_MAX_ROWS)

    conn = _connect(dsn, read_only=True)
    try:
        with conn, conn.cursor() as cur:
            try:
                cur.execute(statement)
            except Exception as exc:  # noqa: BLE001
                raise ToolError(_sql_failure(exc)) from None
            if cur.description is None:
                raise ToolError(
                    "the statement returned no result set. sql_read runs queries; "
                    "changes go through the fafnir CLI (ADR 0010)."
                )
            rows = cur.fetchmany(cap + 1)
            columns = [d.name for d in cur.description]
    finally:
        conn.close()

    return envelope(rows, max_rows=cap, columns=columns, statement=statement)


def _sql_failure(exc: Exception) -> str:
    """Explain a rejected statement in terms of the rule that rejected it."""
    text = str(exc).strip()
    lowered = text.lower()
    if "read-only transaction" in lowered:
        return (
            "refused: that statement writes, and sql_read runs in a read-only "
            "transaction. Changes to the warehouse go through the fafnir CLI "
            "(`fafnir dq resolve`, `fafnir ingest`, `fafnir adjust`) -- see "
            f"ADR 0010.\n  postgres said: {text}"
        )
    if "permission denied" in lowered:
        return (
            "permission denied. The ops tier reads core, mart, ref, ops, landing "
            "and meta, and holds no write privilege of any kind (migration 0021). "
            f"If this is a relation it should reach, that is a grants bug.\n"
            f"  postgres said: {text}"
        )
    if "statement timeout" in lowered or "canceling statement" in lowered:
        return (
            "the query exceeded the role's statement_timeout. Narrow it -- add a "
            "date range, a security_id, or an aggregate -- rather than asking for "
            f"more time.\n  postgres said: {text}"
        )
    return f"the query failed.\n  postgres said: {text}"


# ---------------------------------------------------------------------------
# ops profile -- the indicators' operational record (EI-6)
# ---------------------------------------------------------------------------
def macro_registry_status(*, dsn: str, code: Optional[str] = None) -> dict:
    """Per indicator series: its panel and lifecycle state now, what it holds, the
    last availability and its age in days, the highest ingestion run and latest
    load (``mart.v_indicator_state``), and its licence as served
    (``mart.v_indicator_licence``)."""
    clauses, params = ["1=1"], []
    if code:
        clauses.append("s.code = %s")
        params.append(str(code).strip())
    state = _query(
        dsn,
        "SELECT s.code, s.panel, s.state, s.source, s.frequency, s.relation, "
        "       l.licence, l.served_as, s.vintages, s.observations, "
        "       s.first_obs_date, s.last_obs_date, s.last_available_on, "
        "       s.last_available_age_days, s.max_ingestion_run_id, s.latest_loaded_at "
        "  FROM mart.v_indicator_state s "
        "  JOIN mart.v_indicator_licence l USING (code) "
        f" WHERE {' AND '.join(clauses)} ORDER BY s.code COLLATE \"C\"",
        tuple(params),
    )
    if code and not state:
        raise ToolError(f"unknown indicator code: {code}")
    return envelope(
        state,
        max_rows=DEFAULT_MAX_ROWS,
        note=(
            "last_available_age_days is read from today's clock; everything else "
            "is what the tables hold. A derived series holds nothing: its relation "
            "is 'derived on read' and its state is its inputs'. The registry's "
            "audit (syncs, adds, retirements, purges) is `fafnir indicators "
            "status` on the host, or sql_read."
        ),
    )


def macro_ingestion_runs(
    *,
    dsn: str,
    status: Optional[str] = None,
    since: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """The indicator loads in the lineage log: the nightly upkeep, the backfill
    and the release calendar (``fafnir indicators``), as ``ingestion_runs``
    gives them."""
    from fafnir.ingest import indicators as loader

    endpoints = (loader.ENDPOINT, loader.BACKFILL_ENDPOINT, loader.CALENDAR_ENDPOINT)
    clauses = ["endpoint = ANY(%s)"]
    params: list[Any] = [list(endpoints)]
    if status:
        if status not in ("started", "success", "partial", "failed"):
            raise ToolError("status must be one of: started, success, partial, failed")
        clauses.append("status = %s")
        params.append(status)
    since_date = _parse_date(since, "since")
    if since_date:
        clauses.append("started_at >= %s")
        params.append(since_date)
    cap = clamp_limit(limit, DEFAULT_MAX_ROWS)
    params.append(cap + 1)
    sql = (
        "SELECT ingestion_run_id, source, endpoint, params, window_from, window_to, "
        "       rows_inserted, rows_updated, rows_quarantined, status, "
        "       error_message, started_at, finished_at, "
        "       (finished_at - started_at) AS duration "
        "  FROM ops.ingestion_run "
        f" WHERE {' AND '.join(clauses)} "
        " ORDER BY started_at DESC LIMIT %s"
    )
    return envelope(
        _query(dsn, sql, tuple(params)), max_rows=cap, endpoints=list(endpoints)
    )


def macro_dq(
    *,
    dsn: str,
    check_name: Optional[str] = None,
    severity: Optional[str] = None,
    state: str = "open",
    since: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """The indicator checks' flags (``indicator_*``), as ``dq_queue`` gives them:
    with detail and resolution history."""
    pattern = str(check_name).strip() if check_name else "indicator_*"
    if not pattern.startswith("indicator_"):
        raise ToolError(
            "macro_dq reads the indicator checks (indicator_*); dq_queue reads the "
            "rest"
        )
    return dq_queue(
        dsn=dsn,
        check_name=pattern,
        severity=severity,
        state=state,
        since=since,
        limit=limit,
    )


# ---------------------------------------------------------------------------
# shared plumbing
# ---------------------------------------------------------------------------


def _query(dsn: str, sql: str, params: tuple) -> list[dict]:
    """Run one parameterized read and return row dicts."""
    conn = _connect(dsn, read_only=True)
    try:
        with conn, conn.cursor() as cur:
            try:
                cur.execute(sql, params)
            except Exception as exc:  # noqa: BLE001
                raise ToolError(_sql_failure(exc)) from None
            return list(cur.fetchall())
    finally:
        conn.close()


def _wrap(exc: Exception, dsn: str) -> Exception:
    """Pass a ToolError through; turn anything else into a structured one.

    duk raises ``DataSourceError`` for a bad argument and psycopg errors for
    everything else, and both reach an agent as text -- so the distinction worth
    preserving is "your request was wrong" versus "the warehouse could not be
    reached", not the exception class.
    """
    if isinstance(exc, ToolError):
        return exc
    name = type(exc).__name__
    if name == "DataSourceError":
        return ToolError(str(exc))
    if "Operational" in name or "connection" in str(exc).lower():
        return connection_error(exc, dsn)
    return ToolError(_sql_failure(exc))
