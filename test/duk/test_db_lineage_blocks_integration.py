"""The lineage blocks norn's manifests need from three reads (fafnir#396).

norn records the block of every read it makes in a run manifest
(``doc/schemas/forecast-manifest.schema.json``, ``lineage_block``). Three reads did
not return one: the calendar (``calendar_days``), the Treasury curve
(``treasury_rates``) and fu's specific returns (``factor_specific``, whose
provenance block lacked ``relations`` and ``sources``). Each test here is a way a
block could mislead a reader of a manifest: rows that differ from the read the
block names, a state that does not change when the input does, a run the rows did
not come from, or a block a manifest would refuse. The existing reads keep their
shape, so their callers are pinned too.

Every row is synthetic. The calendar is the test seed's (2023 and 2024).
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from test.duk import factor_support as fs

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from duk.cli import main as duk_main
from duk.datasource import db as ds_db
from duk.datasource.base import DataSourceError

pytestmark = pytest.mark.integration

SCHEMA = Path(__file__).parents[2] / "doc" / "schemas" / "forecast-manifest.schema.json"


def _valid(block: dict) -> None:
    """The block validates as a forecast manifest's ``lineage_block``."""
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA.read_text("utf-8"))
    ref = {"$ref": "#/$defs/lineage_block", "$defs": schema["$defs"]}
    jsonschema.Draft202012Validator(
        ref, format_checker=jsonschema.FormatChecker()
    ).validate(json.loads(json.dumps(block)))


# -- the calendar ---------------------------------------------------------------------
def test_the_calendar_panel_is_calendar_days_with_a_block(db, migrated_dsn):
    table, block = ds_db.panel_calendar(
        dsn=migrated_dsn, start_date="2024-01-01", end_date="2024-01-31"
    )
    rows = ds_db.calendar_days(
        dsn=migrated_dsn,
        exchange="nyse",
        start_date="2024-01-01",
        end_date="2024-01-31",
    )
    assert table.to_pylist() == rows
    assert table.schema.field("date").type == pa.date32()
    _valid(block)
    assert block["read"] == "panel_calendar"
    assert block["relations"] == ["ref.trading_calendar"]
    assert block["args"] == {
        "exchange": "NYSE",
        "start_date": "2024-01-01",
        "end_date": "2024-01-31",
    }
    (source,) = block["sources"]
    # Seeded by migrations, never loaded by a run: no run and no load time, and
    # nothing invented in their place.
    assert source["max_ingestion_run_id"] is None
    assert source["latest_loaded_at"] is None
    whole = db.fetchone(
        "SELECT count(*) AS n, min(trade_date) AS lo, max(trade_date) AS hi "
        "FROM ref.trading_calendar WHERE exchange_code = 'NYSE'"
    )
    assert source["rows"] == whole["n"]
    assert (source["first_date"], source["last_date"]) == (
        whole["lo"].isoformat(),
        whole["hi"].isoformat(),
    )
    assert len(source["content_sha256"]) == 64


def test_the_calendar_digest_moves_with_any_change_and_only_then(db, migrated_dsn):
    """Two reads of an unchanged calendar state the same digest, whatever range they
    cover; a closure marked anywhere in the venue's calendar moves it, and putting
    the day back restores it."""

    def digest(**kwargs):
        _, block = ds_db.panel_calendar(dsn=migrated_dsn, **kwargs)
        return block["sources"][0]["content_sha256"]

    before = digest(start_date="2024-03-01", end_date="2024-03-31")
    assert digest(start_date="2023-01-01", end_date="2023-01-31") == before
    day = dt.date(2023, 7, 5)
    db.execute(
        "UPDATE ref.trading_calendar SET is_open = false, session_note = 'test' "
        "WHERE exchange_code = 'NYSE' AND trade_date = %s",
        (day,),
    )
    try:
        # Outside the range read, and still a different calendar.
        assert digest(start_date="2024-03-01", end_date="2024-03-31") != before
    finally:
        db.execute(
            "UPDATE ref.trading_calendar SET is_open = true, session_note = NULL "
            "WHERE exchange_code = 'NYSE' AND trade_date = %s",
            (day,),
        )
    assert digest(start_date="2024-03-01", end_date="2024-03-31") == before


def test_a_venue_with_no_calendar_is_refused_not_answered_empty(db, migrated_dsn):
    with pytest.raises(DataSourceError, match="no calendar for 'XLON'"):
        ds_db.panel_calendar(
            dsn=migrated_dsn,
            exchange="xlon",
            start_date="2024-01-01",
            end_date="2024-01-31",
        )
    with pytest.raises(DataSourceError, match="start date and an end date"):
        ds_db.panel_calendar(dsn=migrated_dsn, start_date="2024-01-01", end_date=None)


# -- the Treasury curve ---------------------------------------------------------------
def _observe(db, code, rows, *, run_id=None):
    """Synthetic observations: ``(obs_date, value[, vintage_date])``."""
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
    _observe(
        db, "DGS3MO", [("2024-01-02", "5.46"), ("2024-01-03", "5.48")], run_id=run_id
    )
    _observe(
        db, "DGS10", [("2024-01-02", "3.95"), ("2024-01-03", "3.91")], run_id=run_id
    )
    # A revision of the 2nd's ten-year, published a week later.
    _observe(db, "DGS10", [("2024-01-02", "3.96", "2024-01-09")], run_id=run_id)
    return migrated_dsn, run_id


def _as_floats(rows):
    return [{**r, "value": float(r["value"])} for r in rows]


@pytest.mark.parametrize("as_of", [None, "2024-01-05", "2024-01-09"])
def test_the_curve_panel_is_treasury_rates_with_a_block(curve, as_of):
    dsn, run_id = curve
    table, block = ds_db.panel_treasury_rates(
        dsn=dsn, start_date="2024-01-02", end_date="2024-01-05", as_of=as_of
    )
    plain = ds_db.treasury_rates(
        dsn=dsn, start_date="2024-01-02", end_date="2024-01-05", as_of=as_of
    )
    assert table.to_pylist() == _as_floats(plain["rows"])
    assert table.schema.field("value").type == pa.float64()
    assert table.schema.field("tenor_months").type == pa.int32()
    _valid(block)
    assert block["read"] == "panel_treasury_rates"
    assert block["relations"][0] == plain["source"]
    assert block["args"]["as_of"] == as_of
    (source,) = block["sources"]
    assert source["relation"] == "core.economic_observation"
    assert source["max_ingestion_run_id"] == run_id
    assert source["latest_loaded_at"] and source["observations"] == 5


def test_the_curve_as_of_a_date_holds_no_later_vintage(curve):
    """What norn's curve read refuses (a vintage after the origin) cannot reach it
    from here: as of the 5th the ten-year of the 2nd is its first print."""
    dsn, _ = curve
    early, _ = ds_db.panel_treasury_rates(
        dsn=dsn, start_date="2024-01-02", end_date="2024-01-05", as_of="2024-01-05"
    )
    late, _ = ds_db.panel_treasury_rates(
        dsn=dsn, start_date="2024-01-02", end_date="2024-01-05", as_of="2024-01-09"
    )

    def ten_year(table):
        (row,) = [
            r
            for r in table.to_pylist()
            if r["series_code"] == "DGS10" and r["date"] == dt.date(2024, 1, 2)
        ]
        return row["value"], row["vintage_date"]

    assert ten_year(early) == (3.95, dt.date(2024, 1, 3))
    assert ten_year(late) == (3.96, dt.date(2024, 1, 9))
    assert all(r["vintage_date"] <= dt.date(2024, 1, 5) for r in early.to_pylist())


def test_the_curve_panel_says_what_each_tenor_holds(curve):
    dsn, _ = curve
    panel = ds_db.panel_treasury_rates(
        dsn=dsn, start_date="2024-01-02", end_date="2024-01-05"
    )
    tenors = {r["series_code"]: r for r in panel.extras["tenors"].to_pylist()}
    # Every stored vintage counts: the 2nd's revision is the third.
    assert tenors["DGS10"]["observations"] == 3
    assert tenors["DGS3MO"]["last_obs_date"] == dt.date(2024, 1, 3)


def test_the_existing_reads_keep_their_shape(curve):
    dsn, _ = curve
    plain = ds_db.treasury_rates(dsn=dsn, start_date="2024-01-02", limit=1)
    assert set(plain) == {"source", "as_of", "rows", "tenors"}
    assert [r["date"] for r in plain["rows"]] == [dt.date(2024, 1, 2)] * 2
    days = ds_db.calendar_days(
        dsn=dsn, exchange="NYSE", start_date="2024-01-02", end_date="2024-01-03"
    )
    assert isinstance(days, list) and set(days[0]) == {
        "date",
        "is_open",
        "session_note",
    }


def test_duk_panel_writes_the_curve_its_tenors_and_its_block(curve, tmp_path):
    dsn, _ = curve
    env = {"FAFNIR_DSN": dsn}
    result = CliRunner().invoke(
        duk_main,
        [
            "panel",
            "treasury-rates",
            "-s",
            "2024-01-02",
            "-e",
            "2024-01-05",
            "--as-of",
            "2024-01-05",
            "-o",
            str(tmp_path),
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert pq.read_table(tmp_path / "treasury-rates.parquet").num_rows == 4
    assert pq.read_table(tmp_path / "treasury-rates.tenors.parquet").num_rows > 0
    block = json.loads((tmp_path / "treasury-rates.lineage.json").read_text())
    assert block["args"]["as_of"] == "2024-01-05"
    cal = CliRunner().invoke(
        duk_main,
        ["panel", "calendar", "-s", "2024-01-01", "-e", "2024-01-31", "--json"],
        env=env,
    )
    assert cal.exit_code == 0, cal.output
    assert json.loads(cal.output)["read"] == "panel_calendar"
    wrong = CliRunner().invoke(
        duk_main,
        [
            "panel",
            "calendar",
            "-s",
            "2024-01-01",
            "-e",
            "2024-01-31",
            "--as-of",
            "2024-01-05",
            "--json",
        ],
        env=env,
    )
    assert (
        wrong.exit_code != 0 and "--as-of is for panel treasury-rates" in wrong.output
    )


# -- fu's specific returns ------------------------------------------------------------
def _sids(run: str) -> list[int]:
    name = {fs.RUN1: "run1", fs.RUN2B: "run2b"}[run]
    table = pq.read_table(next((fs.FIXTURES / name / "exposure").rglob("*.parquet")))
    return sorted(set(table.column("security_id").to_pylist()))


def test_factor_specific_carries_a_lineage_block_of_one_run(factor_loaded):
    sids = _sids(fs.RUN2B)[:3]
    table, block = ds_db.factor_specific(
        dsn=factor_loaded["dsn"],
        security_ids=sids,
        start_date="2020-06-08",
        end_date="2020-06-16",
    )
    assert table.num_rows > 0
    _valid(block)
    # Still the provenance block its readers know.
    assert block["run_ids"] == [fs.RUN2B]
    assert block["model"]["name"] == "us_equity_v1"
    assert block["fu_run_id"] == fs.RUN2B
    assert "mart.v_factor_partition" in block["relations"]
    (source,) = block["sources"]
    assert source["relation"] == "factor.run" and source["run_id"] == fs.RUN2B
    assert source["max_ingestion_run_id"] is None
    loaded = factor_loaded["db"].fetchone(
        "SELECT loaded_at, fu_version FROM factor.run WHERE run_id = %s", (fs.RUN2B,)
    )
    assert source["latest_loaded_at"] == loaded["loaded_at"].isoformat()
    assert source["fu_version"] == loaded["fu_version"]
    registered = factor_loaded["db"].fetchall(
        "SELECT path, sha256 FROM factor.partition WHERE run_id = %s "
        "AND dataset = 'exposure' AND is_current",
        (fs.RUN2B,),
    )
    assert source["files"] == [
        {"path": r["path"], "sha256": r["sha256"]} for r in registered
    ]


def test_rows_from_two_runs_name_both_and_no_single_fu_run(factor_loaded):
    sids = sorted(set(_sids(fs.RUN1)) & set(_sids(fs.RUN2B)))[:2]
    _, block = ds_db.factor_specific(
        dsn=factor_loaded["dsn"],
        security_ids=sids,
        start_date="2020-06-01",
        end_date="2020-06-16",
    )
    _valid(block)
    assert block["run_ids"] == sorted([fs.RUN1, fs.RUN2B])
    assert "fu_run_id" not in block
    assert [s["run_id"] for s in block["sources"]] == block["run_ids"]


def test_delisted_only_keeps_the_imputed_delisting_returns(factor_loaded):
    """fu's fixture has no delisting, so one row of the stored file is marked
    imputed here (a read does not re-hash the store). Without the flag every row
    is served; with it, that row alone, and the block names only its run."""
    store = Path(factor_loaded["store"].root)
    (path,) = [p for p in store.rglob("exposure/**/*.parquet") if fs.RUN2B in p.name]
    table = pq.read_table(path)
    first = table.column("security_id")[0].as_py()
    flags = [i == 0 for i in range(table.num_rows)]
    column = table.schema.get_field_index("return_imputed")
    pq.write_table(
        table.set_column(column, "return_imputed", pa.array(flags, pa.bool_())), path
    )

    def read(**kwargs):
        return ds_db.factor_specific(
            dsn=factor_loaded["dsn"],
            security_ids=[first],
            start_date="2020-06-08",
            end_date="2020-06-16",
            **kwargs,
        )

    everything, _ = read()
    imputed, block = read(delisted_only=True)
    assert everything.num_rows > 1
    assert imputed.num_rows == 1
    assert imputed.column("return_imputed").to_pylist() == [True]
    assert block["args"]["delisted_only"] is True
    assert block["fu_run_id"] == fs.RUN2B
    _valid(block)


def test_delisted_only_with_no_delisting_is_empty_and_names_no_run(factor_loaded):
    table, block = ds_db.factor_specific(
        dsn=factor_loaded["dsn"],
        security_ids=_sids(fs.RUN2B)[:2],
        start_date="2020-06-08",
        end_date="2020-06-16",
        delisted_only=True,
    )
    assert table.num_rows == 0
    assert block["run_ids"] == [] and block["sources"] == []
    assert "fu_run_id" not in block
    _valid(block)
