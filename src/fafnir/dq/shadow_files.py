"""Prune dorq's shadow nights: keep the ones the audit needs, delete the rest (#331).

dorq's shadow mode writes one file a night to ``[dq] dorq_shadow_dir`` (bars) and one
to ``<dorq_shadow_dir>/statements/``, and nothing removes them. They are the
evidence for the cutover audit (doc/plans/dorq-efficacy.md), so a night is deleted
only when nothing needs it:

* **a cycle's night**: every ``ops.dq_audit_cycle`` row of the domain, withdrawn or
  not, keeps its night (by date) and the file it names, so the cycle can be drawn,
  verified and compared again;
* **the night before it**: ``dq compare`` counts a night's new flags against the
  newest file dated before it (:func:`fafnir.dq.compare.previous_shadow_file`), so
  that file is kept too, or the comparison would change;
* **the newest nights** (``keep_recent``): the morning report and ``dq compare``
  read the newest, and a cycle not yet drawn will want a recent one;
* **nights the operator names** (``keep``), such as one compared by hand;
* **nights on or after** ``before``, when given.

Only files named ``<YYYY-MM-DD>.jsonl`` are nights. Anything else in the directory
(``labels.jsonl``, a ``.tmp`` a run left, a ``.gz``) is listed and never deleted.
The indicators' shadow directory is not covered: it has its own sidecar files.

:func:`plan` reads only. :func:`delete` removes the files the plan marks.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Sequence

from fafnir.db.connection import Database
from fafnir.dq.compare import previous_shadow_file

DOMAINS = ("bars", "statements")

#: The newest nights kept whatever else holds.
DEFAULT_KEEP_RECENT = 14


def domain_dir(shadow_dir: str | Path, domain: str) -> Path:
    """The directory a domain's nights are written to."""
    if domain not in DOMAINS:
        raise ValueError(f"unknown domain {domain!r}; one of {', '.join(DOMAINS)}")
    root = Path(shadow_dir)
    return root if domain == "bars" else root / "statements"


def night_of(path: Path) -> Optional[dt.date]:
    """The night a file holds, or None when its name is not exactly a date."""
    if path.suffix != ".jsonl":
        return None
    try:
        day = dt.date.fromisoformat(path.stem)
    except ValueError:
        return None
    return day if day.isoformat() == path.stem else None


@dataclass
class Night:
    path: Path
    night: Optional[dt.date]
    bytes: int
    #: Why the file stays; empty for a file the plan deletes.
    keep: list[str] = field(default_factory=list)

    @property
    def deleted(self) -> bool:
        return self.night is not None and not self.keep

    def as_dict(self) -> dict:
        return {
            "file": str(self.path),
            "night": self.night.isoformat() if self.night else None,
            "bytes": self.bytes,
            "keep": list(self.keep),
            "delete": self.deleted,
        }


@dataclass
class Plan:
    domain: str
    directory: Path
    nights: list[Night]
    #: Cycles whose night is not on disk: nothing to keep, but worth knowing.
    missing: list[dict] = field(default_factory=list)

    @property
    def to_delete(self) -> list[Night]:
        return [n for n in self.nights if n.deleted]

    @property
    def kept(self) -> list[Night]:
        return [n for n in self.nights if not n.deleted]

    @property
    def freed_bytes(self) -> int:
        return sum(n.bytes for n in self.to_delete)

    @property
    def total_bytes(self) -> int:
        return sum(n.bytes for n in self.nights)

    def as_dict(self) -> dict:
        return {
            "domain": self.domain,
            "directory": str(self.directory),
            "files": len(self.nights),
            "total_bytes": self.total_bytes,
            "delete": len(self.to_delete),
            "freed_bytes": self.freed_bytes,
            "missing_cycle_nights": self.missing,
            "nights": [n.as_dict() for n in self.nights],
        }


def cycles(db: Database, domain: str) -> list[dict]:
    """The domain's audit cycles, withdrawn ones included."""
    return db.fetchall(
        "SELECT cycle_id, night, shadow_file, withdrawn_at IS NOT NULL AS withdrawn "
        "FROM ops.dq_audit_cycle WHERE domain = %s ORDER BY night, cycle_id",
        (domain,),
    )


def plan(
    db: Database,
    shadow_dir: str | Path,
    domain: str,
    *,
    keep_recent: int = DEFAULT_KEEP_RECENT,
    keep: Iterable[dt.date] = (),
    before: Optional[dt.date] = None,
) -> Plan:
    """Which of a domain's shadow files to keep, and why. Reads only."""
    if keep_recent < 0:
        raise ValueError("keep_recent cannot be negative")
    directory = domain_dir(shadow_dir, domain)
    files = (
        sorted(p for p in directory.glob("*") if p.is_file())
        if directory.is_dir()
        else []
    )
    nights = [Night(p, night_of(p), p.stat().st_size) for p in files]
    by_path = {n.path.resolve(): n for n in nights}
    by_night = {n.night: n for n in nights if n.night is not None}

    def mark(night: Optional[Night], reason: str) -> None:
        if night is not None and reason not in night.keep:
            night.keep.append(reason)

    missing: list[dict] = []
    for c in cycles(db, domain):
        label = f"cycle {c['cycle_id']}" + (" (withdrawn)" if c["withdrawn"] else "")
        named = by_path.get(Path(str(c["shadow_file"])).resolve())
        own = named or by_night.get(c["night"])
        if own is None:
            missing.append(
                {
                    "cycle_id": c["cycle_id"],
                    "night": c["night"].isoformat(),
                    "shadow_file": c["shadow_file"],
                }
            )
            continue
        mark(own, label)
        previous = previous_shadow_file(own.path)
        if previous is not None:
            mark(by_path.get(previous.resolve()), f"night before {label}")

    dated = [n for n in nights if n.night is not None]
    for n in sorted(dated, key=lambda n: n.night, reverse=True)[:keep_recent]:
        mark(n, "recent")
    for day in keep:
        mark(by_night.get(day), "named")
    if before is not None:
        for n in dated:
            if n.night >= before:
                mark(n, "on or after --before")
    for n in nights:
        if n.night is None:
            n.keep.append("not a night")
    return Plan(domain, directory, nights, missing)


def delete(plans: Sequence[Plan]) -> int:
    """Remove the files the plans mark; the bytes freed."""
    freed = 0
    for p in plans:
        for n in p.to_delete:
            n.path.unlink(missing_ok=True)
            freed += n.bytes
    return freed


def human_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"  # pragma: no cover
