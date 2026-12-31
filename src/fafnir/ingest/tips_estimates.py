"""
An estimated price for every TIPS on every business day (ADR 0046).

No free source publishes each issue's daily price to automated readers, so
``fafnir ingest tips-estimates`` infers one: the issue's real coupons and principal,
discounted on the Federal Reserve Board's fitted real yield curve
(``fafnir.sources.fedcurve``). It is what a TIPS on the curve would cost, NOT a quote
for this one: it says nothing about whether an issue is rich or cheap, and fitting a
curve to it returns the Fed's.

Two methods, stored with every estimate:

``curve``
    The Fed's curve for that very day.
``curve_shifted``
    For the days the Fed has not posted yet (it posts about weekly): the last posted
    curve, moved by what Treasury's own daily real yields (FRED's DFII5, 7, 10, 20
    and 30, from the indicator registry) moved since, interpolated by maturity and
    flat outside 5 to 30 years. Replaced by ``curve`` when the Fed posts the day.

NOTHING STORED IS REWRITTEN. An estimate that comes out differently later (the Fed
posted the day, or revised its fit) is a new row under the day it was learnt
(``known_on``), so a read as of a date returns what that date knew. The first load
writes twenty-seven years at once: those rows take the day the Fed's schedule would
have posted them, and say so (``known_on_source = estimated``).

The arithmetic is binary floating point, unlike the rest of the TIPS code: the curve
is a statistical fit, and the price is rounded to four decimals before it is stored.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Callable, Iterator, Optional, Sequence

from duk.tips_math import coupon_period, months_before
from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.ingest.rates import eastern_today
from fafnir.ingest.runlog import RunLog
from fafnir.logging_config import get_logger
from fafnir.sources.fedcurve import CurveDay, FedCurveClient

logger = get_logger("ingest.tips_estimates")

SOURCE = "fedcurve"
ENDPOINT = "tips-estimates"

#: Treasury's daily real yields, by maturity in years.
REAL_YIELDS = {5: "DFII5", 7: "DFII7", 10: "DFII10", 20: "DFII20", 30: "DFII30"}
#: A curve this old is not moved any further: the estimates stop, and tips_stale says so.
MAX_SHIFT_DAYS = 30
#: Every run computes these last days again, so an issue or a real yield that arrived
#: late is filled in.
RECENT_DAYS = 45

Curve = Callable[[float], float]


@dataclass
class EstimatesResult:
    dry_run: bool
    curve_days: int = 0
    new_curve_days: int = 0
    curve_last: Optional[date] = None
    estimates: int = 0
    new_estimates: int = 0
    last_day: Optional[date] = None
    #: Why no day after ``curve_last`` was estimated, when none was.
    note: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            k: v.isoformat() if isinstance(v, date) else v
            for k, v in self.__dict__.items()
        }


def posted_on(curve_date: date) -> date:
    """The day the Fed's schedule posts a day's curve: the Tuesday of the next week."""
    return curve_date + timedelta(days=9 - curve_date.isoweekday())


def zero_curve(day: CurveDay) -> Curve:
    """The fitted zero-coupon real yield at ``t`` years, continuously compounded, in
    percent."""
    b0, b1, b2, t1 = (float(v) for v in (day.beta0, day.beta1, day.beta2, day.tau1))
    b3 = None if day.beta3 is None else float(day.beta3)
    t2 = None if day.tau2 is None else float(day.tau2)

    def at(t: float) -> float:
        x = t / t1
        e = math.exp(-x)
        a = -math.expm1(-x) / x
        y = b0 + b1 * a + b2 * (a - e)
        if b3 is not None:
            x = t / t2
            y += b3 * (-math.expm1(-x) / x - math.exp(-x))
        return y

    return at


def shifted(curve: Curve, moves: dict[int, float]) -> Curve:
    """``curve`` plus the moves at these maturities, linear between them and flat
    beyond the first and last."""
    knots = sorted(moves)

    def at(t: float) -> float:
        i = bisect_right(knots, t)
        if i == 0:
            move = moves[knots[0]]
        elif i == len(knots):
            move = moves[knots[-1]]
        else:
            lo, hi = knots[i - 1], knots[i]
            move = moves[lo] + (moves[hi] - moves[lo]) * (t - lo) / (hi - lo)
        return curve(t) + move

    return at


def discounter(curve: Curve, day: date) -> Callable[[date], float]:
    """What one real dollar on a date is worth on ``day``. Issues share their coupon
    dates, so each is worked out once."""
    known: dict[date, float] = {}

    def at(when: date) -> float:
        if when not in known:
            t = (when - day).days / 365.25
            known[when] = math.exp(-curve(t) * t / 100)
        return known[when]

    return at


def price(
    worth: Callable[[date], float], coupon_pct: Decimal, day: date, maturity: date
) -> Decimal:
    """The clean price per 100 of par, before inflation adjustment, on ``day``."""
    prev, nxt, full = coupon_period(day, maturity)
    coupon = float(coupon_pct) / 2
    total = 100 * worth(maturity)
    for k in range(full + 1):
        total += coupon * worth(months_before(maturity, 6 * k))
    accrued = coupon * (day - prev).days / (nxt - prev).days
    return Decimal(f"{total - accrued:.4f}")


def _days(
    curves: Sequence[CurveDay],
    since: Optional[date],
    yields: dict[date, dict[int, Decimal]],
    result: EstimatesResult,
) -> Iterator[tuple[date, str, date, Curve]]:
    """Each day to estimate from ``since``: the day, the method, the curve's own day
    and the curve."""
    for c in curves:
        if since is None or c.curve_date >= since:
            yield c.curve_date, "curve", c.curve_date, zero_curve(c)
    last = curves[-1]
    base = yields.get(last.curve_date)
    if base is None:
        result.note = (
            f"no day after {last.curve_date}: {', '.join(REAL_YIELDS.values())} are "
            "not all held for that day (`fafnir indicators sync`, then their load)"
        )
        return
    limit = last.curve_date + timedelta(days=MAX_SHIFT_DAYS)
    for day in sorted(d for d in yields if last.curve_date < d <= limit):
        moves = {m: float(yields[day][m] - base[m]) for m in base}
        yield day, "curve_shifted", last.curve_date, shifted(zero_curve(last), moves)


class _DryRun(Exception):
    """Ends a dry run's transaction, so everything it did is rolled back."""


def load_estimates(
    db: Database,
    client: FedCurveClient,
    *,
    backfill: bool = False,
    dry_run: bool = False,
    today: Optional[date] = None,
) -> EstimatesResult:
    """Store the Fed's new curve days and the estimates that are new or now differ.

    Every run computes the last ``RECENT_DAYS`` days, and any older day whose curve
    is new or revised; ``backfill`` computes every day. A table that holds none is
    loaded whole. A dry run writes nothing.
    """
    today = today or eastern_today()
    result = EstimatesResult(dry_run)
    curves = client.curve()
    result.curve_days, result.curve_last = len(curves), curves[-1].curve_date
    issues = [
        (cusip, t["coupon_pct"], t["original_issue_date"], t["maturity_date"])
        for cusip, t in repo.tips_terms(db).items()
    ]
    if not issues:
        raise ValueError("no TIPS are loaded yet: run `fafnir ingest tips` first")
    first_load = not repo.tips_estimates_exist(db)

    def known(curve_date: date) -> tuple[date, str]:
        if first_load:
            return min(posted_on(curve_date), today), "estimated"
        return today, "observed"

    def work(run_id: Optional[int]) -> None:
        changed = repo.write_tips_real_curve(
            db,
            [(c, *known(c.curve_date)) for c in curves],
            source=SOURCE,
            ingestion_run_id=run_id,
        )
        result.new_curve_days = len(changed)
        since: Optional[date] = None
        if not (backfill or first_load):
            since = min([today - timedelta(days=RECENT_DAYS), *changed])
        yields = repo.real_yields_since(db, REAL_YIELDS, curves[-1].curve_date)

        def rows() -> Iterator[tuple]:
            for day, method, curve_date, curve in _days(curves, since, yields, result):
                worth = discounter(curve, day)
                stamp = known(curve_date) if method == "curve" else (today, "observed")
                result.last_day = day
                for cusip, coupon, issued, maturity in issues:
                    if issued <= day < maturity:
                        result.estimates += 1
                        yield (
                            cusip,
                            day,
                            *stamp,
                            price(worth, coupon, day, maturity),
                            method,
                            curve_date,
                        )

        result.new_estimates = repo.write_tips_price_estimates(
            db, rows(), ingestion_run_id=run_id
        )

    if dry_run:
        try:
            with db.transaction():
                work(None)
                raise _DryRun
        except _DryRun:
            return result
    with RunLog(db, SOURCE, ENDPOINT, params={"backfill": backfill}) as run:
        with db.transaction():
            work(run.run_id)
        run.rows_inserted = result.new_curve_days + result.new_estimates
        run.bytes_downloaded = client.bytes_downloaded
        run.params.update(result.as_dict())
        if result.last_day is not None:
            repo.set_watermark(db, SOURCE, ENDPOINT, result.last_day)
    return result
