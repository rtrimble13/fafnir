"""panel_filings and the attribute snapshot (ADR 0030, migration 0054).

Each test is a way fu's estimation universe could be handed a plausible wrong
answer: a filing it could not have known yet, a filing put on the wrong security or
left off one that shares the CIK, columns that are not fu's contract; a snapshot
that rewrites history, records a non-change, or claims a state before it began.

Every row is synthetic.
"""

from __future__ import annotations

import json
import os
import types
from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from duk.cli import main as duk_main
from duk.datasource import db as ds_db
from duk.datasource import panels
from duk.datasource.base import ApiAddress, DataSourceError
from fafnir import cli as fafnir_cli
from fafnir.db import repository as repo
from fafnir.dq import checks
from fafnir.ingest import attribute_snapshot as snap

pytestmark = pytest.mark.integration

DSN = os.environ.get("FAFNIR_TEST_DSN", "")
D = date
SCHEMA = Path(__file__).parents[2] / "doc" / "schemas" / "factor-manifest.schema.json"


def _run(db) -> int:
    return db.fetchone(
        "INSERT INTO ops.ingestion_run (endpoint, status) VALUES ('test', 'success') "
        "RETURNING ingestion_run_id"
    )["ingestion_run_id"]


def _security(db, symbol, *, cik=None, vendor_cik=None, category=None, bar=None):
    repo.ensure_exchange(db, "NYSE", "NYSE", "US")
    sid = repo.upsert_security(
        db,
        primary_symbol=symbol,
        company_name=f"{symbol} Corp",
        asset_type="equity",
        exchange_code="NYSE",
        cik=cik,
    )
    if vendor_cik is not None or category is not None:
        key = f"8{sid:05d}"
        db.execute(
            "INSERT INTO core.vendor_security (vendor, vendor_table, vendor_key, "
            "ticker, name, category, exchange, is_delisted, cik) VALUES ('sharadar', "
            "'stocks', %s, %s, 'X', %s, 'NYSE', false, %s)",
            (key, symbol, category, vendor_cik),
        )
        db.execute(
            "INSERT INTO core.security_vendor_xref (security_id, vendor, vendor_key, "
            "valid_from, match_method, created_by) VALUES (%s, 'sharadar', %s, "
            "'1990-01-01', 'manual', 'test')",
            (sid, key),
        )
    if bar is not None:
        db.execute(
            "INSERT INTO core.daily_price (security_id, trade_date, open, high, low, "
            "close, volume, source) VALUES (%s, %s, 1, 1, 1, 1, 100, 'sharadar')",
            (sid, bar),
        )
    return sid


def _header(db, cik, accession, form, filed, run=None):
    db.execute(
        "INSERT INTO landing.edgar_filing_header (cik, accession_no, form_type, "
        "filing_date, sic_code, header_layout, ingestion_run_id) "
        "VALUES (%s, %s, %s, %s, '3571', 'bracketed', %s)",
        (cik, accession, form, filed, run),
    )


def _valid_lineage(lineage):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA.read_text())
    block = {**schema["$defs"]["lineage_block"], "$defs": schema["$defs"]}
    jsonschema.Draft202012Validator(block).validate(lineage)


# ---------------------------------------------------------------------------
# panel_filings
# ---------------------------------------------------------------------------
@pytest.fixture()
def issuer(db):
    """Two classes of one issuer sharing a CIK (the master's for one, Sharadar's
    for the other), with 10-Ks before and inside 2024 and one filed after it; and
    an unrelated security with a bar and no CIK."""
    cik = "0000777001"
    a = _security(db, "ZZFA", cik="777001", bar=D(2024, 6, 3))
    b = _security(db, "ZZFB", vendor_cik="777001", bar=D(2024, 6, 3))
    none = _security(db, "ZZFN", bar=D(2024, 6, 3))
    early, late = _run(db), _run(db)
    _header(db, cik, "0000777001-22-000001", "10-K", D(2022, 3, 1), early)
    _header(db, cik, "0000777001-24-000002", "20-F", D(2024, 3, 1), late)
    _header(db, cik, "0000777001-24-000003", "10-Q/A", D(2024, 3, 1), late)
    # Filed after the range's end: a reader cutting at 2024-12-31 cannot know it.
    _header(db, cik, "0000777001-25-000004", "10-K", D(2025, 2, 1), _run(db))
    return {"a": a, "b": b, "none": none, "early": early, "late": late}


def test_filings_are_fus_contract(db, issuer):
    panel = panels.panel_filings(
        dsn=DSN, start_date="2024-01-01", end_date="2024-12-31"
    )
    assert panel.table.schema == pa.schema(
        [
            ("security_id", pa.int64()),
            ("cik", pa.string()),
            ("filing_date", pa.date32()),
            ("form_type", pa.string()),
        ]
    )
    rows = [
        (r["security_id"], r["cik"], r["filing_date"], r["form_type"])
        for r in panel.table.to_pylist()
    ]
    a, b = issuer["a"], issuer["b"]
    expected = []
    for sid in sorted((a, b)):
        expected += [
            # Filed before the range: the status in force when it begins.
            (sid, "0000777001", D(2022, 3, 1), "10-K"),
            # Same day: ordered by form type.
            (sid, "0000777001", D(2024, 3, 1), "10-Q/A"),
            (sid, "0000777001", D(2024, 3, 1), "20-F"),
        ]
    assert rows == expected  # no 2025 filing, nothing for the CIK-less security


def test_filings_for_named_securities_and_their_lineage(db, issuer):
    panel = panels.panel_filings(
        dsn=DSN,
        start_date="2024-01-01",
        end_date="2024-12-31",
        security_ids=[issuer["b"], issuer["none"]],
    )
    assert {r["security_id"] for r in panel.table.to_pylist()} == {issuer["b"]}
    lineage = panel.lineage
    assert lineage["read"] == "panel_filings"
    (headers,) = lineage["sources"]
    assert headers["relation"] == "landing.edgar_filing_header"
    # The highest run among the rows returned, not the 2025 header's later run.
    assert headers["max_ingestion_run_id"] == issuer["late"]
    assert headers["rows"] == 3
    _valid_lineage(lineage)


def test_a_header_filed_after_the_end_is_absent(db, issuer):
    for end in ("2024-02-29", "2024-03-01"):
        forms = {
            r["form_type"]
            for r in panels.panel_filings(
                dsn=DSN,
                start_date="2024-01-01",
                end_date=end,
                security_ids=[issuer["a"]],
            ).table.to_pylist()
        }
        assert "10-K" in forms  # 2022's, in force when the range begins
        assert ("20-F" in forms) == (end == "2024-03-01")


def test_the_cik_view_follows_the_classification_loaders_rule(db, issuer):
    """One rule for a security's CIK: the classification loader's (ADR 0028)."""
    view = {
        r["security_id"]: r["cik"]
        for r in db.fetchall("SELECT security_id, cik FROM mart.v_security_cik")
    }
    loader = {r["security_id"]: r["cik"] for r in repo.classification_securities(db)}
    assert view == loader


# ---------------------------------------------------------------------------
# The attribute snapshot
# ---------------------------------------------------------------------------
def _rows(db, sid):
    return [
        (r["snapshot_date"], r["exchange_code"], r["vendor_category"])
        for r in db.fetchall(
            "SELECT * FROM core.security_attribute_snapshot WHERE security_id = %s "
            "ORDER BY snapshot_date",
            (sid,),
        )
    ]


@pytest.fixture()
def listed(db):
    db.execute("TRUNCATE core.security_attribute_snapshot")
    sid = _security(db, "ZZSN", vendor_cik="777002", category="Domestic Common Stock")
    db.commit()
    return sid


def test_the_snapshot_records_changes_only(db, listed):
    first = snap.take_snapshot(db, day=D(2026, 1, 5))
    assert first.first_rows >= 1 and first.rows_for_day >= 1
    snap.take_snapshot(db, day=D(2026, 1, 6))  # nothing changed: no row
    db.execute(
        "UPDATE core.security SET exchange_code = 'NASDAQ' WHERE security_id = %s",
        (listed,),
    )
    repo.ensure_exchange(db, "NASDAQ", "NASDAQ", "US")
    db.commit()
    changed = snap.take_snapshot(db, day=D(2026, 1, 7))
    assert changed.changed == 1
    assert _rows(db, listed) == [
        (D(2026, 1, 5), "NYSE", "Domestic Common Stock"),
        (D(2026, 1, 7), "NASDAQ", "Domestic Common Stock"),
    ]


def test_a_second_run_the_same_day_keeps_a_history_of_changes(db, listed):
    snap.take_snapshot(db, day=D(2026, 1, 5))
    db.execute(
        "UPDATE core.vendor_security SET category = 'Domestic Common Stock "
        "Primary Class' WHERE ticker = 'ZZSN'"
    )
    db.commit()
    snap.take_snapshot(db, day=D(2026, 1, 6))
    # Undone the same day, and the night runs again: no change is left recorded.
    db.execute(
        "UPDATE core.vendor_security SET category = 'Domestic Common Stock' "
        "WHERE ticker = 'ZZSN'"
    )
    db.commit()
    snap.take_snapshot(db, day=D(2026, 1, 6))
    assert _rows(db, listed) == [(D(2026, 1, 5), "NYSE", "Domestic Common Stock")]
    again = snap.take_snapshot(db, day=D(2026, 1, 6))
    assert again.changed == 0


def test_a_snapshot_is_never_written_behind_a_later_one(db, listed):
    snap.take_snapshot(db, day=D(2026, 1, 7))
    with pytest.raises(ValueError, match="already recorded"):
        snap.take_snapshot(db, day=D(2026, 1, 6))


def test_a_dry_run_writes_nothing_not_even_a_run(db, listed):
    runs = db.fetchval("SELECT count(*) FROM ops.ingestion_run")
    plan = snap.take_snapshot(db, day=D(2026, 1, 5), dry_run=True)
    assert plan.first_rows >= 1 and plan.rows_for_day is None
    assert db.fetchval("SELECT count(*) FROM core.security_attribute_snapshot") == 0
    assert db.fetchval("SELECT count(*) FROM ops.ingestion_run") == runs


def test_the_snapshot_holds_what_the_universe_read_calls_current(db, listed):
    """The five attributes are exactly panel_universe's *_current columns (fu's
    ESTU reads those), so a measured difference is a change, not a mismatch."""
    snap.take_snapshot(db, day=D(2026, 1, 5))
    held = db.fetchone(
        "SELECT * FROM core.security_attribute_snapshot WHERE security_id = %s",
        (listed,),
    )
    now = db.fetchone(
        "SELECT * FROM mart.v_security_universe WHERE security_id = %s", (listed,)
    )
    for column in ("exchange_code", "vendor_category", "trading_currency"):
        assert held[column] == now[f"{column}_current"], column
    assert (held["is_etf"], held["is_fund"]) == (
        now["is_etf_current"],
        now["is_fund_current"],
    )


def test_the_read_gives_the_state_in_force_and_each_change(db, listed):
    db.execute(
        "INSERT INTO core.daily_price (security_id, trade_date, open, high, low, "
        "close, volume, source) VALUES (%s, '2026-02-02', 1, 1, 1, 1, 100, 'sharadar')",
        (listed,),
    )
    snap.take_snapshot(db, day=D(2026, 1, 5))
    db.execute(
        "UPDATE core.security SET exchange_code = 'NASDAQ' WHERE security_id = %s",
        (listed,),
    )
    repo.ensure_exchange(db, "NASDAQ", "NASDAQ", "US")
    db.commit()
    snap.take_snapshot(db, day=D(2026, 2, 10))
    db.execute(
        "UPDATE core.security SET currency = 'CAD' WHERE security_id = %s", (listed,)
    )
    db.commit()
    snap.take_snapshot(db, day=D(2026, 4, 1))  # after the range: not returned
    panel = panels.panel_attribute_snapshots(
        dsn=DSN, start_date="2026-02-01", end_date="2026-03-31"
    )
    assert panel.table.column_names == [
        "security_id",
        "snapshot_date",
        "exchange_code",
        "vendor_category",
        "trading_currency",
        "is_etf",
        "is_fund",
    ]
    mine = [
        (r["snapshot_date"], r["exchange_code"], r["trading_currency"])
        for r in panel.table.to_pylist()
        if r["security_id"] == listed
    ]
    assert mine == [(D(2026, 2, 1), "NYSE", "USD"), (D(2026, 2, 10), "NASDAQ", "USD")]
    # Before the first snapshot nothing is known, and nothing is inferred.
    before = panels.panel_attribute_snapshots(
        dsn=DSN, start_date="2025-12-01", end_date="2025-12-31", security_ids=[listed]
    )
    assert before.table.num_rows == 0
    assert panel.lineage["read"] == "panel_attribute_snapshots"
    _valid_lineage(panel.lineage)


def test_the_stale_check_flags_a_snapshot_that_stopped(db, listed):
    assert checks.check_attribute_snapshot_stale(db) == 0  # never begun: not judged
    snap.take_snapshot(db, day=D(2026, 1, 5))
    assert checks.check_attribute_snapshot_stale(db) == 0  # it just ran
    db.execute(
        "UPDATE ops.ingestion_run SET started_at = now() - interval '9 days' "
        "WHERE endpoint = 'attribute-snapshot'"
    )
    db.commit()
    assert checks.check_attribute_snapshot_stale(db) == 1
    from fafnir.dq import recheck as rc

    db.execute(
        "UPDATE ops.ingestion_run SET started_at = now() WHERE endpoint = "
        "'attribute-snapshot'"
    )
    db.commit()
    assert rc.recheck(db, checks=["attribute_snapshot_stale"])[0].stale == 1


# ---------------------------------------------------------------------------
# The commands
# ---------------------------------------------------------------------------
def test_duk_panel_writes_both_reads(db, issuer, tmp_path):
    db.execute("TRUNCATE core.security_attribute_snapshot")
    repo.write_attribute_snapshot(db, D(2023, 1, 2), None)
    db.commit()
    runner = CliRunner()
    for name in ("filings", "attribute-snapshots"):
        done = runner.invoke(
            duk_main,
            [
                "panel",
                name,
                "-s",
                "2024-01-01",
                "-e",
                "2024-12-31",
                "-o",
                str(tmp_path),
            ],
            env={"FAFNIR_DSN": DSN},
        )
        assert done.exit_code == 0, done.output
        assert pq.read_table(tmp_path / f"{name}.parquet").num_rows > 0
        lineage = json.loads((tmp_path / f"{name}.lineage.json").read_text())
        assert lineage["read"] == (
            "panel_filings" if name == "filings" else "panel_attribute_snapshots"
        )


def test_fafnir_ingest_attribute_snapshot_reports_in_json(db, listed):
    done = CliRunner().invoke(
        fafnir_cli.ingest_attribute_snapshot,
        ["--date", "2026-01-05", "--dry-run", "--json"],
        obj={"config": types.SimpleNamespace(dsn=DSN)},
    )
    assert done.exit_code == 0, done.output
    out = json.loads(done.output)
    assert out["dry_run"] is True and out["snapshot_date"] == "2026-01-05"


def test_an_oversize_filings_request_over_the_api_is_refused():
    address = ApiAddress("https://fafnir.example.invalid", "ffn_not_a_key")
    with pytest.raises(DataSourceError, match="database connection"):
        ds_db.panel_filings(dsn=address, start_date="2024-01-01", end_date="2024-12-31")
