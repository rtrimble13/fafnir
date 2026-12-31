"""A cash dividend whose ex-date close does not fall by it (#490).

fafnir's adjusted series multiplies the closes before an ex-date by (P0 - D)/P0, so
the ex-date's adjusted return is P1/(P0 - D) - 1. When the price did not fall by the
dividend, that is a gain of about the yield on a day the holder made nothing, and it
is almost always a misdated or spurious dividend: the 1999 phantom distributions
repaired on 2026-12-21 were found by exactly those returns. ``dividend_no_drop``
flags them.

The fixtures are synthetic. The three positives have the shapes of the 1999 rows
(a few prices each, nothing else from production):

* QUIP 1999-05-10 (misdated): a $7.00 special on a $19.25 stock, stored a session
  early. The close rises to 19.375 on the stored date and drops 5.375 the next day.
* JEF 1999-05-12 (a duplicate): Sharadar's $12.00 on a $32.88 stock that closed at
  32.63, eight sessions before FMP's same $12.00, where the close falls 11.31.
* NRT 1999-03-30 (spurious): $2.10 on a $14.13 stock that never went ex.

Needs FAFNIR_TEST_DSN.
"""

from __future__ import annotations

import datetime as dt

import pytest

from fafnir.db import repository as repo
from fafnir.dq import checks
from fafnir.dq import recheck as rc

pytestmark = pytest.mark.integration

CHECK = checks.DIVIDEND_DROP_CHECK
START = dt.date(2024, 1, 2)


def _sessions(n, start=START):
    """``n`` weekdays from ``start``: the fixtures' sessions (no holidays needed)."""
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


DAYS = _sessions(40)
#: The ex-date every fixture uses: 30 sessions of history before it.
EX = DAYS[30]


def _mk(db, symbol, *, asset_type="equity", is_fund=False, is_etf=False):
    repo.ensure_exchange(db, "NASDAQ", "Nasdaq", "US")
    sid = repo.upsert_security(
        db,
        primary_symbol=symbol,
        company_name=f"{symbol} Test",
        asset_type=asset_type,
        exchange_code="NASDAQ",
        is_fund=is_fund,
        is_etf=is_etf,
    )
    repo.upsert_symbol_xref(db, security_id=sid, symbol=symbol)
    return sid


def _bars(db, sid, closes):
    repo.upsert_daily_prices(
        db,
        [
            {
                "security_id": sid,
                "trade_date": d,
                "open": c,
                "high": c,
                "low": c,
                "close": c,
                "volume": 100_000,
            }
            for d, c in closes.items()
        ],
    )


def _history(level, noise, *, after=(), days=DAYS, ex=EX):
    """Closes up to the session before ``ex`` wobbling by ``noise`` a day around
    ``level`` (+noise, -noise, ...: every return is about ``noise`` in size), then
    ``after``: the closes from ``ex`` on, one a session."""
    closes, c = {}, level
    before = [d for d in days if d < ex]
    for i, d in enumerate(before):
        c = level * (1 + noise) if i % 2 else level
        closes[d] = round(c, 4)
    # The prior close is exactly ``level``, whatever the parity left it at.
    closes[before[-1]] = level
    for d, c in zip([d for d in days if d >= ex], after):
        closes[d] = c
    return closes


def _dividend(db, sid, day, amount, source="fmp"):
    repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="dividend",
        ex_date=day,
        dividend_amount=amount,
        source=source,
    )


def _split(db, sid, day, num, den):
    repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="split",
        ex_date=day,
        split_numerator=num,
        split_denominator=den,
    )


def _flags(db, sid=None, *, state="open"):
    where = {"open": "resolved_at IS NULL", "all": "TRUE"}[state]
    return db.fetchall(
        f"""
        SELECT dq_flag_id, security_id, table_name, record_key, severity, detail
          FROM ops.data_quality_flag
         WHERE check_name = %s AND {where}
           AND (%s::bigint IS NULL OR security_id = %s::bigint)
         ORDER BY dq_flag_id
        """,
        (CHECK, sid, sid),
    )


def _run(db, market_id=None):
    return checks.check_dividend_no_drop(db, market_id)


def _market(db, closes):
    """SPY, an ETF (so never judged itself), with these closes."""
    sid = _mk(db, "SPY", asset_type="etf", is_etf=True)
    _bars(db, sid, closes)
    return sid


def _quip(db):
    """QUIP's shape: $7.00 stored on 05-10, the close drops 5.375 on 05-11."""
    sid = _mk(db, "QUIP")
    _bars(db, sid, _history(19.25, 0.01, after=(19.375, 14.00, 14.062, 14.25)))
    _dividend(db, sid, EX, 7.00, source="sharadar")
    return sid


# ---------------------------------------------------------------------------
# The positives: the 1999 shapes
# ---------------------------------------------------------------------------


def test_quip_shape_a_dividend_stored_a_session_early_is_flagged(db):
    sid = _quip(db)
    assert _run(db) == 1
    (flag,) = _flags(db, sid)
    assert flag["table_name"] == "core.corporate_action"
    assert flag["record_key"] == {"ex_date": str(EX)}
    assert flag["severity"] == "warn"
    d = flag["detail"]
    assert d["dividend"] == 7.0 and d["source"] == "sharadar"
    assert d["prior_close"] == 19.25 and d["ex_close"] == 19.375
    assert d["prior_date"] == str(DAYS[29]) and d["ex_close_date"] == str(EX)
    assert d["drop_share"] == pytest.approx(-0.0179, abs=1e-4)
    assert d["expected_close"] == pytest.approx(12.25)
    assert d["yield"] == pytest.approx(7 / 19.25, abs=1e-6)
    assert d["noise_returns"] == 20
    assert d["market_move"] is None  # no market security named
    assert "split_price_factor" not in d
    assert isinstance(d["corporate_action_id"], int)


def test_quip_shape_redated_to_the_drop_is_not_flagged_and_recheck_closes(db):
    sid = _quip(db)
    _run(db)
    # The repair: the dividend moves to the session the close fell on (redate).
    db.execute(
        "UPDATE core.corporate_action SET ex_date = %s"
        " WHERE security_id = %s AND action_type = 'dividend'",
        (DAYS[31], sid),
    )
    # The old ex-date's flag no longer holds; the new date's drop is 0.77 of it,
    # and its adjusted return 14.00 / (19.375 - 7.00) - 1 = +13.1% (CRSP's +8.4%).
    (result,) = rc.recheck(db, checks=[CHECK], market="")
    assert result.open_flags == 1 and result.stale == 1
    repo.resolve_dq_flags(
        db, repo.DqFilter(flag_ids=tuple(result.stale_flag_ids)), note="redated"
    )
    assert _run(db) == 0
    assert _flags(db, sid) == []


def test_jef_shape_the_duplicate_without_a_drop_is_flagged_not_the_real_one(db):
    sid = _mk(db, "JEF")
    real = DAYS[38]
    closes = _history(
        32.88, 0.008, after=(32.63, 32.31, 31.94, 31.75, 31.81, 31.94, 32.13, 32.06)
    )
    closes[real] = 20.75  # FMP's 12.00, where the close falls 11.31
    closes[DAYS[39]] = 20.69
    _bars(db, sid, closes)
    _dividend(db, sid, EX, 12.00, source="sharadar")
    _dividend(db, sid, real, 12.00, source="fmp")
    _run(db)
    flags = _flags(db, sid)
    assert [f["record_key"] for f in flags] == [{"ex_date": str(EX)}]
    assert flags[0]["detail"]["source"] == "sharadar"


def test_nrt_shape_a_dividend_that_never_went_ex_is_flagged(db):
    sid = _mk(db, "NRT")
    _bars(db, sid, _history(14.13, 0.012, after=(14.13, 13.38, 13.69)))
    _dividend(db, sid, EX, 2.10, source="sharadar")
    assert _run(db) == 1
    (flag,) = _flags(db, sid)
    assert flag["detail"]["drop_share"] == 0.0
    assert flag["detail"]["yield"] == pytest.approx(0.1486, abs=1e-4)


# ---------------------------------------------------------------------------
# The negatives
# ---------------------------------------------------------------------------


def test_a_real_special_with_a_clean_drop_is_not_flagged(db):
    sid = _mk(db, "SPCL")
    # $5 on $50: the close opens ex at 45.20, 96% of the dividend.
    _bars(db, sid, _history(50.0, 0.01, after=(45.20, 45.40, 45.10)))
    _dividend(db, sid, EX, 5.00)
    assert _run(db) == 0
    assert _flags(db) == []


def test_a_drop_the_market_explains_away_is_judged_net_of_the_market(db):
    # $2 on $40 (5%), and the close does not move: but the market rose 6% that
    # session, so the stock fell 6% against it -- more than the dividend.
    spy_closes = {d: 100.0 for d in DAYS}
    spy_closes[EX] = 106.0
    spy = _market(db, spy_closes)
    sid = _mk(db, "MKT")
    _bars(db, sid, _history(40.0, 0.004, after=(40.0, 40.1)))
    _dividend(db, sid, EX, 2.00)
    assert _run(db, spy) == 0
    # Without the market the same close is a dividend that never went ex.
    assert _run(db, None) == 1
    (flag,) = _flags(db, sid)
    assert flag["detail"]["market_move"] is None


def test_the_market_move_is_in_the_detail_when_there_is_one(db):
    spy_closes = {d: 100.0 for d in DAYS}
    spy_closes[EX] = 101.0
    spy = _market(db, spy_closes)
    sid = _quip(db)
    assert checks.market_security_id(db, "SPY") == spy
    assert _run(db, spy) == 1
    (flag,) = _flags(db, sid)
    assert flag["detail"]["market_move"] == pytest.approx(0.01)
    # 19.25 x 1.01 - 7.00
    assert flag["detail"]["expected_close"] == pytest.approx(12.4425)


def test_funds_and_etfs_are_skipped(db):
    for symbol, kw in (
        ("FUNDX", {"asset_type": "fund", "is_fund": True}),
        # FMP's 1999 mutual funds: is_fund on an 'equity' row.
        ("FBALX", {"is_fund": True}),
        ("ETFX", {"asset_type": "etf", "is_etf": True}),
    ):
        sid = _mk(db, symbol, **kw)
        _bars(db, sid, _history(20.0, 0.005, after=(20.0, 20.0)))
        _dividend(db, sid, EX, 3.00)
    assert _run(db) == 0
    assert _flags(db) == []


def test_a_small_dividend_is_not_judged_however_quiet_the_stock(db):
    sid = _mk(db, "QUIET")
    # 2% with no drop, on a stock moving 0.1% a day: below the 3% floor.
    _bars(db, sid, _history(50.0, 0.001, after=(50.0, 50.0)))
    _dividend(db, sid, EX, 1.00)
    assert 1.00 / 50.0 < checks.DIVIDEND_DROP_MIN_YIELD
    assert _run(db) == 0
    # At the floor the same stock is judged.
    _dividend(db, sid, EX, 1.60)
    assert _run(db) == 1


def test_a_dividend_inside_the_stocks_own_noise_is_not_judged(db):
    sid = _mk(db, "WILD")
    # 10% with no drop, on a stock moving 4% a day: 10% is under 6 x its noise.
    _bars(db, sid, _history(10.0, 0.04, after=(10.0, 10.2)))
    _dividend(db, sid, EX, 1.00)
    assert _run(db) == 0


def test_a_flat_series_is_judged_from_the_floor(db):
    # Closes that never move (a stale series: AIJ's or HWG's in 1999) have no
    # noise to measure; the 3% floor alone decides.
    sid = _mk(db, "FLAT")
    _bars(db, sid, _history(25.0, 0.0, after=(25.0, 25.0)))
    _dividend(db, sid, EX, 5.00)
    assert _run(db) == 1


def _carried(db, sid, closes):
    """Zero-volume bars: a vendor's carry of the last trade's close."""
    repo.upsert_daily_prices(
        db,
        [
            {
                "security_id": sid,
                "trade_date": d,
                "open": c,
                "high": c,
                "low": c,
                "close": c,
                "volume": 0,
            }
            for d, c in closes.items()
        ],
    )


def test_a_carried_ex_close_is_read_from_the_next_traded_bar(db):
    # The ex-date bar is a zero-volume carry of the prior close; the first trade
    # after it shows the whole $5.00 drop. Judged on that trade: not flagged.
    sid = _mk(db, "CARRY")
    _bars(db, sid, _history(20.0, 0.001, after=(20.0, 15.0, 15.1)))
    _carried(db, sid, {EX: 20.0})
    _dividend(db, sid, EX, 5.00)
    assert _run(db) == 0
    # Without the trade (the next bar carried too) the stale close would be read;
    # with it traded and no drop, it is flagged on the traded bar's date.
    _bars(db, sid, {DAYS[31]: 20.0})
    assert _run(db) == 1
    (flag,) = _flags(db, sid)
    assert flag["detail"]["ex_close_date"] == DAYS[31].isoformat()


def test_no_traded_bar_near_the_ex_date_is_not_judged(db):
    # Every bar in the window after the ex-date is a carry: nothing traded, so
    # nothing can say whether the dividend went ex.
    sid = _mk(db, "HALTED")
    _bars(db, sid, _history(20.0, 0.001))
    _carried(db, sid, {d: 20.0 for d in DAYS[30:40]})
    _dividend(db, sid, EX, 5.00)
    assert _run(db) == 0


def test_a_split_on_the_ex_date_is_part_of_the_expected_close(db):
    # WTS's shape (1999-10-19, the CIRCOR spin): a dividend of 38.8% of the price
    # and a split row on the same date whose price factor offsets it, so the close
    # does not move and the total return is right. Not flagged.
    sid = _mk(db, "WTS")
    _bars(db, sid, _history(13.70, 0.01, after=(13.70, 13.65)))
    _dividend(db, sid, EX, 5.3151)
    # den/num = 1 + D/P: the price factor of the split row.
    _split(db, sid, EX, 10000, 13880)
    assert _run(db) == 0
    # Without the split row the same close is a dividend that never went ex.
    db.execute(
        "DELETE FROM core.corporate_action WHERE security_id = %s"
        " AND action_type = 'split'",
        (sid,),
    )
    assert _run(db) == 1


def test_a_new_listing_without_enough_history_is_not_judged(db):
    sid = _mk(db, "NEWCO")
    closes = _history(20.0, 0.005, after=(20.0, 20.0))
    before = [d for d in sorted(closes) if d < EX]
    # As many bars before the ex-date as the returns it needs: one return short.
    keep = before[-checks.DIVIDEND_DROP_MIN_RETURNS :] + [d for d in closes if d >= EX]
    _bars(db, sid, {d: closes[d] for d in keep})
    _dividend(db, sid, EX, 4.00)
    assert _run(db) == 0
    # One more bar and it is judged.
    _bars(db, sid, {before[-checks.DIVIDEND_DROP_MIN_RETURNS - 1]: 20.0})
    assert _run(db) == 1


def test_no_bar_near_the_ex_date_is_not_judged(db):
    sid = _mk(db, "HALT")
    closes = _history(20.0, 0.005)
    _bars(db, sid, closes)
    _dividend(db, sid, EX, 4.00)
    # No bar on or within the window after the ex-date (a halt, or not loaded yet).
    assert _run(db) == 0


# ---------------------------------------------------------------------------
# Once per action
# ---------------------------------------------------------------------------


def test_one_flag_per_action_across_reruns(db):
    sid = _quip(db)
    nrt = _mk(db, "NRT")
    _bars(db, nrt, _history(14.13, 0.012, after=(14.13, 13.38)))
    _dividend(db, nrt, EX, 2.10)
    assert _run(db) == 2
    assert _run(db) == 0
    assert len(_flags(db)) == 2
    # Through run_all too, which resolves the market itself.
    out = checks.run_all(db)
    assert out[CHECK] == 0
    assert len(_flags(db)) == 2

    # A resolve frees the slot: still true, so it is written again, once.
    (quip,) = _flags(db, sid)
    repo.resolve_dq_flags(db, repo.DqFilter(flag_ids=(quip["dq_flag_id"],)), note="x")
    assert _run(db) == 1
    assert _run(db) == 0
    # An acceptance is final: never written again.
    (quip,) = _flags(db, sid)
    repo.accept_dq_flags(
        db,
        repo.DqFilter(flag_ids=(quip["dq_flag_id"],)),
        note="real distribution; the filing dates it here",
        accepted_by="test",
    )
    assert _run(db) == 0
    assert len(_flags(db, sid, state="all")) == 2
    assert _flags(db, sid) == []


def test_recheck_keeps_a_flag_whose_condition_holds(db):
    _quip(db)
    _run(db)
    (result,) = rc.recheck(db, checks=[CHECK], market="")
    assert result.open_flags == 1 and result.stale == 0


def test_recheck_closes_a_deleted_dividends_flag(db):
    sid = _quip(db)
    _run(db)
    db.execute("DELETE FROM core.corporate_action WHERE security_id = %s", (sid,))
    (result,) = rc.recheck(db, checks=[CHECK], market="")
    assert result.stale == 1


def test_run_all_can_leave_it_out(db, monkeypatch):
    def refuse(_db, _market):
        raise AssertionError("the dividend check ran")

    monkeypatch.setattr(checks, "ACTION_CHECKS", {CHECK: refuse})
    out = checks.run_all(db, include_actions=False)
    assert out[CHECK] == 0
    last = (checks.CAP_CHECKS, checks.SHORT_INTEREST_CHECKS, checks.TIPS_CHECKS)
    assert list(out)[-1 - sum(map(len, last))] == CHECK


def test_an_empty_market_names_none(db):
    _market(db, {d: 100.0 for d in DAYS})
    assert checks.market_security_id(db, "") is None
    assert checks.market_security_id(db, "NOSUCH") is None
    assert checks.market_security_id(db) == checks.market_security_id(db, "SPY")
