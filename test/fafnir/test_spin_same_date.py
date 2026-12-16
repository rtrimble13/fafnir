"""A reverse split on a spin-off's ex-date (#384) and a share split beside a spin
factor on one date (#392, migration 0070): integration tests (FAFNIR_TEST_DSN).
Every row is synthetic; the ENOV figures are #392's (Colfax 1-for-3 and ESAB,
2022-04-05).

What could silently go wrong, and so what is tested:

- `actions mark-spins` marks a real reverse split on a spin-off's date as a spin
  factor (EXPE, SBRA), or a vendor's combined ratio (MSI), or re-marks a row an
  operator set back to shares;
- a share split and a spin factor cannot both be stored on one date, or are, and
  the adjusted prices, adjusted volume or share count read the wrong one;
- a loader's reload of its own row writes a second row beside the pair, or lands
  on the operator's spin factor;
- undoing the operator's spin factor takes the date's share split with it;
- the pair is flagged as a duplicate split;
- 0070's down drops one of a pair without asking.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from test.fafnir.test_spin_factor import (
    COUNT,
    _adjusted,
    _event,
    _kind,
    _link,
    _mcap,
    _security,
    _split,
    _statements,
)

import psycopg
import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.db import migrate as m
from fafnir.db import repository as repo
from fafnir.ingest import adjustments

pytestmark = pytest.mark.integration

D = date
EX = D(2007, 3, 27)  # the statements fixture's ex-date: COUNT is known before it
ENOV_SPIN = (Decimal(163707), Decimal(100000))  # 1 / (70.45 / (70.45 + 44.88))
BARS = [
    (D(2007, 3, 26), "39.06", 3000),
    (EX, "70.45", 1000),
    (D(2007, 3, 28), "71.00", 1200),
]


def _run(*args):
    return CliRunner().invoke(cli.main, list(args), catch_exceptions=False)


@pytest.fixture()
def cli_db(db, monkeypatch):
    monkeypatch.setenv("FAFNIR_DSN", db.dsn)
    return db


def _bars(db, sid):
    repo.upsert_daily_prices(
        db,
        [
            {
                "security_id": sid,
                "trade_date": day,
                "open": Decimal(c),
                "high": Decimal(c),
                "low": Decimal(c),
                "close": Decimal(c),
                "volume": v,
            }
            for day, c, v in BARS
        ],
        source="sharadar",
    )


def _enov(db, symbol="ZZENOV"):
    """FMP's 1:3 on the spin-off's ex-date, as a share split, with the operator's
    spin factor beside it."""
    sid = _security(db, symbol)
    _statements(db, sid)
    _bars(db, sid)
    split_id = _split(db, sid, EX, 1, 3)
    spin_id, add_id = repo.add_operator_action(
        db,
        security_id=sid,
        action_type="split",
        ex_date=EX,
        split_numerator=ENOV_SPIN[0],
        split_denominator=ENOV_SPIN[1],
        note="ESAB, 1 per post-split share; 70.45 / (70.45 + 44.88)",
        created_by="tester",
        split_kind=repo.SPLIT_KIND_SPIN,
    )
    adjustments.compute_for_security(db, sid)
    return sid, split_id, spin_id, add_id


def _splits_on(db, sid, day=EX):
    return {
        r["split_kind"]: r
        for r in db.fetchall(
            "SELECT corporate_action_id, split_kind, source, split_numerator,"
            " split_denominator FROM core.corporate_action"
            " WHERE security_id = %s AND action_type = 'split' AND ex_date = %s",
            (sid, day),
        )
    }


# ---------------------------------------------------------------------------
# #392: a share split and a spin factor on one date
# ---------------------------------------------------------------------------


def test_a_share_split_and_a_spin_factor_share_an_ex_date(db):
    sid, split_id, spin_id, _ = _enov(db)
    assert set(_splits_on(db, sid)) == {"shares", "spin_factor"}

    adj = _adjusted(db, sid)
    before = adj[D(2007, 3, 26)]
    # Prices: the consolidation and the spin-off, both (x3 / 1.63707).
    want = Decimal(3) * ENOV_SPIN[1] / ENOV_SPIN[0]
    assert abs(before["price_factor"] - want) < Decimal("1e-9")
    # 39.06 x 3 x 0.61085 = 71.58 against 70.45: -1.6% on the ex-date, not -40%.
    move = Decimal("70.45") / before["close"] - 1
    assert Decimal("-0.02") < move < Decimal("-0.01")
    # Volume: the consolidation only, not the spin.
    assert abs(before["volume_factor"] - Decimal(1) / Decimal(3)) < Decimal("1e-9")
    assert before["volume"] == 1000

    # The share count: the consolidation only.
    caps = _mcap(db, sid)
    assert caps[D(2007, 3, 26)]["shares_outstanding"] == COUNT
    assert caps[EX]["shares_outstanding"] == round(Decimal(COUNT) / 3)

    # Not a duplicate split, though both are splits on one date.
    assert not db.fetchval(
        "SELECT count(*) FROM ops.data_quality_flag WHERE security_id = %s"
        " AND check_name = %s",
        (sid, adjustments.DUPLICATE_SPLIT_CHECK),
    )


def test_a_second_row_of_one_kind_is_still_refused(db):
    sid, split_id, spin_id, _ = _enov(db)
    with pytest.raises(repo.OverrideRefused, match="already has a spin factor"):
        repo.add_operator_action(
            db,
            security_id=sid,
            action_type="split",
            ex_date=EX,
            split_numerator=11,
            split_denominator=10,
            note="x",
            created_by="tester",
            split_kind=repo.SPLIT_KIND_SPIN,
        )
    with pytest.raises(repo.OverrideRefused, match="already has a split"):
        repo.add_operator_action(
            db,
            security_id=sid,
            action_type="split",
            ex_date=EX,
            split_numerator=1,
            split_denominator=3,
            note="x",
            created_by="tester",
        )
    with pytest.raises(psycopg.errors.UniqueViolation):
        with db.transaction():
            db.execute(
                "INSERT INTO core.corporate_action (security_id, action_type,"
                " ex_date, split_numerator, split_denominator, source, split_kind)"
                " VALUES (%s, 'split', %s, 2, 1, 'fmp', 'spin_factor')",
                (sid, EX),
            )


def test_a_loader_writes_its_own_row_and_never_the_operators_spin_factor(db):
    sid, split_id, spin_id, _ = _enov(db)
    # FMP reloads its row unchanged: nothing written.
    assert not repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="split",
        ex_date=EX,
        split_numerator=1,
        split_denominator=3,
        source="fmp",
    )
    # ... and revised: the revision lands on its own row.
    assert repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="split",
        ex_date=EX,
        split_numerator=1,
        split_denominator=4,
        source="fmp",
    )
    rows = _splits_on(db, sid)
    assert len(rows) == 2
    assert rows["shares"]["corporate_action_id"] == split_id
    assert rows["shares"]["split_denominator"] == 4
    assert rows["spin_factor"]["corporate_action_id"] == spin_id
    assert rows["spin_factor"]["split_numerator"] == ENOV_SPIN[0]

    # Sharadar, outranking FMP, corrects the share split, not the spin factor.
    counts: dict = {}
    assert repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="split",
        ex_date=EX,
        split_numerator=1,
        split_denominator=3,
        source="sharadar",
        correct=True,
        counts=counts,
    )
    rows = _splits_on(db, sid)
    assert counts == {"corrected": 1}
    assert (rows["shares"]["source"], rows["shares"]["split_denominator"]) == (
        "sharadar",
        3,
    )
    assert rows["spin_factor"]["source"] == "operator"


def test_a_vendors_marked_row_alone_on_its_date_is_still_revised_in_place(db):
    sid = _security(db, "ZZALN")
    action_id = _split(db, sid, EX, 10000, 4109)
    repo.set_split_kind(
        db,
        corporate_action_id=action_id,
        kind=repo.SPLIT_KIND_SPIN,
        basis="operator",
        note="x",
        created_by="tester",
    )
    assert repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="split",
        ex_date=EX,
        split_numerator=10000,
        split_denominator=4200,
        source="fmp",
    )
    # One row, still the spin factor: the key's new column did not let a reload
    # write a share split beside it.
    assert list(_splits_on(db, sid)) == ["spin_factor"]
    assert _kind(db, action_id) == "spin_factor"


def test_revoking_the_spin_factor_leaves_the_share_split(db):
    sid, split_id, spin_id, add_id = _enov(db)
    # Both halves the operator's: a share split added by hand too.
    repo.delete_operator_action(
        db, corporate_action_id=split_id, note="FMP's row", created_by="tester"
    )
    shares_id, _ = repo.add_operator_action(
        db,
        security_id=sid,
        action_type="split",
        ex_date=EX,
        split_numerator=1,
        split_denominator=3,
        note="Colfax 1-for-3 (8-K)",
        created_by="tester",
    )
    repo.revoke_operator_override(
        db, override_id=add_id, note="re-checking", revoked_by="tester"
    )
    rows = _splits_on(db, sid)
    assert list(rows) == ["shares"]
    assert rows["shares"]["corporate_action_id"] == shares_id


def test_actions_add_puts_a_spin_factor_beside_the_dates_share_split(cli_db):
    db = cli_db
    sid = _security(db, "ZZADD")
    _bars(db, sid)
    split_id = _split(db, sid, EX, 1, 3)
    out = _run(
        "actions",
        "add",
        "--security-id",
        str(sid),
        "--ex-date",
        EX.isoformat(),
        "--split",
        "163707:100000",
        "--spin-factor",
        "-m",
        "ESAB",
        "--yes",
    )
    assert out.exit_code == 0, out.output
    rows = _splits_on(db, sid)
    assert rows["shares"]["corporate_action_id"] == split_id
    assert rows["spin_factor"]["source"] == "operator"


def test_0070_down_refuses_while_a_date_holds_both(db):
    _enov(db)
    (latest,) = [
        mig.version
        for mig in m.discover_migrations()
        if mig.name == "split_and_spin_factor_on_one_date"
    ]
    if latest != m.discover_migrations()[-1].version:
        pytest.skip("0070 is not the last migration: rolled back with the others")
    with pytest.raises(psycopg.Error, match="cannot roll back 0070"):
        m.rollback(db.dsn, steps=1)
    db.execute("DELETE FROM core.corporate_action WHERE split_kind = 'spin_factor'")
    assert m.rollback(db.dsn, steps=1) == [latest]
    assert m.migrate(db.dsn) == [latest]


# ---------------------------------------------------------------------------
# #384: mark-spins and a share consolidation on a spin-off's date
# ---------------------------------------------------------------------------


def _spin_day(db, symbol, key, num, den, day=D(2011, 12, 21)):
    sid = _security(db, symbol)
    _link(db, sid, key)
    action_id = _split(db, sid, day, num, den)
    _event(db, key, day, contra=f"{symbol}KID")
    return sid, action_id


def test_a_reverse_ratio_on_a_spin_offs_date_is_not_marked(db):
    _, expe = _spin_day(db, "ZZEXPE", "900384", 1, 2)  # 1-for-2 and TripAdvisor
    _, msi = _spin_day(db, "ZZMSI", "900385", 400, 1617)  # FMP's combined ratio
    _, factor = _spin_day(db, "ZZFAC", "900386", 10000, 7431)  # a spin factor
    found = {c["corporate_action_id"]: c for c in repo.spin_factor_candidates(db)}
    assert (found[expe]["basis"], found[expe]["reason"]) == (None, "reverse_split")
    assert (found[msi]["basis"], found[msi]["reason"]) == (None, "combined")
    assert (found[factor]["basis"], found[factor]["reason"]) == (
        "sharadar_spinoff",
        None,
    )


def test_mark_spins_keeps_an_operators_shares_decision(cli_db):
    db = cli_db
    _, action_id = _spin_day(db, "ZZTWO", "900387", 10000, 7431)
    out = _run("actions", "mark-spins", "--yes", "--by", "tester")
    assert "Marked 1 split spin_factor" in out.output, out.output
    assert _kind(db, action_id) == "spin_factor"
    # The operator reads the filing: it is a share change.
    out = _run("actions", "kind", str(action_id), "--shares", "-m", "S-4/A", "--yes")
    assert out.exit_code == 0, out.output
    out = _run("actions", "mark-spins", "--dry-run", "--all")
    assert "0 splits a rule marks" in out.output, out.output
    assert str(action_id) not in out.output
    out = _run("actions", "mark-spins", "--yes")
    assert _kind(db, action_id) == "shares"


def test_mark_spins_lists_what_an_earlier_run_marked_and_no_longer_would(cli_db):
    db = cli_db
    _, sbra = _spin_day(db, "ZZSBRA", "900388", 1, 3, day=D(2010, 11, 16))
    _, hlt = _spin_day(db, "ZZHLT", "900389", 250, 513, day=D(2017, 1, 4))
    # As the rule before #384 marked them.
    for action_id in (sbra, hlt):
        repo.set_split_kind(
            db,
            corporate_action_id=action_id,
            kind=repo.SPLIT_KIND_SPIN,
            basis="sharadar_spinoff",
            note="actions mark-spins: Sharadar ACTIONS spinoff on the ex-date",
            created_by="tester",
        )
    got = {r["corporate_action_id"]: r for r in repo.spin_factors_to_recheck(db)}
    assert {k: r["reason"] for k, r in got.items()} == {
        sbra: "reverse_split",
        hlt: "combined",
    }
    out = _run("actions", "mark-spins", "--dry-run")
    assert "2 splits marked spin_factor by an earlier run" in out.output, out.output
    assert "ZZSBRA" in out.output and "split in two" in out.output
    # Once an operator has set it, it is no longer listed.
    _run("actions", "kind", str(sbra), "--shares", "-m", "8-K", "--yes")
    assert [r["corporate_action_id"] for r in repo.spin_factors_to_recheck(db)] == [hlt]
