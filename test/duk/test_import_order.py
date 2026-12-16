"""Every duk read module imports on its own, whichever is imported first.

``duk.datasource.db`` imports the panel and factor read modules last, and those import
``db``. A module-level ``from ... import name`` between them works only when ``db``
happens to be imported first, which the test suite always does. fu's data layer
imports ``duk.datasource.panels`` first, and in fafnir 3.21.0 to 3.22.1 that raised
``ImportError`` (a circular import): fu could not read the warehouse at all. Each
module is imported in a fresh interpreter, so one import cannot hide another's.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

MODULES = [
    "duk.datasource.panels",
    "duk.datasource.factors",
    "duk.datasource.db",
    "duk.datasource.wire",
    "duk.datasource.remote",
    "duk.cli",
]


@pytest.mark.parametrize("module", MODULES)
def test_a_read_module_imports_first_in_a_fresh_interpreter(module: str) -> None:
    done = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


def test_fus_import_finds_every_read_it_uses() -> None:
    """What fu's data layer does: import ``panels`` first, then call into it."""
    code = (
        "from duk.datasource import panels\n"
        "for name in ('panel_prices', 'panel_statements', 'panel_universe',\n"
        "             'panel_classification', 'panel_rates', 'panel_filings'):\n"
        "    assert callable(getattr(panels, name)), name\n"
        "from duk.datasource import factors\n"
        "assert factors._universe_estimate() == panels._UNIVERSE_ESTIMATE\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
