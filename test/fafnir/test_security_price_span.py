"""core.security_price_span, kept by triggers on core.daily_price (0072, #473).

mart.v_security_lifecycle used to probe core.daily_price for each security's first
and last trade date: a Merge Append over every yearly partition's index, twice a
security, which was most of fu's universe read on a cold cache. It now reads the
stored span, so the span must be exactly what the probes returned after every kind
of write the warehouse makes: a load, an upsert of a bar's values, a delete (of an
end bar, of a middle bar, of every bar), a shift of a bar's date, a merge that moves
bars to another security, and a TRUNCATE. What no trigger sees, `fafnir db
price-span` finds and `--repair` mends.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from fafnir.db import maintenance
from fafnir.db import repository as repo

pytestmark = pytest.mark.integration

D = dt.date


def _security(db, symbol):
    repo.ensure_exchange(db, "NASDAQ", "Nasdaq", "US")
    sid = repo.upsert_security(
        db,
        primary_symbol=symbol,
        company_name=f"{symbol} Inc",
        asset_type="equity",
        exchange_code="NASDAQ",
    )
    repo.upsert_symbol_xref(db, security_id=sid, symbol=symbol)
    return sid


def _bars(db, sid, days, close="10"):
    repo.upsert_daily_prices(
        db,
        [
            {
                "security_id": sid,
                "trade_date": d,
                "open": Decimal(close),
                "high": Decimal(close),
                "low": Decimal(close),
                "close": Decimal(close),
                "volume": 1000,
            }
            for d in days
        ],
    )


def _span(db, sid):
    row = db.fetchone(
        "SELECT first_trade_date, last_trade_date FROM core.security_price_span "
        "WHERE security_id = %s",
        (sid,),
    )
    return None if row is None else (row["first_trade_date"], row["last_trade_date"])


def _probes(db, sid):
    """What 0034's view computed: a min and a max over the bars."""
    row = db.fetchone(
        "SELECT min(trade_date) AS f, max(trade_date) AS l FROM core.daily_price "
        "WHERE security_id = %s",
        (sid,),
    )
    return None if row["f"] is None else (row["f"], row["l"])


DAYS = [D(2024, 1, 2), D(2024, 1, 3), D(2024, 1, 4), D(2024, 1, 5)]


def test_a_load_writes_the_span_and_a_later_one_widens_it(db):
    sid = _security(db, "SPAN")
    assert _span(db, sid) is None
    _bars(db, sid, DAYS[1:3])
    assert _span(db, sid) == (DAYS[1], DAYS[2])
    _bars(db, sid, [DAYS[3]])
    _bars(db, sid, [DAYS[0]])
    assert _span(db, sid) == (DAYS[0], DAYS[3]) == _probes(db, sid)


def test_an_upsert_of_a_bars_values_leaves_the_span(db):
    sid = _security(db, "VALS")
    _bars(db, sid, DAYS)
    _bars(db, sid, [DAYS[0], DAYS[3]], close="11")  # the ends, new values
    assert db.fetchval(
        "SELECT close FROM core.daily_price WHERE security_id = %s AND trade_date = %s",
        (sid, DAYS[3]),
    ) == Decimal("11")
    assert _span(db, sid) == (DAYS[0], DAYS[3])


def test_a_delete_of_an_end_bar_narrows_the_span_and_of_every_bar_removes_it(db):
    sid = _security(db, "DEL")
    _bars(db, sid, DAYS)
    db.execute(
        "DELETE FROM core.daily_price WHERE security_id = %s AND trade_date = %s",
        (sid, DAYS[1]),
    )
    assert _span(db, sid) == (DAYS[0], DAYS[3])  # a middle bar: no change
    db.execute(
        "DELETE FROM core.daily_price WHERE security_id = %s AND trade_date = ANY(%s)",
        (sid, [DAYS[0], DAYS[3]]),
    )
    assert _span(db, sid) == (DAYS[2], DAYS[2]) == _probes(db, sid)
    db.execute("DELETE FROM core.daily_price WHERE security_id = %s", (sid,))
    assert _span(db, sid) is None


def test_a_shift_of_a_bars_date_moves_the_span(db):
    sid = _security(db, "SHIFT")
    _bars(db, sid, DAYS[:2])
    db.execute(
        "UPDATE core.daily_price SET trade_date = %s "
        "WHERE security_id = %s AND trade_date = %s",
        (D(2023, 12, 29), sid, DAYS[1]),  # across a year: another partition
    )
    assert _span(db, sid) == (D(2023, 12, 29), DAYS[0]) == _probes(db, sid)


def test_a_merge_that_moves_the_bars_moves_the_span(db):
    old, survivor = _security(db, "OLDCO"), _security(db, "NEWCO")
    _bars(db, old, DAYS[:2])
    _bars(db, survivor, DAYS[2:])
    db.execute(
        "UPDATE core.daily_price SET security_id = %s WHERE security_id = %s",
        (survivor, old),
    )
    assert _span(db, old) is None
    assert _span(db, survivor) == (DAYS[0], DAYS[3]) == _probes(db, survivor)


def test_a_truncate_empties_the_span(db):
    sid = _security(db, "TRUNC")
    _bars(db, sid, DAYS)
    db.execute("TRUNCATE core.daily_price")
    assert _span(db, sid) is None


def test_the_lifecycle_view_gives_what_the_probes_gave(db):
    a, b, none = _security(db, "AAA"), _security(db, "BBB"), _security(db, "NOBAR")
    _bars(db, a, DAYS)
    _bars(db, b, DAYS[1:2])
    rows = {
        r["security_id"]: (r["first_trade_date"], r["last_trade_date"])
        for r in db.fetchall(
            "SELECT security_id, first_trade_date, last_trade_date "
            "FROM mart.v_security_lifecycle WHERE security_id = ANY(%s)",
            ([a, b, none],),
        )
    }
    assert rows == {a: _probes(db, a), b: _probes(db, b), none: (None, None)}


def test_drift_is_found_and_repaired(db):
    a, b, c = _security(db, "DRA"), _security(db, "DRB"), _security(db, "DRC")
    _bars(db, a, DAYS)
    _bars(db, b, DAYS)
    _bars(db, c, DAYS)
    assert maintenance.price_span_drift(db) == []
    # What a TRUNCATE or DETACH of one partition would leave: rows the bars no
    # longer support, and rows missing.
    db.execute(
        "ALTER TABLE core.daily_price DISABLE TRIGGER tr_daily_price_span_delete"
    )
    try:
        db.execute("DELETE FROM core.daily_price WHERE security_id = %s", (c,))
        db.execute(
            "DELETE FROM core.daily_price WHERE security_id = %s AND trade_date = %s",
            (b, DAYS[3]),
        )
    finally:
        db.execute(
            "ALTER TABLE core.daily_price ENABLE TRIGGER tr_daily_price_span_delete"
        )
    db.execute("DELETE FROM core.security_price_span WHERE security_id = %s", (a,))
    drift = {r["security_id"]: r for r in maintenance.price_span_drift(db)}
    assert set(drift) == {a, b, c}
    assert drift[a]["span_first"] is None and drift[a]["bars_first"] == DAYS[0]
    assert drift[b]["span_last"] == DAYS[3] and drift[b]["bars_last"] == DAYS[2]
    assert drift[c]["bars_first"] is None
    assert maintenance.repair_price_span(db, list(drift)) == 3
    assert maintenance.price_span_drift(db) == []
    assert (_span(db, a), _span(db, b), _span(db, c)) == (
        (DAYS[0], DAYS[3]),
        (DAYS[0], DAYS[2]),
        None,
    )


def test_the_command_fails_on_drift_and_repairs_it(db, tmp_path, monkeypatch):
    from click.testing import CliRunner

    from fafnir import cli

    sid = _security(db, "CLI")
    _bars(db, sid, DAYS)
    monkeypatch.setenv("FAFNIR_DSN", db.dsn)
    rc = tmp_path / "fafnirrc"
    rc.write_text("")
    run = CliRunner().invoke(cli.main, ["--config", str(rc), "db", "price-span"])
    assert run.exit_code == 0, run.output
    assert "agrees with the bars" in run.output

    db.execute(
        "UPDATE core.security_price_span SET last_trade_date = %s WHERE security_id = %s",
        (DAYS[1], sid),
    )
    run = CliRunner().invoke(cli.main, ["--config", str(rc), "db", "price-span"])
    assert run.exit_code == 1
    assert (
        f"security {sid}: bars {DAYS[0]}..{DAYS[3]}, span {DAYS[0]}..{DAYS[1]}"
        in run.output
    )
    run = CliRunner().invoke(
        cli.main, ["--config", str(rc), "db", "price-span", "--repair"]
    )
    assert run.exit_code == 0, run.output
    assert "repaired for 1 security(ies)" in run.output
    assert _span(db, sid) == (DAYS[0], DAYS[3])


def test_the_migration_builds_the_span_from_the_bars_already_held(db):
    """On the host the bars are there before the table is: 0072 builds it under
    its lock. Run its down and up again over bars written meanwhile."""
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[2] / "sql" / "migrations"
    a, b = _security(db, "PRE1"), _security(db, "PRE2")
    _bars(db, a, DAYS)
    db.execute_script((migrations / "0072_security_price_span.down.sql").read_text())
    _bars(db, b, [D(1999, 3, 1), D(2024, 1, 2)])  # no trigger: not yet built
    db.execute_script((migrations / "0072_security_price_span.up.sql").read_text())
    assert _span(db, a) == (DAYS[0], DAYS[3])
    assert _span(db, b) == (D(1999, 3, 1), D(2024, 1, 2))
    assert maintenance.price_span_drift(db) == []
