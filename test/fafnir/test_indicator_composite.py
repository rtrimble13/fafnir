"""The composites cb_style_v1 (ADR 0033 §5; EI-13, #347): the arithmetic.

No database: the engine (fafnir.indicators.composite) is driven with rows written
here. Every series, value and date is SYNTHETIC. The runner and the stored rows
are tested against Postgres in test_indicator_composite_integration.py.
"""

from __future__ import annotations

import datetime as dt
import random
import re
from decimal import Decimal
from pathlib import Path

import pytest

from fafnir.indicators import composite as cm
from fafnir.indicators import composite_run as cr

D = Decimal
day = dt.date.fromisoformat
ROOT = Path(__file__).resolve().parents[2]


def member(code, change="sym_pct", sign=1, frequency="M", basis="level", **kw):
    return cm.Member(
        code,
        frequency,
        sign,
        basis,
        change,
        kw.pop("legs", (f"indicator:{code}",)),
        **kw,
    )


def spec(*members, min_changes=3, share="0.5", base_year=2016):
    return cm.Spec(
        "EI_LEADING",
        "leading",
        "cb_style_v1",
        1,
        base_year,
        D(share),
        members,
        min_changes=min_changes,
    )


class Book:
    """Rows for the engine: one vintage per call, ids in order."""

    def __init__(self):
        self.rows: list[cm.Row] = []

    def add(
        self,
        code,
        obs,
        value,
        available_on,
        *,
        realtime_start=None,
        source="alfred",
        kind="indicator",
    ):
        avail = day(available_on) if isinstance(available_on, str) else available_on
        rs = realtime_start or avail
        rs = day(rs) if isinstance(rs, str) else rs
        self.rows.append(
            cm.Row(
                f"{kind}:{code}",
                day(obs) if isinstance(obs, str) else obs,
                None if value is None else D(str(value)),
                avail,
                rs,
                None if kind == "treasury" else len(self.rows) + 1,
                "treasury" if kind == "treasury" else source,
            )
        )

    def monthly(self, code, start, values, *, lag_days=20):
        """One vintage per month, available ``lag_days`` after the month ends."""
        y, m = start
        for v in values:
            obs = dt.date(y, m, 1)
            end = cm.month_end(cm.month_of(obs))
            self.add(code, obs, v, end + dt.timedelta(days=lag_days))
            m += 1
            if m == 13:
                y, m = y + 1, 1


def values(state):
    return {cm.month_start(m).isoformat(): mv.value_text for m, mv in state.items()}


# ---------------------------------------------------------------------------
# A hand-computed three-member composite (#347, criterion 1)
# ---------------------------------------------------------------------------
def test_a_three_member_composite_computed_by_hand():
    """Three monthly members, January to June 2016, min_changes 3 so that the
    arithmetic fits here; one member (C) inverted.

    Levels           A (sym_pct)   B (diff)   C (sym_pct, sign -1)
      Jan              100           5.0        200
      Feb              102           5.5        190
      Mar              101           5.0        195
      Apr              104           6.0        180
      May              104           6.5        185
      Jun              106           6.0        170

    Changes: sym_pct 200 (x - y) / (x + y); C's negated.
      A: Feb 1.980198  Mar -0.985222  Apr 2.926829  May 0       Jun 1.904762
      B: Feb 0.5       Mar -0.5       Apr 1.0       May 0.5     Jun -0.5
      C: Feb 5.128205  Mar -2.597403  Apr 8.0       May -2.739726  Jun 8.450704

    Each change over the sample standard deviation of the member's changes up to
    and including that month (the expanding window; a member enters at its third):
      Apr  sd A 2.040995  B 0.763763  C 5.480833
           z  A 1.434021  B 1.309307  C 1.459632   mean 1.400987
      May  sd A 1.790068  B 0.629153  C 5.458201
           z  A 0         B 0.794719  C -0.501947  mean 0.097591
      Jun  sd A 1.604409  B 0.670820  C 5.549919
           z  A 1.187205  B -0.745356 C 1.522672   mean 0.654840

    Cumulated from 100 in March (the month before the first computed change),
    L = L_prev (200 + c) / (200 - c):
      Apr 101.410870   May 101.509886   Jun 102.176797
    2016 is not complete, so the index stays on its first month (no rebase).
    Feb and Mar have no member standardised yet: NULL, 0 present.
    """
    s = spec(member("A"), member("B", "diff"), member("C", sign=-1))
    b = Book()
    b.monthly("A", (2016, 1), [100, 102, 101, 104, 104, 106])
    b.monthly("B", (2016, 1), ["5.0", "5.5", "5.0", "6.0", "6.5", "6.0"])
    b.monthly("C", (2016, 1), [200, 190, 195, 180, 185, 170])
    state = cm.as_of(s, b.rows, day("2017-01-01"))
    assert values(state) == {
        "2016-02-01": ".",
        "2016-03-01": ".",
        "2016-04-01": "101.4109",
        "2016-05-01": "101.5099",
        "2016-06-01": "102.1768",
    }
    assert [
        state[cm.month_of(day(f"2016-0{m}-01"))].present for m in (2, 3, 4, 5, 6)
    ] == [
        0,
        0,
        3,
        3,
        3,
    ]
    assert state[cm.month_of(day("2016-03-01"))].null_reason == cm.BELOW_SHARE
    history = cm.history(s, b.rows)
    assert history[-1].base == "first_month"
    assert history[-1].base_month == day("2016-03-01")


def test_the_index_is_rebased_to_the_base_year_once_it_is_complete():
    s = spec(member("A"), member("B", "diff"), base_year=2016)
    rng = random.Random(7)
    b = Book()
    b.monthly("A", (2014, 1), [100 + rng.randint(-5, 5) for _ in range(40)])
    b.monthly("B", (2014, 1), [str(D(rng.randint(30, 60)) / 10) for _ in range(40)])
    full = cm.as_of(s, b.rows, day("2018-01-01"))
    in_2016 = [mv.value for m, mv in full.items() if cm.month_start(m).year == 2016]
    assert len(in_2016) == 12 and all(v is not None for v in in_2016)
    assert abs(sum(in_2016) / 12 - 100) <= D("0.0001")
    # Before December 2016 is known, the base year is not complete: first_month.
    early = cm.history(s, [r for r in b.rows if r.available_on < day("2017-01-15")])
    assert early[-1].base == "first_month"
    late = cm.history(s, b.rows)
    assert late[-1].base == "base_year" and late[-1].base_month == day("2016-01-01")


# ---------------------------------------------------------------------------
# An inverted member (#347, criterion 4)
# ---------------------------------------------------------------------------
def test_an_inverted_member_moves_the_index_the_other_way():
    """With one member, the composite change is its standardised change; inverting
    the member negates it, so the two indexes are reciprocal about 100:
    (200 + c) / (200 - c) times (200 - c) / (200 + c) is 1 each month."""
    b = Book()
    b.monthly("ICSA", (2010, 1), [300, 320, 310, 290, 350, 400, 380, 360])
    up = cm.as_of(spec(member("ICSA"), share="1"), b.rows, day("2011-01-01"))
    down = cm.as_of(spec(member("ICSA", sign=-1), share="1"), b.rows, day("2011-01-01"))
    computed = [m for m, mv in up.items() if mv.value is not None]
    assert len(computed) == 5
    for m in computed:
        assert abs(up[m].value * down[m].value - 10000) < D("0.02")
        assert (up[m].value - 100) * (down[m].value - 100) <= 0


def test_the_sign_negates_the_change_not_the_level():
    # Negating a level leaves its symmetric percent change unchanged, so a member
    # inverted by its level would not be inverted at all.
    b = Book()
    b.monthly("X", (2010, 1), [10, 12, 11, 15, 14])
    plus = cm.as_of(spec(member("X"), share="1"), b.rows, day("2011-01-01"))
    minus = cm.as_of(spec(member("X", sign=-1), share="1"), b.rows, day("2011-01-01"))
    assert values(plus) != values(minus)


# ---------------------------------------------------------------------------
# The half-member rule (#347, criterion 3)
# ---------------------------------------------------------------------------
def test_fewer_than_half_the_members_is_null_with_the_count():
    s = spec(member("A"), member("B"), member("C"), member("E"))  # need 2 of 4
    b = Book()
    b.monthly("A", (2010, 1), [100, 101, 103, 102, 104, 106, 105, 107])
    b.monthly("B", (2010, 5), [50, 52, 51, 53])  # from May: changes Jun..Aug
    state = cm.as_of(s, b.rows, day("2011-01-01"))
    by = {cm.month_start(m).strftime("%b"): mv for m, mv in state.items()}
    # A is standardised from April (its third change); B from August.
    assert by["Apr"].present == 1 and by["Apr"].value is None
    assert by["Apr"].null_reason == cm.BELOW_SHARE
    assert by["Jul"].present == 1 and by["Jul"].value is None
    assert by["Aug"].present == 2 and by["Aug"].value is not None
    assert by["Aug"].total == 4


def test_the_share_is_at_least_half_rounded_up():
    assert cm.Engine(spec(*[member(c) for c in "ABCDEFGHI"])).need == 5
    assert cm.Engine(spec(*[member(c) for c in "ABCD"])).need == 2
    assert cm.Engine(spec(*[member(c) for c in "ABCDEF"])).need == 3


def test_a_null_month_after_the_start_ends_the_chain():
    s = spec(member("A"), member("B"), share="1")
    b = Book()
    b.monthly("A", (2010, 1), [100, 101, 103, 102, 104, 106, 105, 107, 108])
    b.monthly("B", (2010, 1), [50, 52, 51, 53, 54, None, 55, 56, 57])
    state = cm.as_of(s, b.rows, day("2011-01-01"))
    by = {cm.month_start(m).strftime("%b"): mv for m, mv in state.items()}
    assert by["May"].value is not None
    # June's B is withdrawn: June and July (whose change needs June) are NULL,
    # and nothing after is linked across them.
    assert by["Jun"].value is None and by["Jun"].null_reason == cm.BELOW_SHARE
    assert by["Aug"].present == 2
    assert by["Aug"].value is None and by["Aug"].null_reason == cm.AFTER_GAP
    assert by["Sep"].null_reason == cm.AFTER_GAP


# ---------------------------------------------------------------------------
# Leakage (#347, criterion 2)
# ---------------------------------------------------------------------------
def _random_book(seed: int) -> Book:
    rng = random.Random(seed)
    b = Book()
    for code in ("A", "B", "C"):
        level = D(100)
        for i in range(60):
            obs = dt.date(2000 + i // 12, i % 12 + 1, 1)
            end = cm.month_end(cm.month_of(obs))
            level += D(rng.randint(-30, 40)) / 10
            first = end + dt.timedelta(days=rng.randint(3, 40))
            b.add(code, obs, level, first)
            for k in range(rng.randint(0, 3)):  # revisions
                b.add(
                    code,
                    obs,
                    level + D(rng.randint(-9, 9)) / 10,
                    first + dt.timedelta(days=30 * (k + 1) + rng.randint(0, 9)),
                )
    for i in range(260):  # a weekly member, Saturdays
        obs = dt.date(2000, 1, 1) + dt.timedelta(days=7 * i)
        b.add("W", obs, D(rng.randint(200, 400)), obs + dt.timedelta(days=5))
    return b


LEAK_SPEC = spec(
    member("A"),
    member("B", "diff"),
    member("C", sign=-1),
    member("W", frequency="W", sign=-1),
)


@pytest.mark.parametrize("cut", ["2001-07-01", "2002-03-14", "2003-11-30"])
def test_a_vintage_after_the_date_never_changes_the_composite_as_of_it(cut):
    T = day(cut)
    b = _random_book(11)
    before = cm.as_of(LEAK_SPEC, b.rows, T)
    assert any(mv.value is not None for mv in before.values())
    # Change every vintage available on or after T, and add new ones that revise
    # old observations, all available on or after T.
    rng = random.Random(3)
    changed = [
        (
            cm.Row(
                r.leg,
                r.obs_date,
                (r.value or D(0)) * 3 + 1,
                r.available_on,
                r.realtime_start,
                r.vintage_id,
                r.vintage_source,
            )
            if r.available_on >= T
            else r
        )
        for r in b.rows
    ]
    extra = [
        cm.Row(
            r.leg,
            r.obs_date,
            D(rng.randint(1, 999)),
            T + dt.timedelta(days=k),
            T + dt.timedelta(days=k),
            10_000 + k,
            "alfred",
        )
        for k, r in enumerate(b.rows[::7])
    ]
    assert cm.as_of(LEAK_SPEC, changed + extra, T) == before


def test_incremental_history_equals_a_fresh_computation_on_every_date():
    b = _random_book(5)
    s = LEAK_SPEC
    engine_state: dict[int, cm.MonthValue] = {}
    # Replay the history keeping the running state, and compare with fresh
    # computations at a sample of dates.
    running = cm.Engine(s)
    ordered = sorted(b.rows, key=cm._order)
    i = 0
    for n, when in enumerate(cm.events(ordered)):
        while i < len(ordered) and ordered[i].available_on < when:
            running.apply(ordered[i])
            i += 1
        c = running.compute(when)
        engine_state.update(c.months)
        if n % 17 == 0:
            fresh = cm.as_of(s, b.rows, when)
            assert {m: v for m, v in engine_state.items() if m in fresh} == fresh, when


# ---------------------------------------------------------------------------
# Units restated by a later vintage (TOTALSL, billions to millions, 2025-02-07)
# ---------------------------------------------------------------------------
def test_a_history_rescaled_by_a_later_vintage_makes_no_jump_as_of_any_date():
    """TOTALSL's 2025-02-07 vintage restated its whole history x1000. Within one
    as-of read every observation comes from one units era, and a standardised
    change does not depend on units, so the composite as of every date, before the
    restatement and after it, is the one computed from a history in constant
    units."""
    ratio = member(
        "TOTALSL_PI", "diff", legs=("indicator:TOTALSL", "indicator:PI"), op="/"
    )
    other = member("OTHER")
    s = spec(ratio, other)
    rng = random.Random(23)
    rescaled, constant = Book(), Book()
    restated = day("2025-02-07")
    for i in range(48):
        obs = dt.date(2021 + i // 12, i % 12 + 1, 1)
        end = cm.month_end(cm.month_of(obs))
        credit = D(4000 + 15 * i + rng.randint(-20, 20))  # billions
        income = D(20000 + 60 * i + rng.randint(-50, 50))
        x = D(100 + rng.randint(-10, 10))
        avail = end + dt.timedelta(days=37)
        for book in (rescaled, constant):
            book.add("PI", obs, income, avail)
            book.add("OTHER", obs, x, avail)
        if avail < restated:
            rescaled.add("TOTALSL", obs, credit, avail)
            constant.add("TOTALSL", obs, credit * 1000, avail)
            rescaled.add("TOTALSL", obs, credit * 1000, restated)  # the restatement
        else:
            rescaled.add("TOTALSL", obs, credit * 1000, avail)
            constant.add("TOTALSL", obs, credit * 1000, avail)
    for when in cm.events(rescaled.rows):
        a = cm.as_of(s, rescaled.rows, when)
        assert a == cm.as_of(s, constant.rows, when), when
    final = cm.as_of(s, rescaled.rows, day("2026-01-01"))
    levels = [mv.value for mv in final.values() if mv.value is not None]
    jumps = [abs(b - a) for a, b in zip(levels, levels[1:])]
    assert levels and max(jumps) < 5


# ---------------------------------------------------------------------------
# The monthly basis
# ---------------------------------------------------------------------------
def test_a_weekly_member_is_its_monthly_mean_once_the_month_is_over():
    s = spec(member("W", frequency="W"), min_changes=2, share="1")
    b = Book()
    # January 2010's Saturdays: 2, 9, 16, 23, 30; February's: 6, 13, 20, 27.
    for obs, v in [
        ("2010-01-02", 10),
        ("2010-01-09", 20),
        ("2010-01-16", 30),
        ("2010-01-23", 40),
        ("2010-01-30", 50),
        ("2010-02-06", 60),
    ]:
        b.add("W", obs, v, day(obs) + dt.timedelta(days=5))
    engine = cm.Engine(s)
    engine.apply_all(b.rows)
    engine.compute(day("2010-03-01"))
    w = engine.members[0]
    assert w.level[cm.month_of(day("2010-01-01"))] == D(30)
    # February has one week: the month is not over for the member, so absent.
    assert w.level.get(cm.month_of(day("2010-02-01"))) is None


def test_a_month_with_a_withdrawn_week_is_absent_not_averaged_over_the_rest():
    s = spec(member("W", frequency="W"), min_changes=2, share="1")
    b = Book()
    for obs, v in [
        ("2010-01-02", 10),
        ("2010-01-09", None),
        ("2010-01-16", 30),
        ("2010-02-06", 60),
    ]:
        b.add("W", obs, v, day(obs) + dt.timedelta(days=5))
    engine = cm.Engine(s)
    engine.apply_all(b.rows)
    engine.compute(day("2010-03-01"))
    assert engine.members[0].level.get(cm.month_of(day("2010-01-01"))) is None


def test_quarterly_months_stay_absent_and_are_never_filled():
    """UMCSENT was quarterly before 1978: its months between are missing. They are
    not filled, so it has no change until it has two months in a row."""
    s = spec(member("U"), member("A"), min_changes=2, share="0.5")
    b = Book()
    for obs, v in [
        ("1977-02-01", 80),
        ("1977-05-01", 85),
        ("1977-08-01", 83),
        ("1977-11-01", 86),
        ("1978-01-01", 84),
        ("1978-02-01", 85),
        ("1978-03-01", 88),
        ("1978-04-01", 87),
    ]:
        b.add("U", obs, v, cm.month_end(cm.month_of(day(obs))) + dt.timedelta(days=9))
    engine = cm.Engine(s)
    engine.apply_all(b.rows)
    engine.compute(day("1979-01-01"))
    u = engine.members[0]
    assert all(
        u.change.get(cm.month_of(day(m))) is None
        for m in ("1977-03-01", "1977-05-01", "1977-06-01", "1978-01-01")
    )
    assert u.level.get(cm.month_of(day("1977-03-01"))) is None
    assert u.change[cm.month_of(day("1978-02-01"))] is not None


def test_a_year_on_year_member_is_its_yoy_change_then_differenced():
    yoy = member("CPI", "diff", basis="yoy")
    s = spec(yoy, min_changes=2, share="1")
    b = Book()
    b.monthly("CPI", (2010, 1), [100] * 12 + [102, 103, 104, 103])
    engine = cm.Engine(s)
    engine.apply_all(b.rows)
    engine.compute(day("2012-01-01"))
    m = engine.members[0]
    assert m.basis[cm.month_of(day("2011-01-01"))] == D(2)
    assert m.basis[cm.month_of(day("2011-02-01"))] == D(3)
    assert m.change[cm.month_of(day("2011-02-01"))] == D(1)
    assert m.change[cm.month_of(day("2011-04-01"))] == D(-1)
    pct = member("RATE", "diff", basis="yoy", percent_units=True)
    b2 = Book()
    b2.monthly("RATE", (2010, 1), ["5.00"] * 12 + ["5.25"])
    e2 = cm.Engine(spec(pct, min_changes=2, share="1"))
    e2.apply_all(b2.rows)
    e2.compute(day("2012-01-01"))
    assert e2.members[0].basis[cm.month_of(day("2011-01-01"))] == D("0.25")


def test_a_spread_member_reads_its_legs_as_known_and_where_both_observe():
    spread = member(
        "T10YFF",
        "diff",
        frequency="D",
        legs=("treasury:DGS10", "indicator:DFF"),
        op="-",
    )
    s = spec(spread, min_changes=2, share="1")
    b = Book()
    for d, ten, ff in [
        ("2010-01-04", "3.85", "0.12"),
        ("2010-01-05", "3.77", "0.12"),
        ("2010-02-01", "3.63", "0.11"),
    ]:
        b.add("DGS10", d, ten, day(d) + dt.timedelta(days=1), kind="treasury")
        b.add("DFF", d, ff, day(d) + dt.timedelta(days=1))
    b.add("DFF", "2010-01-09", "0.13", "2010-01-10")  # a Saturday: no DGS10
    engine = cm.Engine(s)
    engine.apply_all(b.rows)
    engine.compute(day("2010-03-01"))
    # January's mean over the two days both legs observe: (3.73 + 3.65) / 2.
    assert engine.members[0].level[cm.month_of(day("2010-01-01"))] == D("3.69")


def test_a_ratio_with_a_zero_divisor_is_refused_as_the_mart_refuses_it():
    ratio = member("R", "diff", legs=("indicator:N", "indicator:Z"), op="/")
    b = Book()
    b.add("N", "2010-01-01", 5, "2010-02-20")
    b.add("Z", "2010-01-01", 0, "2010-02-20")
    with pytest.raises(cm.CompositeRefused, match="divisor"):
        cm.as_of(spec(ratio, min_changes=2, share="1"), b.rows, day("2010-03-01"))


def test_the_vintage_that_wins_is_the_one_the_mart_serves():
    s = spec(member("A"), min_changes=2, share="1")
    b = Book()
    b.add("A", "2010-01-01", 10, "2010-02-10")
    b.add("A", "2010-01-01", 11, "2010-02-20")  # a revision
    b.add("A", "2010-01-01", 12, "2010-02-20", realtime_start="2010-02-21")
    engine = cm.Engine(s)
    engine.apply_all(reversed(b.rows))  # order of arrival does not matter
    engine.compute(day("2010-03-01"))
    assert engine.members[0].level[cm.month_of(day("2010-01-01"))] == D(12)


def test_a_lag_rule_winner_is_counted_dated_until_its_realtime_start():
    s = spec(member("A"), min_changes=2, share="1")
    b = Book()
    b.add(
        "A",
        "1990-01-01",
        10,
        "1990-03-01",
        realtime_start="2009-05-01",
        source="lag_rule",
    )
    engine = cm.Engine(s)
    engine.apply_all(b.rows)
    dated = engine.compute(day("2009-05-01")).reads[0]
    assert (dated.dated_by_rule, dated.dated_until) == (1, day("2009-05-01"))
    ordinary = engine.compute(day("2009-05-02")).reads[0]
    assert (ordinary.dated_by_rule, ordinary.dated_until) == (0, None)


def test_cb_style_v1_enters_a_member_at_its_24th_change():
    s = cm.Spec(
        "EI_LAGGING", "lagging", "cb_style_v1", 1, 2016, D("0.5"), (member("A"),)
    )
    assert s.min_changes == cm.MIN_CHANGES == 24
    b = Book()
    b.monthly("A", (2000, 1), [100 + (i % 5) for i in range(30)])
    state = cm.as_of(s, b.rows, day("2003-01-01"))
    computed = [cm.month_start(m) for m, mv in state.items() if mv.present]
    assert computed[0] == dt.date(2002, 1, 1)  # the 24th change: Feb 2000 + 23 months


# ---------------------------------------------------------------------------
# Change-only rows
# ---------------------------------------------------------------------------
def test_only_months_that_changed_become_rows():
    def mv(m, v, p, r=None):
        return cm.MonthValue(m, None if v is None else D(v), p, 3, r)

    jan, feb, mar = (cm.month_of(day(f"2016-0{i}-01")) for i in (1, 2, 3))
    c = cm.Computation(
        day("2016-05-01"),
        {
            jan: mv(jan, None, 0, cm.BELOW_SHARE),  # nothing reaches it, never stored
            feb: mv(feb, "100.0000", 3),  # unchanged
            mar: mv(mar, "101.0000", 3),  # changed
        },
        "first_month",
        day("2016-01-01"),
    )
    state = {
        day("2016-02-01"): ("100.0000", 3, None),
        day("2016-03-01"): ("100.5000", 3, None),
    }
    assert [r.obs_date for r in cr.rows_to_store(c, state)] == [day("2016-03-01")]


# ---------------------------------------------------------------------------
# One method table
# ---------------------------------------------------------------------------
def test_the_method_versions_are_the_same_in_python_and_in_the_mart():
    sql = (ROOT / "sql" / "migrations" / "0062_indicator_composites.up.sql").read_text()
    found = dict(re.findall(r"WHEN '([a-z0-9_]+)' THEN (\d+)", sql))
    assert {k: int(v) for k, v in found.items()} == cm.DERIVATIONS


def test_a_member_from_the_registry():
    row = {
        "code": "T10YFF",
        "source": "derived",
        "frequency": "D",
        "sign": 1,
        "units": "pct_points",
        "composite_basis": "level",
        "composite_change": "diff",
        "derivation": "DGS10 - DFF",
        "inputs": ["treasury:DGS10", "indicator:DFF"],
        "composite_of": None,
    }
    m = cm.member_from_registry(row)
    assert m.legs == ("treasury:DGS10", "indicator:DFF") and m.op == "-"
    with pytest.raises(cm.CompositeRefused, match="quarterly"):
        cm.member_from_registry({**row, "frequency": "Q"})
    with pytest.raises(cm.CompositeRefused, match="spread or a ratio"):
        cm.member_from_registry({**row, "derivation": "DGS10 * DFF"})
    with pytest.raises(cm.CompositeRefused):
        cm.derivation_version("cb_style_v9")


@pytest.mark.parametrize(
    "a, b, quotient",
    [
        # PostgreSQL 16's own answers to SELECT a::numeric / b::numeric.
        ("4000.0", "20000.0", "0.20000000000000000000"),
        ("5123.4", "21011", "0.24384370091856646518"),
        ("2", "3", "0.66666666666666666667"),
        ("20000", "4000", "5.0000000000000000"),
        ("9999", "10000", "0.99990000000000000000"),
        ("10000", "9999", "1.0001000100010001"),
        ("0.0005", "7", "0.000071428571428571428571"),
        ("123456789.123", "0.03", "4115226304.10000000"),
        ("-5", "3", "-1.6666666666666667"),
        ("1.00000000000000005", "1", "1.00000000000000005000"),
        ("4518.66", "18734.123456", "0.24119943538392789804"),
        ("1234", "1234", "1.00000000000000000000"),
        ("1235", "1234", "1.0008103727714749"),
        ("1233", "1234", "0.99918962722852512156"),
    ],
)
def test_a_ratio_is_divided_as_the_mart_divides_it(a, b, quotient):
    got = cm.pg_divide(D(a), D(b))
    assert str(got) == quotient


def _definitions(sql: str) -> dict[str, str]:
    """Each function and view a migration (re)defines: its name -> its text, from
    CREATE to the end of its body, with OR REPLACE dropped."""
    out = {}
    pattern = re.compile(
        r"CREATE (?:OR REPLACE )?(FUNCTION|VIEW) ([a-z_.]+)(.*?)(?:\$\$;|;\n\n)", re.S
    )
    for kind, name, body in pattern.findall(sql):
        out[name] = f"{kind} {name}{body}"
    return out


def test_the_down_migration_restores_each_object_as_its_last_migration_wrote_it():
    migrations = ROOT / "sql" / "migrations"
    down = _definitions((migrations / "0062_indicator_composites.down.sql").read_text())
    up = _definitions((migrations / "0062_indicator_composites.up.sql").read_text())
    before: dict[str, str] = {}
    for path in sorted(migrations.glob("*.up.sql")):
        if path.name < "0062":
            before.update(_definitions(path.read_text()))
    replaced = [name for name in up if name in before]
    assert sorted(replaced) == sorted(
        [
            "core.fn_indicator_purge",
            "mart.fn_indicator_value",
            "mart.fn_indicator_obs_dates",
            "mart.fn_indicator_last_obs",
            "mart.fn_indicator_vintages",
            "mart.fn_indicator_panel_members",
            "mart.v_indicator_latest",
            "mart.v_indicator_series",
        ]
    )
    for name in replaced:
        assert down[name] == before[name], name
