"""The EDGAR client and its parsers (ADR 0028), on recorded public files.

No test here reaches the SEC: the index and header fixtures were recorded on
2026-12-03 (test/fixtures/edgar/README.md), and the client runs against a fake
session.
"""

from __future__ import annotations

import gzip
from datetime import date
from pathlib import Path

import pytest

from fafnir.sources import base, edgar
from fafnir.sources.base import SourceError, TransientSourceError

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "edgar"


def _text(name: str) -> str:
    return (FIXTURES / name).read_text("latin-1")


# -- the form indexes ---------------------------------------------------------
def test_a_quarterly_index_reads_every_line_and_its_multi_word_form_types():
    entries = edgar.parse_form_index(_text("form-1994-QTR1.idx"))
    ge = [e for e in entries if e.cik == "0000040545"]
    assert ge[0].form_type == "10-K"
    assert ge[0].company == "GENERAL ELECTRIC CO"
    assert ge[0].filing_date == date(1994, 3, 11)
    assert ge[0].accession_no == "0000040545-94-000003"
    assert {"SC 13D", "SC 13G/A", "DEF 14A"} <= {e.form_type for e in entries}
    assert all(len(e.cik) == 10 for e in entries)


def test_a_daily_index_reads_its_own_date_format():
    entries = edgar.parse_form_index(_text("form-20240102.idx"))
    assert entries and {e.filing_date for e in entries} == {date(2024, 1, 2)}
    sifco = next(e for e in entries if e.cik == "0000090168")
    # The accession number's year is the filer agent's sequence, not the date.
    assert sifco.accession_no == "0000090168-23-000083"
    assert sifco.form_type == "10-K"


def test_a_company_index_reads_as_the_form_index_of_the_same_day():
    # From 2026-12-07 EDGAR publishes a day's ``company`` index alone: the company
    # first, then the form type from its heading's column. Read, it is the same
    # list of filings as the ``form`` index, line for line.
    by_form = edgar.parse_form_index(_text("form-20261204.idx"))
    by_company = edgar.parse_form_index(_text("company-20261204.idx"))
    assert len(by_company) == 10
    key = lambda e: (e.path, e.form_type, e.company, e.cik, e.filing_date)  # noqa: E731
    assert sorted(map(key, by_company)) == sorted(map(key, by_form))
    akam = next(e for e in by_company if e.cik == "0001086222")
    assert akam.form_type == "SCHEDULE 13G/A"
    assert akam.company == "AKAMAI TECHNOLOGIES INC"
    assert {"DEF 14A", "S-8 POS", "D/A", "4"} <= {e.form_type for e in by_company}
    # A company whose name starts with digits is not read as a CIK or a form.
    assert any(e.company == "10,000 DAYS FUND LP" for e in by_company)


def test_a_company_index_line_off_its_columns_is_refused():
    text = _text("company-20261204.idx")
    # The form type moved one column left, into the company's: not read partly.
    right = "CO /DE/" + " " * 35 + "10-Q "
    bad = text.replace(right, "CO /DE/" + " " * 34 + "10-Q  ")
    assert bad != text
    with pytest.raises(SourceError, match="company index line"):
        edgar.parse_form_index(bad)


def test_an_index_that_does_not_read_is_refused_whole():
    with pytest.raises(SourceError, match="no dashed rule"):
        edgar.parse_form_index("Description: nothing\n")
    text = _text("form-1994-QTR1.idx") + "garbage that is not a filing\n"
    with pytest.raises(SourceError, match="does not read"):
        edgar.parse_form_index(text)


def test_the_quarters_choice_is_the_first_report_else_the_first_filing():
    entries = edgar.parse_form_index(_text("form-1994-QTR1.idx"))
    chosen = edgar.choose_per_cik(entries)
    # Corning filed an 8-K (01-24) and a 424B1 (01-27) before its 10-K (03-18).
    assert chosen["0000024741"].form_type == "10-K"
    # Apple's 10-Q and a 424B5 came the same day: the report wins.
    assert chosen["0000320193"].form_type == "10-Q"
    # A filer with no report in the quarter: its first filing of any form.
    assert chosen["0000002969"].form_type == "SC 13D"
    # The choice does not depend on the order of the index.
    assert edgar.choose_per_cik(list(reversed(entries))) == chosen
    only = edgar.choose_per_cik(entries, {"0000040545"})
    assert list(only) == ["0000040545"]


def _entry(cik: str, form: str, day: date, n: int) -> edgar.IndexEntry:
    return edgar.IndexEntry(
        form, "COMPANY", cik, day, f"edgar/data/{int(cik)}/{cik}-24-{n:06d}.txt"
    )


def test_a_foreign_filers_quarter_lands_its_own_report():  # ADR 0030
    """A 20-F, 40-F or 6-K states a foreign filer's status as a 10-K or 10-Q states
    a domestic one's: it is the quarter's choice over an earlier schedule."""
    q = date(2024, 1, 2)
    entries = [
        _entry("0000000001", "SC 13G", q, 1),
        _entry("0000000001", "6-K", date(2024, 1, 9), 2),
        _entry("0000000002", "F-3", q, 3),
        _entry("0000000002", "20-F/A", date(2024, 3, 1), 4),
        _entry("0000000003", "424B2", q, 5),
        _entry("0000000003", "40-F", date(2024, 2, 1), 6),
        _entry("0000000004", "SC 13G", q, 7),
        _entry("0000000004", "8-K", date(2024, 1, 3), 8),
    ]
    chosen = edgar.choose_per_cik(entries)
    assert chosen["0000000001"].form_type == "6-K"
    assert chosen["0000000002"].form_type == "20-F/A"
    assert chosen["0000000003"].form_type == "40-F"
    # No report at all: still the first filing of any form.
    assert chosen["0000000004"].form_type == "SC 13G"
    assert [
        f
        for f in ("10-K", "10-Q/A", "20-F", "40-F", "6-K")
        if not edgar.REPORT_FORMS.match(f)
    ] == []
    assert not edgar.REPORT_FORMS.match("10-12B")


# -- the headers --------------------------------------------------------------
@pytest.mark.parametrize(
    "fixture, cik, code, layout",
    [
        # ADR 0028's table: the code each company's header gave when it filed.
        ("riot-2009-0001079973-09-000284.hdr", 1167419, "2835", "bracketed"),
        ("riot-2026-0001104659-26-022322.hdr", 1167419, "6199", "bracketed"),
        ("mara-2011-0001521536-11-000528.hdr", 1507605, "4950", "bracketed"),
        ("mara-2026-0001507605-26-000007.hdr", 1507605, "6199", "bracketed"),
        ("mstr-1999-0000928385-99-000941.hdr", 1050446, "7372", "bracketed"),
        ("mstr-2026-0001050446-26-000020.hdr", 1050446, "6199", "bracketed"),
        ("amzn-1998-0000891020-98-000448.hdr", 1018724, "2731", "bracketed"),
        ("amzn-2026-0001018724-26-000004.hdr", 1018724, "5961", "bracketed"),
        ("enron-1997-0000950129-97-001319.hdr", 1024401, "5172", "bracketed"),
        ("enron-2001-0001024401-01-500010.hdr", 1024401, "6211", "bracketed"),
        ("corning-1994-0000024741-94-000033.hdr", 24741, "3220", "legacy"),
        ("corning-2026-0000024741-26-000124.hdr", 24741, "3357", "bracketed"),
        ("danaher-1994-0000313616-94-000004.hdr", 313616, "3585", "legacy"),
        ("danaher-2026-0000313616-26-000062.hdr", 313616, "3823", "bracketed"),
        # The 1994 layout: the code alone, no description.
        ("ge-1994-10k.hdr", 40545, "3600", "legacy"),
        ("ibm-1994-10k.hdr", 51143, "3570", "legacy"),
        ("apple-1994-10q.hdr", 320193, "3571", "legacy"),
        ("apple-2024-10q.hdr", 320193, "3571", "bracketed"),
    ],
)
def test_a_header_gives_the_code_of_the_cik_asked_about(fixture, cik, code, layout):
    parsed = edgar.parse_header(_text(fixture), str(cik))
    assert parsed.cik_found
    assert (parsed.sic_code, parsed.layout) == (code, layout)


def test_a_multi_party_header_is_read_at_the_block_of_the_cik_asked_about():
    text = _text("tenx-2024-144.hdr")
    issuer = edgar.parse_header(text, "1770787")
    assert issuer.sic_code == "3826"
    assert issuer.sic_description == "LABORATORY ANALYTICAL INSTRUMENTS"
    # The individual in the same header has no SIC code: none, not the issuer's.
    owner = edgar.parse_header(text, "1786720")
    assert (owner.sic_code, owner.layout, owner.cik_found) == (None, "none", True)
    stranger = edgar.parse_header(text, "320193")
    assert (stranger.sic_code, stranger.cik_found) == (None, False)


@pytest.mark.parametrize(
    "value, expected",
    [
        ("ELECTRONIC COMPUTERS [3571]", ("3571", "ELECTRONIC COMPUTERS", "bracketed")),
        ("[4813 ]", ("4813", None, "bracketed")),
        (
            "AGRICULTURE PRODUCTION-CROPS [100]",
            ("0100", "AGRICULTURE PRODUCTION-CROPS", "bracketed"),
        ),
        ("3571", ("3571", None, "legacy")),
        ("0000", (None, None, "none")),
        ("BLANK CHECKS [6770]", ("6770", "BLANK CHECKS", "bracketed")),
        (
            "SERVICES-PREPACKAGED SOFTWARE",
            (None, "SERVICES-PREPACKAGED SOFTWARE", "none"),
        ),
        ("", (None, None, "none")),
        # mid-2000 headers: the bracket's ``]`` is on the next line
        ("[6022", ("6022", None, "bracketed")),
        (
            "STATE COMMERCIAL BANKS [6022 ",
            ("6022", "STATE COMMERCIAL BANKS", "bracketed"),
        ),
        ("[0000", (None, None, "none")),
    ],
)
def test_the_classification_field_in_each_form_it_takes(value, expected):
    assert edgar.parse_sic_value(value) == expected


# The header of MutualFirst Financial's 10-Q of 2000-11-14 (0000927089-00-000277),
# as EDGAR serves it: the code's closing bracket starts the next line.
_HEADER_2000 = (
    "<SEC-HEADER>0000927089-00-000277.hdr.sgml : 20001114\n"
    "FILER:\n\n\tCOMPANY DATA:\t\n"
    "\t\tCOMPANY CONFORMED NAME:\t\t\tMUTUALFIRST FINANCIAL INC\n"
    "\t\tCENTRAL INDEX KEY:\t\t\t0001094810\n"
    "\t\tSTANDARD INDUSTRIAL CLASSIFICATION:\t [6022\n"
    "]\t\tIRS NUMBER:\t\t\t\t371392810\n"
    "\t\tSTATE OF INCORPORATION:\t\t\tMD\n"
    "</SEC-HEADER>\n"
)


def test_a_header_of_2000_with_the_bracket_closed_on_the_next_line():
    parsed = edgar.parse_header(_HEADER_2000, "1094810")
    assert parsed == edgar.ParsedHeader("6022", None, "bracketed", True)


def test_a_header_landed_with_no_code_is_read_again_from_its_stored_text():
    # as 3.34.0 landed the header above: no code, the field's text kept
    assert edgar.code_of_landed(None, "[6022") == "6022"
    assert edgar.code_of_landed("3571", None) == "3571"
    assert edgar.code_of_landed(None, "UNKNOWN SIC - 0000") is None
    assert edgar.code_of_landed(None, "SERVICES-PREPACKAGED SOFTWARE") is None
    assert edgar.code_of_landed(None, None) is None


@pytest.mark.parametrize(
    "form, public",
    [
        ("UPLOAD", False),
        ("CORRESP", False),
        ("DRS", False),
        ("DRS/A", False),
        ("DRSLTR", False),
        ("10-Q", True),
        ("8-K", True),
        ("S-1", True),
        ("425", True),
        ("SC 13G", True),
    ],
)
def test_forms_not_public_on_their_filing_date(form, public):
    assert edgar.is_public_form(form) is public


def test_a_form_not_public_on_its_filing_date_is_never_the_quarters_choice():
    cik = "0001810560"
    entries = [
        _entry(cik, "UPLOAD", date(2024, 1, 3), 1),
        _entry(cik, "DRS", date(2024, 1, 4), 2),
        _entry(cik, "425", date(2024, 2, 1), 3),
        _entry("0000000002", "CORRESP", date(2024, 1, 5), 4),
        _entry("0000000003", "DRS/A", date(2024, 1, 5), 5),
    ]
    chosen = edgar.choose_per_cik(entries)
    # the first public filing, though two came before it
    assert chosen[cik].form_type == "425"
    # a CIK with only correspondence or a draft has no choice
    assert set(chosen) == {cik}


# -- the client ---------------------------------------------------------------
class _Response:
    def __init__(self, status, body=b"", headers=None):
        self.status_code = status
        self.content = body
        self.headers = headers or {}
        self.closed = False

    def iter_content(self, chunk_size):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i : i + chunk_size]

    def close(self):
        self.closed = True


class _Session:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def get(self, url, headers=None, timeout=None, stream=False):
        self.calls.append((url, dict(headers or {}), stream))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _client(session, **kw):
    slept = []
    client = edgar.EdgarClient(
        "fafnir-test admin@example.invalid", session=session, sleep=slept.append, **kw
    )
    return client, slept


def test_the_client_refuses_to_start_without_a_user_agent_or_above_the_limit():
    with pytest.raises(ValueError, match="User-Agent"):
        edgar.EdgarClient("  ")
    with pytest.raises(ValueError, match="fair-access"):
        edgar.EdgarClient("x admin@example.invalid", rate_per_sec=11)


def test_a_header_is_asked_for_by_range_with_the_user_agent_and_cut_at_its_end():
    header = (FIXTURES / "apple-2024-10q.hdr").read_bytes()
    body = header + b"<DOCUMENT>\n" + b"x" * 200_000
    session = _Session(_Response(200, body))  # a server that ignores the range
    client, _ = _client(session)
    entry = edgar.IndexEntry(
        "10-Q",
        "Apple Inc.",
        "0000320193",
        date(2024, 2, 2),
        "edgar/data/320193/0000320193-24-000006.txt",
    )
    parsed = client.filing_header(entry)
    assert parsed.sic_code == "3571"
    url, headers, stream = session.calls[0]
    assert url.endswith("/Archives/edgar/data/320193/0000320193-24-000006.txt")
    assert headers["User-Agent"] == "fafnir-test admin@example.invalid"
    assert headers["Range"].startswith("bytes=0-") and stream
    # Reading stopped at the header's end tag, long before the 200 kB document.
    assert client.bytes_downloaded < len(header) + 4096


def test_a_429_honours_retry_after_and_a_5xx_backs_off_then_succeeds():
    gz = gzip.compress(_text("form-1994-QTR1.idx").encode("latin-1"))
    session = _Session(
        _Response(429, headers={"Retry-After": "7"}),
        _Response(503),
        _Response(200, gz),
    )
    client, slept = _client(session)
    entries = client.quarterly_index(1994, 1)
    assert len(entries) == len(edgar.parse_form_index(_text("form-1994-QTR1.idx")))
    assert session.calls[0][0].endswith("/full-index/1994/QTR1/form.gz")
    assert slept[0] == 7 and len(slept) == 2


def test_retries_run_out_as_a_transient_error_and_a_404_is_absence():
    client, _ = _client(_Session(*[_Response(503)] * 4))
    with pytest.raises(TransientSourceError):
        client.quarterly_index(2024, 1)
    # Absence of a day's index is the absence of each kind (``form``, ``company``).
    client, _ = _client(_Session(_Response(404), _Response(404)))
    assert client.daily_index(date(2024, 1, 1)) is None
    client, _ = _client(_Session(_Response(403)))
    with pytest.raises(SourceError, match="HTTP 403"):
        client.daily_index(date(2024, 1, 2))


def test_the_archives_403_for_a_file_it_does_not_hold_is_absence():
    # EDGAR answers a missing file (a holiday's or an unpublished day's index, a
    # withdrawn filing) with a 403 and its storage's AccessDenied document.
    denied = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>AccessDenied</Code>'
        b"<Message>Access Denied</Message></Error>"
    )
    client, _ = _client(_Session(_Response(403, denied), _Response(403, denied)))
    assert client.daily_index(date(2026, 12, 4)) is None
    # The SEC's own refusal page stays an error: it is not absence.
    refused = b"<html><body>Your Request Originates from an Undeclared Automated Tool"
    client, _ = _client(_Session(_Response(403, refused)))
    with pytest.raises(SourceError, match="HTTP 403") as info:
        client.daily_index(date(2026, 12, 3))
    assert not isinstance(info.value, edgar.EdgarNotFound)


def test_a_day_without_a_form_index_is_read_from_its_company_index():
    denied = b"<Error><Code>AccessDenied</Code></Error>"
    company = _text("company-20261204.idx").encode("latin-1")
    session = _Session(_Response(403, denied), _Response(200, company))
    client, _ = _client(session)
    entries = client.daily_index(date(2026, 12, 4))
    assert len(entries) == 10
    assert session.calls[0][0].endswith("/daily-index/2026/QTR4/form.20261204.idx")
    assert session.calls[1][0].endswith("/daily-index/2026/QTR4/company.20261204.idx")
    # A day with a form index is not asked for its company index.
    form = _text("form-20261204.idx").encode("latin-1")
    session = _Session(_Response(200, form))
    client, _ = _client(session)
    assert len(client.daily_index(date(2026, 12, 4))) == 10
    assert len(session.calls) == 1


def test_a_quarter_without_a_form_index_is_read_from_its_company_index():
    gz = gzip.compress(_text("company-20261204.idx").encode("latin-1"))
    session = _Session(_Response(404), _Response(200, gz))
    client, _ = _client(session)
    assert len(client.quarterly_index(2026, 4)) == 10
    assert session.calls[1][0].endswith("/full-index/2026/QTR4/company.gz")
    # Neither: the quarter has no index.
    client, _ = _client(_Session(_Response(404), _Response(404)))
    with pytest.raises(edgar.EdgarNotFound):
        client.quarterly_index(2026, 4)


def test_the_client_throttles_to_its_rate(monkeypatch):
    """Nine requests at eight a second: the ninth waits for the window."""
    clock = {"now": 100.0}
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(base.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(base.time, "sleep", sleep)
    daily = _text("form-20240102.idx").encode("latin-1")
    client, _ = _client(_Session(*[_Response(200, daily)] * 9), rate_per_sec=8)
    for _ in range(9):
        client.daily_index(date(2024, 1, 2))
    assert len(waits) == 1 and 0 < waits[0] <= 1.01
