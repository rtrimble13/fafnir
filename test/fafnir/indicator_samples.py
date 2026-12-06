"""A small SYNTHETIC inventory for the indicator registry tests.

Codes, titles, lag rules, bounds and evidence are invented; none is a real
series' value. The shape is the real inventory's (doc/indicators/inventory.toml):
one composite, two fetched members of it, a fetched series in another panel, and
a derived spread of two of them.
"""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

from fafnir.indicators import inventory as inv

SAMPLE = """\
schema_version = 1
geography_default = "US"

[[composite]]
code = "EI_LEADING"
title = "Synthetic leading composite"
derivation = "cb_style_v1"
base_year = 2016
min_member_share = 0.5
bounds = ["0", "500"]

[[series]]
code = "TESTA"
source = "fred"
source_code = "TESTA"
title = "Synthetic A"
frequency = "M"
tier = "core"
panel = "leading"
sign = 1
composite = "leading"
composite_basis = "level"
composite_change = "sym_pct"
licence = "public"
canonical = "Synthetic list"
empirical = { method = "tp-t", peaks_median = -3, peaks_n = 4, troughs_median = -1, troughs_n = 4 }
lag_rule_days = 35
bounds = ["0", "1000"]
release_id = 50
release_time_et = "08:30"

[[series]]
code = "TESTW"
source = "fred"
source_code = "TESTW"
title = "Synthetic W"
frequency = "W"
tier = "core"
panel = "leading"
sign = -1
composite = "leading"
composite_basis = "level"
composite_change = "sym_pct"
licence = "public"
canonical = "Synthetic list"
lag_rule_days = 14
bounds = [0, 9000000]

[[series]]
code = "TESTB"
source = "fred"
source_code = "TESTB"
title = "Synthetic B"
frequency = "M"
tier = "extended"
panel = "coincident"
licence = "public"
canonical = "Synthetic paper"
lag_rule_days = 42
bounds = ["-50", "50"]

[[series]]
code = "TESTD"
source = "derived"
title = "Synthetic A minus B"
frequency = "M"
tier = "core"
panel = "none"
licence = "derived"
canonical = "Synthetic input"
derivation = "TESTA - TESTB"
derivation_version = 1
inputs = ["indicator:TESTA", "indicator:TESTB"]
bounds = ["-1000", "1000"]
"""


def parse(text: str = SAMPLE) -> inv.Inventory:
    return inv.parse(tomllib.loads(text))


def edit(text: str, code: str, old: str, new: str) -> str:
    """Replace ``old`` with ``new`` inside one entry of the inventory text."""
    head, sep, rest = text.partition(f'code = "{code}"\n')
    assert sep, code
    body, nxt, tail = rest.partition("\n[[")
    assert old in body, (code, old)
    return head + sep + body.replace(old, new, 1) + nxt + tail


def add_line(text: str, code: str, line: str) -> str:
    """Add a key to one entry, right after its code."""
    marker = f'code = "{code}"\n'
    assert marker in text, code
    return text.replace(marker, marker + line + "\n", 1)


def git_inventory(directory: Path, text: str = SAMPLE) -> Path:
    """An inventory committed to a new git repository; returns its path."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "inventory.toml"
    if not (directory / ".git").exists():
        _git(directory, "init", "-q")
        _git(directory, "config", "user.email", "test@example.invalid")
        _git(directory, "config", "user.name", "test")
    path.write_text(text, encoding="utf-8")
    _git(directory, "add", "inventory.toml")
    _git(directory, "commit", "-q", "-m", "inventory")
    return path


def head(directory: Path) -> str:
    return _git(directory, "rev-parse", "HEAD").strip()


def _git(directory: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=directory, check=True, capture_output=True, text=True
    ).stdout
