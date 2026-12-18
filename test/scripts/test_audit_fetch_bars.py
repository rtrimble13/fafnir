"""The audit pack fetcher's Nasdaq read (scripts/audit/fetch_bars.py).

Nasdaq's historical API answers a narrow window on an older date with no rows but
serves the ticker's ~10-year history in one request (audit cycle 2026-12-17-bars):
the fetcher falls back to that history and filters it to the item's window.
"""

from __future__ import annotations

import datetime as dt
import gzip
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "audit" / "fetch_bars.py"


@pytest.fixture()
def fb(monkeypatch):
    spec = importlib.util.spec_from_file_location("fetch_bars_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "PAUSE", 0)
    return module


def _body(dates):
    rows = [
        {
            "date": d.strftime("%m/%d/%Y"),
            "open": "1",
            "high": "2",
            "low": "0.5",
            "close": "1.5",
            "volume": "100",
        }
        for d in dates
    ]
    return json.dumps({"data": {"tradesTable": {"rows": rows}}})


def test_an_empty_narrow_window_falls_back_to_the_ten_year_history(fb, monkeypatch):
    today = dt.date(2026, 12, 18)
    history = [dt.date(2019, 9, d) for d in (20, 23, 24, 25, 26, 27)]
    calls = []

    def get(url, headers=None):
        calls.append(url)
        return 200, (_body(history) if "limit=9999" in url else _body([]))

    monkeypatch.setattr(fb, "get", get)
    out = fb.nasdaq("SPY", dt.date(2019, 9, 23), dt.date(2019, 9, 26), True, today)
    assert out["window"] == "10y" and out["assetclass"] == "etf"
    assert [b["date"] for b in out["bars"]] == [
        "2019-09-23",
        "2019-09-24",
        "2019-09-25",
        "2019-09-26",
    ]
    assert "fromdate=2016-12-18&todate=2026-12-18&limit=9999" in calls[1]
    # the history is read once per ticker and asset class for the run
    fb.nasdaq("SPY", dt.date(2019, 9, 20), dt.date(2019, 9, 20), True, today)
    assert sum("limit=9999" in c for c in calls) == 1


def test_the_items_own_window_is_used_when_it_answers(fb, monkeypatch):
    day = dt.date(2026, 12, 9)
    monkeypatch.setattr(fb, "get", lambda url, headers=None: (200, _body([day])))
    out = fb.nasdaq("OSSL", day, day, True, dt.date(2026, 12, 18))
    assert out["window"] == "item" and out["bars"][0]["date"] == "2026-12-09"


def test_a_window_before_nasdaqs_history_says_so(fb, monkeypatch):
    monkeypatch.setattr(fb, "get", lambda url, headers=None: (200, _body([])))
    out = fb.nasdaq(
        "SCON", dt.date(2006, 4, 1), dt.date(2006, 4, 20), False, dt.date(2026, 12, 18)
    )
    assert "before Nasdaq's ~10 years" in out["error"] and "bars" not in out


def test_requests_carry_ordinary_headers_and_a_gzip_reply_is_read(fb, monkeypatch):
    seen = {}

    class Reply:
        status = 200
        headers = {"Content-Encoding": "gzip"}

        def read(self):
            return gzip.compress(b'{"ok": true}')

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout):
        seen.update({k.lower(): v for k, v in req.header_items()})
        return Reply()

    monkeypatch.setattr(fb.urllib.request, "urlopen", urlopen)
    assert fb.get("https://example.org/x") == (200, '{"ok": true}')
    assert seen["user-agent"] == fb.UA
    assert seen["accept-language"] and seen["accept-encoding"] == "gzip"
    assert "origin" not in seen and "referer" not in seen and "cookie" not in seen
