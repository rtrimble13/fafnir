"""`fafnir indicators nber-sync` against a database (#383; migrations 0058, 0060).

On a SYNTHETIC turn file committed to a throwaway git repository: a dry run writes
nothing; writing needs --pr and a committed file; a sync writes one row and one
event per turn with the file's commit and is idempotent; a file that changes a
loaded turn is refused and leaves the table as it was; a turn dropped from the file
is reported; and the table refuses an edit or a deletion by trigger.
"""

from __future__ import annotations

import json
import subprocess
import textwrap
import types

import psycopg
import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.indicators import nber

pytestmark = pytest.mark.integration

WRITE = ("--yes", "--reason", "synthetic test", "--pr", "9", "--by", "tester")
SRC = nber.ANNOUNCEMENT_PREFIX + "synthetic"

TURNS = [
    ("2030-02-01", "peak", "2030-09-10"),
    ("2031-06-01", "trough", "2032-01-05"),
    ("2034-11-01", "peak", "2035-04-02"),
]
#: Turns before 1980, known from the stated date (migration 0060).
STATED = [
    ("1973-11-01", "peak", "1980-06-03"),
    ("1975-03-01", "trough", "1980-06-03"),
]


def _text(turns) -> str:
    body = ["schema_version = 2", "stated_known_from = 1980-06-03"]
    for month, kind, announced in turns:
        stated = month < "1980-01-01"
        basis = "stated" if stated else "announced"
        source = nber.CHRONOLOGY_PAGE if stated else f"{SRC}/{month}"
        body.append(textwrap.dedent(f"""
                [[turn]]
                turn_month = {month}
                turn_type = "{kind}"
                announced_on = {announced}
                basis = "{basis}"
                source_ref = "{source}"
                evidence = "DOCUMENTED"
                note = "synthetic"
                """))
    return "\n".join(body)


def _git(directory, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=directory, check=True, capture_output=True, text=True
    ).stdout


def _commit(directory, turns, *, commit=True):
    directory.mkdir(parents=True, exist_ok=True)
    if not (directory / ".git").exists():
        _git(directory, "init", "-q")
        _git(directory, "config", "user.email", "test@example.invalid")
        _git(directory, "config", "user.name", "test")
    path = directory / "nber_turns.toml"
    path.write_text(_text(turns), encoding="utf-8")
    if commit:
        _git(directory, "add", path.name)
        _git(directory, "commit", "-q", "-m", "turns")
    return path


@pytest.fixture()
def run(indicator_db):
    def invoke(*args: str):
        return CliRunner().invoke(
            cli.indicators,
            ["nber-sync", *args],
            obj={"config": types.SimpleNamespace(dsn=indicator_db.dsn)},
        )

    return invoke


def _counts(db) -> tuple[int, int]:
    return (
        db.fetchval("SELECT count(*) FROM core.nber_turn_announcement"),
        db.fetchval("SELECT count(*) FROM core.nber_turn_event"),
    )


def _json(result) -> dict:
    assert result.output.lstrip().startswith("{"), result.output
    return json.loads(result.output)


def test_a_dry_run_writes_nothing(run, indicator_db, tmp_path):
    path = _commit(tmp_path / "repo", TURNS)
    result = run("--file", str(path), "--dry-run", "--format", "json")
    assert result.exit_code == 0, result.output
    out = _json(result)
    assert out["dry_run"] is True and out["applied"] is False
    assert out["counts"]["add"] == 3
    assert _counts(indicator_db) == (0, 0)


def test_writing_needs_a_pull_request_and_a_committed_file(run, indicator_db, tmp_path):
    path = _commit(tmp_path / "repo", TURNS)
    no_pr = run("--file", str(path), "--yes", "--reason", "x")
    assert no_pr.exit_code == 2 and "--pr is required" in no_pr.output
    _commit(tmp_path / "repo", TURNS[:2], commit=False)
    dirty = run("--file", str(path), *WRITE)
    assert dirty.exit_code == 1 and "only a committed file" in dirty.output
    assert _counts(indicator_db) == (0, 0)


def test_a_sync_writes_each_turn_and_its_event_and_is_idempotent(
    run, indicator_db, tmp_path
):
    repo = tmp_path / "repo"
    path = _commit(repo, TURNS)
    commit = _git(repo, "rev-parse", "HEAD").strip()
    result = run("--file", str(path), *WRITE, "--format", "json")
    assert result.exit_code == 0, result.output
    out = _json(result)
    assert out["applied"] is True and out["source_commit"] == commit
    assert len(out["event_ids"]) == 3

    rows = indicator_db.fetchall(
        "SELECT turn_month::text, turn_type, announced_on::text, source_ref, "
        "source_commit FROM core.nber_turn_announcement ORDER BY turn_month"
    )
    assert [(r["turn_month"], r["turn_type"], r["announced_on"]) for r in rows] == TURNS
    assert {r["source_commit"] for r in rows} == {commit}
    assert rows[0]["source_ref"] == f"{SRC}/2030-02-01"

    events = indicator_db.fetchall(
        "SELECT action, actor, reason, pull_request, source_commit, change "
        "FROM core.nber_turn_event ORDER BY event_id"
    )
    assert {
        (e["action"], e["actor"], e["reason"], e["pull_request"], e["source_commit"])
        for e in events
    } == {("add", "tester", "synthetic test", 9, commit)}
    assert events[0]["change"]["evidence"] == "DOCUMENTED"
    assert events[0]["change"]["announced_on"] == "2030-09-10"
    assert events[0]["change"]["basis"] == "announced"

    again = run("--file", str(path), *WRITE, "--format", "json")
    assert again.exit_code == 0, again.output
    out = _json(again)
    assert out["applied"] is False and out["counts"]["unchanged"] == 3
    assert _counts(indicator_db) == (3, 3)

    # The mart view shows what was loaded.
    assert (
        indicator_db.fetchval("SELECT count(*) FROM mart.v_nber_turn_announcement") == 3
    )


def test_stated_turns_are_loaded_as_new_keys_with_their_basis(
    run, indicator_db, tmp_path
):
    """The file of 3.26.0 loaded the announced turns; the turns before 1980 are new
    keys, so a later sync adds them beside the loaded ones and edits nothing."""
    repo = tmp_path / "repo"
    path = _commit(repo, TURNS[:1])
    assert run("--file", str(path), *WRITE).exit_code == 0
    before = indicator_db.fetchall("SELECT * FROM core.nber_turn_announcement")

    _commit(repo, STATED + TURNS[:1])
    result = run("--file", str(path), *WRITE, "--format", "json")
    assert result.exit_code == 0, result.output
    out = _json(result)
    assert out["counts"] == {"add": 2, "refused": 0, "unchanged": 1, "not_in_file": 0}
    assert out["add_by_basis"] == {"announced": 0, "stated": 2}
    rows = indicator_db.fetchall(
        "SELECT turn_month::text, announced_on::text, basis, source_ref "
        "FROM mart.v_nber_turn_announcement ORDER BY turn_month"
    )
    assert [(r["turn_month"], r["announced_on"], r["basis"]) for r in rows] == [
        ("1973-11-01", "1980-06-03", "stated"),
        ("1975-03-01", "1980-06-03", "stated"),
        ("2030-02-01", "2030-09-10", "announced"),
    ]
    assert rows[0]["source_ref"] == nber.CHRONOLOGY_PAGE
    after = indicator_db.fetchall(
        "SELECT * FROM core.nber_turn_announcement WHERE turn_month = '2030-02-01'"
    )
    assert after == before
    changes = [
        e["change"]
        for e in indicator_db.fetchall(
            "SELECT change FROM core.nber_turn_event ORDER BY event_id"
        )
    ]
    assert [c["basis"] for c in changes] == ["announced", "stated", "stated"]

    text = run("--file", str(path), "--dry-run")
    assert "0 to add (0 announced, 0 stated)" in text.output, text.output


def test_a_changed_turn_is_refused_and_the_table_is_unchanged(
    run, indicator_db, tmp_path
):
    repo = tmp_path / "repo"
    path = _commit(repo, TURNS[:2])
    assert run("--file", str(path), *WRITE).exit_code == 0
    before = indicator_db.fetchall(
        "SELECT * FROM core.nber_turn_announcement ORDER BY turn_month"
    )

    moved = [TURNS[0], ("2031-06-01", "trough", "2032-01-06"), TURNS[2]]
    _commit(repo, moved)
    result = run("--file", str(path), *WRITE, "--format", "json")
    assert result.exit_code == 1, result.output
    out = _json(result)
    assert out["counts"] == {"add": 1, "refused": 1, "unchanged": 1, "not_in_file": 0}
    assert "never edited" in out["refused"][0]["reason"]
    after = indicator_db.fetchall(
        "SELECT * FROM core.nber_turn_announcement ORDER BY turn_month"
    )
    # The new turn is added; the changed one keeps its loaded date.
    assert after[:2] == before and len(after) == 3


def test_a_turn_missing_from_the_file_is_reported(run, indicator_db, tmp_path):
    repo = tmp_path / "repo"
    path = _commit(repo, TURNS)
    assert run("--file", str(path), *WRITE).exit_code == 0
    _commit(repo, TURNS[:2])
    result = run("--file", str(path), *WRITE)
    assert result.exit_code == 1
    assert "Loaded but not in the file" in result.output
    assert "peak 2034-11" in result.output
    assert _counts(indicator_db) == (3, 3)


def test_the_table_refuses_an_edit_or_a_deletion(run, indicator_db, tmp_path):
    path = _commit(tmp_path / "repo", TURNS[:1])
    assert run("--file", str(path), *WRITE).exit_code == 0
    for sql in (
        "UPDATE core.nber_turn_announcement SET announced_on = '2030-09-11'",
        "DELETE FROM core.nber_turn_announcement",
        "UPDATE core.nber_turn_event SET reason = 'x'",
        "DELETE FROM core.nber_turn_event",
    ):
        with psycopg.connect(indicator_db.dsn) as conn:
            with pytest.raises(psycopg.errors.RestrictViolation, match="append-only"):
                conn.execute(sql)
    assert _counts(indicator_db) == (1, 1)
