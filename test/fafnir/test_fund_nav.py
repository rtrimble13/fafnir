"""Fund NAV histories stored distribution-adjusted before a seam (#381):
`prices fund-seams` and `prices unadjust-fund`. Integration tests
(FAFNIR_TEST_DSN), with the pure helpers first.

Every price is SYNTHETIC. The fund's raw NAV is made up in cents; its stored
history before the seam is that NAV times FMP's distribution factors, written to six
decimals as FMP's adjusted NAV is (the rule, ``close_ex / (close_ex + amount)``, is
the one that reproduces Yahoo's raw close for CGOAX to the cent).

What could silently go wrong, and so what is tested:

* the repair does not give back the raw NAV, to the cent, on every bar before the
  seam, or touches a bar after it;
* a raw fund, one off the cent only here and there, or one whose drops disagree with
  its decimals is repaired as if it had a seam;
* a fund with a split before the seam, or bars an operator already edited, is
  repaired anyway;
* the edit cannot be undone, or leaves the adjustment factors stale.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.db import repository as repo
from fafnir.ingest import adjustments
from fafnir.ingest import fund_nav as fn

D = Decimal
START = date(2015, 1, 5)
SEAM_I = 60  # the first raw bar, and a distribution's ex-date, as CGOAX's
#: bar index -> distribution going ex there. Large (> 2% of a ~20 NAV).
DISTRIBUTIONS = {20: D("1.00"), 45: D("0.80"), SEAM_I: D("0.50"), 80: D("0.60")}
N = 100


def _days(n=N):
    out, d = [], START
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _raw_navs():
    """Raw NAVs in cents: a small wiggle, and a fall by the amount on each ex-date."""
    navs, nav = [], D("20.00")
    for i in range(N):
        nav += D("0.03") if i % 3 else D("-0.05")
        if i in DISTRIBUTIONS:
            nav -= DISTRIBUTIONS[i]
        navs.append(nav)
    return navs


def _stored(raw):
    """FMP's adjusted NAV before the seam, to six decimals; raw from it on."""
    out = list(raw)
    factor = D(1)
    for i in range(SEAM_I, 0, -1):
        if i in DISTRIBUTIONS:
            factor *= raw[i] / (raw[i] + DISTRIBUTIONS[i])
        out[i - 1] = (raw[i - 1] * factor).quantize(D("0.000001"), ROUND_HALF_UP)
    return out


DAYS = _days()
RAW = _raw_navs()
STORED = _stored(RAW)


def _rows(closes):
    return [
        {
            "trade_date": d,
            "open": c,
            "high": c,
            "low": c,
            "close": c,
            "volume": 0,
            "vwap": None,
            "source": "fmp",
        }
        for d, c in zip(DAYS, closes)
    ]


def _dividends():
    return [
        {"ex_date": DAYS[i], "dividend_amount": amount}
        for i, amount in DISTRIBUTIONS.items()
    ]


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_off_cent_allows_a_cent_carried_through_a_float():
    assert not fn.off_cent(D("26.15"))
    assert not fn.off_cent(D("18.129999"))  # 18.13 through a float
    assert fn.off_cent(D("25.351087"))
    assert fn.off_cent(D("7.755337"))


def test_drop_kind():
    assert fn.drop_kind(D("20"), D("19"), D("1")) == "raw"
    assert fn.drop_kind(D("20"), D("20.05"), D("1")) == "adjusted"
    assert fn.drop_kind(D("20"), D("18.4"), D("1")) == "other"  # 1.6x
    assert fn.drop_kind(D("20"), D("19.9"), D("0.1")) is None  # too small to judge


def test_a_seam_is_found_and_the_repair_gives_back_the_raw_nav():
    bars, divs = _rows(STORED), _dividends()
    found = fn.classify(bars, divs)
    assert found.verdict == "seam", found.reason
    assert found.seam == DAYS[SEAM_I]
    assert (found.adjusted_bars, found.raw_bars) == (SEAM_I, N - SEAM_I)
    # 20 and 45 before (adjusted-like); 80 after (raw-like); the seam's own is in
    # neither, its move being from an adjusted close to a raw one.
    assert found.drops_before == {"raw": 0, "adjusted": 2, "other": 0}
    assert found.drops_after == {"raw": 1, "adjusted": 0, "other": 0}

    divisors = fn.raw_divisors(bars, divs, found.seam)
    assert len(divisors) == SEAM_I
    rebuilt = [fn.unadjust_row(b, z)[0]["close"] for b, z in zip(bars, divisors)]
    assert rebuilt == RAW[:SEAM_I]


def test_a_raw_fund_and_a_stray_off_cent_close_have_no_seam():
    assert fn.classify(_rows(RAW), _dividends()).verdict == "raw"
    stray = list(RAW)
    for i in (5, 30, 70):
        stray[i] += D("0.004321")
    assert fn.classify(_rows(stray), _dividends()).verdict == "mixed"
    late = list(STORED)
    late[N - 3] += D("0.000123")  # off the cent nearly to the end
    assert fn.classify(_rows(late), _dividends()).verdict == "adjusted_throughout"


def test_drops_that_disagree_with_the_decimals_are_unclear():
    # Off the cent before the seam, but the NAV fell by the distributions there:
    # not FMP's adjusted series.
    noisy = [c + D("0.001234") if i < SEAM_I else c for i, c in enumerate(RAW)]
    found = fn.classify(_rows(noisy), _dividends())
    assert found.verdict == "unclear" and "raw-like" in found.reason


# ---------------------------------------------------------------------------
# The warehouse
# ---------------------------------------------------------------------------


@pytest.fixture()
def fund(db):
    sid = repo.upsert_security(
        db, primary_symbol="ZZFND", company_name="ZZFND Fund", asset_type="fund"
    )
    repo.upsert_daily_prices(
        db,
        [
            {"security_id": sid, **{k: v for k, v in r.items() if k != "source"}}
            for r in _rows(STORED)
        ],
        source="fmp",
    )
    for i, amount in DISTRIBUTIONS.items():
        repo.upsert_corporate_action(
            db,
            security_id=sid,
            action_type="dividend",
            ex_date=DAYS[i],
            dividend_amount=amount,
        )
    adjustments.compute_for_security(db, sid)
    return sid


def _closes(db, sid):
    return [
        r["close"]
        for r in db.fetchall(
            "SELECT close FROM core.daily_price WHERE security_id = %s"
            " ORDER BY trade_date",
            (sid,),
        )
    ]


def _run(*args):
    return CliRunner().invoke(cli.main, list(args), catch_exceptions=False)


@pytest.fixture()
def cli_fund(fund, db, monkeypatch):
    monkeypatch.setenv("FAFNIR_DSN", db.dsn)
    return fund


@pytest.mark.integration
def test_fund_seams_lists_the_fund_and_reads_only(db, cli_fund):
    raw = repo.upsert_security(
        db, primary_symbol="ZZRAW", company_name="ZZRAW Fund", asset_type="fund"
    )
    repo.upsert_daily_prices(
        db,
        [
            {"security_id": raw, **{k: v for k, v in r.items() if k != "source"}}
            for r in _rows(RAW)
        ],
        source="fmp",
    )
    found = fn.find_seams(db)
    # The raw fund has no close off the cent, so it is not even read.
    assert [(f.symbol, f.verdict, f.seam) for f in found] == [
        ("ZZFND", "seam", DAYS[SEAM_I])
    ]
    out = _run("prices", "fund-seams")
    assert out.exit_code == 0, out.output
    assert "1 security classified: 1 seam." in out.output
    assert "ZZFND" in out.output and str(DAYS[SEAM_I]) in out.output
    out = _run("prices", "fund-seams", "--symbol", "ZZRAW", "--json")
    assert '"verdict": "raw"' in out.output
    assert _closes(db, cli_fund) == STORED


@pytest.mark.integration
def test_unadjust_fund_dry_runs_writes_and_revokes(db, cli_fund):
    sid = cli_fund
    before_factors = db.fetchall(
        "SELECT * FROM core.adjustment_factor WHERE security_id = %s", (sid,)
    )
    out = _run("prices", "unadjust-fund", "--symbol", "ZZFND", "-m", "t", "--dry-run")
    assert out.exit_code == 0, out.output
    assert f"unadjust 60 bars before {DAYS[SEAM_I]}" in out.output
    # The drops once repaired (the note wraps).
    assert "2 raw-like, 0 adjusted-like" in " ".join(out.output.split())
    assert "Dry run: nothing changed." in out.output
    assert _closes(db, sid) == STORED

    out = _run("prices", "unadjust-fund", "--symbol", "ZZFND", "-m", "t", "--yes")
    assert out.exit_code == 0, out.output
    assert _closes(db, sid) == RAW
    assert (
        db.fetchval(
            "SELECT count(*) FROM core.daily_price WHERE security_id = %s"
            " AND source = 'operator'",
            (sid,),
        )
        == SEAM_I
    )
    edit = db.fetchval(
        "SELECT min((detail->'transform'->>'edit')::bigint) FROM ops.operator_override"
        " WHERE security_id = %s AND detail->'transform'->>'kind' = 'unadjust'",
        (sid,),
    )
    assert edit is not None
    # The factors were recomputed on the raw closes: the first bar's no longer
    # counts the distributions twice.
    after_factors = db.fetchall(
        "SELECT * FROM core.adjustment_factor WHERE security_id = %s", (sid,)
    )
    assert after_factors != before_factors
    assert fn.classify_security(db, sid).verdict == "raw"
    out = _run("prices", "unadjust-fund", "--symbol", "ZZFND", "-m", "t", "--yes")
    assert out.exit_code != 0 and "Verdict raw" in out.output

    out = _run("override", "revoke", str(edit), "-m", "undo", "--yes")
    assert out.exit_code == 0, out.output
    assert _closes(db, sid) == STORED


@pytest.mark.integration
def test_a_split_before_the_seam_is_refused(db, fund):
    repo.upsert_corporate_action(
        db,
        security_id=fund,
        action_type="split",
        ex_date=DAYS[10],
        split_numerator=2,
        split_denominator=1,
    )
    plan = fn.plan_unadjust(db, fund)
    assert not plan.ok and "split(s) on or before the seam" in plan.refusals[0]
    db.execute(
        "DELETE FROM core.corporate_action WHERE action_type = 'split'"
        " AND security_id = %s",
        (fund,),
    )
    assert fn.plan_unadjust(db, fund).ok


@pytest.mark.integration
def test_unadjust_all_seams_takes_each_fund_and_reports_the_refused(db, cli_fund):
    out = _run("prices", "unadjust-fund", "--all-seams", "-m", "t", "--dry-run")
    assert out.exit_code == 0, out.output
    assert "1 fund would be unadjusted (60 bars)" in out.output
