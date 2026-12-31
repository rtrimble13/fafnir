"""The indicator DQ checks (ADR 0035 §4; milestone EI-5, #340).

Each check fires on a SYNTHETIC case built to trip it and stays silent on its near
miss (the indicators test strategy, "DQ"): the value on its bound, the vintage
known on its period's last day, the series one day short of overdue, the release
judged on its own night, the revision on an annual release date, the restatement
that is not one ratio. And no rate check sees an indicator row, nor any indicator
check a Treasury row.
"""

from __future__ import annotations

import datetime as dt
from test.fafnir.indicator_dq_fixture import Book, months

import pytest

from fafnir.dq import checks
from fafnir.dq import recheck as rc
from fafnir.indicators import composite_run as cr

D = dt.date.fromisoformat


def _keys(db, check, **params):
    """What a check's query selects now, as (record_key, severity) pairs."""
    sql = checks.INDICATOR_DETECTORS[check]()
    args = (params["today"],) if check in checks.INDICATOR_DATED else ()
    rows = db.fetchall(f"SELECT record_key, severity, detail FROM ({sql}) q", args)
    return sorted(
        ((r["record_key"], r["severity"]) for r in rows),
        key=lambda kv: str(kv[0]),
    )


def _flags(db, check):
    return db.fetchall(
        "SELECT record_key, severity, detail, security_id, table_name "
        "FROM ops.data_quality_flag WHERE check_name = %s AND resolved_at IS NULL "
        "ORDER BY record_key::text",
        (check,),
    )


# ---------------------------------------------------------------------------
# Without a database
# ---------------------------------------------------------------------------


def test_the_checks_are_the_ones_adr_0035_gives_the_sql_framework():
    assert list(checks.INDICATOR_CHECKS) == [
        "indicator_release_missed",
        "indicator_stale",
        "indicator_out_of_range",
        "indicator_rebased",
        "indicator_vintage_chain",
        "indicator_revision_outlier",
    ]
    assert set(checks.INDICATOR_DETECTORS) == set(checks.INDICATOR_CHECKS)
    # The loader's two are written by the loader and never re-detected here.
    assert set(checks.INDICATOR_LOADER_CHECKS) == {
        "indicator_rejected",
        "indicator_metadata_drift",
    }
    assert not set(checks.INDICATOR_LOADER_CHECKS) & set(checks.INDICATOR_CHECKS)
    # The composites' check is written by `composite rebuild --verify` (EI-13),
    # which alone recomputes a composite: `dq run` and `dq recheck` never judge it.
    assert checks.INDICATOR_COMPOSITE_CHECKS == ("indicator_composite_mismatch",)
    assert cr.CHECK in checks.INDICATOR_COMPOSITE_CHECKS
    for written in checks.INDICATOR_COMPOSITE_CHECKS:
        assert written not in checks.INDICATOR_CHECKS
        assert written not in rc.RECHECKABLE
    # Not built, so not registered: nothing reports a clean result it never
    # computed (the mirror needs an inventory field).
    assert "indicator_mirror_disagreement" not in checks.INDICATOR_CHECKS
    assert "indicator_mirror_disagreement" not in rc.RECHECKABLE
    # Every SQL indicator check is re-evaluable by `dq recheck`.
    assert set(checks.INDICATOR_CHECKS) <= set(rc.RECHECKABLE)


def test_no_rate_check_reads_an_indicator_table_nor_an_indicator_check_a_rate():
    for name, detect in checks.RATE_DETECTORS.items():
        sql = detect()
        assert "indicator" not in sql and "economic_payload" not in sql, name
    for name, detect in checks.INDICATOR_DETECTORS.items():
        sql = detect()
        assert "economic_observation" not in sql, name
        assert "economic_series" not in sql, name


# ---------------------------------------------------------------------------
# indicator_out_of_range
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_out_of_range_fires_past_a_bound_and_not_on_it(indicator_db):
    b = Book(indicator_db)
    b.series("BNDX", bounds=("0", "100"))
    b.series("NOBND", bounds=None)
    b.vintage("BNDX", "2024-01-01", "2024-02-02", "100")  # on the high bound
    b.vintage("BNDX", "2024-02-01", "2024-03-02", "0")  # on the low bound
    b.vintage("BNDX", "2024-03-01", "2024-04-02", "100.01")  # past it
    b.vintage("BNDX", "2024-04-01", "2024-05-02", "-0.5")  # below
    b.vintage("BNDX", "2024-04-01", "2024-06-02", "4.5")  # revised back inside
    b.vintage("BNDX", "2024-05-01", "2024-06-02", ".")  # withdrawn: not judged
    b.vintage("NOBND", "2024-01-01", "2024-02-02", "999999999")
    assert _keys(indicator_db, "indicator_out_of_range") == [
        (
            {
                "series_code": "BNDX",
                "obs_date": "2024-03-01",
                "realtime_start": "2024-04-02",
            },
            "error",
        ),
        (
            {
                "series_code": "BNDX",
                "obs_date": "2024-04-01",
                "realtime_start": "2024-05-02",
            },
            "error",
        ),
    ]
    assert checks.check_indicator_out_of_range(indicator_db) == 2
    flag = _flags(indicator_db, "indicator_out_of_range")[0]
    assert flag["security_id"] is None
    assert flag["table_name"] == "core.indicator_vintage"
    assert flag["detail"]["value"] == "100.01"
    assert flag["detail"]["bound_high"] == "100"
    # Written once per condition.
    assert checks.check_indicator_out_of_range(indicator_db) == 0
    # The registry's bounds widened by a sync: recheck closes both.
    indicator_db.execute(
        "UPDATE core.indicator_series SET bound_low = -1, bound_high = 200 "
        "WHERE code = 'BNDX'"
    )
    found = rc.recheck(indicator_db, checks=["indicator_out_of_range"])[0]
    assert found.open_flags == 2 and found.stale == 2


# ---------------------------------------------------------------------------
# indicator_vintage_chain
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_vintage_chain_fires_before_the_period_ends_and_out_of_order(indicator_db):
    b = Book(indicator_db)
    b.series("CHNX")
    # Known on its period's last day: allowed (the near miss).
    b.vintage("CHNX", "2024-01-01", "2024-01-31", "1")
    # Known the day before: not.
    b.vintage("CHNX", "2024-02-01", "2024-02-28", "2")
    # A lag_rule row and the ALFRED vintage after it, in order (the near miss).
    b.vintage(
        "CHNX",
        "2024-03-01",
        "2024-06-01",
        "3",
        source="lag_rule",
        available_on="2024-05-01",
    )
    b.vintage("CHNX", "2024-03-01", "2024-07-01", "3.1")
    # Two vintages of one observation known on the same day: out of order.
    b.vintage("CHNX", "2024-04-01", "2024-05-03", "4")
    b.vintage("CHNX", "2024-04-01", "2024-06-03", "4.1", available_on="2024-05-03")
    # One day later instead: in order.
    b.vintage("CHNX", "2024-05-01", "2024-06-03", "5")
    b.vintage("CHNX", "2024-05-01", "2024-07-03", "5.1", available_on="2024-06-04")
    got = _keys(indicator_db, "indicator_vintage_chain")
    assert got == [
        (
            {
                "series_code": "CHNX",
                "obs_date": "2024-02-01",
                "realtime_start": "2024-02-28",
                "reason": "available_before_period_end",
            },
            "error",
        ),
        (
            {
                "series_code": "CHNX",
                "obs_date": "2024-04-01",
                "realtime_start": "2024-06-03",
                "reason": "out_of_order",
            },
            "error",
        ),
    ]
    assert checks.check_indicator_vintage_chain(indicator_db) == 2
    detail = _flags(indicator_db, "indicator_vintage_chain")[1]["detail"]
    assert detail["previous_available_on"] == "2024-05-03"


@pytest.mark.integration
def test_a_survey_published_within_its_period_is_not_known_too_early(indicator_db):
    """ADR 0035 (2026-12-09 decision 3; 2026-12-15 surveys): a series the
    inventory declares published_within_period may be known before its period
    ends, from the observation's own date, and no earlier. The rule is declared,
    not a looser check: the same vintage on an undeclared series is still an
    error."""
    b = Book(indicator_db)
    for code in ("SRVX", "HRDX"):
        b.series(code)
        # Michigan's final reading: four days before the month ends.
        b.vintage(code, "2024-01-01", "2024-01-27", "71.2")
        # The month's first day: still within it.
        b.vintage(code, "2024-02-01", "2024-02-01", "72.0")
        # Known before the month began: never.
        b.vintage(code, "2024-03-01", "2024-02-28", "73.0")
    indicator_db.execute(
        "UPDATE core.indicator_series SET published_within_period = true "
        "WHERE code = 'SRVX'"
    )
    got = _keys(indicator_db, "indicator_vintage_chain")
    assert [(k["series_code"], k["obs_date"]) for k, _ in got] == [
        ("HRDX", "2024-01-01"),
        ("HRDX", "2024-02-01"),
        ("HRDX", "2024-03-01"),
        ("SRVX", "2024-03-01"),
    ]
    assert {k["reason"] for k, _ in got} == {"available_before_period_end"}


@pytest.mark.integration
def test_a_composite_is_known_when_a_declared_member_is(indicator_db):
    """ADR 0035, amendment of 2026-12-19 (composites): a derived series is available
    when its inputs are (the inventory refuses the declaration on one). A composite
    with a member declared published_within_period may be known before its month
    ends, from the observation's own date; one whose members are all undeclared is
    judged as before. EI_LEADING's 404 errors of the night of 2026-12-18 were each
    a month known on the day its Michigan or Philadelphia Fed survey came out."""
    b = Book(indicator_db)
    b.series("SRVM")  # a survey member, declared
    b.series("HRDM")  # a hard-data member, not
    indicator_db.execute(
        "UPDATE core.indicator_series SET published_within_period = true "
        "WHERE code = 'SRVM'"
    )
    for code, panel in (("SRVM", "leading"), ("HRDM", "coincident")):
        indicator_db.execute(
            "UPDATE core.indicator_series SET composite = %s, "
            "composite_basis = 'level', composite_change = 'sym_pct', sign = 1 "
            "WHERE code = %s",
            (panel, code),
        )
    for code, panel in (("EI_LEADX", "leading"), ("EI_COINX", "coincident")):
        b.series(code, derived=True)
        indicator_db.execute(
            "UPDATE core.indicator_series SET derivation = 'cb_style_v1', "
            "composite_of = %s, base_year = 2016, min_member_share = 0.5 "
            "WHERE code = %s",
            (panel, code),
        )
        for obs, known in (
            ("2024-01-01", "2024-01-18"),  # the survey's day: inside the month
            ("2024-02-01", "2024-01-31"),  # before the month began: never
        ):
            indicator_db.execute(
                "INSERT INTO core.indicator_vintage (indicator_id, obs_date, "
                "period_end, realtime_start, value_text, value, vintage_source, "
                "available_on, derivation_version, ingestion_run_id, loaded_at) "
                "SELECT indicator_id, %s::date, "
                "(date_trunc('month', %s::date) + interval '1 month - 1 day')::date, "
                "%s::date, '100', 100, 'derived', %s::date, 1, %s, now() "
                "FROM core.indicator_series WHERE code = %s",
                (obs, obs, known, known, b.run_id, code),
            )
    got = _keys(indicator_db, "indicator_vintage_chain")
    assert [(k["series_code"], k["obs_date"]) for k, _ in got] == [
        ("EI_COINX", "2024-01-01"),
        ("EI_COINX", "2024-02-01"),
        ("EI_LEADX", "2024-02-01"),
    ]
    assert {k["reason"] for k, _ in got} == {"available_before_period_end"}


@pytest.mark.integration
def test_published_within_period_defaults_to_false(indicator_db):
    b = Book(indicator_db)
    b.series("DFLX")
    assert (
        indicator_db.fetchval(
            "SELECT published_within_period FROM core.indicator_series "
            "WHERE code = 'DFLX'"
        )
        is False
    )


# ---------------------------------------------------------------------------
# indicator_stale
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_stale_fires_a_day_past_its_cadence_and_lag_rule(indicator_db):
    b = Book(indicator_db)
    b.series("STLM", frequency="M", lag=35)
    b.series("STLQ", frequency="Q", lag=42)
    b.series("STLR", frequency="M", lag=35, retired_from="2024-03-01")
    b.series("STLN", frequency="M", lag=35)  # holds nothing: not judged
    b.vintage("STLM", "2023-12-01", "2024-01-05", "1")
    b.vintage("STLM", "2024-01-01", "2024-02-02", "2")
    # A later observation withdrawn: the latest with a value is January's.
    b.vintage("STLM", "2024-02-01", "2024-03-01", "3")
    b.vintage("STLM", "2024-02-01", "2024-03-15", ".")
    b.vintage("STLQ", "2024-01-01", "2024-04-25", "10")
    b.vintage("STLR", "2024-01-01", "2024-02-02", "2")
    # January ends 01-31; February, the next period, ends 02-29 (a leap year);
    # plus 35 days is 2024-04-04. On it: not stale. The day after: stale.
    assert _keys(indicator_db, "indicator_stale", today=D("2024-04-04")) == []
    got = _keys(indicator_db, "indicator_stale", today=D("2024-04-05"))
    assert got == [({"series_code": "STLM", "last_obs_date": "2024-01-01"}, "warn")]
    # The quarter: Q1 ends 03-31, Q2 06-30, plus 42 is 08-11.
    assert ({"series_code": "STLQ", "last_obs_date": "2024-01-01"}, "warn") not in (
        _keys(indicator_db, "indicator_stale", today=D("2024-08-11"))
    )
    assert ({"series_code": "STLQ", "last_obs_date": "2024-01-01"}, "warn") in (
        _keys(indicator_db, "indicator_stale", today=D("2024-08-12"))
    )
    assert checks.check_indicator_stale(indicator_db, D("2024-04-05")) == 1
    detail = _flags(indicator_db, "indicator_stale")[0]["detail"]
    assert detail["due_on"] == "2024-04-04" and detail["days_overdue"] == 1
    # February arrives again: the flag no longer holds.
    b.vintage("STLM", "2024-02-01", "2024-04-06", "3.2")
    found = rc.recheck(indicator_db, checks=["indicator_stale"], today=D("2024-04-06"))[
        0
    ]
    assert found.stale == 1


# ---------------------------------------------------------------------------
# indicator_release_missed
# ---------------------------------------------------------------------------


def _release_book(db):
    """A monthly series in release 50, first loaded on 2024-07-01, holding January
    to June. Its first releases came 2, 8, 5, 3, 7 and 5 days after each month
    ended: its fastest lag is 2 days, and its lags spread over 6."""
    b = Book(db)
    b.series("RELM", release="50")
    lags = [2, 8, 5, 3, 7, 5]
    for obs, lag in zip(months("2024-01-01", 6), lags):
        end = (obs.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        b.vintage(
            "RELM",
            obs,
            end - dt.timedelta(days=1) + dt.timedelta(days=lag),
            "1",
            loaded_at="2024-07-01 03:00+00",
        )
    return b


AUG_2 = ({"series_code": "RELM", "release_date": "2024-08-02"}, "warn")


@pytest.mark.integration
def test_release_missed_fires_once_an_expected_release_has_had_its_nights(
    indicator_db,
):
    b = _release_book(indicator_db)
    # 06-07 is before the first load: history, not judged. 08-02 is the first date
    # on or after July's end plus the fastest lag (07-31 + 2): expected, and
    # nothing came. 09-06 is not expected again for July: one flag per period.
    b.release_dates("50", [D("2024-06-07"), D("2024-08-02"), D("2024-09-06")])
    # Judged from the night after 08-02 plus the spread of 6: not on 08-08 (the
    # near miss in time), on 08-09.
    assert _keys(indicator_db, "indicator_release_missed", today=D("2024-08-08")) == []
    assert _keys(indicator_db, "indicator_release_missed", today=D("2024-08-09")) == [
        AUG_2
    ]
    assert _keys(indicator_db, "indicator_release_missed", today=D("2024-09-30")) == [
        AUG_2
    ]
    assert checks.check_indicator_release_missed(indicator_db, D("2024-08-09")) == 1
    detail = _flags(indicator_db, "indicator_release_missed")[0]["detail"]
    assert detail["expected_from"] == "2024-08-02"
    assert detail["held_period_end"] == "2024-06-30"
    assert detail["release"] == "50"
    assert (detail["lag_min"], detail["lag_spread"]) == (2, 6)
    # A load nights late: ALFRED dates the vintage by its release, so it counts.
    b.vintage("RELM", "2024-07-01", "2024-08-02", "1", loaded_at="2024-08-12 03:00+00")
    found = rc.recheck(
        indicator_db, checks=["indicator_release_missed"], today=D("2024-08-12")
    )[0]
    assert found.stale == 1


@pytest.mark.integration
def test_a_monthly_series_in_a_daily_release_is_expected_once_a_month(indicator_db):
    """Every day of July and August is a release date. June was due from 07-02 and
    came on 07-05: within its spread, so on time. July was due from 08-02 and did
    not come. None of the other 60 dates is expected for the series."""
    b = _release_book(indicator_db)
    b.release_dates("50", [D("2024-07-01") + dt.timedelta(days=n) for n in range(62)])
    assert _keys(indicator_db, "indicator_release_missed", today=D("2024-09-01")) == [
        AUG_2
    ]


@pytest.mark.integration
def test_release_missed_skips_a_retired_series_and_one_never_loaded(indicator_db):
    b = _release_book(indicator_db)
    b.series("RELR", release="50", retired_from="2024-07-15")
    b.vintage("RELR", "2024-05-01", "2024-06-05", "1", loaded_at="2024-07-01 03:00+00")
    b.series("RELN", release="50")  # registered, never loaded
    b.release_dates("50", [D("2024-08-02")])
    got = _keys(indicator_db, "indicator_release_missed", today=D("2024-09-30"))
    assert [k["series_code"] for k, _ in got] == ["RELM"]


# ---------------------------------------------------------------------------
# indicator_rebased
# ---------------------------------------------------------------------------


def _history(b, code, values, start="2020-01-01", realtime="2022-03-01"):
    for obs, value in zip(months(start, len(values)), values):
        b.vintage(code, obs, realtime, value)


@pytest.mark.integration
def test_rebased_fires_on_one_ratio_across_the_history_and_not_on_a_revision(
    indicator_db,
):
    b = Book(indicator_db)
    base = [f"{100 + 1.7 * i:.3f}" for i in range(24)]
    for code in ("REBX", "REVX", "PRTX", "SMLX"):
        b.series(code)
        _history(b, code, base)
    # A new base year: every value times 1.25 (a constant ratio).
    _history(b, "REBX", [f"{float(v) * 1.25:.3f}" for v in base], realtime="2023-01-06")
    # An ordinary comprehensive revision: every value moved, by ratios that vary.
    _history(
        b,
        "REVX",
        [f"{float(v) * (1 + 0.01 * ((i % 5) - 2)):.3f}" for i, v in enumerate(base)],
        realtime="2023-01-06",
    )
    # One ratio, but on 18 of the 24 observations: not the history.
    _history(
        b,
        "PRTX",
        [f"{float(v) * 1.25:.3f}" for v in base[6:]],
        start="2020-07-01",
        realtime="2023-01-06",
    )
    # One ratio over the history, but too close to 1 to be a rebasing.
    _history(
        b, "SMLX", [f"{float(v) * 1.004:.3f}" for v in base], realtime="2023-01-06"
    )
    got = _keys(indicator_db, "indicator_rebased")
    assert got == [({"series_code": "REBX", "realtime_start": "2023-01-06"}, "warn")]
    assert checks.check_indicator_rebased(indicator_db) == 1
    detail = _flags(indicator_db, "indicator_rebased")[0]["detail"]
    assert detail["restated"] == 24 and detail["held"] == 24
    assert abs(float(detail["ratio"]) - 1.25) < 1e-4


# ---------------------------------------------------------------------------
# indicator_revision_outlier
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_revision_outlier_fires_far_outside_its_history_but_not_on_an_annual_date(
    indicator_db,
):
    """Revisions on the difference scale (the series crosses zero): 15 of -0.1
    and 15 of +0.1, then one of +3.0 (2.9 from the median of +0.1: inside 10
    robust scales of 0.2 x 1.4826), one of +5.0 (outside), and one of +50 on a
    release date the calendar marks annual (excluded)."""
    b = Book(indicator_db)
    b.series("RVOX", release="82")
    obs = months("2018-01-01", 34)
    revisions = [-0.1] * 15 + [0.1] * 15 + [3.0, 5.0, 50.0, 50.0]
    annual = b.release_dates("82", [D("2023-02-01")], kind="annual")[0]
    b.release_dates("82", [D("2023-03-01")], kind="benchmark")
    for i, (day, rev) in enumerate(zip(obs, revisions)):
        first = -1 + 0.05 * i
        b.vintage("RVOX", day, day + dt.timedelta(days=45), f"{first:.2f}")
        when = day + dt.timedelta(days=400)
        kwargs = {}
        if i == 32:
            when, kwargs = D("2023-02-01"), {"release_date_id": annual}
        if i == 33:
            when = D("2023-03-01")  # matched to its date by the calendar alone
        b.vintage("RVOX", day, when, f"{first + rev:.2f}", **kwargs)
    got = _keys(indicator_db, "indicator_revision_outlier")
    assert [k["obs_date"] for k, _ in got] == [obs[31].isoformat()]
    assert checks.check_indicator_revision_outlier(indicator_db) == 1
    detail = _flags(indicator_db, "indicator_revision_outlier")[0]["detail"]
    assert detail["scale"] == "diff"
    assert detail["revisions"] == 32
    assert float(detail["robust_scales"]) > checks.INDICATOR_REVISION_OUTLIER_SCALES


def _ordinary_revisions(b, code, obs, step):
    """A first release of each observation, then one revision of it on a day of
    its own (a vintage that revises one observation): -step for the first 15,
    +step for the next 15. Values cross zero, so the difference scale."""
    for i, day in enumerate(obs):
        first = -1 + 0.05 * i
        b.vintage(code, day, day + dt.timedelta(days=45), f"{first:.4f}")
        if i < 30:
            rev = -step if i < 15 else step
            b.vintage(code, day, day + dt.timedelta(days=400), f"{first + rev:.4f}")


@pytest.mark.integration
def test_a_restatement_is_neither_judged_nor_the_history(indicator_db):
    """FRED marks no release date annual or benchmark, so the restatement is known
    by its breadth: a vintage revising INDICATOR_REVISION_RESTATEMENT (12)
    observations at once is not an ordinary revision. Eleven are: the same
    revisions on eleven observations are judged, and are outliers."""
    assert checks.INDICATOR_REVISION_RESTATEMENT == 12
    b = Book(indicator_db)
    for code, width in (("RSTX", 12), ("RSTY", 11)):
        b.series(code)
        obs = months("2018-01-01", 30 + width)
        _ordinary_revisions(b, code, obs, 0.1)
        for j, day in enumerate(obs[30:]):
            first = -1 + 0.05 * (30 + j)
            b.vintage(code, day, D("2024-06-03"), f"{first + 5 + 0.1 * j:.4f}")
    got = _keys(indicator_db, "indicator_revision_outlier")
    assert {k["series_code"] for k, _ in got} == {"RSTY"}
    assert len(got) == 11
    assert checks.check_indicator_revision_outlier(indicator_db) == 11
    detail = _flags(indicator_db, "indicator_revision_outlier")[0]["detail"]
    # RSTY's history holds its eleven with its thirty ordinary revisions.
    assert detail["revisions"] == 41
    assert detail["vintage_breadth"] == 11


@pytest.mark.integration
def test_a_revision_is_never_judged_finer_than_its_values_state(indicator_db):
    """NFCI's case: five-decimal revisions make a tiny MAD, against which a
    two-decimal revision of one unit (0.01) once scored ~20 robust scales. It must
    also exceed INDICATOR_REVISION_OUTLIER_SCALES units of the coarser value's last
    decimal: 0.01 does not (10 x 0.01), 0.25 does."""
    b = Book(indicator_db)
    b.series("PRCX")
    obs = months("2015-01-01", 32)
    _ordinary_revisions(b, "PRCX", obs[:30], 0.0002)
    # Two observations published to two decimals, each revised once on its own day.
    for day, first, second in ((obs[30], "-0.45", "-0.44"), (obs[31], "0.31", "0.56")):
        b.vintage("PRCX", day, day + dt.timedelta(days=45), first)
        b.vintage("PRCX", day, day + dt.timedelta(days=400), second)
    got = _keys(indicator_db, "indicator_revision_outlier")
    assert [k["obs_date"] for k, _ in got] == [obs[31].isoformat()]
    assert checks.check_indicator_revision_outlier(indicator_db) == 1
    detail = _flags(indicator_db, "indicator_revision_outlier")[0]["detail"]
    assert float(detail["quantum"]) == 0.01
    # By the MAD alone, the 0.01 revision is an outlier too: the floor is what spares it.
    mad = float(detail["mad"])
    assert abs(0.01 - float(detail["median"])) > 10 * 1.4826 * mad


@pytest.mark.integration
def test_a_short_revision_history_is_not_judged(indicator_db):
    b = Book(indicator_db)
    b.series("RVSH")
    for i, day in enumerate(months("2018-01-01", 10)):
        b.vintage("RVSH", day, day + dt.timedelta(days=45), "100")
        b.vintage(
            "RVSH", day, day + dt.timedelta(days=400), "1000" if i == 9 else "101"
        )
    assert _keys(indicator_db, "indicator_revision_outlier") == []


# ---------------------------------------------------------------------------
# Isolation from the rates, and run_all
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_no_rate_check_sees_an_indicator_row(indicator_db):
    """Indicator rows that the rate checks would flag in a Treasury series (a
    daily percent series at 42, a jump of 41 points, a stale tail), and no
    Treasury row at all: no rate flag. The indicator checks flag them."""
    b = Book(indicator_db)
    b.series("DGS10", frequency="D", bounds=("-1", "25"), lag=7)
    b.vintage("DGS10", "2024-01-02", "2024-01-02", "42.0")
    b.vintage("DGS10", "2024-01-03", "2024-01-03", "0.5")
    for check in checks.RATE_CHECKS.values():
        assert check(indicator_db) == 0
    assert (
        indicator_db.fetchval(
            "SELECT count(*) FROM ops.data_quality_flag WHERE check_name LIKE 'rate%'"
        )
        == 0
    )
    assert checks.check_indicator_out_of_range(indicator_db) == 1


@pytest.mark.integration
def test_no_indicator_check_sees_a_treasury_row(indicator_db):
    run = indicator_db.fetchval(
        "INSERT INTO ops.ingestion_run (source, endpoint, status) "
        "VALUES ('fred', 'rates', 'success') RETURNING ingestion_run_id"
    )
    for obs, value in (("2020-01-02", "99.0"), ("2020-01-03", "-50")):
        indicator_db.execute(
            "INSERT INTO core.economic_observation (series_id, obs_date, "
            "vintage_date, vintage_source, value, source, ingestion_run_id) SELECT "
            "series_id, %s, %s, 'observed', %s, 'fred', %s FROM core.economic_series "
            "WHERE series_code = 'DGS10'",
            (obs, obs, value, run),
        )
    try:
        out = checks.run_all(
            indicator_db,
            include_fundamentals=False,
            include_rates=False,
            include_classification=False,
            include_attributes=False,
            include_factors=False,
            today=D("2030-01-01"),
        )
        assert all(out[k] == 0 for k in checks.INDICATOR_CHECKS)
    finally:
        indicator_db.execute("TRUNCATE core.economic_observation")


@pytest.mark.integration
def test_run_all_runs_the_indicator_checks_last_and_only_when_asked(indicator_db):
    b = Book(indicator_db)
    b.series("RUNX", bounds=("0", "10"))
    b.vintage("RUNX", "2024-01-01", "2024-02-02", "11")
    off = checks.run_all(indicator_db, include_indicators=False)
    assert all(off[k] == 0 for k in checks.INDICATOR_CHECKS)
    out = checks.run_all(indicator_db, today=D("2024-02-10"))
    # The regime check's key follows them (0065, EI-14), then the forecast
    # checks' (0059, VM-A10), then the corporate-action check's (#490).
    n = len(checks.INDICATOR_CHECKS)
    r = (
        len(checks.REGIME_CHECKS)
        + len(checks.FORECAST_CHECKS)
        + len(checks.ACTION_CHECKS)
        + len(checks.CAP_CHECKS)
        + len(checks.SHORT_INTEREST_CHECKS)
        + len(checks.TIPS_CHECKS)
    )
    assert list(out)[-n - r : -r] == list(checks.INDICATOR_CHECKS)
    assert out["indicator_out_of_range"] == 1
