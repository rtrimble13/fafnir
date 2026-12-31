"""Classification history from EDGAR (ADR 0028, migration 0052).

The interval rules are tested as pure functions first, because they decide every
code the factor model will use; then the loader against a fake EDGAR and a real
database (FAFNIR_TEST_DSN): what it lands, what it builds, what it refuses to move,
what a dry run leaves, and the point-in-time read. Every security, CIK and filing
here is SYNTHETIC; the recorded public files are in test_sources_edgar.py.
"""

from __future__ import annotations

import gzip
from datetime import date, timedelta

import psycopg
import pytest

from fafnir.db import repository as repo
from fafnir.dq import checks
from fafnir.dq import recheck as dq_recheck
from fafnir.ingest import classification as cls
from fafnir.ingest.classification import Interval, build_intervals, for_security
from fafnir.sources.base import SourceError, TransientSourceError
from fafnir.sources.edgar import EdgarClient, IndexEntry, ParsedHeader

D = date


# =============================================================================
# The interval rules (pure)
# =============================================================================
def _iv(code, start, end, how="filed", ref=None):
    return Interval(code, start, end, how, ref or f"ref-{code}-{start}")


def test_a_run_of_one_code_is_one_open_interval():
    got = build_intervals(
        [
            (D(2000, 3, 1), "a1", "3571"),
            (D(2000, 6, 1), "a2", "3571"),
            (D(2000, 9, 1), "a3", "3571"),
        ]
    )
    assert got == [Interval("3571", D(2000, 3, 1), None, "filed", "a1")]


def test_a_change_opens_on_its_filing_date_and_closes_the_one_before():
    got = build_intervals(
        [
            (D(1998, 3, 30), "a1", "2731"),
            (D(1999, 3, 30), "a2", "2731"),
            (D(2000, 3, 29), "a3", "5961"),
        ]
    )
    assert got == [
        Interval("2731", D(1998, 3, 30), D(2000, 3, 28), "filed", "a1"),
        Interval("5961", D(2000, 3, 29), None, "filed", "a3"),
    ]


def test_a_change_and_a_change_back_are_three_intervals():
    got = build_intervals(
        [
            (D(2001, 1, 10), "a1", "3220"),
            (D(2001, 4, 10), "a2", "3661"),
            (D(2001, 7, 10), "a3", "3220"),
        ]
    )
    assert [(i.code, i.valid_from, i.valid_to) for i in got] == [
        ("3220", D(2001, 1, 10), D(2001, 4, 9)),
        ("3661", D(2001, 4, 10), D(2001, 7, 9)),
        ("3220", D(2001, 7, 10), None),
    ]


def test_a_gap_in_filings_and_a_header_without_a_code_change_nothing():
    got = build_intervals(
        [
            (D(2001, 1, 10), "a1", "3220"),
            (D(2003, 1, 10), "a2", None),  # a header that gave no code
            (D(2006, 1, 10), "a3", "3220"),  # three years without a filing
        ]
    )
    assert got == [Interval("3220", D(2001, 1, 10), None, "filed", "a1")]


def test_headers_of_one_day_that_disagree_change_the_code_only_if_none_shows_it():
    base = [(D(2001, 1, 10), "a1", "3220")]
    # One header that day still shows the code in force: no change is dated yet.
    kept = build_intervals(
        base + [(D(2001, 5, 1), "b1", "3661"), (D(2001, 5, 1), "b2", "3220")]
    )
    assert [i.code for i in kept] == ["3220"]
    # None does: the day's most frequent code takes over, the lowest on a tie.
    moved = build_intervals(
        base
        + [
            (D(2001, 5, 1), "c9", "3661"),
            (D(2001, 5, 1), "c2", "3357"),
            (D(2001, 5, 1), "c1", "3661"),
        ]
    )
    assert [(i.code, i.source_ref) for i in moved] == [("3220", "a1"), ("3661", "c1")]
    tie = build_intervals(
        [(D(2001, 5, 1), "x2", "3661"), (D(2001, 5, 1), "x1", "3357")]
    )
    assert [i.code for i in tie] == ["3357"]
    # The order headers arrive in does not matter.
    assert build_intervals(reversed(base + [(D(2001, 5, 1), "c9", "3661")])) == (
        build_intervals(base + [(D(2001, 5, 1), "c9", "3661")])
    )


def test_a_security_that_traded_first_gets_the_earliest_code_carried_back():
    filed = build_intervals(
        [(D(2003, 3, 1), "a1", "7372"), (D(2010, 3, 1), "a2", "6199")]
    )
    got = for_security(filed, D(1999, 6, 1))
    assert got[0] == Interval(
        "7372", D(1999, 6, 1), D(2003, 2, 28), "carried_back", "a1"
    )
    assert got[1:] == filed
    # Trading that starts on or after the first filing carries nothing back.
    assert for_security(filed, D(2003, 3, 1)) == filed
    assert for_security(filed, None) == filed
    assert for_security([], D(1999, 6, 1)) == []


# =============================================================================
# The loader, against a fake EDGAR and the database
# =============================================================================
HEADER = """<SEC-DOCUMENT>{acc}.txt : {day}
<SEC-HEADER>{acc}.hdr.sgml : {day}
ACCESSION NUMBER:\t\t{acc}
CONFORMED SUBMISSION TYPE:\t{form}
FILED AS OF DATE:\t\t{day}

FILER:

\tCOMPANY DATA:\t
\t\tCOMPANY CONFORMED NAME:\t\t\tSYNTHETIC CO {cik}
\t\tCENTRAL INDEX KEY:\t\t\t{cik10}
\t\tSTANDARD INDUSTRIAL CLASSIFICATION:\tSYNTHETIC [{sic}]
</SEC-HEADER>
<DOCUMENT>
"""

INDEX_HEAD = (
    "Description:           Master Index of EDGAR Dissemination Feed by Form Type\n"
    "Last Data Received:    synthetic\n\n"
    "Form Type   Company Name   CIK   Date Filed  File Name\n" + "-" * 140 + "\n"
)


#: The head of a ``company`` index: the company first, the form type at the column
#: of its heading (as EDGAR publishes the daily indexes from 2026-12-07).
COMPANY_HEAD = (
    "Description:           Daily Index of EDGAR Dissemination Feed by Company Name\n"
    "Last Data Received:    synthetic\n\n"
    + f"{'Company Name':<62}Form Type   CIK\n      Date Filed  File Name\n"
    + "-" * 140
    + "\n"
)


#: EDGAR's answer for a file it does not hold (the body of a real 403, 2026-12-04).
S3_ACCESS_DENIED = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>AccessDenied</Code>'
    b"<Message>Access Denied</Message><RequestId>X</RequestId></Error>"
)


class FakeEdgar:
    """EDGAR as the tests want it: filings by quarter, and the headers they carry.
    ``filings`` are ``(cik, form, filing_date, accession, sic)``; ``sic`` None
    makes a header with no classification field."""

    def __init__(self, filings):
        self.filings = list(filings)
        self.requests = []
        # How a file EDGAR does not hold is answered: 404, or 403 with the
        # archive's AccessDenied document, as the real EDGAR does (2026-12-04).
        self.missing = 404
        # Accession -> how many more requests for it answer 502 (the client makes
        # four a read): 4 fails one read, a large number every read (#322).
        self.failing: dict[str, int] = {}
        # Quarters whose quarterly index EDGAR serves with its header and no line,
        # as it serves 2012 Q2-Q4 (2026-12-09); their daily indexes are whole.
        self.empty_quarters: set[tuple[int, int]] = set()
        # The kinds of daily index EDGAR publishes: from 2026-12-07, ``company``
        # alone.
        self.daily_kinds = {"form"}

    def _missing(self):
        if self.missing == 403:
            return _Resp(403, S3_ACCESS_DENIED)
        return _Resp(404)

    def _index(self, rows) -> bytes:
        lines = [
            f"{form:<17}SYNTHETIC CO {cik:<49}{cik:<12}{day:%Y-%m-%d}  "
            f"edgar/data/{cik}/{acc}.txt"
            for cik, form, day, acc, _ in rows
        ]
        return (INDEX_HEAD + "\n".join(lines) + "\n").encode("latin-1")

    def get(self, url, headers=None, timeout=None, stream=False):
        self.requests.append(url)
        if "/full-index/" in url:
            year, q = url.split("/full-index/")[1].split("/")[:2]
            year, q = int(year), int(q[3])
            rows = [f for f in self.filings if cls.quarter_of(f[2]) == (year, q)]
            if (year, q) in self.empty_quarters:
                rows = []
            return _Resp(200, gzip.compress(self._index(rows)))
        if "/daily-index/" in url:
            day = D(*map(int, (url[-12:-8], url[-8:-6], url[-6:-4])))
            kind = url.rsplit("/", 1)[1].split(".")[0]
            rows = [f for f in self.filings if f[2] == day]
            if not rows or kind not in self.daily_kinds:
                return self._missing()
            if kind == "company":
                lines = [
                    f"{'SYNTHETIC CO ' + cik:<62}{form:<17}{cik:<12}{day:%Y%m%d}    "
                    f"edgar/data/{cik}/{acc}.txt"
                    for cik, form, day, acc, _ in rows
                ]
                return _Resp(200, (COMPANY_HEAD + "\n".join(lines) + "\n").encode())
            text = (
                self._index(rows).decode().replace(f"{day:%Y-%m-%d}", f"{day:%Y%m%d}")
            )
            return _Resp(200, text.encode())
        acc = url.rsplit("/", 1)[1][:-4]
        if self.failing.get(acc, 0) > 0:
            self.failing[acc] -= 1
            return _Resp(502)
        for cik, form, day, a, sic in self.filings:
            if a == acc:
                text = HEADER.format(
                    acc=a,
                    day=f"{day:%Y%m%d}",
                    form=form,
                    cik=cik,
                    cik10=str(cik).zfill(10),
                    sic=sic,
                )
                if sic is None:
                    text = text.replace(
                        "\t\tSTANDARD INDUSTRIAL CLASSIFICATION:\tSYNTHETIC [None]\n",
                        "",
                    )
                return _Resp(200, text.encode())
        return self._missing()


class _Resp:
    def __init__(self, status, body=b""):
        self.status_code, self.content, self.headers = status, body, {}

    def iter_content(self, chunk_size):
        yield self.content

    def close(self):
        pass


class _NoThrottle:
    """The client's RateLimiter waits on the wall clock, not on ``sleep``: against
    a fake EDGAR there is no fair-access limit to keep, and a backfill that reads a
    quarter's daily indexes would otherwise spend 8 requests a second of real time.
    """

    def acquire(self) -> None:
        pass


def _client(fake):
    client = EdgarClient(
        "fafnir-test admin@example.invalid", session=fake, sleep=lambda s: None
    )
    client.limiter = _NoThrottle()
    return client


_ACC = iter(range(1, 10**6))


def acc(cik) -> str:
    return f"{int(cik):010d}-{next(_ACC) % 100:02d}-{next(_ACC):06d}"


def _security(db, symbol, cik, *, first_trade=None, active=True, vendor_sic=None):
    repo.ensure_exchange(db, "NYSE", "NYSE", "US")
    sid = repo.upsert_security(
        db,
        primary_symbol=symbol,
        company_name=f"{symbol} Corp",
        asset_type="equity",
        exchange_code="NYSE",
        is_actively_trading=active,
        cik=cik,
    )
    key = f"9{sid:05d}"
    db.execute(
        "INSERT INTO core.vendor_security (vendor, vendor_table, vendor_key, ticker, "
        "name, category, exchange, is_delisted, cik, sic_code) VALUES ('sharadar', "
        "'fundamentals', %s, %s, 'X', 'Domestic Common Stock', 'NYSE', false, %s, %s)",
        (key, symbol, cik, vendor_sic),
    )
    db.execute(
        "INSERT INTO core.security_vendor_xref (security_id, vendor, vendor_key, "
        "valid_from, match_method, created_by) VALUES (%s, 'sharadar', %s, "
        "'1990-01-01', 'manual', 'test')",
        (sid, key),
    )
    if first_trade:
        db.execute(
            "INSERT INTO core.daily_price (security_id, trade_date, open, high, low, "
            "close, volume, source) VALUES (%s, %s, 1, 1, 1, 1, 100, 'sharadar')",
            (sid, first_trade),
        )
    return sid


def _history(db, sid):
    return [
        (r["code"], r["valid_from"], r["valid_to"], r["knowledge_source"])
        for r in repo.classification_intervals_for(db, sid)
    ]


def _as_of(db, day, map_version=None):
    return {
        r["security_id"]: r
        for r in db.fetchall(
            "SELECT * FROM mart.fn_classification_as_of(%s, %s)", (day, map_version)
        )
    }


@pytest.fixture()
def amzn(db):
    """One company that changed code, and its two share classes on one CIK."""
    sid = _security(db, "ZZBK", "1018724", first_trade=D(2023, 2, 1))
    twin = _security(db, "ZZBK.B", "0001018724", first_trade=D(2023, 5, 1))
    filings = [
        ("1018724", "8-K", D(2023, 4, 3), acc(1018724), "2731"),
        ("1018724", "10-Q", D(2023, 5, 10), acc(1018724), "2731"),
        ("1018724", "10-Q", D(2023, 8, 9), acc(1018724), "2731"),
        ("1018724", "10-Q", D(2023, 11, 8), acc(1018724), "5961"),
        ("1018724", "10-K", D(2024, 2, 7), acc(1018724), "5961"),
        # A filer fafnir does not know: never read.
        ("777777", "10-K", D(2023, 5, 10), acc(777777), "1000"),
    ]
    return db, sid, twin, FakeEdgar(filings)


@pytest.mark.integration
def test_a_backfill_lands_one_header_per_cik_and_quarter_and_builds_intervals(amzn):
    db, sid, twin, fake = amzn
    result = cls.load_classification(
        db,
        _client(fake),
        mode="backfill",
        from_quarter=(2023, 2),
        to_quarter=(2024, 1),
        today=D(2024, 6, 1),
    )
    assert result.quarters == ["2023Q2", "2023Q3", "2023Q4", "2024Q1"]
    # Q2: the 10-Q (05-10) is chosen over the earlier 8-K (04-03).
    landed = db.fetchall(
        "SELECT form_type, filing_date, sic_code, header_layout "
        "FROM landing.edgar_filing_header ORDER BY filing_date"
    )
    assert [(r["form_type"], r["filing_date"]) for r in landed] == [
        ("10-Q", D(2023, 5, 10)),
        ("10-Q", D(2023, 8, 9)),
        ("10-Q", D(2023, 11, 8)),
        ("10-K", D(2024, 2, 7)),
    ]
    assert not any("777777" in u for u in fake.requests if "/data/" in u)
    assert _history(db, sid) == [
        ("2731", D(2023, 2, 1), D(2023, 5, 9), "carried_back"),
        ("2731", D(2023, 5, 10), D(2023, 11, 7), "filed"),
        ("5961", D(2023, 11, 8), None, "filed"),
    ]
    # The second share class: the same CIK's history, its own carry-back.
    assert _history(db, twin) == [
        ("2731", D(2023, 5, 1), D(2023, 5, 9), "carried_back"),
        ("2731", D(2023, 5, 10), D(2023, 11, 7), "filed"),
        ("5961", D(2023, 11, 8), None, "filed"),
    ]
    assert repo.get_watermark(db, "edgar", "filing-headers") == D(2024, 3, 31)
    run = db.fetchone("SELECT status, endpoint FROM ops.ingestion_run")
    assert (run["status"], run["endpoint"]) == ("success", "filing-headers")


@pytest.mark.integration
def test_a_second_run_reads_nothing_again_and_changes_nothing(amzn):
    db, sid, _, fake = amzn
    kw = dict(
        mode="backfill",
        from_quarter=(2023, 2),
        to_quarter=(2024, 1),
        today=D(2024, 6, 1),
    )
    cls.load_classification(db, _client(fake), **kw)
    before = db.fetchall(
        "SELECT security_id, valid_from, loaded_at, ingestion_run_id "
        "FROM core.security_classification_history ORDER BY 1, 2"
    )
    fake.requests.clear()
    again = cls.load_classification(db, _client(fake), **kw)
    assert again.fetched == 0 and again.already_landed == 4
    # Nothing landed, so nothing is rebuilt; a rebuild of everything changes
    # nothing either.
    assert again.ciks_built == 0 and again.securities_changed == 0
    rebuilt = cls.load_classification(db, None, mode="rebuild")
    assert rebuilt.securities_changed == 0 and rebuilt.securities_unchanged == 2
    assert not [u for u in fake.requests if "/data/" in u]
    after = db.fetchall(
        "SELECT security_id, valid_from, loaded_at, ingestion_run_id "
        "FROM core.security_classification_history ORDER BY 1, 2"
    )
    assert after == before


@pytest.mark.integration
def test_a_limited_run_stops_resumes_and_moves_the_watermark_only_over_whole_quarters(
    amzn,
):
    db, sid, _, fake = amzn
    kw = dict(
        mode="backfill",
        from_quarter=(2023, 2),
        to_quarter=(2024, 1),
        today=D(2024, 6, 1),
    )
    first = cls.load_classification(db, _client(fake), limit=2, **kw)
    assert first.limited and first.fetched == 2
    assert repo.get_watermark(db, "edgar", "filing-headers") is None
    # What it did read is landed and built from.
    assert db.fetchval("SELECT count(*) FROM landing.edgar_filing_header") == 2
    assert _history(db, sid)[-1] == ("2731", D(2023, 5, 10), None, "filed")
    rest = cls.load_classification(db, _client(fake), **kw)
    assert rest.already_landed == 2 and rest.fetched == 2
    assert _history(db, sid)[-1] == ("5961", D(2023, 11, 8), None, "filed")
    # A run narrowed to some CIKs reads them and leaves the watermark alone.
    db.execute("DELETE FROM ops.load_watermark")
    cls.load_classification(db, _client(fake), ciks=["1018724"], **kw)
    assert repo.get_watermark(db, "edgar", "filing-headers") is None


@pytest.mark.integration
def test_a_dry_run_reads_and_writes_nothing_at_all(amzn):
    db, sid, _, fake = amzn
    result = cls.load_classification(
        db,
        _client(fake),
        mode="backfill",
        from_quarter=(2023, 2),
        to_quarter=(2024, 1),
        today=D(2024, 6, 1),
        dry_run=True,
    )
    assert result.fetched == 4 and result.securities_changed == 2
    for table in (
        "landing.edgar_filing_header",
        "core.security_classification_history",
        "ops.ingestion_run",
        "ops.load_watermark",
    ):
        assert db.fetchval(f"SELECT count(*) FROM {table}") == 0, table


@pytest.mark.integration
def test_the_nightly_reads_the_days_index_and_extends_the_history(amzn):
    db, sid, _, fake = amzn
    cls.load_classification(
        db,
        _client(fake),
        mode="backfill",
        from_quarter=(2023, 2),
        to_quarter=(2024, 1),
        today=D(2024, 6, 1),
    )
    repo.set_watermark(db, "edgar", "daily-index", D(2024, 5, 1))
    fake.filings += [
        ("1018724", "8-K", D(2024, 5, 2), acc(1018724), "5961"),  # Q2's first: read
        ("1018724", "8-K", D(2024, 5, 3), acc(1018724), "4000"),  # Q2 held: skipped
        ("1018724", "10-Q", D(2024, 5, 6), acc(1018724), "6199"),  # Q2's first report
    ]
    result = cls.load_classification(
        db, _client(fake), mode="nightly", today=D(2024, 5, 7)
    )
    # 05-04 and 05-05 are a weekend; 05-07 has no index yet: the watermark stops.
    assert result.days == ["2024-05-02", "2024-05-03", "2024-05-06"]
    assert result.fetched == 2
    assert repo.get_watermark(db, "edgar", "daily-index") == D(2024, 5, 6)
    assert _history(db, sid)[-2:] == [
        ("5961", D(2023, 11, 8), D(2024, 5, 5), "filed"),
        ("6199", D(2024, 5, 6), None, "filed"),
    ]


@pytest.mark.integration
def test_a_recent_day_with_no_index_is_waited_for_not_passed_over(amzn):
    # At the nightly's hour (about 03:30 UTC) the index of the day before is often
    # not out yet. EDGAR answers a missing index with a 403 and its AccessDenied
    # document: absence, not a refusal. The day before ``today`` is waited for.
    db, _, _, fake = amzn
    fake.missing = 403
    repo.set_watermark(db, "edgar", "daily-index", D(2024, 5, 1))
    fake.filings.append(("1018724", "8-K", D(2024, 5, 2), acc(1018724), "5961"))
    result = cls.load_classification(
        db, _client(fake), mode="nightly", today=D(2024, 5, 7)
    )
    # 05-03 is past: a holiday. 05-06, the day before today, is not published yet.
    assert result.days == ["2024-05-02", "2024-05-03 (no index)"]
    # The watermark passes a day with no index only with a later day that has one:
    # an index EDGAR stops publishing is waited for, not passed over day by day.
    assert repo.get_watermark(db, "edgar", "daily-index") == D(2024, 5, 2)
    fake.filings.append(("1018724", "8-K", D(2024, 5, 6), acc(1018724), "5961"))
    result = cls.load_classification(
        db, _client(fake), mode="nightly", today=D(2024, 5, 8)
    )
    assert result.days == ["2024-05-03 (no index)", "2024-05-06"]
    assert repo.get_watermark(db, "edgar", "daily-index") == D(2024, 5, 6)


@pytest.mark.integration
def test_the_nightly_reads_a_days_company_index_when_its_form_index_stops(amzn):
    # From 2026-12-07 EDGAR publishes a day's ``company`` index alone.
    db, sid, _, fake = amzn
    fake.missing = 403
    fake.daily_kinds = {"company"}
    repo.set_watermark(db, "edgar", "daily-index", D(2024, 5, 1))
    fake.filings.append(("1018724", "10-Q", D(2024, 5, 2), acc(1018724), "6199"))
    result = cls.load_classification(
        db, _client(fake), mode="nightly", today=D(2024, 5, 6)
    )
    # 05-03 has no filing here, so no index of either kind.
    assert result.days == ["2024-05-02", "2024-05-03 (no index)"]
    assert result.fetched == 1
    assert repo.get_watermark(db, "edgar", "daily-index") == D(2024, 5, 2)
    assert _history(db, sid)[-1] == ("6199", D(2024, 5, 2), None, "filed")


@pytest.mark.integration
def test_weekdays_in_a_row_with_no_index_fail_the_nightly_after_its_build(amzn):
    db, sid, _, fake = amzn
    fake.missing = 403
    repo.set_watermark(db, "edgar", "daily-index", D(2024, 4, 30))
    fake.filings.append(("1018724", "10-Q", D(2024, 5, 1), acc(1018724), "6199"))
    # 05-02, 05-03, 05-06, 05-07: four weekdays in a row with no index of any kind.
    with pytest.raises(SourceError, match="4 weekdays in a row, 2024-05-02 to"):
        cls.load_classification(db, _client(fake), mode="nightly", today=D(2024, 5, 10))
    # What was read before them is landed and built; the watermark waits at them.
    assert repo.get_watermark(db, "edgar", "daily-index") == D(2024, 5, 1)
    assert _history(db, sid)[-1] == ("6199", D(2024, 5, 1), None, "filed")
    run = db.fetchone(
        "SELECT status, params->'result'->'index_missing' AS missing "
        "FROM ops.ingestion_run WHERE source = 'edgar' ORDER BY ingestion_run_id DESC "
        "LIMIT 1"
    )
    assert run["status"] == "failed"
    assert run["missing"] == ["2024-05-02", "2024-05-03", "2024-05-06", "2024-05-07"]


@pytest.mark.integration
def test_the_first_nightly_starts_at_the_quarters_first_day(amzn):
    # With no watermark the nightly once read ``today`` alone, never published at
    # its hour, so the watermark never started. It reads the quarter instead: the
    # backfill reads only quarters that are complete.
    db, sid, _, fake = amzn
    fake.missing = 403
    fake.filings += [
        ("1018724", "8-K", D(2024, 3, 28), acc(1018724), "4000"),  # Q1: the backfill's
        ("1018724", "10-Q", D(2024, 4, 2), acc(1018724), "6199"),
    ]
    result = cls.load_classification(
        db, _client(fake), mode="nightly", today=D(2024, 4, 5)
    )
    assert result.days == [
        "2024-04-01 (no index)",
        "2024-04-02",
        "2024-04-03 (no index)",
    ]
    assert result.fetched == 1
    # 04-03 has no index: the watermark waits before it for a later day's.
    assert repo.get_watermark(db, "edgar", "daily-index") == D(2024, 4, 2)
    assert _history(db, sid)[-1][:2] == ("6199", D(2024, 4, 2))


@pytest.mark.integration
def test_the_as_of_read_has_no_look_ahead(amzn):
    db, sid, twin, fake = amzn
    kw = dict(mode="backfill", today=D(2024, 6, 1))
    cls.load_classification(
        db, _client(fake), from_quarter=(2023, 2), to_quarter=(2023, 3), **kw
    )
    before_change = _as_of(db, D(2023, 11, 7))
    assert before_change[sid]["sic_code"] == "2731"
    # The filing of 2023-11-08 is landed later: the answer the day before it is
    # unchanged, and on the day itself the new code is in force.
    cls.load_classification(
        db, _client(fake), from_quarter=(2023, 4), to_quarter=(2024, 1), **kw
    )
    assert _as_of(db, D(2023, 11, 7)) == before_change
    on_the_day = _as_of(db, D(2023, 11, 8))
    assert on_the_day[sid]["sic_code"] == "5961"
    assert on_the_day[sid]["knowledge_source"] == "filed"
    # Before the first filing, the code is carried back and says so; before the
    # first trade, there is nothing.
    early = _as_of(db, D(2023, 3, 1))
    assert early[sid]["knowledge_source"] == "carried_back" and twin not in early
    assert _as_of(db, D(2023, 1, 31)) == {}


# -- an empty quarterly index, and watermarks that only move forward ----------

_WHOLE = dict(
    mode="backfill", from_quarter=(2023, 2), to_quarter=(2024, 1), today=D(2024, 6, 1)
)


@pytest.mark.integration
def test_an_empty_quarterly_index_is_read_from_the_daily_indexes(amzn):
    # 2026-12-09: EDGAR's quarterly indexes for 2012 Q2-Q4 list no filing. The
    # backfill took each as a quarter with nothing to read, landed no header and
    # moved its watermark past all three in four seconds.
    db, sid, _, fake = amzn
    fake.empty_quarters = {(2023, 3), (2023, 4)}
    result = cls.load_classification(db, _client(fake), **_WHOLE)
    assert result.quarters_from_days == ["2023Q3", "2023Q4"]
    assert result.as_dict()["quarters_from_days"] == ["2023Q3", "2023Q4"]
    assert any("/daily-index/2023/QTR3/" in u for u in fake.requests)
    assert not any("/daily-index/2023/QTR2/" in u for u in fake.requests)
    landed = db.fetchall(
        "SELECT form_type, filing_date FROM landing.edgar_filing_header "
        "ORDER BY filing_date"
    )
    assert [(r["form_type"], r["filing_date"]) for r in landed] == [
        ("10-Q", D(2023, 5, 10)),
        ("10-Q", D(2023, 8, 9)),
        ("10-Q", D(2023, 11, 8)),
        ("10-K", D(2024, 2, 7)),
    ]
    assert _history(db, sid)[-1] == ("5961", D(2023, 11, 8), None, "filed")
    assert repo.get_watermark(db, "edgar", "filing-headers") == D(2024, 3, 31)


@pytest.mark.integration
def test_a_quarter_with_no_index_of_any_kind_stops_the_backfill_at_it(amzn):
    db, _, _, fake = amzn
    fake.empty_quarters = {(2023, 3)}
    fake.filings = [f for f in fake.filings if cls.quarter_of(f[2]) != (2023, 3)]
    with pytest.raises(SourceError, match="2023Q3"):
        cls.load_classification(db, _client(fake), **_WHOLE)
    # Q2 is read and stands; the watermark stops before the quarter it could not read.
    assert repo.get_watermark(db, "edgar", "filing-headers") == D(2023, 6, 30)
    assert db.fetchval("SELECT count(*) FROM landing.edgar_filing_header") == 1


@pytest.mark.integration
def test_a_backfill_over_an_earlier_quarter_leaves_the_watermark(amzn):
    db, _, _, fake = amzn
    fake.empty_quarters = {(2023, 3)}
    cls.load_classification(db, _client(fake), **_WHOLE)
    fake.empty_quarters = set()
    again = cls.load_classification(
        db,
        _client(fake),
        mode="backfill",
        from_quarter=(2023, 3),
        to_quarter=(2023, 3),
        today=D(2024, 6, 1),
    )
    assert again.quarters == ["2023Q3"] and again.watermark is None
    assert repo.get_watermark(db, "edgar", "filing-headers") == D(2024, 3, 31)


@pytest.mark.integration
def test_a_nightly_over_an_earlier_day_leaves_the_watermark(amzn):
    # ``--date`` on a day long past once set the nightly's watermark to it: the
    # next nightly would have read every daily index since.
    db, sid, _, fake = amzn
    repo.set_watermark(db, "edgar", "daily-index", D(2024, 5, 6))
    result = cls.load_classification(
        db,
        _client(fake),
        mode="nightly",
        days=[D(2023, 8, 9), D(2023, 8, 12)],
        today=D(2024, 5, 7),
    )
    assert result.days == ["2023-08-09"] and result.fetched == 1
    assert result.watermark is None
    assert repo.get_watermark(db, "edgar", "daily-index") == D(2024, 5, 6)
    assert _history(db, sid)[-1][:2] == ("2731", D(2023, 8, 9))


# -- a header EDGAR will not serve (#322) ---------------------------------------


@pytest.mark.integration
def test_a_header_unanswered_once_is_read_again_and_lands(amzn):
    db, sid, _, fake = amzn
    q3 = next(f[3] for f in fake.filings if f[2] == D(2023, 8, 9))
    fake.failing[q3] = 4  # one read's four requests
    result = cls.load_classification(
        db,
        _client(fake),
        mode="backfill",
        from_quarter=(2023, 2),
        to_quarter=(2024, 1),
        today=D(2024, 6, 1),
    )
    assert result.unanswered == [] and result.fetched == 4
    assert db.fetchval("SELECT count(*) FROM landing.edgar_filing_header") == 4
    assert repo.get_watermark(db, "edgar", "filing-headers") == D(2024, 3, 31)


@pytest.mark.integration
def test_a_header_never_answered_is_recorded_and_the_rest_of_the_run_stands(amzn):
    # 2026-12-04: one filing EDGAR answered 502 or 504 ended a backfill run every 5
    # to 75 minutes, and the run's last unsaved batch with it.
    db, sid, _, fake = amzn
    q3 = next(f for f in fake.filings if f[2] == D(2023, 8, 9))
    fake.failing[q3[3]] = 10**6
    result = cls.load_classification(
        db,
        _client(fake),
        mode="backfill",
        from_quarter=(2023, 2),
        to_quarter=(2024, 1),
        today=D(2024, 6, 1),
    )
    assert result.unanswered == [f"{q3[0].zfill(10)}/{q3[3]}"]
    assert db.fetchval("SELECT count(*) FROM landing.edgar_filing_header") == 3
    # The quarter counts as read: the watermark passes it.
    assert repo.get_watermark(db, "edgar", "filing-headers") == D(2024, 3, 31)
    # Without 2023Q3's header the 2731 interval runs on to the Q4 change.
    assert _history(db, sid)[-1] == ("5961", D(2023, 11, 8), None, "filed")
    run = db.fetchone("SELECT status, params FROM ops.ingestion_run")
    assert run["status"] == "success"
    assert run["params"]["result"]["unanswered_filings"] == result.unanswered
    # Re-read over its quarter once EDGAR serves it; the watermark stays put.
    fake.failing.clear()
    again = cls.load_classification(
        db,
        _client(fake),
        mode="backfill",
        from_quarter=(2023, 3),
        to_quarter=(2023, 3),
        today=D(2024, 6, 1),
    )
    assert again.landed == 1 and again.unanswered == []
    assert repo.get_watermark(db, "edgar", "filing-headers") == D(2024, 3, 31)


@pytest.mark.integration
def test_the_nightly_passes_over_a_header_never_answered_too(amzn):
    db, _, _, fake = amzn
    repo.set_watermark(db, "edgar", "daily-index", D(2024, 5, 1))
    bad = acc(1018724)
    fake.filings.append(("1018724", "8-K", D(2024, 5, 2), bad, "5961"))
    fake.failing[bad] = 10**6
    result = cls.load_classification(
        db, _client(fake), mode="nightly", today=D(2024, 5, 7)
    )
    assert result.unanswered == [f"0001018724/{bad}"]
    # The day counts as read; 05-03 has no index (a holiday here, passed only with
    # a later day's) and 05-06's is not out yet, so the watermark stops at 05-02.
    assert result.days[0] == "2024-05-02"
    assert repo.get_watermark(db, "edgar", "daily-index") == D(2024, 5, 2)


# The reading rules, without a database: a fake client and repository.


def _entries(n):
    return [
        IndexEntry(
            "10-Q",
            "SYNTHETIC",
            f"{i:010d}",
            D(2024, 5, 1),
            f"edgar/data/{i}/{i:010d}-24-{i:06d}.txt",
        )
        for i in range(1, n + 1)
    ]


class _Client:
    """``fail`` maps a CIK to the number of reads that fail for it."""

    def __init__(self, fail):
        self.fail = dict(fail)
        self.reads = []
        self.pauses = []
        self.bytes_downloaded = 0

    def filing_header(self, entry):
        self.reads.append(entry.cik)
        if self.fail.get(entry.cik, 0) > 0:
            self.fail[entry.cik] -= 1
            raise TransientSourceError(f"{entry.path}: no answer (HTTP 502)")
        return ParsedHeader("1311", "OIL", "legacy", True)

    def pause(self, seconds):
        self.pauses.append(seconds)


class _Run:
    run_id = None
    rows_inserted = 0
    bytes_downloaded = 0

    def checkpoint(self):
        pass


@pytest.fixture
def no_db(monkeypatch):
    landed = []
    monkeypatch.setattr(repo, "landed_edgar_accessions", lambda db, keys: set())
    monkeypatch.setattr(
        repo,
        "land_edgar_headers",
        lambda db, rows, ingestion_run_id: landed.extend(rows) or len(rows),
    )
    return landed


def _fetch(client, entries):
    result = cls.ClassificationResult(mode="backfill", dry_run=False)
    cls._fetch(None, client, _Run(), entries, result, limit=None)
    return result


def test_a_read_that_fails_is_retried_once_after_a_pause(no_db):
    client = _Client({"0000000002": 1, "0000000004": 5})
    result = _fetch(client, _entries(5))
    assert client.pauses == [cls.UNANSWERED_PAUSE]
    assert client.reads.count("0000000002") == 2  # answered the second time
    assert result.unanswered == ["0000000004/0000000004-24-000004"]
    assert result.landed == 4 and len(no_db) == 4


def test_many_failures_in_a_row_end_the_run_and_land_what_was_read(no_db):
    n = cls.UNANSWERED_IN_A_ROW
    entries = _entries(cls.BATCH + n + 5)  # more than one batch read first
    fail = {e.cik: 99 for e in entries[cls.BATCH + 3 : cls.BATCH + 3 + n]}
    with pytest.raises(TransientSourceError, match=f"{n} filings in a row"):
        _fetch(_Client(fail), entries)
    # The whole first batch and the three after it: none of it is lost.
    assert len(no_db) == cls.BATCH + 3


def test_scattered_failures_end_the_run_past_their_share(no_db):
    entries = _entries(1000)
    # Every 40th fails for good: 25 of 1,000, over the 2% ceiling of 20, and
    # never ten in a row.
    fail = {e.cik: 99 for e in entries[::40]}
    with pytest.raises(TransientSourceError, match="25 of 1000 filings unanswered"):
        _fetch(_Client(fail), entries)
    assert len(no_db) == 975  # what did answer is landed
    # At the ceiling the run stands and records them.
    no_db.clear()
    fail = {e.cik: 99 for e in entries[::50]}
    result = _fetch(_Client(fail), entries)
    assert len(result.unanswered) == 20 and len(no_db) == 980


class _DailyOnly:
    """A client that holds daily indexes for some days and none for the rest."""

    def __init__(self, days):
        self.days = dict(days)
        self.asked = []

    def daily_index(self, day):
        self.asked.append(day)
        return self.days.get(day)


def _entry(cik, day):
    return IndexEntry("10-Q", "SYNTHETIC CO", cik, day, f"edgar/data/{cik}/x.txt")


def test_an_empty_quarter_is_gathered_from_its_weekdays_daily_indexes():
    a, b = _entry("0000000001", D(2012, 4, 2)), _entry("0000000002", D(2012, 6, 29))
    client = _DailyOnly({D(2012, 4, 2): [a], D(2012, 6, 29): [b]})
    assert cls._quarter_from_days(client, (2012, 2)) == [a, b]
    # Every weekday of the quarter is asked for, and no weekend day.
    assert client.asked[0] == D(2012, 4, 2) and client.asked[-1] == D(2012, 6, 29)
    assert len(client.asked) == 65
    assert all(d.weekday() < 5 for d in client.asked)


def test_a_quarter_with_no_daily_index_either_is_an_error():
    with pytest.raises(SourceError, match="2012Q3"):
        cls._quarter_from_days(_DailyOnly({}), (2012, 3))


def test_a_watermark_only_moves_forward(monkeypatch):
    marks = {}
    monkeypatch.setattr(repo, "get_watermark", lambda db, s, e: marks.get(e))
    monkeypatch.setattr(
        repo, "set_watermark", lambda db, s, e, day: marks.__setitem__(e, day)
    )
    assert cls._advance(None, "filing-headers", D(2016, 6, 30))
    assert not cls._advance(None, "filing-headers", D(2012, 6, 30))
    assert not cls._advance(None, "filing-headers", D(2016, 6, 30))
    assert cls._advance(None, "filing-headers", D(2016, 9, 30))
    assert marks == {"filing-headers": D(2016, 9, 30)}


@pytest.mark.integration
def test_overlapping_intervals_are_refused_at_commit(db):
    sid = _security(db, "ZZOV", "123")
    with pytest.raises(psycopg.errors.ExclusionViolation):
        with db.transaction():
            for start, end in ((D(2020, 1, 1), D(2020, 6, 30)), (D(2020, 6, 1), None)):
                db.execute(
                    "INSERT INTO core.security_classification_history (security_id, "
                    "scheme, code, valid_from, valid_to, knowledge_source, source) "
                    "VALUES (%s, 'sic', '1000', %s, %s, 'filed', 'edgar')",
                    (sid, start, end),
                )
    assert _history(db, sid) == []


def test_a_landed_header_dates_a_code_only_if_public_on_its_filing_date():
    def row(form, code=None, text=None):
        return {
            "filing_date": D(2021, 10, 25),
            "accession_no": "0000000000-21-000001",
            "form_type": form,
            "sic_code": code,
            "sic_description": text,
        }

    assert cls.dating_header(row("UPLOAD", "2834")) is None
    assert cls.dating_header(row("DRS", "2834")) is None
    assert cls.dating_header(row("10-Q", "2834")) == (
        D(2021, 10, 25),
        "0000000000-21-000001",
        "2834",
    )
    # landed by 3.34.0 with the code left in the field's text (the 2000 layout)
    assert cls.dating_header(row("10-Q", None, "[6022"))[2] == "6022"
    assert cls.dating_header(row("10-Q", None, "UNKNOWN SIC - 0000"))[2] is None


@pytest.mark.integration
def test_a_rebuild_passes_over_letters_and_reads_codes_left_in_the_text(db):
    """An SEC letter landed before 3.35.0 that shows a new code early no longer
    dates it; a 2000 header landed with its code in the description now gives it."""
    sid = _security(db, "ZZPA", "1810560", first_trade=D(2000, 1, 3))
    cik = "0001810560"
    rows = [
        ("10-Q", D(2000, 5, 15), "6770", "BLANK CHECKS", "bracketed"),
        # the 2000 layout, landed with no code
        ("10-Q", D(2000, 8, 14), None, "[6022", "none"),
        # released later, carrying a code the company took after its date
        ("UPLOAD", D(2000, 9, 1), "2834", "PHARMACEUTICAL PREPARATIONS", "bracketed"),
        ("10-K", D(2001, 3, 30), "6022", "STATE COMMERCIAL BANKS", "bracketed"),
    ]
    repo.land_edgar_headers(
        db,
        [
            {
                "cik": cik,
                "accession_no": acc(1810560),
                "form_type": form,
                "filing_date": day,
                "sic_code": code,
                "sic_description": text,
                "header_layout": layout,
            }
            for form, day, code, text, layout in rows
        ],
        ingestion_run_id=None,
    )
    cls.load_classification(db, None, mode="rebuild")
    assert _history(db, sid) == [
        ("6770", D(2000, 1, 3), D(2000, 5, 14), "carried_back"),
        ("6770", D(2000, 5, 15), D(2000, 8, 13), "filed"),
        ("6022", D(2000, 8, 14), None, "filed"),
    ]


@pytest.mark.integration
def test_a_rebuild_reads_only_the_landing_table(amzn):
    db, sid, _, fake = amzn
    cls.load_classification(
        db,
        _client(fake),
        mode="backfill",
        from_quarter=(2023, 2),
        to_quarter=(2024, 1),
        today=D(2024, 6, 1),
    )
    built = _history(db, sid)
    db.execute("DELETE FROM core.security_classification_history")
    result = cls.load_classification(db, None, mode="rebuild")
    assert _history(db, sid) == built and result.securities_changed == 2
    assert result.as_dict()["securities_with_cik"] == 2


# =============================================================================
# The industry map
# =============================================================================
# A SYNTHETIC file in the layout of French's SiccodesNN.txt, with 49 industries:
# it tests the parser's rules, not the published ranges.
def _french(industries=49, extra=""):
    lines = []
    for n in range(1, industries + 1):
        lines.append(f" {n} Ind{n:02d}  Industry number {n}")
        lines.append(f"          {n * 100:04d}-{n * 100 + 49:04d} Synthetic range")
    return "\n".join(lines) + "\n" + extra


def test_a_french_file_is_expanded_to_codes_and_held_to_its_rules():
    parsed = cls.parse_french_siccodes(_french())
    assert parsed.industries == 49 and len(parsed.rows) == 49 * 50
    assert ("0100", 1, "Ind01", "Ind01") in parsed.rows
    with pytest.raises(ValueError, match="missing"):
        cls.parse_french_siccodes(_french(48), industries=49)
    with pytest.raises(ValueError, match="is in industry"):
        cls.parse_french_siccodes(_french() + "          0100-0100 again\n")
    with pytest.raises(ValueError, match="does not read"):
        cls.parse_french_siccodes(_french() + "something else\n")


@pytest.mark.integration
def test_a_map_version_is_loaded_once_and_never_changes(db):
    content = _french().encode()
    first = cls.load_map(
        db,
        content=content,
        source_file="Siccodes49.txt",
        map_version="ff49-test",
        file_format="french",
        provenance="draft",
    )
    db.commit()
    assert first.codes == 2450 and not first.already_loaded
    again = cls.load_map(
        db,
        content=content,
        source_file="Siccodes49.txt",
        map_version="ff49-test",
        file_format="french",
        provenance="draft",
    )
    assert again.already_loaded
    with pytest.raises(ValueError, match="never changes"):
        cls.load_map(
            db,
            content=_french(extra="\n").encode(),
            source_file="x.txt",
            map_version="ff49-test",
            file_format="french",
            provenance="draft",
        )
    dry = cls.load_map(
        db,
        content=b"code,ff49_code,ff49_name,model_industry\n0100,1,Agric,Food\n",
        source_file="g.csv",
        map_version="grouped-test",
        file_format="csv",
        provenance="grouped",
        dry_run=True,
    )
    assert dry.codes == 1
    assert repo.industry_map_version(db, "grouped-test") is None


@pytest.mark.integration
def test_the_as_of_read_joins_a_named_map_version(amzn):
    db, sid, _, fake = amzn
    cls.load_classification(
        db,
        _client(fake),
        mode="backfill",
        from_quarter=(2023, 2),
        to_quarter=(2024, 1),
        today=D(2024, 6, 1),
    )
    csv = b"code,ff49_code,ff49_name,model_industry\n5961,43,Rtail,Retail\n"
    cls.load_map(
        db,
        content=csv,
        source_file="g.csv",
        map_version="g-test",
        file_format="csv",
        provenance="grouped",
    )
    db.commit()
    row = _as_of(db, D(2024, 3, 1), "g-test")[sid]
    assert (row["ff49_code"], row["model_industry"]) == (43, "Retail")
    unmapped = _as_of(db, D(2023, 6, 1), "g-test")[sid]
    assert unmapped["sic_code"] == "2731" and unmapped["ff49_code"] is None


# =============================================================================
# DQ
# =============================================================================
def _flags(db, check):
    return db.fetchall(
        "SELECT security_id, record_key, severity FROM ops.data_quality_flag "
        "WHERE check_name = %s AND resolved_at IS NULL ORDER BY dq_flag_id",
        (check,),
    )


@pytest.mark.integration
def test_the_classification_checks_find_what_they_say_and_recheck_closes_them(db):
    today = date.today()
    _security(db, "ZZFL", "111", vendor_sic="3220")
    loner = _security(db, "ZZNO", None)
    quiet = _security(db, "ZZQT", "222")
    filings = [
        ("111", "10-Q", today - timedelta(days=300), acc(111), "3220"),
        ("111", "10-Q", today - timedelta(days=200), acc(111), "3661"),
        ("111", "10-Q", today - timedelta(days=100), acc(111), "3220"),
        ("111", "10-Q", today - timedelta(days=10), acc(111), "3661"),
        ("222", "10-K", today - timedelta(days=900), acc(222), "1000"),
    ]
    for cik, form, day, a, sic in filings:
        repo.land_edgar_headers(
            db,
            [
                {
                    "cik": cik.zfill(10),
                    "accession_no": a,
                    "form_type": form,
                    "filing_date": day,
                    "sic_code": sic,
                    "sic_description": None,
                    "header_layout": "bracketed",
                }
            ],
            ingestion_run_id=None,
        )
    cls.load_classification(db, None, mode="rebuild")
    cls.load_map(
        db,
        content=b"code,ff49_code,ff49_name,model_industry\n3220,1,A,A\n1000,2,B,B\n",
        source_file="m.csv",
        map_version="m-test",
        file_format="csv",
        provenance="grouped",
    )
    db.commit()
    out = checks.run_all(db)
    # The classification checks' keys come just before the attribute snapshot's
    # (0054), the factor checks' (M6) and the indicator checks' (EI-5).
    tail = (
        len(checks.ATTRIBUTE_CHECKS)
        + len(checks.FACTOR_CHECKS)
        + len(checks.INDICATOR_CHECKS)
        + len(checks.REGIME_CHECKS)
        + len(checks.FORECAST_CHECKS)
        + len(checks.ACTION_CHECKS)
        + len(checks.CAP_CHECKS)
        + len(checks.SHORT_INTEREST_CHECKS)
        + len(checks.TIPS_CHECKS)
    )
    n = len(checks.CLASSIFICATION_CHECKS)
    assert list(out)[-n - tail : -tail] == list(checks.CLASSIFICATION_CHECKS)
    assert [f["security_id"] for f in _flags(db, "classification_missing")] == [loner]
    assert [f["record_key"]["code"] for f in _flags(db, "classification_unmapped")] == [
        "3661"
    ]
    assert len(_flags(db, "classification_flip")) == 2  # 3661 within 3220s, and back
    assert [f["security_id"] for f in _flags(db, "classification_stale")] == [quiet]
    assert [f["record_key"] for f in _flags(db, "classification_disagrees")] == [
        {"scheme": "sic", "edgar": "3661", "sharadar": "3220"}
    ]
    # One of three classified today: under the 90% minimum.
    assert len(_flags(db, "classification_coverage_low")) == 1
    # A later grouped map maps the code: recheck closes the unmapped flag.
    cls.load_map(
        db,
        content=b"code,ff49_code,ff49_name,model_industry\n3661,3,C,C\n3220,1,A,A\n1000,2,B,B\n",
        source_file="m2.csv",
        map_version="m-test-2",
        file_format="csv",
        provenance="grouped",
    )
    db.commit()
    db.execute(
        "UPDATE ref.industry_map_version SET loaded_at = now() + interval '1 second' "
        "WHERE map_version = 'm-test-2'"
    )
    (result,) = dq_recheck.recheck(db, checks=["classification_unmapped"])
    assert len(result.stale_flag_ids) == 1


def test_quarters_count_and_read_as_written():
    assert cls.quarter_end((2024, 1)) == D(2024, 3, 31)
    assert cls.quarter_end((2023, 4)) == D(2023, 12, 31)
    assert cls.next_quarter((2023, 4)) == (2024, 1)
    assert cls.parse_quarter("1994q1") == (1994, 1)
    with pytest.raises(ValueError):
        cls.parse_quarter("1992Q4")


# ---------------------------------------------------------------------------
# The CIK fafnir resolves, and where the master disagrees (#319)
# ---------------------------------------------------------------------------


def _fmp_minted(db, symbol, master_cik, sharadar_cik, name):
    """A security an FMP mint left with ``master_cik``, fed by a Sharadar row
    with ``sharadar_cik``."""
    sid = _security(db, symbol, master_cik)
    db.execute(
        "UPDATE core.vendor_security SET cik = %s, name = %s WHERE vendor_key = %s",
        (sharadar_cik, name, f"9{sid:05d}"),
    )
    return sid


@pytest.mark.integration
def test_the_resolved_cik_is_sharadars_and_the_master_is_kept(db):
    from fafnir.dq import audit

    xter = _fmp_minted(db, "ZZXT", "0002016439", "0002134856", "XTERAX CORP II")
    same = _fmp_minted(db, "ZZSM", "320193", "0000320193", "Same Corp")
    alone = repo.upsert_security(
        db, primary_symbol="ZZAL", company_name="Alone Corp", cik="12345"
    )
    got = repo.security_identities(db, [xter, same, alone])
    assert got[xter] == {
        "cik": "0002134856",
        "company_name": "XTERAX CORP II",
        "cik_source": "sharadar",
        "cik_conflict": True,
        "master_cik": "0002016439",
        "master_company_name": "ZZXT Corp",
    }
    # One CIK, zero-padded differently: no conflict.
    assert (got[same]["cik"], got[same]["cik_conflict"]) == ("0000320193", False)
    # Sharadar does not describe it: the master's stands.
    assert (got[alone]["cik"], got[alone]["cik_source"]) == ("0000012345", "master")
    assert got[alone]["company_name"] == "Alone Corp"
    # classification_securities reads the same CIK.
    cls_rows = {r["security_id"]: r for r in repo.classification_securities(db)}
    assert (cls_rows[xter]["cik"], cls_rows[xter]["cik_conflict"]) == (
        "0002134856",
        True,
    )

    # The audit worksheet sends a verifier to Sharadar's registrant, and names
    # the master's where it differs.
    secs = audit._securities(db, [(xter, date(2026, 12, 1), "x"), (same, None, "x")])
    item = audit._security_data(secs[xter], None)
    assert (item["cik"], item["company"]) == ("0002134856", "XTERAX CORP II")
    assert (item["cik_master"], item["company_master"]) == (
        "0002016439",
        "ZZXT Corp",
    )
    assert "cik_master" not in audit._security_data(secs[same], None)


@pytest.mark.integration
def test_a_master_cik_that_is_not_sharadars_is_an_info_flag_until_they_agree(db):
    xter = _fmp_minted(db, "ZZXT", "0002016439", "0002134856", "XTERAX CORP II")
    _fmp_minted(db, "ZZSM", "320193", "0000320193", "Same Corp")
    assert checks.check_security_cik_conflict(db) == 1
    assert checks.check_security_cik_conflict(db) == 0
    (flag,) = _flags(db, "security_cik_conflict")
    assert flag["security_id"] == xter and flag["severity"] == "info"
    assert flag["record_key"] == {
        "master_cik": "0002016439",
        "sharadar_cik": "0002134856",
    }
    db.execute(
        "UPDATE core.security SET cik = '0002134856' WHERE security_id = %s", (xter,)
    )
    result = {
        r.check_name: r
        for r in dq_recheck.recheck(db, checks=["security_cik_conflict"])
    }["security_cik_conflict"]
    assert result.stale == 1
