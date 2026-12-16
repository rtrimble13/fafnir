"""The audit sample that decides the dorq cutover (DE-03, DE-04; #268, #269).

dorq replaces the SQL checks in a domain only when it is significantly better in
both precision and recall (doc/plans/dorq-efficacy.md). Labels the queue derives
cannot show that: most come from the SQL checks' own dispositions, and the rest
were sampled from dorq's reports. An **audit cycle** is a sample neither engine
selected, drawn from one night of one domain, with every unit's probability of
being drawn known, so each estimate can be weighted back to the night.

**The unit.** A bar or a missing session, ``(security, trade date)``, on bars. A
statement period, ``(security, period type, fiscal date)``, on statements, or
``(security, "-", date)`` for a finding about no one period (a stale filer). A
report or flag is *keyed* at the unit its own key names: its security (each
member of a cross-sectional row) and the date it is about.

**The frame** of a night:

* every unit an engine keyed: dorq's conditions at warn and above (on statements,
  "as written": less those the ingest withholds, which are a stratum of their
  own), and the SQL checks' flags open when dorq's run started, new that night or
  standing;
* every unit **neither** keyed: on bars, each bar of the night's window and each
  missing session of a security that was trading, with those near the thresholds
  (a move of 30% to 50%, a session missing on a series that traded on 60% to 80%
  of the 20 sessions before the window) a stratum of their own; on statements,
  every period.

**The design.** Each stratum has a target ``n`` and so a rate ``n / N``. A unit's
inclusion probability is the largest rate of the strata it is in, and it is drawn
when ``hash(seed, unit) < probability``. The hash is MD5 of the unit's text key
(:func:`unit_hash`), computed in Python for the engines' units and in SQL for the
others, with the same result: the same night and seed give the same sample on any
host, and raising a target keeps every unit a smaller one drew.

**Blind verification.** Each unit records the data as it stood when drawn
(``data``) and, apart from it, what each engine said (``engines``). The verifier
sees the worksheet (:func:`worksheet`): the data, never the engines, the strata or
the probability. Item numbers follow the hash, not the strata. A verdict cites
the outside source and the value read, and becomes labels with the cycle, the
unit and the weight ``1 / probability`` (:func:`import_verdicts`). A random 10% of
the cycle is verified a second time, blind, by an independent agent; its
verdicts are kept on the unit, never as labels, and the cycle reports the
agreement.

**The gate** (:func:`gate`, ``dq compare --audit``): per engine, weighted
precision at warn and above and at error with Wilson intervals; recall on the
cycle's confirmed errors, and the paired difference with its one-sided 95% lower
bound (Newcombe's hybrid score method) and the exact McNemar test; dorq's
expected calibration error; the volume as written. Then one verdict line.

**The night's scope** (:class:`Scope`, decided 2026-12-02 on #267). The gate
judges what a nightly dorq run is built to judge: the bars of the night's window
(from the run's ``since``, less the slack) and the whole history of each security
its backfill pass took. A ``--full`` run, and every statements run, takes
everything. The SQL checks rescan every history each night, so their standing
flags put old bars in the frame that no nightly dorq run reads; those units stay
drawn and judged, and are reported apart (``whole``), outside the verdict.
Finding old defects is a separate job with its own measure.

**Pooling** (:func:`pool`, ``dq compare --audit A --audit B --pool``, DE-06): the
recall line on the confirmed errors of several cycles of one domain and one dorq
together, each unit keeping its own weight, so the estimate is the recall over the
union of the nights' frames. Precision, calibration, volume and agreement stay per
cycle. A window of cycles is the consecutive ones by night: it may not skip a
stored cycle of the domain between two it pools, except one on a pooled night (a
cycle drawn again).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import IO, Iterable, Optional, Sequence

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.dq import compare as cmp
from fafnir.dq import compare_statements as cst
from fafnir.dq import dorq as engine
from fafnir.dq import dorq_statements

DOMAINS = ("bars", "statements")
SEVERE = ("warn", "error")

# The bar, decided 2026-11-23 (doc/plans/dorq-efficacy.md, "Success bar").
PRECISION_WARN_BAR = 0.85
PRECISION_ERROR_BAR = 0.95
MIN_CONFIRMED_ERRORS = 100
VOLUME_BAR = 0.30
ECE_BAR = 0.05
AGREEMENT_BAR = 0.90
SECOND_SHARE = 0.10

Z_TWO_SIDED_95 = 1.959964
Z_ONE_SIDED_95 = 1.644854

#: A unit's hash is the first 13 hex digits of an MD5 (52 bits), as a fraction of
#: 2**52: exact in a double, so Python and Postgres compare it the same way.
HASH_DIGITS = 13
HASH_SCALE = float(2 ** (4 * HASH_DIGITS))

#: The oversample near the thresholds, among the bars neither engine keyed.
NEAR_MOVE = (0.30, 0.50)
NEAR_DENSITY = (0.6, 0.8)
DENSITY_SESSIONS = 20

#: How far a report or flag may sit from a unit and still be about it, for
#: recall (calendar days), as `dq compare` matches.
SLACK_DAYS = cmp.DEFAULT_SLACK_DAYS

#: The bars a worksheet shows on each side of a unit, and the reach for its
#: corporate actions (calendar days).
NEIGHBOUR_BARS = 5
ACTION_REACH_DAYS = 30

#: What a verifier may find on a bar, and the dorq codes that name it. A report is
#: *right* when its code is one its unit's fault names (an SQL flag: when one of
#: its successor codes is, :data:`fafnir.dq.compare.SUCCESSORS`). A diagnosis that
#: names the wrong fault is *other*: a bad print reported on a split nobody
#: recorded would delete correct bars.
_PRICE_CODES = ("DQ101", "DQ102", "DQ104", "DQ106", "DQ108", "DQ201", "DQ204", "DQ209")
BAR_FAULTS: dict[str, tuple[str, ...]] = {
    # a bar's prices differ from the outside source
    "bad_price": _PRICE_CODES,
    # the high or low differs from the outside source; the open, close and volume
    # match (a fault no engine reads: :data:`UNREAD_FAULTS`)
    "bad_range": _PRICE_CODES,
    # a stretch at the wrong scale (x100, a precision shift)
    "scale_error": ("DQ106", "DQ202", "DQ205"),
    # a stretch of another instrument's or a stale vendor's prices
    "wrong_history": ("DQ202", "DQ205", "DQ206"),
    # bars on the wrong dates
    "date_shift": ("DQ105", "DQ206"),
    # a bar for a day the security did not trade: a carry, a repeat, a non-session
    "phantom_bar": ("DQ103", "DQ105", "DQ501", "DQ502"),
    # a session it traded with no bar. DQ304 too: a feed that stopped while the
    # security trades leaves each session after it a missing bar, and a verifier
    # judging one session may name either (decided 2026-12-02, #267).
    "missing_bar": ("DQ301", "DQ302", "DQ303", "DQ304", "DQ305"),
    # the feed stopped or repeats while the security trades
    "stale_feed": ("DQ301", "DQ303", "DQ304", "DQ501", "DQ502"),
    # the volume differs from the outside source
    "bad_volume": ("DQ107", "DQ401", "DQ402", "DQ403"),
    # a split happened and is not recorded; the bars are as traded
    "unreported_split": ("DQ203", "DQ601"),
    # a recorded split on the wrong date, with the wrong ratio, or that never was
    "split_misdated": ("DQ701",),
    "split_wrong": ("DQ702", "DQ703", "DQ704"),
    # a recorded distribution that is wrong
    "dividend_wrong": ("DQ705",),
}
#: Faults no engine reads (decided 2026-12-09, #267). The recall line and its error
#: count leave them out, and the gate reports both engines' recall on them on a line
#: of their own; precision is judged as on any fault. ``bad_range``: the price
#: table's checks keep every stored high and low around the bar's open and close, so
#: nothing read from the stored series alone can show a range that is too narrow or
#: too wide; only another source can. Counted, each would add the same miss to both
#: engines' recall and say nothing about which finds more, and one drawn at random
#: (a weight near 1,400) decides the pooled line on its own.
UNREAD_FAULTS: tuple[str, ...] = ("bad_range",)

#: What a verifier may find on a bar that is right: it matches the source; no bar,
#: and the security did not trade; a move the source confirms.
BAR_FACTS = ("matches_source", "no_trading", "real_move")

#: What a verifier may find on a statement period. Any statement code whose scope
#: names the wrong value or period is right: on statements the codes are
#: symptoms (a wrong revenue breaks an identity, jumps and ties at once).
STATEMENT_FAULTS = (
    "wrong_value",
    "scale_error",
    "ytd_as_quarter",
    "missing_period",
    "wrong_period",
    "duplicate_period",
    "stale_filer",
)
#: Right: the stored values match the filing; or they reproduce the filing
#: faithfully where the filing itself breaks an identity or a tie (decision 2,
#: 2026-11-23: not a data error).
STATEMENT_FACTS = ("matches_filing", "filing_fact", "no_filing")

#: The line items every statement unit's worksheet asks for, by statement. Each
#: unit adds the items any engine named on it, and two drawn at random, so the
#: list does not tell the verifier which items an engine named.
CORE_ITEMS: dict[str, tuple[str, ...]] = {
    "income": ("revenue", "net_income", "weighted_average_shares"),
    "balance_sheet": (
        "total_assets",
        "total_liabilities",
        "total_equity_parent",
        "cash_and_equivalents",
        "shares_outstanding",
    ),
    "cash_flow": ("net_cash_operating",),
}
RANDOM_ITEMS = 2


# ---------------------------------------------------------------------------
# The design
# ---------------------------------------------------------------------------

#: A unit: (security_id, date, period_type). period_type is None on bars.
Unit = tuple[int, dt.date, Optional[str]]


def unit_text(seed: int, domain: str, unit: Unit, salt: str = "") -> str:
    sid, day, period_type = unit
    return f"{seed}|{domain}|{sid}|{period_type or ''}|{day.isoformat()}{salt}"


def unit_hash(seed: int, domain: str, unit: Unit, salt: str = "") -> float:
    """The unit's draw, uniform on [0, 1): :data:`HASH_DIGITS` hex digits of the
    MD5 of :func:`unit_text`. :func:`_sql_hash` computes the same in Postgres."""
    digest = hashlib.md5(unit_text(seed, domain, unit, salt).encode()).hexdigest()
    return int(digest[:HASH_DIGITS], 16) / HASH_SCALE


def _sql_hash(sid: str, day: str, period_type: str = "''") -> str:
    """:func:`unit_hash` in SQL, over the named columns; ``%(seed)s`` and
    ``%(domain)s`` are parameters."""
    text = (
        f"%(seed)s::text || '|' || %(domain)s || '|' || {sid}::text || '|' || "
        f"coalesce({period_type}, '') || '|' || to_char({day}, 'YYYY-MM-DD')"
    )
    return (
        f"(('x' || substr(md5({text}), 1, {HASH_DIGITS}))::bit({4 * HASH_DIGITS})"
        f"::bigint::float8 / {HASH_SCALE!r})"
    )


@dataclass(frozen=True)
class Targets:
    """How many units each stratum should give, in expectation."""

    per_code: int  # each dorq code, at warn and above
    errors: int  # dorq at error, over every code
    withheld: int  # dorq's reports the statements ingest withholds
    per_check: int  # each SQL check, new and standing each
    random: int  # units neither engine keyed
    near: int  # of those, near the thresholds (bars)

    def of(self, stratum: str) -> int:
        if stratum == "dorq:error":
            return self.errors
        if stratum == "dorq:withheld":
            return self.withheld
        if stratum.startswith("dorq:"):
            return self.per_code
        if stratum.startswith("sql:"):
            return self.per_check
        if stratum == "none:near":
            return self.near
        return self.random


DEFAULT_TARGETS = {
    "bars": Targets(
        per_code=8, errors=25, withheld=0, per_check=10, random=40, near=25
    ),
    "statements": Targets(
        per_code=6, errors=20, withheld=10, per_check=6, random=30, near=0
    ),
}


def rates(sizes: dict[str, int], targets: Targets) -> dict[str, float]:
    """Each stratum's rate: its target over its frame, at most 1."""
    out = {}
    for stratum, n_frame in sizes.items():
        want = targets.of(stratum)
        out[stratum] = min(1.0, want / n_frame) if n_frame and want > 0 else 0.0
    return out


def inclusion(strata: Iterable[str], rate: dict[str, float]) -> float:
    """A unit's inclusion probability: the largest rate of its strata."""
    return max((rate.get(s, 0.0) for s in strata), default=0.0)


def draw_units(
    members: dict[Unit, set[str]], rate: dict[str, float], seed: int, domain: str
) -> dict[Unit, float]:
    """The engines' units drawn, with their inclusion probabilities."""
    out = {}
    for unit, strata in members.items():
        p = inclusion(strata, rate)
        if p > 0 and unit_hash(seed, domain, unit) < p:
            out[unit] = p
    return out


def second_subset(units: Sequence[Unit], seed: int, domain: str) -> set[Unit]:
    """The units drawn for the blind second verification: the tenth of the cycle
    (rounded up) with the smallest second hash."""
    if not units:
        return set()
    k = math.ceil(SECOND_SHARE * len(units))
    ranked = sorted(units, key=lambda u: unit_hash(seed, domain, u, "|second"))
    return set(ranked[:k])


# ---------------------------------------------------------------------------
# Statistics: weighted proportions, the paired test, calibration
# ---------------------------------------------------------------------------


def kish(weights: Sequence[float]) -> float:
    """Kish's effective sample size: (sum w)^2 / sum w^2. n for equal weights."""
    total = sum(weights)
    squares = sum(w * w for w in weights)
    return total * total / squares if squares else 0.0


def wilson(p: float, n: float, z: float = Z_TWO_SIDED_95) -> tuple[float, float]:
    """The Wilson score interval for a proportion ``p`` on ``n`` (effective)
    observations."""
    if n <= 0:
        return 0.0, 1.0
    z2 = z * z
    denom = 1 + z2 / n
    centre = (p + z2 / (2 * n)) / denom
    half = z * math.sqrt(max(0.0, p * (1 - p) / n + z2 / (4 * n * n))) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


@dataclass
class Estimate:
    """A weighted proportion: Hajek's ratio, with a Wilson interval on Kish's
    effective n."""

    hits: float = 0.0  # weighted
    total: float = 0.0  # weighted
    count: int = 0  # unweighted
    weights: list[float] = field(default_factory=list)

    def add(self, hit: bool, weight: float = 1.0) -> None:
        self.hits += weight if hit else 0.0
        self.total += weight
        self.count += 1
        self.weights.append(weight)

    @property
    def value(self) -> Optional[float]:
        return self.hits / self.total if self.total else None

    @property
    def n_eff(self) -> float:
        return kish(self.weights)

    @property
    def interval(self) -> Optional[tuple[float, float]]:
        if self.value is None:
            return None
        return wilson(self.value, self.n_eff)

    def as_dict(self) -> dict:
        low_high = self.interval
        return {
            "value": self.value,
            "low": low_high[0] if low_high else None,
            "high": low_high[1] if low_high else None,
            "count": self.count,
            "n_eff": round(self.n_eff, 2),
        }


def newcombe_paired(
    a: float, b: float, c: float, d: float, n_eff: float, z: float = Z_ONE_SIDED_95
) -> Optional[tuple[float, float, float]]:
    """The difference of two paired proportions, (b - c) / (a + b + c + d), with
    Newcombe's hybrid score interval (1998, method 10) at ``z``. The cells are
    weighted sums: a both, b the first only, c the second only, d neither; the
    Wilson bounds use the effective n. Returns (difference, lower, upper)."""
    total = a + b + c + d
    if total <= 0:
        return None
    p1, p2 = (a + b) / total, (a + c) / total
    l1, u1 = wilson(p1, n_eff, z)
    l2, u2 = wilson(p2, n_eff, z)
    denom = (a + b) * (c + d) * (a + c) * (b + d)
    phi = (a * d - b * c) / math.sqrt(denom) if denom > 0 else 0.0
    delta = p1 - p2
    lower = delta - math.sqrt(
        max(0.0, (p1 - l1) ** 2 - 2 * phi * (p1 - l1) * (u2 - p2) + (u2 - p2) ** 2)
    )
    upper = delta + math.sqrt(
        max(0.0, (u1 - p1) ** 2 - 2 * phi * (u1 - p1) * (p2 - l2) + (p2 - l2) ** 2)
    )
    return delta, lower, upper


def mcnemar_one_sided(first_only: int, second_only: int) -> float:
    """The exact one-sided McNemar p-value that the first engine finds more:
    P(Binomial(b + c, 1/2) >= b), on unweighted discordant counts. 1 with none."""
    n = first_only + second_only
    if n == 0:
        return 1.0
    return sum(math.comb(n, i) for i in range(first_only, n + 1)) / 2**n


def ece(points: Sequence[tuple[float, bool, float]], bins: int = 10) -> Optional[float]:
    """Expected calibration error over (p_error, right, weight) points: the
    weighted mean |mean p - observed rate| over ``bins`` equal-width bins, each
    weighted by its share of the weight. dorq-eval's measure, weighted."""
    total = sum(w for _, _, w in points)
    if not total:
        return None
    sums: dict[int, list[float]] = {}
    for p, hit, w in points:
        k = min(bins - 1, max(0, int(p * bins)))
        acc = sums.setdefault(k, [0.0, 0.0, 0.0])
        acc[0] += w * p
        acc[1] += w * (1.0 if hit else 0.0)
        acc[2] += w
    return sum(
        (acc[2] / total) * abs(acc[0] / acc[2] - acc[1] / acc[2])
        for acc in sums.values()
    )


# ---------------------------------------------------------------------------
# The frame
# ---------------------------------------------------------------------------


@dataclass
class Night:
    """The night a cycle samples, and when its engines' outputs are read as of."""

    domain: str
    shadow_file: Path
    as_of: dt.date
    run_id: Optional[int] = None
    dorq_version: str = ""
    # The fafnir that ran the night, whose SQL checks the cycle compares; recorded
    # in the run's params since 3.9.0, so "" for a night before it.
    fafnir_version: str = ""
    state_at: Optional[dt.datetime] = None
    previous_start: Optional[dt.datetime] = None
    since: Optional[dt.date] = None  # bars: the window reported

    @classmethod
    def of(cls, db: Database, domain: str, shadow_file: Path) -> "Night":
        as_of = cmp._date(Path(shadow_file).stem)
        if as_of is None:
            raise ValueError(f"{shadow_file}: not a dated shadow file")
        endpoint = (
            engine.WATERMARK_SHADOW
            if domain == "bars"
            else dorq_statements.ENDPOINT_SHADOW
        )
        run = engine.night_run(db, endpoint, as_of) or {}
        params = run.get("params") or {}
        since = cmp._date(run.get("since")) or run.get("window_from")
        return cls(
            domain=domain,
            shadow_file=Path(shadow_file),
            as_of=as_of,
            run_id=run.get("ingestion_run_id"),
            dorq_version=str(params.get("dorq_version") or ""),
            fafnir_version=str(params.get("fafnir_version") or ""),
            state_at=run.get("started_at"),
            previous_start=engine.previous_night_start(db, endpoint, as_of),
            since=since,
        )


@dataclass
class Frame:
    """The engines' units with their strata, the sizes of every stratum, and the
    volume each engine would have written."""

    night: Night
    members: dict[Unit, set[str]] = field(default_factory=dict)
    sizes: dict[str, int] = field(default_factory=dict)
    volume: dict = field(default_factory=dict)

    def add(self, unit: Unit, stratum: str) -> None:
        self.members.setdefault(unit, set()).add(stratum)

    def count_sizes(self) -> None:
        sizes: dict[str, int] = {}
        for strata in self.members.values():
            for s in strata:
                sizes[s] = sizes.get(s, 0) + 1
        self.sizes.update(sorted(sizes.items()))


def _keyed_bar_units(r: cmp.Report) -> list[Unit]:
    if r.security_id is not None:
        return [(r.security_id, r.first, None)]
    return [(m, r.first, None) for m in r.members]


def _bars_sql_flags(db: Database, night: Night) -> list[dict]:
    """The SQL bar checks' flags at warn and above open when dorq's run started."""
    return db.fetchall(
        """
        SELECT dq_flag_id, check_name, security_id, severity, detected_at,
               COALESCE(record_key->>'trade_date', record_key->>'last_date')::date AS d
          FROM ops.data_quality_flag
         WHERE check_name = ANY(%(checks)s) AND security_id IS NOT NULL
           AND severity IN ('warn', 'error')
           AND detected_at <= COALESCE(%(t)s::timestamptz, 'infinity')
           AND (resolved_at IS NULL
                OR resolved_at > COALESCE(%(t)s::timestamptz, 'infinity'))
           AND (accepted_at IS NULL
                OR accepted_at > COALESCE(%(t)s::timestamptz, 'infinity'))
        """,
        {"checks": list(cmp.SUCCESSORS), "t": night.state_at},
    )


def _is_new(detected_at, night: Night) -> bool:
    return night.previous_start is not None and detected_at > night.previous_start


def bars_frame(db: Database, night: Night) -> Frame:
    """The engines' units of a bars night, by stratum, and the volume as written."""
    out = Frame(night)
    keys: set[tuple] = set()
    for record in engine.read_records(night.shadow_file):
        r = cmp.Report.of(record)
        if r is None or r.severity not in SEVERE:
            continue
        keys.add(r.key)
        for unit in _keyed_bar_units(r):
            out.add(unit, f"dorq:{r.code}")
            if r.severity == "error":
                out.add(unit, "dorq:error")
    sql_new = 0
    flags = _bars_sql_flags(db, night)
    for f in flags:
        if f["d"] is None:
            continue
        new = _is_new(f["detected_at"], night)
        sql_new += new
        out.add(
            (int(f["security_id"]), f["d"], None),
            f"sql:{f['check_name']}:{'new' if new else 'standing'}",
        )
    previous = cmp.previous_shadow_file(night.shadow_file)
    dorq_new = None
    if previous is not None:
        before = {
            engine.condition_key(x)
            for x in engine.read_records(previous)
            if "check_name" in x
        }
        dorq_new = len(keys - before)
    out.volume = _volume(len(keys), dorq_new, len(flags), sql_new, previous)
    out.count_sizes()
    return out


def _statement_unit(sid: int, period_type: Optional[str], day: dt.date) -> Unit:
    return (sid, day, period_type if period_type in ("annual", "quarter") else "-")


def _statements_sql_flags(db: Database, night: Night) -> tuple[int, list[dict]]:
    """The thirteen SQL checks' flags at warn and above open when dorq's run
    started: how many, and those placed as `dq export-labels` places them."""
    from fafnir.dq import labels as lb

    rows = db.fetchall(
        """
        SELECT dq_flag_id, check_name, security_id, table_name, record_key, detail,
               severity, detected_at,
               COALESCE(%(t)s::timestamptz, now()) AS decided_at
          FROM ops.data_quality_flag
         WHERE check_name = ANY(%(checks)s) AND security_id IS NOT NULL
           AND severity IN ('warn', 'error')
           AND detected_at <= COALESCE(%(t)s::timestamptz, now())
           AND (resolved_at IS NULL OR resolved_at > COALESCE(%(t)s::timestamptz, now()))
           AND (accepted_at IS NULL OR accepted_at > COALESCE(%(t)s::timestamptz, now()))
        """,
        {"checks": list(cst.SUCCESSORS), "t": night.state_at},
    )
    return len(rows), [
        {**f, "placed": where} for f, where in lb.place_statement_flags(db, rows)
    ]


def statements_frame(db: Database, night: Night) -> Frame:
    """The engines' units of a statements night, by stratum, and the volume as
    written. The night's file is read a row at a time (#219)."""
    out = Frame(night)
    accepted = cst.AcceptedPredecessors.load(db, night.state_at)
    written: set[int] = set()
    # New against the previous night by condition atoms (fafnir DE-16).
    previous = cmp.previous_shadow_file(night.shadow_file)
    before = set(cst._atom_hashes(previous)) if previous is not None else None
    written_new: set[int] = set()
    for record in engine.read_records(night.shadow_file):
        r = cst.StatementReport.of(record)
        if r is None or r.security_id is None or r.severity not in SEVERE:
            continue
        unit = _statement_unit(r.security_id, r.period_type, r.first)
        if accepted.carries(r):
            out.add(unit, "dorq:withheld")
            continue
        written.add(cst._key_hash(r.key))
        if before is not None and cst.is_new(record, before):
            written_new.add(cst._key_hash(r.key))
        out.add(unit, f"dorq:{r.code}")
        if r.severity == "error":
            out.add(unit, "dorq:error")
    del accepted
    sql_standing, flags = _statements_sql_flags(db, night)
    sql_new = 0
    for f in flags:
        code, scope, first, _last = f["placed"]
        new = _is_new(f["detected_at"], night)
        sql_new += new
        out.add(
            _statement_unit(int(f["security_id"]), scope.get("period_type"), first),
            f"sql:{f['check_name']}:{'new' if new else 'standing'}",
        )
    dorq_new = len(written_new) if previous is not None else None
    out.volume = _volume(len(written), dorq_new, sql_standing, sql_new, previous)
    out.count_sizes()
    return out


def _volume(dorq_standing, dorq_new, sql_standing, sql_new, previous) -> dict:
    """What each engine would have put in the queue: its conditions at warn and
    above (dorq's as written), standing and new against the previous night."""

    def ratio(a, b):
        return a / b if a is not None and b else None

    return {
        "standing": {
            "dorq": dorq_standing,
            "sql": sql_standing,
            "ratio": ratio(dorq_standing, sql_standing),
        },
        "new": {
            "dorq": dorq_new,
            "sql": sql_new if previous is not None else None,
            "ratio": ratio(dorq_new, sql_new) if previous is not None else None,
            "previous": previous.name if previous is not None else None,
        },
        "bar": VOLUME_BAR,
    }


# The units neither engine keyed, in SQL. ``tmp_audit_engine`` holds the engines'.

_ENGINE_TEMP = """
CREATE TEMP TABLE IF NOT EXISTS tmp_audit_engine (
    security_id bigint, d date, period_type text
) ON COMMIT DROP
"""

_BARS_NEITHER = """
WITH sessions AS (
    SELECT trade_date AS d FROM ref.trading_calendar
     WHERE exchange_code = %(exchange)s AND is_open
       AND trade_date BETWEEN %(lo)s AND %(hi)s
), trading AS (
    -- securities fed in the sessions before the window, with their density
    SELECT p.security_id, count(*)::float8 / %(look)s AS density
      FROM core.daily_price p
      JOIN ref.trading_calendar c ON c.exchange_code = %(exchange)s
           AND c.trade_date = p.trade_date AND c.is_open
     WHERE p.trade_date BETWEEN %(look_lo)s AND %(look_hi)s
     GROUP BY 1
), bars AS (
    SELECT p.security_id, p.trade_date AS d,
           abs(p.close / NULLIF(lag(p.close) OVER w, 0) - 1) AS move
      FROM core.daily_price p
     WHERE p.trade_date BETWEEN %(look_lo)s AND %(hi)s
    WINDOW w AS (PARTITION BY p.security_id ORDER BY p.trade_date)
), units AS (
    SELECT security_id, d, COALESCE(move BETWEEN %(move_lo)s AND %(move_hi)s, false) AS near
      FROM bars WHERE d BETWEEN %(lo)s AND %(hi)s
    UNION ALL
    SELECT t.security_id, s.d, t.density BETWEEN %(density_lo)s AND %(density_hi)s
      FROM trading t
     CROSS JOIN sessions s
      JOIN core.security sec ON sec.security_id = t.security_id
     WHERE NOT EXISTS (SELECT 1 FROM core.daily_price p
                        WHERE p.security_id = t.security_id AND p.trade_date = s.d)
       AND (sec.delisted_date IS NULL OR sec.delisted_date >= s.d)
       AND (sec.feed_frozen_on IS NULL OR sec.feed_frozen_on > s.d)
), neither AS (
    SELECT u.security_id, u.d, NULL::text AS period_type, u.near FROM units u
     WHERE NOT EXISTS (SELECT 1 FROM tmp_audit_engine e
                        WHERE e.security_id = u.security_id AND e.d = u.d)
)
"""

_STATEMENTS_NEITHER = """
WITH periods AS (
    SELECT security_id, period_type, fiscal_date FROM core.income_statement
    UNION
    SELECT security_id, period_type, fiscal_date FROM core.balance_sheet
    UNION
    SELECT security_id, period_type, fiscal_date FROM core.cash_flow_statement
), neither AS (
    SELECT p.security_id, p.fiscal_date AS d, p.period_type, false AS near
      FROM periods p
     WHERE NOT EXISTS (SELECT 1 FROM tmp_audit_engine e
                        WHERE e.security_id = p.security_id
                          AND e.period_type = p.period_type
                          AND e.d = p.fiscal_date)
)
"""


def _load_engine_units(db: Database, units: Iterable[Unit]) -> None:
    with db.conn.cursor() as cur:
        cur.execute(_ENGINE_TEMP)
        cur.execute("TRUNCATE tmp_audit_engine")
        with cur.copy(
            "COPY tmp_audit_engine (security_id, d, period_type) FROM STDIN"
        ) as copy:
            for sid, day, period_type in units:
                copy.write_row((sid, day, period_type))


def neither_units(
    db: Database,
    frame: Frame,
    targets: Targets,
    seed: int,
    *,
    exchange_code: str,
) -> tuple[dict[str, int], dict[Unit, tuple[float, list[str]]]]:
    """The strata of units neither engine keyed, and those drawn, each with its
    inclusion probability and strata. Run inside a transaction (a temp table)."""
    night = frame.night
    _load_engine_units(db, frame.members)
    if night.domain == "bars":
        lo = night.since or night.as_of
        look = db.fetchall(
            """
            SELECT trade_date FROM ref.trading_calendar
             WHERE exchange_code = %s AND is_open AND trade_date < %s
             ORDER BY trade_date DESC LIMIT %s
            """,
            (exchange_code, lo, DENSITY_SESSIONS),
        )
        days = [r["trade_date"] for r in look] or [lo]
        sql = _BARS_NEITHER
        params = {
            "exchange": exchange_code,
            "lo": lo,
            "hi": night.as_of,
            "look_lo": min(days),
            "look_hi": max(days),
            "look": max(1, len(look)),
            "move_lo": NEAR_MOVE[0],
            "move_hi": NEAR_MOVE[1],
            "density_lo": NEAR_DENSITY[0],
            "density_hi": NEAR_DENSITY[1],
        }
    else:
        sql = _STATEMENTS_NEITHER
        params = {}
    params.update({"seed": seed, "domain": night.domain})
    counts = db.fetchone(
        sql + "SELECT count(*) AS n, count(*) FILTER (WHERE near) AS near FROM neither",
        params,
    )
    sizes = {"none:random": int(counts["n"] or 0)}
    if night.domain == "bars":
        sizes["none:near"] = int(counts["near"] or 0)
    rate = rates(sizes, targets)
    p_random, p_near = rate.get("none:random", 0.0), rate.get("none:near", 0.0)
    rows = db.fetchall(
        sql + f"""
        SELECT security_id, d, period_type, near FROM neither
         WHERE {_sql_hash("security_id", "d", "period_type")}
               < CASE WHEN near THEN greatest(%(p_random)s, %(p_near)s)
                      ELSE %(p_random)s END
        """,
        {**params, "p_random": p_random, "p_near": p_near},
    )
    drawn = {}
    for row in rows:
        unit = (int(row["security_id"]), row["d"], row["period_type"])
        strata = ["none:random"] + (["none:near"] if row["near"] else [])
        drawn[unit] = (inclusion(strata, rate), strata)
    return sizes, drawn


# ---------------------------------------------------------------------------
# The snapshot: what the verifier is shown, and what the engines said
# ---------------------------------------------------------------------------


def _securities(db: Database, units: Sequence[Unit]) -> dict[int, dict]:
    """The securities' rows, with the CIK and company name fafnir resolves
    (``repository.security_identities``, #319) in place of the master's: a
    verifier sent to the master's CIK reads another registrant's filings when it is
    the stale value an FMP mint left (XTER, 2026-12-03-bars)."""
    ids = sorted({u[0] for u in units})
    rows = db.fetchall(
        """
        SELECT security_id, primary_symbol, company_name, exchange_code, cik,
               asset_type, is_etf, is_fund, delisted_date, feed_frozen_on
          FROM core.security WHERE security_id = ANY(%s)
        """,
        (ids,),
    )
    identity = repo.security_identities(db, ids)
    out = {}
    for r in rows:
        sid = int(r["security_id"])
        who = identity.get(sid) or {}
        out[sid] = {
            **r,
            "cik": who.get("cik") or r["cik"],
            "company_name": who.get("company_name") or r["company_name"],
            "cik_conflict": bool(who.get("cik_conflict")),
            "master_cik": who.get("master_cik"),
            "master_company_name": who.get("master_company_name"),
        }
    return out


def _tickers(db: Database, units: Sequence[Unit]) -> dict[tuple, list[str]]:
    rows = db.fetchall(
        """
        SELECT u.sid, u.d, x.symbol
          FROM unnest(%s::bigint[], %s::date[]) AS u(sid, d)
          JOIN core.symbol_xref x ON x.security_id = u.sid
               AND x.valid_from <= u.d AND (x.valid_to IS NULL OR x.valid_to >= u.d)
         ORDER BY x.is_primary DESC, x.symbol
        """,
        ([u[0] for u in units], [u[1] for u in units]),
    )
    out: dict[tuple, list[str]] = {}
    for r in rows:
        out.setdefault((int(r["sid"]), r["d"]), []).append(r["symbol"])
    return out


def _num(value):
    if value is None:
        return None
    f = float(value)
    return int(f) if f.is_integer() and abs(f) < 1e15 else f


def bars_data(db: Database, units: Sequence[Unit], exchange_code: str) -> dict:
    """Per unit, the data as it stands: the security, its tickers that day, the
    bar (or none), five bars either side, the corporate actions within a month,
    and whether the day was a session."""
    if not units:
        return {}
    securities = _securities(db, units)
    tickers = _tickers(db, units)
    sids, days = [u[0] for u in units], [u[1] for u in units]
    bars = db.fetchall(
        """
        SELECT u.sid, u.d, p.trade_date, p.open, p.high, p.low, p.close, p.volume,
               p.source, p.loaded_at
          FROM unnest(%s::bigint[], %s::date[]) AS u(sid, d)
          JOIN core.daily_price p ON p.security_id = u.sid
               AND p.trade_date BETWEEN u.d - 21 AND u.d + 21
         ORDER BY u.sid, u.d, p.trade_date
        """,
        (sids, days),
    )
    actions = db.fetchall(
        f"""
        SELECT u.sid, u.d, a.action_type, a.ex_date, a.split_numerator,
               a.split_denominator, a.dividend_amount, a.source
          FROM unnest(%s::bigint[], %s::date[]) AS u(sid, d)
          JOIN core.corporate_action a ON a.security_id = u.sid
               AND a.ex_date BETWEEN u.d - {ACTION_REACH_DAYS:d}
                                 AND u.d + {ACTION_REACH_DAYS:d}
         ORDER BY u.sid, u.d, a.ex_date
        """,
        (sids, days),
    )
    sessions = {
        r["trade_date"]: bool(r["is_open"])
        for r in db.fetchall(
            "SELECT trade_date, is_open FROM ref.trading_calendar"
            " WHERE exchange_code = %s AND trade_date = ANY(%s)",
            (exchange_code, sorted(set(days))),
        )
    }
    near: dict[tuple, list[dict]] = {}
    for b in bars:
        near.setdefault((int(b["sid"]), b["d"]), []).append(b)
    acts: dict[tuple, list[dict]] = {}
    for a in actions:
        acts.setdefault((int(a["sid"]), a["d"]), []).append(
            {
                "type": a["action_type"],
                "ex_date": a["ex_date"].isoformat(),
                "ratio": (
                    f"{_num(a['split_numerator'])}:{_num(a['split_denominator'])}"
                    if a["split_numerator"] is not None
                    else None
                ),
                "amount": _num(a["dividend_amount"]),
                "source": a["source"],
            }
        )
    out = {}
    for unit in units:
        sid, day, _ = unit
        sec = securities.get(sid) or {}
        rows = near.get((sid, day), [])
        bar = next((b for b in rows if b["trade_date"] == day), None)
        before = [b for b in rows if b["trade_date"] < day][-NEIGHBOUR_BARS:]
        after = [b for b in rows if b["trade_date"] > day][:NEIGHBOUR_BARS]
        out[unit] = {
            **_security_data(sec, tickers.get((sid, day))),
            "date": day.isoformat(),
            "session": sessions.get(day),
            "bar": _bar(bar),
            "before": [_bar(b, short=True) for b in before],
            "after": [_bar(b, short=True) for b in after],
            "actions": acts.get((sid, day), []),
        }
    return out


def _security_data(sec: dict, tickers: Optional[list[str]]) -> dict:
    return {
        "ticker": (tickers or [None])[0] or sec.get("primary_symbol"),
        "tickers": tickers or [],
        "company": sec.get("company_name"),
        "exchange": sec.get("exchange_code"),
        "cik": sec.get("cik"),
        # Only where the master disagrees: the CIK above is Sharadar's, and this is
        # the one core.security still holds (#319).
        **(
            {
                "cik_master": sec.get("master_cik"),
                "company_master": sec.get("master_company_name"),
            }
            if sec.get("cik_conflict")
            else {}
        ),
        "asset_type": sec.get("asset_type"),
        "is_etf": sec.get("is_etf"),
        "is_fund": sec.get("is_fund"),
        "delisted": _iso(sec.get("delisted_date")),
        "feed_frozen_on": _iso(sec.get("feed_frozen_on")),
    }


def _iso(value) -> Optional[str]:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _bar(b: Optional[dict], *, short: bool = False) -> Optional[dict]:
    if b is None:
        return None
    if short:
        return {
            "date": b["trade_date"].isoformat(),
            "close": _num(b["close"]),
            "volume": _num(b["volume"]),
        }
    return {
        "open": _num(b["open"]),
        "high": _num(b["high"]),
        "low": _num(b["low"]),
        "close": _num(b["close"]),
        "volume": _num(b["volume"]),
        "source": b["source"],
        "loaded_at": _iso(b["loaded_at"]),
    }


_STATEMENT_META = {
    "security_id",
    "vendor_key",
    "period_type",
    "fiscal_date",
    "calendar_date",
    "fiscal_year",
    "fiscal_period",
    "period_start_date",
    "version_no",
    "known_from",
    "known_to",
    "knowledge_source",
    "filing_date",
    "loaded_at",
    "superseded_at",
    "reported_currency",
    "content_hash",
    "extra",
    "source",
    "ingestion_run_id",
}


def statement_items(db: Database) -> dict[str, list[str]]:
    """The line items of each statement, as ref.statement_line_item names them."""
    out: dict[str, list[str]] = {}
    for r in db.fetchall(
        "SELECT statement, column_name FROM ref.statement_line_item"
        " ORDER BY statement, column_name"
    ):
        out.setdefault(r["statement"], []).append(r["column_name"])
    return out


def items_to_verify(
    unit: Unit,
    named: Iterable[tuple[Optional[str], str]],
    all_items: dict[str, list[str]],
    seed: int,
) -> dict[str, list[str]]:
    """The line items a statement unit's worksheet asks for, by statement: the
    core set, the items an engine named (an item with no statement goes to each
    statement that has it), and :data:`RANDOM_ITEMS` more of each statement,
    drawn by the seed."""
    if unit[2] == "-":
        return {}
    out = {s: set(items) for s, items in CORE_ITEMS.items()}
    for statement, item in named:
        for s, items in all_items.items():
            if item in items and statement in (None, s):
                out.setdefault(s, set()).add(item)
    for s, items in all_items.items():
        rest = sorted(
            (i for i in items if i not in out.get(s, ())),
            key=lambda i: hashlib.md5(
                f"{unit_text(seed, 'statements', unit)}|{s}|{i}".encode()
            ).hexdigest(),
        )
        out.setdefault(s, set()).update(rest[:RANDOM_ITEMS])
    return {s: sorted(v) for s, v in sorted(out.items())}


def statements_data(
    db: Database, units: Sequence[Unit], verify: dict[Unit, dict[str, list[str]]]
) -> dict:
    """Per unit, the data as it stands: the security, the periods on file within
    two years, and for a period every version of each statement with the values
    of the items to verify."""
    if not units:
        return {}
    securities = _securities(db, units)
    tickers = _tickers(db, units)
    sids = [u[0] for u in units]
    days = [u[1] for u in units]
    pts = [u[2] for u in units]
    periods = db.fetchall(
        """
        SELECT u.sid, u.d, s.period_type, s.fiscal_date, s.fiscal_year,
               s.fiscal_period, min(s.filing_date) AS filed, max(s.version_no) AS versions
          FROM unnest(%s::bigint[], %s::date[]) AS u(sid, d)
          JOIN core.income_statement s ON s.security_id = u.sid
               AND s.fiscal_date BETWEEN u.d - 731 AND u.d + 731
         GROUP BY 1, 2, 3, 4, 5, 6
         ORDER BY 1, 2, 4, 3
        """,
        (sids, days),
    )
    by_unit_periods: dict[tuple, list[dict]] = {}
    for p in periods:
        by_unit_periods.setdefault((int(p["sid"]), p["d"]), []).append(
            {
                "period_type": p["period_type"],
                "fiscal_date": p["fiscal_date"].isoformat(),
                "fiscal_year": p["fiscal_year"],
                "fiscal_period": p["fiscal_period"],
                "filed": _iso(p["filed"]),
                "versions": p["versions"],
            }
        )
    versions: dict[tuple, dict[str, list[dict]]] = {}
    for statement, table in dorq_statements.STATEMENT_TABLE.items():
        rows = db.fetchall(
            f"""
            SELECT u.sid, u.d, u.pt, to_jsonb(s) AS row
              FROM unnest(%s::bigint[], %s::date[], %s::text[]) AS u(sid, d, pt)
              JOIN {table} s ON s.security_id = u.sid AND s.fiscal_date = u.d
                   AND s.period_type = u.pt
             ORDER BY u.sid, u.d, s.version_no
            """,
            (sids, days, pts),
        )
        for r in rows:
            unit = (int(r["sid"]), r["d"], r["pt"])
            row = r["row"]
            wanted = verify.get(unit, {}).get(statement, [])
            versions.setdefault(unit, {}).setdefault(statement, []).append(
                {
                    "version_no": row.get("version_no"),
                    "known_from": row.get("known_from"),
                    "filing_date": row.get("filing_date"),
                    "fiscal_year": row.get("fiscal_year"),
                    "fiscal_period": row.get("fiscal_period"),
                    "currency": row.get("reported_currency"),
                    "source": row.get("source"),
                    "values": {i: row.get(i) for i in wanted},
                }
            )
    out = {}
    for unit in units:
        sid, day, period_type = unit
        sec = securities.get(sid) or {}
        out[unit] = {
            **_security_data(sec, tickers.get((sid, day))),
            "fiscal_date": day.isoformat(),
            "period_type": period_type,
            "periods": by_unit_periods.get((sid, day), []),
            "statements": versions.get(unit, {}),
            "items": verify.get(unit, {}),
        }
    return out


def _bars_engines(db: Database, night: Night, units: Sequence[Unit]) -> dict:
    """Per unit, what each engine said about it: dorq's reports on the security
    that cover the date within the slack, every severity; the SQL checks' flags
    within the slack detected by the run's start, in whatever state."""
    slack = dt.timedelta(days=SLACK_DAYS)
    wanted = {u[0] for u in units}
    reports: dict[int, list[cmp.Report]] = {}
    for record in engine.read_records(night.shadow_file):
        r = cmp.Report.of(record)
        if r is None:
            continue
        for sid in r.securities:
            if sid in wanted:
                reports.setdefault(sid, []).append(r)
    flags = db.fetchall(
        """
        SELECT f.dq_flag_id, f.check_name, f.security_id, f.severity, f.detected_at,
               f.resolved_at, f.accepted_at,
               COALESCE(f.record_key->>'trade_date', f.record_key->>'last_date')::date AS d
          FROM ops.data_quality_flag f
         WHERE f.check_name = ANY(%(checks)s) AND f.security_id = ANY(%(sids)s)
           AND f.detected_at <= COALESCE(%(t)s::timestamptz, 'infinity')
        """,
        {"checks": list(cmp.SUCCESSORS), "sids": sorted(wanted), "t": night.state_at},
    )
    by_sid: dict[int, list[dict]] = {}
    for f in flags:
        if f["d"] is not None:
            by_sid.setdefault(int(f["security_id"]), []).append(f)
    out = {}
    for unit in units:
        sid, day, _ = unit
        dorq = [
            {
                "code": r.code,
                "check": r.check_name,
                "severity": r.severity,
                "p_error": r.p_error,
                "first": r.first.isoformat(),
                "last": r.last.isoformat(),
                "keyed": r.first == day,
                "cohort": r.security_id is None,
            }
            for r in reports.get(sid, ())
            if r.covers(day, slack)
        ]
        sql = [
            {
                "id": int(f["dq_flag_id"]),
                "check": f["check_name"],
                "severity": f["severity"],
                "date": f["d"].isoformat(),
                "keyed": f["d"] == day,
                "open": _open_at(f, night.state_at),
                "new": _is_new(f["detected_at"], night),
            }
            for f in by_sid.get(sid, ())
            if abs(f["d"] - day) <= slack
        ]
        out[unit] = {"dorq": dorq, "sql": sql}
    return out


def _open_at(f: dict, t: Optional[dt.datetime]) -> bool:
    def after(x):
        return x is None or (t is not None and x > t)

    return after(f["resolved_at"]) and after(f["accepted_at"])


def _covers_statement(
    sid_period: tuple[Optional[str], dt.date],
    period_type: Optional[str],
    first: dt.date,
    last: dt.date,
) -> bool:
    unit_pt, day = sid_period
    pad = dt.timedelta(days=SLACK_DAYS)
    same = unit_pt == "-" or period_type in (None, "", unit_pt)
    return same and first - pad <= day <= last + pad


def _statements_engines(db: Database, night: Night, units: Sequence[Unit]) -> dict:
    """Per unit, what each engine said about it, as for bars: dorq's reports on
    the security of the unit's period type (or none) whose fiscal dates reach the
    unit within the slack, marked when the ingest would withhold them; the SQL
    checks' flags, placed, likewise."""
    from fafnir.dq import labels as lb

    wanted: dict[int, list[Unit]] = {}
    for u in units:
        wanted.setdefault(u[0], []).append(u)
    accepted = cst.AcceptedPredecessors.load(db, night.state_at)
    out: dict[Unit, dict] = {u: {"dorq": [], "sql": []} for u in units}
    for record in engine.read_records(night.shadow_file):
        sid = record.get("security_id")
        if sid is None or int(sid) not in wanted:
            continue
        r = cst.StatementReport.of(record)
        if r is None:
            continue
        for unit in wanted[int(sid)]:
            if not _covers_statement(
                (unit[2], unit[1]), r.period_type, r.first, r.last
            ):
                continue
            keyed = _statement_unit(r.security_id, r.period_type, r.first) == unit
            out[unit]["dorq"].append(
                {
                    "code": r.code,
                    "check": r.check_name,
                    "severity": r.severity,
                    "p_error": _p_error(record),
                    "first": r.first.isoformat(),
                    "last": r.last.isoformat(),
                    "statement": r.statement,
                    "period_type": r.period_type,
                    "fiscal_year": r.fiscal_year,
                    "version_no": r.version_no,
                    "item": r.item,
                    "name": r.name,
                    "names": list(r.names),
                    "versions": list(r.versions),
                    "keyed": keyed,
                    "withheld": accepted.carries(r),
                }
            )
    del accepted
    rows = db.fetchall(
        """
        SELECT dq_flag_id, check_name, security_id, table_name, record_key, detail,
               severity, detected_at, resolved_at, accepted_at,
               COALESCE(accepted_at, resolved_at, %(t)s::timestamptz, now()) AS decided_at
          FROM ops.data_quality_flag
         WHERE check_name = ANY(%(checks)s) AND security_id = ANY(%(sids)s)
           AND detected_at <= COALESCE(%(t)s::timestamptz, now())
        """,
        {"checks": list(cst.SUCCESSORS), "sids": sorted(wanted), "t": night.state_at},
    )
    for f, (code, scope, first, last) in lb.place_statement_flags(db, rows):
        for unit in wanted.get(int(f["security_id"]), ()):
            pt = scope.get("period_type")
            if not _covers_statement((unit[2], unit[1]), pt, first, last):
                continue
            out[unit]["sql"].append(
                {
                    "id": int(f["dq_flag_id"]),
                    "check": f["check_name"],
                    "code": code,
                    "severity": f["severity"],
                    "first": first.isoformat(),
                    "last": last.isoformat(),
                    **{
                        k: scope.get(k)
                        for k in ("statement", "period_type", "version_no", "item")
                    },
                    "keyed": _statement_unit(unit[0], pt, first) == unit,
                    "open": _open_at(f, night.state_at),
                    "new": _is_new(f["detected_at"], night),
                }
            )
    return out


def _p_error(record: dict) -> Optional[float]:
    try:
        return float((record.get("detail") or {}).get("p_error"))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Drawing a cycle
# ---------------------------------------------------------------------------


@dataclass
class Cycle:
    cycle_id: str
    night: Night
    seed: int
    targets: Targets
    frame: Frame
    rate: dict[str, float]
    items: list[dict]  # in item order: unit, strata, inclusion_p, data, engines, second

    def design(self) -> dict:
        drawn: dict[str, int] = {}
        for it in self.items:
            for s in it["strata"]:
                drawn[s] = drawn.get(s, 0) + 1
        return {
            "strata": {
                s: {
                    "N": n,
                    "target": self.targets.of(s),
                    "rate": self.rate.get(s, 0.0),
                    "drawn": drawn.get(s, 0),
                }
                for s, n in self.frame.sizes.items()
            },
            "targets": self.targets.__dict__,
            "volume": self.frame.volume,
            "second_share": SECOND_SHARE,
            "slack_days": SLACK_DAYS,
            "hash": f"md5, {HASH_DIGITS} hex digits",
            "night_fafnir_version": self.night.fafnir_version or None,
        }


def draw_cycle(
    db: Database,
    domain: str,
    shadow_file: Path,
    *,
    cycle_id: str,
    seed: int,
    targets: Optional[Targets] = None,
    exchange_code: str = "NASDAQ",
) -> Cycle:
    """Draw a cycle: the frame, the design, the units, and each unit's snapshot.
    Reads only; :func:`write_cycle` stores it. Runs in one transaction (the
    neither-frame's temp table)."""
    if domain not in DOMAINS:
        raise ValueError(f"domain must be one of {DOMAINS}")
    targets = targets or DEFAULT_TARGETS[domain]
    night = Night.of(db, domain, shadow_file)
    frame = bars_frame(db, night) if domain == "bars" else statements_frame(db, night)
    rate = rates(frame.sizes, targets)
    engine_drawn = draw_units(frame.members, rate, seed, domain)
    with db.transaction():
        sizes, neither = neither_units(
            db, frame, targets, seed, exchange_code=exchange_code
        )
    frame.sizes.update(sizes)
    rate.update(rates(sizes, targets))
    drawn: dict[Unit, tuple[float, list[str]]] = {
        u: (p, sorted(frame.members[u])) for u, p in engine_drawn.items()
    }
    drawn.update(neither)
    units = sorted(drawn, key=lambda u: unit_hash(seed, domain, u))
    second = second_subset(units, seed, domain)
    if domain == "bars":
        engines = _bars_engines(db, night, units)
        data = bars_data(db, units, exchange_code)
    else:
        engines = _statements_engines(db, night, units)
        all_items = statement_items(db)
        verify = {
            u: items_to_verify(
                u,
                [
                    (x.get("statement"), x["item"])
                    for side in ("dorq", "sql")
                    for x in engines[u][side]
                    if x.get("item")
                ],
                all_items,
                seed,
            )
            for u in units
        }
        data = statements_data(db, units, verify)
    items = [
        {
            "item_no": n,
            "unit": u,
            "strata": drawn[u][1],
            "inclusion_p": drawn[u][0],
            "data": data.get(u, {}),
            "engines": engines.get(u, {"dorq": [], "sql": []}),
            "second_check": u in second,
        }
        for n, u in enumerate(units, start=1)
    ]
    return Cycle(
        cycle_id=cycle_id,
        night=night,
        seed=seed,
        targets=targets,
        frame=frame,
        rate=rate,
        items=items,
    )


def write_cycle(db: Database, cycle: Cycle, *, by: str, note: Optional[str]) -> None:
    """Store a drawn cycle and its units, in one transaction."""
    with db.transaction():
        db.execute(
            """
            INSERT INTO ops.dq_audit_cycle
                (cycle_id, domain, seed, night, shadow_file, dorq_run_id, dorq_version,
                 state_at, design, created_by, note)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
            """,
            (
                cycle.cycle_id,
                cycle.night.domain,
                cycle.seed,
                cycle.night.as_of,
                str(cycle.night.shadow_file),
                cycle.night.run_id,
                cycle.night.dorq_version or None,
                cycle.night.state_at,
                json.dumps(cycle.design(), default=str),
                by,
                note,
            ),
        )
        with db.conn.cursor() as cur:
            with cur.copy(
                "COPY ops.dq_audit_item (cycle_id, item_no, security_id, unit_date,"
                " period_type, strata, inclusion_p, data, engines, second_check)"
                " FROM STDIN"
            ) as copy:
                for it in cycle.items:
                    sid, day, period_type = it["unit"]
                    copy.write_row(
                        (
                            cycle.cycle_id,
                            it["item_no"],
                            sid,
                            day,
                            period_type,
                            it["strata"],
                            it["inclusion_p"],
                            json.dumps(it["data"], default=str),
                            json.dumps(it["engines"], default=str),
                            it["second_check"],
                        )
                    )


def format_design(cycle: Cycle) -> str:
    d = cycle.design()
    lines = [
        f"cycle {cycle.cycle_id}: {cycle.night.domain}, night {cycle.night.as_of}"
        f" ({cycle.night.shadow_file.name}, run {cycle.night.run_id}, dorq "
        f"{cycle.night.dorq_version or '?'}), seed {cycle.seed}",
        f"  {len(cycle.items)} units drawn, "
        f"{sum(1 for it in cycle.items if it['second_check'])} for the second "
        "verification",
        "",
        f"  {'stratum':<40} {'N':>9} {'target':>7} {'rate':>9} {'drawn':>6}",
    ]
    for s, row in d["strata"].items():
        lines.append(
            f"  {s:<40} {row['N']:>9} {row['target']:>7} {row['rate']:>9.5f}"
            f" {row['drawn']:>6}"
        )
    v = d["volume"]
    lines += [
        "",
        "  volume as written (warn and above):",
        f"    standing  dorq {v['standing']['dorq']}  sql {v['standing']['sql']}"
        f"  ratio {_fmt(v['standing']['ratio'])}",
        f"    new       dorq {_dash(v['new']['dorq'])}  sql {_dash(v['new']['sql'])}"
        f"  ratio {_fmt(v['new']['ratio'])}",
    ]
    return "\n".join(lines)


def _fmt(x: Optional[float], digits: int = 3) -> str:
    return "-" if x is None else f"{x:.{digits}f}"


def _dash(x) -> str:
    return "-" if x is None else str(x)


# ---------------------------------------------------------------------------
# The worksheet and the verdicts
# ---------------------------------------------------------------------------


def load_cycle(db: Database, cycle_id: str) -> Optional[dict]:
    return db.fetchone(
        "SELECT * FROM ops.dq_audit_cycle WHERE cycle_id = %s", (cycle_id,)
    )


def withdraw_cycle(
    db: Database, cycle_id: str, *, reason: Optional[str], by: str
) -> Optional[dict]:
    """Withdraw a cycle from the cutover gate, or with ``reason`` None take the
    withdrawal back. Its units and labels are untouched. Returns the cycle as it
    stood before, or None when there is no such cycle."""
    before = load_cycle(db, cycle_id)
    if before is None:
        return None
    if reason is None:
        db.execute(
            "UPDATE ops.dq_audit_cycle SET withdrawn_at = NULL, withdrawn_by = NULL, "
            "withdrawn_reason = NULL WHERE cycle_id = %s",
            (cycle_id,),
        )
    else:
        if not reason.strip():
            raise ValueError("A withdrawal needs its reason.")
        db.execute(
            "UPDATE ops.dq_audit_cycle SET withdrawn_at = now(), withdrawn_by = %s, "
            "withdrawn_reason = %s WHERE cycle_id = %s",
            (by, reason.strip(), cycle_id),
        )
    return before


def load_items(db: Database, cycle_id: str) -> list[dict]:
    return db.fetchall(
        "SELECT * FROM ops.dq_audit_item WHERE cycle_id = %s ORDER BY item_no",
        (cycle_id,),
    )


def worksheet(
    cycle: dict, items: Sequence[dict], *, second: bool = False
) -> list[dict]:
    """The blind worksheet: per unit, its number and the data as it stood. Never
    the strata, the probability, the engines, or a verdict. ``second``: only the
    units drawn for the second verification."""
    out = []
    for it in items:
        if second and not it["second_check"]:
            continue
        out.append(
            {
                "cycle": cycle["cycle_id"],
                "domain": cycle["domain"],
                "item": it["item_no"],
                "security_id": it["security_id"],
                "date": it["unit_date"].isoformat(),
                **({"period_type": it["period_type"]} if it["period_type"] else {}),
                "data": it["data"],
            }
        )
    return out


def write_jsonl(rows: Iterable[dict], fh: IO[str]) -> int:
    n = 0
    for row in rows:
        fh.write(json.dumps(row, default=str, sort_keys=False) + "\n")
        n += 1
    return n


class VerdictError(ValueError):
    pass


VERDICTS = ("error", "correct", "unverifiable")


def _date(value, name: str, n: int) -> Optional[dt.date]:
    if value in (None, ""):
        return None
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise VerdictError(f"line {n}: {name} is not a date") from exc


def parse_verdicts(fh: IO[str], domain: str, items: dict[int, dict]) -> list[dict]:
    """The verdict file, checked against the cycle's units. One JSON object a
    line: ``item``, ``verdict`` (error, correct or unverifiable), ``kind``,
    ``source`` and ``value`` (what was read there), optional ``note``, ``first``
    and ``last`` (a span that holds the unit's date) and, on statements,
    ``line_items`` (the wrong items; none means the whole period)."""
    out = []
    seen: set[int] = set()
    for n, line in enumerate(fh, 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            no = int(obj["item"])
            verdict = str(obj["verdict"])
        except (ValueError, KeyError, TypeError) as exc:
            raise VerdictError(f"line {n}: not a verdict ({exc})") from exc
        if no not in items:
            raise VerdictError(f"line {n}: item {no} is not in the cycle")
        if no in seen:
            raise VerdictError(f"line {n}: item {no} twice")
        seen.add(no)
        if verdict not in VERDICTS:
            raise VerdictError(f"line {n}: verdict must be one of {VERDICTS}")
        kind = str(obj.get("kind") or "")
        source = str(obj.get("source") or "").strip()
        value = str(obj.get("value") or "").strip()
        note = str(obj.get("note") or "").strip()
        if verdict == "unverifiable":
            if not note:
                raise VerdictError(f"line {n}: an unverifiable verdict needs a note")
        else:
            if not source or not value:
                raise VerdictError(
                    f"line {n}: a verdict cites its source and the value read there"
                )
            faults = BAR_FAULTS if domain == "bars" else STATEMENT_FAULTS
            facts = BAR_FACTS if domain == "bars" else STATEMENT_FACTS
            allowed = faults if verdict == "error" else facts
            if kind not in allowed:
                raise VerdictError(
                    f"line {n}: kind {kind!r} for a {verdict} on {domain}; one of "
                    + ", ".join(allowed)
                )
        item = items[no]
        day = item["unit_date"]
        first = _date(obj.get("first"), "first", n) or day
        last = _date(obj.get("last"), "last", n) or max(first, day)
        if not first <= day <= last:
            raise VerdictError(f"line {n}: first..last must hold the unit's date {day}")
        line_items = [str(x) for x in obj.get("line_items") or []]
        if line_items:
            if domain != "statements" or verdict != "error":
                raise VerdictError(f"line {n}: line_items are for a statements error")
            listed = {i for v in (item["data"].get("items") or {}).values() for i in v}
            unknown = [i for i in line_items if i not in listed]
            if unknown:
                raise VerdictError(
                    f"line {n}: {', '.join(unknown)} not among the unit's items"
                )
        out.append(
            {
                "item": no,
                "verdict": verdict,
                "kind": kind,
                "source": source,
                "value": value,
                "note": note,
                "first": first,
                "last": last,
                "line_items": line_items,
            }
        )
    return out


def _current_version(item: dict, statement: Optional[str] = None) -> Optional[int]:
    statements = (item["data"] or {}).get("statements") or {}
    versions = [
        v.get("version_no")
        for s, rows in statements.items()
        if statement in (None, s)
        for v in rows
        if v.get("version_no") is not None
    ]
    return max(versions) if versions else None


def _statement_of_item(item: dict, line_item: str) -> Optional[str]:
    for statement, items in ((item["data"] or {}).get("items") or {}).items():
        if line_item in items:
            return statement
    return None


def verdict_labels(cycle: dict, item: dict, v: dict, *, by: str) -> list[dict]:
    """The labels a first verdict states: ops.dq_label rows, with the cycle, the
    unit and the weight."""
    if v["verdict"] == "unverifiable":
        return []
    weight = 1.0 / float(item["inclusion_p"])
    note = f"{v['value']} [{v['source']}]" + (f" {v['note']}" if v["note"] else "")
    base = {
        "security_id": int(item["security_id"]),
        "first_date": v["first"],
        "last_date": v["last"],
        "kind": v["kind"],
        "note": note,
        "verified": True,
        "source": f"audit:{cycle['cycle_id']}",
        "decided_by": by,
        "sample_id": cycle["cycle_id"],
        "sample_item": int(item["item_no"]),
        "weight": weight,
    }
    if cycle["domain"] == "bars":
        if v["verdict"] == "error":
            return [
                {
                    **base,
                    "class": "data_error",
                    "expect": "|".join(BAR_FAULTS[v["kind"]]),
                }
            ]
        return [{**base, "class": "market_fact", "codes": "DQ"}]
    period_type = (
        item["period_type"] if item["period_type"] in ("annual", "quarter") else None
    )
    statements = sorted(((item["data"] or {}).get("statements") or {}))
    # Right, per statement as it stands: its current version. A report on an older
    # version is about values this verdict did not read, and stays unjudged.
    facts = [
        {
            **base,
            "period_type": period_type,
            "statement": s,
            "version_no": _current_version(item, s),
            "class": "market_fact",
            "codes": "DQ9",
        }
        for s in statements
    ] or [{**base, "period_type": period_type, "class": "market_fact", "codes": "DQ9"}]
    if v["verdict"] == "correct":
        return facts
    if not v["line_items"]:
        return [{**base, "period_type": period_type, "class": "data_error"}]
    out = [
        {
            **base,
            "period_type": period_type,
            "statement": _statement_of_item(item, line_item),
            "version_no": _current_version(item, _statement_of_item(item, line_item)),
            "item": line_item,
            "class": "data_error",
        }
        for line_item in v["line_items"]
    ]
    # The rest of the period was verified right: a report on another item is false.
    rest = f"Every listed item but {', '.join(v['line_items'])} matches. " + note
    return out + [{**f, "kind": "matches_filing", "note": rest} for f in facts]


_LABEL_INSERT = """
INSERT INTO ops.dq_label
    (security_id, first_date, last_date, class, kind, expect, codes, note, verified,
     source, decided_by, statement, period_type, version_no, item, sample_id,
     sample_item, weight)
SELECT x.security_id, x.first_date, x.last_date, x.class, x.kind,
       NULLIF(x.expect, ''), NULLIF(x.codes, ''), x.note, x.verified, x.source,
       x.decided_by, x.statement, x.period_type, x.version_no, x.item, x.sample_id,
       x.sample_item, x.weight
  FROM jsonb_to_recordset(%s::jsonb) AS x(
         security_id bigint, first_date date, last_date date, class text, kind text,
         expect text, codes text, note text, verified boolean, source text,
         decided_by text, statement text, period_type text, version_no integer,
         item text, sample_id text, sample_item integer, weight float8)
RETURNING label_id
"""


@dataclass
class VerdictResult:
    items: int = 0
    labels: int = 0
    unverifiable: int = 0
    replaced: int = 0
    refused: list[str] = field(default_factory=list)


def import_verdicts(
    db: Database,
    cycle: dict,
    items: Sequence[dict],
    verdicts: Sequence[dict],
    *,
    by: str,
    second: bool = False,
    replace: bool = False,
    dry_run: bool = False,
) -> VerdictResult:
    """Store verdicts. A first verdict becomes labels and marks the unit judged or
    unverifiable; one already judged is refused unless ``replace``, which revokes
    its labels first. A ``second`` verdict is kept on the unit, which must be one
    drawn for it, and never becomes a label."""
    by_no = {int(it["item_no"]): it for it in items}
    out = VerdictResult()
    rows: list[dict] = []
    revoke: list[int] = []
    for v in verdicts:
        it = by_no[v["item"]]
        if second:
            if not it["second_check"]:
                out.refused.append(f"item {v['item']}: not drawn for the second check")
                continue
            out.items += 1
            continue
        if it["status"] != "pending" and not replace:
            out.refused.append(f"item {v['item']}: already {it['status']}")
            continue
        if it["status"] != "pending":
            out.replaced += 1
            revoke.append(v["item"])
        out.items += 1
        labels = verdict_labels(cycle, it, v, by=by)
        out.unverifiable += not labels
        out.labels += len(labels)
        rows += labels
    if dry_run or out.refused:
        return out
    with db.transaction():
        if second:
            for v in verdicts:
                db.execute(
                    "UPDATE ops.dq_audit_item SET second = %s::jsonb"
                    " WHERE cycle_id = %s AND item_no = %s",
                    (
                        json.dumps(
                            {**v, "by": by, "at": dt.datetime.now(dt.timezone.utc)},
                            default=str,
                        ),
                        cycle["cycle_id"],
                        v["item"],
                    ),
                )
            return out
        if revoke:
            db.execute(
                """
                UPDATE ops.dq_label
                   SET revoked_at = now(), revoked_by = %s,
                       revoked_note = 'replaced by a re-verification of the unit'
                 WHERE sample_id = %s AND sample_item = ANY(%s) AND revoked_at IS NULL
                """,
                (by, cycle["cycle_id"], revoke),
            )
        if rows:
            db.fetchall(_LABEL_INSERT, (json.dumps(rows, default=str),))
        for v in verdicts:
            db.execute(
                "UPDATE ops.dq_audit_item SET status = %s, status_note = %s"
                " WHERE cycle_id = %s AND item_no = %s",
                (
                    "unverifiable" if v["verdict"] == "unverifiable" else "judged",
                    v["note"] or None,
                    cycle["cycle_id"],
                    v["item"],
                ),
            )
    return out


def cycle_labels(db: Database, cycle_id: str) -> dict[int, list[dict]]:
    """The active labels of a cycle, by unit."""
    out: dict[int, list[dict]] = {}
    for r in db.fetchall(
        """
        SELECT label_id, security_id, first_date, last_date, class, kind, expect,
               codes, verified, statement, period_type, version_no, item,
               sample_item, weight
          FROM ops.dq_label
         WHERE sample_id = %s AND revoked_at IS NULL
         ORDER BY sample_item, label_id
        """,
        (cycle_id,),
    ):
        out.setdefault(int(r["sample_item"]), []).append(r)
    return out


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def _label(row: dict) -> cmp.Label:
    return cmp.Label(
        series=str(row["security_id"]),
        first=row["first_date"],
        last=row["last_date"],
        label_class=row["class"],
        expect=tuple(x for x in (row["expect"] or "").split("|") if x),
        codes=row["codes"] or "",
        kind=row["kind"],
        verified=row["verified"],
        statement=row["statement"],
        period_type=row["period_type"],
        version_no=row["version_no"],
        item=row["item"],
    )


def _day(text: str) -> dt.date:
    return dt.date.fromisoformat(text[:10])


def _bar_report(sid: int, x: dict) -> cmp.Report:
    return cmp.Report(
        security_id=sid,
        code=x["code"],
        check_name=x["check"],
        severity=x["severity"],
        first=_day(x["first"]),
        last=_day(x["last"]),
        p_error=x.get("p_error"),
    )


def _statement_report(sid: int, x: dict) -> cst.StatementReport:
    return cst.StatementReport(
        security_id=sid,
        code=x["code"],
        check_name=x["check"],
        severity=x["severity"],
        first=_day(x["first"]),
        last=_day(x["last"]),
        statement=x.get("statement"),
        period_type=x.get("period_type"),
        fiscal_year=x.get("fiscal_year"),
        version_no=x.get("version_no"),
        item=x.get("item"),
        name=x.get("name"),
        names=tuple(x.get("names") or ()),
        versions=tuple(x.get("versions") or ()),
    )


def _judge_bar_sql(check: str, day: dt.date, labels: Sequence[cmp.Label]) -> str:
    right = other = false = False
    for lab in labels:
        if not lab.first <= day <= lab.last:
            continue
        if lab.is_fault:
            if cmp._sql_code_expected(check, lab):
                right = True
            else:
                other = True
        else:
            false = True
    return (
        "right" if right else "other" if other else "false" if false else "unlabelled"
    )


@dataclass
class EnginePrecision:
    """One engine's weighted precision: strict (right) and fault (right or another
    fault), with the counts behind them."""

    strict: Estimate = field(default_factory=Estimate)
    fault: Estimate = field(default_factory=Estimate)
    unlabelled: int = 0

    def add(self, outcome: str, weight: float) -> None:
        if outcome == "unlabelled":
            self.unlabelled += 1
            return
        self.strict.add(outcome == "right", weight)
        self.fault.add(outcome in ("right", "other"), weight)

    def as_dict(self) -> dict:
        return {
            "strict": self.strict.as_dict(),
            "fault": self.fault.as_dict(),
            "unlabelled": self.unlabelled,
        }


@dataclass(frozen=True)
class RecallUnit:
    """One confirmed error and whether each engine found it: the recall line's
    input, kept per unit so cycles can be pooled (DE-06)."""

    weight: float
    dorq: bool
    sql: bool
    dorq_any: bool
    sql_any: bool


def recall_of(units: Sequence[RecallUnit]) -> tuple[dict, dict, dict]:
    """``(recall, recall_any, paired)`` over confirmed errors: weighted recall per
    engine (a code the fault names; any code), and the paired test of dorq's
    recall against SQL's."""
    recall = {"dorq": Estimate(), "sql": Estimate()}
    recall_any = {"dorq": Estimate(), "sql": Estimate()}
    cells = {"a": 0.0, "b": 0.0, "c": 0.0, "d": 0.0}
    discordant = {"dorq_only": 0, "sql_only": 0}
    for u in units:
        recall["dorq"].add(u.dorq, u.weight)
        recall["sql"].add(u.sql, u.weight)
        recall_any["dorq"].add(u.dorq_any, u.weight)
        recall_any["sql"].add(u.sql_any, u.weight)
        cell = "a" if u.dorq and u.sql else "b" if u.dorq else "c" if u.sql else "d"
        cells[cell] += u.weight
        if u.dorq and not u.sql:
            discordant["dorq_only"] += 1
        elif u.sql and not u.dorq:
            discordant["sql_only"] += 1
    result = newcombe_paired(
        cells["a"], cells["b"], cells["c"], cells["d"], kish([u.weight for u in units])
    )
    paired = {
        "cells_weighted": cells,
        "discordant": discordant,
        "difference": result[0] if result else None,
        "lower_one_sided_95": result[1] if result else None,
        "upper_one_sided_95": result[2] if result else None,
        "mcnemar_p": mcnemar_one_sided(discordant["dorq_only"], discordant["sql_only"]),
    }
    return recall, recall_any, paired


RECALL_LINE = "recall on flagged bars, dorq above SQL"

#: A unit drawn only from the strata of bars no engine reported (``none:random``,
#: ``none:near``). Every confirmed error there is one both engines missed, by
#: construction: it cannot tell the engines apart, and at a weight in the thousands it
#: held the recall line's interval open whatever the cycles added (Phase 1, 2026-12-11,
#: #267). The recall line is on the flagged units; these are reported as the shared
#: blind spot, a rate and not a comparison (:func:`blind_of`).
UNFLAGGED_PREFIX = "none:"


def is_unflagged(strata: Iterable[str]) -> bool:
    """Whether a unit was drawn only from the strata no engine reported."""
    strata = list(strata or ())
    return bool(strata) and all(s.startswith(UNFLAGGED_PREFIX) for s in strata)


def blind_of(units: Sequence[tuple[float, bool]]) -> Estimate:
    """The weighted share of judged unflagged units that are confirmed errors:
    errors neither engine reported, out of the bars neither engine reported."""
    e = Estimate()
    for weight, error in units:
        e.add(error, weight)
    return e


def blind_total(units: Sequence[tuple[float, bool]]) -> float:
    """The errors among the frame's unflagged bars, estimated (each error's weight
    is how many bars it stands for)."""
    return sum(w for w, error in units if error)


def _recall_line(paired: dict) -> tuple[str, Optional[bool], str]:
    lower = paired.get("lower_one_sided_95")
    return (
        RECALL_LINE,
        None if lower is None else lower > 0,
        f"difference {_fmt(paired.get('difference'))}, lower bound {_fmt(lower)}",
    )


@dataclass
class Gate:
    cycle_id: str
    domain: str
    night: dt.date
    dorq_version: Optional[str]
    fafnir_version: Optional[str] = None
    drawn: int = 0
    judged: int = 0
    unverifiable: int = 0
    pending: int = 0
    confirmed_errors: int = 0
    precision: dict[str, dict[str, EnginePrecision]] = field(default_factory=dict)
    precision_by_code: dict[str, EnginePrecision] = field(default_factory=dict)
    precision_before_withholding: EnginePrecision = field(
        default_factory=EnginePrecision
    )
    recall: dict[str, Estimate] = field(default_factory=dict)
    recall_any: dict[str, Estimate] = field(default_factory=dict)
    paired: dict = field(default_factory=dict)
    ece: Optional[float] = None
    ece_points: int = 0
    volume: dict = field(default_factory=dict)
    second: dict = field(default_factory=dict)
    lines: list[tuple[str, Optional[bool], str]] = field(default_factory=list)
    verdict: str = ""
    recall_units: list[RecallUnit] = field(default_factory=list)
    # The confirmed errors of faults no engine reads (:data:`UNREAD_FAULTS`): counted
    # in ``confirmed_errors``, left out of the recall line and its count, and both
    # engines' recall on them reported apart.
    unread_errors: int = 0
    unread_units: list[RecallUnit] = field(default_factory=list)
    unread: dict[str, Estimate] = field(default_factory=dict)
    # The judged units drawn only from the unflagged strata (:func:`is_unflagged`):
    # (weight, a confirmed error) each, out of the recall line; the errors among
    # them are counted in ``confirmed_errors`` and ``blind_errors``.
    blind_errors: int = 0
    blind_units: list[tuple[float, bool]] = field(default_factory=list)
    # With --pool: the pool of this cycle and those before it in the window, and
    # the verdict with its recall line and error count taken from it.
    pooled: Optional["PooledRecall"] = None
    pooled_verdict: Optional[str] = None
    # The night's scope the verdict is on (None: the whole frame), the judged units
    # it left out and the confirmed errors among them, and the gate on the whole
    # frame, for information.
    scope: Optional["Scope"] = None
    outside: int = 0
    outside_errors: int = 0
    whole: Optional["Gate"] = None
    # Withdrawn from the gate (`dq audit withdraw`): why, and when. Its gate is still
    # computed, for information; its verdict says it is withdrawn, the pool refuses
    # it by name and steps over it in a window, and no streak counts it.
    withdrawn: Optional[str] = None
    withdrawn_at: Optional[dt.datetime] = None

    def as_dict(self) -> dict:
        return {
            "cycle": self.cycle_id,
            "scope": (
                {
                    **self.scope.as_dict(),
                    "outside_judged": self.outside,
                    "outside_confirmed_errors": self.outside_errors,
                }
                if self.scope is not None
                else None
            ),
            "domain": self.domain,
            "night": self.night,
            "dorq_version": self.dorq_version,
            "fafnir_version": self.fafnir_version,
            "units": {
                "drawn": self.drawn,
                "judged": self.judged,
                "unverifiable": self.unverifiable,
                "pending": self.pending,
                "confirmed_errors": self.confirmed_errors,
                "unread_errors": self.unread_errors,
                "blind_errors": self.blind_errors,
                "in_the_line": self.line_errors,
            },
            "precision": {
                engine_name: {sev: p.as_dict() for sev, p in by_sev.items()}
                for engine_name, by_sev in self.precision.items()
            },
            "precision_by_code": {
                code: p.as_dict() for code, p in self.precision_by_code.items()
            },
            "precision_before_withholding": self.precision_before_withholding.as_dict(),
            "recall": {k: v.as_dict() for k, v in self.recall.items()},
            "recall_any": {k: v.as_dict() for k, v in self.recall_any.items()},
            "paired": self.paired,
            "unread": {
                "faults": list(UNREAD_FAULTS),
                "recall": {k: v.as_dict() for k, v in self.unread.items()},
            },
            "blind": _blind_dict(self.blind_units),
            "ece": self.ece,
            "ece_points": self.ece_points,
            "volume": self.volume,
            "second": self.second,
            "lines": [
                {"measure": m, "met": ok, "detail": detail}
                for m, ok, detail in self.lines
            ],
            "verdict": self.verdict,
            "withdrawn": (
                {"reason": self.withdrawn, "at": self.withdrawn_at}
                if self.withdrawn
                else None
            ),
            **(
                {"pooled_verdict": self.pooled_verdict}
                if self.pooled_verdict is not None
                else {}
            ),
            **({"whole": self.whole.as_dict()} if self.whole is not None else {}),
        }

    @property
    def line_errors(self) -> int:
        """The confirmed errors in the recall line: among flagged units, of faults
        an engine reads."""
        return len(self.recall_units)


def _blind_dict(units: Sequence[tuple[float, bool]]) -> dict:
    return {
        "units": len(units),
        "confirmed_errors": sum(1 for _, error in units if error),
        "rate": blind_of(units).as_dict(),
        "estimated_bars": blind_total(units),
    }


@dataclass(frozen=True)
class Scope:
    """What the night's dorq run judged (decided 2026-12-02, #267): the bars from
    its window's start (``since``, less the slack) to the night, and every bar of
    the securities its backfill pass took. ``full``: everything (a ``--full`` run,
    every statements run, or a run that recorded no window)."""

    since: Optional[dt.date] = None
    backfill: frozenset[int] = frozenset()
    full: bool = False
    slack_days: int = SLACK_DAYS

    @property
    def start(self) -> Optional[dt.date]:
        if self.full or self.since is None:
            return None
        return self.since - dt.timedelta(days=self.slack_days)

    def covers(self, security_id: int, last: dt.date) -> bool:
        """Whether a unit (or a condition) on ``security_id`` ending ``last`` is in
        the night's scope."""
        start = self.start
        return start is None or security_id in self.backfill or last >= start

    def as_dict(self) -> dict:
        return {
            "since": self.since,
            "start": self.start,
            "backfill_securities": len(self.backfill),
            "full": self.full or self.since is None,
            "slack_days": self.slack_days,
        }


def night_scope(db: Database, cycle: dict) -> Scope:
    """The scope of the dorq run a cycle sampled, from its run record."""
    if cycle.get("domain") != "bars":
        return Scope(full=True)
    run = (
        db.fetchone(
            "SELECT params FROM ops.ingestion_run WHERE ingestion_run_id = %s",
            (cycle["dorq_run_id"],),
        )
        if cycle.get("dorq_run_id")
        else None
    )
    params = (run or {}).get("params") or {}
    since = cmp._date(params.get("since"))
    if params.get("full") or since is None:
        return Scope(full=True)
    backfill = params.get("backfill") or {}
    return Scope(
        since=since,
        backfill=frozenset(int(x) for x in backfill.get("security_ids") or ()),
    )


def _gate_label(row: dict, domain: str) -> cmp.Label:
    """A label as the gate reads it. A bars audit fault names the codes its kind
    names *now* (:data:`BAR_FAULTS`), not those stored at import, so a change to
    the map applies to every cycle alike."""
    lab = _label(row)
    if (
        domain == "bars"
        and row.get("sample_item") is not None
        and row["class"] == "data_error"
        and row.get("kind") in BAR_FAULTS
    ):
        lab = replace(lab, expect=BAR_FAULTS[row["kind"]])
    return lab


def _agrees(first: Sequence[dict], second: dict) -> Optional[bool]:
    """Whether the second verdict agrees with the first: the same verdict (an error
    or not). None when either could not be judged."""
    if not first or second.get("verdict") not in ("error", "correct"):
        return None
    first_error = any(lab["class"] == "data_error" for lab in first)
    return first_error == (second["verdict"] == "error")


def gate(
    cycle: dict,
    items: Sequence[dict],
    labels: dict[int, list[dict]],
    scope: Optional[Scope] = None,
) -> Gate:
    """The cutover gate on one cycle (#269): pure, over what the database holds.

    With ``scope`` (:func:`night_scope`), precision, recall and calibration are on
    the judged units in the night's scope; the rest are counted (``outside``) and
    the gate on every unit is kept in ``whole``. Without it, on every unit. The
    second verification's agreement is on every unit either way: it measures the
    verification, not an engine."""
    domain = cycle["domain"]
    out = Gate(
        cycle_id=cycle["cycle_id"],
        domain=domain,
        night=cycle["night"],
        dorq_version=cycle.get("dorq_version"),
        fafnir_version=(cycle.get("design") or {}).get("night_fafnir_version"),
        scope=scope,
        withdrawn=cycle.get("withdrawn_reason") if cycle.get("withdrawn_at") else None,
        withdrawn_at=cycle.get("withdrawn_at"),
    )
    out.precision = {
        "dorq": {"warn": EnginePrecision(), "error": EnginePrecision()},
        "sql": {"warn": EnginePrecision(), "error": EnginePrecision()},
    }
    points: list[tuple[float, bool, float]] = []
    slack = SLACK_DAYS
    agreement = {"checked": 0, "agree": 0, "disagree": []}
    for it in items:
        out.drawn += 1
        status = it["status"]
        own = labels.get(int(it["item_no"]), [])
        if it["second_check"] and it.get("second"):
            agrees = _agrees(own, it["second"])
            if agrees is not None:
                agreement["checked"] += 1
                agreement["agree"] += agrees
                if not agrees:
                    agreement["disagree"].append(int(it["item_no"]))
        if status == "unverifiable":
            out.unverifiable += 1
            continue
        if status != "judged" or not own:
            out.pending += 1
            continue
        labs = [_gate_label(r, domain) for r in own]
        faults = [lab for lab in labs if lab.is_fault]
        sid = int(it["security_id"])
        if scope is not None and not scope.covers(
            sid, max([it["unit_date"], *(lab.last for lab in labs)])
        ):
            out.outside += 1
            out.outside_errors += bool(faults)
            continue
        out.judged += 1
        w = 1.0 / float(it["inclusion_p"])
        engines = it["engines"] or {}
        # precision: what each engine keyed at the unit
        for x in engines.get("dorq", ()):
            if not x.get("keyed"):
                continue
            r = _bar_report(sid, x) if domain == "bars" else _statement_report(sid, x)
            outcome = (
                cmp.judge(r, labs, 0) if domain == "bars" else cst.judge(r, labs, 0)
            )
            severe = x["severity"] in SEVERE
            if severe:
                out.precision_before_withholding.add(outcome, w)
            if severe and not x.get("withheld"):
                out.precision["dorq"]["warn"].add(outcome, w)
                out.precision_by_code.setdefault(x["code"], EnginePrecision()).add(
                    outcome, w
                )
                if x["severity"] == "error":
                    out.precision["dorq"]["error"].add(outcome, w)
            if x.get("p_error") is not None and outcome in ("right", "false"):
                points.append((float(x["p_error"]), outcome == "right", w))
        for f in engines.get("sql", ()):
            if not (f.get("keyed") and f.get("open")) or f["severity"] not in SEVERE:
                continue
            if domain == "bars":
                outcome = _judge_bar_sql(f["check"], _day(f["date"]), labs)
            else:
                outcome = cst.judge(
                    _statement_report(sid, {**f, "code": f["code"]}), labs, 0
                )
            out.precision["sql"]["warn"].add(outcome, w)
            if f["severity"] == "error":
                out.precision["sql"]["error"].add(outcome, w)
        # recall: a confirmed error, found by an engine covering it
        unflagged = is_unflagged(it.get("strata") or ())
        read = [lab for lab in faults if lab.kind not in UNREAD_FAULTS]
        if unflagged and (read or not faults):
            out.blind_units.append((w, bool(read)))
        if not faults:
            continue
        out.confirmed_errors += 1
        found = {"dorq": False, "sql": False}
        found_any = {"dorq": False, "sql": False}
        for x in engines.get("dorq", ()):
            if x["severity"] not in SEVERE or x.get("withheld"):
                continue
            r = _bar_report(sid, x) if domain == "bars" else _statement_report(sid, x)
            for lab in faults:
                overlaps = (
                    cmp._overlaps(r, lab, slack)
                    if domain == "bars"
                    else cst._label_overlaps(r, lab, slack)
                )
                if overlaps:
                    found_any["dorq"] = True
                    found["dorq"] = (
                        found["dorq"] or not lab.expect or r.code in lab.expect
                    )
        for f in engines.get("sql", ()):
            if f["severity"] not in SEVERE:
                continue
            for lab in faults:
                if domain == "bars":
                    near = (
                        lab.first - dt.timedelta(days=slack)
                        <= _day(f["date"])
                        <= lab.last + dt.timedelta(days=slack)
                    )
                    strict = near and cmp._sql_code_expected(f["check"], lab)
                else:
                    # the flag's own scope; not the night's (``scope``)
                    flag_scope = {
                        k: f.get(k)
                        for k in ("statement", "period_type", "version_no", "item")
                    }
                    strict, near = cst._flag_finds(
                        (f["code"], flag_scope, _day(f["first"]), _day(f["last"])),
                        lab,
                        slack,
                    )
                found_any["sql"] = found_any["sql"] or near
                found["sql"] = found["sql"] or strict
        unit = RecallUnit(
            weight=w,
            dorq=found["dorq"],
            sql=found["sql"],
            dorq_any=found_any["dorq"],
            sql_any=found_any["sql"],
        )
        if not read:
            out.unread_errors += 1
            out.unread_units.append(unit)
        elif unflagged:
            out.blind_errors += 1
        else:
            out.recall_units.append(unit)
    out.recall, out.recall_any, out.paired = recall_of(out.recall_units)
    out.unread = recall_of(out.unread_units)[0]
    out.ece = ece(points)
    out.ece_points = len(points)
    out.volume = (cycle.get("design") or {}).get("volume") or {}
    out.second = {
        "drawn": sum(1 for it in items if it["second_check"]),
        "checked": agreement["checked"],
        "agreement": (
            agreement["agree"] / agreement["checked"] if agreement["checked"] else None
        ),
        "disagree": agreement["disagree"],
        "bar": AGREEMENT_BAR,
    }
    out.precision_by_code = dict(sorted(out.precision_by_code.items()))
    _verdict(out)
    if scope is not None and not scope.as_dict()["full"]:
        out.whole = gate(cycle, items, labels)
    return out


def _verdict(g: Gate) -> None:
    """The verdict lines, then the verdict."""
    pw = g.precision["dorq"]["warn"].strict.value
    pe = g.precision["dorq"]["error"].strict.value
    standing = (g.volume.get("standing") or {}).get("ratio")
    new = (g.volume.get("new") or {}).get("ratio")

    def at_most(x, bar):
        return None if x is None else x <= bar

    def at_least(x, bar):
        return None if x is None else x >= bar

    g.lines = [
        (
            "precision, warn and above",
            at_least(pw, PRECISION_WARN_BAR),
            f"{_fmt(pw)} (bar {PRECISION_WARN_BAR})",
        ),
        (
            "precision, error",
            at_least(pe, PRECISION_ERROR_BAR),
            f"{_fmt(pe)} (bar {PRECISION_ERROR_BAR})",
        ),
        _recall_line(g.paired),
        (
            "volume standing, as written",
            at_most(standing, VOLUME_BAR),
            f"{_fmt(standing)} of SQL's (bar {VOLUME_BAR})",
        ),
        (
            "volume new per night, as written",
            at_most(new, VOLUME_BAR),
            f"{_fmt(new)} of SQL's (bar {VOLUME_BAR})",
        ),
        (
            "calibration (ECE)",
            at_most(g.ece, ECE_BAR),
            f"{_fmt(g.ece)} (bar {ECE_BAR})",
        ),
    ]
    g.verdict = _usable(g) or _judged(g.lines, g.line_errors)


def _usable(g: Gate) -> Optional[str]:
    """Why a cycle cannot be judged yet (pending units, the second verification
    missing or below the bar; withdrawn from the gate), or None."""
    if g.withdrawn:
        return f"withdrawn from the gate: {g.withdrawn}"
    agreement = g.second.get("agreement")
    if g.pending:
        return f"incomplete: {g.pending} of {g.drawn} units not yet verified"
    if agreement is None:
        return "incomplete: the second verification is not recorded"
    if agreement < AGREEMENT_BAR:
        return (
            f"not usable: second verification agreed on {agreement:.0%} (bar "
            f"{AGREEMENT_BAR:.0%}); re-verify items "
            + ", ".join(str(n) for n in g.second["disagree"])
        )
    return None


def _judged(lines, confirmed_errors: int, across: str = "") -> str:
    if confirmed_errors < MIN_CONFIRMED_ERRORS:
        return (
            f"not enough errors yet: {confirmed_errors} confirmed of about "
            f"{MIN_CONFIRMED_ERRORS}{across}"
        )
    failing = [m for m, ok, _ in lines if ok is not True]
    return "met" if not failing else "not met: " + "; ".join(failing)


# ---------------------------------------------------------------------------
# Pooling cycles for the recall line (DE-06)
# ---------------------------------------------------------------------------


class PoolRefused(ValueError):
    """Cycles that cannot be pooled, and why."""


@dataclass
class PooledRecall:
    """The recall line over several cycles' confirmed errors (DE-06)."""

    domain: str
    dorq_version: Optional[str]
    cycles: list[str]
    nights: list[dt.date]
    confirmed_errors: int = 0
    recall: dict[str, Estimate] = field(default_factory=dict)
    recall_any: dict[str, Estimate] = field(default_factory=dict)
    paired: dict = field(default_factory=dict)
    # Faults no engine reads (:data:`UNREAD_FAULTS`): not in ``confirmed_errors``
    # nor the line; both engines' recall on them, apart.
    unread_errors: int = 0
    unread: dict[str, Estimate] = field(default_factory=dict)
    # The unflagged units of every cycle (:func:`is_unflagged`): the shared blind
    # spot, a rate, not in ``confirmed_errors`` nor the line.
    blind_units: list[tuple[float, bool]] = field(default_factory=list)
    line: tuple[str, Optional[bool], str] = (RECALL_LINE, None, "")
    warnings: list[str] = field(default_factory=list)
    verdict: str = ""
    # Stored cycles in the window withdrawn from the gate, stepped over: (cycle, why).
    withdrawn: list[tuple[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "domain": self.domain,
            "dorq_version": self.dorq_version,
            "cycles": self.cycles,
            "nights": self.nights,
            "confirmed_errors": self.confirmed_errors,
            "n_eff": self.recall["dorq"].n_eff if self.recall else 0.0,
            "recall": {k: v.as_dict() for k, v in self.recall.items()},
            "recall_any": {k: v.as_dict() for k, v in self.recall_any.items()},
            "paired": self.paired,
            "unread": {
                "faults": list(UNREAD_FAULTS),
                "confirmed_errors": self.unread_errors,
                "recall": {k: v.as_dict() for k, v in self.unread.items()},
            },
            "blind": {
                **_blind_dict(self.blind_units),
                "estimated_bars_a_night": (
                    blind_total(self.blind_units) / len(self.cycles)
                    if self.cycles
                    else None
                ),
            },
            "line": {
                "measure": self.line[0],
                "met": self.line[1],
                "detail": self.line[2],
            },
            "warnings": self.warnings,
            "withdrawn": [{"cycle": c, "reason": why} for c, why in self.withdrawn],
            "verdict": self.verdict,
        }


def pool(gates: Sequence[Gate], stored: Sequence[dict] = ()) -> PooledRecall:
    """Pool the recall line of ``gates`` (DE-06): one domain, one dorq.

    ``stored`` is every stored cycle of the domain (``cycle_id``, ``night``): the
    window, the named cycles by night, may skip none of them between its first and
    last night, except one on a night a named cycle has (a cycle drawn again) or one
    withdrawn from the gate (``withdrawn``: its reason; `dq audit withdraw`), which
    the pool names. That keeps the window from being chosen around a bad cycle: a
    cycle is left out only by a recorded decision, and a withdrawn one is refused
    by name. Each cycle must be usable
    on its own terms (no pending units, a second verification at the bar), or the
    pooled verdict says which is not. Warns when the nights were run by different
    fafnir releases, or by one not recorded: the SQL checks may differ (#285 changed
    ``stale`` and ``gap`` in 3.7.0).
    """
    if not gates:
        raise PoolRefused("Nothing to pool.")
    domains = sorted({g.domain for g in gates})
    if len(domains) > 1:
        raise PoolRefused(
            "Cycles of different domains cannot be pooled: "
            + "; ".join(
                f"{d}: {', '.join(g.cycle_id for g in gates if g.domain == d)}"
                for d in domains
            )
        )
    versions = sorted({g.dorq_version or "?" for g in gates})
    if len(versions) > 1:
        raise PoolRefused(
            "Cycles of different dorq versions cannot be pooled: "
            + "; ".join(
                f"dorq {v}: "
                + ", ".join(g.cycle_id for g in gates if (g.dorq_version or "?") == v)
                for v in versions
            )
        )
    out_of_gate = [g for g in gates if g.withdrawn]
    if out_of_gate:
        raise PoolRefused(
            "Withdrawn from the gate, so not pooled: "
            + "; ".join(f"{g.cycle_id} ({g.withdrawn})" for g in out_of_gate)
            + ". Leave it out: the window steps over it."
        )
    ordered = sorted(gates, key=lambda g: (g.night, g.cycle_id))
    named = {g.cycle_id for g in ordered}
    nights = {g.night for g in ordered}
    first, last = ordered[0].night, ordered[-1].night
    skipped = sorted(
        c["cycle_id"]
        for c in stored
        if first <= c["night"] <= last
        and c["cycle_id"] not in named
        and c["night"] not in nights
        and not c.get("withdrawn")
    )
    stepped = sorted(
        (c["night"], c["cycle_id"], c["withdrawn"])
        for c in stored
        if first <= c["night"] <= last
        and c["cycle_id"] not in named
        and c.get("withdrawn")
    )
    if skipped:
        raise PoolRefused(
            f"The window {first} to {last} skips cycle(s) {', '.join(skipped)}: pool "
            "consecutive cycles, or name them too."
        )
    out = PooledRecall(
        domain=domains[0],
        dorq_version=ordered[0].dorq_version,
        cycles=[g.cycle_id for g in ordered],
        nights=[g.night for g in ordered],
        withdrawn=[(c, why) for _, c, why in stepped],
    )
    units = [u for g in ordered for u in g.recall_units]
    out.confirmed_errors = len(units)
    out.recall, out.recall_any, out.paired = recall_of(units)
    unread = [u for g in ordered for u in g.unread_units]
    out.unread_errors = len(unread)
    out.unread = recall_of(unread)[0]
    out.blind_units = [u for g in ordered for u in g.blind_units]
    out.line = _recall_line(out.paired)
    fafnirs = {g.fafnir_version for g in ordered}
    unknown = [g.cycle_id for g in ordered if not g.fafnir_version]
    if unknown:
        out.warnings.append(
            "the fafnir that ran the night is not recorded for "
            + ", ".join(unknown)
            + ": check its SQL checks match the other nights' (#285 changed stale "
            "and gap in 3.7.0)"
        )
    known = sorted(v for v in fafnirs if v)
    if len(known) > 1:
        out.warnings.append(
            "the nights were run by fafnir "
            + ", ".join(known)
            + ": the SQL side of the comparison may have moved between them"
        )
    blocked = [(g.cycle_id, _usable(g)) for g in ordered]
    blocked = [(c, why) for c, why in blocked if why]
    if blocked:
        c, why = blocked[0]
        out.verdict = f"{why.split(':')[0]}: cycle {c}: {why.split(': ', 1)[1]}"
    else:
        out.verdict = _judged(
            [out.line], out.confirmed_errors, f" across {len(ordered)} cycle(s)"
        )
    return out


def pool_window(gates: Sequence[Gate], stored: Sequence[dict] = ()) -> PooledRecall:
    """Pool ``gates`` and give each its pooled verdict: its own lines with the
    recall line, and the error count, of the pool of it and the cycles before it
    in the window (DE-06). The cutover rule (two consecutive cycles met) reads
    these. Returns the pool of the whole window."""
    whole = pool(gates, stored)
    ordered = sorted(gates, key=lambda g: (g.night, g.cycle_id))
    for i, g in enumerate(ordered):
        prefix = pool(ordered[: i + 1], stored)
        g.pooled = prefix
        lines = [
            prefix.line if m == RECALL_LINE else (m, ok, d) for m, ok, d in g.lines
        ]
        g.pooled_verdict = _usable(g) or (
            prefix.verdict
            if prefix.verdict.startswith(("incomplete", "not usable"))
            else _judged(lines, prefix.confirmed_errors, f" across {i + 1} cycle(s)")
        )
    return whole


def format_pool(p: PooledRecall) -> str:
    lines = [
        f"pooled recall: {p.domain}, dorq {p.dorq_version or '?'}, "
        f"{len(p.cycles)} cycle(s): {', '.join(p.cycles)}",
        f"  nights {', '.join(str(n) for n in p.nights)}; {p.confirmed_errors} "
        f"confirmed errors among flagged bars in the nights' scope (n_eff "
        f"{p.recall['dorq'].n_eff:.1f})",
        *(
            f"  stepped over, withdrawn from the gate: {c} ({why})"
            for c, why in p.withdrawn
        ),
        "",
        "  recall on confirmed errors among flagged bars (a code the fault names), "
        "weighted:",
    ]
    for name in ("dorq", "sql"):
        lines.append(_estimate_line(name, p.recall[name]))
    d = p.paired
    lines += [
        f"    paired: dorq - sql {_fmt(d.get('difference'))}, one-sided 95% lower "
        f"bound {_fmt(d.get('lower_one_sided_95'))} (Newcombe); discordant "
        f"{d['discordant']['dorq_only']} dorq only, {d['discordant']['sql_only']} "
        f"sql only, exact McNemar p {d['mcnemar_p']:.4f}",
        *_unread_lines(p.unread_errors, p.unread),
        *_blind_lines(p.blind_units, len(p.cycles)),
        "",
    ]
    measure, ok, detail = p.line
    mark = "met" if ok else "not met" if ok is False else "n/a"
    lines.append(f"  {measure:<42} {mark:<8} {detail}")
    lines += [f"  warning: {w}" for w in p.warnings]
    lines += ["", f"  pooled verdict: {p.verdict}"]
    return "\n".join(lines)


def _unread_lines(count: int, unread: dict[str, Estimate]) -> list[str]:
    """Both engines' recall on the faults no engine reads, apart from the line."""
    if not count:
        return []
    return [
        f"  not in the recall line: {count} confirmed error(s) of a fault no engine "
        f"reads ({', '.join(UNREAD_FAULTS)}), weighted:",
        *(_estimate_line(name, unread[name]) for name in ("dorq", "sql")),
    ]


def _blind_lines(units: Sequence[tuple[float, bool]], nights: int = 1) -> list[str]:
    """The shared blind spot: the errors among bars no engine reported. Both engines
    miss every one by construction, so it is a rate, never a comparison."""
    if not units:
        return []
    e = blind_of(units)
    iv = e.interval
    errors = sum(1 for _, error in units if error)
    total = blind_total(units) / max(nights, 1)
    return [
        f"  blind spot, not in the recall line: {errors} confirmed error(s) among "
        f"{len(units)} judged bars no engine reported (missed by both, by "
        "construction), weighted:",
        f"    rate   {_fmt(e.value)}"
        + (f"  [{iv[0]:.3f}, {iv[1]:.3f}]" if iv else "")
        + f"  on {e.count} (n_eff {e.n_eff:.1f}); about {total:,.0f} such bar(s) "
        + ("a night" if nights > 1 else "in the night's frame"),
    ]


def _estimate_line(name: str, e: Estimate) -> str:
    iv = e.interval
    return (
        f"    {name:<6} {_fmt(e.value)}"
        + (f"  [{iv[0]:.3f}, {iv[1]:.3f}]" if iv else "")
        + f"  on {e.count} (n_eff {e.n_eff:.1f})"
    )


def format_gate(g: Gate) -> str:
    lines = [
        f"audit cycle {g.cycle_id}: {g.domain}, night {g.night}, dorq "
        f"{g.dorq_version or '?'}",
        *(
            [
                "  WITHDRAWN from the gate"
                + (f" on {g.withdrawn_at:%Y-%m-%d}" if g.withdrawn_at else "")
                + f": {g.withdrawn}. Shown for information; no verdict or streak "
                "counts it."
            ]
            if g.withdrawn
            else []
        ),
        f"  units: {g.drawn} drawn, {g.judged} judged, {g.unverifiable} unverifiable, "
        f"{g.pending} pending; {g.confirmed_errors} confirmed errors"
        + "".join(
            f" ({n} {what}, not in the recall line)"
            for n, what in (
                (g.unread_errors, "of a fault no engine reads"),
                (g.blind_errors, "among bars no engine reported"),
            )
            if n
        ),
        *_scope_lines(g),
        "",
        "  precision, strict (right / judged), weighted, 95% Wilson on Kish's n:",
    ]
    for sev in ("warn", "error"):
        lines.append(f"   at {'warn and above' if sev == 'warn' else 'error'}:")
        for name in ("dorq", "sql"):
            lines.append(_estimate_line(name, g.precision[name][sev].strict))
    if g.domain == "statements":
        lines.append(
            _estimate_line(
                "dorq before withholding", g.precision_before_withholding.strict
            )
        )
    if g.precision_by_code:
        lines.append("   dorq by code (warn and above):")
        for code, p in g.precision_by_code.items():
            lines.append(_estimate_line(code, p.strict))
    lines += [
        "",
        "  recall on confirmed errors among flagged bars (a code the fault names), "
        "weighted:",
    ]
    for name in ("dorq", "sql"):
        lines.append(_estimate_line(name, g.recall[name]))
    p = g.paired
    lines += [
        f"    paired: dorq - sql {_fmt(p.get('difference'))}, one-sided 95% lower "
        f"bound {_fmt(p.get('lower_one_sided_95'))} (Newcombe); discordant "
        f"{p['discordant']['dorq_only']} dorq only, {p['discordant']['sql_only']} "
        f"sql only, exact McNemar p {p['mcnemar_p']:.4f}",
        *_unread_lines(g.unread_errors, g.unread),
        *_blind_lines(g.blind_units),
        "",
        f"  calibration: ECE {_fmt(g.ece)} on {g.ece_points} reports",
    ]
    v = g.volume
    if v:
        lines += [
            "  volume as written (warn and above):",
            f"    standing  dorq {_dash(v['standing']['dorq'])}  sql "
            f"{_dash(v['standing']['sql'])}  ratio {_fmt(v['standing']['ratio'])}",
            f"    new       dorq {_dash(v['new']['dorq'])}  sql "
            f"{_dash(v['new']['sql'])}  ratio {_fmt(v['new']['ratio'])}",
        ]
    s = g.second
    lines += [
        f"  second verification: {s['checked']} of {s['drawn']} checked, agreement "
        f"{_fmt(s['agreement'])}"
        + (
            f"; disagree on {', '.join(map(str, s['disagree']))}"
            if s["disagree"]
            else ""
        ),
        "",
    ]
    for measure, ok, detail in g.lines:
        mark = "met" if ok else "not met" if ok is False else "n/a"
        lines.append(f"  {measure:<42} {mark:<8} {detail}")
    lines += ["", f"  verdict: {g.verdict}"]
    if g.whole is not None:
        lines += ["", *_whole_lines(g.whole)]
    return "\n".join(lines)


def _scope_lines(g: Gate) -> list[str]:
    if g.scope is None:
        return ["  scope: every unit (no night scope given)"]
    sc = g.scope.as_dict()
    if sc["full"]:
        return ["  scope: the whole history (the run judged everything)"]
    return [
        f"  scope: the night's window from {sc['start']} (since {sc['since']} less "
        f"{sc['slack_days']} days' slack) and the whole history of "
        f"{sc['backfill_securities']} backfilled securities;",
        f"         {g.outside} judged units outside it ({g.outside_errors} confirmed "
        "errors) are reported below, outside the verdict",
    ]


def _whole_lines(w: Gate) -> list[str]:
    """The gate on every unit, in short: for information, never the verdict."""
    pr, rc = w.precision, w.recall
    return [
        "  for information, every judged unit (the night's scope and the history "
        "only the SQL checks rescan):",
        f"    {w.judged} judged, {w.confirmed_errors} confirmed errors",
        f"    precision warn and above: dorq {_fmt(pr['dorq']['warn'].strict.value)}, "
        f"sql {_fmt(pr['sql']['warn'].strict.value)}",
        f"    recall: dorq {_fmt(rc['dorq'].value)}, sql {_fmt(rc['sql'].value)}; "
        f"paired difference {_fmt(w.paired.get('difference'))}",
    ]
