#!/usr/bin/env python3
"""Add to each bars pack Yahoo's split and dividend events from the item's date to
today, so a verifier can turn Yahoo's split-adjusted closes back into prices as
traded. Reads only the packs; generic client name, no personal data.

    python3 -I scripts/audit/fetch_events.py PACK_DIR
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

UA = "Mozilla/5.0 (X11; Linux x86_64) research-client"


def events(ticker: str, since: dt.date) -> dict:
    p1 = int(dt.datetime(since.year, since.month, since.day, tzinfo=dt.UTC).timestamp())
    p2 = int(time.time())
    sym = urllib.parse.quote(ticker.replace(".", "-"))
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
        f"?period1={p1}&period2={p2}&interval=1d&events=split%2Cdiv"
    )
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.loads(r.read())["chart"]["result"][0]
    except Exception as e:
        return {"url": url.split("?")[0], "error": f"{type(e).__name__}: {e}"[:200]}
    ev = res.get("events", {})
    day = lambda k: dt.datetime.fromtimestamp(int(k), dt.UTC).date().isoformat()  # noqa
    return {
        "url": url.split("?")[0],
        "since": since.isoformat(),
        "splits": [
            {"date": day(k), "ratio": f"{v.get('numerator')}:{v.get('denominator')}"}
            for k, v in sorted((ev.get("splits") or {}).items())
        ],
        "dividends": [
            {"date": day(k), "amount": v.get("amount")}
            for k, v in sorted((ev.get("dividends") or {}).items())
        ],
    }


def main(pack_dir: str) -> None:
    cache: dict[tuple, dict] = {}
    for path in sorted(Path(pack_dir).glob("item-*.json")):
        pack = json.loads(path.read_text())
        if all("events_since" in s for s in pack["sources"]):
            continue
        day = dt.date.fromisoformat(pack["worksheet_item"]["date"])
        since = day - dt.timedelta(days=31)
        for s in pack["sources"]:
            key = (s["ticker"], since)
            if key not in cache:
                cache[key] = events(s["ticker"], since)
                time.sleep(1.2)
            s["events_since"] = cache[key]
        path.write_text(json.dumps(pack, indent=1))
        print(path.name, flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
