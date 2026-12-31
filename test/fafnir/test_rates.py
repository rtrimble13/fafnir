"""Treasury rates: the loader's vintages, the risk-free return, and the checks
(ADR 0027, migration 0050).

What can go silently wrong here, and so what is tested:

* a rate read before it was published (look-ahead), in `mart.fn_risk_free` and in
  `mart.fn_treasury_rate_as_of`;
* the discount-rate-to-return conversion, against numbers worked by hand;
* a revision overwriting the value it replaced;
* a second load of the same answer writing anything;
* a backfill dating fifty years of rates as published today.

Every rate below is SYNTHETIC: made up for the test, not a rate FRED published.
`dismal` is never run; the client's runner is a stand-in. The calendar the fixture
seeds covers 2023 and 2024, so the dates are in January 2024: Monday the 1st was a
holiday, and Tuesday the 2nd is the first session.
"""

from __future__ import annotations

import json
import subprocess
from datetime import date
from decimal import Decimal

import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.dq import checks
from fafnir.dq import recheck as rc
from fafnir.ingest import rates
from fafnir.sources.fred import FredClient

pytestmark = pytest.mark.integration


class Dismal:
    """A stand-in for the `dismal` command: answers `fred data` from a table of
    synthetic observations, and records what it was asked."""

    def __init__(self, series: dict[str, dict[str, str]], units: str = "Percent"):
        self.series = series
        self.units = units
        self.commands: list[list[str]] = []
        self.fail: dict[str, tuple[int, str]] = {}

    def __call__(self, command, **kwargs):
        self.commands.append(list(command))
        args = command[1:]
        if args == ["--version"]:
            return subprocess.CompletedProcess(command, 0, "dismal 0.2.1\n", "")
        code = args[2]
        if code in self.fail:
            status, said = self.fail[code]
            return subprocess.CompletedProcess(command, status, "", said)
        start = args[args.index("--start") + 1] if "--start" in args else "0000"
        rows = [
            {"date": d, "value": v}
            for d, v in sorted(self.series.get(code, {}).items())
            if d >= start
        ]
        block = {"series_id": code, "count": len(rows), "observations": rows}
        if "--meta" in args:
            block["info"] = {
                "id": code,
                "title": f"Synthetic {code}",
                "frequency": "Daily",
                "units": self.units,
            }
        return subprocess.CompletedProcess(
            command,
            0,
            json.dumps({"params": {}, "messages": [], "series": [block]}),
            "",
        )

    def asked(self, code: str) -> list[str]:
        return [c for c in self.commands if code in c][-1]


def _load(db, dismal, **kwargs):
    return rates.load_rates(db, FredClient("dismal", runner=dismal), **kwargs)


def _vintages(db, code="DTB3"):
    return [
        (r["obs_date"], r["value"], r["vintage_date"], r["vintage_source"])
        for r in db.fetchall(
            """
            SELECT o.obs_date, o.value, o.vintage_date, o.vintage_source
              FROM core.economic_observation o
              JOIN core.economic_series s USING (series_id)
             WHERE s.series_code = %s
             ORDER BY o.obs_date, o.vintage_date
            """,
            (code,),
        )
    ]


def _risk_free(db, start, end):
    return {
        r["trade_date"]: r
        for r in db.fetchall("SELECT * FROM mart.fn_risk_free(%s, %s)", (start, end))
    }


D = Decimal
JAN = {  # synthetic DTB3, percent, discount basis
    "2024-01-02": "5.22",
    "2024-01-03": "5.24",
    "2024-01-04": "3.60",
    "2024-01-05": "5.30",
}


# ---------------------------------------------------------------------------
# The loader: vintages
# ---------------------------------------------------------------------------
def test_a_backfill_dates_each_value_by_the_release_not_by_today(db):
    """Loaded years later, a rate is still known from the weekday after it."""
    dismal = Dismal({"DTB3": JAN})
    result = _load(
        db, dismal, series_codes=["DTB3"], backfill=True, seen_on=date(2026, 12, 2)
    )
    assert not result.failed
    one = result.series[0]
    assert (one.new, one.revised, one.unchanged, one.estimated) == (4, 0, 0, 4)
    assert _vintages(db) == [
        (date(2024, 1, 2), D("5.22"), date(2024, 1, 3), "estimated"),
        (date(2024, 1, 3), D("5.24"), date(2024, 1, 4), "estimated"),
        (date(2024, 1, 4), D("3.60"), date(2024, 1, 5), "estimated"),
        # Friday's rate is published on Monday.
        (date(2024, 1, 5), D("5.30"), date(2024, 1, 8), "estimated"),
    ]
    # A backfill reads the whole history and the source's own description.
    assert "--start" not in dismal.asked("DTB3") and "--meta" in dismal.asked("DTB3")
    assert (
        db.fetchval("SELECT title FROM core.economic_series WHERE series_code = 'DTB3'")
        == "Synthetic DTB3"
    )


def test_a_series_that_holds_nothing_is_loaded_whole_without_being_asked(db):
    """The first nightly on an empty table must not date history as seen today."""
    dismal = Dismal({"DTB3": JAN})
    _load(db, dismal, series_codes=["DTB3"], seen_on=date(2024, 1, 8))
    assert "--start" not in dismal.asked("DTB3")
    by_date = {v[0]: v for v in _vintages(db)}
    # Seen within a week of the day they describe: observed, on the load's date.
    assert by_date[date(2024, 1, 5)][2:] == (date(2024, 1, 8), "observed")
    assert by_date[date(2024, 1, 2)][2:] == (date(2024, 1, 8), "observed")


def test_the_nightly_adds_what_is_new_and_a_second_run_writes_nothing(db):
    dismal = Dismal({"DTB3": dict(JAN)})
    _load(db, dismal, series_codes=["DTB3"], backfill=True, seen_on=date(2024, 1, 8))
    dismal.series["DTB3"]["2024-01-08"] = "5.10"

    first = _load(db, dismal, series_codes=["DTB3"], seen_on=date(2024, 1, 9))
    one = first.series[0]
    assert (one.new, one.revised, one.unchanged) == (1, 0, 4)
    # Read from ten days behind what was stored, not from the beginning.
    asked = dismal.asked("DTB3")
    assert asked[asked.index("--start") + 1] == "2023-12-26"
    assert _vintages(db)[-1] == (
        date(2024, 1, 8),
        D("5.10"),
        date(2024, 1, 9),
        "observed",
    )

    before = db.fetchall(
        "SELECT * FROM core.economic_observation ORDER BY series_id, obs_date, vintage_date"
    )
    again = _load(db, dismal, series_codes=["DTB3"], seen_on=date(2024, 1, 10))
    assert (
        again.series[0].new,
        again.series[0].revised,
        again.series[0].unchanged,
    ) == (0, 0, 5)
    # Not a row, a run id or a timestamp moved.
    assert (
        db.fetchall(
            "SELECT * FROM core.economic_observation ORDER BY series_id, obs_date, vintage_date"
        )
        == before
    )


def test_a_revision_is_a_second_vintage_and_the_first_stays(db):
    dismal = Dismal({"DTB3": dict(JAN)})
    _load(db, dismal, series_codes=["DTB3"], backfill=True, seen_on=date(2024, 1, 8))
    dismal.series["DTB3"]["2024-01-03"] = "5.25"  # the source revises the 3rd
    # Even a backfill dates a revision by the day it was seen: there is no rule
    # that could say when a changed value was published.
    result = _load(
        db, dismal, series_codes=["DTB3"], backfill=True, seen_on=date(2024, 1, 12)
    )
    assert (result.series[0].new, result.series[0].revised) == (0, 1)
    third = [v for v in _vintages(db) if v[0] == date(2024, 1, 3)]
    assert third == [
        (date(2024, 1, 3), D("5.24"), date(2024, 1, 4), "estimated"),
        (date(2024, 1, 3), D("5.25"), date(2024, 1, 12), "observed"),
    ]
    # As known before the revision was seen, and after.
    known = lambda day: db.fetchval(  # noqa: E731
        "SELECT value FROM mart.fn_treasury_rate_as_of(%s) "
        "WHERE series_code = 'DTB3' AND obs_date = '2024-01-03'",
        (day,),
    )
    assert known(date(2024, 1, 11)) == D("5.24")
    assert known(date(2024, 1, 12)) == D("5.25")
    # Not known at all before it was first published.
    assert known(date(2024, 1, 3)) is None
    assert db.fetchval(
        "SELECT value FROM mart.v_treasury_rate "
        "WHERE series_code = 'DTB3' AND obs_date = '2024-01-03'"
    ) == D("5.25")


def test_a_catch_up_after_missed_nights_does_not_claim_to_have_seen_them(db):
    dismal = Dismal({"DTB3": dict(JAN)})
    _load(db, dismal, series_codes=["DTB3"], backfill=True, seen_on=date(2024, 1, 8))
    dismal.series["DTB3"].update({"2024-01-10": "5.20", "2024-01-25": "5.21"})
    _load(db, dismal, series_codes=["DTB3"], seen_on=date(2024, 1, 26))
    by_date = {v[0]: v for v in _vintages(db)}
    # Sixteen days old when first seen: dated by the release rule.
    assert by_date[date(2024, 1, 10)][2:] == (date(2024, 1, 11), "estimated")
    assert by_date[date(2024, 1, 25)][2:] == (date(2024, 1, 26), "observed")


def test_what_is_not_a_rate_is_quarantined_and_a_gap_is_not_stored(db):
    dismal = Dismal(
        {
            "DTB3": {
                "2024-01-02": "5.22",
                "2024-01-03": ".",  # the source's own mark for no value
                "2024-01-04": "522",  # not a rate in percent
                "2024-01-05": "n/a",
            }
        }
    )
    result = _load(
        db, dismal, series_codes=["DTB3"], backfill=True, seen_on=date(2024, 1, 8)
    )
    assert result.series[0].rejected == 2 and result.series[0].new == 1
    assert [v[0] for v in _vintages(db)] == [date(2024, 1, 2)]
    flags = db.fetchall(
        "SELECT record_key, detail FROM ops.data_quality_flag "
        "WHERE check_name = 'rate_rejected' ORDER BY record_key->>'obs_date'"
    )
    assert [f["record_key"]["obs_date"] for f in flags] == ["2024-01-04", "2024-01-05"]
    assert (
        db.fetchval("SELECT status FROM ops.ingestion_run WHERE endpoint = 'rates'")
        == "partial"
    )


def test_a_series_whose_units_are_not_percent_is_refused_whole(db):
    dismal = Dismal({"DTB3": JAN}, units="Index 1982-1984=100")
    result = _load(
        db, dismal, series_codes=["DTB3"], backfill=True, seen_on=date(2024, 1, 8)
    )
    assert "not percent" in result.failed[0].error
    assert _vintages(db) == []


def test_one_series_failing_leaves_the_others_and_holds_the_watermark(db):
    dismal = Dismal(
        {"DTB3": JAN, "DGS10": {"2024-01-02": "3.95", "2024-01-03": "3.91"}}
    )
    dismal.fail["DGS10"] = (5, "dismal fred: error: connection reset")
    result = _load(
        db,
        dismal,
        series_codes=["DTB3", "DGS10"],
        backfill=True,
        seen_on=date(2024, 1, 8),
    )
    assert [s.series_code for s in result.failed] == ["DGS10"]
    assert result.failed[0].transient
    assert len(_vintages(db)) == 4 and _vintages(db, "DGS10") == []
    run = db.fetchone(
        "SELECT status, params FROM ops.ingestion_run WHERE endpoint = 'rates'"
    )
    assert run["params"]["failed_series"] == ["DGS10"]
    assert run["params"]["dismal"] == "dismal 0.2.1"
    assert (
        db.fetchval("SELECT count(*) FROM ops.load_watermark WHERE source = 'fred'")
        == 0
    )
    del dismal.fail["DGS10"]
    _load(db, dismal, series_codes=["DTB3", "DGS10"], seen_on=date(2024, 1, 8))
    # Every series has reached at least the 3rd.
    assert db.fetchval(
        "SELECT last_loaded_date FROM ops.load_watermark "
        "WHERE source = 'fred' AND endpoint = 'rates' AND security_id = 0"
    ) == date(2024, 1, 3)


def test_a_dry_run_writes_nothing_at_all(db):
    # The series rows are seeded reference data and outlive a test: name the title.
    db.execute(
        "UPDATE core.economic_series SET title = 'before' WHERE series_code = 'DTB3'"
    )
    dismal = Dismal({"DTB3": {**JAN, "2024-01-08": "n/a"}})
    result = _load(
        db,
        dismal,
        series_codes=["DTB3"],
        backfill=True,
        dry_run=True,
        seen_on=date(2024, 1, 9),
    )
    assert result.series[0].new == 4 and result.series[0].rejected == 1
    for table in (
        "core.economic_observation",
        "ops.ingestion_run",
        "ops.data_quality_flag",
    ):
        assert db.fetchval(f"SELECT count(*) FROM {table}") == 0, table
    assert (
        db.fetchval("SELECT title FROM core.economic_series WHERE series_code = 'DTB3'")
        == "before"
    )


def test_an_unknown_series_and_a_missing_dismal_are_refused_by_name(db):
    with pytest.raises(ValueError, match="not a series in core.economic_series: NOPE"):
        _load(db, Dismal({}), series_codes=["DTB3", "NOPE"])

    def missing(command, **kwargs):
        raise FileNotFoundError(command[0])

    from fafnir.sources.base import SourceError

    with pytest.raises(SourceError, match="dismal command was not found"):
        rates.load_rates(
            db, FredClient("dismal", runner=missing), series_codes=["DTB3"]
        )
    # The attempt is on the record, as a failed run that says why.
    run = db.fetchone("SELECT status, error_message FROM ops.ingestion_run")
    assert run["status"] == "failed" and "dismal" in run["error_message"]


def test_the_command_reports_and_exits_by_what_happened(db, monkeypatch):
    class Cfg:
        dsn = db.dsn
        dismal_path = "dismal"

    dismal = Dismal({"DTB3": JAN})
    monkeypatch.setattr(
        "fafnir.sources.fred.FredClient",
        lambda path: FredClient(path, runner=dismal),
    )
    monkeypatch.setattr(rates, "eastern_today", lambda: date(2024, 1, 8))
    run = lambda *args: CliRunner().invoke(  # noqa: E731
        cli.ingest_rates, list(args), obj={"config": Cfg()}
    )
    done = run("--series", "DTB3", "--backfill", "--json")
    assert done.exit_code == 0, done.output
    out = json.loads(done.output)
    assert out["seen_on"] == "2024-01-08" and out["series"][0]["new"] == 4
    assert run("--backfill", "--since", "2024-01-01").exit_code == 2

    dismal.fail["DTB3"] = (5, "dismal fred: error: timed out")
    assert run("--series", "DTB3").exit_code == cli.EX_TEMPFAIL  # an outage: retry
    dismal.fail["DTB3"] = (3, "dismal fred: error: FRED API error 400")
    done = run("--series", "DTB3")
    assert done.exit_code == 1 and "FAILED" in done.output


# ---------------------------------------------------------------------------
# The risk-free return
# ---------------------------------------------------------------------------
def test_the_risk_free_return_is_the_bills_holding_return_worked_by_hand(db):
    """A 91-day bill at discount d: P = 1 - d/100 * 91/360, and n calendar days
    return (1/P)^(n/91) - 1. Worked at 40 digits outside the database:

        d = 5.22: P = 0.986805;  n = 1 -> 0.000145975790318143...
        d = 3.60: P = 0.9909;    n = 1 -> 0.000100462825362488...
                                 n = 3 -> (1/0.9909)^(3/91) - 1
        d = 5.24: P = 0.98675444...; n = 1 -> 0.000146538871213743...

    The simple form d/100/360 would give 0.000145 for 5.22: the two differ in the
    seventh decimal place, which is why the test pins twelve.
    """
    _load(
        db,
        Dismal({"DTB3": JAN}),
        series_codes=["DTB3"],
        backfill=True,
        seen_on=date(2026, 12, 2),
    )
    rf = _risk_free(db, date(2024, 1, 2), date(2024, 1, 9))

    def close(got, want):
        return abs(got - D(want)) < D("1e-15")

    # Thursday the 4th reads Tuesday's rate, published Wednesday.
    thu = rf[date(2024, 1, 4)]
    assert (
        thu["rate_pct"],
        thu["rate_obs_date"],
        thu["vintage_date"],
        thu["days"],
    ) == (
        D("5.22"),
        date(2024, 1, 2),
        date(2024, 1, 3),
        1,
    )
    assert close(thu["rf_return"], "0.000145975790318143")
    assert close(rf[date(2024, 1, 5)]["rf_return"], "0.000146538871213744")  # 5.24
    # Monday the 8th covers three calendar days at Thursday's 3.60.
    mon = rf[date(2024, 1, 8)]
    assert (mon["rate_pct"], mon["days"]) == (D("3.60"), 3)
    three_days = (1 / D("0.9909")) ** (D(3) / D(91)) - 1
    assert close(mon["rf_return"], three_days)
    assert close(rf[date(2024, 1, 9)]["rf_return"], "0.000148228288913162")  # 5.30
    # Tuesday the 2nd follows a four-day gap (New Year's Day), with no rate yet.
    assert rf[date(2024, 1, 2)]["days"] == 4


def test_no_rate_published_is_null_and_never_zero(db):
    _load(
        db,
        Dismal({"DTB3": JAN}),
        series_codes=["DTB3"],
        backfill=True,
        seen_on=date(2026, 12, 2),
    )
    rf = _risk_free(db, date(2024, 1, 2), date(2024, 1, 3))
    # The first rate (the 2nd's) is published on the 3rd: neither session had one.
    for day in (date(2024, 1, 2), date(2024, 1, 3)):
        assert rf[day]["rate_pct"] is None and rf[day]["rf_return"] is None
    assert (
        len(_risk_free(db, date(2023, 12, 1), date(2023, 12, 31))) == 20
    )  # sessions, all null


def test_a_session_never_reads_a_rate_published_on_or_after_it(db):
    """The leakage test: change everything dated or published from a session on,
    and that session's row must not move."""
    dismal = Dismal({"DTB3": dict(JAN)})
    _load(db, dismal, series_codes=["DTB3"], backfill=True, seen_on=date(2024, 1, 5))
    session = date(2024, 1, 5)
    before = _risk_free(db, date(2024, 1, 2), session)

    sid = db.fetchval(
        "SELECT series_id FROM core.economic_series WHERE series_code = 'DTB3'"
    )
    # A revision of an earlier day, published on the session itself...
    db.execute(
        "INSERT INTO core.economic_observation "
        "(series_id, obs_date, vintage_date, vintage_source, value, source) "
        "VALUES (%s, '2024-01-03', '2024-01-05', 'observed', 9.99, 'fred')",
        (sid,),
    )
    # ...and the later days rewritten outright.
    db.execute(
        "UPDATE core.economic_observation SET value = 0.01 "
        "WHERE series_id = %s AND vintage_date >= '2024-01-05'",
        (sid,),
    )
    assert _risk_free(db, date(2024, 1, 2), session) == before
    # The revision is read from the next session on, as it should be.
    assert _risk_free(db, date(2024, 1, 8), date(2024, 1, 8))[date(2024, 1, 8)][
        "rate_pct"
    ] == D("0.01")


def test_a_rate_carried_over_a_bond_holiday_is_said_to_be(db):
    """No rate for the 4th and 5th (the source lists them with no value): the
    sessions after go on reading the 3rd's, and say it is carried."""
    series = {
        "2024-01-02": "5.22",
        "2024-01-03": "5.24",
        "2024-01-04": ".",
        "2024-01-05": ".",
    }
    _load(
        db,
        Dismal({"DTB3": series}),
        series_codes=["DTB3"],
        backfill=True,
        seen_on=date(2026, 12, 2),
    )
    rf = _risk_free(db, date(2024, 1, 4), date(2024, 1, 9))
    assert [
        (d.day, r["rate_obs_date"].day, r["rate_carried"]) for d, r in rf.items()
    ] == [
        (4, 2, False),
        (5, 3, False),
        (8, 3, True),  # two sessions back was the 4th
        (9, 3, True),
    ]
    assert rf[date(2024, 1, 9)]["rf_return"] is not None


def test_only_one_series_can_be_the_risk_free_one_and_it_is_a_bill(db):
    from psycopg import errors

    # A second bill series claiming to be the risk-free one.
    with pytest.raises(errors.UniqueViolation):
        with db.transaction():
            db.execute(
                "INSERT INTO core.economic_series (source, series_code, title, units, "
                "frequency, quote_convention, tenor_months, is_risk_free) VALUES "
                "('fred', 'DTB6', 'synthetic', 'percent_per_annum', 'daily', "
                "'bank_discount_act360', 6, true)"
            )
    # A constant-maturity yield cannot be it: the return rule is the discount one.
    with pytest.raises(errors.CheckViolation):
        with db.transaction():
            db.execute(
                "UPDATE core.economic_series SET is_risk_free = true "
                "WHERE series_code = 'DGS3MO'"
            )
    assert (
        db.fetchval(
            "SELECT string_agg(series_code, ',') FROM core.economic_series WHERE is_risk_free"
        )
        == "DTB3"
    )


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------
def _flags(db, check):
    return db.fetchall(
        "SELECT record_key, severity, detail FROM ops.data_quality_flag "
        "WHERE check_name = %s AND resolved_at IS NULL "
        "ORDER BY record_key->>'series_code', record_key->>'from', "
        "record_key->>'obs_date'",
        (check,),
    )


def _observe(db, code, rows):
    sid = db.fetchval(
        "SELECT series_id FROM core.economic_series WHERE series_code = %s", (code,)
    )
    for obs, value in rows:
        db.execute(
            "INSERT INTO core.economic_observation "
            "(series_id, obs_date, vintage_date, vintage_source, value, source) "
            "VALUES (%s, %s, %s::date + 1, 'estimated', %s, 'fred')",
            (sid, obs, obs, value),
        )


def test_a_missing_session_is_one_flag_per_stretch_and_a_bond_holiday_is_none(db):
    _observe(
        db,
        "DGS10",
        [
            ("2024-10-10", "4.0"),
            ("2024-10-11", "4.1"),
            # Monday 2024-10-14 is Columbus Day: the bond market is closed.
            ("2024-10-15", "4.0"),
            # The 16th and 17th are simply missing.
            ("2024-10-18", "4.1"),
        ],
    )
    _observe(db, "DGS30", [("2024-03-01", "4.3"), ("2024-06-03", "4.4")])
    assert checks.check_rate_gap(db) == 2
    assert checks.check_rate_gap(db) == 0  # a second pass writes nothing
    flags = _flags(db, "rate_gap")
    assert [(f["record_key"], f["severity"], f["detail"]) for f in flags] == [
        (
            {"series_code": "DGS10", "from": "2024-10-16", "to": "2024-10-17"},
            "warn",
            {"sessions": 2},
        ),
        # Three months unpublished: one flag, and not a load's fault.
        (
            {"series_code": "DGS30", "from": "2024-03-04", "to": "2024-05-31"},
            "info",
            {"sessions": 63},
        ),
    ]
    # The missing days arrive: recheck closes the flag its query no longer selects.
    _observe(db, "DGS10", [("2024-10-16", "4.0"), ("2024-10-17", "4.0")])
    result = {r.check_name: r for r in rc.recheck(db, checks=["rate_gap"])}["rate_gap"]
    # `recheck` names what no longer holds; closing it is `dq recheck`'s to do.
    assert result.stale == 1 and result.open_flags == 2


#: MLK Day 1997 and the sessions around it. The NYSE traded on the 20th (seed.py's
#: MLK_DAY_FIRST_CLOSED is 1998; migration 0041); the bond market did not.
MLK_1997 = ["1997-01-16", "1997-01-17", "1997-01-20", "1997-01-21", "1997-01-22"]


@pytest.fixture
def mlk_1997_sessions(db):
    """The NYSE sessions of MLK_1997 in a calendar that otherwise starts in 2023.
    ``ref`` outlives a test, so the rows this adds are taken out after it."""
    added = db.fetchall(
        "INSERT INTO ref.trading_calendar (exchange_code, trade_date, is_open) "
        "SELECT 'NYSE', d::date, true FROM unnest(%s::text[]) AS d "
        "ON CONFLICT (exchange_code, trade_date) DO NOTHING RETURNING trade_date",
        (MLK_1997,),
    )
    yield
    db.execute(
        "DELETE FROM ref.trading_calendar WHERE exchange_code = 'NYSE' "
        "AND trade_date = ANY(%s)",
        ([r["trade_date"] for r in added],),
    )


def test_mlk_day_before_1998_is_a_bond_holiday_and_no_gap(db, mlk_1997_sessions):
    """#318: FRED has no rate for MLK Day 1990-97, when the NYSE was open."""
    _observe(
        db,
        "DGS10",
        [(d, "6.4") for d in MLK_1997 if d != "1997-01-20"],
    )
    assert checks.check_rate_gap(db) == 0
    # The day is still a gap when it is not MLK Day: drop the Tuesday as well.
    db.execute("DELETE FROM core.economic_observation WHERE obs_date = '1997-01-21'")
    assert checks.check_rate_gap(db) == 1
    (flag,) = _flags(db, "rate_gap")
    assert flag["record_key"] == {
        "series_code": "DGS10",
        "from": "1997-01-21",
        "to": "1997-01-21",
    }


def test_every_bond_holiday_is_in_both_the_gap_and_the_stale_session_count():
    """rate_gap and rate_stale count the same sessions: NYSE days that are no
    bond-market holiday (#318)."""
    assert set(checks.RATE_BOND_HOLIDAYS) == {
        "mlk_day",
        "columbus_day",
        "veterans_day",
    }
    for detect in (checks.detect_rate_gap, checks.detect_rate_stale):
        assert checks.RATE_BOND_HOLIDAY_SQL.format(d="trade_date") in detect()


def test_a_rate_outside_the_band_or_a_jump_is_flagged_once(db):
    _observe(
        db,
        "DGS2",
        [
            ("2024-02-01", "4.2"),
            ("2024-02-02", "42.0"),
            ("2024-02-05", "4.3"),
            ("2024-02-06", "4.35"),
        ],
    )
    assert checks.check_rate_out_of_range(db) == 2
    flags = _flags(db, "rate_out_of_range")
    # 42 is outside the band; the fall back to 4.3 is a 37.7-point move.
    assert [(f["record_key"]["obs_date"], f["detail"]["reason"]) for f in flags] == [
        ("2024-02-02", "range"),
        ("2024-02-05", "change"),
    ]
    # The source corrects the 2nd: a new vintage, and both flags no longer hold.
    sid = db.fetchval(
        "SELECT series_id FROM core.economic_series WHERE series_code = 'DGS2'"
    )
    db.execute(
        "INSERT INTO core.economic_observation "
        "(series_id, obs_date, vintage_date, vintage_source, value, source) "
        "VALUES (%s, '2024-02-02', '2024-02-09', 'observed', 4.2, 'fred')",
        (sid,),
    )
    assert {
        r.check_name: r.stale for r in rc.recheck(db, checks=["rate_out_of_range"])
    } == {"rate_out_of_range": 2}


def test_a_series_that_stopped_advancing_is_stale_and_one_never_loaded_is_not(db):
    # Sessions are counted to the calendar's last session on or before today; other
    # tests may have seeded the calendar further than the fixture's 2023-2024.
    last = db.fetchval(
        "SELECT max(trade_date) FROM ref.trading_calendar "
        "WHERE exchange_code = 'NYSE' AND is_open AND trade_date <= current_date"
    )
    _observe(db, "DTB3", [("2024-06-03", "4.2")])
    _observe(db, "DGS1", [(last.isoformat(), "4.2")])  # up to date: not stale
    assert checks.check_rate_stale(db) == 1
    assert checks.check_rate_stale(db) == 0
    (flag,) = _flags(db, "rate_stale")
    # The ten series that hold nothing are a load not yet run, not a stale series.
    assert flag["record_key"] == {"series_code": "DTB3"}
    assert flag["severity"] == "error"
    assert flag["detail"]["last_obs_date"] == "2024-06-03"
    assert flag["detail"]["sessions_behind"] > checks.RATE_STALE_SESSIONS
    # The series advances again: the flag no longer holds.
    _observe(db, "DTB3", [(last.isoformat(), "4.2")])
    assert rc.recheck(db, checks=["rate_stale"])[0].stale == 1


def test_run_all_runs_the_rate_checks_and_only_when_asked(db):
    _observe(db, "DGS2", [("2024-02-01", "4.2"), ("2024-02-02", "42.0")])
    off = checks.run_all(db, include_rates=False)
    assert [off[k] for k in checks.RATE_CHECKS] == [0, 0, 0]
    out = checks.run_all(db)
    # The rate checks' keys come just before the classification checks' (0052),
    # which the attribute snapshot's (0054), the factor checks' (M6), the
    # indicator checks' (EI-5) and the regime check's (EI-14) follow.
    keys = list(out)
    tail = (
        len(checks.CLASSIFICATION_CHECKS)
        + len(checks.ATTRIBUTE_CHECKS)
        + len(checks.FACTOR_CHECKS)
        + len(checks.INDICATOR_CHECKS)
        + len(checks.REGIME_CHECKS)
        + len(checks.FORECAST_CHECKS)
        + len(checks.ACTION_CHECKS)
        + len(checks.CAP_CHECKS)
        + len(checks.SHORT_INTEREST_CHECKS)
        + len(checks.TIPS_CHECKS)
    )
    assert keys[-3 - tail : -tail] == ["rate_gap", "rate_out_of_range", "rate_stale"]
    assert out["rate_out_of_range"] == 1 and out["rate_stale"] == 1
