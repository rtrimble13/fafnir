"""doc/duk.md's worked examples of `duk forecast` (VM-A9, #364; ADR 0044 §7), run
against the forecast fixtures.

Integration tests (need FAFNIR_TEST_DSN). Every command and every Python block of
the "Worked examples" section runs as written, with the fixture's names for the
models and tickers: an example that stops working, or a refusal it shows that no
longer refuses, fails here before a reader copies it.
"""

from __future__ import annotations

import datetime as dt
import re
import shlex
from pathlib import Path
from test.duk.test_forecast_pinned_reads import _sync_active
from test.duk.test_forecast_reads import _production
from test.fafnir import forecast_artifact_fixture as F
from test.fafnir.test_forecast_load import _sync, fdb, load, store  # noqa: F401
from test.fafnir.test_forecast_small_tables import CMA, _sync_cma

import pytest
from click.testing import CliRunner

from duk.datasource import forecasts

pytestmark = pytest.mark.integration

DOC = Path(__file__).resolve().parents[2] / "doc" / "duk.md"
#: The production names in the examples, and the fixture's in their place.
NAMES = {
    "us_vol_v1": "golden_vol",
    "us_cma_v1": "golden_cma",
    "us_ret_v1": "golden_ret",
    "AAPL": "NORN1001",
    "MSFT": "NORN1002",
    "RUN_ID": F.MODEL_RUN,
}
#: golden_cma@1's series that a production CMA version would have active: one
#: method per class, as the examples' default reads need.
ACTIVE = (
    "ac_cma_building_block",
    "ac_cma_yield_rolldown",
    "ac_cma_cash",
    "ac_vol_long_gjr_skewt",
    "ac_vol_long_sample",
)
REFUSED = "# exits 1"


def _section() -> str:
    text = DOC.read_text("utf-8")
    start = text.index("### Worked examples")
    return text[start : text.index("\n## ", start)]


def _blocks(language: str) -> list[str]:
    found = re.findall(r"```(\w+)\n(.*?)```", _section(), flags=re.S)
    return [body for lang, body in found if lang == language]


def _named(text: str) -> str:
    for ours, theirs in NAMES.items():
        text = re.sub(rf"\b{re.escape(ours)}\b", theirs, text)
    return text


def _commands() -> list[tuple[str, bool]]:
    out = []
    for body in _blocks("bash"):
        for line in body.splitlines():
            if line.startswith("duk "):
                out.append((line, REFUSED in line))
    return out


def test_the_section_has_the_seven_examples():
    titles = re.findall(r"^\*\*(\d)\. ", _section(), flags=re.M)
    assert titles == [str(i) for i in range(1, 8)]
    assert len(_blocks("python")) == 1 and len(_commands()) >= 9


@pytest.fixture()
def examples(fdb, load, store, monkeypatch, migrated_dsn):  # noqa: F811
    _sync(fdb)
    _sync_active(fdb, active=ACTIVE)
    _sync_cma(fdb, name="ret-registry.json")
    arts = ("golden_vol.1", "realized", F.SCORE_TARGETS, F.SCORE_ACCURACY, CMA)
    for art in (*arts, "golden_ret.1"):
        result = load(art)
        assert result.status == "loaded", result.message
    _production(fdb)
    monkeypatch.setenv(forecasts.STORE_ENV, str(store.root))
    monkeypatch.setenv("FAFNIR_DSN", migrated_dsn)
    return fdb


@pytest.mark.parametrize(
    ("line", "refused"), _commands(), ids=[c for c, _ in _commands()]
)
def test_each_command_runs_as_written(
    examples, migrated_dsn, tmp_path, monkeypatch, line, refused
):
    from duk.cli import main

    words = shlex.split(_named(line.split(REFUSED)[0]))
    assert words[0] == "duk"
    monkeypatch.chdir(tmp_path)  # -o writes beside the test, not the repository
    result = CliRunner().invoke(main, words[1:], env={"FAFNIR_DSN": migrated_dsn})
    if refused:
        assert result.exit_code == 1, result.output
        assert "Error:" in result.output
    else:
        assert result.exit_code == 0, result.output


def test_the_backtest_block_runs_as_written(examples):
    (code,) = _blocks("python")
    scope: dict = {}
    exec(compile(_named(code), str(DOC), "exec"), scope)  # noqa: S102
    vol = scope["vol"]
    assert set(vol["provenance"]) == {"backfilled"}
    assert set(vol["symbol"]) == {"NORN1001", "NORN1002"}
    # One origin per month-end, February to December, none after the last.
    assert vol["origin_date"].nunique() == 11
    assert vol["origin_date"].max() <= dt.date(2024, 12, 31)
