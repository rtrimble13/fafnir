"""`fafnir security set-cik` and the hold it puts on core.security.cik (0073).

A ticker another registrant takes later can leave the old row with the new
holder's CIK (old Healthcare Realty, 13189, carried today's HR's 1360604). The
command corrects the master CIK, records it in ops.security_cik_change, and the
FMP security-master upsert and a cross-vendor merge's identity adoption keep it.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.db import repository as repo


def _security(db, *, symbol="HRX", cik="0001360604"):
    return repo.upsert_security(
        db, primary_symbol=symbol, company_name="Healthcare Realty", cik=cik
    )


def _cik(db, sid):
    return db.fetchval("SELECT cik FROM core.security WHERE security_id = %s", (sid,))


def test_normalize_cik():
    assert repo.normalize_cik("899749") == "0000899749"
    assert repo.normalize_cik(" CIK 0000899749 ") == "0000899749"
    for bad in ("", "abc", "12345678901", "0", "89974-9"):
        with pytest.raises(repo.OverrideRefused):
            repo.normalize_cik(bad)


@pytest.mark.integration
def test_set_records_the_change_and_is_idempotent(db):
    sid = _security(db)
    change = repo.set_security_cik(
        db, sid, "899749", note="10-K names CIK 899749", created_by="claude"
    )
    assert change is not None and _cik(db, sid) == "0000899749"
    (c,) = repo.security_cik_changes(db, security_id=sid)
    assert (c["old_cik"], c["new_cik"], c["created_by"]) == (
        "0001360604",
        "0000899749",
        "claude",
    )
    # the same CIK again changes nothing and records nothing
    again = repo.set_security_cik(db, sid, "0000899749", note="x", created_by="c")
    assert again is None
    assert len(repo.security_cik_changes(db, security_id=sid)) == 1


@pytest.mark.integration
def test_set_refuses_without_a_note_or_a_security(db):
    sid = _security(db)
    with pytest.raises(repo.OverrideRefused):
        repo.set_security_cik(db, sid, "899749", note="  ", created_by="claude")
    with pytest.raises(repo.OverrideRefused):
        repo.set_security_cik(db, 987654321, "899749", note="n", created_by="claude")
    assert _cik(db, sid) == "0001360604"


@pytest.mark.integration
def test_the_master_load_and_a_merge_keep_a_cik_a_person_set(db):
    held = _security(db, symbol="HRX")
    free = _security(db, symbol="HRY")
    repo.set_security_cik(db, held, "899749", note="10-K", created_by="claude")
    # the FMP master load sends today's holder's CIK again
    for sym in ("HRX", "HRY"):
        repo.upsert_security(
            db, primary_symbol=sym, company_name="Healthcare Realty", cik="0000000042"
        )
    assert _cik(db, held) == "0000899749"
    assert _cik(db, free) == "0000000042"
    # a cross-vendor merge's identity adoption keeps it too, and still takes the rest
    repo.adopt_identity(
        db, held, company_name="HR NEW", cusip="X1", isin=None, cik="0000000077"
    )
    row = db.fetchone(
        "SELECT cik, company_name, cusip FROM core.security WHERE security_id = %s",
        (held,),
    )
    assert (row["cik"], row["company_name"], row["cusip"]) == (
        "0000899749",
        "HR NEW",
        "X1",
    )
    repo.adopt_identity(db, free, company_name=None, cusip=None, isin=None, cik="77")
    assert _cik(db, free) == "77"


def _rc(tmp_path, monkeypatch, db):
    monkeypatch.setenv("FAFNIR_DSN", db.dsn)
    rc = tmp_path / "fafnirrc"
    rc.write_text("")
    return ["--config", str(rc)]


@pytest.mark.integration
def test_cli_dry_run_then_set(db, tmp_path, monkeypatch):
    sid = _security(db)
    base = [*_rc(tmp_path, monkeypatch, db), "security", "set-cik"]
    base += ["--security-id", str(sid), "--cik", "899749"]
    note = ["-m", "10-K 0000950144-04-001618 is filed by CIK 899749", "--by", "claude"]
    out = CliRunner().invoke(cli.main, [*base, *note, "--dry-run"])
    assert out.exit_code == 0, out.output
    assert "master CIK 0001360604 -> 0000899749" in out.output
    assert "Dry run: 1 security's CIK would change. Nothing changed." in out.output
    assert _cik(db, sid) == "0001360604"
    assert repo.security_cik_changes(db, security_id=sid) == []

    out = CliRunner().invoke(cli.main, [*base, *note, "--yes"])
    assert out.exit_code == 0, out.output
    assert _cik(db, sid) == "0000899749"
    (c,) = repo.security_cik_changes(db, security_id=sid)
    assert c["ingestion_run_id"] is not None
    assert f"ops.security_cik_change {c['change_id']}" in out.output

    out = CliRunner().invoke(cli.main, [*base, *note, "--dry-run"])
    assert out.exit_code == 0 and "Nothing to change" in out.output
    assert "Set before: 0001360604 -> 0000899749 by claude" in out.output


@pytest.mark.integration
def test_cli_refuses_a_bad_cik_or_security(db, tmp_path, monkeypatch):
    sid = _security(db)
    args = [*_rc(tmp_path, monkeypatch, db), "security", "set-cik"]
    args += ["-m", "n", "--dry-run", "--security-id"]
    out = CliRunner().invoke(cli.main, [*args, str(sid), "--cik", "abc"])
    assert out.exit_code != 0 and "Not a CIK" in out.output
    out = CliRunner().invoke(cli.main, [*args, "987654321", "--cik", "899749"])
    assert out.exit_code != 0 and "No security 987654321" in out.output
