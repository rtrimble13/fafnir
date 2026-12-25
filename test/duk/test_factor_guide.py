"""doc/factors.md's commands and Python blocks (M12, #510), run against fu's fixture.

Integration tests (need FAFNIR_TEST_DSN). Every ``bash`` line and every ``python`` block
runs as written, with the fixture's tickers and version in place of the page's. The page
tells a reader to join exposures and returns one session apart, so the test also holds
its split of a return to the total: a wrong join would still run.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from test.duk.factor_support import (  # noqa: F401
    factor_calendar,
    factor_loaded,
    security_named,
)

import pytest
from click.testing import CliRunner

pytestmark = pytest.mark.integration

DOC = Path(__file__).resolve().parents[2] / "doc" / "factors.md"
#: The fixture securities standing in for the page's: one in each of its industries.
SECURITIES = {"AAPL": 1001, "MSFT": 1015}
NAMES = {"us_equity_v1@4": "us_equity_v1@1"}


def _blocks(language: str) -> list[str]:
    text = DOC.read_text("utf-8")
    for ours, theirs in NAMES.items():
        text = text.replace(ours, theirs)
    found = re.findall(r"^```(\w+)\n(.*?)^```", text, flags=re.DOTALL | re.MULTILINE)
    return [body for lang, body in found if lang == language]


COMMANDS = [line for body in _blocks("bash") for line in body.splitlines()]


@pytest.fixture()
def named(factor_loaded, monkeypatch):  # noqa: F811
    for symbol, security_id in SECURITIES.items():
        security_named(factor_loaded["db"], symbol, security_id)
    monkeypatch.setenv("FAFNIR_DSN", factor_loaded["dsn"])
    return factor_loaded


@pytest.mark.parametrize("line", COMMANDS)
def test_each_command_runs_as_written(named, tmp_path, monkeypatch, line):
    from duk.cli import main

    words = shlex.split(line)
    assert words[:2] == ["duk", "factor"]
    monkeypatch.chdir(tmp_path)  # -o writes beside the test, not the repository
    result = CliRunner().invoke(main, words[1:])
    assert result.exit_code == 0, result.output
    if "-o" in words:
        assert (tmp_path / "exposures.provenance.json").is_file()


def test_the_python_blocks_run_as_written_and_the_return_adds_up(named):
    blocks = _blocks("python")
    assert len(blocks) == 2
    scope: dict = {}
    for code in blocks:
        exec(compile(code, str(DOC), "exec"), scope)  # noqa: S102
    rows = scope["rows"]
    assert set(rows["security_id"]) == set(SECURITIES.values())
    assert rows["industry_code"].nunique() == 2
    assert (rows["date"] > rows["date_known"]).all()
    assert rows["total_return"].abs().max() > 1e-3
    assert rows["left_over"].abs().max() < 1e-7
    volatility = scope["volatility"]
    assert len(volatility) == 2 and volatility.between(0.01, 5).all()
