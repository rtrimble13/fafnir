"""
Pooling audit cycles for the recall line (DE-06, #295). The recall line needs about
100 confirmed errors, and one night's bars frame does not hold them (the DE-05
baseline found 39): `dq compare --audit A --audit B --pool` judges it on the named
cycles' confirmed errors together, each unit keeping its own weight. Every row is
synthetic.
"""

from __future__ import annotations

import datetime as dt
import json
from test.fafnir.test_dq_audit import _dorq, _item, _lab, _sql

import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.dq import audit

N1, N2, N3 = dt.date(2026, 11, 25), dt.date(2026, 11, 26), dt.date(2026, 11, 27)


def _cycle(
    cycle_id,
    night,
    *,
    errors,
    p,
    dorq_finds,
    sql_finds,
    dorq="0.18.0",
    fafnir="3.9.0",
    domain="bars",
    agree=True,
    withdrawn=None,
):
    """A cycle of ``errors`` missing bars, drawn at ``p``: dorq finds the first
    ``dorq_finds``, SQL's gap check the first ``sql_finds``. Two units carry the
    second verification; with ``agree`` False one of them disagrees."""
    kind = "missing_bar"
    expect = "|".join(audit.BAR_FAULTS[kind])
    items, labels = [], {}
    for n in range(1, errors + 1):
        items.append(
            _item(
                n,
                1000 + n,
                p,
                # at error, with p_error 1: every per-cycle line but recall is met
                dorq=[_dorq("DQ301", "error", p=1.0)] if n <= dorq_finds else [],
                sql=[_sql("gap")] if n <= sql_finds else [],
                check=n <= 2,
                second={"verdict": "error" if agree or n == 1 else "correct"},
            )
        )
        labels[n] = [_lab(n, 1000 + n, "data_error", kind, expect=expect)]
    cycle = {
        "cycle_id": cycle_id,
        "domain": "bars",
        "night": night,
        "dorq_version": dorq,
        "design": {
            "volume": {
                "standing": {"dorq": 10, "sql": 100, "ratio": 0.1},
                "new": {"dorq": 1, "sql": 10, "ratio": 0.1},
            },
            "night_fafnir_version": fafnir,
        },
        **(
            {
                "withdrawn_at": dt.datetime(2026, 12, 3, 16),
                "withdrawn_reason": withdrawn,
            }
            if withdrawn
            else {}
        ),
    }
    g = audit.gate(cycle, items, labels)
    g.domain = domain  # the pool reads only the domain
    return g


def test_pooled_errors_pass_the_bar_that_neither_cycle_does_alone():
    a = _cycle("a-bars", N1, errors=60, p=0.5, dorq_finds=55, sql_finds=20)
    b = _cycle("b-bars", N2, errors=50, p=0.25, dorq_finds=45, sql_finds=10)
    for g in (a, b):
        assert g.verdict.startswith("not enough errors yet")
    pooled = audit.pool_window([b, a])
    assert pooled.cycles == ["a-bars", "b-bars"]  # by night
    assert pooled.confirmed_errors == 110
    assert not pooled.verdict.startswith("not enough errors")
    assert pooled.line[1] is True and pooled.verdict == "met"
    # The first cycle's own pool is itself: still too few. The second's is both.
    assert a.pooled_verdict.startswith("not enough errors yet: 60 confirmed")
    assert b.pooled_verdict == "met"
    assert a.pooled.cycles == ["a-bars"] and b.pooled.cycles == ["a-bars", "b-bars"]


def test_the_pooled_estimate_is_the_weighted_recall_of_the_stacked_units():
    a = _cycle("a-bars", N1, errors=60, p=0.5, dorq_finds=55, sql_finds=20)
    b = _cycle("b-bars", N2, errors=50, p=0.25, dorq_finds=45, sql_finds=10)
    pooled = audit.pool([a, b])
    # weights 2 and 4: dorq finds 55*2 + 45*4 of 60*2 + 50*4
    assert pooled.recall["dorq"].value == pytest.approx((110 + 180) / (120 + 200))
    assert pooled.recall["sql"].value == pytest.approx((40 + 40) / 320)
    weights = [2.0] * 60 + [4.0] * 50
    assert pooled.recall["dorq"].n_eff == pytest.approx(audit.kish(weights))
    cells = pooled.paired["cells_weighted"]
    assert cells == {"a": 80.0, "b": 210.0, "c": 0.0, "d": 30.0}
    assert pooled.paired["discordant"] == {"dorq_only": 35 + 35, "sql_only": 0}
    want = audit.newcombe_paired(80.0, 210.0, 0.0, 30.0, audit.kish(weights))
    assert pooled.paired["lower_one_sided_95"] == pytest.approx(want[1])
    # Per cycle, nothing changes.
    assert a.recall["dorq"].value == pytest.approx(55 / 60)


def test_the_pool_keeps_range_faults_out_of_the_line_and_reports_them_apart():
    a = _cycle("a-bars", N1, errors=60, p=0.5, dorq_finds=55, sql_finds=20)
    b = _cycle("b-bars", N2, errors=50, p=0.25, dorq_finds=45, sql_finds=10)
    before = audit.pool([a, b])
    # a range fault drawn at random in the first cycle, neither engine keyed
    unit = audit.RecallUnit(1400.0, False, False, False, False)
    a.unread_errors, a.unread_units = 1, [unit]
    a.confirmed_errors += 1
    pooled = audit.pool([a, b])
    assert pooled.confirmed_errors == 110
    assert pooled.paired == before.paired and pooled.line == before.line
    assert pooled.unread_errors == 1
    assert pooled.unread["dorq"].value == 0.0 and pooled.unread["sql"].value == 0.0
    assert pooled.as_dict()["unread"]["confirmed_errors"] == 1
    assert "not in the recall line: 1 confirmed error(s)" in audit.format_pool(pooled)


def test_the_pool_keeps_the_blind_spot_out_of_the_line_and_reports_its_rate():
    a = _cycle("a-bars", N1, errors=60, p=0.5, dorq_finds=55, sql_finds=20)
    b = _cycle("b-bars", N2, errors=50, p=0.25, dorq_finds=45, sql_finds=10)
    before = audit.pool([a, b])
    # each cycle drew 60 unflagged bars at weight 1,400; one error in the first
    a.blind_units = [(1400.0, True)] + [(1400.0, False)] * 59
    a.blind_errors, a.confirmed_errors = 1, a.confirmed_errors + 1
    b.blind_units = [(1400.0, False)] * 60
    pooled = audit.pool([a, b])
    assert pooled.confirmed_errors == 110
    assert pooled.paired == before.paired and pooled.line == before.line
    assert audit.blind_of(pooled.blind_units).value == pytest.approx(1 / 120)
    d = pooled.as_dict()["blind"]
    assert (d["units"], d["confirmed_errors"]) == (120, 1)
    assert d["estimated_bars_a_night"] == pytest.approx(700)
    text = audit.format_pool(pooled)
    assert "blind spot, not in the recall line: 1 confirmed error(s) among 120" in text
    assert "about 700 such bar(s) a night" in text


def test_mixed_domains_or_dorq_versions_are_refused():
    a = _cycle("a-bars", N1, errors=5, p=1.0, dorq_finds=1, sql_finds=1)
    st = _cycle(
        "a-st", N1, errors=5, p=1.0, dorq_finds=1, sql_finds=1, domain="statements"
    )
    old = _cycle(
        "o-bars", N2, errors=5, p=1.0, dorq_finds=1, sql_finds=1, dorq="0.14.0"
    )
    with pytest.raises(audit.PoolRefused, match="different domains.*a-st"):
        audit.pool([a, st])
    with pytest.raises(audit.PoolRefused, match="dorq 0.14.0: o-bars"):
        audit.pool([a, old])


def test_a_cycle_below_the_agreement_bar_makes_the_pool_unusable():
    a = _cycle("a-bars", N1, errors=60, p=0.5, dorq_finds=55, sql_finds=20)
    b = _cycle("b-bars", N2, errors=50, p=0.5, dorq_finds=45, sql_finds=10, agree=False)
    assert b.verdict.startswith("not usable")
    pooled = audit.pool_window([a, b])
    assert pooled.verdict.startswith("not usable: cycle b-bars: second verification")
    assert b.pooled_verdict.startswith("not usable")


def test_the_window_skips_no_stored_cycle_but_a_redrawn_night():
    a = _cycle("a-bars", N1, errors=5, p=1.0, dorq_finds=1, sql_finds=1)
    c = _cycle("c-bars", N3, errors=5, p=1.0, dorq_finds=1, sql_finds=1)
    stored = [
        {"cycle_id": "a-bars", "night": N1},
        {"cycle_id": "a0-bars", "night": N1},  # drawn again on a pooled night
        {"cycle_id": "b-bars", "night": N2},
        {"cycle_id": "c-bars", "night": N3},
        {"cycle_id": "z-bars", "night": dt.date(2026, 12, 1)},  # outside
    ]
    with pytest.raises(audit.PoolRefused, match="skips cycle\\(s\\) b-bars"):
        audit.pool([a, c], stored)
    assert audit.pool([a, c], [s for s in stored if s["cycle_id"] != "b-bars"])


def test_differing_or_unrecorded_fafnir_releases_warn():
    a = _cycle("a-bars", N1, errors=5, p=1.0, dorq_finds=1, sql_finds=1, fafnir="3.6.0")
    b = _cycle("b-bars", N2, errors=5, p=1.0, dorq_finds=1, sql_finds=1)
    c = _cycle("c-bars", N3, errors=5, p=1.0, dorq_finds=1, sql_finds=1, fafnir=None)
    warnings = audit.pool([a, b, c]).warnings
    assert any("not recorded for c-bars" in w for w in warnings)
    assert any("fafnir 3.6.0, 3.9.0" in w for w in warnings)
    assert audit.pool([b]).warnings == []


def test_cli_pools_and_counts_the_streak_on_pooled_verdicts(db, monkeypatch):
    gates = {
        "a-bars": _cycle("a-bars", N1, errors=60, p=0.5, dorq_finds=55, sql_finds=20),
        "b-bars": _cycle("b-bars", N2, errors=50, p=0.25, dorq_finds=45, sql_finds=10),
    }
    monkeypatch.setenv("FAFNIR_DSN", db.dsn)
    monkeypatch.setattr(audit, "load_cycle", lambda _db, c: {"cycle_id": c})
    monkeypatch.setattr(audit, "load_items", lambda _db, c: [])
    monkeypatch.setattr(audit, "cycle_labels", lambda _db, c: {})
    monkeypatch.setattr(audit, "gate", lambda cycle, *_, **__: gates[cycle["cycle_id"]])

    def run(*args):
        return CliRunner().invoke(
            cli.main, ["dq", "compare", "--audit", "a-bars", "--audit", "b-bars", *args]
        )

    plain = run()
    assert plain.exit_code == 0, plain.output
    assert "bars: met on the last 0 consecutive cycle(s); the cutover" in plain.output
    out = run("--pool")
    assert out.exit_code == 0, out.output
    assert "pooled recall: bars, dorq 0.18.0, 2 cycle(s): a-bars, b-bars" in out.output
    assert "110 confirmed errors" in out.output
    assert "pooled verdict: met" in out.output
    assert "verdict with the pooled recall line: met" in out.output
    assert "met on the last 1 consecutive cycle(s) with the pooled recall line" in (
        out.output
    )
    doc = json.loads(run("--pool", "--json").output)
    assert doc["pooled"]["confirmed_errors"] == 110
    assert doc["pooled"]["line"]["met"] is True
    assert [c["pooled_verdict"][:3] for c in doc["cycles"]] == ["not", "met"]
    assert CliRunner().invoke(cli.main, ["dq", "compare", "--pool"]).exit_code != 0


def test_a_withdrawn_cycle_keeps_its_gate_for_information_but_no_verdict():
    w = _cycle(
        "w-bars",
        N2,
        errors=60,
        p=0.5,
        dorq_finds=55,
        sql_finds=20,
        withdrawn="the night's load was OOM-killed",
    )
    assert w.verdict == "withdrawn from the gate: the night's load was OOM-killed"
    assert w.confirmed_errors == 60  # still computed
    assert w.as_dict()["withdrawn"]["reason"] == "the night's load was OOM-killed"
    text = audit.format_gate(w)
    assert "WITHDRAWN from the gate on 2026-12-03: the night's load" in text


def test_the_window_steps_over_a_withdrawn_cycle_and_names_it():
    a = _cycle("a-bars", N1, errors=5, p=1.0, dorq_finds=1, sql_finds=1)
    c = _cycle("c-bars", N3, errors=5, p=1.0, dorq_finds=1, sql_finds=1)
    stored = [
        {"cycle_id": "a-bars", "night": N1, "withdrawn": None},
        {"cycle_id": "b-bars", "night": N2, "withdrawn": "load OOM-killed"},
        {"cycle_id": "c-bars", "night": N3, "withdrawn": None},
    ]
    pooled = audit.pool([a, c], stored)
    assert pooled.cycles == ["a-bars", "c-bars"]
    assert pooled.withdrawn == [("b-bars", "load OOM-killed")]
    assert "stepped over, withdrawn from the gate: b-bars (load OOM-killed)" in (
        audit.format_pool(pooled)
    )
    assert pooled.as_dict()["withdrawn"] == [
        {"cycle": "b-bars", "reason": "load OOM-killed"}
    ]
    # A cycle left out without a recorded withdrawal is still refused.
    stored[1]["withdrawn"] = None
    with pytest.raises(audit.PoolRefused, match="skips cycle\\(s\\) b-bars"):
        audit.pool([a, c], stored)


def test_a_withdrawn_cycle_is_refused_by_name():
    a = _cycle("a-bars", N1, errors=5, p=1.0, dorq_finds=1, sql_finds=1)
    w = _cycle(
        "w-bars", N2, errors=5, p=1.0, dorq_finds=1, sql_finds=1, withdrawn="bad night"
    )
    with pytest.raises(audit.PoolRefused, match="Withdrawn from the gate.*w-bars"):
        audit.pool_window([a, w])


def test_cli_withdraws_a_cycle_and_takes_it_back(db, monkeypatch):
    monkeypatch.setenv("FAFNIR_DSN", db.dsn)
    db.execute(
        "INSERT INTO ops.dq_audit_cycle (cycle_id, domain, seed, night, shadow_file, "
        "design, created_by) VALUES ('w-bars', 'bars', 1, %s, 'x.jsonl', '{}', 't')",
        (N2,),
    )

    def run(*args):
        return CliRunner().invoke(cli.main, ["dq", "audit", *args])

    assert run("withdraw", "w-bars").exit_code != 0  # a reason or --undo
    assert run("withdraw", "w-bars", "--undo").exit_code != 0  # not withdrawn
    assert run("withdraw", "nope", "-m", "x").exit_code != 0
    dry = run("withdraw", "w-bars", "-m", "load OOM-killed", "--dry-run")
    assert dry.exit_code == 0, dry.output
    assert "Dry run: w-bars would be withdrawn from the gate: load OOM-killed" in (
        dry.output
    )
    assert (
        db.fetchval(
            "SELECT withdrawn_at FROM ops.dq_audit_cycle WHERE cycle_id = 'w-bars'"
        )
        is None
    )
    out = run("withdraw", "w-bars", "-m", "load OOM-killed", "--by", "op")
    assert out.exit_code == 0, out.output
    row = db.fetchone(
        "SELECT withdrawn_at, withdrawn_by, withdrawn_reason FROM ops.dq_audit_cycle "
        "WHERE cycle_id = 'w-bars'"
    )
    assert row["withdrawn_at"] and row["withdrawn_by"] == "op"
    assert row["withdrawn_reason"] == "load OOM-killed"
    again = run("withdraw", "w-bars", "-m", "twice")
    assert again.exit_code != 0 and "was withdrawn on" in again.output
    listed = run("list")
    assert listed.exit_code == 0, listed.output
    assert "withdrawn 20" in listed.output
    back = run("withdraw", "w-bars", "--undo")
    assert back.exit_code == 0, back.output
    assert (
        db.fetchval(
            "SELECT withdrawn_at FROM ops.dq_audit_cycle WHERE cycle_id = 'w-bars'"
        )
        is None
    )


def test_the_table_refuses_a_withdrawal_without_its_reason(db):
    import psycopg

    db.execute(
        "INSERT INTO ops.dq_audit_cycle (cycle_id, domain, seed, night, shadow_file, "
        "design, created_by) VALUES ('w-bars', 'bars', 1, %s, 'x.jsonl', '{}', 't')",
        (N2,),
    )
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            "UPDATE ops.dq_audit_cycle SET withdrawn_at = now(), withdrawn_by = 'x', "
            "withdrawn_reason = '  ' WHERE cycle_id = 'w-bars'"
        )


def test_cli_streak_neither_counts_nor_breaks_on_a_withdrawn_cycle(db, monkeypatch):
    gates = {
        "a-bars": _cycle("a-bars", N1, errors=110, p=1.0, dorq_finds=100, sql_finds=5),
        "w-bars": _cycle(
            "w-bars", N2, errors=5, p=1.0, dorq_finds=1, sql_finds=1, withdrawn="bad"
        ),
        "c-bars": _cycle("c-bars", N3, errors=110, p=1.0, dorq_finds=100, sql_finds=5),
    }
    monkeypatch.setenv("FAFNIR_DSN", db.dsn)
    monkeypatch.setattr(audit, "load_cycle", lambda _db, c: {"cycle_id": c})
    monkeypatch.setattr(audit, "load_items", lambda _db, c: [])
    monkeypatch.setattr(audit, "cycle_labels", lambda _db, c: {})
    monkeypatch.setattr(audit, "gate", lambda cycle, *_, **__: gates[cycle["cycle_id"]])
    out = CliRunner().invoke(
        cli.main,
        [
            "dq",
            "compare",
            "--audit",
            "a-bars",
            "--audit",
            "w-bars",
            "--audit",
            "c-bars",
        ],
    )
    assert out.exit_code == 0, out.output
    assert gates["a-bars"].verdict == "met" and gates["c-bars"].verdict == "met"
    assert "bars: met on the last 2 consecutive cycle(s)" in out.output
    pooled = CliRunner().invoke(
        cli.main, ["dq", "compare", "--audit", "w-bars", "--audit", "c-bars", "--pool"]
    )
    assert pooled.exit_code != 0 and "Withdrawn from the gate" in pooled.output
