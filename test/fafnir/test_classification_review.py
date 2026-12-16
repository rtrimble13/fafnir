"""
`scripts/classification_review.sql`, the M0b review (needs FAFNIR_TEST_DSN and psql).

The owner signs off the classification history on this report, so every section is
run here through psql, as on the host, on a synthetic history whose answers are known:
coverage by count and by cap on a year-end, a code change and its cap on the day, the
headers with no code, the codes the published map leaves out, the hand-check sample's
EDGAR links, and an interval still resting on a form that was not public.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from fafnir.db import repository as repo
from fafnir.ingest import fundamentals_map as fm

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("psql") is None, reason="needs psql"),
]

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "classification_review.sql"
HASH = hashlib.sha256(b"synthetic").hexdigest()
MAP = "ff49-review-test"
YEAR_END = date(2024, 12, 31)  # in the migrated test calendar (2023-2024)
CHANGE = date(2024, 6, 3)


def _security(db, symbol, cik):
    repo.ensure_exchange(db, "NASDAQ", "NASDAQ", "US")
    sid = repo.upsert_security(
        db,
        primary_symbol=symbol,
        company_name=f"{symbol} Inc",
        exchange_code="NASDAQ",
        currency="USD",
        source="sharadar",
        cik=cik,
    )
    for statement, items in (
        ("income", {"revenue": 1}),
        ("balance_sheet", {"shares_outstanding": 100_000_000}),
    ):
        row = {
            "security_id": sid,
            "vendor_key": f"9{sid:05d}",
            "period_type": "annual",
            "fiscal_date": date(2023, 12, 31),
            "calendar_date": date(2023, 12, 31),
            "fiscal_year": 2023,
            "fiscal_period": "FY",
            "version_no": 1,
            "known_from": date(2024, 2, 1),
            "knowledge_source": "filed",
            "filing_date": date(2024, 2, 1),
            "reported_currency": "USD",
            "content_hash": HASH,
            **items,
        }
        cols = list(row)
        db.execute(
            f"INSERT INTO {fm.TABLES[statement]} ({', '.join(cols)}) "
            f"VALUES ({', '.join(['%s'] * len(cols))})",
            [row[c] for c in cols],
        )
    return sid


def _bar(db, sid, day, close):
    c = Decimal(str(close))
    repo.upsert_daily_prices(
        db,
        [
            {
                "security_id": sid,
                "trade_date": day,
                "open": c,
                "high": c,
                "low": c,
                "close": c,
                "volume": 1000,
            }
        ],
        source="sharadar",
    )


def _header(db, cik, acc, form, filed, code, layout="bracketed", text="TEXT"):
    db.execute(
        "INSERT INTO landing.edgar_filing_header (cik, accession_no, form_type, "
        "filing_date, sic_code, sic_description, header_layout) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (cik, acc, form, filed, code, text, layout),
    )


def _interval(db, sid, code, start, end, source, ref):
    db.execute(
        "INSERT INTO core.security_classification_history (security_id, scheme, code, "
        "valid_from, valid_to, knowledge_source, source, source_ref) "
        "VALUES (%s, 'sic', %s, %s, %s, %s, 'edgar', %s)",
        (sid, code, start, end, source, ref),
    )


@pytest.fixture
def history(db):
    a = _security(db, "AAA", "0000000101")
    b = _security(db, "BBB", "0000000102")
    c = _security(db, "CCC", "0000000103")
    d = _security(db, "DDD", "0000000104")
    # Caps on the year-end: 1, 2 and 3 billion; AAA is worth 0.5 billion on its change.
    for sid, close in ((a, 10), (b, 20), (c, 30)):
        _bar(db, sid, YEAR_END, close)
    _bar(db, a, date(2024, 5, 31), 5)  # the last bar before the change, a Monday

    _header(db, "0000000101", "0000000101-23-000001", "10-K", date(2023, 3, 1), "3571")
    _header(db, "0000000101", "0000000101-24-000002", "10-Q", CHANGE, "7372")
    _header(db, "0000000102", "0000000102-23-000001", "10-K", date(2023, 3, 1), "6022")
    _header(
        db, "0000000104", "0000000104-24-000001", "UPLOAD", date(2024, 1, 5), "1000"
    )
    # Headers with no code: one whose field text keeps it (the 2000 layout), one none.
    _header(
        db,
        "0000000105",
        "0000000105-00-000001",
        "10-Q",
        date(2000, 8, 1),
        None,
        text="STATE COMMERCIAL BANKS [6022",
    )
    _header(
        db,
        "0000000105",
        "0000000105-00-000002",
        "10-K",
        date(2000, 3, 1),
        None,
        layout="none",
        text=None,
    )

    _interval(
        db,
        a,
        "3571",
        date(2023, 1, 3),
        CHANGE.replace(day=2),
        "filed",
        "0000000101-23-000001",
    )
    _interval(db, a, "7372", CHANGE, None, "filed", "0000000101-24-000002")
    _interval(
        db, b, "6022", date(2023, 1, 3), None, "carried_back", "0000000102-23-000001"
    )
    _interval(db, d, "1000", date(2024, 1, 5), None, "filed", "0000000104-24-000001")

    db.execute(
        "INSERT INTO ref.industry_map_version (map_version, scheme, provenance, "
        "source_file, source_sha256, codes) VALUES (%s, 'sic', 'published', 'test', %s, 2)",
        (MAP, HASH),
    )
    for code, ff, name in (("3571", 35, "Hardw"), ("7372", 36, "Softw")):
        db.execute(
            "INSERT INTO ref.industry_map (map_version, scheme, code, ff49_code, ff49_name, "
            "model_industry) VALUES (%s, 'sic', %s, %s, %s, %s)",
            (MAP, code, ff, name, name),
        )
    yield
    # ref is kept between tests: take the map out again.
    db.execute("DELETE FROM ref.industry_map WHERE map_version = %s", (MAP,))
    db.execute("DELETE FROM ref.industry_map_version WHERE map_version = %s", (MAP,))


def _report(dsn, *extra):
    run = subprocess.run(
        ["psql", dsn, "-X", "-A", "-F", "|", *extra, "-f", str(SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assert "ERROR" not in run.stderr, run.stderr
    sections: dict[str, list[str]] = {}
    current = "head"
    for line in run.stdout.splitlines():
        if line.startswith(("== ", "-- ")):
            current = line
            sections[current] = []
        elif line.strip():
            sections.setdefault(current, []).append(line)
    return sections


def _rows(sections, starts):
    (key,) = [k for k in sections if k.startswith(starts)]
    header, *rows = sections[key]
    names = header.split("|")
    return [dict(zip(names, r.split("|"))) for r in rows]


def test_every_section_answers_from_the_history(migrated_dsn, history):
    s = _report(migrated_dsn)

    public = _rows(s, "-- intervals resting on a form not public")
    assert [(r["form_type"], r["intervals"]) for r in public] == [("UPLOAD", "1")]

    (y2024,) = [r for r in _rows(s, "== 1.") if r["year"] == "2024"]
    assert y2024["session"] == YEAR_END.isoformat()
    assert (
        y2024["securities"],
        y2024["filed"],
        y2024["carried_back"],
        y2024["none"],
    ) == (
        "3",
        "1",
        "1",
        "1",
    )
    assert y2024["cap_bn"] == "6"
    assert (
        y2024["pct_cap_filed"],
        y2024["pct_cap_carried_back"],
        y2024["pct_cap_none"],
    ) == (
        "16.67",
        "33.33",
        "50.00",
    )
    assert [r["symbol"] for r in _rows(s, "-- the 15 largest")] == ["CCC"]

    (changes,) = _rows(s, "== 2.")
    assert (changes["year"], changes["changes"], changes["across_ff49"]) == (
        "2024",
        "1",
        "1",
    )
    (largest,) = _rows(s, "-- the 50 largest")
    assert (largest["symbol"], largest["old"], largest["new"], largest["cap_bn"]) == (
        "AAA",
        "3571 Hardw",
        "7372 Softw",
        "0.5",
    )

    nocode = {(r["year"], r["header_layout"]): r for r in _rows(s, "== 3.")}
    assert nocode[("2000", "bracketed")]["code_in_text"] == "1"
    assert nocode[("2000", "none")]["code_in_text"] == "0"

    unmapped = {r["code"]: r for r in _rows(s, "== 4.")}
    assert set(unmapped) == {"6022", "1000"}
    assert unmapped["6022"]["symbols"] == "BBB"

    (sample,) = _rows(s, "== 5.")
    assert sample["symbol"] == "AAA" and sample["codes"] == "3571 -> 7372"
    assert sample["new_filing"] == (
        "https://www.sec.gov/Archives/edgar/data/101/000000010124000002/"
        "0000000101-24-000002-index.htm"
    )
    assert sample["old_filing"].endswith(
        "/000000010123000001/0000000101-23-000001-index.htm"
    )


def test_the_sample_is_fixed_by_its_seed(migrated_dsn, history):
    first = _report(migrated_dsn)
    again = _report(migrated_dsn)
    other = _report(migrated_dsn, "-v", "seed=second")
    pick = [k for k in first if k.startswith("== 5.")][0]
    assert first[pick] == again[pick]
    assert [k for k in other if k.startswith("== 5.")] == [
        "== 5. twenty changes to check by hand, seed second"
    ]
