"""The indicator panels' arguments (duk.datasource.macro; fafnir ADR 0032 §4).

A read states its time: as of a date (strict unless dated) or latest, never
neither and never both. These are refused before any connection is made, so no
database is needed: the DSN below points nowhere.
"""

from __future__ import annotations

import datetime as dt
import types

import pytest

from duk.datasource import macro
from duk.datasource.base import DataSourceError

NOWHERE = "host=invalid.invalid dbname=none"


def test_an_as_of_read_is_strict_unless_it_says_dated():
    assert macro._when("2024-03-15", False, None, "r") == (
        dt.date(2024, 3, 15),
        "strict",
    )
    assert macro._when(dt.date(2024, 3, 15), False, "dated", "r") == (
        dt.date(2024, 3, 15),
        "dated",
    )


def test_a_latest_read_has_no_date_and_no_mode():
    assert macro._when(None, True, None, "r") == (None, None)


@pytest.mark.parametrize(
    "as_of, latest, real_time, message",
    [
        (None, False, None, "says which"),
        ("2024-03-15", True, None, "says which"),
        (None, True, "strict", "no real-time mode"),
        ("2024-03-15", False, "loose", "strict or dated"),
        ("2024-03-15", "yes", None, "True or False"),
    ],
)
def test_a_read_without_one_stated_time_is_refused(as_of, latest, real_time, message):
    with pytest.raises(DataSourceError, match=message):
        macro._when(as_of, latest, real_time, "r")


def test_codes_are_a_sorted_distinct_list():
    assert macro._codes(None) == []
    assert macro._codes(["b", "a", "b"]) == ["a", "b"]
    with pytest.raises(DataSourceError, match="not one string"):
        macro._codes("SYNA")
    with pytest.raises(DataSourceError, match="empty"):
        macro._codes([])


@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(as_of="2024-03-15", codes=["A"], grid="weekly"), "grid is one of"),
        (dict(as_of="2024-03-15", codes=["A"], transform="ratio"), "transform is one"),
        (dict(as_of="2024-03-15"), "needs codes, a panel, or both"),
        (dict(codes=["A"]), "says which"),
        (dict(latest=True, codes=["A"], real_time="dated"), "no real-time mode"),
    ],
)
def test_panel_indicators_refuses_before_connecting(kwargs, message):
    with pytest.raises(DataSourceError, match=message):
        macro.panel_indicators(dsn=NOWHERE, **kwargs)


def test_panel_indicator_vintages_needs_codes_and_a_time():
    with pytest.raises(DataSourceError, match="needs codes"):
        macro.panel_indicator_vintages(dsn=NOWHERE, codes=None, latest=True)
    with pytest.raises(DataSourceError, match="says which"):
        macro.panel_indicator_vintages(dsn=NOWHERE, codes=["A"])


def test_a_refusal_from_the_warehouse_is_its_message():
    def exc(state, message="m"):
        return types.SimpleNamespace(
            sqlstate=state, diag=types.SimpleNamespace(message_primary=message)
        )

    refused = macro._refusal(exc("P0002", "unknown indicator code(s): X"))
    assert isinstance(refused, DataSourceError)
    assert str(refused) == "unknown indicator code(s): X"
    assert "migration 0058" in str(macro._refusal(exc("42883")))
    # A warehouse with the reads but not NBER's stated turns (0060).
    missing = exc("42703", 'column "basis" does not exist')
    assert "migration 0060" in str(macro._refusal(missing))
    assert macro._refusal(exc("42703", 'column "other" does not exist')) is None
    # Anything else is not a refusal: it propagates as the error it is.
    assert macro._refusal(exc("23505")) is None
    assert macro._refusal(ValueError("x")) is None


# ---------------------------------------------------------------------------
# The licence gate (ADR 0034 §4) and the API's row cap (EI-6)
# ---------------------------------------------------------------------------
class _LicenceCursor:
    """Answers the gate's one query from ``mart.v_indicator_licence`` rows."""

    def __init__(self, rows):
        self.rows, self.queries = rows, []

    def execute(self, sql, params):
        self.queries.append(params)
        hits = [r for r in self.rows if r["code"] in params["codes"]]
        self._answer = sorted(hits, key=lambda r: r["code"])  # ORDER BY code

    def fetchall(self):
        return self._answer


LICENCES = [
    {"code": "PUB", "licence": "public", "served_as": "public",
     "third_party_inputs": []},
    {"code": "TP", "licence": "third_party", "served_as": "third_party",
     "third_party_inputs": []},
    {"code": "MIX", "licence": "derived", "served_as": "third_party",
     "third_party_inputs": ["TP"]},
]  # fmt: skip


def test_the_gate_withholds_third_party_and_what_derives_from_it():
    cur = _LicenceCursor(LICENCES)
    kept, withheld = macro._gate(cur, ["MIX", "PUB", "TP"], True, "r")
    assert kept == ["PUB"]
    assert withheld == [
        {"code": "MIX", "licence": "derived", "third_party_inputs": ["TP"]},
        {"code": "TP", "licence": "third_party", "third_party_inputs": []},
    ]


def test_a_served_reader_is_never_asked_about_licences():
    cur = _LicenceCursor(LICENCES)
    assert macro._gate(cur, ["TP"], False, "r") == (["TP"], [])
    assert cur.queries == []


def test_a_read_that_would_serve_nothing_is_refused_naming_what_was_withheld():
    with pytest.raises(DataSourceError, match="withheld MIX, TP"):
        macro._gate(_LicenceCursor(LICENCES), ["TP", "MIX"], True, "r")


def test_the_gate_takes_only_a_boolean():
    with pytest.raises(DataSourceError, match="True or False"):
        macro._gate(_LicenceCursor(LICENCES), ["PUB"], "no", "r")


def test_an_answer_over_the_api_cap_is_refused(monkeypatch):
    monkeypatch.setattr(macro, "API_ROWS", 2)
    small = types.SimpleNamespace(table=types.SimpleNamespace(num_rows=2))
    macro._api_rows(small)
    big = types.SimpleNamespace(table=types.SimpleNamespace(num_rows=3))
    with pytest.raises(DataSourceError, match="more than the fafnir API answers"):
        macro._api_rows(big)


def test_the_value_reads_are_served_with_the_cap_and_the_registry_reads_without():
    """The API runs ``_api_rows`` after the two value reads; the registry and
    calendar reads are bounded by what the registry holds."""
    import inspect

    from duk.datasource.db import SERVED_READS

    for name in ("panel_indicators", "panel_indicator_vintages"):
        held = inspect.getclosurevars(SERVED_READS[name]).nonlocals
        assert held["check"] is macro._api_rows
    for name in ("indicator_series", "indicator_calendar"):
        assert SERVED_READS[name] is getattr(macro, name).__wrapped__
