"""``fafnir indicators composite``: computing the composites into the warehouse,
measuring them, and checking what is stored (ADR 0033 §5; EI-13, #347).

:mod:`fafnir.indicators.composite` is the arithmetic; this module feeds it the
vintages and writes what it returns. Three runs share one loop:

``update``
    Computes each composite as of every date after its last computation on which an
    input gained a vintage, and stores the months that changed (migration 0062). It
    first takes the inputs' high-water marks (:func:`repo.composite_high_water`):
    every computation of the run reads exactly the vintages at or below them, and
    records them, so a vintage loaded later never changes a stored as-of value: it
    is read from the next computation on.
``measure``
    The same computation over the whole history, written nowhere, for a composite
    the inventory lists whether or not it is registered: each composite's range of
    values and the bounds :func:`fafnir.indicators.lags.propose_bounds` gives for
    it, for the inventory edit that lets ``sync`` register it.
``verify``
    Rebuilds every stored computation from the set its rule names and compares the
    rows, the members present, the base and the counts of what was read. A
    difference is an ``indicator_composite_mismatch`` flag (``error``).

Memory is bounded by the observations, never by the vintages: the vintages are
streamed in availability order (NFCI's weekly restatements alone are about 940,000
rows) and each observation keeps only its winning vintage.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Iterable, Iterator, Optional, Sequence

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.dq import checks
from fafnir.indicators import composite as cm

#: ops.ingestion_run's source and endpoint for an update.
RUN_SOURCE = "fafnir"
RUN_ENDPOINT = "indicator-composites"

#: Commit (and checkpoint the run) after this many computations.
COMMIT_EVERY = 250

#: At most this many differences are kept in a verify result and its flag.
MISMATCH_DETAIL_LIMIT = 20

CHECK = checks.INDICATOR_COMPOSITE_CHECKS[0]


# ---------------------------------------------------------------------------
# What to compute
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Target:
    """A composite to compute: its spec, and its registry id (None when only the
    inventory lists it)."""

    spec: cm.Spec
    indicator_id: Optional[int]
    inputs: dict[str, int]

    @property
    def registered(self) -> bool:
        return self.indicator_id is not None

    @property
    def indicators(self) -> list[str]:
        return [
            leg.split(":", 1)[1]
            for leg in self.spec.legs
            if leg.startswith("indicator:")
        ]

    @property
    def treasury(self) -> list[str]:
        return [
            leg.split(":", 1)[1]
            for leg in self.spec.legs
            if leg.startswith("treasury:")
        ]


def targets(
    db: Database,
    codes: Optional[Sequence[str]] = None,
    inventory: Any = None,
) -> list[Target]:
    """The composites to compute, from the registry; with ``inventory`` also those
    only the inventory lists (``measure``). Members are always the registry's: a
    composite is computed from what is loaded. Refused, with every reason, when a
    member is not registered or a member or method is one cb_style_v1 cannot take.
    """
    rows = repo.composite_series(db)
    registered = {r["code"]: r for r in rows if r["composite_of"]}
    members_of: dict[str, list[dict]] = {}
    for r in rows:
        if r["composite"]:
            members_of.setdefault(r["composite"], []).append(r)
    listed: dict[str, Any] = {}
    if inventory is not None:
        for code in inventory.composites:
            listed[code] = inventory.series[code]
    known = sorted(set(registered) | set(listed))
    wanted = list(codes) if codes else known
    problems: list[str] = []
    out: list[Target] = []
    for code in wanted:
        if code not in known:
            problems.append(
                f"{code} is not a composite"
                + (
                    " the registry or the inventory lists"
                    if inventory
                    else " registered"
                )
            )
            continue
        row = registered.get(code)
        entry = listed.get(code)
        derivation = row["derivation"] if row else entry.derivation
        panel = row["composite_of"] if row else entry.composite_of
        base_year = row["base_year"] if row else entry.base_year
        share = row["min_member_share"] if row else entry.min_member_share
        if entry is not None:
            expected = sorted(
                s.code for s in inventory.series.values() if s.composite == panel
            )
            have = sorted(m["code"] for m in members_of.get(panel, []))
            missing = [c for c in expected if c not in have]
            if missing:
                problems.append(
                    f"{code}: members {', '.join(missing)} are in the inventory and not "
                    "registered: sync them first"
                )
                continue
        try:
            version = cm.derivation_version(derivation)
            members = tuple(
                cm.member_from_registry(m)
                for m in sorted(members_of.get(panel, []), key=lambda m: m["code"])
            )
        except cm.CompositeRefused as exc:
            problems.append(f"{code}: {exc}")
            continue
        if not members:
            problems.append(f"{code}: no registered series is a member of it")
            continue
        spec = cm.Spec(
            code=code,
            panel=panel,
            derivation=derivation,
            version=version,
            base_year=int(base_year),
            min_member_share=Decimal(share),
            members=members,
        )
        stored = [
            leg.split(":", 1)[1] for leg in spec.legs if leg.startswith("indicator:")
        ]
        ids = repo.composite_input_ids(db, stored)
        absent = [c for c in stored if c not in ids]
        if absent:
            problems.append(f"{code}: inputs {', '.join(absent)} are not registered")
            continue
        out.append(Target(spec, int(row["indicator_id"]) if row else None, ids))
    if problems:
        raise cm.CompositeRefused("; ".join(problems))
    return out


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------
@dataclass
class RunResult:
    """One composite's update or measure."""

    code: str
    derivation: str
    version: int
    registered: bool
    dry_run: bool
    after: Optional[dt.date] = None
    first_as_of: Optional[dt.date] = None
    last_as_of: Optional[dt.date] = None
    computations: int = 0
    rows: int = 0
    vintages_read: int = 0
    vintage_high_water: Optional[int] = None
    treasury_loaded_through: Optional[dt.datetime] = None
    low: Optional[Decimal] = None
    high: Optional[Decimal] = None
    base: Optional[str] = None
    base_month: Optional[dt.date] = None
    proposed_bounds: Optional[tuple[Decimal, Decimal]] = None

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "derivation": self.derivation,
            "derivation_version": self.version,
            "registered": self.registered,
            "dry_run": self.dry_run,
            "computed_after": _iso(self.after),
            "first_as_of": _iso(self.first_as_of),
            "last_as_of": _iso(self.last_as_of),
            "computations": self.computations,
            "rows": self.rows,
            "vintages_read": self.vintages_read,
            "vintage_high_water": self.vintage_high_water,
            "treasury_loaded_through": _iso(self.treasury_loaded_through),
            "value_low": _text(self.low),
            "value_high": _text(self.high),
            "base": self.base,
            "base_month": _iso(self.base_month),
            "proposed_bounds": (
                [_text(b) for b in self.proposed_bounds]
                if self.proposed_bounds
                else None
            ),
        }


@dataclass
class Mismatch:
    as_of: dt.date
    kind: str
    detail: dict

    def as_dict(self) -> dict:
        return {"as_of": self.as_of.isoformat(), "kind": self.kind, **self.detail}


@dataclass
class VerifyResult:
    code: str
    version: int
    computations: int = 0
    rows: int = 0
    mismatches: int = 0
    mismatching_dates: int = 0
    first_mismatch: Optional[dt.date] = None
    detail: list[Mismatch] = field(default_factory=list)

    @property
    def matches(self) -> bool:
        return self.mismatches == 0

    def note(self, item: Mismatch) -> None:
        self.mismatches += 1
        if self.first_mismatch is None or item.as_of < self.first_mismatch:
            self.first_mismatch = item.as_of
        if len(self.detail) < MISMATCH_DETAIL_LIMIT:
            self.detail.append(item)

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "derivation_version": self.version,
            "computations": self.computations,
            "rows": self.rows,
            "matches": self.matches,
            "mismatches": self.mismatches,
            "mismatching_dates": self.mismatching_dates,
            "first_mismatch": _iso(self.first_mismatch),
            "detail": [m.as_dict() for m in self.detail],
        }


def _iso(value: Any) -> Optional[str]:
    return None if value is None else value.isoformat()


def _text(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else format(value, "f")


# ---------------------------------------------------------------------------
# The rows a computation stores
# ---------------------------------------------------------------------------
def rows_to_store(
    computation: cm.Computation, state: dict[dt.date, tuple]
) -> list[cm.MonthValue]:
    """The months of ``computation`` that differ from what is stored (``state``:
    obs_date -> (value_text, members present, null reason)); change-only, like
    every vintage. A month no member reaches and that was never stored is not a
    row."""
    out = []
    for month in sorted(computation.months):
        mv = computation.months[month]
        held = state.get(mv.obs_date)
        if held is None and mv.present == 0:
            continue
        if held != mv.stored():
            out.append(mv)
    return out


def _row(raw: dict) -> cm.Row:
    return cm.Row(
        leg=raw["leg"],
        obs_date=raw["obs_date"],
        value=raw["value"],
        available_on=raw["available_on"],
        realtime_start=raw["realtime_start"],
        vintage_id=raw["vintage_id"],
        vintage_source=raw["vintage_source"],
    )


# ---------------------------------------------------------------------------
# update and measure
# ---------------------------------------------------------------------------
def run(
    db: Database,
    reader: Database,
    target: Target,
    *,
    as_of: Optional[dt.date] = None,
    dry_run: bool = False,
    measure: bool = False,
    run_log: Any = None,
    progress: Optional[Callable[[str], None]] = None,
) -> RunResult:
    """Compute ``target`` as of every new event date up to ``as_of`` (inclusive;
    None: every one), and store the change-only rows unless ``dry_run`` or
    ``measure``. ``reader`` streams the vintages: a second connection, because a
    streamed query holds its connection until it ends. ``measure`` computes the
    whole history from nothing and ignores what is stored.
    """
    spec = target.spec
    write = not (dry_run or measure)
    if write and not target.registered:
        raise cm.CompositeRefused(
            f"{spec.code} is not registered: measure it (fafnir indicators composite "
            "measure), set its bounds in the inventory, and sync it first"
        )
    result = RunResult(
        spec.code, spec.derivation, spec.version, target.registered, not write
    )
    high, loaded = repo.composite_high_water(
        db, list(target.inputs.values()), target.treasury
    )
    db.commit() if write else db.rollback()
    result.vintage_high_water, result.treasury_loaded_through = high, loaded

    after: Optional[dt.date] = None
    state: dict[dt.date, tuple] = {}
    if target.registered and not measure:
        last = repo.composite_last_computation(db, target.indicator_id, spec.version)
        if last is not None:
            if list(last["members"]) != list(spec.member_codes):
                raise cm.CompositeRefused(
                    f"{spec.code}: its stored computations read the members "
                    f"{', '.join(last['members'])}, and the registry now lists "
                    f"{', '.join(spec.member_codes)}: a change of membership is a new "
                    "derivation version (ADR 0033 §5), never a continuation"
                )
            if high < last["vintage_high_water"]:
                raise cm.CompositeRefused(
                    f"{spec.code}: the inputs' highest vintage id {high} is below the "
                    f"last computation's {last['vintage_high_water']}: a vintage it "
                    "read has gone (a purge?)"
                )
            after = last["as_of"]
        for r in repo.composite_stored_latest(db, target.indicator_id, spec.version):
            state[r["obs_date"]] = (
                r["value_text"],
                r["members_present"],
                r["null_reason"],
            )
    result.after = after

    engine = cm.Engine(spec)
    pending = 0
    day: Optional[dt.date] = None

    def compute(event: dt.date) -> None:
        nonlocal pending
        computation = engine.compute(event)
        rows = rows_to_store(computation, state)
        for mv in rows:
            state[mv.obs_date] = mv.stored()
            if mv.value is not None:
                result.low = (
                    mv.value if result.low is None else min(result.low, mv.value)
                )
                result.high = (
                    mv.value if result.high is None else max(result.high, mv.value)
                )
        if write:
            repo.insert_composite_computation(
                db,
                indicator_id=target.indicator_id,
                version=spec.version,
                as_of=event,
                high=high,
                loaded=loaded,
                members=spec.member_codes,
                base=computation.base,
                base_month=computation.base_month,
                rows=rows,
                reads=computation.reads,
                ingestion_run_id=getattr(run_log, "run_id", None),
            )
            pending += 1
            if run_log is not None:
                run_log.rows_inserted += len(rows)
            if pending >= COMMIT_EVERY:
                _checkpoint(db, run_log)
                pending = 0
        result.computations += 1
        result.rows += len(rows)
        result.first_as_of = result.first_as_of or event
        result.last_as_of = event
        result.base, result.base_month = computation.base, computation.base_month

    def due(event: dt.date) -> bool:
        return (after is None or event > after) and (as_of is None or event <= as_of)

    for raw in repo.stream_composite_inputs(
        reader, target.indicators, target.treasury, high, loaded
    ):
        avail = raw["available_on"]
        if day is not None and avail != day:
            event = day + dt.timedelta(days=1)
            if due(event):
                compute(event)
            elif as_of is not None and event > as_of:
                break
        day = avail
        engine.apply(_row(raw))
        result.vintages_read += 1
    else:
        if day is not None and due(day + dt.timedelta(days=1)):
            compute(day + dt.timedelta(days=1))
    reader.rollback()
    if write:
        _checkpoint(db, run_log)
    else:
        db.rollback()
    if measure and result.low is not None:
        from fafnir.indicators.lags import propose_bounds

        result.proposed_bounds = propose_bounds([result.low, result.high])
    if progress:
        progress(f"{spec.code}: {result.computations} computations, {result.rows} rows")
    return result


def _checkpoint(db: Database, run_log: Any) -> None:
    if run_log is not None and hasattr(run_log, "checkpoint"):
        run_log.checkpoint()  # commits
    else:
        db.commit()


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------
class _Peek:
    """An iterator one item ahead."""

    def __init__(self, items: Iterable[dict]):
        self._it: Iterator[dict] = iter(items)
        self.head: Optional[dict] = next(self._it, None)

    def take_while(self, keep: Callable[[dict], bool]) -> Iterator[dict]:
        while self.head is not None and keep(self.head):
            item, self.head = self.head, next(self._it, None)
            yield item


def verify(
    db: Database,
    readers: Sequence[Database],
    target: Target,
) -> VerifyResult:
    """Rebuild every stored computation of ``target`` from the set its rule names
    and compare it with what is stored. Writes nothing; :func:`flag` records the
    result. ``readers`` are three connections, one per stream."""
    spec = target.spec
    result = VerifyResult(spec.code, spec.version)
    if not target.registered:
        return result
    comps = repo.composite_computations(db, target.indicator_id, spec.version)
    db.rollback()
    if not comps:
        return result
    result.computations = len(comps)
    previous_high = -1
    for c in comps:
        if c["vintage_high_water"] < previous_high:
            result.note(
                Mismatch(
                    c["as_of"],
                    "high_water_falls",
                    {
                        "vintage_high_water": c["vintage_high_water"],
                        "before": previous_high,
                    },
                )
            )
        previous_high = c["vintage_high_water"]

    inputs = _Peek(
        repo.stream_composite_inputs_scheduled(
            readers[0],
            target.indicator_id,
            spec.version,
            target.indicators,
            target.treasury,
        )
    )
    stored = _Peek(
        repo.stream_composite_stored(readers[1], target.indicator_id, spec.version)
    )
    reads = _Peek(
        repo.stream_composite_reads(readers[2], target.indicator_id, spec.version)
    )
    engine = cm.Engine(spec)
    state: dict[dt.date, tuple] = {}
    missing: set[dt.date] = set()
    bad_dates: set[dt.date] = set()

    def note(item: Mismatch) -> None:
        bad_dates.add(item.as_of)
        result.note(item)

    for c in comps:
        when = c["as_of"]
        for raw in inputs.take_while(lambda r: r["included"] <= when):
            natural = raw["available_on"] + dt.timedelta(days=1)
            reached = raw["previous_high"]
            if raw["by_date"] != natural and (
                reached or (reached is None and raw["by_load"] <= raw["by_date"])
            ):
                missing.add(natural)
            engine.apply(_row(raw))
        computation = engine.compute(when)
        expected = {
            mv.obs_date: mv.stored() for mv in rows_to_store(computation, state)
        }
        actual: dict[dt.date, tuple] = {}
        for s in stored.take_while(lambda r: r["realtime_start"] <= when):
            if s["realtime_start"] != when:
                note(
                    Mismatch(
                        s["realtime_start"],
                        "row_without_computation",
                        {"obs_date": s["obs_date"].isoformat()},
                    )
                )
            if s["members_total"] != engine.total:
                note(
                    Mismatch(
                        when,
                        "members_total",
                        {
                            "obs_date": s["obs_date"].isoformat(),
                            "stored": s["members_total"],
                            "rebuilt": engine.total,
                        },
                    )
                )
            actual[s["obs_date"]] = (
                s["value_text"],
                s["members_present"],
                s["null_reason"],
            )
        result.rows += len(actual)
        for obs in sorted(set(expected) | set(actual)):
            if expected.get(obs) != actual.get(obs):
                note(
                    Mismatch(
                        when,
                        "value",
                        {
                            "obs_date": obs.isoformat(),
                            "stored": _shown(actual.get(obs)),
                            "rebuilt": _shown(expected.get(obs)),
                        },
                    )
                )
        state.update(actual)
        if c["rows_stored"] != len(actual):
            note(
                Mismatch(
                    when,
                    "rows_stored",
                    {"recorded": c["rows_stored"], "found": len(actual)},
                )
            )
        if list(c["members"]) != list(spec.member_codes):
            note(
                Mismatch(
                    when,
                    "members",
                    {"stored": list(c["members"]), "registry": list(spec.member_codes)},
                )
            )
        if (c["base"], c["base_month"]) != (computation.base, computation.base_month):
            note(
                Mismatch(
                    when,
                    "base",
                    {
                        "stored": [c["base"], _iso(c["base_month"])],
                        "rebuilt": [computation.base, _iso(computation.base_month)],
                    },
                )
            )
        recorded = [
            (
                r["input"],
                r["vintages_read"],
                r["observations"],
                r["max_vintage_id"],
                r["last_available_on"],
                r["dated_by_rule"],
                r["dated_until"],
            )
            for r in reads.take_while(lambda r: r["as_of"] <= when)
        ]
        rebuilt = [r.as_tuple() for r in computation.reads]
        if recorded != rebuilt:
            note(
                Mismatch(
                    when,
                    "reads",
                    {
                        "stored": [_listed(r) for r in recorded],
                        "rebuilt": [_listed(r) for r in rebuilt],
                    },
                )
            )
    last = comps[-1]["as_of"]
    for day in sorted(d for d in missing if d <= last):
        note(
            Mismatch(
                day,
                "computation_missing",
                {
                    "reason": "an input gained a vintage the day before, and no computation "
                    "is stored for this date",
                },
            )
        )
    for reader in readers:
        reader.rollback()
    result.mismatching_dates = len(bad_dates)
    return result


def _shown(value: Optional[tuple]) -> Optional[dict]:
    if value is None:
        return None
    return {
        "value_text": value[0],
        "members_present": value[1],
        "null_reason": value[2],
    }


def _listed(row: tuple) -> list:
    return [_iso(v) if isinstance(v, dt.date) else v for v in row]


def flag(
    db: Database, result: VerifyResult, ingestion_run_id: Optional[int] = None
) -> bool:
    """Record a mismatch as ``indicator_composite_mismatch`` (``error``), once per
    composite, method version and first mismatching date. True when written."""
    if result.matches:
        return False
    return repo.add_dq_flag_once(
        db,
        check_name=CHECK,
        severity="error",
        table_name="core.indicator_vintage",
        record_key={
            "series_code": result.code,
            "derivation_version": result.version,
            "first_as_of": result.first_mismatch.isoformat(),
        },
        detail={
            "mismatches": result.mismatches,
            "mismatching_dates": result.mismatching_dates,
            "computations": result.computations,
            "examples": [m.as_dict() for m in result.detail],
        },
        ingestion_run_id=ingestion_run_id,
    )
