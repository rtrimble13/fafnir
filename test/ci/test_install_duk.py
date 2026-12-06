"""`scripts/install_duk.py`: duk alone, for a machine that only reads the warehouse.

Linux only. What could leave a workstation silently wrong: a launcher that overwrites someone else's
`duk`, an install that reports a version other than the one asked for, a tag that
is not a release. The end-to-end test installs this checkout into a scratch prefix
and runs the launcher.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import venv
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _args(**kw) -> argparse.Namespace:
    base = dict(
        ref=None, source=None, prefix=None, bin_dir=None, extras=None, fresh=False
    )
    base.update(kw)
    return argparse.Namespace(**base)


def test_the_defaults_are_per_user(install_duk, tmp_path):
    prefix, bin_dir = install_duk.default_dirs({}, tmp_path)
    assert prefix == tmp_path / ".local" / "share" / "duk"
    assert bin_dir == tmp_path / ".local" / "bin"
    assert install_duk.default_dirs({"XDG_DATA_HOME": "/x"}, tmp_path)[0] == Path(
        "/x/duk"
    )


def test_a_release_is_named_by_its_tag_and_fetched_without_git(install_duk, tmp_path):
    plan = install_duk.make_plan(
        _args(ref="v3.22.4", extras=["mcp"]), env={}, home=tmp_path
    )
    assert plan.source == (
        "https://github.com/rtrimble13/fafnir/archive/refs/tags/v3.22.4.zip"
    )
    assert plan.expected_version == "3.22.4"
    assert plan.requirement == f"fafnir[mcp] @ {plan.source}"
    for bad in ("main", "3.22.4", "v3.22", "v3.22.4; rm -rf /"):
        with pytest.raises(install_duk.InstallError, match="not a release tag"):
            install_duk.make_plan(_args(ref=bad), env={}, home=tmp_path)


def test_a_checkout_installs_its_own_version(install_duk, tmp_path):
    from fafnir import __version__

    plan = install_duk.make_plan(_args(source=str(REPO_ROOT)), env={}, home=tmp_path)
    assert plan.source == str(REPO_ROOT) and plan.expected_version == __version__
    with pytest.raises(install_duk.InstallError, match="not a fafnir checkout"):
        install_duk.make_plan(_args(source=str(tmp_path)), env={}, home=tmp_path)


def _plan(install_duk, tmp_path):
    return install_duk.Plan(
        source=str(REPO_ROOT),
        expected_version="0",
        prefix=tmp_path / "duk",
        bin_dir=tmp_path / "bin",
    )


def test_the_launcher_never_replaces_another_duk(install_duk, tmp_path):
    plan = _plan(install_duk, tmp_path)
    assert "linked" in install_duk.write_launcher(plan)
    assert os.readlink(plan.launcher) == str(plan.venv_duk)
    assert "already points" in install_duk.write_launcher(plan)

    plan.launcher.unlink()
    plan.launcher.write_text("#!/bin/sh\necho someone else's duk\n")
    with pytest.raises(install_duk.InstallError, match="not this installer's"):
        install_duk.write_launcher(plan)

    plan.launcher.unlink()
    other = tmp_path / "elsewhere" / "duk"
    other.parent.mkdir()
    other.write_text("")
    plan.launcher.symlink_to(other)
    with pytest.raises(install_duk.InstallError, match="not this installer's"):
        install_duk.write_launcher(plan)

    plan.launcher.unlink()
    plan.launcher.symlink_to(tmp_path / "gone" / "duk")  # dangling: replaced
    assert "linked" in install_duk.write_launcher(plan)


def test_a_dry_run_creates_nothing(install_duk, tmp_path, capsys):
    rc = install_duk.main(
        [
            "--source",
            str(REPO_ROOT),
            "--prefix",
            str(tmp_path / "p"),
            "--bin-dir",
            str(tmp_path / "b"),
            "--dry-run",
        ]
    )
    assert rc == 0 and not (tmp_path / "p").exists() and not (tmp_path / "b").exists()
    assert "dry run" in capsys.readouterr().out


def test_this_checkout_installs_and_its_launcher_runs(install_duk, tmp_path):
    """End to end, with the dependencies this test's interpreter already has (the
    environment sees them), so only fafnir itself is built and installed."""
    from fafnir import __version__

    prefix, bin_dir = tmp_path / "duk", tmp_path / "bin"
    venv.EnvBuilder(with_pip=True, system_site_packages=True).create(prefix / "venv")
    plan = install_duk.Plan(
        source=str(REPO_ROOT),
        expected_version=__version__,
        prefix=prefix,
        bin_dir=bin_dir,
    )
    install_duk.install(plan, dry_run=False)
    done = subprocess.run(
        [str(bin_dir / "duk"), "--version"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert done.returncode == 0, done.stderr
    assert __version__ in done.stdout.split()
    # Installed, not linked to the checkout: the code runs from the environment.
    where = subprocess.run(
        [str(plan.venv_python), "-c", "import duk; print(duk.__file__)"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    ).stdout
    assert str(prefix) in where
