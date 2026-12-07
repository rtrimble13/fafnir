"""The Treasury regression test (ADR 0031 §1; #333; the indicators test strategy).

The operation's guardrail: the Treasury and risk-free reads stay unchanged, byte
for byte. `mart.fn_risk_free` feeds fu's factor model, and the indicator registry
(migration 0057) sits beside the tables it reads. So every Treasury read, `duk yc
-S db`, and the SQL of the three rate DQ checks are captured as bytes:

1. with 0057, 0058 (the indicator reads, EI-4) and 0060 (NBER's stated turns)
   rolled back;
2. with 0057 applied, then with 0058 too, then with 0060 too;
3. with all applied and the registry holding indicator series, vintages, landed
   documents and NBER turns of both bases, including a daily series in percent
   whose values would trip the rate checks if any indicator row could reach them.

The three must be identical. The rates are SYNTHETIC, as are the indicator rows.
"""

from __future__ import annotations

import psycopg
import pytest
from click.testing import CliRunner

from duk.cli import main as duk_main
from fafnir.db import migrate as m
from fafnir.dq import checks

pytestmark = pytest.mark.integration

RATES = {  # synthetic, percent per annum
    "DTB3": [("2024-01-02", "5.22"), ("2024-01-03", "5.24"), ("2024-01-05", "5.30")],
    "DGS3MO": [("2024-01-02", "5.46"), ("2024-01-03", "5.48"), ("2024-01-04", "5.47")],
    "DGS10": [
        ("2024-01-02", "3.95"),
        ("2024-01-03", "3.91"),
        ("2024-01-04", "3.99"),
        # A jump the out-of-range check flags, so its output is not empty.
        ("2024-01-05", "9.99"),
    ],
}
# A revision of the 2nd's ten-year, a week later.
REVISION = ("DGS10", "2024-01-02", "3.96", "2024-01-09")

READS = {
    "mart.v_treasury_rate": "SELECT * FROM mart.v_treasury_rate "
    "ORDER BY series_code, obs_date",
    "mart.v_treasury_rate_vintage": "SELECT * FROM mart.v_treasury_rate_vintage "
    "ORDER BY series_code, obs_date, vintage_date",
    "mart.v_treasury_rate_state": "SELECT * FROM mart.v_treasury_rate_state "
    "ORDER BY series_code",
    "mart.fn_treasury_rate_as_of": "SELECT * FROM mart.fn_treasury_rate_as_of("
    "'2024-01-05') ORDER BY series_code, obs_date",
    "mart.fn_treasury_rate_as_of (after the revision)": "SELECT * FROM "
    "mart.fn_treasury_rate_as_of('2024-01-31') ORDER BY series_code, obs_date",
    "mart.fn_risk_free": "SELECT * FROM mart.fn_risk_free('2024-01-02', "
    "'2024-01-31') ORDER BY trade_date",
    # ORDER BY the record key itself: "3::text" was a constant, not column 3, so
    # these rows came back in no stated order and the comparison could flake.
    "rate_gap": f"SELECT * FROM ({checks.detect_rate_gap()}) q "
    'ORDER BY record_key::text COLLATE "C"',
    "rate_out_of_range": f"SELECT * FROM ({checks.detect_rate_out_of_range()}) q "
    'ORDER BY record_key::text COLLATE "C"',
    "rate_stale": f"SELECT * FROM ({checks.detect_rate_stale()}) q "
    'ORDER BY record_key::text COLLATE "C"',
}


def _observe(db):
    run_id = db.fetchval(
        "INSERT INTO ops.ingestion_run (source, endpoint, status, started_at, "
        "finished_at) VALUES ('fred', 'rates', 'success', '2024-01-10 03:00+00', "
        "'2024-01-10 03:01+00') RETURNING ingestion_run_id"
    )
    rows = [
        (code, obs, value, None)
        for code, obs_rows in RATES.items()
        for obs, value in obs_rows
    ] + [REVISION]
    for code, obs, value, vintage in rows:
        db.execute(
            "INSERT INTO core.economic_observation (series_id, obs_date, vintage_date, "
            "vintage_source, value, source, ingestion_run_id, loaded_at) "
            "SELECT series_id, %s, coalesce(%s::date, %s::date + 1), "
            "CASE WHEN %s::date IS NULL THEN 'estimated' ELSE 'observed' END, %s, "
            "'fred', %s, '2024-01-10 03:00:30+00' "
            "FROM core.economic_series WHERE series_code = %s",
            (obs, vintage, obs, vintage, value, run_id, code),
        )


def _indicators(db):
    """A registry with rows in every indicator table a rate read could touch."""
    run_id = db.fetchval(
        "INSERT INTO ops.ingestion_run (source, endpoint, status) "
        "VALUES ('fred', 'indicators', 'success') RETURNING ingestion_run_id"
    )
    for code, frequency in (("TESTD1", "D"), ("TESTM1", "M")):
        sid = db.fetchval(
            "INSERT INTO core.indicator_series (code, source, source_code, title, "
            "units, frequency, geography, tier, licence, lag_rule_days, bound_low, "
            "bound_high) VALUES (%s, 'fred', %s, 'Synthetic', 'Percent', %s, 'US', "
            "'core', 'public', 7, -100, 100) RETURNING indicator_id",
            (code, code, frequency),
        )
        landing = db.fetchval(
            "INSERT INTO landing.economic_payload (source, contract, contract_version, "
            "dismal_version, indicator_id, subject, payload, payload_sha256, bytes, "
            "ingestion_run_id) VALUES ('fred', 'dismal.fred.vintages', 1, '0.2.0', "
            "%s, %s, '{}', %s, 2, %s) RETURNING landing_id",
            (sid, code, "1" * 64, run_id),
        )
        # Values a rate check would flag (above 25, a big daily move), on dates
        # inside the rates' span.
        for obs, value in (("2024-01-02", "42.0"), ("2024-01-03", "0.5")):
            db.execute(
                "INSERT INTO core.indicator_vintage (indicator_id, obs_date, "
                "period_end, realtime_start, value_text, value, vintage_source, "
                "available_on, landing_id, ingestion_run_id) VALUES "
                "(%s, %s, %s, %s, %s, %s, 'alfred', %s, %s, %s)",
                (sid, obs, obs, obs, value, value, obs, landing, run_id),
            )
    # NBER turns of both bases (0060), dated inside the rates' span.
    for month, kind, known_from, basis in (
        ("1975-03-01", "trough", "2024-01-03", "stated"),
        ("2023-10-01", "peak", "2024-01-04", "announced"),
    ):
        db.execute(
            "INSERT INTO core.nber_turn_announcement (turn_month, turn_type, "
            "announced_on, basis, source_ref, source_commit) VALUES "
            "(%s, %s, %s, %s, 'https://www.nber.org/synthetic', %s)",
            (month, kind, known_from, basis, "e" * 40),
        )


def _copy(conn, sql: str) -> bytes:
    out = bytearray()
    with conn.cursor() as cur:
        with cur.copy(f"COPY ({sql}) TO STDOUT") as copy:
            for chunk in copy:
                out += chunk
    return bytes(out)


def _snapshot(dsn: str) -> dict[str, bytes]:
    with psycopg.connect(dsn) as conn:
        got = {name: _copy(conn, sql) for name, sql in READS.items()}
    for name, args in {
        "duk yc -S db": ["-s", "2024-01-02", "-e", "2024-01-05", "--csv"],
        "duk yc -S db --as-of": [
            "-s",
            "2024-01-02",
            "-e",
            "2024-01-05",
            "--as-of",
            "2024-01-05",
            "--csv",
        ],
    }.items():
        result = CliRunner().invoke(
            duk_main,
            ["-S", "db", "yc", *args],
            env={"FAFNIR_DSN": dsn, "FMP_API_KEY": ""},
        )
        assert result.exit_code == 0, result.output
        got[name] = result.stdout_bytes + b"\0" + result.stderr_bytes
    return got


def _version(name: str) -> str:
    """A migration's number, found by its name: the indicator migrations may be
    renumbered when another lands first (0056's duplicate, PR #385)."""
    found = [mig.version for mig in m.discover_migrations() if mig.name == name]
    assert len(found) == 1, (name, found)
    return found[0]


def test_treasury_reads_are_byte_identical_before_and_after_0057(indicator_db):
    """The registry (0057), the indicator reads (0058, EI-4) and NBER's stated
    turns (0060): none changes a Treasury read, applied or rolled back, with or
    without indicator rows."""
    dsn = indicator_db.dsn
    registry, reads = _version("indicators"), _version("indicator_mart")
    stated = _version("nber_stated_turns")
    since = [mig.version for mig in m.discover_migrations() if mig.version >= registry]
    _observe(indicator_db)

    assert m.rollback(dsn, steps=len(since)) == since[::-1]
    before = _snapshot(dsn)
    assert m.migrate(dsn, target=registry) == [registry]
    after = _snapshot(dsn)
    assert m.migrate(dsn, target=reads)[-1] == reads
    after_reads = _snapshot(dsn)
    assert m.migrate(dsn, target=stated)[-1] == stated
    after_stated = _snapshot(dsn)
    m.migrate(dsn)
    _indicators(indicator_db)
    with_indicators = _snapshot(dsn)

    # The fixture is not vacuous: every read returned something to compare.
    assert all(before.values()), [k for k, v in before.items() if not v]
    assert after == before
    assert after_reads == before
    assert after_stated == before
    assert with_indicators == before


def test_no_rate_check_or_treasury_read_names_an_indicator_table():
    """The other half: nothing on the Treasury path even mentions the registry, so
    a later change to it cannot widen what the rate reads see by accident."""
    for name, sql in READS.items():
        assert "indicator" not in sql and "economic_payload" not in sql, name
