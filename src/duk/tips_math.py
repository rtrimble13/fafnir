"""
Treasury's arithmetic for inflation-protected securities (TIPS), in ``Decimal``.

Two rules, both from 31 CFR part 356, Appendix B, and both checked against
Treasury's own published figures (fafnir ADR 0046):

- :func:`index_ratio`: the reference CPI on a date over the reference CPI on the
  issue's original dated date, cut to six decimals and rounded to five. It
  reproduces every index ratio Treasury publishes.
- :func:`real_yield`: the real yield that prices an issue at a clean price quoted
  before inflation adjustment, as Treasury quotes it at auction: semi-annual
  compounding, simple interest over the part period to the next coupon, actual
  days over the actual days in the period. A market screen that compounds over the
  part period ("street convention") shows a slightly different figure, most of all
  close to maturity.

Nothing here reads a database or a clock.
"""

from __future__ import annotations

import calendar
from datetime import date
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, localcontext
from typing import Optional

#: Decimals of a real yield, in percent.
YIELD_QUANTUM = Decimal("0.000001")
_PRECISION = 34


def index_ratio(ref_cpi: Decimal, ref_cpi_dated_date: Decimal) -> Decimal:
    """Treasury's index ratio: cut to six decimals, then rounded to five."""
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        cut = (ref_cpi / ref_cpi_dated_date).quantize(
            Decimal("0.000001"), rounding=ROUND_DOWN
        )
        return cut.quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP)


def months_before(day: date, months: int) -> date:
    """The same day of the month ``months`` earlier, or that month's last day."""
    year, month = divmod(day.year * 12 + day.month - 1 - months, 12)
    last = calendar.monthrange(year, month + 1)[1]
    return date(year, month + 1, min(day.day, last))


def coupon_period(settlement: date, maturity: date) -> tuple[date, date, int]:
    """The coupon dates either side of ``settlement`` (the earlier one may be the
    settlement date itself) and how many full periods follow the later one."""
    if settlement >= maturity:
        raise ValueError(f"settlement {settlement} is not before maturity {maturity}")
    full = 0
    nxt = maturity
    while True:
        prev = months_before(maturity, 6 * (full + 1))
        if prev <= settlement:
            return prev, nxt, full
        nxt = prev
        full += 1


def _pricer(coupon_pct, settlement: date, maturity: date, number=Decimal):
    """Clean price per 100 as a function of the real yield, in ``number`` arithmetic."""
    prev, nxt, full = coupon_period(settlement, maturity)
    part = number((nxt - settlement).days) / number((nxt - prev).days)
    coupon = number(coupon_pct) / 2

    def price(real_yield_pct):
        half = real_yield_pct / 200
        v = 1 / (1 + half)
        annuity = number(full) if half == 0 else (1 - v**full) / half
        worth = coupon + coupon * annuity + 100 * v**full
        return worth / (1 + part * half) - (1 - part) * coupon

    return price


def real_price(
    real_yield_pct: Decimal, coupon_pct: Decimal, settlement: date, maturity: date
) -> Decimal:
    """The clean price per 100 of par, before inflation adjustment, at a real yield
    (both rates in percent a year)."""
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        return _pricer(coupon_pct, settlement, maturity)(real_yield_pct)


def _halve(price, target, low, high, width):
    """The yield at which ``price`` is ``target``: it falls as the yield rises, so
    halving the interval always closes on the one root."""
    while high - low > width:
        mid = (low + high) / 2
        if price(mid) > target:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def real_yield(
    price: Decimal, coupon_pct: Decimal, settlement: date, maturity: date
) -> Optional[Decimal]:
    """The real yield, in percent a year, at a clean price per 100 before inflation
    adjustment; None when no yield between -50% and 200% gives that price."""
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        exact = _pricer(coupon_pct, settlement, maturity)
        low, high = Decimal(-50), Decimal(200)
        if not exact(high) <= price <= exact(low):
            return None
        # Binary arithmetic finds where to look; the answer is worked out in Decimal.
        near = Decimal(
            _halve(
                _pricer(coupon_pct, settlement, maturity, float),
                float(price),
                -50.0,
                200.0,
                1e-7,
            )
        )
        below, above = near - YIELD_QUANTUM, near + YIELD_QUANTUM
        if exact(above) <= price <= exact(below):
            low, high = below, above
        found = _halve(exact, price, low, high, YIELD_QUANTUM / 100)
        return found.quantize(YIELD_QUANTUM, rounding=ROUND_HALF_UP)
