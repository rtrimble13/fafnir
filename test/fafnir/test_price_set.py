"""`fafnir prices set` (#297): replace one wrong bar of a real session with values
read off a cited outside source.

The DE-05 bars audit (#270) found bars only this repair fits: DHR's 2012-08-01
carried the prior close flat, BRZX's sat at 17.80 on no volume while it traded at
16.38. Deleting one leaves a gap on a session that traded, and a re-fetch returns
the same bar. The tests: the edit and its record, that it survives the next load,
each refusal, the dry run, the factors, the label, and revoke restoring the vendor's
bar exactly.
"""

from __future__ import annotations

from decimal import Decimal
from test.fafnir.test_price_edits import _bars, _fails, _load, _mk, _run, _vbar

import pytest

from fafnir.db import repository as repo
from fafnir.dq import labels

pytestmark = pytest.mark.integration

# Mon 2024-06-03 .. Wed 06-05; Tuesday's bar is the prior close carried flat.
VENDOR = [
    _vbar("2024-06-03", 52.5, 53.0, 52.4, 52.81, volume=3_900_000),
    _vbar("2024-06-04", 52.81, 52.81, 52.81, 52.81, volume=4_012_300, vwap=52.81),
    _vbar("2024-06-05", 53.2, 53.6, 53.0, 53.4, volume=3_700_000),
]
SOURCE = "Yahoo chart v8 2024-06-04: O 53.11 H 53.32 L 52.71 C 53.10 V 4,012,300"


@pytest.fixture()
def cli_db(db, monkeypatch):
    monkeypatch.setenv("FAFNIR_DSN", db.dsn)
    return db


def _set(sid, *extra, date="2024-06-04", **values):
    bar = {
        "open": 53.11,
        "high": 53.32,
        "low": 52.71,
        "close": 53.10,
        "volume": 4012300,
        **values,
    }
    args = ["prices", "set", "--security-id", sid, "--date", date]
    for k, v in bar.items():
        if v is not None:
            args += [f"--{k}", v]
    return args + ["-m", SOURCE, *extra]


def test_set_replaces_the_bar_records_the_edit_and_survives_the_next_load(cli_db):
    db = cli_db
    sid = _mk(db, "DHR")
    _load(db, "DHR", VENDOR)
    vendor = _bars(db, sid)["2024-06-04"]

    out = _run(*_set(sid, "--yes", "--by", "tester"))
    assert out.exit_code == 0, out.output
    assert "Replaced the bar of 2024-06-04 as tester" in out.output

    bar = _bars(db, sid)["2024-06-04"]
    assert (bar["open"], bar["high"], bar["low"], bar["close"]) == (
        Decimal("53.11"),
        Decimal("53.32"),
        Decimal("52.71"),
        Decimal("53.10"),
    )
    assert bar["volume"] == 4012300 and bar["source"] == "operator"
    # The vendor's vwap described the vendor's bar: it is not carried over.
    assert bar["vwap"] is None
    overrides = repo.list_operator_overrides(db, security_id=sid)
    assert sorted(o["operation"] for o in overrides) == ["add", "delete"]
    delete = next(o for o in overrides if o["operation"] == "delete")
    assert delete["detail"]["transform"]["kind"] == "set"
    assert Decimal(delete["detail"]["row"]["close"]) == vendor["close"]
    assert delete["note"] == SOURCE and delete["reason"] == "data_error"

    # The vendor's copy of the date is set aside on the next load.
    stats = _load(db, "DHR", VENDOR)
    assert _bars(db, sid)["2024-06-04"]["close"] == Decimal("53.10")
    assert stats["suppressed"] == 1


def test_the_dry_run_shows_both_bars_and_the_joins_and_changes_nothing(cli_db):
    db = cli_db
    sid = _mk(db, "DHR")
    _load(db, "DHR", VENDOR)
    before = _bars(db, sid)

    out = _run(*_set(sid, "--dry-run"))
    assert out.exit_code == 0, out.output
    text = " ".join(out.output.split())
    assert "Stored 2024-06-04 (Tue) (fmp): O 52.81 H 52.81 L 52.81 C 52.81" in text
    assert "New 2024-06-04 (Tue) (operator): O 53.11 H 53.32 L 52.71 C 53.1" in text
    assert "From 2024-06-03 close 52.81: stored x1, new x1.005" in text
    assert "To 2024-06-05 close 53.4" in text
    assert "vwap 52.81 described the vendor's bar and is not kept" in text
    assert "Dry run: the bar would be replaced. Nothing changed." in text
    assert _bars(db, sid) == before
    assert repo.list_operator_overrides(db, security_id=sid) == []


@pytest.mark.parametrize(
    "date, values, refusal",
    [
        ("2024-06-06", {}, "No stored bar on 2024-06-06"),
        ("2024-06-04", {"high": 52.0}, "price loader's validation (cross_field"),
        ("2024-06-04", {"close": 0}, "price loader's validation"),
        ("2024-06-04", {"volume": -5}, "price loader's validation (negative_volume)"),
        (
            "2024-06-04",
            {"open": 52.81, "high": 52.81, "low": 52.81, "close": 52.81, "vwap": 52.81},
            "already stored with these values",
        ),
    ],
)
def test_set_refuses_and_writes_nothing(cli_db, date, values, refusal):
    db = cli_db
    sid = _mk(db, "DHR")
    _load(db, "DHR", VENDOR)
    before = _bars(db, sid)

    out = _fails(*_set(sid, "--yes", date=date, **values))

    assert out.exit_code != 0
    assert refusal in " ".join(out.output.split()), out.output
    assert "Nothing changed." in out.output
    assert _bars(db, sid) == before


def test_set_refuses_a_day_that_is_not_a_session(cli_db):
    db = cli_db
    sid = _mk(db, "DHR")
    # A Saturday bar stored before the non-session set-aside.
    repo.upsert_daily_prices(
        db,
        [
            {
                "security_id": sid,
                "trade_date": "2024-06-08",
                "open": 1,
                "high": 1,
                "low": 1,
                "close": 1,
                "volume": 1,
            }
        ],
    )
    out = _fails(*_set(sid, "--yes", date="2024-06-08"))
    assert out.exit_code != 0
    assert "is not a session on the venue's calendar" in " ".join(out.output.split())


def test_set_refuses_a_bar_an_operator_already_wrote_until_revoked(cli_db):
    db = cli_db
    sid = _mk(db, "DHR")
    _load(db, "DHR", VENDOR)
    assert _run(*_set(sid, "--yes")).exit_code == 0

    again = _fails(*_set(sid, "--yes", close=53.2, high=53.32))
    assert again.exit_code != 0
    assert "already written by an operator" in " ".join(again.output.split())


def test_revoke_restores_the_vendors_bar_exactly(cli_db):
    db = cli_db
    sid = _mk(db, "DHR")
    _load(db, "DHR", VENDOR)
    original = _bars(db, sid)
    out = _run(*_set(sid, "--yes"))
    edit = int(out.output.split("(edit ")[1].split(",")[0])

    out = _run("override", "revoke", edit, "-m", "wrong source", "--yes")

    assert out.exit_code == 0, out.output
    assert _bars(db, sid) == original
    assert repo.list_operator_overrides(db, security_id=sid) == []
    assert _load(db, "DHR", VENDOR).get("suppressed", 0) == 0


def test_a_changed_close_recomputes_the_factors_and_a_volume_alone_does_not(cli_db):
    db = cli_db
    sid = _mk(db, "DHR")
    _load(db, "DHR", VENDOR)
    # A dividend on 06-05 is valued against 06-04's close.
    repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="dividend",
        ex_date="2024-06-05",
        dividend_amount=0.5,
    )
    from fafnir.ingest import adjustments

    adjustments.compute_for_security(db, sid)

    def factor():
        return db.fetchval(
            "SELECT cumulative_price_factor FROM core.adjustment_factor"
            " WHERE security_id = %s",
            (sid,),
        )

    assert factor() == (Decimal("52.81") - Decimal("0.5")) / Decimal("52.81")
    out = _run(*_set(sid, "--yes"))
    assert "Factors:" in out.output
    assert factor() == (Decimal("53.10") - Decimal("0.5")) / Decimal("53.10")

    other = _mk(db, "TOVX")
    _load(db, "TOVX", VENDOR)
    repo.upsert_corporate_action(
        db,
        security_id=other,
        action_type="dividend",
        ex_date="2024-06-05",
        dividend_amount=0.5,
    )
    out = _run(
        *_set(
            other,
            "--yes",
            open=52.81,
            high=52.81,
            low=52.81,
            close=52.81,
            volume=862000,
        )
    )
    assert out.exit_code == 0, out.output
    assert "Factors:" not in out.output


def test_the_edit_becomes_a_label_naming_what_it_corrected(cli_db):
    db = cli_db
    sid = _mk(db, "DHR")
    _load(db, "DHR", VENDOR)
    assert _run(*_set(sid, "--yes")).exit_code == 0
    vol = _mk(db, "TOVX")
    _load(db, "TOVX", VENDOR)
    assert (
        _run(
            *_set(
                vol,
                "--yes",
                open=52.81,
                high=52.81,
                low=52.81,
                close=52.81,
                volume=862000,
                vwap=52.81,
            )
        ).exit_code
        == 0
    )

    exported = labels.build(db)
    by_sid = {
        int(lab["series"]): lab
        for lab in exported.labels
        if lab.get("kind") == "bar_corrected"
    }
    assert set(by_sid) == {sid, vol}
    price = by_sid[sid]["expect"].split("|")
    # DHR's prices changed and its volume did not: a wrong price's codes only.
    assert "DQ201" in price and "DQ401" not in price
    assert by_sid[vol]["expect"].split("|") == ["DQ107", "DQ401", "DQ402", "DQ403"]
    assert by_sid[sid]["first"] == by_sid[sid]["last"] == "2024-06-04"
