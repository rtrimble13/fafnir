"""TIPS in the warehouse (ADR 0046, migration 0078): the three loads, the check, the
reads and `duk tips`.

What can go silently wrong here, and so what is tested:

* a reference CPI stored past a day that is missing or disagrees with an index ratio;
* a held value replaced because the source later said something else;
* an estimate read as a quote, or an actual price hidden behind one;
* an estimate read before it could have been known, or its older version lost;
* a rate or price leaving through a binary float.

The issues and auctions are Treasury's own, public figures; the reference CPIs, the
curves and the real yields are SYNTHETIC. No test reaches the network.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from click.testing import CliRunner

from duk import tips_math
from duk.cli import main as duk
from duk.datasource import db as ds_db
from duk.datasource.base import DataSourceError
from fafnir import cli
from fafnir.dq import checks
from fafnir.dq import recheck as rc
from fafnir.ingest import tips, tips_estimates
from fafnir.sources import fedinvest
from fafnir.sources.fedcurve import CurveDay
from fafnir.sources.fiscaldata import Auction, IndexRow

pytestmark = pytest.mark.integration

FIVE, TEN = "91282CPH8", "91282CRE3"
D30 = date(2026, 12, 30)


def _auction(cusip, term, coupon, dated, matures, base, reopening, *days, **numbers):
    announced, auctioned, issued = (date.fromisoformat(d) for d in days)
    return Auction(
        cusip=cusip,
        security_type="Note",
        original_term=term,
        coupon_pct=D(coupon),
        dated_date=date.fromisoformat(dated),
        maturity_date=date.fromisoformat(matures),
        ref_cpi_dated_date=D(base),
        is_reopening=reopening,
        announced_on=announced,
        auction_date=auctioned,
        issue_date=issued,
        **{k: D(v) for k, v in numbers.items()},
    )


F = (FIVE, "5-Year", "1.125", "2025-10-15", "2030-10-15", "323.46710")
T = (TEN, "10-Year", "2.375", "2026-07-15", "2036-07-15", "333.96974")
AUCTIONS = [
    _auction(*F, False, "2025-10-16", "2025-10-23", "2025-10-31", high_yield_pct="1.182",
             adjusted_price="99.873728", index_ratio="1.00148", par_awarded="27492981400"),
    _auction(*F, True, "2025-12-11", "2025-12-18", "2025-12-31", high_yield_pct="1.433",
             adjusted_price="99.222140", index_ratio="1.00653", par_awarded="26557802400"),
    _auction(*T, False, "2026-07-16", "2026-07-23", "2026-07-31", high_yield_pct="2.438",
             adjusted_price="99.768091", index_ratio="1.00325", par_awarded="23321784700"),
]  # fmt: skip


def _index(day: date, cusips=(FIVE, TEN), **change) -> list[IndexRow]:
    """A synthetic day: the reference CPI rises 0.01 a day from 336 on 2026-11-28."""
    ref = D("336.00000") + D("0.01") * (day - date(2026, 11, 28)).days
    bases = {a.cusip: a.ref_cpi_dated_date for a in AUCTIONS}
    published = date(2026, 11 if day.month == 12 else 10, 10)
    return [
        replace(
            IndexRow(
                cusip=c,
                index_date=day,
                ref_cpi=ref,
                index_ratio=tips_math.index_ratio(ref, bases[c]),
                published_on=published,
                source_file=f"CPI_{published:%Y%m%d}.xml",
            ),
            **change,
        )
        for c in cusips
    ]


class Treasury:
    """A stand-in for the Fiscal Data client: both index tables, split as they are."""

    bytes_downloaded = 0

    def __init__(self, to=date(2026, 12, 31), auctions=AUCTIONS):
        self.auctions = list(auctions)
        self.days = {}
        day = date(2026, 11, 28)
        while day <= to:
            self.days[day] = _index(day)
            day += timedelta(days=1)
        self.asked = []

    def tips_auctions(self):
        return self.auctions

    def tips_index(self, *, start, before=None, retiring=False):
        self.asked.append((start, before, retiring))
        for day in sorted(self.days):
            if (day <= tips.RETIRING_TO) == retiring and day >= start:
                if before is None or day < before:
                    yield from self.days[day]


@pytest.fixture()
def feed(monkeypatch):
    monkeypatch.setattr(tips, "INDEX_FROM", date(2026, 11, 28))
    return Treasury()


def _flags(db, check):
    return db.fetchall(
        "SELECT * FROM ops.data_quality_flag WHERE check_name = %s ORDER BY dq_flag_id",
        (check,),
    )


# -- terms, auctions, reference CPI ----------------------------------------------
def test_the_first_load_takes_both_tables_and_a_second_writes_nothing(db, feed):
    dry = tips.load_tips(db, feed, dry_run=True)
    assert (dry.new_securities, dry.new_auctions, dry.index_days) == (2, 3, 34)
    assert db.fetchval("SELECT count(*) FROM core.tips_security") == 0
    assert db.fetchval("SELECT count(*) FROM ops.ingestion_run") == 0

    got = tips.load_tips(db, feed)
    assert (got.index_first, got.index_last) == (date(2026, 11, 28), date(2026, 12, 31))
    assert got.index_ratios_checked == 68 and got.rejected == []
    row = db.fetchone("SELECT * FROM core.tips_security WHERE cusip = %s", (FIVE,))
    # The terms are the original auction's; its reopening adds an auction only.
    assert row["original_issue_date"] == date(2025, 10, 31)
    assert row["first_known_on"] == date(2025, 10, 23)

    feed.asked.clear()
    again = tips.load_tips(db, feed)
    assert (again.new_securities, again.new_auctions, again.index_days) == (0, 0, 0)
    # The next night asks for the day after the last, and the retiring table not at all.
    assert feed.asked == [(date(2027, 1, 1), None, False)]


@pytest.mark.parametrize(
    "spoil, why",
    [
        (lambda days, d: days.pop(d), "the day after 2026-12-09 is missing"),
        (
            lambda days, d: days.update({d: _index(d, index_ratio=D("1.5"))}),
            "an index ratio is not the reference CPI over the issue's base",
        ),
        (
            lambda days, d: days.update({d: [days[d][0], _index(d, ref_cpi=D(1))[1]]}),
            "the issues' rows give different reference CPIs",
        ),
        (
            lambda days, d: days.update({d: _index(d, cusip="912828XX1")}),
            "an index ratio is not the reference CPI over the issue's base",
        ),
    ],
)
def test_the_reference_cpi_stops_at_the_first_day_that_fails(db, feed, spoil, why):
    bad = date(2026, 12, 10)
    spoil(feed.days, bad)
    got = tips.load_tips(db, feed)
    assert got.index_last == date(2026, 12, 9)
    (flag,) = _flags(db, "tips_rejected")
    assert flag["record_key"] == {"index_date": "2026-12-10"}
    assert flag["detail"]["reason"].startswith(why)
    # Mended at the source, the next night carries on from there.
    feed.days[bad] = _index(bad)
    assert tips.load_tips(db, feed).index_last == date(2026, 12, 31)


def test_a_held_value_is_flagged_not_replaced(db, feed):
    tips.load_tips(db, feed)
    changed = date(2026, 12, 5)
    feed.days[changed] = [
        replace(r, published_on=date(2026, 12, 1)) for r in feed.days[changed]
    ]
    feed.auctions[1] = replace(feed.auctions[1], high_yield_pct=D("1.5"))
    got = tips.load_tips(db, feed, backfill=True)
    assert [r["table"] for r in got.rejected] == [
        "core.tips_auction",
        "core.tips_reference_cpi",
    ]
    assert got.rejected[0]["held"]["high_yield_pct"] == "1.433"
    assert got.rejected[0]["sent"]["high_yield_pct"] == "1.5"
    assert db.fetchval(
        "SELECT published_on FROM core.tips_reference_cpi WHERE index_date = %s",
        (changed,),
    ) == date(2026, 11, 10)
    # Said once while it stays open.
    tips.load_tips(db, feed, backfill=True)
    assert len(_flags(db, "tips_rejected")) == 2


def test_an_issue_without_one_original_auction_is_left_out(db, feed):
    feed.auctions = feed.auctions[1:]
    feed.auctions.append(
        replace(
            feed.auctions[1],
            is_reopening=True,
            issue_date=date(2026, 9, 30),
            ref_cpi_dated_date=D("1"),
        )
    )
    got = tips.load_tips(db, feed)
    assert (got.new_securities, got.new_auctions) == (1, 1)
    reasons = {r["reason"] for r in got.rejected}
    assert "0 original auctions, not one" in reasons
    assert "the reopening states other terms than the original auction" in reasons


# -- Treasury's prices, from a saved file ------------------------------------------
def _file(rows, day=D30, tag=b"a") -> fedinvest.PriceFile:
    return fedinvest.PriceFile(day, tag.hex(), 400, tuple(rows))


def _priced(cusip, buy, sell, close) -> fedinvest.PriceRow:
    a = next(a for a in AUCTIONS if a.cusip == cusip)
    prices = (None if p is None else D(p) for p in (buy, sell, close))
    return fedinvest.PriceRow(cusip, a.coupon_pct, a.maturity_date, *prices)


@pytest.fixture()
def loaded(db, feed):
    tips.load_tips(db, feed)
    return db


def test_a_later_file_fills_the_closing_price_and_changes_nothing(loaded):
    early = [_priced(FIVE, "94.3", "94.2", None), _priced(TEN, "95.8", "95.7", None)]
    got = tips.load_prices(loaded, _file(early), today=D30)
    assert (got.new, got.filled, got.missing) == (2, 0, [])
    late = [
        _priced(FIVE, "94.3", "94.2", "94.25"),
        _priced(TEN, "95.8", "95.1", "95.75"),
    ]
    got = tips.load_prices(loaded, _file(late, tag=b"b"), today=D30)
    assert (got.new, got.filled) == (0, 1)
    ((rejected),) = got.rejected
    assert rejected["cusip"] == TEN and rejected["held"]["sell"] == "95.7"
    held = loaded.fetchall("SELECT * FROM core.tips_price ORDER BY cusip")
    assert [r["end_of_day"] for r in held] == [D("94.25"), None]


@pytest.mark.parametrize(
    "prices, says",
    [
        (_file([_priced(FIVE, "1", "1", "1")], day=date(2026, 12, 31)), "not happened"),
        (_file([_priced(FIVE, "1", "1", "1")], day=date(2026, 12, 27)), "is a Sunday"),
        (_file([_priced(TEN, "1", "1", "1")], day=date(2026, 7, 1)), "not outstanding"),
        (
            _file([replace(_priced(FIVE, "1", "1", "1"), coupon_pct=D(9))]),
            "fafnir holds",
        ),
        (
            _file([replace(_priced(FIVE, "1", "1", "1"), cusip="912828XX1")]),
            "not a TIPS",
        ),
    ],
)
def test_a_file_that_cannot_be_that_days_writes_nothing(loaded, prices, says):
    with pytest.raises(ValueError, match=says):
        tips.load_prices(loaded, prices, today=D30)
    assert loaded.fetchval("SELECT count(*) FROM core.tips_price") == 0


def test_the_same_file_is_refused_under_another_day(loaded):
    rows = [_priced(FIVE, "94.3", "94.2", "94.25")]
    tips.load_prices(loaded, _file(rows), today=D30)
    with pytest.raises(ValueError, match="already loaded, as the prices of 2026-12-30"):
        tips.load_prices(loaded, _file(rows, day=date(2026, 12, 29)), today=D30)


# -- the estimates ------------------------------------------------------------------
def _flat(day: date, percent: str) -> CurveDay:
    """A curve that yields ``percent``, continuously compounded, at every maturity."""
    return CurveDay(day, D(percent), D(0), D(0), None, D(1), None)


class Fed:
    bytes_downloaded = 0

    def __init__(self, *days):
        self.days = list(days)

    def curve(self):
        return self.days


D23, D24, D28, D29 = (date(2026, 12, d) for d in (23, 24, 28, 29))


def _real_yields(db, day: date, move: str, series=(5, 7, 10, 20, 30)):
    """Every real yield series at 2% plus ``move`` on ``day``."""
    for years in series:
        code = f"DFII{years}"
        found = db.fetchval(
            "SELECT indicator_id FROM core.indicator_series WHERE code = %s", (code,)
        )
        if found is None:
            pytest.fail(f"{code} is not seeded")
        db.execute(
            "INSERT INTO core.indicator_vintage (indicator_id, obs_date, period_end, "
            "realtime_start, value_text, value, vintage_source, available_on, "
            "landing_id) SELECT %s, %s, %s, %s, %s, %s, 'alfred', %s, "
            "min(landing_id) FROM landing.economic_payload WHERE indicator_id = %s",
            (found, day, day, day + timedelta(days=1), str(D(2) + D(move)),
             D(2) + D(move), day + timedelta(days=1), found),
        )  # fmt: skip


@pytest.fixture()
def yields(loaded, indicator_db):
    """The five real yield series, registered, with nothing observed."""
    from .indicator_reads_fixture import Rows

    rows = Rows(indicator_db)
    for years in tips_estimates.REAL_YIELDS:
        rows.series(f"DFII{years}", frequency="D")
        # one far-off vintage each, so a payload exists for the ones a test adds
        rows.vintage(f"DFII{years}", "2020-01-02", "2020-01-03", "0.1")
    return indicator_db


def _estimates(db, **where):
    return db.fetchall(
        "SELECT * FROM core.tips_price_estimate WHERE cusip = %s "
        "ORDER BY price_date, known_on",
        (where.get("cusip", FIVE),),
    )


def test_an_estimate_is_the_issues_cash_flows_on_the_curve(loaded):
    """On a flat curve the answer is a par-yield formula: a continuous 2% is
    200(e^0.01 - 1)% compounded semi-annually."""
    import math

    curve = tips_estimates.zero_curve(_flat(D24, "2"))
    worth = tips_estimates.discounter(curve, D24)
    got = tips_estimates.price(worth, D("1.125"), D24, date(2030, 10, 15))
    semi = D(repr(200 * (math.exp(0.01) - 1)))
    want = tips_math.real_price(semi, D("1.125"), D24, date(2030, 10, 15))
    # Day counts differ (365.25 against each half-year's own): under a cent.
    assert abs(got - want) < D("0.01")


@pytest.mark.parametrize(
    "parameters, published",
    [
        # 1999-01-04, before the second hump, and 2026-12-24
        (
            "3.06962563723278 0.57951953820227 1.84680096578377 NA 8.8963091390492 NA",
            {2: "3.7676", 10: "3.9266", 20: "3.8399"},
        ),
        (
            "1.3058353839594 3.24999621643171 0.0000165142823381069 6.572440805602 "
            "0.918290896194434 16.9904163226542",
            {2: "2.9868", 10: "2.9237", 20: "3.2925"},
        ),
    ],
)
def test_the_curve_formula_gives_the_yields_the_fed_publishes(parameters, published):
    b0, b1, b2, b3, t1, t2 = (None if v == "NA" else D(v) for v in parameters.split())
    at = tips_estimates.zero_curve(CurveDay(D24, b0, b1, b2, b3, t1, t2))
    for years, text in published.items():
        assert abs(at(years) - float(text)) < 0.0001


def test_estimates_carry_the_curve_on_with_treasurys_real_yields(yields):
    for day, move in ((D24, "0"), (D28, "0.10"), (D29, "0.20")):
        _real_yields(yields, day, move)
    # A day one series misses is not estimated.
    _real_yields(yields, D30, "0.30", series=(5, 7, 10, 20))
    got = tips_estimates.load_estimates(
        yields, Fed(_flat(D23, "2"), _flat(D24, "2")), today=date(2026, 12, 31)
    )
    assert (got.new_curve_days, got.estimates, got.last_day) == (2, 8, D29)
    rows = _estimates(yields)
    assert [(r["price_date"], r["method"], r["curve_date"]) for r in rows] == [
        (D23, "curve", D23),
        (D24, "curve", D24),
        (D28, "curve_shifted", D24),
        (D29, "curve_shifted", D24),
    ]
    # Moved by exactly the change in the real yields.
    moved = tips_estimates.shifted(
        tips_estimates.zero_curve(_flat(D24, "2")), {5: 0.2, 30: 0.2}
    )
    worth = tips_estimates.discounter(moved, D29)
    want = tips_estimates.price(worth, D("1.125"), D29, date(2030, 10, 15))
    assert rows[-1]["price"] == want
    # The first load: the Fed's own days take the Tuesday it would have posted them,
    # an estimate fafnir made tonight takes tonight.
    assert [(r["known_on"], r["known_on_source"]) for r in rows] == [
        (D29, "estimated"),
        (D29, "estimated"),
        (date(2026, 12, 31), "observed"),
        (date(2026, 12, 31), "observed"),
    ]


def test_the_feds_own_day_replaces_the_moved_one_as_a_new_version(yields):
    for day, move in ((D24, "0"), (D28, "0.10")):
        _real_yields(yields, day, move)
    fed = Fed(_flat(D24, "2"))
    tips_estimates.load_estimates(yields, fed, today=D29)
    assert tips_estimates.load_estimates(yields, fed, today=D30).new_estimates == 0

    fed.days.append(_flat(D28, "2.2"))
    later = date(2027, 1, 5)
    # The same evening it cannot be told from the first version, so it waits a day.
    assert tips_estimates.load_estimates(yields, fed, today=D29).new_estimates == 0
    got = tips_estimates.load_estimates(yields, fed, today=later)
    assert got.new_estimates == 2  # one per issue
    last = [r for r in _estimates(yields) if r["price_date"] == D28]
    assert [(r["method"], r["known_on"]) for r in last] == [
        ("curve_shifted", D29),
        ("curve", later),
    ]


def test_a_revised_old_curve_is_estimated_again_and_the_rest_is_not(loaded):
    old = date(2026, 8, 3)
    fed = Fed(_flat(old, "2"), _flat(date(2026, 8, 4), "2"), _flat(D24, "2"))
    tips_estimates.load_estimates(loaded, fed, today=D29)
    fed.days[0] = _flat(old, "2.5")
    got = tips_estimates.load_estimates(loaded, fed, today=D30)
    assert (got.new_curve_days, got.new_estimates) == (1, 2)
    assert {r["price_date"] for r in _estimates(loaded) if r["known_on"] == D30} == {
        old
    }


def test_a_dry_run_or_an_empty_warehouse_writes_nothing(db, feed):
    with pytest.raises(ValueError, match="no TIPS are loaded yet"):
        tips_estimates.load_estimates(db, Fed(_flat(D24, "2")), today=D30)
    tips.load_tips(db, feed)
    got = tips_estimates.load_estimates(
        db, Fed(_flat(D24, "2")), dry_run=True, today=D30
    )
    assert got.new_estimates == 2 and "DFII10" in got.note
    assert db.fetchval("SELECT count(*) FROM core.tips_real_curve") == 0
    assert db.fetchval("SELECT count(*) FROM core.tips_price_estimate") == 0


# -- the check ----------------------------------------------------------------------
def test_tips_stale_says_when_either_series_runs_out_and_recheck_clears_it(loaded):
    today = loaded.fetchval("SELECT CURRENT_DATE")
    loaded.execute("DELETE FROM core.tips_reference_cpi")
    assert checks.check_tips_stale(loaded) == 0  # nothing loaded, nothing stale

    def index_to(day):
        loaded.execute(
            "INSERT INTO core.tips_reference_cpi (index_date, ref_cpi, published_on, "
            "source_file, source) VALUES (%s, 336, %s, 'CPI.xml', 'fiscaldata')",
            (day, today),
        )

    index_to(today + timedelta(days=checks.TIPS_STALE_DAYS - 1))
    index_to(today + timedelta(days=checks.TIPS_STALE_DAYS))
    loaded.execute(
        "INSERT INTO core.tips_price_estimate (cusip, price_date, known_on, "
        "known_on_source, price, method, curve_date) "
        "VALUES (%s, %s, %s, 'observed', 95, 'curve', %s)",
        (FIVE, *[today - timedelta(days=checks.TIPS_ESTIMATE_STALE_DAYS)] * 3),
    )
    assert checks.check_tips_stale(loaded) == 0
    loaded.execute("UPDATE core.tips_price_estimate SET price_date = price_date - 1, "
                   "curve_date = curve_date - 1")  # fmt: skip
    loaded.execute(
        "DELETE FROM core.tips_reference_cpi WHERE index_date = "
        "(SELECT max(index_date) FROM core.tips_reference_cpi)"
    )
    assert checks.check_tips_stale(loaded) == 2
    assert checks.check_tips_stale(loaded) == 0
    assert {f["table_name"] for f in _flags(loaded, "tips_stale")} == {
        "core.tips_reference_cpi",
        "core.tips_price_estimate",
    }
    loaded.execute("UPDATE core.tips_price_estimate SET price_date = price_date + 1, "
                   "curve_date = curve_date + 1")  # fmt: skip
    assert rc.recheck(loaded, checks=["tips_stale"])[0].stale == 1
    keys = list(checks.run_all(loaded))
    assert keys[-1] == "tips_stale"
    assert checks.run_all(loaded, include_tips=False)["tips_stale"] == 0


# -- the reads ------------------------------------------------------------------------
@pytest.fixture()
def priced(yields, migrated_dsn):
    """Estimates for 12-24 (the Fed's) and 12-28 and 12-29 (moved), and Treasury's own
    price of one issue on 12-29."""
    for day, move in ((D24, "0"), (D28, "0.10"), (D29, "0.20")):
        _real_yields(yields, day, move)
    tips_estimates.load_estimates(yields, Fed(_flat(D24, "2")), today=D30)
    tips.load_prices(
        yields, _file([_priced(FIVE, "94.3", "94.2", "94.25")], day=D29), today=D30
    )
    return migrated_dsn


def test_an_actual_price_takes_the_estimates_place_and_both_are_shown(priced):
    got = ds_db.tips_prices(dsn=priced)
    assert got["lineage"]["estimates"].startswith("price_from = estimate: inferred")
    by = {r["cusip"]: r for r in got["rows"]}
    assert {r["date"] for r in got["rows"]} == {D29}
    five, ten = by[FIVE], by[TEN]
    assert (five["price"], five["price_from"]) == (D("94.25"), "end_of_day")
    assert five["estimate"] is not None and five["estimate"] != five["price"]
    assert (ten["price_from"], ten["price"]) == ("estimate", ten["estimate"])
    assert (ten["end_of_day"], ten["estimate_method"]) == (None, "curve_shifted")
    for r in (five, ten):
        assert r["real_yield_pct"] == tips_math.real_yield(
            r["price"], r["coupon_pct"], D29, r["maturity_date"]
        )
    (only,) = ds_db.tips_prices(dsn=priced, actual_only=True)["rows"]
    assert only["cusip"] == FIVE


def test_a_price_read_as_of_a_day_returns_what_that_day_knew(priced, yields):
    def read(as_of):
        rows = ds_db.tips_prices(
            dsn=priced, start_date=D24, end_date=D29, cusips=[TEN], as_of=as_of
        )["rows"]
        return [(r["date"], r["estimate_method"]) for r in rows]

    assert read(D28) == []
    assert read(D29) == [(D24, "curve")]
    assert len(read(D30)) == 3
    fed = Fed(_flat(D24, "2"), _flat(D28, "2.2"))
    tips_estimates.load_estimates(yields, fed, today=date(2027, 1, 5))
    assert read(D30)[1] == (D28, "curve_shifted")
    assert read(date(2027, 1, 5))[1] == (D28, "curve")


def test_terms_and_index_ratios_read_as_of_a_day(loaded, migrated_dsn):
    def terms(**kwargs):
        return ds_db.tips_securities(dsn=migrated_dsn, **kwargs)["rows"]

    (before,) = terms(as_of="2025-12-01")
    assert (before["cusip"], before["reopenings"]) == (FIVE, [])
    (after,) = terms(as_of="2025-12-18")
    assert after["reopenings"] == [date(2025, 12, 31)]
    assert after["par_awarded"] == D("54050783800")
    assert terms(as_of="2031-01-01") and not [
        r for r in terms(as_of="2031-01-01") if r["cusip"] == FIVE
    ]
    assert len(terms(as_of="2031-01-01", include_matured=True)) == 2

    def index(**kwargs):
        span = {"start_date": "2026-11-30", "end_date": "2026-12-01"}
        return ds_db.tips_index(dsn=migrated_dsn, **span, **kwargs)["rows"]

    assert [r["index_ratio"] for r in index()] == [None, None]
    assert [r["index_ratio"] for r in index(cusip=FIVE)] == [
        _index(date(2026, 11, 30))[0].index_ratio,
        _index(date(2026, 12, 1))[0].index_ratio,
    ]
    # December's was published on 10 November; before that only November's is known.
    assert len(index(as_of="2026-11-09")) == 1


@pytest.mark.parametrize(
    "read, kwargs, says",
    [
        ("tips_securities", {"cusips": ["912828XX1"]}, "not a TIPS fafnir holds"),
        ("tips_securities", {"cusips": FIVE}, "a list of CUSIPs"),
        ("tips_prices", {"start_date": "2026-12-01"}, "both a start date and an end"),
        ("tips_prices", {"start_date": D30, "end_date": D29}, "precedes"),
        ("tips_index", {"start_date": D30, "end_date": D29}, "precedes"),
    ],
)
def test_a_read_that_cannot_be_answered_says_why(
    loaded, migrated_dsn, read, kwargs, says
):
    with pytest.raises(DataSourceError, match=says):
        getattr(ds_db, read)(dsn=migrated_dsn, **kwargs)


# -- the commands -----------------------------------------------------------------------
@pytest.fixture()
def run_duk(migrated_dsn, tmp_path, monkeypatch):
    for name in ("FAFNIR_DB_DSN", "FAFNIR_DSN", "FAFNIR_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    rc_file = tmp_path / "dukrc"
    rc_file.write_text(f'[database]\ndsn = "{migrated_dsn}"\n')

    def run(*args):
        got = CliRunner().invoke(duk, ["-c", str(rc_file), "tips", *map(str, args)])
        assert got.exit_code == 0, got.output
        return got

    return run


def test_duk_tips_writes_every_number_as_decimal_text(priced, run_duk, tmp_path):
    def no_float(text):
        raise AssertionError(f"a binary float reached JSON: {text}")

    for args in (
        ("list",),
        ("index", "-s", "2026-12-01", "-e", "2026-12-02", "--cusip", FIVE),
        ("prices",),
    ):
        got = json.loads(run_duk(*args, "--json").stdout, parse_float=no_float)
        assert got["rows"] and got["lineage"]["sources"]
    row = got["rows"][0]
    assert (row["price"], row["price_from"]) == ("94.25", "end_of_day")

    out = run_duk("prices", "--csv", "--cusip", TEN).stdout.splitlines()
    assert out[0].startswith("date,cusip,coupon_pct,maturity_date,price,price_from,")
    assert ",estimate," in out[1]
    # A file is CSV with its lineage beside it, as `duk macro` writes.
    run_duk("prices", "-o", tmp_path / "p.csv")
    assert (tmp_path / "p.csv").read_text().count("\n") == 3
    assert "tips_prices" in (tmp_path / "p.lineage.json").read_text()
    shown = run_duk("prices", "--table").output
    assert "estimate" in shown and "2 rows" in shown


def test_the_price_file_command_loads_a_saved_page(
    loaded, migrated_dsn, tmp_path, monkeypatch
):
    from .test_sources_tips import page

    monkeypatch.setattr(tips, "eastern_today", lambda: D30)
    row = (FIVE, "TIPS", "1.125%", "10/15/2030", "", "94.3", "94.2", "94.25")
    saved = tmp_path / "prices.html"
    saved.write_bytes(page(rows=[row]))
    monkeypatch.setenv("FAFNIR_DSN", migrated_dsn)
    run = CliRunner().invoke(cli.main, ["ingest", "tips-prices", str(saved)])
    assert run.exit_code == 0, run.output
    assert "2026-12-30: 1 TIPS of 1 securities; 1 new" in run.output
    assert f"no price in the file for {TEN}" in run.output
    saved.write_bytes(page(rows=[row], heading="Choose a date"))
    run = CliRunner().invoke(cli.main, ["ingest", "tips-prices", str(saved)])
    assert run.exit_code == 1 and "does not say which day" in run.output
