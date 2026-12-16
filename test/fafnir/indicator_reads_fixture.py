"""SYNTHETIC rows for the indicator read tests (migrations 0058 and 0060, EI-4).

Every code, value, date and NBER turn here is invented; none is a real series'
value or a real announcement. The shapes are the real ones: a series revises,
gets withdrawn, and has back history in its first vintage dated by a lag rule; a
derived spread reads Treasury legs through mart; a label's back history predates
its vintages.
"""

from __future__ import annotations

import calendar
import datetime as dt

D = dt.date.fromisoformat


def period_end(obs: str, frequency: str) -> str:
    day = D(obs)
    if frequency == "M":
        return day.replace(day=calendar.monthrange(day.year, day.month)[1]).isoformat()
    if frequency == "Q":
        month = day.month + 2
        return dt.date(
            day.year, month, calendar.monthrange(day.year, month)[1]
        ).isoformat()
    if frequency == "W":
        return (day + dt.timedelta(days=6)).isoformat()
    return obs


class Rows:
    """Writes registry rows, landed documents and vintages as the sync and the
    loader would, through one connection (the ``indicator_db`` fixture)."""

    def __init__(self, db):
        self.db = db
        self.run_id = db.fetchval(
            "INSERT INTO ops.ingestion_run (source, endpoint, status) "
            "VALUES ('fred', 'indicators', 'success') RETURNING ingestion_run_id"
        )
        self.ids: dict[str, int] = {}
        self.frequency: dict[str, str] = {}
        self.landing: dict[str, int] = {}

    def series(
        self,
        code: str,
        *,
        frequency: str = "M",
        units: str | None = "Index",
        panel: str = "leading",
        derivation: str | None = None,
        inputs: list[str] | None = None,
        retired_from: str | None = None,
    ) -> int:
        derived = derivation is not None
        sid = self.db.fetchval(
            "INSERT INTO core.indicator_series (code, source, source_code, title, "
            "units, frequency, geography, tier, licence, lag_rule_days, bound_low, "
            "bound_high, derivation, derivation_version, inputs) VALUES (%s, %s, %s, "
            "'Synthetic', %s, %s, 'US', 'core', %s, %s, -1000000, 1000000, %s, %s, "
            "%s) RETURNING indicator_id",
            (
                code,
                "derived" if derived else "fred",
                None if derived else code,
                units,
                frequency,
                "derived" if derived else "public",
                None if derived else 35,
                derivation,
                1 if derived else None,
                inputs,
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
        self.db.execute(
            "INSERT INTO core.indicator_classification (indicator_id, basis, panel, "
            "source, is_record_of_use, effective_from, event_id) VALUES "
            "(%s, 'canonical', %s, 'synthetic list', true, '-infinity', %s)",
            (sid, panel, event),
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
        obs: str,
        realtime_start: str,
        value: str,
        *,
        source: str = "alfred",
        available_on: str | None = None,
    ) -> int:
        """One vintage. ``value`` is text as the source sent it ('.' withdraws)."""
        return self.db.fetchval(
            "INSERT INTO core.indicator_vintage (indicator_id, obs_date, period_end, "
            "realtime_start, value_text, value, vintage_source, available_on, "
            "landing_id, ingestion_run_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, "
            "%s, %s) RETURNING vintage_id",
            (
                self.ids[code],
                obs,
                period_end(obs, self.frequency[code]),
                realtime_start,
                value,
                None if value == "." else value,
                source,
                available_on or realtime_start,
                self._landing(code),
                self.run_id,
            ),
        )

    def treasury(self, series: str, obs: str, vintage_date: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO core.economic_observation (series_id, obs_date, vintage_date, "
            "vintage_source, value, source, ingestion_run_id, loaded_at) SELECT "
            "series_id, %s, %s, 'observed', %s, 'fred', %s, '2024-01-01 00:00+00' "
            "FROM core.economic_series WHERE series_code = %s",
            (obs, vintage_date, value, self.run_id, series),
        )

    def turn(
        self, month: str, kind: str, announced_on: str, basis: str = "announced"
    ) -> None:
        """One NBER turn. ``basis`` is stated on every insert (migration 0060 gives
        the column no default): ``announced`` or ``stated``."""
        self.db.execute(
            "INSERT INTO core.nber_turn_announcement (turn_month, turn_type, "
            "announced_on, basis, source_ref, source_commit) VALUES "
            "(%s, %s, %s, %s, %s, %s)",
            (
                month,
                kind,
                announced_on,
                basis,
                "https://www.nber.org/synthetic",
                "b" * 40,
            ),
        )


def empty(db) -> None:
    """Every table the read tests write, emptied (TRUNCATE fires no row trigger)."""
    db.execute(
        "TRUNCATE core.indicator_vintage, landing.economic_payload, "
        "core.indicator_release_date, core.indicator_classification, "
        "core.indicator_lifecycle, core.indicator_event, core.indicator_series, "
        "core.indicator_release, core.nber_turn_announcement, core.nber_turn_event, "
        "core.economic_observation, ops.ingestion_run RESTART IDENTITY CASCADE"
    )
