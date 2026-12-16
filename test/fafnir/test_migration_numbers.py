"""Every migration has its own number (no database needed).

0056 was taken twice on main: 0056_panel_bars (#382, released in 3.23.0) and
0056_indicators (#379, merged after it). The runner applied both and recorded one,
so the other read as drift on every later run. Discovery now refuses a duplicated
number, and 0056_indicators became 0057.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fafnir.db import migrate as m


def _write(mig_dir: Path, *names: str) -> None:
    for name in names:
        (mig_dir / f"{name}.up.sql").write_text("SELECT 1;\n")
        (mig_dir / f"{name}.down.sql").write_text("SELECT 1;\n")


def test_the_repository_numbers_each_migration_once():
    versions = [mig.version for mig in m.discover_migrations()]
    assert len(versions) == len(set(versions)), versions


def test_a_duplicated_number_is_refused_and_both_files_named(tmp_path):
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    _write(mig_dir, "0001_first", "0002_alpha", "0002_beta")
    with pytest.raises(RuntimeError, match="numbered 0002") as err:
        m.discover_migrations(tmp_path)
    assert "0002_alpha.up.sql" in str(err.value)
    assert "0002_beta.up.sql" in str(err.value)


def test_the_indicator_registry_is_0057_and_panel_bars_keeps_0056():
    names = {mig.version: mig.name for mig in m.discover_migrations()}
    assert names["0056"] == "panel_bars"
    assert names["0057"] == "indicators"


def test_the_renumbering_names_the_file_as_it_was_merged():
    # The checksum 0056_indicators.up.sql had at 5dc6608 (fafnir#379), the only
    # revision a database can have recorded as 0056: the file is now 0057 and its
    # header says so, so its checksum differs.
    (r,) = m.RENUMBERED
    assert (r.old_version, r.new_version, r.name, r.displaced) == (
        "0056",
        "0057",
        "indicators",
        "panel_bars",
    )
    current = {mig.version: mig for mig in m.discover_migrations()}["0057"].checksum
    assert current not in r.old_checksums
