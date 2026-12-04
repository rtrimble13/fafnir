"""The factor store: the Parquet files fafnir owns (ADR 0024 §2, §3).

Layout under ``[factor] store_dir``::

    descriptor/year=YYYY/<run_id>.parquet
    exposure/model=<model_id>/year=YYYY/<run_id>.parquet
    .staging/<run_id>/<the same relative paths>

Every published file is registered in ``factor.partition`` by its path relative to
the store, and a reader resolves files only through that register, so the
directory may hold a file the register does not yet (or no longer) name without a
reader ever seeing it.

A run's files are copied into ``.staging/<run_id>/`` first and verified there. The
database transaction that registers them commits next, and only then are they
renamed into place: a rename within one filesystem is atomic, so a published path
holds either nothing or the whole, verified file. A crash between the commit and
the renames leaves registered paths whose files are still in staging;
``fafnir factor verify --repair`` finishes the renames. A crash before the commit
leaves only a staging directory for a run the database does not know, which the
next load of that run, or ``verify --repair``, removes.

A published file is never rewritten. This module does not touch the database.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from fafnir.factor.artifact import sha256_file

#: The staging area's directory name, inside the store so a rename stays on one
#: filesystem (ADR 0024 §3).
STAGING = ".staging"


class StoreError(OSError):
    """The store cannot do what was asked: a path it would overwrite, a copy that
    does not match its checksum, a file missing from staging. The loader exits 1."""


def exposure_path(model_id: int, year: int, basename: str) -> str:
    """A published exposure file's path relative to the store."""
    return f"exposure/model={int(model_id)}/year={int(year)}/{basename}"


def descriptor_path(year: int, basename: str) -> str:
    """A published descriptor file's path relative to the store."""
    return f"descriptor/year={int(year)}/{basename}"


@dataclass(frozen=True)
class StagedFile:
    """A file to stage: its source, where it is published, and its checksum."""

    source: Path
    path: str
    sha256: str


class Store:
    """The store at ``root``. Creating it creates nothing on disk."""

    def __init__(self, root: Path | str):
        self.root = Path(root)

    # -- paths ----------------------------------------------------------------
    def _inside(self, rel: str) -> Path:
        target = (self.root / rel).resolve()
        root = self.root.resolve()
        if root not in target.parents:
            raise StoreError(f"{rel}: outside the store")
        return target

    def published(self, rel: str) -> Path:
        """Where a registered path lives once published."""
        return self._inside(rel)

    def staging_dir(self, run_id: str) -> Path:
        return self.root / STAGING / str(run_id)

    def staged(self, run_id: str, rel: str) -> Path:
        return self.staging_dir(run_id) / rel

    # -- staging ----------------------------------------------------------------
    def stage(self, run_id: str, files: Iterable[StagedFile]) -> list[str]:
        """Copy each file into the run's staging directory and verify the copy.

        A staging directory left by an earlier attempt at the same run is removed
        first: nothing in it was ever registered. Returns the staged paths.
        """
        self.discard_staging(run_id)
        staged = []
        for item in files:
            target = self.staged(run_id, item.path)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item.source, target)
            with open(target, "rb") as handle:
                os.fsync(handle.fileno())
            digest = sha256_file(target)
            if digest != item.sha256:
                raise StoreError(
                    f"{item.path}: the staged copy's sha256 {digest} is not "
                    f"{item.sha256}"
                )
            staged.append(item.path)
        return staged

    def discard_staging(self, run_id: str) -> bool:
        """Remove the run's staging directory; True when there was one."""
        target = self.staging_dir(run_id)
        if not target.exists():
            return False
        shutil.rmtree(target)
        return True

    def staging_runs(self) -> list[str]:
        """The run ids with a staging directory, sorted."""
        base = self.root / STAGING
        if not base.is_dir():
            return []
        return sorted(p.name for p in base.iterdir() if p.is_dir())

    # -- publishing -------------------------------------------------------------
    def publish(self, run_id: str, rel: str, sha256: str) -> str:
        """Rename one staged file into place. Returns what happened.

        ``published``: renamed. ``present``: the published file is already there
        with this checksum (a repeated publish after a crash), and any staged copy
        is dropped. A published path holding other bytes is never overwritten: that
        is a :class:`StoreError`, because a published file is immutable.
        """
        target = self.published(rel)
        source = self.staged(run_id, rel)
        if target.exists():
            digest = sha256_file(target)
            if digest != sha256:
                raise StoreError(
                    f"{rel}: already published with sha256 {digest}, not {sha256}; "
                    "a published file is never overwritten"
                )
            if source.exists():
                source.unlink()
            return "present"
        if not source.exists():
            raise StoreError(f"{rel}: neither published nor staged for run {run_id}")
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(source, target)
        self._fsync_dir(target.parent)
        return "published"

    def finish(self, run_id: str) -> None:
        """Drop the run's staging directory once every file is published."""
        self.discard_staging(run_id)

    @staticmethod
    def _fsync_dir(directory: Path) -> None:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    # -- what is on disk ----------------------------------------------------------
    def published_files(self) -> set[str]:
        """Every file under the store outside staging, as a path relative to it."""
        if not self.root.is_dir():
            return set()
        out = set()
        for dataset in ("descriptor", "exposure"):
            base = self.root / dataset
            if base.is_dir():
                out.update(
                    p.relative_to(self.root).as_posix()
                    for p in base.rglob("*")
                    if p.is_file()
                )
        return out

    def remove(self, rel: str) -> bool:
        """Delete a published file and any directories it leaves empty."""
        target = self.published(rel)
        if not target.exists():
            return False
        target.unlink()
        parent: Optional[Path] = target.parent
        root = self.root.resolve()
        while parent is not None and parent.resolve() != root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        return True
