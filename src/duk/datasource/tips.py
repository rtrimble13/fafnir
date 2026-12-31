"""
Treasury inflation-protected securities (fafnir ADR 0046, migration 0078): the reads
behind ``duk tips``.

- :func:`tips_securities`: each issue's terms, with its reopenings.
- :func:`tips_index`: Treasury's daily reference CPI, and one issue's index ratio.
- :func:`tips_prices`: each issue's daily price, Treasury's own where its file was
  loaded and otherwise an estimate, each saying which, with its real yield.

Every number is a ``Decimal``, as stored or computed in ``Decimal``. ``as_of`` reads
what was known at the end of that day: an issue from its first auction, a reopening
from its own, a reference CPI from the day Treasury published it, an estimate from
the day it was made. Each read returns
``rows`` and a ``lineage`` block (ADR 0025 §3).
"""

from __future__ import annotations

from datetime import date
from typing import Optional

from duk import tips_math
from duk.datasource.base import DataSourceError
from duk.datasource.db import (
    _connect,
    _lineage,
    _lineage_source,
    _parse_date,
    _served,
)

_SECURITIES_SQL = """
    SELECT s.cusip, s.security_type, s.original_term, s.coupon_pct, s.dated_date,
           s.original_issue_date, s.maturity_date, s.ref_cpi_dated_date,
           s.first_known_on, a.reopenings, a.par_awarded
      FROM mart.v_tips_security s
      CROSS JOIN LATERAL (
            SELECT coalesce(array_agg(a.issue_date ORDER BY a.issue_date)
                            FILTER (WHERE a.is_reopening), '{}') AS reopenings,
                   sum(a.par_awarded) AS par_awarded
              FROM mart.v_tips_auction a
             WHERE a.cusip = s.cusip
               AND (%(as_of)s::date IS NULL OR a.auction_date <= %(as_of)s::date)) a
     WHERE (%(as_of)s::date IS NULL OR s.first_known_on <= %(as_of)s::date)
       AND (%(matured)s OR s.maturity_date > %(on)s::date)
       AND (%(cusips)s::text[] IS NULL OR s.cusip = ANY(%(cusips)s::text[]))
     ORDER BY s.maturity_date, s.cusip
"""

_INDEX_SQL = """
    SELECT r.index_date AS date, r.ref_cpi,
           mart.fn_tips_index_ratio(r.ref_cpi, s.ref_cpi_dated_date) AS index_ratio,
           r.published_on
      FROM mart.v_tips_reference_cpi r
      LEFT JOIN mart.v_tips_security s ON s.cusip = %(cusip)s
     WHERE r.index_date BETWEEN %(start)s::date AND %(end)s::date
       AND (%(as_of)s::date IS NULL OR r.published_on <= %(as_of)s::date)
       AND (%(cusip)s::text IS NULL
            OR r.index_date BETWEEN s.dated_date AND s.maturity_date)
     ORDER BY r.index_date
"""

_LAST_PRICE_DAY_SQL = """
    SELECT greatest(
        (SELECT max(price_date) FROM mart.v_tips_price
          WHERE %(as_of)s::date IS NULL OR price_date <= %(as_of)s::date),
        (SELECT max(price_date) FROM mart.v_tips_price_estimate
          WHERE NOT %(actual_only)s
            AND (%(as_of)s::date IS NULL OR known_on <= %(as_of)s::date))) AS day
"""

_PRICES_SQL = """
    WITH actual AS (
        SELECT cusip, price_date, buy, sell, end_of_day
          FROM mart.v_tips_price
         WHERE price_date BETWEEN %(start)s::date AND %(end)s::date
           AND (%(as_of)s::date IS NULL OR price_date <= %(as_of)s::date)
           AND (%(cusips)s::text[] IS NULL OR cusip = ANY(%(cusips)s::text[]))
    ), estimate AS (
        SELECT DISTINCT ON (cusip, price_date) cusip, price_date, price, method
          FROM mart.v_tips_price_estimate
         WHERE price_date BETWEEN %(start)s::date AND %(end)s::date
           AND (%(as_of)s::date IS NULL OR known_on <= %(as_of)s::date)
           AND (%(cusips)s::text[] IS NULL OR cusip = ANY(%(cusips)s::text[]))
         ORDER BY cusip, price_date, known_on DESC
    )
    SELECT price_date AS date, cusip, s.coupon_pct, s.maturity_date,
           coalesce(a.end_of_day, a.buy, a.sell, e.price) AS price,
           CASE WHEN a.end_of_day IS NOT NULL THEN 'end_of_day'
                WHEN a.buy IS NOT NULL THEN 'buy'
                WHEN a.sell IS NOT NULL THEN 'sell'
                ELSE 'estimate' END AS price_from,
           mart.fn_tips_index_ratio(r.ref_cpi, s.ref_cpi_dated_date) AS index_ratio,
           a.buy, a.sell, a.end_of_day, e.price AS estimate, e.method AS estimate_method
      FROM actual a
      FULL JOIN estimate e USING (cusip, price_date)
      JOIN mart.v_tips_security s USING (cusip)
      LEFT JOIN mart.v_tips_reference_cpi r ON r.index_date = price_date
     WHERE NOT %(actual_only)s OR a.cusip IS NOT NULL
     ORDER BY price_date, s.maturity_date, cusip
"""

_STATE_SQL = """
    SELECT relation, row_count, max_ingestion_run_id, latest_loaded_at
      FROM mart.v_tips_state
     WHERE relation = ANY(%(relations)s)
     ORDER BY relation
"""

#: How a real yield is computed, said in every price read's lineage block.
YIELD_CONVENTION = (
    "31 CFR 356 Appendix B: semi-annual compounding, simple interest to the next "
    "coupon, actual/actual; settlement on the price date"
)

#: What an estimate is, said in every price read's lineage block that may hold one.
ESTIMATE_BASIS = (
    "price_from = estimate: inferred from the Federal Reserve Board's fitted real "
    "yield curve, not a quote; not evidence of whether an issue is rich or cheap"
)


def _cusips(cusips) -> Optional[list[str]]:
    if cusips is None:
        return None
    if isinstance(cusips, str):
        raise DataSourceError("cusips is a list of CUSIPs, not one string")
    out = sorted({str(c).strip().upper() for c in cusips} - {""})
    if not out:
        raise DataSourceError("cusips is empty: leave it out to read every issue")
    return out


def _read(cur, sql: str, params: dict) -> list[dict]:
    try:
        cur.execute(sql, params)
    except Exception as exc:  # noqa: BLE001 -- one case is translated
        if getattr(exc, "sqlstate", None) in ("42P01", "42883"):
            raise DataSourceError(
                "this warehouse holds no TIPS: they arrive with fafnir migration "
                "0078 (`fafnir db migrate`, then `fafnir ingest tips`, on the host)"
            ) from exc
        raise
    return [dict(r) for r in cur.fetchall()]


def _known(cur, cusips: Optional[list[str]]) -> None:
    """Refuse a CUSIP that is not a TIPS, rather than answer with nothing."""
    if cusips is None:
        return
    rows = _read(
        cur,
        "SELECT cusip FROM mart.v_tips_security WHERE cusip = ANY(%(cusips)s)",
        {"cusips": cusips},
    )
    unknown = sorted(set(cusips) - {r["cusip"] for r in rows})
    if unknown:
        raise DataSourceError(f"not a TIPS fafnir holds: {', '.join(unknown)}")


def _block(cur, read: str, views: list[str], tables: list[str], args: dict, **extra):
    sources = [
        _lineage_source(
            s["relation"],
            s["max_ingestion_run_id"],
            s["latest_loaded_at"],
            rows=s["row_count"],
        )
        for s in _read(cur, _STATE_SQL, {"relations": tables})
    ]
    shown = {k: v.isoformat() if isinstance(v, date) else v for k, v in args.items()}
    return _lineage(read, [*views, "mart.v_tips_state"], sources, shown, **extra)


@_served
def tips_securities(
    *,
    dsn: str,
    as_of: Optional[str | date] = None,
    include_matured: bool = False,
    cusips: Optional[list[str]] = None,
) -> dict:
    """Each TIPS' terms, by maturity.

    ``rows``: ``cusip``, ``security_type``, ``original_term``, ``coupon_pct``
    (percent a year), ``dated_date`` (interest and indexation run from it),
    ``original_issue_date``, ``maturity_date``, ``ref_cpi_dated_date`` (the base of
    its index ratios), ``first_known_on`` (its first auction), ``reopenings`` (their
    issue dates) and ``par_awarded`` (US dollars, over the auctions counted; what the
    Federal Reserve took on top is not in it).

    An issue that has matured by ``as_of`` (today without one) is left out unless
    ``include_matured``.
    """
    known = _parse_date(as_of, "as-of date")
    wanted = _cusips(cusips)
    params = {
        "as_of": known,
        "on": known or date.today(),
        "matured": bool(include_matured),
        "cusips": wanted,
    }
    with _connect(dsn) as conn, conn.cursor() as cur:
        _known(cur, wanted)
        rows = _read(cur, _SECURITIES_SQL, params)
        lineage = _block(
            cur,
            "tips_securities",
            ["mart.v_tips_security", "mart.v_tips_auction"],
            ["core.tips_security", "core.tips_auction"],
            {
                "as_of": known,
                "include_matured": bool(include_matured),
                "cusips": wanted,
            },
        )
    return {"rows": rows, "lineage": lineage}


@_served
def tips_index(
    *,
    dsn: str,
    start_date: str | date,
    end_date: str | date,
    cusip: Optional[str] = None,
    as_of: Optional[str | date] = None,
) -> dict:
    """Treasury's daily reference CPI, and with ``cusip`` that issue's index ratio.

    ``rows``: ``date``, ``ref_cpi``, ``index_ratio`` (None without ``cusip``) and
    ``published_on``. With ``cusip``, only from its dated date to its maturity. The
    reference CPI is stored from 2008-05-01 and runs to the end of the month after the
    last CPI release; a day outside that is absent, never estimated.

    The index ratio may be below 1. At maturity Treasury repays no less than par: that
    floor is the reader's to apply, to the principal and not to the ratio.
    """
    start = _parse_date(start_date, "start date")
    end = _parse_date(end_date, "end date")
    known = _parse_date(as_of, "as-of date")
    if start is None or end is None:
        raise DataSourceError("tips_index needs a start date and an end date")
    if end < start:
        raise DataSourceError(f"end date {end} precedes start date {start}")
    wanted = _cusips([cusip]) if cusip is not None else None
    one = wanted[0] if wanted else None
    with _connect(dsn) as conn, conn.cursor() as cur:
        _known(cur, wanted)
        rows = _read(
            cur, _INDEX_SQL, {"start": start, "end": end, "cusip": one, "as_of": known}
        )
        lineage = _block(
            cur,
            "tips_index",
            ["mart.v_tips_reference_cpi", "mart.v_tips_security"],
            ["core.tips_reference_cpi", "core.tips_security"],
            {"start_date": start, "end_date": end, "cusip": one, "as_of": known},
        )
    return {"rows": rows, "lineage": lineage}


@_served
def tips_prices(
    *,
    dsn: str,
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
    cusips: Optional[list[str]] = None,
    as_of: Optional[str | date] = None,
    actual_only: bool = False,
) -> dict:
    """Each TIPS' daily price: Treasury's own where it is held, else an estimate.

    ``rows``: ``date``, ``cusip``, ``coupon_pct``, ``maturity_date``; ``price``, per 100
    of par, clean, before inflation adjustment; ``price_from``, which price that is:
    Treasury's ``end_of_day``, else its ``buy``, else its ``sell``, else ``estimate``;
    ``real_yield_pct``, computed from ``price``; ``index_ratio`` on the date (None
    before 2008-05-01), so ``price`` times it is the clean price in dollars; then the
    parts: ``buy``, ``sell`` and ``end_of_day`` (None where Treasury posted none or no
    file was loaded), ``estimate`` and ``estimate_method`` (``curve`` or
    ``curve_shifted``), kept beside an actual price so the two can be compared.

    An estimate is inferred from the Federal Reserve Board's fitted real yield curve.
    It values a holding; it is not a quote and cannot say whether an issue is rich or
    cheap. ``actual_only`` leaves out every row that has nothing else.

    With neither ``start_date`` nor ``end_date``, the last day held (by ``as_of``).
    """
    start = _parse_date(start_date, "start date")
    end = _parse_date(end_date, "end date")
    known = _parse_date(as_of, "as-of date")
    wanted = _cusips(cusips)
    if (start is None) != (end is None):
        raise DataSourceError(
            "tips_prices needs both a start date and an end date, or neither (the "
            "last day held)"
        )
    if start is not None and end < start:
        raise DataSourceError(f"end date {end} precedes start date {start}")
    params = {
        "start": start,
        "end": end,
        "cusips": wanted,
        "as_of": known,
        "actual_only": bool(actual_only),
    }
    with _connect(dsn) as conn, conn.cursor() as cur:
        _known(cur, wanted)
        if start is None:
            day = _read(cur, _LAST_PRICE_DAY_SQL, params)[0]["day"]
            params["start"] = params["end"] = day
        found = _read(cur, _PRICES_SQL, params)
        lineage = _block(
            cur,
            "tips_prices",
            [
                "mart.v_tips_price",
                "mart.v_tips_price_estimate",
                "mart.v_tips_security",
                "mart.v_tips_reference_cpi",
            ],
            [
                "core.tips_price",
                "core.tips_price_estimate",
                "core.tips_security",
                "core.tips_reference_cpi",
            ],
            {
                "start_date": start,
                "end_date": end,
                "cusips": wanted,
                "as_of": known,
                "actual_only": bool(actual_only),
            },
            yield_convention=YIELD_CONVENTION,
            estimates=ESTIMATE_BASIS,
        )
    rows = []
    for r in found:
        row = {}
        for name, value in r.items():
            row[name] = value
            if name == "price_from":
                row["real_yield_pct"] = tips_math.real_yield(
                    r["price"], r["coupon_pct"], r["date"], r["maturity_date"]
                )
        rows.append(row)
    return {"rows": rows, "lineage": lineage}
