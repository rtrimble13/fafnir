"""The indicator MCP tools' arguments (EI-6), refused before any connection.

An agent states the read's time -- as_of or latest -- and the tools have no
default for it (fafnir ADR 0032 §4), unlike the CLI, which says on stderr that it
defaulted. The DSN below points nowhere: none of these may dial it.
"""

from __future__ import annotations

import pytest

from fafnir_mcp import tools as T
from fafnir_mcp.errors import ToolError

NOWHERE = "host=invalid.invalid dbname=none"


@pytest.mark.parametrize(
    "as_of, latest",
    [(None, False), ("2024-03-15", True), ("", False)],
)
def test_an_indicator_read_states_its_time(as_of, latest):
    for tool in (T.macro_panel, T.macro_series, T.macro_regime):
        kwargs = {
            T.macro_panel: {"panel": "leading"},
            T.macro_series: {"code": "SYN"},
            T.macro_regime: {},
        }[tool]
        with pytest.raises(ToolError, match="say when"):
            tool(dsn=NOWHERE, as_of=as_of, latest=latest, **kwargs)


def test_as_of_is_an_iso_date():
    with pytest.raises(ToolError, match="ISO date"):
        T.macro_panel(dsn=NOWHERE, panel="leading", as_of="15/03/2024")


def test_latest_is_a_boolean():
    with pytest.raises(ToolError, match="true or false"):
        T.macro_panel(dsn=NOWHERE, panel="leading", latest="yes")


def test_the_composites_panel_is_a_read_not_a_refusal():
    # Served since EI-13 (#347): the call gets as far as dialling the database.
    with pytest.raises(ToolError) as refused:
        T.macro_panel(dsn=NOWHERE, panel="composites", latest=True)
    assert "EI-13" not in str(refused.value)


def test_vintages_take_no_grid_or_transform():
    with pytest.raises(ToolError, match="no real_time, grid or transform"):
        T.macro_series(
            dsn=NOWHERE, code="SYN", latest=True, vintages=True, grid="session"
        )


def test_the_calendar_needs_both_ends():
    with pytest.raises(ToolError, match="both required"):
        T.macro_calendar(dsn=NOWHERE, start_date="2024-01-01", end_date="")


def test_macro_dq_reads_only_the_indicator_checks():
    with pytest.raises(ToolError, match="indicator_"):
        T.macro_dq(dsn=NOWHERE, check_name="price_*")


def test_macro_regime_says_it_is_not_a_forecast():
    # The description an agent reads and the note every answer carries (ADR 0036
    # §6, EI-R15).
    import inspect

    from fafnir_mcp import server

    source = inspect.getsource(server.build_server)
    assert "a filtered probability; not a forecast" in source
    assert T.REGIME_NOTE.startswith("Filtered probability; not a forecast.")
    assert "never apply the fitted transition" in T.REGIME_NOTE
