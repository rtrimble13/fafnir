"""`treasury_rates` on the MCP read profile, against fafnir (needs FAFNIR_TEST_DSN).

A thin wrapper over the reads behind `duk yc -S db` and the `rates` bulk read
(ADR 0027), so the assertion is ADR 0008's: an agent and a person asking the same
question get the same rows. The rest is what the envelope adds: exact decimals as
strings, and a null that stays null. Every rate is synthetic.
"""

from __future__ import annotations

import pytest

from duk.datasource import db as ds_db
from fafnir_mcp import tools as T
from fafnir_mcp.errors import ToolError

pytestmark = pytest.mark.integration


@pytest.fixture()
def rates(db, migrated_dsn):
    for code, rows in {
        "DGS3MO": [("2024-01-02", "5.4600"), ("2024-01-03", "5.48")],
        "DGS10": [("2024-01-02", "3.95")],
        "DTB3": [("2024-01-02", "5.22")],
    }.items():
        for obs, value in rows:
            db.execute(
                "INSERT INTO core.economic_observation (series_id, obs_date, "
                "vintage_date, vintage_source, value, source) "
                "SELECT series_id, %s, %s::date + 1, 'estimated', %s, 'fred' "
                "FROM core.economic_series WHERE series_code = %s",
                (obs, obs, value, code),
            )
    return migrated_dsn


def test_the_curve_is_duks_rows_with_exact_text(rates):
    got = T.treasury_rates(dsn=rates, start_date="2024-01-02", end_date="2024-01-03")
    read = ds_db.treasury_rates(
        dsn=rates, start_date="2024-01-02", end_date="2024-01-03"
    )
    assert got["row_count"] == len(read["rows"]) == 3 and not got["truncated"]
    assert [(r["date"], r["tenor"], r["value"]) for r in got["rows"]] == [
        ("2024-01-02", "month3", "5.4600"),
        ("2024-01-02", "year10", "3.95"),
        ("2024-01-03", "month3", "5.48"),
    ]
    assert got["source"] == "mart.v_treasury_rate" and got["as_of"] is None
    held = {t["tenor"]: t for t in got["tenors"]}
    assert held["month3"]["first_obs_date"] == "2024-01-02"
    assert held["year30"]["observations"] == 0
    # As known on the 3rd: the 3rd's own rate is not published yet.
    known = T.treasury_rates(dsn=rates, as_of="2024-01-03")
    assert known["as_of"] == "2024-01-03" and known["row_count"] == 2


def test_the_risk_free_rows_keep_null_as_null_and_carry_lineage(rates):
    got = T.treasury_rates(
        dsn=rates, risk_free=True, start_date="2024-01-03", end_date="2024-01-04"
    )
    first, second = got["rows"]
    # Nothing was published before the 3rd: null, not zero.
    assert first["rate_pct"] is None and first["rf_return"] is None
    assert second["rate_pct"] == "5.22" and second["rate_obs_date"] == "2024-01-02"
    assert second["rf_return"].startswith("0.00014597579")
    assert got["lineage"]["read"] == "rates"
    assert "not zero" in got["note"]


def test_bad_arguments_are_refused_in_words(rates):
    with pytest.raises(ToolError, match="needs start_date and end_date"):
        T.treasury_rates(dsn=rates, risk_free=True, start_date="2024-01-03")
    with pytest.raises(ToolError, match="as_of applies to the curve"):
        T.treasury_rates(
            dsn=rates,
            risk_free=True,
            start_date="2024-01-03",
            end_date="2024-01-04",
            as_of="2024-01-04",
        )
    with pytest.raises(ToolError, match="ISO date"):
        T.treasury_rates(dsn=rates, start_date="January")
