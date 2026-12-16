"""`fafnir dq shadow-prune`: keep the shadow nights the audit needs, delete the rest
(#331). Every file and cycle is synthetic."""

from __future__ import annotations

import datetime as dt
import json

import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.dq import shadow_files as sf

pytestmark = pytest.mark.integration


def _nights(directory, days, size=10):
    directory.mkdir(parents=True, exist_ok=True)
    for day in days:
        (directory / f"{day}.jsonl").write_text("x" * size)


def _cycle(db, cycle_id, domain, night, shadow_file, withdrawn=False):
    db.execute(
        "INSERT INTO ops.dq_audit_cycle (cycle_id, domain, seed, night, shadow_file, "
        "design, created_by, withdrawn_at, withdrawn_by, withdrawn_reason) "
        "VALUES (%s, %s, 1, %s, %s, '{}'::jsonb, 'test', %s, %s, %s)",
        (
            cycle_id,
            domain,
            dt.date.fromisoformat(night),
            str(shadow_file),
            dt.datetime.now(dt.timezone.utc) if withdrawn else None,
            "test" if withdrawn else None,
            "a bad night" if withdrawn else None,
        ),
    )


def _rc(tmp_path, db):
    rc = tmp_path / "fafnirrc"
    rc.write_text(
        f'[database]\ndsn = "{db.dsn}"\n[dq]\ndorq_shadow_dir = "{tmp_path / "sh"}"\n'
    )
    return rc


DAYS = [
    "2026-11-20",
    "2026-11-21",
    "2026-11-24",
    "2026-11-25",
    "2026-11-26",
    "2026-11-27",
    "2026-11-30",
    "2026-12-01",
]


def test_a_cycles_night_and_the_one_before_it_are_kept(db, tmp_path):
    shadow = tmp_path / "sh"
    _nights(shadow, DAYS)
    # A run's leftover and a labels file are never nights.
    (shadow / "2026-11-21.jsonl.tmp").write_text("half")
    (shadow / "labels.jsonl").write_text("{}")
    _cycle(db, "c25", "bars", "2026-11-25", shadow / "2026-11-25.jsonl")
    _cycle(db, "c30", "bars", "2026-11-30", shadow / "2026-11-30.jsonl", withdrawn=True)
    # A statements cycle keeps nothing in the bars directory.
    _cycle(
        db, "s21", "statements", "2026-11-21", shadow / "statements/2026-11-21.jsonl"
    )

    p = sf.plan(db, shadow, "bars", keep_recent=1)
    keep = {n.path.name: n.keep for n in p.nights}
    assert keep["2026-11-25.jsonl"] == ["cycle c25"]
    assert keep["2026-11-24.jsonl"] == ["night before cycle c25"]
    assert keep["2026-11-30.jsonl"] == ["cycle c30 (withdrawn)"]
    assert keep["2026-11-27.jsonl"] == ["night before cycle c30 (withdrawn)"]
    assert keep["2026-12-01.jsonl"] == ["recent"]
    assert keep["labels.jsonl"] == ["not a night"]
    assert keep["2026-11-21.jsonl.tmp"] == ["not a night"]
    assert sorted(n.night.isoformat() for n in p.to_delete) == [
        "2026-11-20",
        "2026-11-21",
        "2026-11-26",
    ]
    assert p.freed_bytes == 30
    # The plan reads only.
    assert len(list(shadow.glob("*"))) == len(DAYS) + 2


def test_keep_before_and_a_missing_cycle_night(db, tmp_path):
    statements = tmp_path / "sh" / "statements"
    _nights(statements, DAYS)
    _cycle(db, "gone", "statements", "2026-11-10", statements / "2026-11-10.jsonl")

    p = sf.plan(
        db,
        tmp_path / "sh",
        "statements",
        keep_recent=0,
        keep=[dt.date(2026, 11, 21)],
        before=dt.date(2026, 11, 27),
    )
    assert [m["cycle_id"] for m in p.missing] == ["gone"]
    assert sorted(n.night.isoformat() for n in p.to_delete) == [
        "2026-11-20",
        "2026-11-24",
        "2026-11-25",
        "2026-11-26",
    ]
    reasons = {n.night.isoformat(): n.keep for n in p.kept}
    assert reasons["2026-11-21"] == ["named"]
    assert reasons["2026-11-27"] == ["on or after --before"]


def test_a_cycle_is_kept_by_its_file_when_the_file_name_is_not_its_night(db, tmp_path):
    shadow = tmp_path / "sh"
    _nights(shadow, DAYS)
    # A --full rerun's file named by the market's as-of, a day after the cycle's night.
    _cycle(db, "late", "bars", "2026-11-25", shadow / "2026-11-26.jsonl")
    p = sf.plan(db, shadow, "bars", keep_recent=0)
    reasons = {n.night.isoformat(): n.keep for n in p.kept}
    assert reasons == {
        "2026-11-26": ["cycle late"],
        "2026-11-25": ["night before cycle late"],
    }


def test_the_cli_plans_by_default_and_deletes_only_with_delete(db, tmp_path):
    rc = _rc(tmp_path, db)
    shadow = tmp_path / "sh"
    _nights(shadow, DAYS)
    _nights(shadow / "statements", DAYS[:3])
    _cycle(db, "c25", "bars", "2026-11-25", shadow / "2026-11-25.jsonl")

    def run(*args, stdin=None):
        return CliRunner().invoke(
            cli.main,
            ["--config", str(rc), "dq", "shadow-prune", "--keep-recent", "2", *args],
            input=stdin,
        )

    planned = run()
    assert planned.exit_code == 0, planned.output
    assert "bars:" in planned.output and "statements:" in planned.output
    assert "delete  2026-11-20" in planned.output
    assert "cycle c25" in planned.output
    assert "Plan only: nothing deleted." in planned.output
    assert len(list(shadow.glob("*.jsonl"))) == len(DAYS)

    as_json = run("--json", "--domain", "bars")
    body = json.loads(as_json.output)
    assert [d["domain"] for d in body] == ["bars"]
    assert body[0]["delete"] == 4  # 11-20, 11-21, 11-26, 11-27

    declined = run("--domain", "bars", "--delete", stdin="n\n")
    assert declined.exit_code != 0
    assert len(list(shadow.glob("*.jsonl"))) == len(DAYS)

    done = run("--domain", "bars", "--delete", "--yes")
    assert done.exit_code == 0, done.output
    assert "Deleted 4 night(s)" in done.output
    left = sorted(p.stem for p in shadow.glob("*.jsonl"))
    assert left == ["2026-11-24", "2026-11-25", "2026-11-30", "2026-12-01"]
    # The statements directory was not touched.
    assert len(list((shadow / "statements").glob("*.jsonl"))) == 3

    again = run("--domain", "bars", "--delete", "--yes")
    assert "Nothing to delete." in again.output
