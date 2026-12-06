"""`fafnir indicators` against a database (ADR 0031 §2–§3; #334).

The commands on a SYNTHETIC inventory committed to a throwaway git repository:
a dry run writes nothing, not even a run row; off a terminal a write needs --yes;
a sync writes one event per change with the file's commit and is idempotent; a
series without a lag rule or bounds is refused while the rest is applied; a
retirement and a reclassification leave reads before their date unchanged; the
single changes print the inventory edit; and a purge refuses without a dump taken
after the series' last write, then deletes the series and keeps its events.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import types
from test.conftest import INDICATOR_TABLES
from test.fafnir import indicator_samples as samples

import pytest
from click.testing import CliRunner

from fafnir import cli

pytestmark = pytest.mark.integration

WRITE = ("--yes", "--reason", "synthetic test", "--pr", "7", "--by", "tester")
#: A single change: made ahead of its pull request, so no --pr.
SINGLE = ("--yes", "--reason", "synthetic test", "--by", "tester")


@pytest.fixture()
def run(indicator_db):
    """Invoke one ``fafnir indicators`` command; returns the click result."""

    def invoke(*args: str, input: str | None = None):
        return CliRunner().invoke(
            cli.indicators,
            list(args),
            obj={"config": types.SimpleNamespace(dsn=indicator_db.dsn)},
            input=input,
        )

    return invoke


@pytest.fixture()
def repo_dir(tmp_path):
    return tmp_path / "repo"


def _counts(db) -> dict:
    tables = INDICATOR_TABLES + ("ops.ingestion_run",)
    return {t: db.fetchval(f"SELECT count(*) FROM {t}") for t in tables}


def _json(result) -> dict:
    assert result.output.lstrip().startswith("{"), result.output
    return json.loads(result.output)


def _state_on(db, code: str, day: str) -> str:
    return db.fetchval(
        "SELECT state FROM core.indicator_lifecycle l JOIN core.indicator_series s "
        "USING (indicator_id) WHERE s.code = %s AND l.effective_from <= %s::date "
        "ORDER BY l.effective_from DESC LIMIT 1",
        (code, day),
    )


def _panel_on(db, code: str, day: str) -> str:
    return db.fetchval(
        "SELECT c.panel FROM core.indicator_classification c "
        "JOIN core.indicator_series s USING (indicator_id) "
        "WHERE s.code = %s AND c.is_record_of_use AND c.effective_from <= %s::date "
        "ORDER BY c.effective_from DESC LIMIT 1",
        (code, day),
    )


# -- sync -----------------------------------------------------------------
def test_a_dry_run_writes_nothing_not_even_a_run_row(run, indicator_db, repo_dir):
    path = samples.git_inventory(repo_dir)
    before = _counts(indicator_db)
    result = run("sync", "--inventory", str(path), "--dry-run", "--format", "json")
    assert result.exit_code == 0, result.output
    plan = _json(result)
    assert plan["dry_run"] is True and plan["applied"] is False
    assert plan["counts"]["add"] == 5
    assert _counts(indicator_db) == before


def test_off_a_terminal_a_write_needs_yes(run, indicator_db, repo_dir):
    path = samples.git_inventory(repo_dir)
    before = _counts(indicator_db)
    result = run("sync", "--inventory", str(path), "--reason", "x", "--pr", "7")
    assert result.exit_code == 2
    assert "--dry-run to see the plan, or --yes" in result.output
    no_reason = run("sync", "--inventory", str(path), "--yes", "--pr", "7")
    assert no_reason.exit_code == 2 and "--reason is required" in no_reason.output
    assert _counts(indicator_db) == before


def test_sync_writes_one_event_per_change_and_is_idempotent(
    run, indicator_db, repo_dir
):
    path = samples.git_inventory(repo_dir)
    commit = samples.head(repo_dir)
    result = run("sync", "--inventory", str(path), *WRITE, "--format", "json")
    assert result.exit_code == 0, result.output
    out = _json(result)
    assert out["applied"] is True and out["inventory_commit"] == commit
    assert len(out["event_ids"]) == 5

    events = indicator_db.fetchall(
        "SELECT command, action, code, actor, reason, pull_request, inventory_commit, "
        "authorisation FROM core.indicator_event ORDER BY event_id"
    )
    assert [(e["action"], e["code"]) for e in events] == [
        ("add", "EI_LEADING"),
        ("add", "TESTA"),
        ("add", "TESTW"),
        ("add", "TESTB"),
        ("add", "TESTD"),
    ]
    assert {
        (
            e["command"],
            e["actor"],
            e["reason"],
            e["pull_request"],
            e["inventory_commit"],
        )
        for e in events
    } == {("sync", "tester", "synthetic test", 7, commit)}

    testa = indicator_db.fetchone(
        "SELECT s.lag_rule_days, s.bound_low::text, s.bound_high::text, "
        "r.source_release_id, s.release_time_et::text, s.units "
        "FROM core.indicator_series s LEFT JOIN core.indicator_release r "
        "USING (release_id) WHERE code = 'TESTA'"
    )
    assert testa == {
        "lag_rule_days": 35,
        "bound_low": "0",
        "bound_high": "1000",
        "source_release_id": "50",
        "release_time_et": "08:30:00",
        "units": None,
    }
    assert indicator_db.fetchval(
        "SELECT inputs FROM core.indicator_series WHERE code = 'TESTD'"
    ) == ["indicator:TESTA", "indicator:TESTB"]
    assert (
        indicator_db.fetchval(
            "SELECT count(*) FROM core.indicator_lifecycle "
            "WHERE effective_from = '-infinity' AND state = 'active'"
        )
        == 5
    )
    # Canonical records for the four classified series, one empirical for TESTA.
    assert indicator_db.fetchall(
        "SELECT basis, count(*) AS n FROM core.indicator_classification "
        "GROUP BY basis ORDER BY basis"
    ) == [{"basis": "canonical", "n": 4}, {"basis": "empirical", "n": 1}]

    before = _counts(indicator_db)
    again = run("sync", "--inventory", str(path), *WRITE, "--format", "json")
    assert again.exit_code == 0, again.output
    assert _json(again)["counts"]["changes"] == 0
    assert _counts(indicator_db) == before

    status = run("status", "--inventory", str(path), "--format", "json")
    assert status.exit_code == 0 and _json(status)["in_sync"] is True
    assert {r["code"]: r["state"] for r in _json(status)["registry"]}[
        "TESTA"
    ] == "active"
    table = run("status", "--inventory", str(path))
    assert table.exit_code == 0, table.output
    assert "In sync with the inventory." in table.output


def test_a_series_without_bounds_is_refused_and_the_rest_applied(
    run, indicator_db, repo_dir
):
    text = samples.edit(samples.SAMPLE, "TESTB", 'bounds = ["-50", "50"]\n', "")
    # TESTD takes TESTB as an input; the registry does not check inputs are
    # registered (the loader does, EI-3), so it is applied.
    path = samples.git_inventory(repo_dir, text)
    result = run("sync", "--inventory", str(path), *WRITE)
    assert result.exit_code == 1
    assert "REFUSED TESTB: cannot be added active: no bounds" in result.output
    codes = {
        r["code"]
        for r in indicator_db.fetchall("SELECT code FROM core.indicator_series")
    }
    assert codes == {"EI_LEADING", "TESTA", "TESTW", "TESTD"}


def test_an_uncommitted_inventory_is_not_applied(run, indicator_db, repo_dir):
    path = samples.git_inventory(repo_dir)
    path.write_text(samples.SAMPLE + "# edited\n", encoding="utf-8")
    before = _counts(indicator_db)
    result = run("sync", "--inventory", str(path), *WRITE)
    assert result.exit_code == 1 and "uncommitted" in result.output
    assert _counts(indicator_db) == before
    # A dry run still shows the plan, and says the file is not committed.
    dry = _json(run("sync", "--inventory", str(path), "--dry-run", "--format", "json"))
    assert dry["inventory_dirty"] is True


def test_retire_and_reclassify_by_file_leave_earlier_reads_unchanged(
    run, indicator_db, repo_dir
):
    path = samples.git_inventory(repo_dir)
    assert run("sync", "--inventory", str(path), *WRITE).exit_code == 0

    text = samples.add_line(samples.SAMPLE, "TESTW", "retired_from = 2027-01-01")
    text = samples.edit(text, "TESTB", 'panel = "coincident"', 'panel = "lagging"')
    text = samples.add_line(text, "TESTB", "classification_from = 2027-03-01")
    samples.git_inventory(repo_dir, text)
    result = run("sync", "--inventory", str(path), *WRITE, "--format", "json")
    assert result.exit_code == 0, result.output
    assert [(c["code"], c["action"]) for c in _json(result)["changes"]] == [
        ("TESTW", "retire"),
        ("TESTB", "reclassify"),
    ]

    assert _state_on(indicator_db, "TESTW", "2026-12-31") == "active"
    assert _state_on(indicator_db, "TESTW", "2027-01-01") == "retired"
    assert _panel_on(indicator_db, "TESTB", "2027-02-28") == "coincident"
    assert _panel_on(indicator_db, "TESTB", "2027-03-01") == "lagging"
    # The event names the commit that carried the change.
    assert indicator_db.fetchval(
        "SELECT inventory_commit FROM core.indicator_event WHERE action = 'retire'"
    ) == samples.head(repo_dir)


def test_a_registered_series_missing_from_the_file_is_drift(
    run, indicator_db, repo_dir
):
    path = samples.git_inventory(repo_dir)
    assert run("sync", "--inventory", str(path), *WRITE).exit_code == 0
    # Cut the file at TESTB: TESTB and TESTD (which takes it as an input) go.
    head, _, _ = samples.SAMPLE.partition('[[series]]\ncode = "TESTB"')
    samples.git_inventory(repo_dir, head.rstrip() + "\n")
    result = run("sync", "--inventory", str(path), "--dry-run")
    assert result.exit_code == 1
    assert "Registered but not in the inventory" in result.output
    assert "TESTB" in result.output and "TESTD" in result.output


# -- single changes -------------------------------------------------------
def test_the_single_changes_print_the_edit_and_record_no_commit(
    run, indicator_db, repo_dir
):
    path = samples.git_inventory(repo_dir)
    add = run("add", "TESTB", "--inventory", str(path), *SINGLE, "--format", "json")
    assert add.exit_code == 0, add.output
    out = _json(add)
    assert '[[series]]\ncode = "TESTB"' in out["inventory_edit"]
    again = run("add", "TESTB", "--inventory", str(path), *SINGLE)
    assert again.exit_code == 1 and "already registered" in again.output

    retire = run("retire", "TESTB", "--from", "2027-01-01", *SINGLE)
    assert retire.exit_code == 0, retire.output
    assert "retired_from = 2027-01-01" in retire.output
    assert _state_on(indicator_db, "TESTB", "2027-01-01") == "retired"

    move = run(
        "reclassify", "TESTB", "--panel", "lagging", "--from", "2027-02-01", *SINGLE
    )
    assert move.exit_code == 0, move.output
    assert 'panel = "lagging"' in move.output

    events = indicator_db.fetchall(
        "SELECT command, action, inventory_commit, pull_request FROM "
        "core.indicator_event ORDER BY event_id"
    )
    assert [(e["command"], e["action"]) for e in events] == [
        ("add", "add"),
        ("retire", "retire"),
        ("reclassify", "reclassify"),
    ]
    assert {e["inventory_commit"] for e in events} == {None}
    assert {e["pull_request"] for e in events} == {None}

    # Until the file says so, sync reports the two apart and refuses to undo it.
    dry = run("sync", "--inventory", str(path), "--dry-run")
    assert dry.exit_code == 1 and "REFUSED TESTB" in dry.output


# -- purge ----------------------------------------------------------------
def _dump(dsn: str, directory, name: str) -> None:
    """A logical dump of the indicator tables, as pg_dump writes one."""
    tables = [arg for t in INDICATOR_TABLES for arg in ("-t", t)]
    subprocess.run(
        ["pg_dump", "-d", dsn, "-Fc", "-f", str(directory / name), *tables],
        check=True,
        capture_output=True,
    )


def test_purge_needs_retirement_and_a_dump_after_the_last_write(
    run, indicator_db, repo_dir, tmp_path
):
    assert shutil.which("pg_dump"), "the purge test needs pg_dump on PATH"
    path = samples.git_inventory(repo_dir)
    assert run("sync", "--inventory", str(path), *WRITE).exit_code == 0
    backups = tmp_path / "backups"
    backups.mkdir()
    purge = ("purge", "TESTW", "--confirm", "TESTW", "--backup-dir", str(backups))

    wrong = run("purge", "TESTW", "--confirm", "TESTX", "--dry-run")
    assert wrong.exit_code == 2 and "--confirm must repeat" in wrong.output

    active = run(*purge, "--yes", "--reason", "x")
    assert active.exit_code == 1 and "not retired" in active.output

    assert run("retire", "TESTW", "--from", "2027-01-01", *SINGLE).exit_code == 0
    no_dump = run(*purge, "--yes", "--reason", "x", "--format", "json")
    assert no_dump.exit_code == 1
    assert "no logical dump" in _json(no_dump)["refusals"][0]

    # A dump taken before the last write does not count.
    _dump(indicator_db.dsn, backups, "fafnir_old.dump")
    time.sleep(1.1)
    indicator_db.execute(
        "INSERT INTO core.indicator_event (actor, command, action, code, change, reason) "
        "VALUES ('tester', 'add', 'update', 'TESTW', '{}', 'a later write')"
    )
    stale = _json(run(*purge, "--dry-run", "--format", "json"))
    assert stale["dumps_passed_over"][0]["file"] == "fafnir_old.dump"
    assert "not after the series' last write" in stale["dumps_passed_over"][0]["reason"]

    time.sleep(1.1)
    _dump(indicator_db.dsn, backups, "fafnir_new.dump")
    dry = run(*purge, "--dry-run", "--format", "json")
    assert dry.exit_code == 0, dry.output
    assert _json(dry)["would_delete"]["core.indicator_lifecycle"] == 2
    assert (
        indicator_db.fetchval(
            "SELECT count(*) FROM core.indicator_series WHERE code = 'TESTW'"
        )
        == 1
    )

    done = run(
        *purge,
        "--yes",
        "--reason",
        "synthetic purge",
        "--by",
        "tester",
        "--format",
        "json",
    )
    assert done.exit_code == 0, done.output
    out = _json(done)
    assert out["purged"] is True
    assert out["deleted"]["core.indicator_series"] == 1
    assert (
        indicator_db.fetchval(
            "SELECT count(*) FROM core.indicator_series WHERE code = 'TESTW'"
        )
        == 0
    )
    # The events stay, with the purge's own.
    actions = [
        r["action"]
        for r in indicator_db.fetchall(
            "SELECT action FROM core.indicator_event WHERE code = 'TESTW' ORDER BY event_id"
        )
    ]
    assert actions == ["add", "retire", "update", "purge"]

    # The file still lists it: the sync refuses to register the code again.
    again = run("sync", "--inventory", str(path), "--dry-run")
    assert (
        again.exit_code == 1
        and "a purged code is never registered again" in again.output
    )
