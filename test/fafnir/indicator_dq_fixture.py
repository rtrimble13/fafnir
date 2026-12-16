"""SYNTHETIC rows for the indicator DQ tests (ADR 0035 §4, milestone EI-5).

Every code, value and date here is invented; none is a real series' value. The
shapes are the real ones: a release with a calendar, first releases a few days
after their period ends, revisions, withdrawals, and annual revisions marked on
the calendar.
"""

from __future__ import annotations

import calendar
import datetime as dt
from typing import Optional

D = dt.date.fromisoformat


def period_end(obs: dt.date, frequency: str) -> dt.date:
    """The period's last day, as the loader computes it (fafnir.indicators.vintages)."""
    if frequency in ("D", "W"):
        return obs
    if frequency == "M":
        return obs.replace(day=calendar.monthrange(obs.year, obs.month)[1])
    month = obs.month + 2
    return dt.date(obs.year, month, calendar.monthrange(obs.year, month)[1])


def months(first: str, count: int) -> list[dt.date]:
    """``count`` first-of-month dates from ``first``."""
    day = D(first)
    out = []
    for _ in range(count):
        out.append(day)
        day = (day.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    return out


class Book:
    """Writes registry rows, a calendar and vintages as sync, the calendar load and
    the loader would, through one connection (the ``indicator_db`` fixture)."""

    #: A first load well before every synthetic date, unless a test says otherwise.
    LOADED_AT = "2000-01-03 03:00+00"

    def __init__(self, db):
        self.db = db
        self.run_id = self.load_run()
        self.ids: dict[str, int] = {}
        self.frequency: dict[str, str] = {}
        self.landing: dict[str, int] = {}
        self.releases: dict[str, int] = {}

    def load_run(
        self,
        *,
        endpoint: str = "indicators",
        status: str = "success",
        params: Optional[dict] = None,
        started_at: str = "2000-01-03 03:00+00",
    ) -> int:
        import json

        return self.db.fetchval(
            "INSERT INTO ops.ingestion_run (source, endpoint, status, params, "
            "started_at) VALUES ('dismal', %s, %s, %s::jsonb, %s) "
            "RETURNING ingestion_run_id",
            (endpoint, status, json.dumps(params or {}), started_at),
        )

    def release(self, source_release_id: str) -> int:
        if source_release_id not in self.releases:
            self.releases[source_release_id] = self.db.fetchval(
                "INSERT INTO core.indicator_release (source, source_release_id, name) "
                "VALUES ('fred', %s, 'Synthetic release') RETURNING release_id",
                (source_release_id,),
            )
        return self.releases[source_release_id]

    def release_dates(
        self, source_release_id: str, dates, kind: Optional[str] = None
    ) -> list[int]:
        rid = self.release(source_release_id)
        return [
            self.db.fetchval(
                "INSERT INTO core.indicator_release_date (release_id, release_date, "
                "kind, kind_source) VALUES (%s, %s, %s, %s) RETURNING release_date_id",
                (rid, day, kind, "synthetic kinds" if kind else None),
            )
            for day in dates
        ]

    def series(
        self,
        code: str,
        *,
        frequency: str = "M",
        bounds: Optional[tuple[str, str]] = ("-1000000", "1000000"),
        lag: Optional[int] = 35,
        release: Optional[str] = None,
        derived: bool = False,
        retired_from: Optional[str] = None,
        units: str = "Index",
    ) -> int:
        rid = self.release(release) if release else None
        low, high = bounds if bounds else (None, None)
        sid = self.db.fetchval(
            "INSERT INTO core.indicator_series (code, source, source_code, title, "
            "units, frequency, geography, tier, licence, lag_rule_days, bound_low, "
            "bound_high, derivation, derivation_version, release_id) VALUES "
            "(%s, %s, %s, 'Synthetic', %s, %s, 'US', 'core', %s, %s, %s, %s, %s, %s, "
            "%s) RETURNING indicator_id",
            (
                code,
                "derived" if derived else "fred",
                None if derived else code,
                units,
                frequency,
                "derived" if derived else "public",
                None if derived else lag,
                low,
                high,
                "A - B" if derived else None,
                1 if derived else None,
                rid,
            ),
        )
        event = self.db.fetchval(
            "INSERT INTO core.indicator_event (actor, command, action, code, "
            "indicator_id, change, reason, pull_request, inventory_commit) VALUES "
            "('tester', 'sync', 'add', %s, %s, '{}', 'test', 1, %s) "
            "RETURNING event_id",
            (code, sid, "a" * 40),
        )
        self.db.execute(
            "INSERT INTO core.indicator_lifecycle (indicator_id, state, "
            "effective_from, event_id) VALUES (%s, 'active', '-infinity', %s)",
            (sid, event),
        )
        if retired_from:
            self.db.execute(
                "INSERT INTO core.indicator_lifecycle (indicator_id, state, "
                "effective_from, event_id) VALUES (%s, 'retired', %s, %s)",
                (sid, retired_from, event),
            )
        self.ids[code] = sid
        self.frequency[code] = frequency
        return sid

    def _landing(self, code: str) -> int:
        if code not in self.landing:
            self.landing[code] = self.db.fetchval(
                "INSERT INTO landing.economic_payload (source, contract, "
                "contract_version, dismal_version, indicator_id, subject, payload, "
                "payload_sha256, bytes, ingestion_run_id) VALUES ('fred', "
                "'dismal.fred.vintages', 1, '0.2.0', %s, %s, '{}', %s, 2, %s) "
                "RETURNING landing_id",
                (self.ids[code], code, f"{len(self.landing) + 1:064x}", self.run_id),
            )
        return self.landing[code]

    def vintage(
        self,
        code: str,
        obs,
        realtime_start,
        value: str,
        *,
        source: str = "alfred",
        available_on=None,
        loaded_at: str = LOADED_AT,
        run_id: Optional[int] = None,
        release_date_id: Optional[int] = None,
        period_end_on=None,
    ) -> int:
        """One vintage. ``value`` is text as the source sent it ('.' withdraws)."""
        obs = D(obs) if isinstance(obs, str) else obs
        start = D(realtime_start) if isinstance(realtime_start, str) else realtime_start
        return self.db.fetchval(
            "INSERT INTO core.indicator_vintage (indicator_id, obs_date, period_end, "
            "realtime_start, value_text, value, vintage_source, available_on, "
            "release_date_id, landing_id, ingestion_run_id, loaded_at) VALUES "
            "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING vintage_id",
            (
                self.ids[code],
                obs,
                period_end_on or period_end(obs, self.frequency[code]),
                start,
                value,
                None if value == "." else value,
                source,
                available_on or start,
                release_date_id,
                self._landing(code),
                run_id or self.run_id,
                loaded_at,
            ),
        )
