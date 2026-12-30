"""
The bulk point-in-time panel reads (fafnir ADR 0025; migration 0053).

``fu`` reads the warehouse a universe at a time: every security over a range of
dates, for a set of fields, with what it read recorded. Each read here returns a
:class:`~duk.datasource.base.Panel`, which unpacks as ``(table, lineage)``:

- ``panel_prices``: per security and bar, raw and adjusted close, the factors,
  volume, the total return from the previous bar and the NYSE sessions it spans,
  and the day's market cap with the count behind it.
- ``panel_statements``: every version of every period of the named line items
  whose knowledge interval overlaps the range, never one known only later; the
  share splits a reader restates share counts with are ``extras["splits"]``.
- ``panel_universe``: per security that traded in the range, its lifecycle events
  and the attributes held only as of today (each named ``*_current``).
- ``panel_classification``: the SIC intervals of ADR 0028, not a daily panel.
- ``panel_rates``: the risk-free rate and return per NYSE session (ADR 0027).
- ``panel_filings``: every landed EDGAR filing header of the securities, up to
  the range's end, from which fu reads each one's SEC filer status (ADR 0030).
- ``panel_attribute_snapshots``: the exchange, vendor category, trading currency
  and fund flags fafnir recorded for the securities, as they changed (ADR 0030).
- ``panel_bars``: per security and bar, adjusted open, high, low and close, the
  previous bar's adjusted close and the sessions between, and whether the bar has
  no range (ADR 0041).
- ``panel_calendar`` and ``panel_treasury_rates``: a venue's calendar and the
  stored Treasury curve (as known on a date, or as revised), the rows of
  ``db.calendar_days`` and ``db.treasury_rates`` with a lineage block
  (fafnir#396, for norn's manifests; those two reads keep their shape).
- ``panel_dq_flags``: the data-quality flags on bars in a range, open or since
  resolved, with when each was detected and resolved, so a reader applies "open
  as of t" itself (ADR 0042 §1, fafnir#395).

Numbers are float64 here: the consumer is a statistical model. The exact reads
portfolio accounting uses (``--exact``) are unchanged. Every lineage block is built
by ``duk.datasource.db._lineage``, the one shape a run manifest validates.

Each read is served (``_served``), so the HTTP API answers a small request; one
whose estimated size is over :data:`API_PANEL_ROWS` is refused there with a
message to use a database connection, never answered with a truncated table.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Optional

from duk.datasource.base import DataSourceError, Panel
from duk.datasource.db import (
    _CALENDAR_DAYS_SQL,
    _CALENDAR_STATE_SQL,
    _connect,
    _input_state,
    _lineage,
    _lineage_source,
    _parse_date,
    _read_treasury_curve,
    _served,
)
from duk.datasource.db import classification as _classification
from duk.datasource.db import rates as _rates

#: The most rows a bulk read answers over the HTTP API (ADR 0025 §4). The API
#: builds one JSON body in memory under a 30-second statement timeout; a backfill
#: reads over a DSN on the host.
API_PANEL_ROWS = 250_000

#: The securities a read without ``security_ids`` is estimated to cover.
_UNIVERSE_ESTIMATE = 6_000

#: Rows fetched per round trip from a server-side cursor.
_FETCH = 50_000


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------
def _range(start_date, end_date, read: str) -> tuple[date, date]:
    start = _parse_date(start_date, "start date")
    end = _parse_date(end_date, "end date")
    if start is None or end is None:
        raise DataSourceError(f"{read} needs a start date and an end date")
    if end < start:
        raise DataSourceError(f"end date {end} precedes start date {start}")
    return start, end


def _ids(security_ids) -> Optional[list[int]]:
    if security_ids is None:
        return None
    try:
        ids = sorted({int(i) for i in security_ids})
    except (TypeError, ValueError):
        raise DataSourceError("security_ids must be whole numbers") from None
    if not ids:
        raise DataSourceError("security_ids is empty: name at least one, or none")
    return ids


def _sessions(start: date, end: date) -> int:
    """About how many sessions a range holds, for a size estimate."""
    return max(1, round(((end - start).days + 1) * 252 / 365))


def _refuse_over_api(read: str, estimate: int) -> None:
    if estimate > API_PANEL_ROWS:
        raise DataSourceError(
            f"{read} would return about {estimate:,} rows, more than the fafnir API "
            f"answers ({API_PANEL_ROWS:,}). Read it over a database connection on the "
            "host (FAFNIR_DSN), or narrow the range or the securities"
        )


def _guard_prices(kwargs: dict) -> None:
    start, end = _range(
        kwargs.get("start_date"), kwargs.get("end_date"), "panel_prices"
    )
    ids = _ids(kwargs.get("security_ids"))
    n = len(ids) if ids is not None else _UNIVERSE_ESTIMATE
    _refuse_over_api("panel_prices", n * _sessions(start, end))


def _guard_bars(kwargs: dict) -> None:
    """One row per security and session, as ``panel_prices``' guard estimates."""
    start, end = _range(kwargs.get("start_date"), kwargs.get("end_date"), "panel_bars")
    ids = _ids(kwargs.get("security_ids"))
    n = len(ids) if ids is not None else _UNIVERSE_ESTIMATE
    _refuse_over_api("panel_bars", n * _sessions(start, end))


def _guard_statements(kwargs: dict) -> None:
    start, end = _range(
        kwargs.get("start_date"), kwargs.get("end_date"), "panel_statements"
    )
    ids = _ids(kwargs.get("security_ids"))
    items = kwargs.get("items") or []
    n = len(ids) if ids is not None else _UNIVERSE_ESTIMATE
    # About eight versions a year per item (four quarters, the year, restatements),
    # and a year's versions overlap a range that starts inside it.
    years = (end - start).days / 365 + 1
    _refuse_over_api("panel_statements", int(n * max(1, len(items)) * 8 * years))


# ---------------------------------------------------------------------------
# Arrow
# ---------------------------------------------------------------------------
def _table(columns: list[tuple[str, Any]], rows: list[tuple]):
    """An Arrow table from rows, typed by ``columns`` (name, pyarrow type)."""
    import pyarrow as pa

    data = list(zip(*rows)) if rows else [()] * len(columns)
    return pa.table(
        {
            name: pa.array(list(values), type=kind)
            for (name, kind), values in zip(columns, data)
        }
    )


def _lineage_columns():
    import pyarrow as pa

    return [
        ("ingestion_run_id", pa.int64()),
        ("loaded_at", pa.timestamp("us", tz="UTC")),
    ]


def _read(conn, sql: str, params: dict, columns: list[tuple[str, Any]]):
    """``sql``'s rows as an Arrow table, through a server-side cursor, a batch of
    rows at a time: neither side holds the result as Python objects, and the
    database never builds it whole."""
    import pyarrow as pa
    from psycopg.rows import tuple_row

    schema = pa.schema(columns)
    batches = []
    with conn.cursor(name="duk_panel") as cur:
        # A named cursor's rows come back as tuples, whatever the connection's
        # row factory: the columns are named by the read, in order.
        cur.row_factory = tuple_row
        cur.execute(sql, params)
        while True:
            chunk = cur.fetchmany(_FETCH)
            if not chunk:
                break
            batches.append(
                pa.record_batch(
                    [
                        pa.array(list(values), type=kind)
                        for (_, kind), values in zip(columns, zip(*chunk))
                    ],
                    schema=schema,
                )
            )
    return pa.Table.from_batches(batches, schema=schema)


#: The most securities one statement of the universe, filings and snapshot reads
#: names (fafnir#428). Those reads find their securities first (:func:`_range_ids`)
#: and then read the view a batch of ids at a time. Asked as ``security_id IN
#: (securities with a bar in the range)``, the planner built the whole view, every
#: security fafnir holds, for each read: 18 minutes for fu's monthly universe read,
#: whatever the range, and over 30 seconds for five named securities. The universe
#: view's plan changes for the worse above about 200 ids (measured 2026-12-14: 100
#: ids 0.7-1.1 s, 200 ids 1.4-3.9 s, 250 ids 16 s), so its batch is smaller. A
#: filings batch of 1,000 recent securities took 15 s, so those batches are 500.
#: Each statement stays inside the readers' statement timeouts.
_UNIVERSE_BATCH = 100
_FILINGS_BATCH = 500
_SNAPSHOT_BATCH = 500

#: The securities with a bar in the range, of ``ids`` when given, in id order.
_RANGE_IDS_SQL = """
    SELECT DISTINCT p.security_id FROM mart.v_daily_price_raw p
     WHERE p.trade_date >= %(start)s AND p.trade_date <= %(end)s
       AND (%(ids)s::bigint[] IS NULL OR p.security_id = ANY(%(ids)s::bigint[]))
     ORDER BY p.security_id
"""


def _range_ids(conn, start: date, end: date, ids: Optional[list[int]]) -> list[int]:
    """The securities with a bar in ``[start, end]``, of ``ids`` when given."""
    with conn.cursor() as cur:
        cur.execute(_RANGE_IDS_SQL, {"start": start, "end": end, "ids": ids})
        return [int(row["security_id"]) for row in cur.fetchall()]


def _read_by_ids(
    conn,
    sql: str,
    params: dict,
    ids: list[int],
    columns: list[tuple[str, Any]],
    batch: int,
):
    """``sql`` read for ``ids`` a batch at a time (``%(batch)s``), as one table.

    The batches go in id order, so a read ordered by ``security_id`` first keeps
    its order. No ids is an empty table, without a statement.
    """
    import pyarrow as pa

    ids = sorted(set(ids))
    tables = [
        _read(conn, sql, {**params, "batch": ids[i : i + batch]}, columns)
        for i in range(0, len(ids), batch)
    ]
    if not tables:
        return pa.Table.from_batches([], schema=pa.schema(columns))
    return pa.concat_tables(tables)


def _state_of(table, relation: str) -> dict:
    """The lineage source for the rows of ``table``: the highest ingestion run and
    latest load among them, and how many there are."""
    import pyarrow.compute as pc

    def top(name):
        value = pc.max(table.column(name)).as_py() if table.num_rows else None
        return value

    return _lineage_source(
        relation, top("ingestion_run_id"), top("loaded_at"), rows=table.num_rows
    )


def _years(start: date, end: date) -> list[tuple[date, date]]:
    """The range a calendar year at a time: ADR 0025 serves prices a year a call."""
    spans = []
    lo = start
    while lo <= end:
        hi = min(end, date(lo.year, 12, 31))
        spans.append((lo, hi))
        lo = hi + timedelta(days=1)
    return spans


# ---------------------------------------------------------------------------
# panel_prices
# ---------------------------------------------------------------------------
_PRICES_SQL = """
    SELECT security_id, trade_date,
           close_raw::float8, close_adj::float8, price_factor::float8,
           volume, volume_factor::float8, total_return, prev_trade_date,
           sessions_spanned, currency, shares_outstanding::float8,
           share_factor::float8, market_cap::float8, mcap_fiscal_date,
           mcap_known_from, ingestion_run_id, loaded_at
      FROM mart.fn_total_return_panel(%(start)s, %(end)s, %(ids)s::bigint[])
"""


#: ``panel_prices`` without the market cap (fafnir ADR 0025, amendment 2026-12-30).
#: mart.fn_bars_panel finds the previous bar by fn_total_return_panel's query and
#: returns both adjusted closes as exact NUMERICs, so this is that function's own
#: expression for the return, on the same operands: the same float8, bit for bit.
_RETURNS_SQL = """
    SELECT security_id, trade_date,
           close_raw::float8, close_adj::float8, price_factor::float8,
           volume,
           (close_adj / NULLIF(prev_close_adj, 0) - 1)::float8 AS total_return,
           prev_trade_date, sessions_spanned, ingestion_run_id, loaded_at
      FROM mart.fn_bars_panel(%(start)s, %(end)s, %(ids)s::bigint[])
"""

#: The columns of ``panel_prices`` that ``market_cap=False`` leaves out: the market
#: cap's own, and the volume factor, which mart.fn_bars_panel does not carry.
_MARKET_CAP_COLUMNS = frozenset(
    {
        "volume_factor",
        "currency",
        "shares_outstanding",
        "share_factor",
        "market_cap",
        "mcap_fiscal_date",
        "mcap_known_from",
    }
)


def _price_columns(market_cap: bool = True):
    import pyarrow as pa

    columns = [
        ("security_id", pa.int64()),
        ("trade_date", pa.date32()),
        ("close_raw", pa.float64()),
        ("close_adj", pa.float64()),
        ("price_factor", pa.float64()),
        ("volume", pa.int64()),
        ("volume_factor", pa.float64()),
        ("total_return", pa.float64()),
        ("prev_trade_date", pa.date32()),
        ("sessions_spanned", pa.int32()),
        ("currency", pa.string()),
        ("shares_outstanding", pa.float64()),
        ("share_factor", pa.float64()),
        ("market_cap", pa.float64()),
        ("mcap_fiscal_date", pa.date32()),
        ("mcap_known_from", pa.date32()),
    ]
    if market_cap:
        return columns
    return [c for c in columns if c[0] not in _MARKET_CAP_COLUMNS]


@_served(guard=_guard_prices)
def panel_prices(
    *,
    dsn: str,
    start_date: str | date,
    end_date: str | date,
    security_ids: Optional[list[int]] = None,
    market_cap: bool = True,
) -> Panel:
    """Per security and bar in the range: prices, total return and market cap.

    Columns: ``security_id``, ``trade_date``, ``close_raw`` (as traded),
    ``close_adj`` and ``price_factor`` (split and dividend adjusted, today's
    factors), ``volume`` (raw shares) and ``volume_factor``, ``total_return``
    (``close_adj / previous bar's close_adj - 1``; NULL for a security's first bar,
    and for one whose previous bar is over 400 days earlier), ``prev_trade_date``
    and ``sessions_spanned`` (the NYSE sessions the return covers: 1 for
    consecutive sessions, more across a gap; the caller decides what such a return
    is worth), and ``currency``, ``shares_outstanding``, ``share_factor``,
    ``market_cap``, ``mcap_fiscal_date`` and ``mcap_known_from`` from
    ``mart.fn_daily_market_cap`` (NULL on a day with no count in force). No
    delisting return: a dead security's last row is its last bar.

    ``market_cap`` False leaves out the market cap's columns (``currency``,
    ``shares_outstanding``, ``share_factor``, ``market_cap``, ``mcap_fiscal_date``,
    ``mcap_known_from``) and ``volume_factor``, for a reader that needs only returns:
    the read then runs ``mart.fn_bars_panel``, which computes no market cap, in about
    a third of the time. Every column it keeps holds the same value, bit for bit, in
    the same order, and the lineage block names no statement table, since none is read.

    ``security_ids`` None reads every security with a bar in the range. The range
    is read a calendar year a call. The lineage block reports the highest
    ingestion run and latest load among the bars returned, and the state of the
    corporate actions, factors and statements behind the adjusted closes and the
    market cap.
    """
    import pyarrow as pa

    start, end = _range(start_date, end_date, "panel_prices")
    ids = _ids(security_ids)
    columns = _price_columns(market_cap) + _lineage_columns()
    sql = _PRICES_SQL if market_cap else _RETURNS_SQL
    depends = ["core.adjustment_factor", "core.corporate_action"]
    if market_cap:
        depends += ["core.balance_sheet", "core.income_statement"]
    with _connect(dsn) as conn:
        table = pa.concat_tables(
            [
                _read(conn, sql, {"start": lo, "end": hi, "ids": ids}, columns)
                for lo, hi in _years(start, end)
            ]
        )
        with conn.cursor() as cur:
            whole = _input_state(cur, sorted(depends))
    bars = _state_of(table, "core.daily_price")
    table = table.drop_columns(["ingestion_run_id", "loaded_at"])
    relations = [
        "mart.fn_total_return_panel",
        "mart.v_daily_price_lineage",
        "mart.v_daily_price_raw",
        "mart.v_daily_price_adjusted",
        "mart.fn_daily_market_cap",
        "ref.trading_calendar",
        "mart.v_panel_input_state",
    ]
    args = {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "security_ids": ids,
    }
    if not market_cap:
        relations = [
            "mart.fn_bars_panel",
            "mart.v_daily_price_lineage",
            "mart.v_daily_price_adjusted",
            "ref.trading_calendar",
            "mart.v_panel_input_state",
        ]
        args["market_cap"] = False
    return Panel(table, _lineage("panel_prices", relations, [bars, *whole], args))


# ---------------------------------------------------------------------------
# panel_statements
# ---------------------------------------------------------------------------
_LINE_ITEMS_SQL = """
    SELECT statement, column_name AS item, item_class
      FROM ref.statement_line_item
     ORDER BY statement, column_name
"""

#: SF1's share factor, an income item the reads add beside the typed columns (0042).
_SHARE_FACTOR = ("income", "share_factor", "share_factor")

_STATEMENTS_SQL = """
    SELECT v.security_id, v.statement, v.item,
           coalesce(li.item_class, 'share_factor') AS item_class, v.period_type,
           v.fiscal_date, v.fiscal_year, v.fiscal_period, v.value::float8,
           v.version_no, v.known_from, v.known_to, v.knowledge_source,
           v.reported_currency, v.ingestion_run_id, v.loaded_at
      FROM mart.v_statement_item_versions v
      LEFT JOIN ref.statement_line_item li
        ON li.statement = v.statement AND li.column_name = v.item
     WHERE v.statement = ANY(%(statements)s)
       AND v.item = ANY(%(items)s)
       AND v.superseded_at IS NULL
       AND v.known_from <= %(end)s
       AND (v.known_to IS NULL OR v.known_to > %(start)s)
       AND (%(ids)s::bigint[] IS NULL OR v.security_id = ANY(%(ids)s::bigint[]))
     ORDER BY v.security_id, v.statement, v.item, v.period_type, v.fiscal_date,
              v.known_from
"""

_SPLITS_SQL = """
    SELECT security_id, ex_date,
           (split_numerator / split_denominator)::float8 AS split_ratio
      FROM mart.v_corporate_action
     WHERE action_type = 'split' AND split_kind = 'shares'
       AND split_numerator > 0 AND split_denominator > 0
       AND security_id = ANY(%(ids)s::bigint[])
     ORDER BY security_id, ex_date
"""


def _statement_columns():
    import pyarrow as pa

    return [
        ("security_id", pa.int64()),
        ("statement", pa.string()),
        ("item", pa.string()),
        ("item_class", pa.string()),
        ("period_type", pa.string()),
        ("fiscal_date", pa.date32()),
        ("fiscal_year", pa.int32()),
        ("fiscal_period", pa.string()),
        ("value", pa.float64()),
        ("version_no", pa.int32()),
        ("known_from", pa.date32()),
        ("known_to", pa.date32()),
        ("knowledge_source", pa.string()),
        ("reported_currency", pa.string()),
    ]


@_served(guard=_guard_statements)
def panel_statements(
    *,
    dsn: str,
    items: list[str],
    start_date: str | date,
    end_date: str | date,
    security_ids: Optional[list[int]] = None,
) -> Panel:
    """Every version of the named line items known at some time in the range.

    One row per version and item: ``security_id``, ``statement``, ``item``,
    ``item_class`` (``flow``, ``stock``, ``share_count``; ``share_factor`` for SF1's
    share factor, item ``share_factor``), ``period_type``, ``fiscal_date``,
    ``fiscal_year``, ``fiscal_period``, ``value`` (NULL kept: a version that blanks
    an item replaces the earlier value), ``version_no``, ``known_from`` and
    ``known_to`` (the knowledge interval, half-open), ``knowledge_source`` and
    ``reported_currency``. A version is returned when its interval overlaps
    [start_date, end_date]: one known only after ``end_date`` never is. Vendor
    corrections' replaced rows (``superseded_at``) are not returned. The caller
    joins as of each date in memory.

    Share counts stay in the share terms of ``known_from`` (ADR 0019).
    ``extras["splits"]`` holds the share splits of the securities returned
    (``security_id``, ``ex_date``, ``split_ratio`` as new shares per old): a count
    known on ``known_from`` is in day D's terms after multiplying by the ratios of
    the splits with ``known_from < ex_date <= D``. A spin factor is not a share
    split and is not listed.

    ``items`` are column names of the three statements (``ref.statement_line_item``)
    or ``share_factor``; an unknown name is refused, never read as empty.
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    start, end = _range(start_date, end_date, "panel_statements")
    ids = _ids(security_ids)
    if not items:
        raise DataSourceError("panel_statements needs at least one item")
    with _connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(_LINE_ITEMS_SQL)
            known = {
                (r["item"]): (r["statement"], r["item_class"]) for r in cur.fetchall()
            }
        known[_SHARE_FACTOR[1]] = (_SHARE_FACTOR[0], _SHARE_FACTOR[2])
        unknown = sorted(set(items) - set(known))
        if unknown:
            raise DataSourceError(
                f"unknown statement item(s) {', '.join(unknown)}: expected column "
                "names of ref.statement_line_item, or share_factor"
            )
        wanted = sorted(set(items))
        statements = sorted({known[i][0] for i in wanted})
        table = _read(
            conn,
            _STATEMENTS_SQL,
            {
                "statements": statements,
                "items": wanted,
                "start": start,
                "end": end,
                "ids": ids,
            },
            _statement_columns() + _lineage_columns(),
        )
        returned = sorted(set(table.column("security_id").to_pylist()))
        splits = _read(
            conn,
            _SPLITS_SQL,
            {"ids": returned},
            [
                ("security_id", pa.int64()),
                ("ex_date", pa.date32()),
                ("split_ratio", pa.float64()),
            ],
        )
        with conn.cursor() as cur:
            whole = _input_state(cur, ["core.corporate_action"])
    table_of = {
        "income": "core.income_statement",
        "balance_sheet": "core.balance_sheet",
        "cash_flow": "core.cash_flow_statement",
    }
    sources = [
        _state_of(
            table.filter(pc.equal(table.column("statement"), statement)),
            table_of[statement],
        )
        for statement in statements
    ]
    table = table.drop_columns(["ingestion_run_id", "loaded_at"])
    return Panel(
        table,
        _lineage(
            "panel_statements",
            [
                "mart.v_statement_item_versions",
                "ref.statement_line_item",
                "mart.v_corporate_action",
                "mart.v_panel_input_state",
            ],
            [*sources, *whole],
            {
                "items": wanted,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "security_ids": ids,
            },
        ),
        {"splits": splits},
    )


# ---------------------------------------------------------------------------
# panel_universe
# ---------------------------------------------------------------------------
_UNIVERSE_SQL = """
    SELECT u.security_id, u.first_trade_date, u.last_trade_date, u.delisted_date,
           u.delist_reason, u.delist_event_date, u.acquirer_security_id,
           u.survivorship_complete_from, u.share_class_role,
           u.statements_security_id, u.minted_by, u.symbol_current,
           u.company_name_current, u.exchange_code_current, u.asset_type_current,
           u.is_etf_current, u.is_fund_current, u.is_actively_trading_current,
           u.country_current, u.trading_currency_current,
           u.reported_currency_current, u.vendor_category_current,
           u.vendor_exchange_current, u.cik_current
      FROM mart.v_security_universe u
     WHERE u.security_id = ANY(%(batch)s::bigint[])
     ORDER BY u.security_id
"""


def _universe_columns():
    import pyarrow as pa

    text, day, flag, num = pa.string(), pa.date32(), pa.bool_(), pa.int64()
    return [
        ("security_id", num),
        ("first_trade_date", day),
        ("last_trade_date", day),
        ("delisted_date", day),
        ("delist_reason", text),
        ("delist_event_date", day),
        ("acquirer_security_id", num),
        ("survivorship_complete_from", day),
        ("share_class_role", text),
        ("statements_security_id", num),
        ("minted_by", text),
        ("symbol_current", text),
        ("company_name_current", text),
        ("exchange_code_current", text),
        ("asset_type_current", text),
        ("is_etf_current", flag),
        ("is_fund_current", flag),
        ("is_actively_trading_current", flag),
        ("country_current", text),
        ("trading_currency_current", text),
        ("reported_currency_current", text),
        ("vendor_category_current", text),
        ("vendor_exchange_current", text),
        ("cik_current", text),
    ]


@_served
def panel_universe(
    *,
    dsn: str,
    start_date: str | date,
    end_date: str | date,
    security_ids: Optional[list[int]] = None,
) -> Panel:
    """Per security with a bar in the range: lifecycle events and today's attributes.

    Events carry their dates and are the caller's to read as of a date:
    ``first_trade_date``, ``last_trade_date``, ``delisted_date``,
    ``delist_reason`` and ``delist_event_date`` (the feeding vendor's terminal
    event), ``acquirer_security_id``, ``survivorship_complete_from``.
    ``share_class_role`` is ``own`` (holds statements), ``secondary`` (another class
    of its issuer does: ``statements_security_id``) or ``none``. Every attribute
    fafnir holds only as of today is named ``*_current`` and is never history:
    symbol, name, exchange, asset type, fund flags, trading status, country, trading
    and reporting currency, the vendor's category and exchange, CIK.
    """
    start, end = _range(start_date, end_date, "panel_universe")
    ids = _ids(security_ids)
    with _connect(dsn) as conn:
        table = _read_by_ids(
            conn,
            _UNIVERSE_SQL,
            {},
            _range_ids(conn, start, end, ids),
            _universe_columns(),
            _UNIVERSE_BATCH,
        )
        with conn.cursor() as cur:
            whole = _input_state(
                cur,
                [
                    "core.income_statement",
                    "core.security",
                    "core.security_vendor_xref",
                    "core.vendor_security",
                    "core.vendor_security_event",
                ],
            )
    return Panel(
        table,
        _lineage(
            "panel_universe",
            [
                "mart.v_security_universe",
                "mart.v_security_lifecycle",
                "mart.v_daily_price_raw",
                "mart.v_panel_input_state",
            ],
            whole,
            {
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "security_ids": ids,
            },
        ),
    )


# ---------------------------------------------------------------------------
# panel_classification and panel_rates: the M0a and M0b reads as tables
# ---------------------------------------------------------------------------
@_served
def panel_classification(
    *,
    dsn: str,
    map_version: Optional[str] = None,
    security_ids: Optional[list[int]] = None,
) -> Panel:
    """Every SIC interval (ADR 0028) as a table: intervals, not a daily panel.

    The columns and the lineage of ``duk.datasource.db.classification`` without an
    as-of date: ``security_id``, ``scheme``, ``code``, ``valid_from`` and
    ``valid_to`` (inclusive; None while open), ``knowledge_source`` (``filed``, or
    ``carried_back`` for the stretch before a security's first matched filing,
    known only later), ``source_ref``, and with ``map_version`` the Fama-French and
    model industries. A map version that is not loaded is refused.
    """
    import pyarrow as pa

    answer = _classification(
        dsn=dsn, map_version=map_version, security_ids=security_ids
    )
    columns = [
        ("security_id", pa.int64()),
        ("scheme", pa.string()),
        ("code", pa.string()),
        ("valid_from", pa.date32()),
        ("valid_to", pa.date32()),
        ("knowledge_source", pa.string()),
        ("source_ref", pa.string()),
        ("ff49_code", pa.int16()),
        ("ff49_name", pa.string()),
        ("model_industry", pa.string()),
    ]
    rows = [tuple(r[c] for c, _ in columns) for r in answer["rows"]]
    lineage = dict(answer["lineage"], read="panel_classification")
    return Panel(_table(columns, rows), lineage)


@_served
def panel_rates(*, dsn: str, start_date: str | date, end_date: str | date) -> Panel:
    """The risk-free rate and return per NYSE session (ADR 0027) as a table.

    The rows and lineage of ``duk.datasource.db.rates``: ``date``,
    ``series_code``, ``rate_pct``, ``rate_obs_date``, ``vintage_date`` (always
    before ``date``), ``vintage_source``, ``rate_carried``, ``days`` and
    ``rf_return``. A session with no rate published before it has NULL rate and
    return, never zero.
    """
    import pyarrow as pa

    answer = _rates(dsn=dsn, start_date=start_date, end_date=end_date)
    columns = [
        ("date", pa.date32()),
        ("series_code", pa.string()),
        ("rate_pct", pa.float64()),
        ("rate_obs_date", pa.date32()),
        ("vintage_date", pa.date32()),
        ("vintage_source", pa.string()),
        ("rate_carried", pa.bool_()),
        ("days", pa.int32()),
        ("rf_return", pa.float64()),
    ]
    rows = [
        tuple(
            None if r[c] is None else (float(r[c]) if kind == pa.float64() else r[c])
            for c, kind in columns
        )
        for r in answer["rows"]
    ]
    lineage = dict(answer["lineage"], read="panel_rates")
    return Panel(_table(columns, rows), lineage)


# ---------------------------------------------------------------------------
# panel_filings and panel_attribute_snapshots (ADR 0030, migration 0054)
# ---------------------------------------------------------------------------
#: The securities the filings and snapshot reads cover are those named, else those
#: with a bar in the range (:func:`_range_ids`); each statement reads a batch of them.
_FILINGS_SQL = """
    SELECT f.security_id, f.cik, f.filing_date, f.form_type,
           f.ingestion_run_id, f.fetched_at AS loaded_at
      FROM mart.v_security_filing f
     WHERE f.filing_date <= %(end)s
       AND f.security_id = ANY(%(batch)s::bigint[])
     ORDER BY f.security_id, f.filing_date, f.form_type, f.accession_no
"""

#: About how many headers a security has landed: one a quarter, 1993 to today.
_FILINGS_PER_SECURITY = 140


def _guard_filings(kwargs: dict) -> None:
    _range(kwargs.get("start_date"), kwargs.get("end_date"), "panel_filings")
    ids = _ids(kwargs.get("security_ids"))
    n = len(ids) if ids is not None else _UNIVERSE_ESTIMATE
    _refuse_over_api("panel_filings", n * _FILINGS_PER_SECURITY)


def _filing_columns():
    import pyarrow as pa

    return [
        ("security_id", pa.int64()),
        ("cik", pa.string()),
        ("filing_date", pa.date32()),
        ("form_type", pa.string()),
    ]


@_served(guard=_guard_filings)
def panel_filings(
    *,
    dsn: str,
    start_date: str | date,
    end_date: str | date,
    security_ids: Optional[list[int]] = None,
) -> Panel:
    """Every landed EDGAR filing header of the securities, up to ``end_date``.

    The contract of fu's ADR 0003 (its M4b amendment). One row per header in
    ``landing.edgar_filing_header`` (ADR 0028) whose CIK is a security's
    (``mart.v_security_cik``), for every security with a bar in
    ``[start_date, end_date]``, or for ``security_ids`` when given, with
    ``filing_date <= end_date``: every such filing, those before ``start_date``
    included, so the reader knows the status in force when the range begins. A CIK
    that is several securities' gives one row per security. Columns, in order:
    ``security_id`` (int64), ``cik`` (string, ten digits), ``filing_date``
    (date32, EDGAR's index date), ``form_type`` (string, as the index writes it).
    Ordered by security, filing date and form type.

    What it is not: every filing a company made. The loader lands at most one
    header per CIK and quarter, preferring a report that states the filer status
    (the 10-K and 10-Q family, 20-F, 40-F, 6-K), and the nightly adds one where a
    quarter has none; a status change is dated by the quarter's landed filing.
    """
    start, end = _range(start_date, end_date, "panel_filings")
    ids = _ids(security_ids)
    columns = _filing_columns() + _lineage_columns()
    with _connect(dsn) as conn:
        covered = ids if ids is not None else _range_ids(conn, start, end, None)
        table = _read_by_ids(
            conn, _FILINGS_SQL, {"end": end}, covered, columns, _FILINGS_BATCH
        )
    headers = _state_of(table, "landing.edgar_filing_header")
    table = table.drop_columns(["ingestion_run_id", "loaded_at"])
    return Panel(
        table,
        _lineage(
            "panel_filings",
            [
                "mart.v_security_filing",
                "mart.v_security_cik",
                "mart.v_daily_price_raw",
            ],
            [headers],
            {
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "security_ids": ids,
            },
        ),
    )


_SNAPSHOT_SQL = """
    WITH rows AS (
        SELECT a.security_id, a.snapshot_date, a.exchange_code, a.vendor_category,
               a.trading_currency, a.is_etf, a.is_fund, a.ingestion_run_id,
               a.recorded_at,
               lead(a.snapshot_date) OVER (PARTITION BY a.security_id
                                           ORDER BY a.snapshot_date) AS next_date
          FROM mart.v_security_attribute_snapshot a
         WHERE a.security_id = ANY(%(batch)s::bigint[])
           AND a.snapshot_date <= %(end)s
    )
    SELECT security_id, greatest(snapshot_date, %(start)s) AS snapshot_date,
           exchange_code, vendor_category, trading_currency, is_etf, is_fund,
           ingestion_run_id, recorded_at AS loaded_at
      FROM rows
     WHERE snapshot_date >= %(start)s
        OR next_date IS NULL OR next_date > %(start)s
     ORDER BY security_id, snapshot_date
"""


def _guard_snapshots(kwargs: dict) -> None:
    start, end = _range(
        kwargs.get("start_date"), kwargs.get("end_date"), "panel_attribute_snapshots"
    )
    ids = _ids(kwargs.get("security_ids"))
    n = len(ids) if ids is not None else _UNIVERSE_ESTIMATE
    # A row in force when the range begins, and a change now and then after it.
    _refuse_over_api("panel_attribute_snapshots", n * (2 + (end - start).days // 365))


def _snapshot_columns():
    import pyarrow as pa

    return [
        ("security_id", pa.int64()),
        ("snapshot_date", pa.date32()),
        ("exchange_code", pa.string()),
        ("vendor_category", pa.string()),
        ("trading_currency", pa.string()),
        ("is_etf", pa.bool_()),
        ("is_fund", pa.bool_()),
    ]


@_served(guard=_guard_snapshots)
def panel_attribute_snapshots(
    *,
    dsn: str,
    start_date: str | date,
    end_date: str | date,
    security_ids: Optional[list[int]] = None,
) -> Panel:
    """The recorded attributes of the securities over the range (ADR 0030).

    The layout fu's ``scripts/measure_estu_attributes.py --snapshot`` reads, one row
    per security and ``snapshot_date``: ``security_id`` (int64), ``snapshot_date``
    (date32), ``exchange_code``, ``vendor_category``, ``trading_currency``
    (string), ``is_etf``, ``is_fund`` (bool). The snapshot records a row only when
    something changes, so the rows here are each security's state in force on
    ``start_date``, dated ``start_date``, and every change recorded after it up to
    ``end_date``, dated the day it was recorded: ``snapshot_date`` is the first day
    in the range the row's attributes were held. A security with nothing recorded
    by ``end_date`` (the snapshot began later, or it was never snapshotted) has no
    row: nothing is inferred before the first snapshot. Securities: those with a
    bar in the range, or ``security_ids``.
    """
    start, end = _range(start_date, end_date, "panel_attribute_snapshots")
    ids = _ids(security_ids)
    columns = _snapshot_columns() + _lineage_columns()
    with _connect(dsn) as conn:
        covered = ids if ids is not None else _range_ids(conn, start, end, None)
        table = _read_by_ids(
            conn,
            _SNAPSHOT_SQL,
            {"start": start, "end": end},
            covered,
            columns,
            _SNAPSHOT_BATCH,
        )
    recorded = _state_of(table, "core.security_attribute_snapshot")
    table = table.drop_columns(["ingestion_run_id", "loaded_at"])
    return Panel(
        table,
        _lineage(
            "panel_attribute_snapshots",
            ["mart.v_security_attribute_snapshot", "mart.v_daily_price_raw"],
            [recorded],
            {
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "security_ids": ids,
            },
        ),
    )


# ---------------------------------------------------------------------------
# panel_bars (ADR 0041, migration 0056)
# ---------------------------------------------------------------------------
_BARS_SQL = """
    SELECT security_id, trade_date,
           open_adj::float8, high_adj::float8, low_adj::float8, close_adj::float8,
           close_raw::float8, price_factor::float8, volume, prev_trade_date,
           prev_close_adj::float8, sessions_spanned, ohlc_degenerate,
           ingestion_run_id, loaded_at
      FROM mart.fn_bars_panel(%(start)s, %(end)s, %(ids)s::bigint[])
"""


def _bar_columns():
    import pyarrow as pa

    return [
        ("security_id", pa.int64()),
        ("trade_date", pa.date32()),
        ("open_adj", pa.float64()),
        ("high_adj", pa.float64()),
        ("low_adj", pa.float64()),
        ("close_adj", pa.float64()),
        ("close_raw", pa.float64()),
        ("price_factor", pa.float64()),
        ("volume", pa.int64()),
        ("prev_trade_date", pa.date32()),
        ("prev_close_adj", pa.float64()),
        ("sessions_spanned", pa.int32()),
        ("ohlc_degenerate", pa.bool_()),
    ]


@_served(guard=_guard_bars)
def panel_bars(
    *,
    dsn: str,
    start_date: str | date,
    end_date: str | date,
    security_ids: Optional[list[int]] = None,
) -> Panel:
    """Per security and bar in the range: adjusted open, high, low and close.

    Columns: ``security_id``, ``trade_date``; ``open_adj``, ``high_adj``,
    ``low_adj`` and ``close_adj`` (the raw price times the bar's cumulative price
    factor, today's factors, as ``mart.v_daily_price_adjusted`` applies them);
    ``close_raw`` (as traded) and ``price_factor``; ``volume`` (raw shares);
    ``prev_trade_date`` and ``prev_close_adj`` (the security's previous bar,
    however far back, and for a security's first bar in a calendar year's read its
    last bar within 400 days before that read's first day, NULL if none; its
    adjusted close under today's factors: Yang-Zhang's overnight term);
    ``sessions_spanned``
    (NYSE sessions from the previous bar: 1 for consecutive sessions); and
    ``ohlc_degenerate`` (the raw open, high, low and close all equal: a fund's NAV
    bar, or a stock's single trade). The flag decides nothing: the caller refuses a
    range estimator where a bar has no range, never this read, and nothing is
    returned as a zero range in place of that decision.

    The previous bar is ``panel_prices``' (ADR 0025 amendment, item 6):
    ``close_adj``, ``prev_trade_date`` and ``sessions_spanned`` equal its values.
    Adjusted levels move when a later split or dividend is loaded; ratios within a
    bar, and to the previous bar's adjusted close, do not. A use that needs a
    price level (a threshold, a dollar range) must not take it from here (ADR 0041,
    the adjustment caveat).

    ``security_ids`` None reads every security with a bar in the range. The range
    is read a calendar year a call. The lineage block reports the highest
    ingestion run and latest load among the bars returned, and the state of the
    corporate actions and factors behind the adjusted prices.
    """
    import pyarrow as pa

    start, end = _range(start_date, end_date, "panel_bars")
    ids = _ids(security_ids)
    columns = _bar_columns() + _lineage_columns()
    with _connect(dsn) as conn:
        table = pa.concat_tables(
            [
                _read(conn, _BARS_SQL, {"start": lo, "end": hi, "ids": ids}, columns)
                for lo, hi in _years(start, end)
            ]
        )
        with conn.cursor() as cur:
            whole = _input_state(
                cur, ["core.adjustment_factor", "core.corporate_action"]
            )
    bars = _state_of(table, "core.daily_price")
    table = table.drop_columns(["ingestion_run_id", "loaded_at"])
    return Panel(
        table,
        _lineage(
            "panel_bars",
            [
                "mart.fn_bars_panel",
                "mart.v_daily_price_lineage",
                "mart.v_daily_price_adjusted",
                "ref.trading_calendar",
                "mart.v_panel_input_state",
            ],
            [bars, *whole],
            {
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "security_ids": ids,
            },
        ),
    )


# ---------------------------------------------------------------------------
# panel_calendar and panel_treasury_rates (fafnir#396)
# ---------------------------------------------------------------------------
@_served
def panel_calendar(
    *,
    dsn: str,
    start_date: str | date,
    end_date: str | date,
    exchange: str = "NYSE",
) -> Panel:
    """``exchange``'s calendar rows from ``start_date`` to ``end_date``, as
    ``db.calendar_days`` returns them, with a lineage block.

    Columns: ``date``, ``is_open`` (False: an ad-hoc closure the seed's rule did
    not predict) and ``session_note``. A day with no row inside the calendar's span
    is a closed day; outside it, unknown (``db.calendars`` gives each span).

    ``ref.trading_calendar`` is seeded and corrected by migrations, never by an
    ingestion run, so the block's one source has no run and no load time
    (``max_ingestion_run_id`` and ``latest_loaded_at`` are null). Its state is
    stated instead: the venue's rows, open and closed days, first and last date,
    and ``content_sha256``, a SHA-256 over every row of the venue, in date order,
    as ``date|is_open|session_note`` lines. Two reads with the same digest read the
    same calendar.
    """
    import pyarrow as pa

    start, end = _range(start_date, end_date, "panel_calendar")
    venue = str(exchange or "").strip().upper()
    if not venue:
        raise DataSourceError("panel_calendar needs an exchange")
    with _connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(_CALENDAR_DAYS_SQL, {"exchange": venue, "start": start, "end": end})
        rows = cur.fetchall()
        cur.execute(_CALENDAR_STATE_SQL, {"exchange": venue})
        state = cur.fetchone()
    if not state["rows"]:
        raise DataSourceError(
            f"the warehouse holds no calendar for {venue!r}: `duk tc` lists "
            "the venues it holds"
        )
    columns = [
        ("date", pa.date32()),
        ("is_open", pa.bool_()),
        ("session_note", pa.string()),
    ]
    table = _table(
        columns, [(r["date"], r["is_open"], r["session_note"]) for r in rows]
    )
    source = {
        "relation": "ref.trading_calendar",
        "max_ingestion_run_id": None,
        "latest_loaded_at": None,
        "exchange": venue,
        "rows": int(state["rows"]),
        "open_days": int(state["open_days"]),
        "closed_days": int(state["closed_days"]),
        "first_date": state["first_date"].isoformat(),
        "last_date": state["last_date"].isoformat(),
        "content_sha256": state["content_sha256"],
    }
    return Panel(
        table,
        _lineage(
            "panel_calendar",
            ["ref.trading_calendar"],
            [source],
            {
                "exchange": venue,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
            },
        ),
    )


@_served
def panel_treasury_rates(
    *,
    dsn: str,
    start_date: str | date,
    end_date: str | date,
    as_of: Optional[str | date] = None,
) -> Panel:
    """The stored Treasury curve from ``start_date`` to ``end_date``, as
    ``db.treasury_rates`` returns it, with a lineage block.

    Columns: ``date`` (the observation date), ``tenor`` (the name ``duk yc``
    prints), ``tenor_months``, ``series_code``, ``value`` (percent per annum, as
    published), ``vintage_date`` and ``vintage_source``. One row per observation
    date and tenor that holds a value. ``as_of`` reads the curve as it was known
    on that date: each value at its latest vintage published on or before it, and
    no observation first published after it (``mart.fn_treasury_rate_as_of``).
    Without it, the latest vintage of everything (``mart.v_treasury_rate``),
    which a point-in-time reader must not use.

    ``extras["tenors"]`` says what the warehouse holds for each tenor
    (``observations``, ``first_obs_date``, ``last_obs_date``), so a reader can tell
    a tenor that is absent from one with no value that day. The block's sources
    are the stored observations' state, as ``db.rates`` reports it: their highest
    ingestion run, latest load and count.
    """
    import pyarrow as pa

    start, end = _range(start_date, end_date, "panel_treasury_rates")
    known = _parse_date(as_of, "as-of date")
    with _connect(dsn) as conn, conn.cursor() as cur:
        relation, rows, tenors, sources = _read_treasury_curve(
            cur, start=start, end=end, as_of=known, state=True
        )
    columns = [
        ("date", pa.date32()),
        ("tenor", pa.string()),
        ("tenor_months", pa.int32()),
        ("series_code", pa.string()),
        ("value", pa.float64()),
        ("vintage_date", pa.date32()),
        ("vintage_source", pa.string()),
    ]
    table = _table(
        columns,
        [
            tuple(
                None if r[c] is None else (float(r[c]) if c == "value" else r[c])
                for c, _ in columns
            )
            for r in rows
        ],
    )
    tenor_columns = [
        ("tenor", pa.string()),
        ("series_code", pa.string()),
        ("observations", pa.int64()),
        ("first_obs_date", pa.date32()),
        ("last_obs_date", pa.date32()),
    ]
    held = _table(
        tenor_columns, [tuple(t[c] for c, _ in tenor_columns) for t in tenors]
    )
    return Panel(
        table,
        _lineage(
            "panel_treasury_rates",
            [relation, "mart.v_treasury_rate_vintage", "mart.v_treasury_rate_state"],
            sources,
            {
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "as_of": None if known is None else known.isoformat(),
            },
        ),
        {"tenors": held},
    )


# ---------------------------------------------------------------------------
# panel_dq_flags (ADR 0042 §1, migration 0066, fafnir#395)
# ---------------------------------------------------------------------------
#: The severities a flag carries, lowest first.
SEVERITIES = ("info", "warn", "error")

_DQ_FLAGS_SQL = """
    SELECT flag_id, security_id, trade_date, check_name, severity, detected_at,
           resolved_at
      FROM mart.fn_dq_flags_panel(%(start)s, %(end)s, %(ids)s::bigint[],
                                  %(severity)s)
"""


def _dq_flag_columns():
    import pyarrow as pa

    return [
        ("flag_id", pa.int64()),
        ("security_id", pa.int64()),
        ("trade_date", pa.date32()),
        ("check_name", pa.string()),
        ("severity", pa.string()),
        ("detected_at", pa.timestamp("us", tz="UTC")),
        ("resolved_at", pa.timestamp("us", tz="UTC")),
    ]


def _severity(min_severity) -> str:
    value = str(min_severity or "").strip().lower()
    if value not in SEVERITIES:
        raise DataSourceError(
            f"min_severity must be one of {', '.join(SEVERITIES)}, not {min_severity!r}"
        )
    return value


def _api_rows(result) -> None:
    """An answer over :data:`API_PANEL_ROWS` rows is refused over the API: the
    flags in a range cannot be counted from the arguments."""
    rows = result.table.num_rows
    if rows > API_PANEL_ROWS:
        raise DataSourceError(
            f"panel_dq_flags returned {rows:,} rows, more than the fafnir API "
            f"answers ({API_PANEL_ROWS:,}). Read it over a database connection on "
            "the host (FAFNIR_DSN), or narrow the range or the securities"
        )


@_served(check=_api_rows)
def panel_dq_flags(
    *,
    dsn: str,
    start_date: str | date,
    end_date: str | date,
    security_ids: Optional[list[int]] = None,
    min_severity: str = "error",
) -> Panel:
    """The data-quality flags on bars in the range, open or since resolved.

    Columns: ``flag_id`` (``ops.data_quality_flag``'s id), ``security_id``,
    ``trade_date`` (the bar the flag names), ``check_name``, ``severity``
    (``info``, ``warn`` or ``error``), ``detected_at`` and ``resolved_at`` (UTC;
    ``resolved_at`` NULL while the flag is open). One row per flag, ordered by
    security, date and flag: a ``price_*`` flag repeats once per re-detection, so a
    bar can carry several of one check.

    Resolved flags are returned so that a reader at origin ``t`` decides "open as
    of t" itself, with no look-ahead: ``detected_at <= t`` and (``resolved_at`` is
    NULL or ``> t``) (ADR 0042 §1). A flag is on a bar when it is about
    ``core.daily_price``, names a security, and its key names a date (``gap``,
    ``outlier``, ``price_*``, ``dorq_*``); ``stale``, ``sparse_coverage`` and the
    vendor checks are not. ``min_severity`` keeps that severity and above
    (default ``error``, the level norn's input rule reads). ``security_ids`` None
    reads every security.

    The lineage block's source is the queue as this answer saw it: the rows
    returned, the highest flag id among them (``max_flag_id``) and the latest
    detection or resolution among them (``latest_loaded_at``). A flag detected
    later is a new id; one resolved later changes ``resolved_at``, which a reader
    applying "as of t" for a past t does not see.
    """
    start, end = _range(start_date, end_date, "panel_dq_flags")
    ids = _ids(security_ids)
    severity = _severity(min_severity)
    columns = _dq_flag_columns()
    with _connect(dsn) as conn:
        table = _read(
            conn,
            _DQ_FLAGS_SQL,
            {"start": start, "end": end, "ids": ids, "severity": severity},
            columns,
        )
    import pyarrow.compute as pc

    def top(name):
        return pc.max(table.column(name)).as_py() if table.num_rows else None

    changes = [t for t in (top("detected_at"), top("resolved_at")) if t is not None]
    source = _lineage_source(
        "ops.data_quality_flag",
        None,
        max(changes) if changes else None,
        rows=table.num_rows,
        max_flag_id=top("flag_id"),
    )
    return Panel(
        table,
        _lineage(
            "panel_dq_flags",
            ["mart.fn_dq_flags_panel", "mart.v_dq_flag_bar"],
            [source],
            {
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "security_ids": ids,
                "min_severity": severity,
            },
        ),
    )


#: The bulk reads by the name ``duk panel`` takes.
PANELS = {
    "prices": panel_prices,
    "statements": panel_statements,
    "universe": panel_universe,
    "classification": panel_classification,
    "rates": panel_rates,
    "filings": panel_filings,
    "attribute-snapshots": panel_attribute_snapshots,
    "bars": panel_bars,
    "calendar": panel_calendar,
    "treasury-rates": panel_treasury_rates,
    "dq-flags": panel_dq_flags,
}
