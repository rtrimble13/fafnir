"""
Versioned SQL migration runner.

Migrations live in ``sql/migrations`` as ``NNNN_name.up.sql`` / ``.down.sql``
pairs. Each up-migration is applied in version order and recorded in
``meta.schema_migration`` with a checksum. Re-running is safe: applied versions
are skipped, and a checksum mismatch (someone edited an applied migration) is
reported as drift rather than silently re-applied. The one exception is an
intentional, schema-neutral revision of an applied migration, whose previous
checksum is listed in :data:`SUPERSEDED_CHECKSUMS` and re-stamped in place.

Migration files manage their own ``BEGIN/COMMIT`` so they can also be run
directly with ``psql``. The runner therefore executes them on an autocommit
connection and records bookkeeping immediately afterwards. All DDL uses
``IF NOT EXISTS`` so an interrupted run is recoverable on retry.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from fafnir.db.connection import Database
from fafnir.logging_config import get_logger

logger = get_logger("migrate")

_VERSION_RE = re.compile(r"^(\d{4})_(.+)\.up\.sql$")

# Checksum states for an already-applied migration.
CURRENT = "current"  # file matches what was applied
SUPERSEDED = "superseded"  # applied from a known earlier revision of the same file
DRIFT = "drift"  # applied from something else -- someone edited it

# Checksums of migration revisions that a later, deliberately behaviour-preserving
# edit has superseded. A database still recorded with one of these is treated as up
# to date and quietly re-stamped with the current checksum, so operators who
# migrated before the edit are not blocked. This is the only escape hatch from the
# drift guard: an edit that is *not* listed here still raises, so accidental edits
# to applied migrations are caught as before.
#
# Why this exists rather than a one-off "UPDATE meta.schema_migration SET checksum"
# in the release notes: drift is reported by `fafnir db status` and raised by
# `fafnir db migrate`, so an operator who upgrades without reading the notes hits a
# hard error telling them to add a new migration -- advice they cannot act on,
# because the two revisions are equivalent. Encoding the supersession in the runner
# makes the upgrade self-healing and keeps the guard strict for every other case.
#
# Only add an entry when the new revision leaves an already-migrated database
# byte-for-byte equivalent to the old one. Anything that changes the schema needs a
# new migration instead.
SUPERSEDED_CHECKSUMS: dict[str, frozenset[str]] = {
    # 0001: the three COMMENT ON ROLE statements became best-effort (wrapped in a DO
    # block that tolerates insufficient_privilege) so a least-privilege database
    # owner can migrate without being granted superuser -- PostgreSQL requires
    # superuser for COMMENT ON ROLE. Databases migrated before this already have the
    # comments; no schema difference either way.
    "0001": frozenset(
        {
            # Original revision, as released.
            "2d0c8a20afe1c6b3deae69dcec310f1266dd1ba94c7ff96ed2fa2cfeb7139d4e",
            # First pass at the fix; reported the skip with RAISE NOTICE, which
            # psycopg discards. Short-lived (unmerged branch), but listed so anyone
            # who applied it from the branch upgrades cleanly.
            "e5317d068b7c4b3decdb2e47f8fd10650bb997720cbeb8efe2fe2ef522945a91",
        }
    ),
}


def checksum_state(version: str, applied_checksum: str, file_checksum: str) -> str:
    """Classify an applied migration's checksum as CURRENT, SUPERSEDED or DRIFT."""
    if applied_checksum == file_checksum:
        return CURRENT
    if applied_checksum in SUPERSEDED_CHECKSUMS.get(version, frozenset()):
        return SUPERSEDED
    return DRIFT


@dataclass(frozen=True)
class Migration:
    version: str
    name: str
    up_path: Path
    down_path: Optional[Path]

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.up_path.read_bytes()).hexdigest()


def find_sql_dir() -> Path:
    """
    Locate the ``sql`` directory.

    Order: ``FAFNIR_SQL_DIR`` env var, then a walk upward from this file and the
    current working directory looking for a ``sql/migrations`` folder.
    """
    env = os.environ.get("FAFNIR_SQL_DIR")
    if env:
        p = Path(env)
        if (p / "migrations").is_dir():
            return p
        if p.name == "migrations":
            return p.parent
        raise FileNotFoundError(f"FAFNIR_SQL_DIR set but no migrations found at {env}")

    candidates = []
    here = Path(__file__).resolve()
    candidates.extend(here.parents)
    candidates.append(Path.cwd())
    for base in candidates:
        cand = base / "sql"
        if (cand / "migrations").is_dir():
            return cand
    raise FileNotFoundError(
        "Could not locate sql/migrations. Set FAFNIR_SQL_DIR or run from the repo root."
    )


def discover_migrations(sql_dir: Optional[Path] = None) -> list[Migration]:
    sql_dir = sql_dir or find_sql_dir()
    mig_dir = sql_dir / "migrations"
    migrations: list[Migration] = []
    seen: dict[str, str] = {}
    for path in sorted(mig_dir.glob("*.up.sql")):
        m = _VERSION_RE.match(path.name)
        if not m:
            continue
        version, name = m.group(1), m.group(2)
        if version in seen:
            # Two files of one number: the runner would apply both and record one,
            # and the other would read as drift ever after. Claim the number at
            # merge (doc/releasing.md); a merged duplicate is renumbered (RENUMBERED).
            raise RuntimeError(
                f"Two migrations are numbered {version}: {seen[version]} and "
                f"{path.name}. Renumber the one no release carries."
            )
        seen[version] = path.name
        down = mig_dir / f"{version}_{name}.down.sql"
        migrations.append(
            Migration(version, name, path, down if down.exists() else None)
        )
    return migrations


@dataclass(frozen=True)
class Renumbering:
    """A migration that was recorded under one number and now lives under another.

    ``old_checksums`` are the revisions of the file as it was recorded under
    ``old_version``; only a row with one of those checksums is moved, so a database
    that recorded the *other* migration of that number is never touched.
    ``displaced`` names the migration that keeps ``old_version``, and
    ``displaced_probe`` is a query answering whether its objects already exist: the
    runner applied both files of a duplicated number in one run, recording only the
    first, so the one that keeps the number may be present but unrecorded.
    """

    old_version: str
    old_checksums: frozenset[str]
    new_version: str
    name: str
    displaced: str
    displaced_probe: str


# Migrations renumbered after they merged. The only entry: 0056_indicators (EI-2,
# #379) merged as a second 0056 beside 0056_panel_bars (#382), which fafnir 3.23.0
# had already released. It became 0057 in 3.24.0, before any release carried it. A
# database migrated from main between the two recorded indicators as 0056 (and,
# in the same run, applied panel_bars without recording it); one migrated from the
# 3.23.0 release recorded panel_bars as 0056 and needs nothing.
RENUMBERED: tuple[Renumbering, ...] = (
    Renumbering(
        old_version="0056",
        old_checksums=frozenset(
            {"8c7562f78f8e5e684542624abbfb5c56b9e1486d2a72b454e17468b2ebec9b85"}
        ),
        new_version="0057",
        name="indicators",
        displaced="panel_bars",
        displaced_probe=(
            "SELECT to_regprocedure('mart.fn_bars_panel(date, date, bigint[])')"
            " IS NOT NULL AS present"
        ),
    ),
)


def _reconcile_renumbered(
    db: Database, migrations: list[Migration], applied: dict[str, dict], write: bool
) -> dict[str, dict]:
    """Return ``applied`` as it reads once every renumbered row is moved.

    With ``write`` the bookkeeping rows are moved too (``migrate``); without it the
    answer is only computed (``status``, which changes nothing). No schema changes
    either way: the objects were created when the file was applied.
    """
    by_version_name = {(m.version, m.name): m for m in migrations}
    out = dict(applied)
    for r in RENUMBERED:
        row = out.get(r.old_version)
        if row is None or row["checksum"] not in r.old_checksums:
            continue
        new_mig = by_version_name.get((r.new_version, r.name))
        if new_mig is None:
            raise RuntimeError(
                f"Migration {r.old_version} was recorded as {row['name']}, which is "
                f"now {r.new_version}_{r.name}, but that file is missing."
            )
        if r.new_version in out:
            raise RuntimeError(
                f"Migration {r.old_version} is recorded as {row['name']} and "
                f"{r.new_version} is recorded too: the bookkeeping cannot be moved. "
                f"Compare meta.schema_migration with sql/migrations by hand."
            )
        displaced = by_version_name.get((r.old_version, r.displaced))
        present = bool(db.fetchone(r.displaced_probe)["present"])
        logger.info(
            "Migration %s_%s was recorded as %s; it is now %s_%s.%s",
            r.old_version,
            row["name"],
            r.old_version,
            r.new_version,
            r.name,
            (
                f" {r.old_version}_{r.displaced} is already in place; recording it."
                if present
                else ""
            ),
        )
        del out[r.old_version]
        out[r.new_version] = {
            "version": r.new_version,
            "name": r.name,
            "checksum": new_mig.checksum,
        }
        if present and displaced is not None:
            out[r.old_version] = {
                "version": r.old_version,
                "name": r.displaced,
                "checksum": displaced.checksum,
            }
        if write and present and displaced is not None:
            # One statement, so a stop between the move and the insert cannot leave
            # the displaced migration unrecorded and re-applied over its own objects.
            db.execute(
                "WITH moved AS (UPDATE meta.schema_migration SET version = %s, "
                "name = %s, checksum = %s WHERE version = %s RETURNING 1) "
                "INSERT INTO meta.schema_migration (version, name, checksum) "
                "SELECT %s, %s, %s FROM moved",
                (
                    r.new_version,
                    r.name,
                    new_mig.checksum,
                    r.old_version,
                    r.old_version,
                    r.displaced,
                    displaced.checksum,
                ),
            )
        elif write:
            db.execute(
                "UPDATE meta.schema_migration SET version = %s, name = %s, "
                "checksum = %s WHERE version = %s",
                (r.new_version, r.name, new_mig.checksum, r.old_version),
            )
    return out


def _ensure_bookkeeping(db: Database) -> None:
    db.execute("CREATE SCHEMA IF NOT EXISTS meta")
    db.execute("""
        CREATE TABLE IF NOT EXISTS meta.schema_migration (
            version    TEXT PRIMARY KEY,
            name       TEXT NOT NULL,
            checksum   TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """)


def applied_versions(db: Database) -> dict[str, dict]:
    rows = db.fetchall("SELECT version, name, checksum FROM meta.schema_migration")
    return {r["version"]: r for r in rows}


def status(dsn: str, sql_dir: Optional[Path] = None) -> list[tuple[str, str, str]]:
    """Return (version, name, state) for every migration. state in applied/pending/DRIFT."""
    migrations = discover_migrations(sql_dir)
    out: list[tuple[str, str, str]] = []
    with Database(dsn, autocommit=True) as db:
        _ensure_bookkeeping(db)
        applied = _reconcile_renumbered(
            db, migrations, applied_versions(db), write=False
        )
        for mig in migrations:
            if mig.version in applied:
                cs = checksum_state(
                    mig.version, applied[mig.version]["checksum"], mig.checksum
                )
                state = "DRIFT" if cs == DRIFT else "applied"
            else:
                state = "pending"
            out.append((mig.version, mig.name, state))
    return out


def migrate(
    dsn: str, sql_dir: Optional[Path] = None, target: Optional[str] = None
) -> list[str]:
    """
    Apply all pending up-migrations (optionally up to ``target`` version).
    Returns the list of versions applied. Raises on checksum drift.
    """
    migrations = discover_migrations(sql_dir)
    applied_now: list[str] = []
    with Database(dsn, autocommit=True) as db:
        _ensure_bookkeeping(db)
        applied = _reconcile_renumbered(
            db, migrations, applied_versions(db), write=True
        )
        for mig in migrations:
            if mig.version in applied:
                cs = checksum_state(
                    mig.version, applied[mig.version]["checksum"], mig.checksum
                )
                if cs == DRIFT:
                    raise RuntimeError(
                        f"Migration {mig.version} ({mig.name}) has drifted: the file "
                        f"differs from the applied checksum. Add a new migration instead "
                        f"of editing an applied one."
                    )
                if cs == SUPERSEDED:
                    # Same schema, newer file. Re-stamp so this converges after one
                    # run instead of warning forever.
                    logger.info(
                        "Migration %s_%s was applied from a superseded revision; "
                        "re-stamping checksum (no schema change).",
                        mig.version,
                        mig.name,
                    )
                    db.execute(
                        "UPDATE meta.schema_migration SET checksum = %s WHERE version = %s",
                        (mig.checksum, mig.version),
                    )
                # Stop at the target even when it needed no work, otherwise a
                # re-run of `migrate --target 0003` would sail past it and apply
                # everything after it.
                if target is not None and mig.version == target:
                    break
                continue
            logger.info("Applying migration %s_%s", mig.version, mig.name)
            db.execute_script(mig.up_path.read_text())
            db.execute(
                "INSERT INTO meta.schema_migration (version, name, checksum) "
                "VALUES (%s, %s, %s) ON CONFLICT (version) DO NOTHING",
                (mig.version, mig.name, mig.checksum),
            )
            applied_now.append(mig.version)
            if target is not None and mig.version == target:
                break
    if not applied_now:
        logger.info("No pending migrations; database is up to date.")
    return applied_now


def rollback(dsn: str, sql_dir: Optional[Path] = None, steps: int = 1) -> list[str]:
    """Roll back the most recently applied ``steps`` migrations using their .down.sql."""
    migrations = {m.version: m for m in discover_migrations(sql_dir)}
    rolled: list[str] = []
    with Database(dsn, autocommit=True) as db:
        _ensure_bookkeeping(db)
        rows = db.fetchall(
            "SELECT version FROM meta.schema_migration ORDER BY version DESC LIMIT %s",
            (steps,),
        )
        for row in rows:
            version = row["version"]
            mig = migrations.get(version)
            if mig is None or mig.down_path is None:
                raise RuntimeError(f"No down migration available for {version}")
            logger.info("Rolling back migration %s_%s", mig.version, mig.name)
            db.execute_script(mig.down_path.read_text())
            db.execute(
                "DELETE FROM meta.schema_migration WHERE version = %s", (version,)
            )
            rolled.append(version)
    return rolled
