"""
Mutual-fund NAV histories stored distribution-adjusted before a seam (#381):
`fafnir prices fund-seams` finds them, `fafnir prices unadjust-fund` repairs them.

THE DEFECT. For about one fund in ten fed by FMP, ``core.daily_price.close`` before
some date is FMP's *distribution-adjusted* NAV, and from that date on it is the raw
NAV. ``fafnir adjust`` then applies the fund's distributions to bars that already
reflect them, so the adjusted series counts every distribution before the seam
twice, and the raw series understates the NAV before it (CGOAX, 2016-03-31: 7.755337
stored against a raw NAV of 15.68). The seam differs by fund. Funds have been frozen
since FMP was switched off (2026-11-07), so the repair is a one-time rebuild.

HOW A SEAM IS FOUND. Two signs, from the stored bars alone:

* **The decimals.** A raw NAV is published in cents; FMP's adjusted values carry six
  decimals. The seam is the first bar after the last one that is not a whole number
  of cents (:data:`CENT_TOLERANCE` allows for cents that went through a float:
  18.129999). Before it, nearly every bar is off the cent
  (:data:`SEAM_MIN_OFF_CENT_SHARE`).
* **The ex-date drops.** On a raw series the NAV falls by about the distribution on
  its ex-date; on an adjusted one it does not. For each distribution larger than
  :data:`LARGE_DISTRIBUTION` of the prior close, the drop over the amount is
  ``raw``-like (:data:`RAW_DROP`) or ``adjusted``-like (below
  :data:`ADJUSTED_DROP_MAX`). Before the seam the adjusted ones must not be
  outnumbered, and after it the raw ones must not be.

A fund passes both as verdict ``seam``. ``raw`` has no bar off the cent; the others
(``adjusted_throughout``, ``mixed``, ``unclear``) are listed and left for an
operator.

HOW IT IS REPAIRED. FMP's adjusted NAV is the raw NAV times the product of one
factor per distribution between the bar and the seam, each
``close_ex / (close_ex + amount)`` on the raw close of the distribution's ex-date
(the first bar on or after it). The seam's bar is raw, so walking back from it each
raw ex-date close is the stored close divided by the factors after it, and each
bar's raw NAV is its stored value divided by the factors from its date to the seam.
Checked on CGOAX against Yahoo's raw close: 15.68 on 2016-03-31, 18.96 on 2019-12-31
and 31.22 on 2021-09-30, to the cent. The repaired prices are rounded to the cent,
as a NAV is published, and volume is unchanged.

The repair is a bar edit (kind ``unadjust``) through the same machinery as `prices
rescale`: each bar replaced is kept whole in ``ops.operator_override``, the price
loader sets the vendor's copy aside, and `fafnir override revoke` restores it. A
fund with a split before the seam, or with bars an operator already edited or
another vendor wrote before it, is refused: FMP's adjusted series is then not this
one transform of the stored bars.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional, Sequence

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.ingest import price_edits

#: Within this of a whole number of cents, a price is a cent value (a float carried
#: 18.13 as 18.129999).
CENT_TOLERANCE = Decimal("0.00001")
#: Before a seam, at least this share of the bars is off the cent. CGOAX: 99.6%.
SEAM_MIN_OFF_CENT_SHARE = Decimal("0.95")
#: A seam needs at least this many bars on each side of it: fewer is a stray value,
#: not a series that changed.
SEAM_MIN_BARS = 20
#: A distribution this large a share of the prior close moves the NAV visibly on
#: its ex-date (the issue's count used the same).
LARGE_DISTRIBUTION = Decimal("0.02")
#: The ex-date drop over the amount on a raw series.
RAW_DROP = (Decimal("0.5"), Decimal("1.5"))
#: ... and below this on an adjusted one.
ADJUSTED_DROP_MAX = Decimal("0.25")
#: The asset types fund-seams reads by default (core.security.asset_type).
DEFAULT_ASSET_TYPES = ("fund",)
#: A NAV is published in cents.
CENT = Decimal("0.01")

VERDICTS = ("seam", "raw", "adjusted_throughout", "mixed", "unclear")


@dataclass
class FundSeam:
    """One fund's classification."""

    security_id: int
    symbol: str
    asset_type: str
    bars: int
    first_date: date
    last_date: date
    verdict: str
    seam: Optional[date] = None
    adjusted_bars: int = 0
    off_cent_share: Optional[Decimal] = None
    raw_bars: int = 0
    drops_before: dict = field(default_factory=dict)
    drops_after: dict = field(default_factory=dict)
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "security_id": self.security_id,
            "symbol": self.symbol,
            "asset_type": self.asset_type,
            "bars": self.bars,
            "first_date": self.first_date.isoformat(),
            "last_date": self.last_date.isoformat(),
            "verdict": self.verdict,
            "seam": self.seam.isoformat() if self.seam else None,
            "adjusted_bars": self.adjusted_bars,
            "off_cent_share": (
                float(round(self.off_cent_share, 4))
                if self.off_cent_share is not None
                else None
            ),
            "raw_bars": self.raw_bars,
            "drops_before": self.drops_before,
            "drops_after": self.drops_after,
            "reason": self.reason,
        }


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------
def off_cent(price) -> bool:
    """Whether a price is not a whole number of cents (beyond a float's rounding)."""
    cents = Decimal(price) * 100
    return abs(cents - cents.to_integral_value()) * CENT > CENT_TOLERANCE


def drop_kind(prior_close, ex_close, amount) -> Optional[str]:
    """``raw``, ``adjusted`` or ``other`` for one large distribution's ex-date move,
    or None for one too small to judge (:data:`LARGE_DISTRIBUTION`)."""
    prior, ex, amt = Decimal(prior_close), Decimal(ex_close), Decimal(amount)
    if prior <= 0 or amt <= 0 or amt / prior <= LARGE_DISTRIBUTION:
        return None
    ratio = (prior - ex) / amt
    if RAW_DROP[0] <= ratio <= RAW_DROP[1]:
        return "raw"
    if ratio < ADJUSTED_DROP_MAX:
        return "adjusted"
    return "other"


def _distributions_by_bar(
    bars: Sequence[dict], dividends: Sequence[dict]
) -> dict[int, list[Decimal]]:
    """The amounts that go ex at each bar: a distribution belongs to the first bar
    on or after its ex-date. ``bars`` are sorted by date."""
    out: dict[int, list[Decimal]] = {}
    i = 0
    for d in sorted(dividends, key=lambda r: r["ex_date"]):
        amount = Decimal(d["dividend_amount"] or 0)
        if amount <= 0:
            continue
        while i < len(bars) and bars[i]["trade_date"] < d["ex_date"]:
            i += 1
        if i == len(bars):
            break
        out.setdefault(i, []).append(amount)
    return out


def drop_counts(
    bars: Sequence[dict], dividends: Sequence[dict], seam: Optional[date]
) -> tuple[dict, dict]:
    """``(before, after)``: the large distributions' ex-date moves either side of
    ``seam``, counted by :func:`drop_kind`. One going ex at the seam's own bar is in
    neither: its move is from an adjusted close to a raw one, and says nothing. The
    seam is often there, FMP's adjusted history ending on a distribution."""
    before = {"raw": 0, "adjusted": 0, "other": 0}
    after = {"raw": 0, "adjusted": 0, "other": 0}
    for i, amounts in _distributions_by_bar(bars, dividends).items():
        if i == 0:
            continue
        day = bars[i]["trade_date"]
        if seam is not None and bars[i - 1]["trade_date"] < seam <= day:
            continue
        kind = drop_kind(bars[i - 1]["close"], bars[i]["close"], sum(amounts))
        if kind is None:
            continue
        side = after if seam is not None and day >= seam else before
        side[kind] += 1
    return before, after


def classify(
    bars: Sequence[dict],
    dividends: Sequence[dict],
    *,
    security_id: int = 0,
    symbol: str = "",
    asset_type: str = "",
) -> FundSeam:
    """A fund's verdict from its bars (sorted by date) and its dividends."""
    if not bars:
        raise ValueError("no bars to classify")
    base = dict(
        security_id=security_id,
        symbol=symbol,
        asset_type=asset_type,
        bars=len(bars),
        first_date=bars[0]["trade_date"],
        last_date=bars[-1]["trade_date"],
    )
    flags = [off_cent(b["close"]) for b in bars]
    if not any(flags):
        before, _ = drop_counts(bars, dividends, None)
        return FundSeam(
            **base,
            verdict="raw",
            raw_bars=len(bars),
            drops_after=before,
            reason="every close is a whole number of cents",
        )
    last = max(i for i, f in enumerate(flags) if f)
    adjusted = last + 1
    share = Decimal(sum(flags)) / Decimal(adjusted)
    raw = len(bars) - adjusted
    seam = bars[adjusted]["trade_date"] if raw else None
    before, after = drop_counts(bars, dividends, seam)
    found = FundSeam(
        **base,
        verdict="seam",
        seam=seam,
        adjusted_bars=adjusted,
        off_cent_share=share,
        raw_bars=raw,
        drops_before=before,
        drops_after=after,
    )
    if raw < SEAM_MIN_BARS:
        found.verdict = "adjusted_throughout"
        found.reason = (
            f"off the cent up to {bars[last]['trade_date']}, with "
            f"{raw} whole-cent bar(s) after it"
        )
    elif adjusted < SEAM_MIN_BARS or share < SEAM_MIN_OFF_CENT_SHARE:
        found.verdict = "mixed"
        found.reason = (
            f"{float(share):.1%} of the {adjusted} bars before the last one off the "
            "cent are off it: not a series that changed at one date"
        )
    elif before["raw"] > before["adjusted"]:
        found.verdict = "unclear"
        found.reason = (
            f"before the seam {before['raw']} ex-date drop(s) are raw-like against "
            f"{before['adjusted']} adjusted-like"
        )
    elif after["adjusted"] > after["raw"]:
        found.verdict = "unclear"
        found.reason = (
            f"after the seam {after['adjusted']} ex-date drop(s) are adjusted-like "
            f"against {after['raw']} raw-like"
        )
    else:
        found.reason = (
            f"{adjusted} bars off the cent ({float(share):.1%}) before "
            f"{seam}, whole cents after"
        )
    return found


def raw_divisors(
    bars: Sequence[dict], dividends: Sequence[dict], seam: date
) -> list[Decimal]:
    """For each bar before ``seam``, the product of FMP's distribution factors from
    its date to the seam: its stored price divided by this is its raw NAV.

    Walks back from the seam's bar, which is raw. A distribution going ex at bar
    ``i`` (on or before the seam) has factor ``raw_i / (raw_i + amount)``, where
    ``raw_i`` is bar ``i``'s raw close: its stored close divided by the factors of
    the distributions after it. Every bar before ``i`` carries that factor too.
    """
    seam_i = next(i for i, b in enumerate(bars) if b["trade_date"] >= seam)
    going_ex = _distributions_by_bar(bars, dividends)
    divisors = [Decimal(1)] * seam_i
    cumulative = Decimal(1)
    for i in range(seam_i, 0, -1):
        if i in going_ex:
            raw_close = Decimal(bars[i]["close"]) / cumulative
            for amount in going_ex[i]:
                cumulative *= raw_close / (raw_close + amount)
        divisors[i - 1] = cumulative
    return divisors


def unadjust_row(row: dict, divisor: Decimal) -> tuple[Optional[dict], Optional[str]]:
    """The bar with its prices divided by ``divisor`` and rounded to the cent, or
    ``(None, reason)`` if the price loader would refuse it."""
    prices = {
        f: (Decimal(str(row[f])) / divisor).quantize(CENT, rounding=ROUND_HALF_UP)
        for f in ("open", "high", "low", "close")
    }
    bar = {
        "date": row["trade_date"].isoformat(),
        **prices,
        "volume": int(row["volume"] or 0),
        "vwap": (
            (Decimal(str(row["vwap"])) / divisor).quantize(CENT, rounding=ROUND_HALF_UP)
            if row.get("vwap") is not None
            else None
        ),
    }
    return price_edits.checked_bar(bar)


# ---------------------------------------------------------------------------
# The warehouse
# ---------------------------------------------------------------------------
def candidates(
    db: Database,
    *,
    asset_types: Sequence[str] = DEFAULT_ASSET_TYPES,
    security_id: Optional[int] = None,
) -> list[dict]:
    """Securities of these asset types with an FMP bar off the cent, with their
    bar counts: the funds worth classifying. One pass over their bars."""
    return db.fetchall(
        """
        SELECT s.security_id, s.primary_symbol, s.asset_type,
               count(*) AS bars,
               count(*) FILTER (
                   WHERE abs(p.close * 100 - round(p.close * 100)) * 0.01 > %(tol)s
               ) AS off_cent_bars
          FROM core.daily_price p
          JOIN core.security s USING (security_id)
         WHERE s.asset_type = ANY(%(types)s)
           AND p.source = 'fmp'
           AND (%(sid)s::bigint IS NULL OR s.security_id = %(sid)s::bigint)
         GROUP BY s.security_id, s.primary_symbol, s.asset_type
        HAVING count(*) FILTER (
                   WHERE abs(p.close * 100 - round(p.close * 100)) * 0.01 > %(tol)s
               ) > 0
         ORDER BY s.security_id
        """,
        {"types": list(asset_types), "sid": security_id, "tol": CENT_TOLERANCE},
    )


def _bars(db: Database, security_id: int) -> list[dict]:
    return repo.stored_bars(db, security_id, date.min, date.max)


def _dividends(db: Database, security_id: int) -> list[dict]:
    return db.fetchall(
        "SELECT ex_date, dividend_amount FROM core.corporate_action"
        " WHERE security_id = %s AND action_type = 'dividend' ORDER BY ex_date",
        (security_id,),
    )


def classify_security(db: Database, security_id: int) -> Optional[FundSeam]:
    """:func:`classify` on one security's stored bars, or None when it has none."""
    bars = _bars(db, security_id)
    if not bars:
        return None
    sec = db.fetchone(
        "SELECT primary_symbol, asset_type FROM core.security WHERE security_id = %s",
        (security_id,),
    )
    return classify(
        bars,
        _dividends(db, security_id),
        security_id=security_id,
        symbol=sec["primary_symbol"] if sec else str(security_id),
        asset_type=sec["asset_type"] if sec else "",
    )


def find_seams(
    db: Database,
    *,
    asset_types: Sequence[str] = DEFAULT_ASSET_TYPES,
    security_id: Optional[int] = None,
    limit: int = 0,
) -> list[FundSeam]:
    """Every candidate's classification (:func:`candidates`), by security id."""
    found = []
    for c in candidates(db, asset_types=asset_types, security_id=security_id):
        seam = classify_security(db, int(c["security_id"]))
        if seam is not None:
            found.append(seam)
        if limit and len(found) >= limit:
            break
    return found


def plan_unadjust(
    db: Database, security_id: int, seam: Optional[FundSeam] = None
) -> price_edits.EditPlan:
    """The edit that rebuilds a fund's raw NAV before its seam (kind ``unadjust``).

    ``seam`` is the fund's classification (classified here when not given); only a
    ``seam`` verdict is repaired. ``plan.notes`` carries the checks an operator reads
    before writing: the multiplier on the first bar, the join at the seam, and the
    large distributions' ex-date drops before the seam once repaired.
    """
    seam = seam or classify_security(db, security_id)
    bars = _bars(db, security_id)
    plan = price_edits.EditPlan(
        security_id=security_id,
        symbol=seam.symbol if seam else str(security_id),
        kind="unadjust",
        from_date=bars[0]["trade_date"] if bars else date.min,
        to_date=(
            bars[seam.adjusted_bars - 1]["trade_date"]
            if seam and seam.adjusted_bars
            else date.min
        ),
        params={},
    )
    if seam is None or not bars:
        plan.refusals.append("No stored bars.")
        return plan
    if seam.verdict != "seam" or seam.seam is None:
        plan.refusals.append(
            f"Verdict {seam.verdict}, not seam: {seam.reason}. Nothing to unadjust."
        )
        return plan
    before = bars[: seam.adjusted_bars]
    others = sorted({b["source"] for b in before} - {"fmp"})
    if others:
        plan.refusals.append(
            f"Bars before the seam come from {', '.join(others)} as well as FMP: "
            "the transform holds for FMP's adjusted series only. Repair by hand."
        )
    splits = db.fetchall(
        "SELECT ex_date FROM core.corporate_action WHERE security_id = %s"
        " AND action_type = 'split' AND ex_date <= %s ORDER BY ex_date",
        (security_id, seam.seam),
    )
    if splits:
        plan.refusals.append(
            f"{len(splits)} split(s) on or before the seam "
            f"({', '.join(str(s['ex_date']) for s in splits[:5])}): FMP's adjusted "
            "series may carry them too. Repair by hand."
        )
    price_edits.refuse_operator_bars(db, plan, before)
    if plan.refusals:
        return plan

    dividends = _dividends(db, security_id)
    divisors = raw_divisors(bars, dividends, seam.seam)
    failures: dict[str, list[str]] = {}
    for bar, divisor in zip(before, divisors):
        new, reason = unadjust_row(bar, divisor)
        if reason:
            failures.setdefault(reason, []).append(str(bar["trade_date"]))
            continue
        plan.changes.append((bar, new))
    for reason, dates in sorted(failures.items()):
        plan.refusals.append(
            f"{len(dates)} bar(s) would not survive the price loader's validation "
            f"({reason}): {price_edits.listed(dates)}."
        )
    distributions = sum(
        1 for d in dividends if d["ex_date"] <= seam.seam and d["dividend_amount"]
    )
    plan.params = {
        "seam": seam.seam.isoformat(),
        "method": "fmp_distribution_factor",
        "distributions": distributions,
        "first_multiplier": format(
            (1 / divisors[0]).quantize(Decimal("0.000001")), "f"
        ),
    }
    if not plan.changes:
        return plan

    repaired = [new for _, new in plan.changes]
    last_old, last_new = plan.changes[-1]
    seam_bar = bars[seam.adjusted_bars]
    plan.notes.append(
        f"Multiplier on the first bar ({before[0]['trade_date']}): x"
        f"{plan.params['first_multiplier']} ({_fmt(before[0]['close'])} -> "
        f"{_fmt(plan.changes[0][1]['close'])})."
    )
    plan.notes.append(
        f"At the seam: {last_old['trade_date']} {_fmt(last_old['close'])} -> "
        f"{_fmt(last_new['close'])}, then {seam_bar['trade_date']} "
        f"{_fmt(seam_bar['close'])} (raw, unchanged)."
    )
    after_rows = [
        {"trade_date": r["trade_date"], "close": n["close"]}
        for r, n in zip(before, repaired)
    ] + [
        {"trade_date": b["trade_date"], "close": b["close"]}
        for b in bars[len(before) :]
    ]
    fixed_before, _ = drop_counts(after_rows, dividends, seam.seam)
    plan.notes.append(
        "Large distributions before the seam, ex-date drop once repaired: "
        f"{fixed_before['raw']} raw-like, {fixed_before['adjusted']} adjusted-like, "
        f"{fixed_before['other']} other (was {seam.drops_before['raw']}, "
        f"{seam.drops_before['adjusted']}, {seam.drops_before['other']})."
    )
    return plan


def _fmt(value) -> str:
    return format(Decimal(str(value)).normalize(), "f")
