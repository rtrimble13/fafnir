"""The shipped rc template, etc/fafnirrc, puts duk's settings where duk reads them.

TOML has no indentation: a key belongs to the last table header above it. The duk
block once sat after [dq], so a copy of the template set default_source and the
output settings in [dq], where duk never looks, and its values were silently ignored.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from duk.config import DukConfig

TEMPLATE = Path(__file__).resolve().parents[2] / "etc" / "fafnirrc"
DUK_GENERAL_KEYS = (
    "default_source",
    "console_format",
    "default_output_dir",
    "default_output_type",
)


def test_the_templates_duk_settings_are_in_general():
    data = tomllib.loads(TEMPLATE.read_text())
    misplaced = [
        f"[{table}].{key}"
        for table, values in data.items()
        if table != "general" and isinstance(values, dict)
        for key in values
        if key in DUK_GENERAL_KEYS
    ]
    assert misplaced == []
    assert {"default_source", "default_output_dir", "default_output_type"} <= set(
        data["general"]
    )


def test_duk_reads_the_templates_values(tmp_path):
    # Values unlike duk's own defaults, so reading them proves where they are.
    text = (
        TEMPLATE.read_text()
        .replace('default_source = "db"', 'default_source = "sharadar"')
        .replace(
            'default_output_dir = "var/duk"', 'default_output_dir = "/srv/duk-out"'
        )
        .replace('default_output_type = "csv"', 'default_output_type = "json"')
        .replace('# console_format = "auto"', 'console_format = "table"')
    )
    rc = tmp_path / "fafnirrc"
    rc.write_text(text)
    cfg = DukConfig(str(rc))
    assert cfg.default_source == "sharadar"
    assert cfg.default_output_dir == "/srv/duk-out"
    assert cfg.default_output_type == "json"
    assert cfg.console_format == "table"
