#!/usr/bin/env python3
"""Audit-cycle source fetcher (DE-05 on) for a bars audit worksheet.

Reads a worksheet (JSON lines from `fafnir dq audit worksheet`) and, for every
item, fetches two outside sources over the item's window:

  - Yahoo Finance chart v8 (daily OHLCV, splits, dividends)
  - Nasdaq.com historical quotes (daily OHLCV)

It writes one "pack" per item: the worksheet item exactly as given, plus what each
source returned for the window. It reads nothing from the warehouse and nothing
either engine said. Requests carry a generic client name and no personal data.

    python3 -I scripts/audit/fetch_bars.py WORKSHEET OUT_DIR
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

UA = "Mozilla/5.0 (X11; Linux x86_64) research-client"
PAUSE = 1.2  # seconds between requests: be polite to both hosts
WINDOW = 12  # calendar days either side of the item's date


def get(url: str, headers: dict | None = None) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:500]
    except Exception as e:  # network trouble is recorded, not fatal
        return 0, f"{type(e).__name__}: {e}"


def yahoo(ticker: str, start: dt.date, end: dt.date) -> dict:
    p1 = int(dt.datetime(start.year, start.month, start.day, tzinfo=dt.UTC).timestamp())
    p2 = (
        int(dt.datetime(end.year, end.month, end.day, tzinfo=dt.UTC).timestamp())
        + 86400
    )
    sym = urllib.parse.quote(ticker.replace(".", "-"))
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
        f"?period1={p1}&period2={p2}&interval=1d&events=split%2Cdiv"
    )
    status, body = get(url)
    out = {"source": "yahoo", "url": url.split("?")[0], "status": status}
    try:
        res = json.loads(body)["chart"]["result"][0]
    except Exception:
        out["error"] = body[:300]
        return out
    meta = res.get("meta", {})
    out["exchange"] = meta.get("fullExchangeName") or meta.get("exchangeName")
    out["instrument"] = meta.get("instrumentType")
    out["name"] = meta.get("longName") or meta.get("shortName")
    rows = []
    q = (res.get("indicators", {}).get("quote") or [{}])[0]
    for i, t in enumerate(res.get("timestamp") or []):
        day = dt.datetime.fromtimestamp(t, dt.UTC).date().isoformat()
        rows.append(
            {
                "date": day,
                **{
                    k: (q.get(k) or [None] * (i + 1))[i]
                    for k in ("open", "high", "low", "close", "volume")
                },
            }
        )
    out["bars"] = rows
    ev = res.get("events", {})
    out["splits"] = [
        {
            "date": dt.datetime.fromtimestamp(int(k), dt.UTC).date().isoformat(),
            "ratio": f"{v.get('numerator')}:{v.get('denominator')}",
        }
        for k, v in sorted((ev.get("splits") or {}).items())
    ]
    out["dividends"] = [
        {
            "date": dt.datetime.fromtimestamp(int(k), dt.UTC).date().isoformat(),
            "amount": v.get("amount"),
        }
        for k, v in sorted((ev.get("dividends") or {}).items())
    ]
    return out


def nasdaq(ticker: str, start: dt.date, end: dt.date, etf: bool) -> dict:
    out = {"source": "nasdaq"}
    for cls in (["etf", "stocks"] if etf else ["stocks", "etf"]):
        url = (
            f"https://api.nasdaq.com/api/quote/{urllib.parse.quote(ticker)}/historical"
            f"?assetclass={cls}&fromdate={start}&todate={end}&limit=60"
        )
        status, body = get(url, {"Accept": "application/json"})
        time.sleep(PAUSE)
        try:
            data = json.loads(body).get("data")
        except Exception:
            data = None
        rows = ((data or {}).get("tradesTable") or {}).get("rows") or []
        if rows:
            out.update(url=url.split("?")[0], assetclass=cls, status=status)
            out["bars"] = [
                {
                    "date": dt.datetime.strptime(r["date"], "%m/%d/%Y")
                    .date()
                    .isoformat(),
                    "open": r.get("open"),
                    "high": r.get("high"),
                    "low": r.get("low"),
                    "close": r.get("close"),
                    "volume": r.get("volume"),
                }
                for r in rows
            ]
            return out
        out[f"status_{cls}"] = status
    out["error"] = "no rows for either asset class"
    return out


def main(worksheet: str, out_dir: str) -> None:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    items = [json.loads(line) for line in open(worksheet)]
    cache: dict[tuple, dict] = {}
    for n, it in enumerate(items, 1):
        dest = out / f"item-{it['item']:04d}.json"
        if dest.exists():
            continue
        d = it["data"]
        day = dt.date.fromisoformat(it["date"])
        start, end = day - dt.timedelta(days=WINDOW), day + dt.timedelta(days=WINDOW)
        tickers = list(dict.fromkeys((d.get("tickers") or []) + [d.get("ticker")]))
        sources = []
        for t in [t for t in tickers if t]:
            key = (t, start, end)
            if key not in cache:
                y = yahoo(t, start, end)
                time.sleep(PAUSE)
                nq = nasdaq(t, start, end, bool(d.get("is_etf")))
                cache[key] = {"ticker": t, "yahoo": y, "nasdaq": nq}
            sources.append(cache[key])
        dest.write_text(
            json.dumps({"worksheet_item": it, "sources": sources}, indent=1)
        )
        print(f"{n}/{len(items)} item {it['item']} {tickers}", flush=True)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
