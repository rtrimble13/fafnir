#!/usr/bin/env python3
"""Install ``duk`` alone on a Linux machine that only reads the warehouse.

A workstation that reads through the host's HTTP API (or an SSH tunnel) needs
neither PostgreSQL, nor the ``fafnir`` service user, nor the nightly units: only
the ``duk`` command. This puts fafnir's distribution in a private virtual
environment and links ``duk`` alone onto PATH; ``fafnir``, ``fafnir-api`` and
``fafnir-mcp`` stay inside it, unused. duk and the warehouse are one distribution
and one version (ADR 0011), so the ``duk --version`` it checks is the release it
was installed from.

Standard library only; Python 3.11 or later. Run it again to upgrade (the
environment is reused; ``--fresh`` rebuilds it).

    # from a checkout (installs that checkout's code; not an editable link)
    python3 scripts/install_duk.py

    # without a checkout: a released version, fetched from GitHub (no git needed)
    python3 install_duk.py --ref v3.22.4

The environment goes in ``~/.local/share/duk`` (``$XDG_DATA_HOME/duk``) and the
command in ``~/.local/bin``. It writes no configuration: the API's address and key
go in ``~/.dukrc`` or the environment (doc/duk.md, "Installing duk alone").
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import venv
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

REPO_URL = "https://github.com/rtrimble13/fafnir"
#: A release tag, as scripts/release.sh writes them.
TAG = re.compile(r"^v\d+\.\d+\.\d+$")
EXTRAS = ("mcp",)
_VERSION = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.MULTILINE)


class InstallError(RuntimeError):
    """A step that cannot be done as asked; nothing after it is attempted."""


@dataclass(frozen=True)
class Plan:
    source: str  # a checkout directory, or the tag archive's URL
    expected_version: str
    prefix: Path
    bin_dir: Path
    extras: tuple[str, ...] = ()
    fresh: bool = False

    @property
    def venv_dir(self) -> Path:
        return self.prefix / "venv"

    @property
    def venv_python(self) -> Path:
        return self.venv_dir / "bin" / "python"

    @property
    def venv_duk(self) -> Path:
        return self.venv_dir / "bin" / "duk"

    @property
    def launcher(self) -> Path:
        return self.bin_dir / "duk"

    @property
    def requirement(self) -> str:
        extras = f"[{','.join(self.extras)}]" if self.extras else ""
        if self.source.startswith("https://"):
            return f"fafnir{extras} @ {self.source}"
        return f"{self.source}{extras}"


def default_dirs(env: dict, home: Path) -> tuple[Path, Path]:
    """Where the environment and the command go when not named."""
    data = Path(env.get("XDG_DATA_HOME") or home / ".local" / "share")
    return data / "duk", home / ".local" / "bin"


def checkout_of(script: Path) -> Optional[Path]:
    """The fafnir checkout this script sits in, if it sits in one."""
    root = script.resolve().parent.parent
    if (root / "pyproject.toml").is_file() and (root / "src" / "duk").is_dir():
        return root
    return None


def checkout_version(root: Path) -> str:
    text = (root / "src" / "fafnir" / "__init__.py").read_text(encoding="utf-8")
    m = _VERSION.search(text)
    if m is None:
        raise InstallError(f"{root}: no __version__ in src/fafnir/__init__.py")
    return m.group(1)


def make_plan(args: argparse.Namespace, *, env: dict, home: Path) -> Plan:
    prefix_default, bin_default = default_dirs(env, home)
    if args.ref is not None:
        if not TAG.match(args.ref):
            raise InstallError(
                f"--ref {args.ref!r} is not a release tag (vX.Y.Z); every release is "
                f"listed at {REPO_URL}/releases"
            )
        source = f"{REPO_URL}/archive/refs/tags/{args.ref}.zip"
        expected = args.ref[1:]
    else:
        root = (
            Path(args.source).resolve() if args.source else checkout_of(Path(__file__))
        )
        if root is None:
            raise InstallError(
                "not run from a fafnir checkout: name a release with --ref vX.Y.Z, "
                "or a checkout with --source DIR"
            )
        if not (root / "pyproject.toml").is_file():
            raise InstallError(f"{root}: not a fafnir checkout (no pyproject.toml)")
        source = str(root)
        expected = checkout_version(root)
    return Plan(
        source=source,
        expected_version=expected,
        prefix=Path(args.prefix).expanduser() if args.prefix else prefix_default,
        bin_dir=Path(args.bin_dir).expanduser() if args.bin_dir else bin_default,
        extras=tuple(sorted(set(args.extras or ()))),
        fresh=args.fresh,
    )


def write_launcher(plan: Plan) -> str:
    """Link ``duk`` into the bin directory. Replaces only a link that already
    points into this environment, or a dangling one; any other ``duk`` there is
    refused, never overwritten."""
    plan.bin_dir.mkdir(parents=True, exist_ok=True)
    target, path = plan.venv_duk, plan.launcher
    if path.is_symlink():
        current = Path(os.readlink(path))
        if current == target:
            return f"{path} already points to {target}"
        if current.exists() and plan.venv_dir not in current.parents:
            raise InstallError(
                f"{path} points to {current}, not this installer's; move it first"
            )
        path.unlink()
    elif path.exists():
        raise InstallError(f"{path} exists and is not this installer's; move it first")
    path.symlink_to(target)
    return f"linked {path} -> {target}"


def on_path(bin_dir: Path, env: dict) -> bool:
    want = bin_dir.resolve()
    return any(
        Path(p).expanduser().resolve() == want
        for p in env.get("PATH", "").split(os.pathsep)
        if p
    )


def run(cmd: list[str]) -> None:
    print("+ " + " ".join(cmd), flush=True)
    if subprocess.run(cmd, check=False).returncode != 0:
        raise InstallError(f"{' '.join(cmd[:4])} failed")


def install(plan: Plan, *, dry_run: bool) -> None:
    print(f"duk {plan.expected_version} from {plan.source}")
    print(f"  environment  {plan.venv_dir}")
    print(f"  command      {plan.launcher}")
    if dry_run:
        print("dry run: nothing created")
        return
    if plan.fresh or not plan.venv_python.exists():
        print(f"creating {plan.venv_dir}")
        venv.EnvBuilder(with_pip=True, clear=plan.fresh).create(plan.venv_dir)
    py = str(plan.venv_python)
    run([py, "-m", "pip", "install", "--quiet", "--upgrade", "pip"])
    run([py, "-m", "pip", "install", "--upgrade", plan.requirement])
    got = subprocess.run(
        [str(plan.venv_duk), "--version"], capture_output=True, text=True, check=False
    )
    reported = (got.stdout or got.stderr).strip()
    if got.returncode != 0 or plan.expected_version not in reported.split():
        raise InstallError(
            f"the installed duk reports {reported or 'nothing'!r} (exit "
            f"{got.returncode}), not {plan.expected_version}. Run again with --fresh."
        )
    print(write_launcher(plan))
    print(f"duk {plan.expected_version} installed.")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install duk alone, for a Linux machine that only reads the "
        "warehouse."
    )
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--ref", help="a release tag (vX.Y.Z), fetched from GitHub")
    which.add_argument("--source", help="a fafnir checkout (default: this script's)")
    parser.add_argument("--prefix", help="where the virtual environment goes")
    parser.add_argument("--bin-dir", help="where the duk command goes")
    parser.add_argument(
        "--with",
        dest="extras",
        action="append",
        choices=EXTRAS,
        help="also install an optional part (mcp: the MCP server, for a local agent)",
    )
    parser.add_argument("--fresh", action="store_true", help="rebuild the environment")
    parser.add_argument("--dry-run", action="store_true", help="print the plan only")
    args = parser.parse_args(argv)
    if sys.version_info < (3, 11):
        print("install_duk: fafnir needs Python 3.11 or later", file=sys.stderr)
        return 2
    if not sys.platform.startswith("linux"):
        print("install_duk: duk is installed on Linux only", file=sys.stderr)
        return 2
    try:
        plan = make_plan(args, env=dict(os.environ), home=Path.home())
        install(plan, dry_run=args.dry_run)
    except InstallError as exc:
        print(f"install_duk: {exc}", file=sys.stderr)
        return 1
    if not args.dry_run:
        if not on_path(plan.bin_dir, dict(os.environ)):
            print(f"Add {plan.bin_dir} to PATH to run duk by name.")
        print(
            "Next: point duk at the warehouse -- FAFNIR_API_URL and FAFNIR_API_KEY, or "
            "[api] fafnir_url and fafnir_key in ~/.dukrc (doc/duk.md, "
            "'Installing duk alone'). Then: duk ph AAPL -n 5"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
