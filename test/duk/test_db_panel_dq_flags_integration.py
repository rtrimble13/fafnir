"""``panel_dq_flags``: the bulk read of data-quality flags on bars (ADR 0042 §1,
migration 0066, fafnir#395) against a real warehouse.

Each test is a way this read could hand norn's input rule a wrong answer: a flag
resolved after an origin hidden from a reader at that origin (look-ahead), or a
flag resolved before it shown as open; a flag that is not on a bar passed off as
one; a severity or a security let through that was not asked for; a malformed key
that aborts the read, or a flag's insert, instead of being left out; the
judgements behind a closure leaking through the mart seam.
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from test.duk.test_db_fundamentals import _security
from test.duk.test_db_panel_bars_integration import _valid_lineage

import pyarrow as pa
import pytest
from click.testing import CliRunner

from duk.cli import main as duk_main
from duk.datasource import db as ds_db
from duk.datasource import panels
from duk.datasource.base import DataSourceError

pytestmark = pytest.mark.integration

DSN = os.environ.get("FAFNIR_TEST_DSN", "")
UTC = timezone.utc


def _flag(
    db,
    sid,
    day,
    *,
    check="outlier",
    severity="error",
    key="trade_date",
    table="core.daily_price",
    detected=None,
    resolved=None,
) -> int:
    record_key = {key: day if isinstance(day, str) else day.isoformat()}
    if key == "date":
        record_key["symbol"] = "X"
    return db.fetchval(
        """
        INSERT INTO ops.data_quality_flag
            (security_id, table_name, record_key, check_name, severity, detail,
             detected_at, resolved_at, resolved_by, resolution_note)
        VALUES (%s, %s, %s::jsonb, %s, %s, '{"error": "secret"}'::jsonb,
                %s, %s, %s, %s)
        RETURNING dq_flag_id
        """,
        (
            sid,
            table,
            json.dumps(record_key),
            check,
            severity,
            detected or datetime(2024, 3, 1, tzinfo=UTC),
            resolved,
            "test" if resolved else None,
            "judged by hand" if resolved else None,
        ),
    )


def _open_at(table: pa.Table, t: datetime) -> set[int]:
    """The flags open at ``t``, by norn's rule, from the read's two times."""
    return {
        r["flag_id"]
        for r in table.to_pylist()
        if r["detected_at"] <= t and (r["resolved_at"] is None or r["resolved_at"] > t)
    }


@pytest.fixture()
def two(db):
    return _security(db, "DQA"), _security(db, "DQB")


def test_open_resolved_and_resolved_later_flags_are_all_returned(db, two):
    a, _ = two
    detected = datetime(2024, 3, 1, 21, tzinfo=UTC)
    open_ = _flag(db, a, date(2024, 2, 28), detected=detected)
    early = _flag(
        db,
        a,
        date(2024, 2, 27),
        detected=detected,
        resolved=datetime(2024, 3, 5, tzinfo=UTC),
    )
    later = _flag(
        db,
        a,
        date(2024, 2, 26),
        detected=detected,
        resolved=datetime(2024, 6, 1, tzinfo=UTC),
    )
    after = _flag(db, a, date(2024, 2, 23), detected=datetime(2024, 4, 2, tzinfo=UTC))
    table, lineage = ds_db.panel_dq_flags(
        dsn=DSN, start_date="2024-02-01", end_date="2024-02-29"
    )
    assert table.column_names == [
        "flag_id",
        "security_id",
        "trade_date",
        "check_name",
        "severity",
        "detected_at",
        "resolved_at",
    ]
    assert table.schema.field("detected_at").type == pa.timestamp("us", tz="UTC")
    assert table.schema.field("trade_date").type == pa.date32()
    assert set(table.column("flag_id").to_pylist()) == {open_, early, later, after}
    # Sorted by security, then bar.
    assert table.column("trade_date").to_pylist() == sorted(
        table.column("trade_date").to_pylist()
    )
    # A reader on 2024-04-01 sees what was open then, and nothing it could not
    # have known: the flag resolved on 2024-06-01 is open, the one detected on
    # 2024-04-02 is not yet.
    t = datetime(2024, 4, 1, 21, tzinfo=UTC)
    assert _open_at(table, t) == {open_, later}
    assert _open_at(table, datetime(2024, 7, 1, tzinfo=UTC)) == {open_, after}

    assert lineage["read"] == "panel_dq_flags"
    assert lineage["relations"] == ["mart.fn_dq_flags_panel", "mart.v_dq_flag_bar"]
    [source] = lineage["sources"]
    assert source["relation"] == "ops.data_quality_flag"
    assert (source["rows"], source["max_flag_id"]) == (
        4,
        max(open_, early, later, after),
    )
    assert source["latest_loaded_at"] == "2024-06-01T00:00:00+00:00"
    assert lineage["args"]["min_severity"] == "error"
    _valid_lineage(lineage)


def test_only_flags_on_a_bar_in_the_range_are_read(db, two):
    a, _ = two
    inside = _flag(db, a, date(2024, 2, 5))
    price = _flag(db, a, date(2024, 2, 6), check="price_non_positive_price", key="date")
    _flag(db, a, date(2024, 1, 31))  # before the range
    _flag(db, a, date(2024, 3, 1))  # after it
    _flag(db, a, date(2024, 2, 7), check="stale", key="last_date")
    _flag(db, a, date(2024, 2, 8), table="core.adjustment_factor", key="ex_date")
    _flag(db, None, date(2024, 2, 9), check="dorq_cohort_gap")  # no security
    # Keys that are not a calendar date are left out, never an error: neither the
    # read nor the insert (the index's expression) fails on them.
    _flag(db, a, "2024-02-30")
    _flag(db, a, "Feb 10 2024")
    table, _ = ds_db.panel_dq_flags(
        dsn=DSN, start_date=date(2024, 2, 1), end_date=date(2024, 2, 29)
    )
    rows = {r["flag_id"]: r for r in table.to_pylist()}
    assert set(rows) == {inside, price}
    assert rows[price]["trade_date"] == date(2024, 2, 6)
    assert rows[price]["check_name"] == "price_non_positive_price"


def test_a_repeated_price_flag_is_one_row_each(db, two):
    a, _ = two
    ids = [
        _flag(db, a, date(2024, 2, 6), check="price_cross_field_violation", key="date")
        for _ in range(3)
    ]
    table, _ = ds_db.panel_dq_flags(
        dsn=DSN, start_date="2024-02-06", end_date="2024-02-06"
    )
    assert table.column("flag_id").to_pylist() == ids


def test_severity_and_security_filters(db, two):
    a, b = two
    day = date(2024, 2, 5)
    error_a = _flag(db, a, day, severity="error")
    warn_a = _flag(db, a, day, check="gap", severity="warn")
    info_b = _flag(db, b, day, check="gap", severity="info")
    error_b = _flag(db, b, day, severity="error")

    def ids(**kwargs):
        table, _ = ds_db.panel_dq_flags(dsn=DSN, start_date=day, end_date=day, **kwargs)
        return set(table.column("flag_id").to_pylist())

    assert ids() == {error_a, error_b}
    assert ids(min_severity="warn") == {error_a, warn_a, error_b}
    assert ids(min_severity="info") == {error_a, warn_a, info_b, error_b}
    assert ids(security_ids=[b], min_severity="info") == {info_b, error_b}
    assert ids(security_ids=[a, b]) == {error_a, error_b}
    with pytest.raises(DataSourceError, match="min_severity"):
        ids(min_severity="fatal")
    with pytest.raises(DataSourceError, match="empty"):
        ids(security_ids=[])
    with pytest.raises(DataSourceError, match="precedes"):
        ds_db.panel_dq_flags(dsn=DSN, start_date="2024-02-02", end_date="2024-02-01")


def test_an_empty_range_is_an_empty_table_with_its_columns(db, two):
    table, lineage = ds_db.panel_dq_flags(
        dsn=DSN, start_date="1990-01-01", end_date="1990-12-31"
    )
    assert table.num_rows == 0 and len(table.column_names) == 7
    assert lineage["sources"][0]["rows"] == 0
    assert lineage["sources"][0]["latest_loaded_at"] is None


def test_the_command_writes_the_read_and_its_lineage(db, two, tmp_path):
    a, _ = two
    _flag(db, a, date(2024, 2, 5))
    _flag(db, a, date(2024, 2, 5), check="gap", severity="warn")
    runner = CliRunner(env={"FAFNIR_DSN": DSN})
    out = runner.invoke(
        duk_main,
        [
            "panel",
            "dq-flags",
            "-s",
            "2024-02-01",
            "-e",
            "2024-02-29",
            "--min-severity",
            "warn",
            "-o",
            str(tmp_path),
        ],
    )
    assert out.exit_code == 0, out.output
    import pyarrow.parquet as pq

    assert pq.read_table(tmp_path / "dq-flags.parquet").num_rows == 2
    lineage = json.loads((tmp_path / "dq-flags.lineage.json").read_text())
    assert lineage["args"]["min_severity"] == "warn"
    refused = runner.invoke(
        duk_main,
        [
            "panel",
            "bars",
            "-s",
            "2024-02-01",
            "-e",
            "2024-02-29",
            "--min-severity",
            "warn",
            "--json",
        ],
    )
    assert refused.exit_code == 2 and "--min-severity is for panel dq-flags" in (
        refused.output
    )


def test_the_read_is_registered_for_both_transports():
    assert panels.PANELS["dq-flags"] is ds_db.panel_dq_flags
    assert "panel_dq_flags" in ds_db.SERVED_READS
