#!/usr/bin/env python3
"""Time the bulk panel reads (ADR 0025, 0041) against a warehouse: not part of CI.

Milestone M3's exit criteria are measured on the host, over a database
connection: one year of ``panel_prices`` for every security in under 60 seconds,
and the three statements' key items over all history in under five minutes
(doc/plans/factor-platform-sizing.md). The forecast platform's VM-A3 holds one
year of ``panel_bars`` to the same 60 seconds (ADR 0041). This reads them, prints
the elapsed time, the rows and peak memory, and with ``--explain`` the plans of the
price and bar functions for the same year, for the sizing report.

    FAFNIR_DSN=... python scripts/time_panel_reads.py --year 2025
    FAFNIR_DSN=... python scripts/time_panel_reads.py --year 2025 --explain
    FAFNIR_DSN=... python scripts/time_panel_reads.py --year 2025 --skip-statements

It only reads. Run it on the host as the read role duk uses, not over the HTTP
API (which refuses requests this size by design).
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import sys
import time
from datetime import date

#: The statement items the factor model's v1 descriptors read (fu ADR 0005).
KEY_ITEMS = [
    "revenue",
    "gross_profit",
    "operating_income",
    "net_income",
    "net_income_common",
    "weighted_average_shares",
    "total_assets",
    "total_equity_parent",
    "total_debt",
    "shares_outstanding",
    "net_cash_operating",
    "capital_expenditure",
    "dividends_paid",
    "share_factor",
]


def _peak_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def _time(label: str, read, **kwargs) -> dict:
    started = time.perf_counter()
    panel = read(**kwargs)
    elapsed = time.perf_counter() - started
    row = {
        "read": label,
        "seconds": round(elapsed, 2),
        "rows": panel.table.num_rows,
        "arrow_mb": round(panel.table.nbytes / 1e6, 1),
        "peak_rss_mb": round(_peak_mb(), 1),
    }
    print(json.dumps(row), flush=True)
    return row


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--year", type=int, default=date.today().year - 1)
    parser.add_argument("--since", default="1998-01-01", help="statements' first day")
    parser.add_argument(
        "--explain", action="store_true", help="print the price and bar plans"
    )
    parser.add_argument("--skip-statements", action="store_true")
    args = parser.parse_args(argv)
    dsn = os.environ.get("FAFNIR_DSN")
    if not dsn:
        print("set FAFNIR_DSN to the warehouse's read DSN", file=sys.stderr)
        return 2

    from duk.datasource import panels

    start, end = date(args.year, 1, 1), date(args.year, 12, 31)
    if args.explain:
        import psycopg

        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            for function in ("fn_total_return_panel", "fn_bars_panel"):
                cur.execute(
                    "EXPLAIN (ANALYZE, BUFFERS) SELECT * "
                    f"FROM mart.{function}(%s, %s, NULL)",
                    (start, end),
                )
                print(f"-- mart.{function}")
                print("\n".join(r[0] for r in cur.fetchall()))
    _time("panel_prices", panels.panel_prices, dsn=dsn, start_date=start, end_date=end)
    _time(
        "panel_prices, market_cap=False",
        panels.panel_prices,
        dsn=dsn,
        start_date=start,
        end_date=end,
        market_cap=False,
    )
    _time("panel_bars", panels.panel_bars, dsn=dsn, start_date=start, end_date=end)
    if not args.skip_statements:
        _time(
            "panel_statements",
            panels.panel_statements,
            dsn=dsn,
            items=KEY_ITEMS,
            start_date=args.since,
            end_date=end,
        )
    _time(
        "panel_universe", panels.panel_universe, dsn=dsn, start_date=start, end_date=end
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
