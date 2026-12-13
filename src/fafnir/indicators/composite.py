"""The composites ``cb_style_v1`` (ADR 0033 §5; EI-13, #347): the computation.

A composite (``EI_LEADING``, ``EI_COINCIDENT``, ``EI_LAGGING``) is computed as of
every date on which one of its members gained a vintage, from the member values
known before that date, and stored as change-only ``derived`` vintages. This
module is the arithmetic and the as-of state it runs on. It touches no database:
:mod:`fafnir.indicators.composite_run` streams the vintages into it and writes
what it returns, so the tests drive the same code with rows written by hand.

What is known as of T (the reads' rule, mart migration 0058)
------------------------------------------------------------
A vintage is in the set read as of T when its ``available_on`` is before T. For
each observation the vintage with the greatest (``available_on``,
``realtime_start``, ``vintage_id``) wins, exactly as
``mart.fn_indicator_stored_value`` orders them. ``lag_rule`` rows are served
dated by the rule (the ``dated`` real-time mode, ADR 0032 §4); how many winners
were dated so is counted per input and recorded, so a strict read can refuse a
composite that used one. A derived member (a spread ``A - B`` or a ratio
``A / B``) is computed from its two inputs as known at the same T, on the dates
both observe, as ``mart.fn_indicator_value`` computes it: a withdrawn leg gives a
withdrawn value, and a zero divisor is refused.

The method, month m, as known at T
----------------------------------
1. Monthly basis. A monthly member's value for month m. A weekly or daily
   member's mean over its observations dated in month m, once the month is
   complete: the member holds an observation dated after the month's end. A
   month with a withdrawn observation, or none, is absent. ``yoy`` basis: the
   change from the same month a year earlier, in percent (a difference for a
   member in percent units), as ``mart.fn_indicator_transform`` takes it.
2. Change. ``sym_pct``: 200 (x_m - x_{m-1}) / (x_m + x_{m-1}); ``diff``:
   x_m - x_{m-1}. Absent unless both months are present. A member with sign -1
   has its change negated (inverting the level would leave the symmetric percent
   change unchanged).
3. Standardised: the change divided by the sample standard deviation of the
   member's changes over every month up to and including m (the expanding
   window). A member enters only from its ``min_changes``-th change, and not
   while its deviation is zero.
4. The composite's change for m is the mean of the standardised changes present:
   equal weights over the members present, normalised to sum to one. Computed
   only when at least ``min_member_share`` of all members are present;
   otherwise NULL, with the count.
5. Cumulated by the inverse of the symmetric percent change,
   L_m = L_{m-1} (200 + c_m) / (200 - c_m), from 100 in the month before the
   first computed change. A NULL change after the chain has started ends it: the
   months after are NULL (``after_gap``), never linked across the gap. Rebased so
   that the base year's average is 100 once every month of the base year is
   computed; until then the level is left on its starting month (``first_month``).
   Rounded to :data:`VALUE_PLACES`, half to even.

Every number is a :class:`~decimal.Decimal` in :data:`CONTEXT`, so the same
vintages give the same text on every host, which is what ``rebuild --verify``
compares.
"""

from __future__ import annotations

import datetime as dt
import heapq
import re
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_HALF_EVEN, Context, Decimal
from typing import Iterable, Optional, Sequence

#: The derivations this fafnir computes, with the version their rows carry in
#: ``core.indicator_vintage.derivation_version`` (a change of method is a new
#: version, never a rewrite: ADR 0033 §5).
DERIVATIONS = {"cb_style_v1": 1}

#: cb_style_v1: a member enters the composite from its 24th monthly change, so the
#: deviation it is scaled by is never one taken from a handful of months.
MIN_CHANGES = 24

#: Stored levels are rounded to four places (the index is about 100).
VALUE_PLACES = Decimal("0.0001")

#: Every operation runs in this context: 34 digits, half to even.
CONTEXT = Context(prec=34, rounding=ROUND_HALF_EVEN)

#: ``value_text`` of a month the composite does not compute (the table's missing
#: marker, as FRED's "." is: reads return the month with no value).
MISSING = "."

#: Why a stored month has no value.
BELOW_SHARE = "members_below_share"
AFTER_GAP = "after_gap"

_DERIVED = re.compile(r"^\s*([A-Z][A-Z0-9_]*)\s*([-/])\s*([A-Z][A-Z0-9_]*)\s*$")
_HUNDRED = Decimal(100)
_TWO_HUNDRED = Decimal(200)


class CompositeRefused(ValueError):
    """The composite cannot be computed as specified: the reason says why."""


# ---------------------------------------------------------------------------
# Months
# ---------------------------------------------------------------------------
def month_of(day: dt.date) -> int:
    """A month as one integer: year x 12 + month - 1."""
    return day.year * 12 + day.month - 1


def month_start(month: int) -> dt.date:
    return dt.date(month // 12, month % 12 + 1, 1)


def month_end(month: int) -> dt.date:
    return month_start(month + 1) - dt.timedelta(days=1)


# ---------------------------------------------------------------------------
# What a composite is
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Member:
    """One member as the registry states it."""

    code: str
    frequency: str
    sign: int
    basis: str
    change: str
    #: The inputs it is read from: ``indicator:CODE`` or ``treasury:SERIES``.
    legs: tuple[str, ...]
    #: For a derived member, its operator (``-`` or ``/``); None for a stored one.
    op: Optional[str] = None
    #: For a ``yoy`` member: in percent units, so its year-on-year change is a
    #: difference (the mart's rule: units ``Percent...`` or ``pct_points``).
    percent_units: bool = False


@dataclass(frozen=True)
class Spec:
    """A composite: its code, derivation and members."""

    code: str
    panel: str
    derivation: str
    version: int
    base_year: int
    min_member_share: Decimal
    members: tuple[Member, ...]
    min_changes: int = MIN_CHANGES

    @property
    def legs(self) -> tuple[str, ...]:
        """Every input any member reads, in byte order."""
        return tuple(sorted({leg for m in self.members for leg in m.legs}))

    @property
    def member_codes(self) -> tuple[str, ...]:
        return tuple(m.code for m in self.members)


def derivation_version(derivation: str) -> int:
    """The version of a composite derivation, or :class:`CompositeRefused`."""
    try:
        return DERIVATIONS[derivation]
    except KeyError:
        raise CompositeRefused(
            f"derivation {derivation!r} is not one this fafnir computes "
            f"({', '.join(sorted(DERIVATIONS))})"
        ) from None


def member_from_registry(row: dict) -> Member:
    """A :class:`Member` from a registry row (``core.indicator_series``'s columns).

    A derived member must be a spread or a ratio of two stored series or Treasury
    rates: a member derived from a derived series, or a composite, is refused.
    """
    code = row["code"]
    if row.get("composite_of"):
        raise CompositeRefused(f"{code} is a composite: a composite has no composites")
    if row["frequency"] not in ("M", "W", "D"):
        raise CompositeRefused(
            f"{code} is {row['frequency']}: cb_style_v1 takes monthly, weekly and daily "
            "members (a quarterly one has no monthly basis)"
        )
    if row.get("sign") not in (1, -1):
        raise CompositeRefused(f"{code}: a member states its sign, 1 or -1")
    units = (row.get("units") or "").strip()
    percent = units.lower().startswith("percent") or units == "pct_points"
    if row["composite_basis"] == "yoy" and not units:
        raise CompositeRefused(
            f"{code} enters on a year-on-year basis, and its units are not recorded: "
            "a percent change or a difference cannot be chosen"
        )
    legs: tuple[str, ...] = (f"indicator:{code}",)
    op = None
    if row["source"] == "derived":
        match = _DERIVED.match(row.get("derivation") or "")
        inputs = {i.split(":", 1)[1]: i for i in (row.get("inputs") or [])}
        if (
            match is None
            or match.group(1) not in inputs
            or match.group(3) not in inputs
        ):
            raise CompositeRefused(
                f"{code} is derived as {row.get('derivation')!r} from "
                f"{row.get('inputs')}: a derived member is a spread or a ratio of two "
                "of its inputs"
            )
        legs = (inputs[match.group(1)], inputs[match.group(3)])
        op = match.group(2)
        for leg in legs:
            if not leg.startswith(("indicator:", "treasury:")):
                raise CompositeRefused(f"{code}: input {leg} is neither kind")
    return Member(
        code=code,
        frequency=row["frequency"],
        sign=int(row["sign"]),
        basis=row["composite_basis"],
        change=row["composite_change"],
        legs=legs,
        op=op,
        percent_units=percent,
    )


# ---------------------------------------------------------------------------
# The input rows and their as-of state
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Row:
    """One vintage of one input: a stored indicator's, or a Treasury rate's (whose
    ``available_on`` and ``realtime_start`` are its vintage date and which has no
    ``vintage_id``)."""

    leg: str
    obs_date: dt.date
    value: Optional[Decimal]
    available_on: dt.date
    realtime_start: dt.date
    vintage_id: Optional[int] = None
    vintage_source: str = "alfred"

    @property
    def key(self) -> tuple:
        return (self.available_on, self.realtime_start, self.vintage_id or 0)


@dataclass
class Read:
    """What one input contributed to a computation: the lineage of the set read."""

    leg: str
    vintages_read: int = 0
    observations: int = 0
    max_vintage_id: Optional[int] = None
    last_available_on: Optional[dt.date] = None
    dated_by_rule: int = 0
    #: The latest realtime_start among those dated winners: a read of the
    #: composite as of a date on or before it is in the dated mode.
    dated_until: Optional[dt.date] = None

    def as_tuple(self) -> tuple:
        return (
            self.leg,
            self.vintages_read,
            self.observations,
            self.max_vintage_id,
            self.last_available_on,
            self.dated_by_rule,
            self.dated_until,
        )


def _dscale(x: Decimal) -> int:
    """A numeric's display scale: the digits after its decimal point, as stored."""
    exponent = x.as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def pg_subtract(a: Decimal, b: Decimal) -> Decimal:
    """``a - b`` as PostgreSQL's numeric computes it: exactly."""
    return Context(prec=1000, rounding=ROUND_HALF_EVEN).subtract(a, b)


def pg_divide(a: Decimal, b: Decimal) -> Decimal:
    """``a / b`` exactly as PostgreSQL's numeric division rounds it, so that a
    derived ratio member is the value the mart serves (fn_indicator_value):
    numeric.c's select_div_scale picks the result's scale (at least 16
    significant digits, and no fewer decimals than either operand shows) and
    div_var rounds half away from zero."""
    if b == 0:
        raise ZeroDivisionError("numeric division by zero")
    if a == 0:
        return Decimal(0).quantize(Decimal(1).scaleb(-max(_dscale(a), _dscale(b), 16)))

    def weight_first(x: Decimal) -> tuple[int, int]:
        # The base-10000 weight and leading base-10000 digit of |x|.
        x = abs(x)
        weight = x.adjusted() // 4
        return weight, int(x.scaleb(-4 * weight, context=Context(prec=1000)))

    w1, f1 = weight_first(a)
    w2, f2 = weight_first(b)
    qweight = w1 - w2 - (1 if f1 <= f2 else 0)
    rscale = min(max(16 - qweight * 4, _dscale(a), _dscale(b), 0), 1000)
    ta, tb = a.as_tuple(), b.as_tuple()
    ia = int("".join(map(str, ta.digits)))
    ib = int("".join(map(str, tb.digits)))
    # |a| / |b| * 10^rscale = ia * 10^(ea + rscale) / (ib * 10^eb)
    shift = ta.exponent + rscale - tb.exponent
    num, den = (ia * 10**shift, ib) if shift >= 0 else (ia, ib * 10**-shift)
    q, r = divmod(num, den)
    if 2 * r >= den:
        q += 1
    negative = ta.sign != tb.sign
    return Decimal((int(negative), tuple(int(d) for d in str(q)), -rscale))


class _Leg:
    """One input's winners as known now: obs_date -> (key, value)."""

    def __init__(self, name: str):
        self.name = name
        self.winners: dict[dt.date, tuple[tuple, Optional[Decimal]]] = {}
        self.by_month: dict[int, set[dt.date]] = {}
        self.lo: Optional[int] = None
        self.hi: Optional[int] = None
        self.read = Read(name)
        # lag_rule winners not yet ordinary: obs -> key, and a heap by
        # realtime_start to retire them as the as-of date passes it.
        self._dated: dict[dt.date, tuple] = {}
        self._heap: list[tuple] = []

    def apply(self, row: Row) -> Optional[int]:
        """Add a vintage to the set; the month it changes, if its observation's
        winner changed."""
        read = self.read
        read.vintages_read += 1
        if row.vintage_id is not None and (
            read.max_vintage_id is None or row.vintage_id > read.max_vintage_id
        ):
            read.max_vintage_id = row.vintage_id
        if read.last_available_on is None or row.available_on > read.last_available_on:
            read.last_available_on = row.available_on
        key = row.key
        held = self.winners.get(row.obs_date)
        if held is not None and held[0] >= key:
            return None
        self.winners[row.obs_date] = (key, row.value)
        self._dated.pop(row.obs_date, None)
        if row.vintage_source == "lag_rule":
            self._dated[row.obs_date] = key
            heapq.heappush(self._heap, (row.realtime_start, row.obs_date, key))
        month = month_of(row.obs_date)
        if held is None:
            self.by_month.setdefault(month, set()).add(row.obs_date)
            self.lo = month if self.lo is None else min(self.lo, month)
            self.hi = month if self.hi is None else max(self.hi, month)
        return month

    def lineage(self, as_of: dt.date) -> Read:
        """The read as of ``as_of``: a lag_rule winner is dated by the rule while
        the as-of date is on or before its realtime_start."""
        heap, dated = self._heap, self._dated
        while heap and heap[0][0] < as_of:
            _, obs, key = heapq.heappop(heap)
            if dated.get(obs) == key:
                del dated[obs]
        read = self.read
        return Read(
            leg=read.leg,
            vintages_read=read.vintages_read,
            observations=len(self.winners),
            max_vintage_id=read.max_vintage_id,
            last_available_on=read.last_available_on,
            dated_by_rule=len(dated),
            dated_until=max((key[1] for key in dated.values()), default=None),
        )


# ---------------------------------------------------------------------------
# One member's monthly arrays
# ---------------------------------------------------------------------------
class _MemberState:
    def __init__(self, member: Member, legs: dict[str, _Leg], min_changes: int):
        self.m = member
        self.legs = [legs[name] for name in member.legs]
        self.min_changes = min_changes
        self.level: dict[int, Optional[Decimal]] = {}
        self.basis: dict[int, Optional[Decimal]] = {}
        self.change: dict[int, Optional[Decimal]] = {}
        # Running count, sum and sum of squares of the changes up to each month.
        self.prefix: dict[int, tuple[int, Decimal, Decimal]] = {}
        self.z: dict[int, Optional[Decimal]] = {}
        self.dirty: Optional[int] = None
        self.lo: Optional[int] = None
        self.hi: Optional[int] = None

    def touch(self, month: int) -> None:
        # A weekly or daily observation can complete the month before it.
        if self.m.frequency != "M":
            month -= 1
        self.dirty = month if self.dirty is None else min(self.dirty, month)

    # The member's observations and values, from its legs ---------------------
    def _bounds(self) -> tuple[Optional[int], Optional[int]]:
        if len(self.legs) == 1:
            return self.legs[0].lo, self.legs[0].hi
        a, b = self.legs
        if a.lo is None or b.lo is None:
            return None, None
        lo, hi = max(a.lo, b.lo), min(a.hi, b.hi)
        while hi >= lo and not (a.by_month.get(hi, set()) & b.by_month.get(hi, set())):
            hi -= 1
        return (lo, hi) if hi >= lo else (None, None)

    def _observations(self, month: int) -> list[dt.date]:
        if len(self.legs) == 1:
            return sorted(self.legs[0].by_month.get(month, ()))
        a, b = self.legs
        return sorted(a.by_month.get(month, set()) & b.by_month.get(month, set()))

    def _value(self, obs: dt.date) -> Optional[Decimal]:
        if len(self.legs) == 1:
            return self.legs[0].winners[obs][1]
        a = self.legs[0].winners[obs][1]
        b = self.legs[1].winners[obs][1]
        if a is None or b is None:
            return None
        if self.m.op == "-":
            return pg_subtract(a, b)
        if b == 0:
            raise CompositeRefused(
                f"{self.m.code} on {obs}: its divisor {self.m.legs[1]} is zero"
            )
        return pg_divide(a, b)

    def _monthly(self, month: int) -> Optional[Decimal]:
        obs = self._observations(month)
        if not obs:
            return None
        if self.m.frequency == "M":
            if len(obs) != 1:
                raise CompositeRefused(
                    f"{self.m.code}: {len(obs)} monthly observations dated in "
                    f"{month_start(month):%Y-%m}"
                )
            return self._value(obs[0])
        # Weekly or daily: the month counts once it is over for the member.
        if self.hi is None or self.hi <= month:
            return None
        values = [self._value(o) for o in obs]
        if any(v is None for v in values):
            return None
        total = Decimal(0)
        for v in values:
            total = CONTEXT.add(total, v)
        return CONTEXT.divide(total, Decimal(len(values)))

    # The arithmetic -----------------------------------------------------------
    def _basis(self, month: int) -> Optional[Decimal]:
        x = self.level.get(month)
        if self.m.basis == "level" or x is None:
            return x
        base = self.level.get(month - 12)
        if base is None:
            return None
        if self.m.percent_units:
            return CONTEXT.subtract(x, base)
        if base == 0:
            return None
        return CONTEXT.divide(
            CONTEXT.multiply(_HUNDRED, CONTEXT.subtract(x, base)), base
        )

    def _change(self, month: int) -> Optional[Decimal]:
        x, y = self.basis.get(month), self.basis.get(month - 1)
        if x is None or y is None:
            return None
        if self.m.change == "diff":
            c = CONTEXT.subtract(x, y)
        else:
            s = CONTEXT.add(x, y)
            if s == 0:
                return None
            c = CONTEXT.divide(
                CONTEXT.multiply(_TWO_HUNDRED, CONTEXT.subtract(x, y)), s
            )
        return c if self.m.sign == 1 else CONTEXT.minus(c)

    def recompute(self) -> Optional[int]:
        """Bring the arrays up to date from the earliest month touched; returns it
        (None when nothing was touched or the member holds nothing yet)."""
        if self.dirty is None:
            return None
        self.lo, self.hi = self._bounds()
        start, self.dirty = self.dirty, None
        if self.lo is None:
            return None
        start = max(start, self.lo)
        # hi never falls (an observation, once known, stays known), so nothing past
        # it was ever computed: every array is complete through it.
        for month in range(start, self.hi + 1):
            self.level[month] = self._monthly(month)
        for month in range(start, self.hi + 1):
            self.basis[month] = self._basis(month)
        n, s1, s2 = self.prefix.get(start - 1, (0, Decimal(0), Decimal(0)))
        for month in range(start, self.hi + 1):
            c = self._change(month)
            self.change[month] = c
            if c is not None:
                n += 1
                s1 = CONTEXT.add(s1, c)
                s2 = CONTEXT.add(s2, CONTEXT.multiply(c, c))
            self.prefix[month] = (n, s1, s2)
            self.z[month] = self._standardised(c, n, s1, s2)
        return start

    def _standardised(
        self, c: Optional[Decimal], n: int, s1: Decimal, s2: Decimal
    ) -> Optional[Decimal]:
        if c is None or n < max(self.min_changes, 2):
            return None
        count = Decimal(n)
        var = CONTEXT.divide(
            CONTEXT.subtract(s2, CONTEXT.divide(CONTEXT.multiply(s1, s1), count)),
            Decimal(n - 1),
        )
        if var <= 0:
            return None
        return CONTEXT.divide(c, var.sqrt(CONTEXT))

    def z_at(self, month: int) -> Optional[Decimal]:
        if self.lo is None or month < self.lo or month > self.hi:
            return None
        return self.z.get(month)

    def change_lo(self) -> Optional[int]:
        return None if self.lo is None else self.lo + 1


# ---------------------------------------------------------------------------
# The composite
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MonthValue:
    """One month of the composite as known at a date."""

    month: int
    value: Optional[Decimal]
    present: int
    total: int
    null_reason: Optional[str]

    @property
    def obs_date(self) -> dt.date:
        return month_start(self.month)

    @property
    def period_end(self) -> dt.date:
        return month_end(self.month)

    @property
    def value_text(self) -> str:
        return MISSING if self.value is None else format(self.value, "f")

    def stored(self) -> tuple:
        """What a stored row says: compared to decide whether a row is new."""
        return (self.value_text, self.present, self.null_reason)


@dataclass
class Computation:
    """The composite as of one date: the months that may have changed, the base it
    is on, and what was read."""

    as_of: dt.date
    months: dict[int, MonthValue]
    base: str
    base_month: Optional[dt.date]
    reads: list[Read] = field(default_factory=list)


class Engine:
    """The composite's as-of state, advanced one vintage at a time.

    :meth:`apply` adds a vintage to the set read; :meth:`compute` gives the
    composite as of a date from everything applied, recomputing only from the
    earliest month any input touched (an expanding window ending at month m means
    nothing before the earliest change can move, except through the rebase).
    The caller applies every vintage with ``available_on`` before the date first.
    """

    def __init__(self, spec: Spec):
        self.spec = spec
        self.legs = {name: _Leg(name) for name in spec.legs}
        self.members = [
            _MemberState(m, self.legs, spec.min_changes) for m in spec.members
        ]
        self._by_leg: dict[str, list[_MemberState]] = {}
        for ms in self.members:
            for leg in ms.m.legs:
                self._by_leg.setdefault(leg, []).append(ms)
        self.total = len(spec.members)
        share = CONTEXT.multiply(spec.min_member_share, Decimal(self.total))
        self.need = int(share.to_integral_value(rounding=ROUND_CEILING))
        self.need = max(self.need, 1)
        # Per month: the composite change, members present, unrebased level, and
        # the chain's state (started, broken) after it.
        self.c: dict[int, Optional[Decimal]] = {}
        self.present: dict[int, int] = {}
        self.level: dict[int, Optional[Decimal]] = {}
        self.chain: dict[int, tuple[bool, bool]] = {}
        self.lo: Optional[int] = None
        self.hi: Optional[int] = None
        self.factor: Optional[Decimal] = None
        self.start: Optional[int] = None

    def apply(self, row: Row) -> None:
        leg = self.legs.get(row.leg)
        if leg is None:
            raise CompositeRefused(f"{row.leg} is not an input of {self.spec.code}")
        month = leg.apply(row)
        if month is not None:
            for ms in self._by_leg[row.leg]:
                ms.touch(month)

    def apply_all(self, rows: Iterable[Row]) -> None:
        for row in rows:
            self.apply(row)

    def reads(self, as_of: dt.date) -> list[Read]:
        return [self.legs[name].lineage(as_of) for name in self.spec.legs]

    def compute(self, as_of: dt.date) -> Computation:
        starts = [s for s in (ms.recompute() for ms in self.members) if s is not None]
        changed: dict[int, MonthValue] = {}
        if not starts:
            return Computation(
                as_of, changed, self._base(), self._base_month(), self.reads(as_of)
            )
        los = [ms.change_lo() for ms in self.members if ms.change_lo() is not None]
        his = [ms.hi for ms in self.members if ms.hi is not None]
        if not los:
            return Computation(
                as_of, changed, self._base(), self._base_month(), self.reads(as_of)
            )
        self.lo, self.hi = min(los), max(his)
        start = max(min(starts), self.lo)
        old_factor = self.factor
        self._chain(start)
        self.factor = self._rebase_factor()
        first = self.lo if self.factor != old_factor else start
        for month in range(first, self.hi + 1):
            changed[month] = self._month(month)
        return Computation(
            as_of, changed, self._base(), self._base_month(), self.reads(as_of)
        )

    def state(self) -> dict[int, MonthValue]:
        """The whole composite as now known (for a check, not the hot path)."""
        if self.lo is None:
            return {}
        return {m: self._month(m) for m in range(self.lo, self.hi + 1)}

    # Internals -----------------------------------------------------------------
    def _chain(self, start: int) -> None:
        started, broken = self.chain.get(start - 1, (False, False))
        prev = self.level.get(start - 1)
        for month in range(start, self.hi + 1):
            zs = [z for z in (ms.z_at(month) for ms in self.members) if z is not None]
            present = len(zs)
            c: Optional[Decimal] = None
            if present >= self.need:
                total = Decimal(0)
                for z in zs:
                    total = CONTEXT.add(total, z)
                c = CONTEXT.divide(total, Decimal(present))
            level: Optional[Decimal] = None
            if c is None:
                broken = broken or started
            elif not broken:
                if c >= _TWO_HUNDRED or c <= -_TWO_HUNDRED:
                    raise CompositeRefused(
                        f"{self.spec.code} {month_start(month):%Y-%m}: a composite "
                        f"change of {c} cannot be cumulated"
                    )
                base = prev if started else _HUNDRED
                level = CONTEXT.divide(
                    CONTEXT.multiply(base, CONTEXT.add(_TWO_HUNDRED, c)),
                    CONTEXT.subtract(_TWO_HUNDRED, c),
                )
                if not started:
                    self.start = month
                started = True
            self.c[month] = c
            self.present[month] = present
            self.level[month] = level
            self.chain[month] = (started, broken)
            prev = level
        if not started:
            self.start = None

    def _rebase_factor(self) -> Optional[Decimal]:
        first = self.spec.base_year * 12
        levels = [self.level.get(m) for m in range(first, first + 12)]
        if any(v is None for v in levels):
            return None
        total = Decimal(0)
        for v in levels:
            total = CONTEXT.add(total, v)
        mean = CONTEXT.divide(total, Decimal(12))
        return CONTEXT.divide(_HUNDRED, mean)

    def _base(self) -> str:
        if self.factor is not None:
            return "base_year"
        return "first_month" if self.start is not None else "none"

    def _base_month(self) -> Optional[dt.date]:
        if self.factor is not None:
            return dt.date(self.spec.base_year, 1, 1)
        return None if self.start is None else month_start(self.start - 1)

    def _month(self, month: int) -> MonthValue:
        level = self.level.get(month)
        present = self.present.get(month, 0)
        value: Optional[Decimal] = None
        reason: Optional[str] = None
        if level is None:
            reason = BELOW_SHARE if self.c.get(month) is None else AFTER_GAP
        else:
            if self.factor is not None:
                level = CONTEXT.multiply(level, self.factor)
            value = level.quantize(
                VALUE_PLACES, rounding=ROUND_HALF_EVEN, context=CONTEXT
            )
            if value == 0:
                value = Decimal(0).quantize(VALUE_PLACES)
        return MonthValue(month, value, present, self.total, reason)


# ---------------------------------------------------------------------------
# A whole history, in memory (the tests' and ``measure``'s convenience)
# ---------------------------------------------------------------------------
def events(rows: Sequence[Row]) -> list[dt.date]:
    """The as-of dates a composite is computed for: the day after each date on
    which an input gained a vintage."""
    return sorted({r.available_on + dt.timedelta(days=1) for r in rows})


def as_of(spec: Spec, rows: Sequence[Row], on: dt.date) -> dict[int, MonthValue]:
    """The composite as known on ``on``, computed from scratch: every row with
    ``available_on`` before it."""
    engine = Engine(spec)
    engine.apply_all(sorted((r for r in rows if r.available_on < on), key=_order))
    engine.compute(on)
    return engine.state()


def history(spec: Spec, rows: Sequence[Row]) -> list[Computation]:
    """The composite as of every event date, incrementally: the computations, with
    only the months that may have changed in each."""
    engine = Engine(spec)
    ordered = sorted(rows, key=_order)
    out: list[Computation] = []
    i = 0
    for day in events(ordered):
        while i < len(ordered) and ordered[i].available_on < day:
            engine.apply(ordered[i])
            i += 1
        out.append(engine.compute(day))
    return out


def _order(row: Row) -> tuple:
    return (row.available_on, row.realtime_start, row.vintage_id or 0, row.leg)
