"""FINRA's short interest archive (factor library FL-0, migration 0076).

What can go silently wrong here, and so what is tested:

* a position read before it was published (look-ahead), in the loader's dates and in
  `mart.fn_short_interest_as_of`;
* a ticker matched to the issuer that holds it today, not to the one that held it on
  the settlement date;
* a file FINRA replaced overwriting the one it replaced;
* the file not kept byte for byte, when FINRA no longer has it;
* a late file nobody hears about.

Every position below is SYNTHETIC. The calendar the fixture seeds covers 2023 and
2024. January 2024: Friday the 12th is the mid-month settlement date (Monday the 15th
was a holiday), Wednesday the 31st the month's last.
"""

from __future__ import annotations

import gzip
import hashlib
from datetime import date, datetime, timezone
from decimal import Decimal

import psycopg
import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.db.connection import Database
from fafnir.dq import checks
from fafnir.dq import recheck as rc
from fafnir.ingest import short_interest as si
from fafnir.sources import finra
from fafnir.sources.base import SourceError, TransientSourceError

HEADER = (
    "accountingYearMonthNumber|symbolCode|issueName|issuerServicesGroupExchangeCode|"
    "marketClassCode|currentShortPositionQuantity|previousShortPositionQuantity|"
    "stockSplitFlag|averageDailyVolumeQuantity|daysToCoverQuantity|revisionFlag|"
    "changePercent|changePreviousNumber|settlementDate"
)
JAN12, JAN31 = date(2024, 1, 12), date(2024, 1, 31)
#: The seventh session after each.
NOON = datetime(2024, 1, 29, 12, tzinfo=timezone.utc)
JAN24, FEB09 = date(2024, 1, 24), date(2024, 2, 9)


def _file(settled: date, *rows: str, header: str = HEADER) -> bytes:
    lines = [header] + [r.replace("DATE", settled.isoformat()) for r in rows]
    return ("\r\n".join(lines) + "\r\n").encode()


def _row(symbol="ZZA", now=1000, before=900, adv=500, dtc="2.00", split="", rev=""):
    return (
        f'20240112|{symbol}|Synthetic "{symbol}" Inc|A|NYSE|{now}|{before}|{split}|'
        f"{adv}|{dtc}|{rev}|11.11|{now - before}|DATE"
    )


class Finra:
    """A stand-in for the client: serves what it is given, by settlement date."""

    def __init__(self, files: dict[date, bytes | Exception]):
        self.files = files
        self.asked: list[date] = []
        self.bytes_downloaded = 0

    def download(self, settled, *, unless=(), modified_since=None):
        self.asked.append(settled)
        got = self.files.get(settled)
        if got is None:
            raise finra.FinraNotFound(str(settled))
        if isinstance(got, Exception):
            raise got
        if hashlib.sha256(got).hexdigest() in set(unless):
            return None
        return finra.Download(finra.file_name(settled), got, None)


# ---------------------------------------------------------------------------
# The file
# ---------------------------------------------------------------------------
def test_a_row_is_read_as_published():
    got = finra.parse(_file(JAN12, _row(split="S", rev="R"), _row("ZZB", adv=0)))
    assert got.settlement_date == JAN12 and not got.rejected
    first = got.rows[0]
    assert first == finra.ShortInterestRow(
        2, "ZZA", 'Synthetic "ZZA" Inc', "A", "NYSE",
        1000, 900, 500, Decimal("2.00"), True, True,
    )  # fmt: skip
    assert (got.rows[1].line_no, got.rows[1].is_split) == (3, False)


def test_a_quoted_file_reads_as_an_unquoted_one():
    """FINRA has quoted every field since the file of 2026-09-15."""
    plain = _file(JAN12, _row().replace('"', ""), _row("ZZB").replace('"', ""))
    lines = plain.decode().split("\r\n")[:-1]
    quoted = "\n".join(
        "|".join(f'"{v}"' if v else "" for v in line.split("|")) for line in lines
    )
    assert finra.parse(quoted.encode()) == finra.parse(plain)


def test_an_unreadable_row_is_set_aside_and_the_rest_stand():
    got = finra.parse(
        _file(
            JAN12,
            _row(),
            _row("ZZB").replace("|1000|", "|x|"),
            _row("ZZC") + "|extra",
            _row("ZZD").replace("|1000|", "|-5|"),
        )
    )
    assert [r.symbol for r in got.rows] == ["ZZA"]
    assert [r.line_no for r in got.rejected] == [3, 4, 5]
    assert got.rejected[0].reason == "not a number"


@pytest.mark.parametrize(
    "content, said",
    [
        (b"<html>maintenance</html>", "no column"),
        (_file(JAN12, header=HEADER), "no readable row"),
        (_file(JAN12, _row(), _row().replace("DATE", "2024-01-31")), "more than one"),
    ],
)
def test_what_is_not_a_short_interest_file_is_refused(content, said):
    with pytest.raises(finra.FinraFormatError, match=said):
        finra.parse(content)


class _Session:
    def __init__(self, *answers):
        self.answers = list(answers)

    def get(self, url, **kwargs):
        status, body = self.answers.pop(0)
        resp = type("R", (), {})()
        resp.status_code, resp.content, resp.headers = status, body, {}
        return resp


def _client(*answers):
    return finra.FinraClient(session=_Session(*answers), sleep=lambda s: None)


def test_the_client_tells_absent_from_refused_from_down():
    with pytest.raises(finra.FinraNotFound):
        _client((403, b"<Code>AccessDenied</Code>")).download(JAN12)
    with pytest.raises(SourceError) as refused:
        _client((403, b"<html>blocked</html>")).download(JAN12)
    assert not isinstance(refused.value, (finra.FinraNotFound, TransientSourceError))
    with pytest.raises(TransientSourceError):
        _client(*[(503, b"")] * 4).download(JAN12)
    assert _client((503, b""), (200, b"x")).download(JAN12).content == b"x"
    assert _client((304, b"")).download(JAN12, modified_since=NOON) is None
    held = hashlib.sha256(b"x").hexdigest()
    assert _client((200, b"x")).download(JAN12, unless=[held]) is None


# ---------------------------------------------------------------------------
# The archive
# ---------------------------------------------------------------------------
@pytest.fixture()
def archive(db):
    """``db``, with the archive emptied again: 0076's down migration refuses while
    it holds a file, and test_migrations.py rolls the last migration back."""
    yield db
    db.execute("TRUNCATE landing.short_interest_file CASCADE")


def _files(db):
    return [
        (r["settlement_date"], r["published_date"], r["published_source"])
        for r in db.fetchall(
            "SELECT * FROM landing.short_interest_file ORDER BY file_id"
        )
    ]


@pytest.mark.integration
def test_the_schedule_is_the_15th_and_the_months_end_on_sessions(archive):
    got = archive.fetchall(
        "SELECT * FROM mart.fn_short_interest_schedule('2024-01-10', '2024-04-10')"
    )
    assert [(r["settlement_date"], r["expected_date"]) for r in got] == [
        (JAN12, JAN24),  # the 15th was a holiday
        (JAN31, FEB09),
        (date(2024, 2, 15), date(2024, 2, 27)),
        (date(2024, 2, 29), date(2024, 3, 11)),
        (date(2024, 3, 15), date(2024, 3, 26)),
        (date(2024, 3, 28), date(2024, 4, 9)),  # the 29th was Good Friday
    ]


@pytest.mark.integration
def test_a_file_is_kept_byte_for_byte_and_dated_by_its_publication(archive):
    db = archive
    raw = _file(JAN12, _row(), _row("ZZB"))
    client = Finra({JAN12: raw})
    # The first load is a backfill: its file is dated by the schedule, not today.
    si.load_short_interest(db, client, since=date(2024, 1, 1), seen_on=date(2024, 3, 1))
    assert _files(db) == [(JAN12, JAN24, "scheduled")]
    held = db.fetchone("SELECT * FROM landing.short_interest_file")
    assert gzip.decompress(held["content"]) == raw
    assert (held["bytes"], held["rows"]) == (len(raw), 2)
    # The nightly sees the next one appear on the Monday after its publication.
    client.files[JAN31] = _file(JAN31, _row(now=1200, before=1000))
    result = si.load_short_interest(db, client, seen_on=date(2024, 2, 12))
    assert _files(db)[1] == (JAN31, FEB09, "scheduled")
    assert [f.settlement_date for f in result.of("stored")] == [JAN31]
    # Again: nothing to do.
    again = si.load_short_interest(db, client, seen_on=date(2024, 2, 12))
    assert not again.of("stored", "replaced") and len(_files(db)) == 2
    # A nightly that first sees a file weeks late takes it as known from then.
    client.files[date(2024, 2, 15)] = _file(date(2024, 2, 15), _row())
    si.load_short_interest(db, client, seen_on=date(2024, 5, 1))
    assert _files(db)[2] == (date(2024, 2, 15), date(2024, 5, 1), "observed")


@pytest.mark.integration
def test_a_replaced_file_is_a_second_version_known_from_when_it_was_seen(archive):
    db = archive
    client = Finra({JAN12: _file(JAN12, _row(now=1000))})
    si.load_short_interest(db, client, since=JAN12, seen_on=JAN24)
    client.files[JAN12] = _file(JAN12, _row(now=1500))
    result = si.load_short_interest(db, client, seen_on=date(2024, 1, 30))
    assert [f.outcome for f in result.files if f.settlement_date == JAN12] == [
        "replaced"
    ]
    as_of = "SELECT short_position FROM mart.fn_short_interest_as_of(%s)"
    assert db.fetchall(as_of, (date(2024, 1, 23),)) == []  # settled, not published
    assert db.fetchval(as_of, (JAN24,)) == 1000
    assert db.fetchval(as_of, (date(2024, 1, 29),)) == 1000
    assert db.fetchval(as_of, (date(2024, 1, 30),)) == 1500
    now = db.fetchall("SELECT short_position FROM mart.v_short_interest")
    assert [r["short_position"] for r in now] == [1500]


@pytest.mark.integration
def test_a_symbol_is_the_security_that_held_it_on_the_settlement_date(archive):
    db = archive
    ids = [
        db.fetchval(
            "INSERT INTO core.security (primary_symbol, company_name, exchange_code, source) "
            "VALUES (%s, %s, 'NYSE', 'fmp') RETURNING security_id",
            (symbol, symbol),
        )
        for symbol in ("ZZOLD", "ZZA", "ZZK.B")
    ]
    db.execute(
        "INSERT INTO core.symbol_xref (security_id, symbol, valid_from, valid_to) "
        "VALUES (%s, 'ZZA', '2010-01-01', '2024-01-20'), (%s, 'ZZA', '2024-01-21', NULL), "
        "(%s, 'ZZK.B', '2010-01-01', NULL)",
        ids,
    )
    client = Finra(
        {
            JAN12: _file(JAN12, _row(), _row("ZZKB"), _row("ZZOTC")),
            JAN31: _file(JAN31, _row()),
        }
    )
    si.load_short_interest(db, client, since=JAN12, seen_on=date(2024, 3, 1))
    got = db.fetchall(
        "SELECT settlement_date, symbol, security_id FROM mart.v_short_interest "
        "ORDER BY 1, 2"
    )
    assert [(r["settlement_date"], r["symbol"], r["security_id"]) for r in got] == [
        (JAN12, "ZZA", ids[0]),
        (JAN12, "ZZKB", ids[2]),  # FINRA writes a share class unpunctuated
        (JAN12, "ZZOTC", None),
        (JAN31, "ZZA", ids[1]),
    ]


@pytest.mark.integration
def test_one_bad_file_leaves_the_others_and_a_bad_row_is_flagged(archive):
    db = archive
    client = Finra(
        {
            JAN12: _file(JAN31, _row()),  # served under the wrong date
            JAN31: _file(JAN31, _row(), _row("ZZB").replace("|1000|", "|x|")),
        }
    )
    result = si.load_short_interest(db, client, since=JAN12, seen_on=date(2024, 2, 20))
    assert [(f.settlement_date, f.outcome) for f in result.files] == [
        (JAN12, "failed"),
        (JAN31, "stored"),
        (date(2024, 2, 15), "not_found"),
    ]
    assert "describes 2024-01-31" in result.failed[0].error
    flag = db.fetchone(
        "SELECT * FROM ops.data_quality_flag WHERE check_name = 'short_interest_rejected'"
    )
    assert flag["record_key"] == {"file_name": "shrt20240131.csv"}
    run = db.fetchone("SELECT * FROM ops.ingestion_run")
    assert (run["rows_inserted"], run["rows_quarantined"]) == (1, 1)
    assert run["params"]["outcomes"]["failed"] == 1


@pytest.mark.integration
def test_files_saved_earlier_fill_what_the_archive_lacks(archive, tmp_path):
    db = archive
    raw = {d: _file(d, _row()) for d in (JAN12, JAN31)}
    si.load_short_interest(
        db, Finra({JAN31: _file(JAN31, _row(now=7))}), since=JAN31, seen_on=FEB09
    )
    (tmp_path / "shrt20240112.csv.gz").write_bytes(gzip.compress(raw[JAN12]))
    (tmp_path / "shrt20240131.csv").write_bytes(raw[JAN31])
    lines = [
        f"shrt{d:%Y%m%d}.csv,{hashlib.sha256(raw[d]).hexdigest()},2024-01-25T01:02:03+00:00"
        for d in raw
    ]
    manifest = tmp_path / "manifest.csv"
    manifest.write_text("\n".join(["file_name,sha256,last_modified", *lines]) + "\n")
    result = si.load_short_interest(db, from_dir=tmp_path, seen_on=date(2024, 6, 3))
    assert [(f.settlement_date, f.outcome) for f in result.files] == [
        (JAN12, "stored"),
        (JAN31, "unchanged"),
    ]
    assert _files(db)[1] == (JAN12, JAN24, "scheduled")
    # A file changed since the manifest was written is refused before any is loaded.
    (tmp_path / "shrt20240131.csv").write_bytes(raw[JAN31] + b"x")
    with pytest.raises(ValueError, match="does not match"):
        si.saved_files(tmp_path)


@pytest.mark.integration
def test_a_dry_run_writes_nothing(archive):
    client = Finra({JAN12: _file(JAN12, _row())})
    result = si.load_short_interest(
        archive, client, since=JAN12, seen_on=JAN24, dry_run=True
    )
    assert result.files[0].outcome == "stored"
    assert archive.fetchval("SELECT count(*) FROM landing.short_interest_file") == 0
    assert archive.fetchval("SELECT count(*) FROM ops.ingestion_run") == 0


@pytest.mark.integration
def test_the_command_reports_an_outage_as_one(archive, migrated_dsn, monkeypatch):
    down = Finra({d: TransientSourceError("down") for d in (JAN12, JAN31)})
    monkeypatch.setattr(finra, "FinraClient", lambda: down)
    monkeypatch.setattr(si, "eastern_today", lambda: date(2024, 2, 9))
    monkeypatch.setenv("FAFNIR_DSN", migrated_dsn)
    args = ["ingest", "short-interest", "--since", "2024-01-10"]
    result = CliRunner().invoke(cli.main, args)
    assert result.exit_code == cli.EX_TEMPFAIL, result.output
    down.files = {JAN12: _file(JAN12, _row())}
    result = CliRunner().invoke(cli.main, args)
    assert result.exit_code == 0, result.output
    assert "2024-01-12 stored: 1 rows" in result.output
    assert "not at FINRA: 1 settlement date(s)" in result.output


# ---------------------------------------------------------------------------
# The check, and the way down
# ---------------------------------------------------------------------------
@pytest.mark.integration
def test_a_late_file_is_flagged_until_it_is_loaded(archive):
    db = archive
    assert checks.check_short_interest_missing(db) == 0  # never begun: not judged
    client = Finra({JAN12: _file(JAN12, _row()), JAN31: _file(JAN31, _row())})
    feb15 = date(2024, 2, 15)
    client.files[feb15] = _file(feb15, _row())
    del client.files[JAN31]
    si.load_short_interest(db, client, since=JAN12, seen_on=date(2024, 3, 1))
    checks.check_short_interest_missing(db)
    keys = [
        r["record_key"]["settlement_date"]
        for r in db.fetchall(
            "SELECT record_key FROM ops.data_quality_flag "
            "WHERE check_name = 'short_interest_missing' ORDER BY dq_flag_id"
        )
    ]
    # Every date the calendar has since the first file held, and none before it.
    assert "2024-01-31" in keys and "2024-02-15" not in keys
    assert min(keys) == "2024-01-31"
    assert checks.check_short_interest_missing(db) == 0  # once per condition
    client.files[JAN31] = _file(JAN31, _row())
    si.load_short_interest(db, client, since=JAN12, seen_on=date(2024, 3, 4))
    assert rc.recheck(db, checks=["short_interest_missing"])[0].stale == 1


@pytest.mark.integration
def test_the_down_migration_refuses_to_drop_the_only_copy(archive, migrated_dsn):
    from fafnir.db import migrate as m

    si.load_short_interest(
        archive, Finra({JAN12: _file(JAN12, _row())}), since=JAN12, seen_on=JAN24
    )
    (mig,) = [x for x in m.discover_migrations() if x.name.endswith("short_interest")]
    with Database(migrated_dsn) as other:
        with pytest.raises(psycopg.errors.RaiseException, match="1 short interest"):
            other.execute_script(mig.down_path.read_text())
