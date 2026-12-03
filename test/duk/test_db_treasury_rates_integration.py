"""`duk yc -S db` and the `rates` read against fafnir (needs FAFNIR_TEST_DSN).

The stored Treasury curve and the risk-free read (fafnir ADR 0027, migration
0050), through duk's warehouse datasource and its command. Every rate here is
SYNTHETIC. The loader and `mart.fn_risk_free`'s arithmetic are tested in
test/fafnir/test_rates.py; this file pins what a reader gets: the shape `yc`
prints, what `--as-of` hides, and the lineage block `fu` copies into a manifest.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path

import pytest
from click.testing import CliRunner

from duk.cli import main
from duk.datasource import db as ds_db
from duk.datasource.base import DataSourceError

pytestmark = pytest.mark.integration

MANIFEST_SCHEMA = (
    Path(__file__).resolve().parents[2] / "doc/schemas/factor-manifest.schema.json"
)


def _observe(db, code, rows, *, run_id=None):
    """Store synthetic observations: ``(obs_date, value[, vintage_date])``."""
    sid = db.fetchval(
        "SELECT series_id FROM core.economic_series WHERE series_code = %s", (code,)
    )
    for obs, value, *vintage in rows:
        db.execute(
            "INSERT INTO core.economic_observation (series_id, obs_date, vintage_date, "
            "vintage_source, value, source, ingestion_run_id) "
            "VALUES (%s, %s, coalesce(%s::date, %s::date + 1), 'estimated', %s, "
            "'fred', %s)",
            (sid, obs, vintage[0] if vintage else None, obs, value, run_id),
        )


@pytest.fixture()
def curve(db, migrated_dsn):
    run_id = db.fetchval(
        "INSERT INTO ops.ingestion_run (source, endpoint, status, started_at) "
        "VALUES ('fred', 'rates', 'success', now()) RETURNING ingestion_run_id"
    )
    # month1 starts a day later than the rest; the 4th has no ten-year value.
    _observe(
        db, "DGS1MO", [("2024-01-03", "5.5400"), ("2024-01-04", "5.56")], run_id=run_id
    )
    _observe(
        db,
        "DGS3MO",
        [("2024-01-02", "5.46"), ("2024-01-03", "5.48"), ("2024-01-04", "5.47")],
        run_id=run_id,
    )
    _observe(
        db, "DGS10", [("2024-01-02", "3.95"), ("2024-01-03", "3.91")], run_id=run_id
    )
    # A revision of the 2nd's ten-year, published a week later.
    _observe(db, "DGS10", [("2024-01-02", "3.96", "2024-01-09")], run_id=run_id)
    _observe(
        db, "DTB3", [("2024-01-02", "5.22"), ("2024-01-03", "5.24")], run_id=run_id
    )
    return migrated_dsn, run_id


def _yc(dsn, *args):
    result = CliRunner().invoke(
        main, ["yc", *args, "--csv"], env={"FAFNIR_DSN": dsn, "FMP_API_KEY": ""}
    )
    return result


def test_the_curve_is_long_exact_and_says_what_each_tenor_holds(curve):
    dsn, _ = curve
    got = ds_db.treasury_rates(dsn=dsn, start_date="2024-01-02", end_date="2024-01-03")
    assert got["source"] == "mart.v_treasury_rate"
    assert [(r["date"].day, r["tenor"], r["value"]) for r in got["rows"]] == [
        (2, "month3", Decimal("5.46")),
        (2, "year10", Decimal("3.96")),  # the latest vintage
        (3, "month1", Decimal("5.5400")),  # the scale as published
        (3, "month3", Decimal("5.48")),
        (3, "year10", Decimal("3.91")),
    ]
    assert str(got["rows"][2]["value"]) == "5.5400"
    held = {t["tenor"]: t["observations"] for t in got["tenors"]}
    # Every tenor the warehouse knows of, in tenor order, with what it holds:
    # none of them invented, and no month2 (FMP's curve has one; FRED's set does not).
    assert list(held) == [
        "month1",
        "month3",
        "month6",
        "year1",
        "year2",
        "year3",
        "year5",
        "year7",
        "year10",
        "year20",
        "year30",
    ]
    assert (held["month1"], held["year10"], held["year30"]) == (2, 3, 0)


def test_limit_keeps_whole_dates_from_the_end_asked_for(curve):
    dsn, _ = curve
    last = ds_db.treasury_rates(dsn=dsn, limit=1)["rows"]
    assert {r["date"] for r in last} == {dt.date(2024, 1, 4)}
    first = ds_db.treasury_rates(dsn=dsn, start_date="2024-01-01", limit=2)["rows"]
    assert {r["date"].day for r in first} == {2, 3}
    with pytest.raises(DataSourceError, match="positive"):
        ds_db.treasury_rates(dsn=dsn, limit=0)


def test_as_of_reads_what_was_published_by_then_and_nothing_later(curve):
    dsn, _ = curve
    got = ds_db.treasury_rates(dsn=dsn, as_of="2024-01-04")
    assert got["source"] == "mart.fn_treasury_rate_as_of"
    rows = {(r["date"].day, r["tenor"]): r["value"] for r in got["rows"]}
    # The revision of the 9th is not known yet; the 4th's rates are published on the 5th.
    assert rows[(2, "year10")] == Decimal("3.95")
    assert not [key for key in rows if key[0] == 4]
    assert ds_db.treasury_rates(dsn=dsn, as_of="2024-01-09")["rows"][1][
        "value"
    ] == Decimal("3.96")
    assert ds_db.treasury_rates(dsn=dsn, as_of="2024-01-02")["rows"] == []


def test_yc_prints_the_warehouse_curve_in_the_shape_it_prints_fmps(curve):
    dsn, _ = curve
    result = _yc(dsn, "-s", "2024-01-02", "-e", "2024-01-04")
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert result.stdout.strip().splitlines() == [
        "date,month1,month3,year10",
        "2024-01-02,,5.46,3.96",
        "2024-01-03,5.54,5.48,3.91",
        "2024-01-04,5.56,5.47,",
    ]
    # One date: FMP's single-date shape, indexed by tenor.
    one = _yc(dsn, "-s", "2024-01-03", "-e", "2024-01-03")
    assert one.stdout.splitlines()[0] == "tenor,years,date,par_rate"
    assert one.stdout.splitlines()[1].startswith("month1,0.0833")
    as_of = _yc(dsn, "-s", "2024-01-02", "-e", "2024-01-02", "--as-of", "2024-01-05")
    # The 2nd as known on the 5th: before the revision. (The date column is the
    # tenor's end as `yc` has always estimated it, record date + 365 days a year.)
    assert "year10,10.0,2033-12-30,3.95" in as_of.stdout


def test_yc_says_when_the_warehouse_holds_no_rates_and_does_not_invent_any(
    db, migrated_dsn
):
    result = _yc(migrated_dsn)
    assert result.exit_code == 1
    assert "holds no treasury rates yet" in result.output
    assert "fafnir ingest rates --backfill" in result.output
    # An empty date range in a warehouse that does hold rates is just empty.
    _observe(db, "DGS10", [("2024-01-02", "3.95")])
    empty = _yc(migrated_dsn, "-s", "2023-06-01", "-e", "2023-06-30")
    assert empty.exit_code == 0 and "FMP" not in empty.output


def test_rates_gives_each_session_its_published_rate_and_a_lineage_block(curve):
    dsn, run_id = curve
    got = ds_db.rates(dsn=dsn, start_date="2024-01-02", end_date="2024-01-05")
    rows = got["rows"]
    assert [r["date"].day for r in rows] == [2, 3, 4, 5]
    assert rows[0]["rate_pct"] is None and rows[0]["rf_return"] is None
    assert (rows[2]["rate_pct"], rows[2]["rate_obs_date"], rows[2]["vintage_date"]) == (
        Decimal("5.22"),
        dt.date(2024, 1, 2),
        dt.date(2024, 1, 3),
    )
    assert all(r["vintage_date"] < r["date"] for r in rows if r["vintage_date"])
    assert isinstance(rows[2]["rf_return"], Decimal) and rows[2]["days"] == 1

    lineage = got["lineage"]
    assert lineage["read"] == "rates"
    assert lineage["args"] == {"start_date": "2024-01-02", "end_date": "2024-01-05"}
    (source,) = lineage["sources"]
    assert source["relation"] == "core.economic_observation"
    assert source["max_ingestion_run_id"] == run_id
    assert source["observations"] == 10 and source["latest_loaded_at"]
    # It is the block a run manifest carries (doc/schemas, ADR 0026).
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(MANIFEST_SCHEMA.read_text())
    block = {"$ref": "#/$defs/lineage_block", "$defs": schema["$defs"]}
    jsonschema.Draft202012Validator(
        block, format_checker=jsonschema.FormatChecker()
    ).validate(json.loads(json.dumps(lineage)))

    with pytest.raises(DataSourceError, match="precedes"):
        ds_db.rates(dsn=dsn, start_date="2024-01-05", end_date="2024-01-02")
