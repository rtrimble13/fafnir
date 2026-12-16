"""What ``fafnir indicators`` writes to the registry, planned before it is written.

The inventory (:mod:`fafnir.indicators.inventory`) is the desired state; the
registry (migration 0057) is what the database holds. :func:`plan_sync` compares
the two and returns a :class:`Plan`: the changes it would apply, each of which
becomes one ``core.indicator_event`` row, and the series it refuses, each with
every reason. Nothing here touches the database: the repository reads the state
(:func:`fafnir.db.repository.indicator_registry_state`) and applies the plan
(:func:`fafnir.db.repository.apply_indicator_changes`), and the CLI decides
whether to.

The rules (ADR 0031 §2 to §4, and the decisions recorded in doc/operations.md,
"The indicator registry"):

- **A series is applied whole or not at all.** If any part of one entry is
  refused, nothing of that entry is written; the other entries are applied, and
  the command exits non-zero ("drift it will not apply").
- **Active needs a lag rule and bounds.** A series that would be active without
  them is refused (a derived series needs no lag rule: its availability is its
  inputs'). Nothing is defaulted.
- **Identity never changes.** ``source``, ``source_code``, ``frequency``,
  ``geography`` and ``composite_of`` are fixed at registration; a file that
  changes one is refused (a different series is a new code).
- **History is appended, in date order.** A series' first lifecycle and
  classification records hold from the start (``-infinity``). A retirement, a
  reactivation and a reclassification take their date from the file
  (``retired_from``, ``active_from``, ``classification_from``), and the date must
  be after the record it follows. A retirement already made is not moved.
- **Nothing leaves by sync.** A registered series missing from the file is
  reported, not retired or deleted; a series leaves the registry only by purge,
  and a purged code in the file is refused, never registered again.
- **Source-stated fields** (units, seasonal adjustment, release, release time)
  are set only where the file states them. ``fafnir indicators measure-lags``
  prints what FRED states for the inventory; the loader never writes them, and
  refuses a FRED series whose units or seasonal adjustment are missing here or
  differ at FRED (:mod:`fafnir.ingest.indicators`).

The module also holds the two checks the CLI makes outside the database: the
inventory file's git commit (:func:`inventory_commit`) and the logical dump that
must exist before a purge (:func:`find_dump`).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Optional

from fafnir.indicators import inventory as inv

#: The lowest effective date: a series' first records hold from the start.
FROM_THE_START = inv.FROM_THE_START

#: The tables a purge deletes from, as the purge function names them in its
#: result, and as ``pg_restore -l`` lists their data. A dump must hold every one.
PURGED_TABLES = (
    "core.indicator_vintage",
    "landing.economic_payload",
    "core.indicator_classification",
    "core.indicator_lifecycle",
    "core.indicator_series",
)
#: The tables a dump must hold before a purge: what the purge deletes, and the
#: event log that records the series' history.
DUMP_TABLES = PURGED_TABLES + ("core.indicator_event",)


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Change:
    """One registry change: one ``core.indicator_event`` row and what it writes.

    ``action`` is the event's: ``add`` writes the series row with its first
    lifecycle and classification records; ``update`` changes fields of the series
    row; ``retire`` and ``reactivate`` write a lifecycle record; ``reclassify``
    writes classification records.
    """

    code: str
    action: str
    fields: dict = field(default_factory=dict)
    before: dict = field(default_factory=dict)
    lifecycle: tuple[dict, ...] = ()
    classifications: tuple[dict, ...] = ()

    def event_change(self) -> dict:
        """The event's ``change`` column: what was written, as JSON."""
        out: dict[str, Any] = {}
        if self.action == "add":
            out["fields"] = jsonable(self.fields)
        elif self.fields:
            out["fields"] = {
                name: {
                    "before": jsonable(self.before.get(name)),
                    "after": jsonable(value),
                }
                for name, value in self.fields.items()
            }
        if self.lifecycle:
            out["lifecycle"] = [dict(r) for r in self.lifecycle]
        if self.classifications:
            out["classification"] = [jsonable(dict(r)) for r in self.classifications]
        return out

    def as_dict(self) -> dict:
        return {"code": self.code, "action": self.action, "change": self.event_change()}


@dataclass(frozen=True)
class Refusal:
    """An entry the sync will not apply, with every reason."""

    code: str
    reasons: tuple[str, ...]

    def as_dict(self) -> dict:
        return {"code": self.code, "reasons": list(self.reasons)}


@dataclass
class Plan:
    """What a sync would do: changes in order, refusals, and what it leaves."""

    changes: list[Change] = field(default_factory=list)
    refusals: list[Refusal] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    not_in_file: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def drift(self) -> bool:
        """Whether the file and the registry differ after this plan is applied:
        something refused, or registered and missing from the file."""
        return bool(self.refusals or self.not_in_file)

    def summary(self) -> dict:
        counts: dict[str, int] = {}
        for change in self.changes:
            counts[change.action] = counts.get(change.action, 0) + 1
        return {
            "counts": {
                "changes": len(self.changes),
                **{a: counts.get(a, 0) for a in _ACTIONS},
                "refused": len(self.refusals),
                "unchanged": len(self.unchanged),
                "not_in_file": len(self.not_in_file),
            },
            "changes": [c.as_dict() for c in self.changes],
            "refusals": [r.as_dict() for r in self.refusals],
            "not_in_file": list(self.not_in_file),
            "notes": list(self.notes),
        }


_ACTIONS = ("add", "update", "retire", "reactivate", "reclassify")


# ---------------------------------------------------------------------------
# The registry as stored
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Stored:
    """One registered series as the repository reads it: its fields (named as
    :data:`fafnir.indicators.inventory.SERIES_FIELDS`), its current lifecycle
    record and its current classification record of each basis."""

    indicator_id: int
    fields: dict
    state: str
    state_from: str
    canonical: Optional[dict] = None
    empirical: Optional[dict] = None


@dataclass(frozen=True)
class State:
    """The registry: registered series by code, and purged codes with the time
    each was purged."""

    series: dict[str, Stored]
    purged: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------
def plan_sync(
    inventory: inv.Inventory, state: State, *, only: Optional[Iterable[str]] = None
) -> Plan:
    """Compare the file with the registry.

    ``only`` limits the plan to those codes (``fafnir indicators add``), and then
    a registered series missing from the file is not reported.
    """
    plan = Plan()
    codes = list(inventory.series) if only is None else list(only)
    for code in codes:
        entry = inventory.series.get(code)
        if entry is None:
            plan.refusals.append(Refusal(code, (f"{code} is not in the inventory",)))
            continue
        reasons: list[str] = []
        stored = state.series.get(code)
        if stored is None:
            changes = _plan_new(entry, state, reasons, plan.notes)
        else:
            changes = _plan_existing(entry, stored, reasons)
        if reasons:
            plan.refusals.append(Refusal(code, tuple(reasons)))
        elif changes:
            plan.changes.extend(changes)
        else:
            plan.unchanged.append(code)
    if only is None:
        plan.not_in_file = sorted(c for c in state.series if c not in inventory.series)
    return plan


def _plan_new(
    entry: inv.Series, state: State, reasons: list[str], notes: list[str]
) -> list[Change]:
    if entry.code in state.purged:
        reasons.append(
            f"was purged at {state.purged[entry.code]}: a purged code is never "
            "registered again. Remove the entry, or register the series under a new "
            "code"
        )
        return []
    gaps = entry.activation_gaps()
    if gaps:
        reasons.append(
            "cannot be added active: " + ", ".join(gaps) + " (the inventory must set "
            "them; nothing is defaulted, ADR 0031)"
        )
        return []
    stated = [k for k in ("active_from", "classification_from") if getattr(entry, k)]
    if stated:
        notes.append(
            f"{entry.code}: new, so its first lifecycle and classification records "
            f"hold from the start; {' and '.join(stated)} apply to a later change only"
        )
    lifecycle = ({"state": "active", "effective_from": FROM_THE_START},)
    changes = [
        Change(
            entry.code,
            "add",
            fields=entry.fields(),
            lifecycle=lifecycle,
            classifications=_records(
                entry, FROM_THE_START, canonical=True, empirical=True
            ),
        )
    ]
    if entry.retired_from:
        changes.append(
            Change(
                entry.code,
                "retire",
                lifecycle=({"state": "retired", "effective_from": entry.retired_from},),
            )
        )
    return changes


def _plan_existing(
    entry: inv.Series, stored: Stored, reasons: list[str]
) -> list[Change]:
    changes: list[Change] = []

    # Fields.
    desired = entry.fields()
    updates: dict[str, Any] = {}
    before: dict[str, Any] = {}
    for name in inv.SERIES_FIELDS:
        want = _normal(desired[name])
        have = _normal(stored.fields.get(name))
        if name in inv.SOURCE_STATED_FIELDS and want is None:
            continue
        if want == have:
            continue
        if name in inv.IMMUTABLE_FIELDS:
            reasons.append(
                f"{name} is {_show(have)} in the registry and {_show(want)} in the "
                "file: it never changes (a different series is a new code)"
            )
            continue
        updates[name] = desired[name]
        before[name] = stored.fields.get(name)
    if updates:
        changes.append(Change(entry.code, "update", fields=updates, before=before))

    # Lifecycle.
    final_state = stored.state
    if entry.retired_from:
        if stored.state == "active":
            if _after(entry.retired_from, stored.state_from):
                changes.append(
                    Change(
                        entry.code,
                        "retire",
                        lifecycle=(
                            {"state": "retired", "effective_from": entry.retired_from},
                        ),
                    )
                )
                final_state = "retired"
            else:
                reasons.append(
                    f"retired_from {entry.retired_from} is not after the active "
                    f"record from {stored.state_from}"
                )
        elif entry.retired_from != stored.state_from:
            reasons.append(
                f"retired from {stored.state_from} in the registry, and the file says "
                f"{entry.retired_from}: a retirement is not moved"
            )
    elif stored.state == "retired":
        if entry.active_from is None:
            reasons.append(
                f"retired from {stored.state_from} in the registry, and the file has "
                "no retired_from: to reactivate it, set active_from after that date; "
                f"to keep it retired, set retired_from = {stored.state_from}"
            )
        elif _after(entry.active_from, stored.state_from):
            changes.append(
                Change(
                    entry.code,
                    "reactivate",
                    lifecycle=(
                        {"state": "active", "effective_from": entry.active_from},
                    ),
                )
            )
            final_state = "active"
        else:
            reasons.append(
                f"active_from {entry.active_from} is not after the retirement from "
                f"{stored.state_from}"
            )
    if final_state == "active":
        gaps = entry.activation_gaps()
        if gaps:
            reasons.append("cannot be active: " + ", ".join(gaps))

    # Classification.
    if not entry.is_composite:
        records = _reclassify(entry, stored, reasons)
        if records:
            changes.append(Change(entry.code, "reclassify", classifications=records))
    return changes


def _reclassify(entry: inv.Series, stored: Stored, reasons: list[str]) -> tuple:
    when = entry.classification_from
    canonical_changes = stored.canonical is None or (
        stored.canonical.get("panel"),
        stored.canonical.get("source"),
    ) != (entry.panel, entry.canonical)
    empirical_changes = False
    if entry.empirical is None:
        if stored.empirical is not None:
            reasons.append(
                "the registry holds an empirical record "
                f"({stored.empirical.get('method')}) and the file has none: a "
                "classification record is never withdrawn"
            )
    elif stored.empirical is None:
        empirical_changes = True
    else:
        empirical_changes = (
            stored.empirical.get("method"),
            stored.empirical.get("evidence"),
        ) != (entry.empirical["method"], inv.evidence_of(entry.empirical))
    if not (canonical_changes or empirical_changes):
        return ()

    out: list[dict] = []
    for basis, changed, current in (
        ("canonical", canonical_changes, stored.canonical),
        ("empirical", empirical_changes, stored.empirical),
    ):
        if not changed:
            continue
        if current is None:
            # The first record of its basis holds from the start, like a new
            # series' (it is evidence only, never the record of use, so no read
            # of a panel changes).
            out.extend(
                _records(
                    entry,
                    FROM_THE_START,
                    canonical=basis == "canonical",
                    empirical=basis == "empirical",
                )
            )
            continue
        if when is None:
            reasons.append(
                f"its {basis} classification differs from the registry's (in force "
                f"from {current['effective_from']}): a reclassification needs "
                "classification_from, a date after that"
            )
        elif not _after(when, current["effective_from"]):
            reasons.append(
                f"classification_from {when} is not after the {basis} record in "
                f"force from {current['effective_from']}"
            )
        else:
            out.extend(
                _records(
                    entry,
                    when,
                    canonical=basis == "canonical",
                    empirical=basis == "empirical",
                )
            )
    return tuple(out) if not reasons else ()


def _records(
    entry: inv.Series, effective_from: str, *, canonical: bool, empirical: bool
) -> tuple[dict, ...]:
    """Classification records for an entry. The canonical record is the record of
    use (ADR 0031 §4, v1); the empirical one is evidence and carries no panel."""
    if entry.is_composite:
        return ()
    out = []
    if canonical:
        out.append(
            {
                "basis": "canonical",
                "panel": entry.panel,
                "source": entry.canonical,
                "method": None,
                "evidence": None,
                "is_record_of_use": True,
                "effective_from": effective_from,
            }
        )
    if empirical and entry.empirical is not None:
        out.append(
            {
                "basis": "empirical",
                "panel": None,
                "source": "fafnir",
                "method": entry.empirical["method"],
                "evidence": inv.evidence_of(entry.empirical),
                "is_record_of_use": False,
                "effective_from": effective_from,
            }
        )
    return tuple(out)


# ---------------------------------------------------------------------------
# Single changes (add | retire | reclassify) and the edit the file then needs
# ---------------------------------------------------------------------------
def plan_retire(state: State, code: str, effective_from: str) -> tuple[Plan, str]:
    """``fafnir indicators retire``: the plan and the inventory edit."""
    plan = Plan()
    stored = state.series.get(code)
    reasons = []
    if stored is None:
        reasons.append(f"{code} is not registered")
    elif stored.state != "active":
        reasons.append(f"already retired from {stored.state_from}")
    elif not _after(effective_from, stored.state_from):
        reasons.append(
            f"{effective_from} is not after the active record from {stored.state_from}"
        )
    if reasons:
        plan.refusals.append(Refusal(code, tuple(reasons)))
    else:
        plan.changes.append(
            Change(
                code,
                "retire",
                lifecycle=({"state": "retired", "effective_from": effective_from},),
            )
        )
    table = (
        "composite"
        if stored is not None and stored.fields.get("composite_of")
        else "series"
    )
    edit = _edit(table, code, [f"retired_from = {effective_from}"])
    return plan, edit


def plan_reclassify(
    state: State,
    code: str,
    panel: str,
    effective_from: str,
    canonical: Optional[str] = None,
) -> tuple[Plan, str]:
    """``fafnir indicators reclassify``: a new canonical record (the record of
    use) for one series, and the inventory edit. ``canonical`` is the record's
    source; without it, the current record's source is kept."""
    plan = Plan()
    stored = state.series.get(code)
    reasons = []
    source = canonical
    if panel not in inv.PANELS:
        reasons.append(f"panel must be one of {', '.join(inv.PANELS)}")
    if stored is None:
        reasons.append(f"{code} is not registered")
    elif stored.fields.get("composite_of"):
        reasons.append("a composite is not classified: composite_of is its panel")
    elif stored.canonical is None:
        reasons.append("it has no canonical record to follow")
    else:
        source = canonical or stored.canonical["source"]
        current = stored.canonical
        if (current["panel"], current["source"]) == (panel, source):
            reasons.append(f"its canonical record already says {panel} ({source})")
        elif not _after(effective_from, current["effective_from"]):
            reasons.append(
                f"{effective_from} is not after the canonical record in force from "
                f"{current['effective_from']}"
            )
    if reasons:
        plan.refusals.append(Refusal(code, tuple(reasons)))
        return plan, ""
    record = {
        "basis": "canonical",
        "panel": panel,
        "source": source,
        "method": None,
        "evidence": None,
        "is_record_of_use": True,
        "effective_from": effective_from,
    }
    plan.changes.append(Change(code, "reclassify", classifications=(record,)))
    lines = [f'panel = "{panel}"']
    if canonical is not None:
        lines.append(f"canonical = {json.dumps(canonical, ensure_ascii=False)}")
    lines.append(f"classification_from = {effective_from}")
    return plan, _edit("series", code, lines)


def add_edit(inventory_path: Path, code: str) -> str:
    """``fafnir indicators add``: the entry as the file the operator gave holds it,
    to be committed to ``doc/indicators/inventory.toml``."""
    block = entry_block(inventory_path.read_text("utf-8"), code)
    return (
        f"Commit this entry to doc/indicators/inventory.toml, as it is in "
        f"{inventory_path}, and run `fafnir indicators sync --dry-run` to see the "
        "file and the registry agree:\n\n" + block
    )


def entry_block(text: str, code: str) -> str:
    """The lines of one ``[[series]]`` or ``[[composite]]`` table in the file."""
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.startswith("[[")]
    for n, start in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(lines)
        body = lines[start:end]
        if any(re.match(rf'^code\s*=\s*"{re.escape(code)}"\s*$', b) for b in body):
            while body and not body[-1].strip():
                body.pop()
            return "".join(body)
    raise KeyError(code)


def _edit(table: str, code: str, lines: list[str]) -> str:
    return (
        f'In doc/indicators/inventory.toml, in the [[{table}]] whose code = "{code}", '
        "set:\n\n" + "".join(f"    {line}\n" for line in lines) + "\nand open a pull "
        "request: until it merges, `fafnir indicators sync --dry-run` shows the file "
        "and the registry apart."
    )


# ---------------------------------------------------------------------------
# The inventory's git commit
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class FileCommit:
    """The commit that last changed the inventory, and whether the working copy
    differs from it. ``commit`` is None outside a git checkout."""

    commit: Optional[str]
    dirty: bool
    problem: Optional[str] = None


def inventory_commit(path: Path) -> FileCommit:
    """The git commit of ``path`` (``git log -1 -- path``), and whether the file
    has uncommitted changes. A sync records the commit on every event, so it
    refuses a file whose content is not that commit's."""
    path = path.resolve()
    cwd = path.parent

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )

    try:
        log = git("log", "-1", "--format=%H", "--", path.name)
    except FileNotFoundError:
        return FileCommit(None, True, "git is not installed")
    commit = log.stdout.strip()
    if log.returncode != 0 or not commit:
        return FileCommit(None, True, f"{path} is not committed to a git checkout")
    status = git("status", "--porcelain", "--", path.name)
    if status.returncode != 0:
        return FileCommit(commit, True, status.stderr.strip() or "git status failed")
    return FileCommit(commit, bool(status.stdout.strip()))


# ---------------------------------------------------------------------------
# The dump a purge requires
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Archive:
    """What ``pg_restore -l`` says of a custom-format dump."""

    path: str
    created_at: Optional[dt.datetime]
    dbname: Optional[str]
    tables: frozenset[str]
    problem: Optional[str] = None


_CREATED = re.compile(
    r"^;\s+Archive created at (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC\s*$"
)
_DBNAME = re.compile(r"^;\s+dbname: (.+?)\s*$")
_DATA = re.compile(r"^\d+; \d+ \d+ TABLE DATA (\S+) (\S+) ")


def parse_toc(path: str, text: str) -> Archive:
    """Read ``pg_restore -l``'s listing, run with ``TZ=UTC`` so the archive's
    creation time is printed in UTC. The listing's format is pg_restore's
    (PostgreSQL 16): a header of ``;`` lines, then one line per entry."""
    created = dbname = None
    tables = set()
    for line in text.splitlines():
        if (m := _CREATED.match(line)) is not None:
            created = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=dt.timezone.utc
            )
        elif (m := _DBNAME.match(line)) is not None:
            dbname = m.group(1)
        elif (m := _DATA.match(line)) is not None:
            tables.add(f"{m.group(1)}.{m.group(2)}")
    problem = None
    if created is None:
        problem = "its listing gives no creation time in UTC"
    return Archive(path, created, dbname, frozenset(tables), problem)


def read_archive(path: Path) -> Archive:
    """``pg_restore -l`` on one file. A file it cannot read (truncated, not a
    custom-format dump) is an archive with a problem, never a match."""
    try:
        done = subprocess.run(
            ["pg_restore", "-l", str(path)],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},
        )
    except FileNotFoundError:
        return Archive(
            str(path), None, None, frozenset(), "pg_restore is not installed"
        )
    if done.returncode != 0:
        reason = (done.stderr.strip().splitlines() or ["pg_restore failed"])[-1]
        return Archive(str(path), None, None, frozenset(), reason)
    return parse_toc(str(path), done.stdout)


def judge_archive(archive: Archive, dbname: str, after: dt.datetime) -> Optional[str]:
    """Why ``archive`` is not a dump a purge may rely on, or None when it is: of
    database ``dbname``, holding the data of every table the purge touches, and
    created after ``after`` (the series' last write). The creation time is to the
    second; it must be strictly after, so a write in the same second refuses."""
    if archive.problem:
        return archive.problem
    if archive.dbname != dbname:
        return f"it is a dump of {archive.dbname!r}, not {dbname!r}"
    missing = [t for t in DUMP_TABLES if t not in archive.tables]
    if missing:
        return "it holds no data for " + ", ".join(missing)
    assert archive.created_at is not None
    if archive.created_at <= after:
        return (
            f"it was created at {archive.created_at.isoformat()}, not after the "
            f"series' last write at {after.astimezone(dt.timezone.utc).isoformat()}"
        )
    return None


def find_dump(
    backup_dir: Path, dbname: str, after: dt.datetime
) -> tuple[Optional[Archive], list[tuple[str, str]]]:
    """The newest dump in ``backup_dir`` a purge may rely on, and why each other
    file named like a dump was passed over. Dumps are ``fafnir_*.dump``, the
    names ``scripts/backup_dump.sh`` writes."""
    passed: list[tuple[str, str]] = []
    if not backup_dir.is_dir():
        return None, [(str(backup_dir), "is not a directory")]
    good: list[Archive] = []
    for path in sorted(backup_dir.glob("fafnir_*.dump")):
        archive = read_archive(path)
        reason = judge_archive(archive, dbname, after)
        if reason is None:
            good.append(archive)
        else:
            passed.append((path.name, reason))
    if not good:
        return None, passed
    newest = max(good, key=lambda a: a.created_at or dt.datetime.min)
    return newest, passed


# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------
def jsonable(value: Any) -> Any:
    """A value as JSON holds it: an exact decimal as text, a tuple as a list."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (tuple, list)):
        return [jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (dt.date, dt.time, dt.datetime)):
        return value.isoformat()
    return value


def _normal(value: Any) -> Any:
    """A field's value in the form the file and the database compare in."""
    if isinstance(value, list):
        return tuple(value)
    if isinstance(value, dt.time):
        return value.strftime("%H:%M")
    return value


def _show(value: Any) -> str:
    return "unset" if value is None else repr(jsonable(value))


def _after(date: str, than: str) -> bool:
    """Whether ISO date ``date`` is after ``than`` (an ISO date or ``-infinity``)."""
    if date == FROM_THE_START:
        return False
    if than == FROM_THE_START:
        return True
    return dt.date.fromisoformat(date) > dt.date.fromisoformat(than)
