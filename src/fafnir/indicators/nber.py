"""``doc/indicators/nber_turns.toml``: NBER's turn announcements, read and planned.

The file is the desired state of ``core.nber_turn_announcement`` (#383, ADR 0031
§4): one ``[[turn]]`` per peak or trough NBER's Business Cycle Dating Committee
announced, with the date it announced it and where that date was read. ``fafnir
indicators nber-sync`` loads it, in the registry's file-and-sync style
(:mod:`fafnir.indicators.registry`): :func:`plan` compares the file with the
table and returns what it would add and what it refuses; the repository writes it
(:func:`fafnir.db.repository.apply_nber_turns`), one ``core.nber_turn_event`` row
per turn.

The rules:

- **Append-only.** A turn in the table is never edited. A file that gives a loaded
  turn a different date or source is refused for that turn, and nothing is
  written for it (a trigger refuses the edit too, migration 0058).
- **Nothing leaves by sync.** A loaded turn missing from the file is reported.
- **An announcement follows its turn.** ``announced_on`` on or before
  ``turn_month`` is refused, as the table's check refuses it.
- **The chronology alternates.** In month order, peaks and troughs alternate; a
  file where two peaks or two troughs follow each other is refused.
- **Every entry cites NBER.** ``source_ref`` is a page on www.nber.org, and
  ``evidence`` labels the claim DOCUMENTED or MEASURED (the project's rule).
- **Every entry states its basis** (migration 0060; the owner's decision of
  2026-12-07, ADR 0033 §6). ``announced``: ``announced_on`` is the date of the
  Business Cycle Dating Committee's announcement, and ``source_ref`` is that
  announcement's page. ``stated``: the turn predates the committee's
  announcements (its month is before January 1980), ``announced_on`` is the
  file's ``stated_known_from``, which must be :data:`STATED_KNOWN_FROM`
  (1980-06-03, the committee's first announcement), and ``source_ref`` is NBER's
  chronology page. ``basis`` is never defaulted: an entry without it is refused.

Standard library only, like the inventory: nothing here touches the database.
"""

from __future__ import annotations

import datetime as dt
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

#: The file format this fafnir reads. Version 2 added ``basis`` and
#: ``stated_known_from`` (migration 0060).
SCHEMA_VERSION = 2
TURN_TYPES = ("peak", "trough")
EVIDENCE = ("DOCUMENTED", "MEASURED")
#: How a turn's ``announced_on`` is known (``core.nber_turn_announcement.basis``).
BASES = ("announced", "stated")
SOURCE_PREFIX = "https://www.nber.org/"
#: Where an announced turn's date is read: the committee's announcement pages.
ANNOUNCEMENT_PREFIX = (
    "https://www.nber.org/news/business-cycle-dating-committee-announcement-"
)
#: Where a stated turn's month is read: NBER's chronology table.
CHRONOLOGY_PAGE = (
    "https://www.nber.org/research/data/us-business-cycle-expansions-and-contractions"
)
#: The stated known-from date of every turn before the committee's announcements:
#: its first announcement, of the January 1980 peak (the owner's decision of
#: 2026-12-07; ADR 0033 §6). Changing it is the owner's decision, and an ADR.
STATED_KNOWN_FROM = dt.date(1980, 6, 3)
#: The month of the committee's first announced turn: a stated turn is before it.
FIRST_ANNOUNCED_MONTH = dt.date(1980, 1, 1)

_TOP_KEYS = {"schema_version", "stated_known_from", "turn"}
_TURN_KEYS = {
    "turn_month",
    "turn_type",
    "announced_on",
    "basis",
    "source_ref",
    "evidence",
    "note",
}


class TurnsRefused(ValueError):
    """The file is not one this fafnir can read; ``problems`` lists every reason."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


@dataclass(frozen=True)
class Turn:
    """One turn and the date it is known from, as the file or the table holds it."""

    turn_month: dt.date
    turn_type: str
    announced_on: dt.date
    source_ref: str
    basis: str
    evidence: Optional[str] = None
    note: Optional[str] = None

    @property
    def key(self) -> tuple[dt.date, str]:
        return (self.turn_month, self.turn_type)

    def label(self) -> str:
        return f"{self.turn_type} {self.turn_month:%Y-%m}"

    def row(self) -> dict:
        """What the table stores (evidence and note stay in the file)."""
        return {
            "turn_month": self.turn_month.isoformat(),
            "turn_type": self.turn_type,
            "announced_on": self.announced_on.isoformat(),
            "basis": self.basis,
            "source_ref": self.source_ref,
        }


def find_turns_file() -> Path:
    """Locate ``doc/indicators/nber_turns.toml``: ``FAFNIR_NBER_TURNS`` first, then
    a walk up from this file and from the current directory."""
    import os

    env = os.environ.get("FAFNIR_NBER_TURNS")
    if env:
        path = Path(env)
        if not path.is_file():
            raise FileNotFoundError(
                f"FAFNIR_NBER_TURNS is set, but {env} is not a file"
            )
        return path
    for base in [*Path(__file__).resolve().parents, Path.cwd()]:
        candidate = base / "doc" / "indicators" / "nber_turns.toml"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "Could not locate doc/indicators/nber_turns.toml. Give --file, set "
        "FAFNIR_NBER_TURNS, or run from the repository."
    )


def load(path: Path) -> list[Turn]:
    """Read and check the file at ``path``."""
    with open(path, "rb") as handle:
        try:
            doc = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise TurnsRefused([f"not TOML: {exc}"]) from exc
    return parse(doc)


def parse(doc: Any) -> list[Turn]:
    """Check a parsed file and return its turns in month order. Every problem is
    listed at once."""
    problems: list[str] = []
    if not isinstance(doc, dict):
        raise TurnsRefused(["the file is not a table"])
    for key in sorted(set(doc) - _TOP_KEYS):
        problems.append(f"unknown top-level key {key!r}")
    if doc.get("schema_version") != SCHEMA_VERSION:
        problems.append(
            f"schema_version is {doc.get('schema_version')!r}; this fafnir reads "
            f"{SCHEMA_VERSION}"
        )
    stated_from = doc.get("stated_known_from")
    if stated_from is not None and stated_from != STATED_KNOWN_FROM:
        problems.append(
            f"stated_known_from is {stated_from!r}; the stated known-from date is "
            f"{STATED_KNOWN_FROM} (the committee's first announcement), and changing "
            "it is the owner's decision (ADR 0033 §6)"
        )
    entries = doc.get("turn", [])
    if not isinstance(entries, list):
        problems.append("turn must be an array of tables ([[turn]])")
        entries = []
    turns: list[Turn] = []
    seen: set[tuple[dt.date, str]] = set()
    for n, entry in enumerate(entries, 1):
        where = f"turn {n}"
        if not isinstance(entry, dict):
            problems.append(f"{where} is not a table")
            continue
        for key in sorted(set(entry) - _TURN_KEYS):
            problems.append(f"{where}: unknown key {key!r}")
        month = entry.get("turn_month")
        kind = entry.get("turn_type")
        announced = entry.get("announced_on")
        source = entry.get("source_ref")
        basis = entry.get("basis")
        evidence = entry.get("evidence")
        note = entry.get("note")
        bad = False
        if type(month) is not dt.date:
            problems.append(f"{where}: turn_month must be a date (YYYY-MM-01)")
            bad = True
        elif month.day != 1:
            problems.append(f"{where}: turn_month {month} is not the first of a month")
            bad = True
        else:
            where = f"turn {n} ({kind} {month:%Y-%m})"
        if kind not in TURN_TYPES:
            problems.append(f"{where}: turn_type must be peak or trough, not {kind!r}")
            bad = True
        if type(announced) is not dt.date:
            problems.append(f"{where}: announced_on must be a date")
            bad = True
        elif type(month) is dt.date and announced <= month:
            problems.append(
                f"{where}: announced_on {announced} is not after the turn month "
                f"{month}: NBER announces a turn after it happens"
            )
            bad = True
        if not isinstance(source, str) or not source.startswith(SOURCE_PREFIX):
            problems.append(
                f"{where}: source_ref must cite NBER's page, a URL starting "
                f"{SOURCE_PREFIX}"
            )
            bad = True
        if basis not in BASES:
            problems.append(
                f"{where}: basis must be one of {', '.join(BASES)}, not {basis!r}; "
                "it is never defaulted"
            )
            bad = True
        elif basis == "announced":
            if isinstance(source, str) and not source.startswith(ANNOUNCEMENT_PREFIX):
                problems.append(
                    f"{where}: an announced turn cites the committee's announcement "
                    f"page, a URL starting {ANNOUNCEMENT_PREFIX}"
                )
                bad = True
        else:
            if stated_from is None:
                problems.append(
                    f"{where}: a stated turn needs the file's stated_known_from"
                )
                bad = True
            elif type(announced) is dt.date and announced != STATED_KNOWN_FROM:
                problems.append(
                    f"{where}: a stated turn is known from the stated date "
                    f"{STATED_KNOWN_FROM}, not {announced}"
                )
                bad = True
            if type(month) is dt.date and month >= FIRST_ANNOUNCED_MONTH:
                problems.append(
                    f"{where}: a stated turn predates the committee's first announced "
                    f"turn ({FIRST_ANNOUNCED_MONTH:%Y-%m}); a turn from then on has an "
                    "announcement and is basis announced"
                )
                bad = True
            if isinstance(source, str) and source != CHRONOLOGY_PAGE:
                problems.append(
                    f"{where}: a stated turn cites NBER's chronology page, "
                    f"{CHRONOLOGY_PAGE}"
                )
                bad = True
        if evidence not in EVIDENCE:
            problems.append(
                f"{where}: evidence must be one of {', '.join(EVIDENCE)}, not "
                f"{evidence!r}"
            )
            bad = True
        if note is not None and not isinstance(note, str):
            problems.append(f"{where}: note must be text")
            bad = True
        if bad:
            continue
        turn = Turn(month, kind, announced, source, basis, evidence, note)
        if turn.key in seen:
            problems.append(f"{where}: listed twice")
            continue
        seen.add(turn.key)
        turns.append(turn)
    turns.sort(key=lambda t: (t.turn_month, t.turn_type))
    for before, after in zip(turns, turns[1:]):
        if before.turn_type == after.turn_type:
            problems.append(
                f"{before.label()} is followed by {after.label()}: peaks and troughs "
                "alternate"
            )
        if after.announced_on < before.announced_on:
            problems.append(
                f"{after.label()} is announced on {after.announced_on}, before the "
                f"earlier {before.label()} ({before.announced_on})"
            )
    if problems:
        raise TurnsRefused(problems)
    return turns


@dataclass
class Plan:
    """What a sync would do: the turns to add, those refused, those unchanged, and
    loaded turns missing from the file."""

    add: list[Turn] = field(default_factory=list)
    refused: list[tuple[Turn, str]] = field(default_factory=list)
    unchanged: list[Turn] = field(default_factory=list)
    not_in_file: list[Turn] = field(default_factory=list)

    @property
    def drift(self) -> bool:
        return bool(self.refused or self.not_in_file)

    def summary(self) -> dict:
        return {
            "counts": {
                "add": len(self.add),
                "refused": len(self.refused),
                "unchanged": len(self.unchanged),
                "not_in_file": len(self.not_in_file),
            },
            "add_by_basis": {
                basis: sum(t.basis == basis for t in self.add) for basis in BASES
            },
            "add": [t.row() for t in self.add],
            "refused": [{**t.row(), "reason": why} for t, why in self.refused],
            "not_in_file": [t.row() for t in self.not_in_file],
        }


def plan(file_turns: Iterable[Turn], stored: Iterable[Turn]) -> Plan:
    """Compare the file with the table. A loaded turn is never changed."""
    have = {t.key: t for t in stored}
    out = Plan()
    wanted = sorted(file_turns, key=lambda t: (t.turn_month, t.turn_type))
    for turn in wanted:
        old = have.get(turn.key)
        if old is None:
            out.add.append(turn)
        elif (old.announced_on, old.source_ref, old.basis) == (
            turn.announced_on,
            turn.source_ref,
            turn.basis,
        ):
            out.unchanged.append(turn)
        else:
            out.refused.append(
                (
                    turn,
                    f"loaded as known from {old.announced_on} (basis {old.basis}, "
                    f"{old.source_ref}); a loaded turn is never edited. Restore the "
                    "loaded entry, and raise the correction with the owner",
                )
            )
    keys = {t.key for t in wanted}
    out.not_in_file = sorted(
        (t for k, t in have.items() if k not in keys),
        key=lambda t: (t.turn_month, t.turn_type),
    )
    return out
