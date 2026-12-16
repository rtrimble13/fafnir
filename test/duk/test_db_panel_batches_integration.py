"""The universe, filings and snapshot reads, a batch of securities at a time.

Those reads find the securities first and read the view for a batch of ids per
statement (fafnir#428). A batch boundary must change nothing: not a row, not the
order, not which securities are covered. Each test reads with the shipped batch
sizes and with batches of one and two, and asks for the same table. Every row is
synthetic.
"""

from __future__ import annotations

import os
from datetime import date
from test.duk.test_db_filings_and_snapshots_integration import (
    _header,
    _run,
    _security,
)

import pyarrow as pa
import pytest

from duk.datasource import panels
from fafnir.ingest import attribute_snapshot as snap

pytestmark = pytest.mark.integration

DSN = os.environ.get("FAFNIR_TEST_DSN", "")
D = date

READS = {
    "universe": (panels.panel_universe, "_UNIVERSE_BATCH"),
    "filings": (panels.panel_filings, "_FILINGS_BATCH"),
    "snapshots": (panels.panel_attribute_snapshots, "_SNAPSHOT_BATCH"),
}


@pytest.fixture()
def many(db):
    """Two classes of one issuer sharing a CIK, five more securities with a bar in
    June 2024, one whose only bar is in 2023, and snapshots before and inside the
    range."""
    db.execute("TRUNCATE core.security_attribute_snapshot")
    cik = "0000777101"
    a = _security(db, "ZZBA", cik="777101", bar=D(2024, 6, 3))
    b = _security(db, "ZZBB", vendor_cik="777101", bar=D(2024, 6, 3))
    others = [_security(db, f"ZZB{i}", bar=D(2024, 6, 3)) for i in range(5)]
    old = _security(db, "ZZBO", cik="777102", bar=D(2023, 6, 1))
    run = _run(db)
    _header(db, cik, "0000777101-22-000001", "10-K", D(2022, 3, 1), run)
    _header(db, cik, "0000777101-24-000001", "10-Q", D(2024, 3, 1), run)
    _header(db, cik, "0000777101-25-000001", "10-K", D(2025, 1, 2), run)
    _header(db, "0000777102", "0000777102-23-000001", "10-K", D(2023, 3, 1), run)
    db.commit()
    snap.take_snapshot(db, day=D(2024, 5, 1))
    db.execute(
        "UPDATE core.security SET currency = 'CAD' WHERE security_id = %s", (others[2],)
    )
    db.commit()
    snap.take_snapshot(db, day=D(2024, 6, 10))
    return {"a": a, "b": b, "others": others, "old": old}


def _snapshotted(db) -> set[int]:
    return {
        r["security_id"]
        for r in db.fetchall(
            "SELECT DISTINCT security_id FROM core.security_attribute_snapshot"
        )
    }


def _read(name, monkeypatch, batch=None, **kwargs):
    read, constant = READS[name]
    if batch is not None:
        monkeypatch.setattr(panels, constant, batch)
    return read(dsn=DSN, **kwargs).table


@pytest.mark.parametrize("name", sorted(READS))
@pytest.mark.parametrize("batch", [1, 2])
def test_a_batch_boundary_changes_nothing(db, many, monkeypatch, name, batch):
    whole = _read(name, monkeypatch, start_date="2024-06-01", end_date="2024-06-30")
    batched = _read(
        name, monkeypatch, batch, start_date="2024-06-01", end_date="2024-06-30"
    )
    assert batched.schema == whole.schema
    assert batched.to_pylist() == whole.to_pylist()  # the same rows, in the same order
    covered = {r["security_id"] for r in whole.to_pylist()}
    in_range = {many["a"], many["b"], *many["others"]}
    if name == "filings":
        assert covered == {many["a"], many["b"]}  # the only securities with a CIK
    elif name == "universe":
        assert covered == in_range  # never the security whose bar is in 2023
    else:
        assert covered == _snapshotted(db) & in_range


def test_more_securities_than_one_batch_are_all_read(db, many, monkeypatch):
    """Seven securities in batches of two: four statements, every security once."""
    calls = []
    real = panels._read

    def counting(conn, sql, params, columns):
        calls.append(list(params["batch"]))
        return real(conn, sql, params, columns)

    monkeypatch.setattr(panels, "_UNIVERSE_BATCH", 2)
    monkeypatch.setattr(panels, "_read", counting)
    table = panels.panel_universe(
        dsn=DSN, start_date="2024-06-01", end_date="2024-06-30"
    ).table
    ids = sorted([many["a"], many["b"], *many["others"]])
    assert calls == [ids[0:2], ids[2:4], ids[4:6], ids[6:7]]
    assert table["security_id"].to_pylist() == ids


def test_named_securities_keep_each_reads_rule(db, many, monkeypatch):
    """The universe reads a named security only if it has a bar in the range; the
    filings and the snapshot read the named securities whatever their bars."""
    named = [many["a"], many["old"]]
    universe = _read(
        "universe",
        monkeypatch,
        1,
        start_date="2024-06-01",
        end_date="2024-06-30",
        security_ids=named,
    )
    assert universe["security_id"].to_pylist() == [many["a"]]
    filings = _read(
        "filings",
        monkeypatch,
        1,
        start_date="2024-06-01",
        end_date="2024-06-30",
        security_ids=named,
    )
    assert sorted(set(filings["security_id"].to_pylist())) == sorted(named)
    snapshots = _read(
        "snapshots",
        monkeypatch,
        1,
        start_date="2024-06-01",
        end_date="2024-06-30",
        security_ids=named,
    )
    assert set(snapshots["security_id"].to_pylist()) == _snapshotted(db) & set(named)
    assert many["old"] in _snapshotted(db)  # so the line above reads it


@pytest.mark.parametrize("name", sorted(READS))
def test_a_range_without_bars_is_an_empty_table_with_the_columns(
    db, many, monkeypatch, name
):
    table = _read(name, monkeypatch, start_date="2020-01-01", end_date="2020-12-31")
    full = _read(name, monkeypatch, start_date="2024-06-01", end_date="2024-06-30")
    assert table.num_rows == 0
    assert table.schema == full.schema


def test_batches_go_in_id_order_without_repeats(monkeypatch):
    """No database: the ids are sorted and each read once, a batch at a time."""
    calls = []

    def recording(conn, sql, params, columns):
        calls.append(params["batch"])
        return pa.table({"security_id": pa.array(params["batch"], pa.int64())})

    monkeypatch.setattr(panels, "_read", recording)
    columns = [("security_id", pa.int64())]
    table = panels._read_by_ids(None, "sql", {}, [5, 3, 1, 2, 4, 3], columns, 2)
    assert calls == [[1, 2], [3, 4], [5]]
    assert table["security_id"].to_pylist() == [1, 2, 3, 4, 5]
    calls.clear()
    empty = panels._read_by_ids(None, "sql", {}, [], columns, 2)
    assert calls == [] and empty.num_rows == 0
    assert empty.schema == pa.schema(columns)
