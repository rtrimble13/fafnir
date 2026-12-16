"""SYNTHETIC dismal v0.2.1 contract documents, and a stand-in for `dismal`.

Every value, date, title and release here is invented: no vendor's number is in
a fixture. The shapes are dismal's v1 contracts (`dismal.fred.vintages`,
`dismal.fred.series_release`, `dismal.fred.release_calendar`, `dismal.bls.values`,
`dismal.bea.values`), and each builder's output validates against the schema
fafnir vendors (src/fafnir/indicators/schemas/), which the contract tests check.
"""

from __future__ import annotations

import json
import subprocess
from datetime import date
from typing import Iterable, Optional, Sequence

DISMAL_VERSION = "0.2.1"
ALL_START, ALL_END = "1776-07-04", "9999-12-31"


def _d(value) -> str:
    return value.isoformat() if isinstance(value, date) else str(value)


def vintages(
    series_id: str,
    rows: Iterable[tuple],
    *,
    start: str = ALL_START,
    end: str = ALL_END,
    vintage_dates: Optional[Sequence[str]] = None,
    contract_version: int = 1,
) -> dict:
    """``rows``: (obs_date, realtime_start, realtime_end, value_text)."""
    observations = [
        {
            "date": _d(o),
            "realtime_start": _d(s),
            "realtime_end": _d(e),
            "value": v,
        }
        for o, s, e, v in rows
    ]
    if vintage_dates is None:
        vintage_dates = sorted(
            {o["realtime_start"] for o in observations if o["realtime_start"] >= start}
        )
    return {
        "contract": "dismal.fred.vintages",
        "contract_version": contract_version,
        "dismal_version": DISMAL_VERSION,
        "series_id": series_id,
        "request": {
            "endpoint": "series/observations",
            "output_type": 1,
            "realtime_start": start,
            "realtime_end": end,
            "observation_start": None,
            "observation_end": None,
            "units": "lin",
        },
        "vintage_dates": list(vintage_dates),
        "chunks": [
            {
                "realtime_start": start,
                "realtime_end": end,
                "vintage_dates": len(vintage_dates),
                "requests": 1,
                "rows": len(observations),
                "joined_rows": len(observations),
                "response": {"count": len(observations)},
            }
        ],
        "messages": [],
        "observations": observations,
    }


def series_release(series_id: str, releases: Iterable[tuple]) -> dict:
    """``releases``: (id, name, realtime_start, realtime_end)."""
    return {
        "contract": "dismal.fred.series_release",
        "contract_version": 1,
        "dismal_version": DISMAL_VERSION,
        "series_id": series_id,
        "request": {
            "endpoint": "series/release",
            "realtime_start": ALL_START,
            "realtime_end": ALL_END,
        },
        "releases": [
            {
                "id": rid,
                "name": name,
                "press_release": True,
                "link": "https://example.invalid/release",
                "realtime_start": _d(s),
                "realtime_end": _d(e),
            }
            for rid, name, s, e in releases
        ],
    }


def release_calendar(release_id: int, start: str, end: str, dates: Iterable) -> dict:
    return {
        "contract": "dismal.fred.release_calendar",
        "contract_version": 1,
        "dismal_version": DISMAL_VERSION,
        "release_id": release_id,
        "request": {
            "endpoint": "release/dates",
            "realtime_start": start,
            "realtime_end": end,
            "include_release_dates_with_no_data": True,
            "sort_order": "asc",
        },
        "filtered_by": "dismal",
        "messages": [],
        "release_dates": [
            {"release_id": release_id, "date": _d(d)}
            for d in dates
            if start <= _d(d) <= end
        ],
    }


def bls(
    series_id: str, observations: Iterable[tuple], start="1913-01", end="2026-12"
) -> dict:
    """``observations``: (year, period, value_text)."""
    return {
        "contract": "dismal.bls.values",
        "contract_version": 1,
        "dismal_version": DISMAL_VERSION,
        "request": {
            "endpoint": "timeseries/data",
            "series_ids": [series_id],
            "start_year": int(start[:4]),
            "end_year": int(end[:4]),
            "annual_average": False,
        },
        "filter": {
            "filtered_by": "dismal",
            "start": start,
            "end": end,
            "frequencies": None,
        },
        "response": {"requests": 1},
        "messages": [],
        "series": [
            {
                "series_id": series_id,
                "observations": [
                    {
                        "year": y,
                        "period": p,
                        "period_name": p,
                        "value": v,
                        "latest": False,
                        "footnotes": [],
                    }
                    for y, p, v in observations
                ],
            }
        ],
    }


def bea(dataset: str, table: str, series_key: str, rows: Iterable[tuple]) -> dict:
    """``rows``: (time_period, value_text)."""
    return {
        "contract": "dismal.bea.values",
        "contract_version": 1,
        "dismal_version": DISMAL_VERSION,
        "request": {
            "method": "GetData",
            "dataset": dataset,
            "parameters": {"TableName": table},
            "table_parameter": "TableName",
            "tables": [table],
        },
        "filter": {
            "filtered_by": "dismal",
            "start": None,
            "end": None,
            "frequencies": None,
        },
        "response": {"requests": 1, "statistic": None, "utc_production_time": None},
        "messages": [],
        "notes": [],
        "series": [
            {
                "series_id": series_key,
                "series_title": "Synthetic line",
                "rows": [
                    {"time_period": t, "value": v, "columns": {"DataValue": v}}
                    for t, v in rows
                ],
            }
        ],
    }


def series_info(
    series_id: str,
    *,
    title: str = "Synthetic",
    units: str = "Index",
    frequency: str = "Monthly",
    seasonal_adjustment: str = "Seasonally Adjusted",
) -> dict:
    """``dismal fred data ID --raw --meta --latest``: FRED's series record."""
    return {
        "params": {},
        "messages": [],
        "series": [
            {
                "series_id": series_id,
                "info": {
                    "id": series_id,
                    "title": title,
                    "frequency": frequency,
                    "units": units,
                    "seasonal_adjustment": seasonal_adjustment,
                    "observation_start": "2000-01-01",
                    "observation_end": "2026-01-01",
                },
                "observations": [],
            }
        ],
    }


class FakeDismal:
    """Stands in for ``subprocess.run`` running dismal: answers each command from
    the documents it holds, records every command, and fails a series when told.

    ``vintages[code]`` is a list of (obs, start, end, value) rows: the whole
    ALFRED history; a ``--realtime-start D`` request gets the rows current on or
    after D, a row begun earlier clipped to start on D (dismal ADR 0022 §4).
    """

    def __init__(self):
        self.vintages: dict[str, list[tuple]] = {}
        self.info: dict[str, dict] = {}
        self.releases: dict[str, list[tuple]] = {}
        self.calendars: dict[int, list[str]] = {}
        self.bls: dict[str, list[tuple]] = {}
        self.bea: dict[tuple, list[tuple]] = {}
        self.fail: dict[str, tuple[int, str]] = {}
        self.override: dict[str, dict] = {}
        self.commands: list[list[str]] = []

    def _answer(self, args: list[str]):
        head = args[:2]
        if args == ["--version"]:
            return f"dismal {DISMAL_VERSION}\n"
        if head == ["fred", "data"]:
            code = args[2]
            self._failing(code)
            if "--meta" in args:
                return series_info(code, **self.info.get(code, {}))
            if code in self.override:
                return self.override[code]
            rows = self.vintages[code]
            if "--realtime-start" in args:
                since = args[args.index("--realtime-start") + 1]
                kept = [
                    (o, max(_d(s), since), e, v)
                    for o, s, e, v in rows
                    if _d(e) >= since
                ]
                return vintages(code, kept, start=since)
            return vintages(code, rows)
        if args[:3] == ["fred", "series", "release"]:
            code = args[3]
            self._failing(code)
            return series_release(code, self.releases[code])
        if args[:3] == ["fred", "releases", "calendar"]:
            rid = int(args[3])
            self._failing(str(rid))
            start = args[args.index("--start") + 1]
            end = args[args.index("--end") + 1]
            return release_calendar(rid, start, end, self.calendars.get(rid, []))
        if head == ["bls", "data"]:
            code = args[2]
            self._failing(code)
            start = args[args.index("--start") + 1]
            end = args[args.index("--end") + 1]
            kept = [
                (y, p, v) for y, p, v in self.bls[code] if start[:4] <= y <= end[:4]
            ]
            return bls(code, kept, start, end)
        if head == ["bea", "data"]:
            dataset, table = args[2], args[args.index("--table") + 1]
            self._failing(f"{dataset}/{table}")
            out = None
            for (ds, tb, key), rows in self.bea.items():
                if (ds, tb) == (dataset, table):
                    out = bea(ds, tb, key, rows)
            return out
        raise AssertionError(f"no answer for dismal {' '.join(args)}")

    def _failing(self, subject: str) -> None:
        if subject in self.fail:
            code, said = self.fail[subject]
            raise _Exit(code, said)

    def __call__(self, command, **kwargs):
        args = list(command[1:])
        self.commands.append(args)
        try:
            answer = self._answer(args)
        except _Exit as exc:
            return subprocess.CompletedProcess(command, exc.code, "", exc.said)
        text = answer if isinstance(answer, str) else json.dumps(answer)
        return subprocess.CompletedProcess(command, 0, text, "")


class _Exit(Exception):
    def __init__(self, code: int, said: str):
        self.code, self.said = code, said
