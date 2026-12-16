"""The indicator reads (migrations 0058 and 0060; ADR 0032 §3-§5, ADR 0033 §1-§4,
§6-§7; #339, #383). The test strategy's Reads section, except the leakage test
(test_indicator_leakage.py).

What could silently go wrong, and so what is tested:

* a value used before it was known: as-of reads by hand at dates between, on and
  after three vintages; the session grid on a value's available_on day;
* a transform mixing vintages: a year-on-year change against a base month revised
  after the as-of date;
* a spread dated by one leg only: its availability is the later leg's;
* a revised value shown as a first release: a lag_rule row as of a date before,
  on and after its realtime_start, strict and dated;
* a recession label known before NBER said so, or used as a feature; a turn
  before 1980 known only from its stated date (1980-06-03), read before, on and
  after it, and told apart from an announced turn (``label_basis = 'stated'``);
* a withdrawn value read as zero, or replaced by an older one;
* a read with no stated time (neither as_of nor latest).

Every row is SYNTHETIC (indicator_reads_fixture.py).
"""

from __future__ import annotations

from decimal import Decimal
from test.fafnir.indicator_reads_fixture import Rows

import psycopg
import pytest
from psycopg import errors
from psycopg.rows import dict_row

pytestmark = pytest.mark.integration


def _rows(dsn: str, sql: str, *params) -> list[dict]:
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


def _as_of(dsn, code, as_of, mode="strict"):
    return {
        r["obs_date"].isoformat(): r
        for r in _rows(
            dsn,
            "SELECT * FROM mart.fn_indicator_as_of(%s, %s, %s)",
            as_of,
            [code],
            mode,
        )
    }


def _grid(dsn, code, as_of, grid, transform, start, end, mode="strict", latest=False):
    return _rows(
        dsn,
        "SELECT * FROM mart.fn_indicator_transform(%s, %s, %s, %s, %s, %s, %s, %s)",
        [code],
        None if latest else as_of,
        latest,
        None if latest else mode,
        grid,
        transform,
        start,
        end,
    )


@pytest.fixture()
def rows(indicator_db):
    return Rows(indicator_db)


# ---------------------------------------------------------------------------
# As of a date: by hand
# ---------------------------------------------------------------------------
def test_as_of_values_by_hand_between_on_and_after_three_vintages(rows, indicator_db):
    """January's value has three vintages: 100.0 from 2024-02-02, 101.5 from
    2024-03-08, 99.0 from 2024-04-05. As of T a vintage counts when available_on <
    T, so on each vintage's own date the one before it is still the value."""
    dsn = indicator_db.dsn
    rows.series("SYNA")
    rows.vintage("SYNA", "2024-01-01", "2024-02-02", "100.0")
    rows.vintage("SYNA", "2024-01-01", "2024-03-08", "101.5")
    rows.vintage("SYNA", "2024-01-01", "2024-04-05", "99.0")

    expected = {
        "2024-02-01": None,  # before the first vintage
        "2024-02-02": None,  # on it: not yet usable
        "2024-02-03": ("100.0", "2024-02-02", None),
        "2024-03-08": ("100.0", "2024-02-02", None),  # 101.5 is not known yet
        "2024-03-09": ("101.5", "2024-03-08", None),
        "2024-04-05": ("101.5", "2024-03-08", None),
        "2024-04-06": ("99.0", "2024-04-05", None),
    }
    for as_of, want in expected.items():
        got = _as_of(dsn, "SYNA", as_of)
        if want is None:
            assert got == {}, as_of
            continue
        row = got["2024-01-01"]
        assert (
            row["value_text"],
            row["available_on"].isoformat(),
            row["realtime_end"],
        ) == want, as_of
        assert row["value"] == Decimal(want[0])
        assert row["vintage_source"] == "alfred"
        assert not row["dated_by_rule"] and not row["strict_gap"]

    # The revision history as of 2024-04-06: each period ends where the next known
    # one begins; as of 2024-03-09 the second is still current.
    history = _rows(
        dsn,
        "SELECT value_text, realtime_start::text, realtime_end::text FROM "
        "mart.fn_indicator_vintages(%s, %s, false, NULL, NULL)",
        ["SYNA"],
        "2024-04-06",
    )
    assert [tuple(r.values()) for r in history] == [
        ("100.0", "2024-02-02", "2024-03-08"),
        ("101.5", "2024-03-08", "2024-04-05"),
        ("99.0", "2024-04-05", None),
    ]
    history = _rows(
        dsn,
        "SELECT value_text, realtime_end::text FROM "
        "mart.fn_indicator_vintages(%s, %s, false, NULL, NULL)",
        ["SYNA"],
        "2024-03-09",
    )
    assert [tuple(r.values()) for r in history] == [
        ("100.0", "2024-03-08"),
        ("101.5", None),
    ]
    latest = _rows(
        dsn,
        "SELECT value_text, read_basis FROM mart.v_indicator_latest WHERE code = %s",
        "SYNA",
    )
    assert latest == [{"value_text": "99.0", "read_basis": "latest (revised)"}]


def test_a_withdrawn_value_is_a_gap_and_never_an_older_one(rows, indicator_db):
    dsn = indicator_db.dsn
    rows.series("SYNA")
    rows.vintage("SYNA", "2024-01-01", "2024-02-02", "100.0")
    rows.vintage("SYNA", "2024-02-01", "2024-03-01", "102.0")
    rows.vintage("SYNA", "2024-02-01", "2024-03-15", ".")

    feb = _as_of(dsn, "SYNA", "2024-03-20")["2024-02-01"]
    assert feb["value"] is None and feb["value_text"] == "."
    sessions = _grid(
        dsn, "SYNA", "2024-03-20", "session", "level", "2024-03-14", "2024-03-19"
    )
    by_day = {r["grid_date"].isoformat(): r for r in sessions}
    assert by_day["2024-03-15"]["value"] == Decimal("102.0")
    # From the session after the withdrawal: February's gap, not January carried.
    for day in ("2024-03-18", "2024-03-19"):
        assert by_day[day]["obs_date"].isoformat() == "2024-02-01"
        assert by_day[day]["value"] is None


# ---------------------------------------------------------------------------
# The session rule and the grids
# ---------------------------------------------------------------------------
def test_the_session_grid_uses_a_value_from_the_session_after_it(rows, indicator_db):
    """available_on 2024-03-08 (a Friday): not on the 8th, from Monday the 11th,
    with age_days the session less available_on."""
    dsn = indicator_db.dsn
    rows.series("SYNA")
    rows.vintage("SYNA", "2024-01-01", "2024-02-02", "100.0")
    rows.vintage("SYNA", "2024-02-01", "2024-03-08", "104.0")

    got = _grid(
        dsn, "SYNA", "2024-03-12", "session", "level", "2024-03-07", "2024-03-12"
    )
    assert [
        (
            r["grid_date"].isoformat(),
            r["obs_date"].isoformat(),
            r["value"],
            r["age_days"],
        )
        for r in got
    ] == [
        ("2024-03-07", "2024-01-01", Decimal("100.0"), 34),
        ("2024-03-08", "2024-01-01", Decimal("100.0"), 35),
        ("2024-03-11", "2024-02-01", Decimal("104.0"), 3),
        ("2024-03-12", "2024-02-01", Decimal("104.0"), 4),
    ]
    # The month-end grid reads as known on the month's last session (2024-03-28,
    # Good Friday closing the 29th) and is dated the calendar month-end.
    month_ends = _grid(
        dsn, "SYNA", "2024-03-31", "month_end", "level", "2024-02-01", "2024-03-31"
    )
    assert [
        (
            r["grid_date"].isoformat(),
            r["session_date"].isoformat(),
            r["obs_date"].isoformat(),
        )
        for r in month_ends
    ] == [
        ("2024-02-29", "2024-02-29", "2024-01-01"),
        ("2024-03-31", "2024-03-28", "2024-02-01"),
    ]
    # Nothing known before the first value: no row, never a value carried back.
    assert (
        _grid(dsn, "SYNA", "2024-02-02", "session", "level", "2024-01-29", "2024-02-02")
        == []
    )


def test_a_session_grid_as_of_a_date_does_not_run_past_it(rows, indicator_db):
    rows.series("SYNA")
    with pytest.raises(errors.InvalidParameterValue, match="not known as of it"):
        _grid(
            indicator_db.dsn,
            "SYNA",
            "2024-03-01",
            "session",
            "level",
            "2024-02-01",
            "2024-03-04",
        )


def test_the_session_grid_reads_each_session_as_known_on_it(rows, indicator_db):
    """A revision is used from the session after it, not before: the grid is the
    real-time diagonal, never today's revised value."""
    dsn = indicator_db.dsn
    rows.series("SYNA")
    rows.vintage("SYNA", "2024-01-01", "2024-02-02", "100.0")
    rows.vintage("SYNA", "2024-01-01", "2024-02-14", "107.0")
    got = _grid(
        dsn, "SYNA", "2024-02-16", "session", "level", "2024-02-13", "2024-02-16"
    )
    assert [(r["grid_date"].isoformat(), r["value"], r["age_days"]) for r in got] == [
        ("2024-02-13", Decimal("100.0"), 11),
        ("2024-02-14", Decimal("100.0"), 12),
        ("2024-02-15", Decimal("107.0"), 1),
        ("2024-02-16", Decimal("107.0"), 2),
    ]
    # Latest places each observation from its first availability and reads its
    # latest vintage.
    latest = _grid(
        dsn, "SYNA", None, "session", "level", "2024-02-02", "2024-02-05", latest=True
    )
    assert [(r["grid_date"].isoformat(), r["value"]) for r in latest] == [
        ("2024-02-05", Decimal("107.0"))
    ]


# ---------------------------------------------------------------------------
# Transforms within one vintage
# ---------------------------------------------------------------------------
def test_year_on_year_uses_the_base_month_as_known_at_the_date(rows, indicator_db):
    """January 2024 is 220 from 2024-02-02. January 2023 was 200, revised to 210 on
    2024-03-20. As of 2024-03-01 the change is 100 x (220 - 200) / 200 = 10; as of
    2024-04-01, 100 x (220 - 210) / 210 = 4.7619..., never the revised base early."""
    dsn = indicator_db.dsn
    rows.series("SYNA")
    rows.vintage("SYNA", "2023-01-01", "2023-02-03", "200")
    rows.vintage("SYNA", "2023-01-01", "2024-03-20", "210")
    rows.vintage("SYNA", "2024-01-01", "2024-02-02", "220")

    def yoy(as_of):
        got = [
            r
            for r in _grid(
                dsn, "SYNA", as_of, "native", "yoy", "2024-01-01", "2024-01-31"
            )
        ]
        assert len(got) == 1
        return got[0]

    early = yoy("2024-03-01")
    assert early["value"] == Decimal(10)
    assert (early["base_obs_date"].isoformat(), early["base_value"]) == (
        "2023-01-01",
        Decimal(200),
    )
    late = yoy("2024-04-01")
    assert late["base_value"] == Decimal(210)
    assert abs(late["value"] - Decimal(1000) / Decimal(210)) < Decimal("1e-12")
    # available_on is when both months were known.
    assert early["available_on"].isoformat() == "2024-02-02"
    assert late["available_on"].isoformat() == "2024-03-20"


def test_the_transforms_by_hand(rows, indicator_db):
    """Two observations, 80 then 100: diff 20, pct 25, log_diff ln(100/80); a
    series in percent takes yoy as a difference."""
    dsn = indicator_db.dsn
    rows.series("SYNA")
    rows.vintage("SYNA", "2024-01-01", "2024-02-02", "80")
    rows.vintage("SYNA", "2024-02-01", "2024-03-01", "100")
    rows.series("SYNP", units="Percent")
    rows.vintage("SYNP", "2023-02-01", "2023-03-01", "3.5")
    rows.vintage("SYNP", "2024-02-01", "2024-03-01", "4.25")

    def one(code, transform):
        got = _grid(
            dsn, code, "2024-03-05", "native", transform, "2024-02-01", "2024-02-29"
        )
        assert len(got) == 1
        return got[0]["value"]

    assert one("SYNA", "level") == Decimal(100)
    assert one("SYNA", "diff") == Decimal(20)
    assert one("SYNA", "pct") == Decimal(25)
    assert abs(one("SYNA", "log_diff") - Decimal("0.22314355131420975577")) < Decimal(
        "1e-15"
    )
    assert one("SYNP", "yoy") == Decimal("0.75")


def test_yoy_refuses_a_series_whose_units_are_unknown(rows, indicator_db):
    rows.series("SYNU", units=None)
    with pytest.raises(errors.InvalidParameterValue, match="units of SYNU"):
        _grid(indicator_db.dsn, "SYNU", "2024-03-05", "native", "yoy", None, None)


# ---------------------------------------------------------------------------
# Derived spreads and ratios
# ---------------------------------------------------------------------------
def test_a_spread_is_known_when_its_later_leg_is(rows, indicator_db):
    """DGS10 for 2024-03-01 is published 2024-03-04 and DGS3MO 2024-03-06; the
    spread is available on the 6th, and as of the 5th it is not there at all. A
    revision of either leg is a new value of the spread from that leg's date."""
    dsn = indicator_db.dsn
    rows.series(
        "SPRD",
        frequency="D",
        units="pct_points",
        derivation="DGS10 - DGS3MO",
        inputs=["treasury:DGS10", "treasury:DGS3MO"],
    )
    rows.treasury("DGS10", "2024-03-01", "2024-03-04", "4.18")
    rows.treasury("DGS3MO", "2024-03-01", "2024-03-06", "5.47")
    rows.treasury("DGS10", "2024-03-01", "2024-03-12", "4.20")

    assert _as_of(dsn, "SPRD", "2024-03-06") == {}
    row = _as_of(dsn, "SPRD", "2024-03-07")["2024-03-01"]
    assert row["value"] == Decimal("-1.29")
    assert row["available_on"].isoformat() == "2024-03-06"
    assert row["realtime_start"].isoformat() == "2024-03-06"
    assert row["vintage_source"] == "derived" and row["derivation_version"] == 1
    assert sorted(row["treasury_inputs"]) == [
        "DGS10 2024-03-01 2024-03-04",
        "DGS3MO 2024-03-01 2024-03-06",
    ]
    # The ten-year's revision on the 12th ends that value and starts the next.
    assert _as_of(dsn, "SPRD", "2024-03-13")["2024-03-01"]["realtime_end"] is None
    revised = _as_of(dsn, "SPRD", "2024-03-13")["2024-03-01"]
    assert revised["value"] == Decimal("-1.27")
    assert revised["available_on"].isoformat() == "2024-03-12"
    assert _as_of(dsn, "SPRD", "2024-03-07")["2024-03-01"]["realtime_end"] is None


def test_a_spread_on_an_indicator_leg_and_a_ratio_of_two(rows, indicator_db):
    dsn = indicator_db.dsn
    rows.series("SYNFF", frequency="D", units="Percent", panel="none")
    rows.series(
        "FFS",
        frequency="D",
        units="pct_points",
        derivation="DGS10 - SYNFF",
        inputs=["treasury:DGS10", "indicator:SYNFF"],
    )
    rows.treasury("DGS10", "2024-03-01", "2024-03-04", "4.18")
    rows.vintage("SYNFF", "2024-03-01", "2024-03-05", "5.33")
    row = _as_of(dsn, "FFS", "2024-03-06")["2024-03-01"]
    assert (row["value"], row["available_on"].isoformat()) == (
        Decimal("-1.15"),
        "2024-03-05",
    )
    assert len(row["landing_ids"]) == 1 and len(row["ingestion_run_ids"]) == 1

    rows.series("SYNCR", units="Bil. of $", panel="none")
    rows.series("SYNPI", units="Bil. of $", panel="none")
    rows.series(
        "RAT",
        units="ratio",
        panel="lagging",
        derivation="SYNCR / SYNPI",
        inputs=["indicator:SYNCR", "indicator:SYNPI"],
    )
    rows.vintage("SYNCR", "2024-01-01", "2024-03-07", "500")
    rows.vintage("SYNPI", "2024-01-01", "2024-02-29", "2000")
    rows.vintage("SYNPI", "2024-01-01", "2024-03-28", "2500")
    ratio = _as_of(dsn, "RAT", "2024-03-08")["2024-01-01"]
    assert (ratio["value"], ratio["available_on"].isoformat()) == (
        Decimal("0.25"),
        "2024-03-07",
    )
    # Both legs as known at the same date: the revised income only from its date.
    assert _as_of(dsn, "RAT", "2024-03-29")["2024-01-01"]["value"] == Decimal("0.2")


# ---------------------------------------------------------------------------
# strict and dated
# ---------------------------------------------------------------------------
def test_a_lag_rule_row_before_on_and_after_its_realtime_start(rows, indicator_db):
    """Back history from the first vintage (2014-09-18), dated by the lag rule to
    2010-03-07. Before the session after 2014-09-18 strict reports the gap and
    dated serves it flagged; from then on both read it as an ordinary vintage."""
    dsn = indicator_db.dsn
    rows.series("SYNL")
    rows.vintage(
        "SYNL",
        "2010-01-01",
        "2014-09-18",
        "55.5",
        source="lag_rule",
        available_on="2010-03-07",
    )
    for as_of in ("2012-01-01", "2014-09-18"):
        strict = _as_of(dsn, "SYNL", as_of, "strict")["2010-01-01"]
        assert strict["strict_gap"] and strict["value"] is None, as_of
        assert strict["value_text"] is None and strict["available_on"] is None
        assert strict["realtime_start"].isoformat() == "2014-09-18"
        dated = _as_of(dsn, "SYNL", as_of, "dated")["2010-01-01"]
        assert dated["dated_by_rule"] and not dated["strict_gap"], as_of
        assert dated["value"] == Decimal("55.5")
    for mode in ("strict", "dated"):
        row = _as_of(dsn, "SYNL", "2014-09-19", mode)["2010-01-01"]
        assert row["value"] == Decimal("55.5"), mode
        assert not row["dated_by_rule"] and not row["strict_gap"], mode
    # Before the lag rule's own date, nothing at all.
    assert _as_of(dsn, "SYNL", "2010-03-07", "dated") == {}


def test_strict_never_hides_a_gap_behind_an_older_observation(rows, indicator_db):
    dsn = indicator_db.dsn
    rows.series("SYNL")
    rows.vintage("SYNL", "2024-01-01", "2024-02-02", "10")
    rows.vintage(
        "SYNL",
        "2024-02-01",
        "2024-06-03",
        "11",
        source="lag_rule",
        available_on="2024-03-07",
    )
    got = _grid(
        dsn, "SYNL", "2024-03-12", "session", "diff", "2024-03-07", "2024-03-12"
    )
    assert [
        (
            r["grid_date"].isoformat(),
            r["obs_date"].isoformat(),
            r["value"],
            r["strict_gap"],
        )
        for r in got
    ] == [
        ("2024-03-07", "2024-01-01", None, False),  # no earlier base: NULL diff
        ("2024-03-08", "2024-02-01", None, True),
        ("2024-03-11", "2024-02-01", None, True),
        ("2024-03-12", "2024-02-01", None, True),
    ]
    dated = _grid(
        dsn,
        "SYNL",
        "2024-03-12",
        "session",
        "diff",
        "2024-03-08",
        "2024-03-08",
        mode="dated",
    )
    assert (dated[0]["value"], dated[0]["dated_by_rule"]) == (Decimal(1), True)


# ---------------------------------------------------------------------------
# Labels
# ---------------------------------------------------------------------------
@pytest.fixture()
def labels(rows):
    """USREC and USRECM with back history from a first vintage of 2016-09-01, and
    vintages after. Synthetic turns: trough 2003-01 (announced 2003-09-10), peak
    2005-04 (announced 2005-11-14), trough 2006-02 (announced 2007-03-01). The
    revised label is 1 over 2005-05..2006-02 (USREC), 2005-04..2006-02 (USRECM)."""
    for code in ("USREC", "USRECM"):
        rows.series(code, panel="label", units="+1 or 0")
        months = [
            f"{y}-{m:02d}-01"
            for y in (2002, 2003, 2004, 2005, 2006)
            for m in range(1, 13)
        ]
        for month in months:
            first_peak = "2005-04-01" if code == "USRECM" else "2005-05-01"
            value = "1" if first_peak <= month <= "2006-02-01" else "0"
            rows.vintage(
                code,
                month,
                "2016-09-01",
                value,
                source="lag_rule",
                available_on=(dt_plus(month, 40)),
            )
        rows.vintage(code, "2016-10-01", "2016-11-04", "0")
    rows.turn("2003-01-01", "trough", "2003-09-10")
    rows.turn("2005-04-01", "peak", "2005-11-14")
    rows.turn("2006-02-01", "trough", "2007-03-01")
    return rows


def dt_plus(month: str, days: int) -> str:
    import datetime as dt

    return (dt.date.fromisoformat(month) + dt.timedelta(days=days)).isoformat()


def test_a_label_shows_only_the_turns_announced_before_the_date(labels, indicator_db):
    dsn = indicator_db.dsn
    # As of 2005-11-14 (the announcement's own day) the peak is not yet known.
    for as_of, month, usrec, usrecm in (
        ("2005-11-14", "2005-06-01", 0, 0),
        ("2005-11-15", "2005-06-01", 1, 1),
        ("2005-11-15", "2005-04-01", 0, 1),  # USREC starts after the peak month
        ("2006-12-01", "2006-02-01", 1, 1),  # the trough not yet announced
        ("2006-12-01", "2006-06-01", 1, 1),  # a recession still running then
        ("2007-03-02", "2006-02-01", 1, 1),  # the trough month is a recession month
        ("2007-03-02", "2006-06-01", 0, 0),
    ):
        for code, want in (("USREC", usrec), ("USRECM", usrecm)):
            row = _as_of(dsn, code, as_of, "strict")[month]
            assert (row["value"], row["label_basis"], row["hindsight"]) == (
                Decimal(want),
                "announcement",
                False,
            ), (code, as_of, month)
            assert row["nber_turns"], (code, as_of, month)
    known = _as_of(dsn, "USREC", "2005-11-15")["2005-06-01"]
    assert known["available_on"].isoformat() == "2005-11-14"


def test_a_label_the_turns_cannot_date_is_hindsight(labels, indicator_db):
    dsn = indicator_db.dsn
    # 2002-06 precedes every turn in the table: nothing here dates it.
    strict = _as_of(dsn, "USREC", "2004-01-01", "strict")["2002-06-01"]
    assert (strict["value"], strict["strict_gap"], strict["hindsight"]) == (
        None,
        True,
        True,
    )
    dated = _as_of(dsn, "USREC", "2004-01-01", "dated")["2002-06-01"]
    assert (dated["value"], dated["dated_by_rule"], dated["hindsight"]) == (
        Decimal(0),
        True,
        True,
    )
    # A vintage that was current is the label's own word, not hindsight.
    own = _as_of(dsn, "USREC", "2016-12-01")["2016-10-01"]
    assert (own["label_basis"], own["hindsight"]) == ("vintage", False)
    # Every label in a latest read is hindsight.
    latest = _rows(
        dsn,
        "SELECT DISTINCT hindsight, label_basis FROM "
        "mart.v_indicator_latest WHERE code = 'USREC'",
    )
    assert latest == [{"hindsight": True, "label_basis": "hindsight"}]


# ---------------------------------------------------------------------------
# Labels decided by a stated turn (migration 0060; ADR 0033 §6, amendment)
# ---------------------------------------------------------------------------
@pytest.fixture()
def labels_1980(rows):
    """USREC and USRECM over 1979-1980, back history from a first vintage of
    2016-09-01, as FRED's are. The turns are shaped like the real file's at its
    boundary (the rows are SYNTHETIC): a stated trough 1975-03 known from the
    stated date 1980-06-03, the announced peak 1980-01 (announced that same day)
    and the announced trough 1980-07 (1981-07-08)."""
    for code in ("USREC", "USRECM"):
        rows.series(code, panel="label", units="+1 or 0")
        first = "1980-01-01" if code == "USRECM" else "1980-02-01"
        for year in (1979, 1980):
            for m in range(1, 13):
                month = f"{year}-{m:02d}-01"
                rows.vintage(
                    code,
                    month,
                    "2016-09-01",
                    "1" if first <= month <= "1980-07-01" else "0",
                    source="lag_rule",
                    available_on=dt_plus(month, 40),
                )
    rows.turn("1975-03-01", "trough", "1980-06-03", "stated")
    rows.turn("1980-01-01", "peak", "1980-06-03")
    rows.turn("1980-07-01", "trough", "1981-07-08")
    return rows


@pytest.mark.parametrize("as_of", ["1980-06-02", "1980-06-03"])
def test_a_stated_turn_is_unknown_on_or_before_its_stated_date(
    labels_1980, indicator_db, as_of
):
    dsn = indicator_db.dsn
    for code in ("USREC", "USRECM"):
        for month in ("1979-06-01", "1980-03-01"):
            strict = _as_of(dsn, code, as_of, "strict")[month]
            assert (
                strict["value"],
                strict["strict_gap"],
                strict["hindsight"],
                strict["label_basis"],
                strict["nber_turns"],
            ) == (None, True, True, "hindsight", []), (code, as_of, month)
            dated = _as_of(dsn, code, as_of, "dated")[month]
            assert (dated["dated_by_rule"], dated["hindsight"]) == (True, True)
            assert dated["label_basis"] == "hindsight"


def test_a_stated_turn_decides_its_months_after_its_stated_date(
    labels_1980, indicator_db
):
    dsn = indicator_db.dsn
    for mode in ("strict", "dated"):
        for code, month, want, basis, turn in (
            # Before the January 1980 peak, the stated trough 1975-03 decides.
            ("USREC", "1979-06-01", 0, "stated", "trough 1975-03-01"),
            ("USRECM", "1979-12-01", 0, "stated", "trough 1975-03-01"),
            # From the peak on, the announced peak decides.
            ("USREC", "1980-01-01", 0, "announcement", "peak 1980-01-01"),
            ("USRECM", "1980-01-01", 1, "announcement", "peak 1980-01-01"),
            ("USREC", "1980-03-01", 1, "announcement", "peak 1980-01-01"),
        ):
            row = _as_of(dsn, code, "1980-06-04", mode)[month]
            assert (
                row["value"],
                row["label_basis"],
                row["hindsight"],
                row["strict_gap"],
                row["dated_by_rule"],
                row["nber_turns"],
            ) == (Decimal(want), basis, False, False, False, [turn]), (
                code,
                month,
                mode,
            )
            # Known from the stated date, never from the row's own lag rule.
            assert row["available_on"].isoformat() == "1980-06-03"
    # A transform read carries the basis through.
    grid = _grid(
        dsn, "USREC", "1980-06-04", "native", "level", "1979-11-01", "1980-02-01"
    )
    assert [(r["obs_date"].isoformat(), r["label_basis"]) for r in grid] == [
        ("1979-11-01", "stated"),
        ("1979-12-01", "stated"),
        ("1980-01-01", "announcement"),
        ("1980-02-01", "announcement"),
    ]


def test_a_latest_read_of_a_stated_month_is_still_hindsight(labels_1980, indicator_db):
    latest = _rows(
        indicator_db.dsn,
        "SELECT DISTINCT hindsight, label_basis FROM mart.v_indicator_latest "
        "WHERE code IN ('USREC', 'USRECM')",
    )
    assert latest == [{"hindsight": True, "label_basis": "hindsight"}]


def test_the_turn_view_exposes_each_basis(labels_1980, indicator_db):
    got = _rows(
        indicator_db.dsn,
        "SELECT turn_month::text, basis FROM mart.v_nber_turn_announcement "
        "ORDER BY turn_month",
    )
    assert [(r["turn_month"], r["basis"]) for r in got] == [
        ("1975-03-01", "stated"),
        ("1980-01-01", "announced"),
        ("1980-07-01", "announced"),
    ]


def test_a_label_is_never_in_a_panel_read_unless_named(labels, indicator_db):
    dsn = indicator_db.dsn
    labels.series("SYNA")
    members = _rows(
        dsn,
        "SELECT code FROM mart.fn_indicator_panel_members("
        "'leading', '2024-01-01', false)",
    )
    assert members == [{"code": "SYNA"}]
    with pytest.raises(errors.InvalidParameterValue, match="never a feature"):
        _rows(
            dsn,
            "SELECT * FROM mart.fn_indicator_panel_members("
            "'label', '2024-01-01', false)",
        )


def test_a_retired_series_leaves_the_panel_from_its_date(rows, indicator_db):
    rows.series("SYNA", retired_from="2024-06-01")
    dsn = indicator_db.dsn

    def members(day):
        return _rows(
            dsn,
            "SELECT code FROM mart.fn_indicator_panel_members(" "'leading', %s, false)",
            day,
        )

    assert members("2024-05-31") == [{"code": "SYNA"}]
    assert members("2024-06-01") == []


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "as_of, latest, mode, match",
    [
        (None, False, "strict", "as of a date or latest"),
        ("2024-01-01", True, "strict", "as of a date or latest"),
        ("2024-01-01", False, None, "strict or dated"),
        (None, True, "strict", "no real-time mode"),
    ],
)
def test_a_read_states_when(rows, indicator_db, as_of, latest, mode, match):
    rows.series("SYNA")
    with pytest.raises(errors.InvalidParameterValue, match=match):
        _rows(
            indicator_db.dsn,
            "SELECT * FROM mart.fn_indicator_transform(%s, %s, %s, %s, 'native', "
            "'level', NULL, NULL)",
            ["SYNA"],
            as_of,
            latest,
            mode,
        )


def test_unknown_codes_are_refused_and_a_composite_is_served(rows, indicator_db):
    dsn = indicator_db.dsn
    with pytest.raises(errors.NoDataFound, match="no indicator series NOPE"):
        _as_of(dsn, "NOPE", "2024-01-01")
    indicator_db.execute(
        "INSERT INTO core.indicator_series (code, source, title, frequency, "
        "geography, tier, licence, derivation, composite_of, base_year, "
        "min_member_share) VALUES ('EI_LEADING', 'derived', 'Synthetic', 'M', 'US', "
        "'core', 'derived', 'cb_style_v1', 'leading', 2016, 0.5)"
    )
    # A composite is served from its stored rows (0062): none yet, so nothing.
    assert _as_of(dsn, "EI_LEADING", "2024-01-01") == {}


def test_the_read_tiers_can_call_the_reads(rows, indicator_db):
    """fafnir_app has no USAGE on core: the reads must work through mart alone."""
    rows.series("SYNA")
    rows.vintage("SYNA", "2024-01-01", "2024-02-02", "100.0")
    with psycopg.connect(indicator_db.dsn) as conn:
        for role in ("fafnir_app", "fafnir_read", "fafnir_ops"):
            conn.execute(f"SET ROLE {role}")
            got = conn.execute(
                "SELECT obs_date::text, value FROM mart.fn_indicator_transform(%s, "
                "%s, false, 'strict', 'session', 'diff', %s, %s)",
                (["SYNA"], "2024-02-06", "2024-02-05", "2024-02-06"),
            ).fetchall()
            assert got == [("2024-01-01", None)] * 2, role  # no base: NULL
            got = conn.execute(
                "SELECT value FROM mart.fn_indicator_as_of(%s, %s, 'strict')",
                ("2024-02-06", ["SYNA"]),
            ).fetchall()
            assert got == [(Decimal("100.0"),)], role
            conn.execute("RESET ROLE")
