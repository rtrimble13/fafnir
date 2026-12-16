"""How a source's rows become vintages, and the proposals measure-lags makes
(ADR 0032 §1–§2; #337, #338). Pure functions; every value is SYNTHETIC.
"""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from test.fafnir import dismal_documents as docs

import pytest

from fafnir.indicators import lags
from fafnir.indicators import vintages as vt
from fafnir.sources.dismal import PeriodValue
from fafnir.sources.fred import ReleaseRow, SeriesInfo, parse_vintages

END = "9999-12-31"
SPEC = vt.SeriesSpec(
    "TESTA", "fred", "M", lag_rule_days=42, release_time_et=time(8, 30)
)

#: ALFRED's first vintage (2010-01-15) republishes 2009-01..2009-03; 2009-04 is
#: first released after it; 2009-03 is revised; 2009-02 is withdrawn.
HISTORY = [
    ("2009-01-01", "2010-01-15", END, "10.0"),
    ("2009-02-01", "2010-01-15", "2010-04-08", "11.0"),
    ("2009-02-01", "2010-04-09", END, "."),
    ("2009-03-01", "2010-01-15", "2010-03-04", "12.0"),
    ("2009-03-01", "2010-03-05", END, "12.5"),
    ("2009-04-01", "2010-03-05", END, "13.0"),
]


def _full(rows=HISTORY):
    return parse_vintages(docs.vintages("TESTA", rows))


def _since(start: str, rows=HISTORY):
    kept = [(o, max(s, start), e, v) for o, s, e, v in rows if e >= start]
    return parse_vintages(docs.vintages("TESTA", kept, start=start))


def _stored(plan: vt.Plan, first_id: int = 1) -> list[vt.StoredVintage]:
    return [
        vt.StoredVintage(n.obs_date, n.realtime_start, n.value_text, first_id + i)
        for i, n in enumerate(plan.new)
    ]


def _d(text: str) -> date:
    return date.fromisoformat(text)


# -- ALFRED ----------------------------------------------------------------
def test_a_first_load_dates_back_history_by_the_lag_rule_and_the_rest_by_alfred():
    plan = vt.plan_alfred(SPEC, _full(), [], release_dates=[_d("2010-03-05")])
    by_key = {(str(n.obs_date), str(n.realtime_start)): n for n in plan.new}
    assert len(plan.new) == 6 and not plan.conflicts
    jan = by_key[("2009-01-01", "2010-01-15")]
    assert jan.vintage_source == "lag_rule"
    assert jan.period_end == _d("2009-01-31")
    assert jan.available_on == _d("2009-03-14")  # 2009-01-31 + 42 days
    assert jan.available_at is None and jan.release_date is None
    revised = by_key[("2009-03-01", "2010-03-05")]
    assert revised.vintage_source == "alfred"
    assert revised.available_on == _d("2010-03-05")
    assert revised.available_at == datetime(2010, 3, 5, 8, 30, tzinfo=vt.EASTERN)
    assert revised.release_date == _d("2010-03-05")
    assert plan.counts() == {
        "alfred": 3,
        "observed": 0,
        "calendar": 0,
        "lag_rule": 3,
        "withdrawn": 1,
    }


def test_a_withdrawal_is_a_row_with_no_value_and_its_text_kept():
    plan = vt.plan_alfred(SPEC, _full(), [])
    withdrawn = [n for n in plan.new if n.value is None]
    assert [(str(n.obs_date), n.value_text) for n in withdrawn] == [("2009-02-01", ".")]
    assert [n.value for n in plan.new if n.value is not None][0] == Decimal("10.0")


def test_never_early_available_on_is_never_after_realtime_start():
    plan = vt.plan_alfred(SPEC, _full(), [])
    assert all(n.available_on <= n.realtime_start for n in plan.new)


def test_a_first_vintage_value_released_inside_the_lag_is_dated_by_alfred():
    """Back history only moves earlier: a period ending within the lag of the
    first vintage keeps ALFRED's date."""
    rows = [("2009-12-01", "2010-01-15", END, "1")]
    plan = vt.plan_alfred(SPEC, _full(rows), [])
    assert [(n.vintage_source, str(n.available_on)) for n in plan.new] == [
        ("alfred", "2010-01-15")
    ]


def test_a_re_pull_adds_nothing():
    first = vt.plan_alfred(SPEC, _full(), [])
    again = vt.plan_alfred(SPEC, _full(), _stored(first))
    assert again.new == [] and again.conflicts == []
    assert again.unchanged == 6 and again.stored_not_in_source == 0


def test_an_incremental_read_adds_only_the_new_periods():
    early = [r for r in HISTORY if r[1] < "2010-03-05"]
    early = [(o, s, END if s == "2010-01-15" and o != "2009-02-01" else e, v)
             for o, s, e, v in early]  # fmt: skip
    first = vt.plan_alfred(SPEC, _full(early), [])
    plan = vt.plan_alfred(SPEC, _since("2010-01-15"), _stored(first))
    assert sorted((str(n.obs_date), str(n.realtime_start)) for n in plan.new) == [
        ("2009-02-01", "2010-04-09"),
        ("2009-03-01", "2010-03-05"),
        ("2009-04-01", "2010-03-05"),
    ]
    assert {n.vintage_source for n in plan.new} == {"alfred"}
    assert not plan.conflicts


def test_a_clipped_row_with_the_stored_text_is_the_same_vintage():
    first = vt.plan_alfred(SPEC, _full(), [])
    plan = vt.plan_alfred(SPEC, _since("2010-05-01"), _stored(first))
    assert plan.new == [] and plan.conflicts == []
    assert plan.unchanged == 4


def test_a_changed_value_under_a_stored_key_is_a_conflict_and_nothing_is_written():
    first = vt.plan_alfred(SPEC, _full(), [])
    rewritten = [r if r[1] != "2010-03-05" or r[0] != "2009-04-01" else
                 (r[0], r[1], r[2], "13.1") for r in HISTORY]  # fmt: skip
    plan = vt.plan_alfred(SPEC, _full(rewritten), _stored(first))
    assert plan.new == []
    [c] = plan.conflicts
    assert (str(c.obs_date), c.stored_text, c.received_text) == (
        "2009-04-01",
        "13.0",
        "13.1",
    )
    assert c.stored_vintage_id is not None


def test_a_clipped_row_with_another_text_is_a_conflict():
    first = vt.plan_alfred(SPEC, _full(), [])
    rewritten = [(o, s, e, "99" if o == "2009-01-01" else v) for o, s, e, v in HISTORY]
    plan = vt.plan_alfred(SPEC, _since("2010-05-01", rewritten), _stored(first))
    [c] = plan.conflicts
    assert str(c.obs_date) == "2009-01-01" and "current on 2010-05-01" in c.why
    assert plan.new == []


def test_a_period_older_than_the_stored_latest_is_a_conflict():
    first = vt.plan_alfred(SPEC, _full(), [])
    inserted = HISTORY + [("2009-03-01", "2010-02-01", "2010-03-04", "12.2")]
    inserted = [r for r in inserted if r != HISTORY[3]] + [
        ("2009-03-01", "2010-01-15", "2010-01-31", "12.0")
    ]
    plan = vt.plan_alfred(SPEC, _full(inserted), _stored(first))
    assert [str(c.realtime_start) for c in plan.conflicts] == ["2010-02-01"]


def test_an_incremental_window_cannot_start_a_series():
    with pytest.raises(ValueError, match="first load reads every vintage"):
        vt.plan_alfred(SPEC, _since("2010-05-01"), [])


# -- BLS and BEA -----------------------------------------------------------
BLS = vt.SeriesSpec("TESTL", "bls", "M", lag_rule_days=21, release_time_et=time(8, 30))


def _pv(month: str, text: str, freq: str = "M") -> PeriodValue:
    return PeriodValue(_d(month + "-01"), freq, month, text)


def test_an_agencys_first_load_dates_history_by_the_lag_rule_and_today_by_the_calendar():
    rows = [_pv("2026-01", "300.0"), _pv("2026-10", "310.0"), _pv("2026-11", "-")]
    plan = vt.plan_observed(
        BLS, rows, [], seen_on=_d("2026-12-10"), release_dates=[_d("2026-12-10")]
    )
    got = {str(n.obs_date): n for n in plan.new}
    assert got["2026-01-01"].vintage_source == "lag_rule"
    assert got["2026-01-01"].realtime_start == _d("2026-12-10")
    assert got["2026-01-01"].available_on == _d("2026-02-21")
    assert got["2026-10-01"].vintage_source == "lag_rule"  # 10-31 + 21 < 12-10
    assert got["2026-11-01"].vintage_source == "calendar"
    assert got["2026-11-01"].release_date == _d("2026-12-10")
    assert got["2026-11-01"].value is None and got["2026-11-01"].value_text == "-"
    assert got["2026-11-01"].available_at == datetime(
        2026, 12, 10, 8, 30, tzinfo=vt.EASTERN
    )


def test_an_agency_value_with_no_release_since_the_last_load_is_dated_when_seen():
    stored = [vt.StoredVintage(_d("2026-10-01"), _d("2026-12-10"), "310.0", 1)]
    rows = [_pv("2026-10", "310.2"), _pv("2026-11", "311.0")]
    plan = vt.plan_observed(
        BLS, rows, stored, seen_on=_d("2026-12-14"), release_dates=[_d("2026-12-10")]
    )
    assert [
        (str(n.obs_date), n.vintage_source, str(n.realtime_start)) for n in plan.new
    ] == [
        ("2026-10-01", "observed", "2026-12-14"),
        ("2026-11-01", "observed", "2026-12-14"),
    ]


def test_an_agency_re_pull_adds_nothing_and_a_same_day_change_is_a_conflict():
    stored = [vt.StoredVintage(_d("2026-10-01"), _d("2026-12-14"), "310.2", 7)]
    same = vt.plan_observed(
        BLS, [_pv("2026-10", "310.2")], stored, seen_on=_d("2026-12-14")
    )
    assert same.new == [] and same.unchanged == 1
    changed = vt.plan_observed(
        BLS, [_pv("2026-10", "310.3")], stored, seen_on=_d("2026-12-14")
    )
    assert changed.new == []
    assert [
        (c.stored_text, c.received_text, c.stored_vintage_id) for c in changed.conflicts
    ] == [("310.2", "310.3", 7)]


def test_other_frequencies_are_skipped_and_none_of_the_series_is_drift():
    rows = [_pv("2026-01", "1"), PeriodValue(_d("2026-01-01"), "A", "2026-M13", "1")]
    plan = vt.plan_observed(BLS, rows, [], seen_on=_d("2026-12-14"))
    assert plan.skipped == {"A": 1} and len(plan.new) == 1
    with pytest.raises(vt.FrequencyDrift):
        vt.plan_observed(BLS, rows[1:], [], seen_on=_d("2026-12-14"))


def test_text_that_is_neither_a_number_nor_a_marker_refuses_the_series():
    with pytest.raises(vt.UnreadableValue):
        vt.plan_observed(BLS, [_pv("2026-01", "n/a")], [], seen_on=_d("2026-12-14"))
    assert vt.parse_value("bea", "1,234.5") == Decimal("1234.5")
    assert vt.parse_value("bea", "(NA)") is None
    assert vt.parse_value("fred", ".") is None


def test_a_period_end_is_the_month_or_quarter_end_and_a_misaligned_date_is_refused():
    assert vt.period_end(_d("2024-02-01"), "M") == _d("2024-02-29")
    assert vt.period_end(_d("2024-04-01"), "Q") == _d("2024-06-30")
    assert vt.period_end(_d("2024-04-03"), "W") == _d("2024-04-03")
    with pytest.raises(ValueError):
        vt.period_end(_d("2024-02-15"), "M")
    with pytest.raises(ValueError):
        vt.period_end(_d("2024-02-01"), "Q")


# -- measure-lags ----------------------------------------------------------
def _monthly(first_vintage: str, released: dict[str, str], back: list[str]):
    rows = [(o, first_vintage, END, "100") for o in back]
    value = 100
    for obs, start in released.items():
        value += 5
        rows.append((obs, start, END, str(value)))
    return parse_vintages(docs.vintages("TESTA", rows))


def test_the_lag_rule_is_the_longest_lag_plus_a_week_rounded_up_to_a_week():
    assert lags.lag_rule(33) == 42
    assert lags.lag_rule(35) == 42
    assert lags.lag_rule(36) == 49
    assert lags.lag_rule(0) == 7
    assert lags.lag_rule(-1) == 7


def test_first_releases_leave_out_alfreds_first_vintage():
    vintages = _monthly(
        "2010-01-15",
        {"2009-12-01": "2010-02-05", "2010-01-01": "2010-03-05"},
        back=["2009-10-01", "2009-11-01"],
    )
    alfred_from, found = lags.first_releases(vintages, "M")
    assert alfred_from == _d("2010-01-15")
    assert [(str(f.obs_date), f.lag_days) for f in found] == [
        ("2009-12-01", 36),
        ("2010-01-01", 33),
    ]


def test_history_added_after_alfreds_first_vintage_is_not_a_release():
    # ALFRED starts 2009-11-06 holding 2009-10; releases follow at the newest end;
    # in 2012 FRED extends the history back to 1990 (as PAYEMS to 1939 in 1961)
    rows = [
        ("2009-10-01", "2009-11-06", END, "100"),
        ("2009-11-01", "2009-12-04", END, "101"),
        ("2009-12-01", "2010-01-08", END, "102"),
        ("1990-01-01", "2012-06-01", END, "50"),
        ("1990-02-01", "2012-06-01", END, "51"),
    ]
    vintages = parse_vintages(docs.vintages("TESTA", rows))
    m = lags.measure("TESTA", "M", vintages)
    assert [(str(f.obs_date), f.lag_days) for f in m.longest] == [
        ("2009-12-01", 8),
        ("2009-11-01", 4),
    ]
    assert (m.measured, m.history_added, m.max_lag, m.lag_rule_days) == (2, 2, 8, 21)
    assert "2 added to the history later, left out" in lags.inventory_edit(m)


def test_a_release_catching_up_after_a_delay_counts_every_observation():
    # a shutdown: September and October released together on 2025-12-16
    rows = [
        ("2025-07-01", "2025-08-01", END, "100"),
        ("2025-08-01", "2025-09-05", END, "101"),
        ("2025-09-01", "2025-12-16", END, "102"),
        ("2025-10-01", "2025-12-16", END, "103"),
    ]
    vintages = parse_vintages(docs.vintages("TESTA", rows))
    m = lags.measure("TESTA", "M", vintages)
    assert m.history_added == 0
    assert [(str(f.obs_date), f.lag_days) for f in m.longest] == [
        ("2025-09-01", 77),
        ("2025-10-01", 46),
        ("2025-08-01", 5),
    ]
    assert m.lag_rule_days == 84


def test_measure_proposes_a_lag_rule_bounds_and_what_fred_states():
    vintages = _monthly(
        "2010-01-15",
        {"2009-12-01": "2010-02-05", "2010-01-01": "2010-03-05"},
        back=["2009-10-01"],
    )
    m = lags.measure(
        "TESTA",
        "M",
        vintages,
        info=SeriesInfo(
            title="Synthetic",
            units="Index",
            frequency="Monthly",
            observation_start=None,
            observation_end=None,
            seasonal_adjustment="Seasonally Adjusted",
        ),
        releases=[
            ReleaseRow(50, "Synthetic Release", True, None, _d("2000-01-01"), _d(END))
        ],
    )
    assert m.refusals == []
    assert (m.max_lag, m.lag_rule_days) == (36, 49)
    assert m.value_range == (Decimal(100), Decimal(110))
    assert m.bounds == (Decimal(95), Decimal(115))
    assert (m.units, m.seasonal_adjustment, m.release_id) == (
        "Index",
        "Seasonally Adjusted",
        50,
    )
    edit = lags.inventory_edit(m)
    assert "lag_rule_days = 49" in edit
    assert 'bounds = ["95", "115"]' in edit
    assert "release_id = 50" in edit
    assert 'units = "Index"' in edit
    assert "E+" not in edit


def test_measure_refuses_a_window_that_is_not_every_vintage():
    clipped = parse_vintages(
        docs.vintages(
            "TESTA", [("2010-01-01", "2010-03-05", END, "1")], start="2010-03-01"
        )
    )
    m = lags.measure("TESTA", "M", clipped)
    assert m.lag_rule_days is None and m.bounds is None
    assert "every vintage" in m.refusals[0]


def test_measure_invents_nothing_when_the_history_gives_nothing():
    only_first = _monthly("2010-01-15", {}, back=["2009-10-01", "2009-11-01"])
    m = lags.measure("TESTA", "M", only_first)
    assert m.lag_rule_days is None and m.bounds is None
    assert len(m.refusals) == 2
    edit = lags.inventory_edit(m)
    assert "lag_rule_days" not in edit.replace("# NOT PROPOSED", "")
    assert edit.count("# NOT PROPOSED") == 2


def test_a_freds_frequency_unlike_the_inventorys_is_refused():
    vintages = _monthly("2010-01-15", {"2009-12-01": "2010-02-05"}, back=["2009-11-01"])
    m = lags.measure(
        "TESTA",
        "M",
        vintages,
        info=SeriesInfo("", "Index", "Quarterly", None, None),
    )
    assert any("Quarterly" in r for r in m.refusals)


def test_an_outlying_longest_lag_is_marked_for_review_and_still_proposed():
    released = {f"2010-{m:02d}-01": f"2010-{m + 1:02d}-05" for m in range(1, 11)}
    released["2010-11-01"] = "2011-06-01"  # a long delay
    vintages = _monthly("2010-01-15", released, back=["2009-12-01"])
    m = lags.measure("TESTA", "M", vintages)
    assert m.max_lag == (date(2011, 6, 1) - date(2010, 11, 30)).days
    assert m.lag_rule_days == lags.lag_rule(m.max_lag)
    assert m.review and "REVIEW" in lags.inventory_edit(m)


@pytest.mark.parametrize(
    "values, bounds",
    [
        (["120", "160"], ("100", "180")),
        (["-2.5", "3.1"], ("-6", "6")),
        (["130000", "159000"], ("110000", "180000")),
        (["0", "4"], ("0", "6")),
    ],
)
def test_bounds_widen_the_range_by_half_and_round_outward(values, bounds):
    got = lags.propose_bounds([Decimal(v) for v in values])
    assert tuple(str(b) for b in got) == bounds


def test_a_constant_series_gets_no_bounds():
    assert lags.propose_bounds([Decimal("5"), Decimal("5.0")]) is None
    assert lags.propose_bounds([]) is None
