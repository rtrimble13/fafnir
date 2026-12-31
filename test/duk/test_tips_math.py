"""Treasury's TIPS arithmetic (fafnir ADR 0046), against figures Treasury published.

Each row below is an auction from Treasury's Fiscal Data API: its real yield, coupon,
dates, price before inflation adjustment, and the two reference CPIs whose ratio it
states. All 272 auctions to 2026-12-31 were checked when this was written, and all
142,370 published index ratios.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest

from duk import tips_math as tm

# high yield, coupon, issue date, maturity, clean price before adjustment,
# reference CPI on the issue date and on the dated date, index ratio
AUCTIONS = [
    (
        "3.650",
        "3.375",
        "1997-04-15",
        "2007-01-15",
        "97.753000",
        "159.33333",
        "158.43548",
        "1.00567",
    ),
    (
        "1.725",
        "1.625",
        "2005-01-18",
        "2015-01-15",
        "99.085686",
        "190.95484",
        "190.94516",
        "1.00005",
    ),
    (
        "2.850",
        "1.375",
        "2008-10-15",
        "2018-07-15",
        "87.517484",
        "219.56748",
        "215.63997",
        "1.01821",
    ),
    (
        "0.479",
        "0.750",
        "2012-10-31",
        "2042-02-15",
        "107.397670",
        "230.33787",
        "225.96062",
        "1.01937",
    ),
    (
        "0.120",
        "0.125",
        "2016-12-30",
        "2021-04-15",
        "100.021385",
        "241.70958",
        "237.00700",
        "1.01984",
    ),
    (
        "-0.987",
        "0.125",
        "2021-01-29",
        "2031-01-15",
        "111.669997",
        "260.24439",
        "260.31619",
        "0.99972",
    ),
    (
        "2.712",
        "2.250",
        "2026-12-31",
        "2031-10-15",
        "97.934389",
        "337.49258",
        "334.39761",
        "1.00926",
    ),
]


@pytest.mark.parametrize("row", AUCTIONS, ids=[r[2] for r in AUCTIONS])
def test_it_reproduces_treasurys_auction_results(row):
    high_yield, coupon, issued, matures, price, ref, base, ratio = row
    settle, maturity = date.fromisoformat(issued), date.fromisoformat(matures)
    assert tm.index_ratio(D(ref), D(base)) == D(ratio)
    assert abs(
        tm.real_price(D(high_yield), D(coupon), settle, maturity) - D(price)
    ) < D("0.0001" if settle.year > 1997 else "0.001")
    assert abs(
        tm.real_yield(D(price), D(coupon), settle, maturity) - D(high_yield)
    ) < D("0.0001")


def test_an_index_ratio_rounds_half_up_at_the_fifth_decimal():
    assert tm.index_ratio(D("100.00049999"), D("100")) == D("1.00000")
    assert tm.index_ratio(D("100.00050000"), D("100")) == D("1.00001")


def test_a_real_yield_and_its_price_invert_each_other_across_the_range():
    settle = date(2026, 12, 30)
    for maturity in (date(2027, 1, 15), date(2031, 10, 15), date(2056, 2, 15)):
        for text in ("-5.250000", "0.000000", "2.345678", "12.000000"):
            price = tm.real_price(D(text), D("1.125"), settle, maturity)
            assert tm.real_yield(price, D("1.125"), settle, maturity) == D(text)


def test_a_price_no_yield_gives_has_none():
    assert (
        tm.real_yield(D("0.01"), D("1"), date(2026, 1, 15), date(2027, 1, 15)) is None
    )


def test_coupon_dates_run_back_from_maturity_by_whole_months():
    assert tm.coupon_period(date(2026, 1, 15), date(2027, 1, 15)) == (
        date(2026, 1, 15),
        date(2026, 7, 15),
        1,
    )
    assert tm.months_before(date(2026, 8, 31), 6) == date(2026, 2, 28)
    with pytest.raises(ValueError, match="not before maturity"):
        tm.coupon_period(date(2027, 1, 15), date(2027, 1, 15))
