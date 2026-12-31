"""A market cap that moves with no matching return (``market_cap_jump``, #515).

mart.fn_daily_market_cap is the raw close x the shares in force x SF1's share
factor. Between two sessions it moves with the price, and also on the days another
input changes. A wrong input shows as a jump the total return does not explain:
Time Warner's 80,000,000,001 shares, known from 2004-03-15, made its cap about 18
times too large until the next filing on 2004-05-07. The fixtures have that shape,
with synthetic prices and counts.

Needs FAFNIR_TEST_DSN.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from decimal import Decimal

import pytest

from fafnir.db import repository as repo
from fafnir.dq import checks
from fafnir.dq import recheck as rc
from fafnir.ingest import adjustments
from fafnir.ingest import fundamentals_map as fm

pytestmark = pytest.mark.integration

CHECK = checks.MARKET_CAP_JUMP_CHECK
HASH = hashlib.sha256(b"synthetic").hexdigest()
T0 = dt.datetime(2026, 1, 5, 12, tzinfo=dt.timezone.utc)


def _sessions(n, start=dt.date(2024, 1, 2)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


DAYS = _sessions(30)
#: The day the wrong count becomes known, and the day the next filing replaces it.
BAD, GOOD = DAYS[20], DAYS[25]
AS_OF = DAYS[26]


def _security(db, symbol):
    repo.ensure_exchange(db, "NASDAQ", "NASDAQ", "US")
    sid = repo.upsert_security(
        db,
        primary_symbol=symbol,
        company_name=f"{symbol} Inc",
        exchange_code="NASDAQ",
        source="sharadar",
    )
    repo.upsert_symbol_xref(db, security_id=sid, symbol=symbol)
    return sid


def _bars(db, sid, close=100.0, days=DAYS, split_on=None, ratio=1):
    rows = []
    for d in days:
        c = close / ratio if split_on is not None and d >= split_on else close
        p = Decimal(str(c))
        rows.append(
            {
                "security_id": sid,
                "trade_date": d,
                "open": p,
                "high": p,
                "low": p,
                "close": p,
                "volume": 1000,
            }
        )
    repo.upsert_daily_prices(db, rows, source="sharadar")


def _balance(db, sid, fiscal, known_from, shares, *, version=1, superseded=None):
    row = {
        "security_id": sid,
        "vendor_key": "900420",
        "period_type": "quarter",
        "fiscal_date": fiscal,
        "calendar_date": fiscal,
        "fiscal_year": fiscal.year,
        "fiscal_period": "Q4",
        "version_no": version,
        "known_from": known_from,
        "known_to": None,
        "knowledge_source": "filed" if version == 1 else "observed",
        "filing_date": known_from if version == 1 else None,
        "loaded_at": T0,
        "superseded_at": superseded,
        "reported_currency": "USD",
        "content_hash": HASH,
        "shares_outstanding": shares,
    }
    cols = list(row)
    db.execute(
        f"INSERT INTO {fm.TABLES['balance_sheet']} ({', '.join(cols)}) "
        f"VALUES ({', '.join(['%s'] * len(cols))})",
        [row[c] for c in cols],
    )


def _flags(db):
    return db.fetchall(
        "SELECT security_id, record_key, severity, detail FROM ops.data_quality_flag "
        "WHERE check_name = %s AND resolved_at IS NULL ORDER BY record_key->>'trade_date'",
        (CHECK,),
    )


def _wrong_count(db, symbol="TWX", shares=20_000_000, wrong=360_000_000):
    """A $2bn company ($100 x 20M shares) whose count is filed 18x too large on
    BAD and correct again on GOOD."""
    sid = _security(db, symbol)
    _bars(db, sid)
    _balance(db, sid, dt.date(2023, 9, 30), dt.date(2023, 11, 1), shares)
    _balance(db, sid, dt.date(2023, 12, 31), BAD, wrong)
    _balance(db, sid, dt.date(2024, 1, 31), GOOD, shares)
    return sid


def test_a_wrong_count_is_flagged_where_it_begins_and_where_it_ends(db):
    sid = _wrong_count(db)
    assert checks.check_market_cap_jump(db, AS_OF) == 2
    flags = _flags(db)
    assert [f["record_key"]["trade_date"] for f in flags] == [str(BAD), str(GOOD)]
    assert {f["security_id"] for f in flags} == {sid}
    assert {f["severity"] for f in flags} == {"warn"}
    up, down = (f["detail"] for f in flags)
    assert up["unexplained"] == pytest.approx(18.0)
    assert down["unexplained"] == pytest.approx(1 / 18, rel=1e-3)
    assert up["shares"] == 360_000_000 and up["prev_shares"] == 20_000_000
    assert up["known_from"] == str(BAD) and up["total_return"] == 0
    # Once per open condition.
    assert checks.check_market_cap_jump(db, AS_OF) == 0


def test_a_real_split_with_its_count_is_not_a_jump(db):
    sid = _security(db, "SPLT")
    _bars(db, sid, close=100.0, split_on=BAD, ratio=4)
    _balance(db, sid, dt.date(2023, 9, 30), dt.date(2023, 11, 1), 20_000_000)
    repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="split",
        ex_date=BAD,
        split_numerator=4,
        split_denominator=1,
        source="sharadar",
    )
    adjustments.compute_for_security(db, sid)
    assert checks.check_market_cap_jump(db, AS_OF) == 0


def test_a_real_issue_of_shares_under_the_factor_is_not_a_jump(db):
    """A count up by half on a filing (a merger paid partly in stock) moves the
    cap by x1.5 with a flat price: under MARKET_CAP_JUMP_FACTOR."""
    sid = _security(db, "ISSU")
    _bars(db, sid)
    _balance(db, sid, dt.date(2023, 9, 30), dt.date(2023, 11, 1), 20_000_000)
    _balance(db, sid, dt.date(2023, 12, 31), BAD, 30_000_000)
    assert checks.check_market_cap_jump(db, AS_OF) == 0


def test_a_small_company_is_not_judged(db):
    """Under MARKET_CAP_JUMP_MIN_CAP on both sides: a micro-cap's dilution."""
    _wrong_count(db, "TINY", shares=200_000, wrong=3_600_000)
    assert checks.check_market_cap_jump(db, AS_OF) == 0


def test_a_cap_shrunk_from_a_large_one_is_caught_on_the_way_down(db):
    """A wrong count that makes a $2bn company look like $20m."""
    sid = _security(db, "SHRK")
    _bars(db, sid)
    _balance(db, sid, dt.date(2023, 9, 30), dt.date(2023, 11, 1), 20_000_000)
    _balance(db, sid, dt.date(2023, 12, 31), BAD, 200_000)
    assert checks.check_market_cap_jump(db, AS_OF) == 1
    (flag,) = _flags(db)
    assert flag["security_id"] == sid
    assert flag["detail"]["unexplained"] == pytest.approx(0.01)


def test_only_the_window_is_judged(db):
    _wrong_count(db)
    # A window ending before BAD sees neither day.
    assert checks.check_market_cap_jump(db, DAYS[15]) == 0
    # A window ending 9 days after GOOD starts the day before it: GOOD alone.
    late = GOOD + dt.timedelta(days=checks.MARKET_CAP_JUMP_WINDOW_DAYS - 1)
    assert checks.check_market_cap_jump(db, late) == 1
    assert [f["record_key"]["trade_date"] for f in _flags(db)] == [str(GOOD)]


def test_no_recent_bar_judges_nothing(db):
    _wrong_count(db)
    # The fixtures' bars are in 2024: the default window (the last 30 days) is
    # empty, and nothing is read.
    assert checks.market_cap_jump_window(db) is None
    assert checks.check_market_cap_jump(db) == 0


def test_recheck_closes_a_jump_whose_count_was_repaired(db):
    sid = _wrong_count(db)
    checks.check_market_cap_jump(db, AS_OF)
    (res,) = rc.recheck(db, checks=[CHECK])
    assert res.open_flags == 2 and res.stale_flag_ids == []
    # The wrong version is superseded by a corrected one (as a vendor fix would).
    db.execute(
        f"UPDATE {fm.TABLES['balance_sheet']} SET superseded_at = %s "
        "WHERE security_id = %s AND known_from = %s",
        (T0, sid, BAD),
    )
    _balance(db, sid, dt.date(2023, 12, 31), BAD, 20_000_000, version=2)
    (res,) = rc.recheck(db, checks=[CHECK])
    assert len(res.stale_flag_ids) == 2


def test_run_all_ends_with_the_market_cap_check_short_interest_then_tips(db):
    out = checks.run_all(db, market_cap_as_of=AS_OF)
    last = [*checks.CAP_CHECKS, *checks.SHORT_INTEREST_CHECKS, *checks.TIPS_CHECKS]
    assert list(out)[-len(last) :] == last
    assert checks.run_all(db, include_market_cap=False)[CHECK] == 0
