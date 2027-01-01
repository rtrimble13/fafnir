"""Fund holdings from Form N-PORT (ADR 0045, migration 0076).

The identity rules as pure functions, then the loader against a fake EDGAR and a
real database (FAFNIR_TEST_DSN). Every fund, trust, issuer and filing here is
SYNTHETIC; the parsers are tested in test_sources_nport.py.
"""

from __future__ import annotations

import gzip
import json
from datetime import date
from decimal import Decimal
from test.fafnir.test_classification import INDEX_HEAD, _NoThrottle, _Resp
from test.fafnir.test_sources_nport import header, report, series_block

import pytest
from click.testing import CliRunner

from fafnir.cli import main
from fafnir.db import repository as repo
from fafnir.ingest import holdings as hld
from fafnir.sources.base import SourceError, TransientSourceError
from fafnir.sources.edgar import EdgarClient

D = date
TRUST = "0009000001"
UIT = "0009000002"
Q = (2026, 3)


# ---------------------------------------------------------------------------
# The identity map (pure)
# ---------------------------------------------------------------------------
def _head(day, series, classes, *, cik=TRUST, acc=None):
    return {
        "cik": cik,
        "filing_date": day,
        "series_id": series,
        "classes": [{"class_id": c, "ticker": t} for c, t in classes],
        "accession_no": acc or f"acc-{day}-{series}",
    }


def _links(headers, *, symbol="ZZT", periods=(), sole=False, cik=TRUST):
    return [
        (i["fund_key"], i["class_id"], i["valid_from"], i["valid_to"])
        for i in hld.build_identity(
            headers, cik=cik, symbol=symbol, periods=periods, sole_fund_of_cik=sole
        )
    ]


def test_two_funds_of_one_trust_are_kept_apart():
    headers = [
        _head(D(2026, 1, 5), "S1", [("C1", "ZZT"), ("C9", "ZZTAX")]),
        _head(D(2026, 1, 6), "S2", [("C2", "ZZU")]),
    ]
    assert _links(headers) == [("S1", "C1", D(2026, 1, 5), None)]
    assert _links(headers, symbol="ZZU") == [("S2", "C2", D(2026, 1, 6), None)]


def test_a_fund_with_no_matching_ticker_is_not_linked_by_anything_else():
    headers = [_head(D(2026, 1, 5), "S1", [("C1", None)])]
    assert _links(headers, sole=True) == []
    # Another trust's class of the same ticker is not it.
    assert _links([_head(D(2026, 1, 5), "S1", [("C1", "ZZT")], cik=UIT)]) == []
    # One ticker on two classes says nothing.
    both = [_head(D(2026, 1, 5), "S1", [("C1", "ZZT"), ("C2", "ZZT")])]
    assert _links(both) == []


def test_the_ticker_is_the_one_of_the_filing_date():
    periods = [
        {"symbol": "OLD", "valid_from": D(1900, 1, 1), "valid_to": D(2026, 3, 1)},
        {"symbol": "ZZT", "valid_from": D(2026, 3, 2), "valid_to": None},
    ]
    headers = [
        _head(D(2026, 1, 5), "S7", [("C7", "ZZT")]),  # another fund's, then
        _head(D(2026, 1, 6), "S1", [("C1", "OLD")]),
        _head(D(2026, 4, 5), "S1", [("C1", "ZZT")]),
    ]
    assert _links(headers, periods=periods) == [("S1", "C1", D(2026, 1, 6), None)]


def test_a_filer_without_series_is_its_cik_when_one_fund_has_it():
    trust = [_head(D(2025, 1, 5), None, [], cik=UIT)]
    key = f"cik:{UIT}"
    assert _links(trust, sole=True, cik=UIT) == [(key, None, D(2025, 1, 5), None)]
    assert _links(trust, sole=False, cik=UIT) == []
    # It becomes a fund with a series: the first link closes the day before.
    turned = trust + [_head(D(2026, 1, 5), "S1", [("C1", "ZZT")], cik=UIT)]
    assert _links(turned, sole=True, cik=UIT) == [
        (key, None, D(2025, 1, 5), D(2026, 1, 4)),
        ("S1", "C1", D(2026, 1, 5), None),
    ]


# ---------------------------------------------------------------------------
# The loader
# ---------------------------------------------------------------------------
def position(
    name,
    *,
    cusip="N/A",
    isin=None,
    lei="N/A",
    pct="10",
    cat="EC",
    issuer="CORP",
    country="US",
):
    ids = f'<identifiers><isin value="{isin}"/></identifiers>' if isin else ""
    return (
        f"<invstOrSec><name>{name}</name><lei>{lei}</lei><title>{name}</title>"
        f"<cusip>{cusip}</cusip>{ids}<balance>1</balance><units>NS</units>"
        f"<curCd>USD</curCd><valUSD>{pct}</valUSD><pctVal>{pct}</pctVal>"
        f"<payoffProfile>Long</payoffProfile><assetCat>{cat}</assetCat>"
        f"<issuerCat>{issuer}</issuerCat><invCountry>{country}</invCountry>"
        "</invstOrSec>"
    )


class FakeEdgar:
    """``filings``: accession -> (cik, form, filing date, header text, document)."""

    def __init__(self):
        self.filings = {}
        self.requests = []
        self.failing = set()

    def add(self, n, cik, day, head, document, form="NPORT-P"):
        acc = f"{int(cik):010d}-26-{n:06d}"
        self.filings[acc] = (cik, form, day, head, document)
        return acc

    def get(self, url, headers=None, timeout=None, stream=False):
        self.requests.append(url)
        if "/full-index/" in url:
            year, q = url.split("/full-index/")[1].split("/")[:2]
            lines = [
                f"{form:<17}SYNTHETIC CO {int(cik):<49}{int(cik):<12}{day:%Y-%m-%d}  "
                f"edgar/data/{int(cik)}/{acc}.txt"
                for acc, (cik, form, day, _, _) in self.filings.items()
                if (day.year, (day.month - 1) // 3 + 1) == (int(year), int(q[3]))
            ]
            text = INDEX_HEAD + "\n".join(lines) + "\n"
            return _Resp(200, gzip.compress(text.encode("latin-1")))
        for acc, (_, _, _, head, document) in self.filings.items():
            if acc in self.failing and (acc in url or acc.replace("-", "") in url):
                return _Resp(502)
            if url.endswith(f"/{acc}.txt"):
                return _Resp(200, head.encode())
            if url.endswith(f"/{acc.replace('-', '')}/primary_doc.xml"):
                return _Resp(200, document) if document else _Resp(404)
        return _Resp(404)

    def client(self):
        client = EdgarClient(
            "fafnir-test admin@example.invalid", session=self, sleep=lambda s: None
        )
        client.limiter = _NoThrottle()
        return client

    def reads(self, part):
        return [u for u in self.requests if part in u]


def _security(db, symbol, *, cik=None, cusip=None, isin=None, bars=(), **kw):
    repo.ensure_exchange(db, "NYSE", "NYSE", "US")
    sid = repo.upsert_security(
        db,
        primary_symbol=symbol,
        company_name=f"{symbol} Corp",
        exchange_code="NYSE",
        cik=cik,
        cusip=cusip,
        isin=isin,
        **kw,
    )
    for day in bars:
        db.execute(
            "INSERT INTO core.daily_price (security_id, trade_date, open, high, low, "
            "close, volume, source) VALUES (%s, %s, 1, 1, 1, 1, 100, 'sharadar')",
            (sid, day),
        )
    return sid


ALPHA_LEI = "549300ZZZZZZZZZZZZ01"
BETA_LEI = "549300ZZZZZZZZZZZZ02"


@pytest.fixture()
def world(db):
    """A trust with two followed funds and one not, a unit investment trust, an
    exception, and an issuer with two share classes."""
    ids = {
        "ZZT": _security(db, "ZZT", cik=TRUST, is_etf=True),
        "ZZU": _security(db, "ZZU", cik="9000001", is_etf=True),
        "ZZS": _security(db, "ZZS", cik=UIT, is_etf=True),
        "ZZG": _security(db, "ZZG", cik="0009000003", is_etf=True),
        "ALA": _security(db, "ALA", cik="0000000111", cusip="11111A107"),
        "ALB": _security(db, "ALB", cik="0000000111", isin="US11111A2069"),
        "BET": _security(db, "BET", cik="0000000222", cusip="22222B101"),
    }
    for symbol in ("ZZT", "ZZU", "ZZS"):
        repo.set_holdings_fund(
            db,
            ids[symbol],
            purpose="asset_class_proxy",
            files_nport=True,
            note=None,
            added_by="test",
        )
    repo.set_holdings_fund(
        db,
        ids["ZZG"],
        purpose="other",
        files_nport=False,
        note="grantor trust",
        added_by="test",
    )
    edgar = FakeEdgar()
    stocks = (
        position("Alpha A", cusip="11111A107", lei=ALPHA_LEI, pct="50")
        + position("Alpha B", isin="US11111A2069", lei=ALPHA_LEI, pct="30")
        + position("Beta", cusip="22222B101", lei="N/A", pct="16")
        + position("Unknown Co", cusip="99999Z999", pct="3")
        + position("Swap on Alpha", cusip="11111A107", cat="DE", pct="1")
    )
    bonds = (
        position("Alpha 2031", cusip="7777AAAB3", lei=ALPHA_LEI, cat="DBT", pct="40")
        + position("Beta 2030", cusip="22222BAC1", cat="DBT", pct="25")
        + position("Gamma 2029", cusip="33333CAB2", lei=BETA_LEI, cat="DBT", pct="20")
        + position("US Treasury", cusip="912828ZZ1", cat="DBT", issuer="UST", pct="15")
    )
    edgar.add(
        1,
        TRUST,
        D(2026, 9, 23),
        header(series_block("S000099001", (("C000099001", "ZZT"),))),
        report(stocks, series="S000099001"),
    )
    edgar.add(
        2,
        TRUST,
        D(2026, 9, 24),
        header(series_block("S000099002", (("C000099002", "ZZU"),))),
        report(bonds, series="S000099002"),
    )
    edgar.add(
        3,
        TRUST,
        D(2026, 9, 24),
        header(series_block("S000099003", (("C000099003", "ZZX"),))),
        report(stocks, series="S000099003"),
    )
    edgar.add(4, UIT, D(2026, 8, 25), header(), report(stocks, series=None))
    # Not N-PORT, and a trust nobody follows.
    edgar.add(5, TRUST, D(2026, 9, 1), header(), None, form="N-CEN")
    edgar.add(6, "0009000009", D(2026, 9, 1), header(), report(stocks))
    return db, ids, edgar


def _load(db, edgar, **kw):
    return hld.load_holdings(db, edgar.client(), kw.pop("quarter", Q), **kw)


def _rows(db, accession):
    return {r["name"]: r for r in repo.fund_holdings_of(db, accession)}


@pytest.mark.integration
def test_a_quarter_loads_the_followed_funds_and_only_them(world):
    db, ids, edgar = world
    result = _load(db, edgar)
    assert (result.index_filings, result.headers_landed) == (4, 4)
    assert (result.reports_written, result.holdings_written) == (3, 14)
    assert result.unlinked == result.refused == result.unanswered == []
    # The unfollowed fund of the trust: its header landed, its report never read.
    assert not edgar.reads("000900000126000003/primary_doc.xml")
    assert not edgar.reads("/9000009/")
    links = db.fetchall(
        "SELECT security_id, fund_key, class_id, match_method, valid_from "
        "FROM core.fund_identity ORDER BY security_id"
    )
    assert [tuple(r.values()) for r in links] == [
        (ids["ZZT"], "S000099001", "C000099001", "class_ticker", D(2026, 9, 23)),
        (ids["ZZU"], "S000099002", "C000099002", "class_ticker", D(2026, 9, 24)),
        (ids["ZZS"], f"cik:{UIT}", None, "cik", D(2026, 8, 25)),
    ]
    run = db.fetchone(
        "SELECT status, rows_inserted FROM ops.ingestion_run WHERE endpoint = 'nport'"
    )
    assert run == {"status": "success", "rows_inserted": 4 + 3 + 14}


@pytest.mark.integration
def test_positions_resolve_or_are_kept_unresolved(world):
    db, ids, edgar = world
    _load(db, edgar)
    rows = _rows(db, "0009000001-26-000001")
    assert {n: (r["security_id"], r["resolution"]) for n, r in rows.items()} == {
        "Alpha A": (ids["ALA"], "cusip"),
        "Alpha B": (ids["ALB"], "isin"),
        "Beta": (ids["BET"], "cusip"),
        "Unknown Co": (None, "none"),
        # The contract's CUSIP is the share's: a swap is not the share.
        "Swap on Alpha": (None, "none"),
    }


@pytest.mark.integration
def test_share_classes_and_bonds_add_up_per_issuer(world):
    db, ids, edgar = world
    _load(db, edgar)
    stock, bond = "0009000001-26-000001", "0009000001-26-000002"
    assert [
        (r["issuer_key"], r["positions"], r["weight_pct"], r["symbols"])
        for r in repo.fund_issuers_of(db, stock)
    ] == [
        ("cik:0000000111", 2, Decimal(80), ["ALA", "ALB"]),
        ("cik:0000000222", 1, Decimal(16), ["BET"]),
        ("cusip6:99999Z", 1, Decimal(3), None),
    ]
    rows = _rows(db, bond)
    assert {n: (r["issuer_key"], r["issuer_method"]) for n, r in rows.items()} == {
        # By LEI, shown by the share classes in the other fund.
        "Alpha 2031": ("cik:0000000111", "lei"),
        # No LEI filed: by the issuer part of Beta's CUSIP.
        "Beta 2030": ("cik:0000000222", "cusip6"),
        "Gamma 2029": (f"lei:{BETA_LEI}", None),
        "US Treasury": ("cusip6:912828", None),
    }


@pytest.mark.integration
def test_an_lei_the_positions_disagree_on_links_nothing(world):
    db, ids, edgar = world
    edgar.add(
        7,
        UIT,
        D(2026, 9, 25),
        header(),
        report(position("Beta", cusip="22222B101", lei=ALPHA_LEI), series=None),
    )
    _load(db, edgar)
    # Four of five positions with the LEI are Alpha's: under the 90% asked for.
    assert not db.fetchall("SELECT 1 FROM core.issuer_identifier WHERE scheme = 'lei'")
    row = _rows(db, "0009000001-26-000002")["Alpha 2031"]
    assert (row["issuer_cik"], row["issuer_key"]) == (None, f"lei:{ALPHA_LEI}")


def _foreign_issuer(edgar):
    """A foreign company's shares (an LEI, no CUSIP) in one fund, its dollar bond
    (both) in the other. Neither position is a security fafnir holds."""
    edgar.add(
        7,
        UIT,
        D(2026, 9, 25),
        header(),
        report(
            position("Beta ord", isin="GB00ZZZZZZ11", lei=BETA_LEI, pct="60")
            + position("Beta 2035", cusip="22222BAD9", lei=BETA_LEI, cat="DBT")
            + position("Swap on Beta", lei=BETA_LEI, cat="DE", pct="1"),
            series=None,
        ),
    )
    return "0009000002-26-000007"


@pytest.mark.integration
def test_foreign_shares_and_dollar_bonds_of_one_lei_are_one_issuer(world):
    db, ids, edgar = world
    accession = _foreign_issuer(edgar)
    _load(db, edgar)
    rows = _rows(db, accession)
    assert {n: (r["issuer_key"], r["issuer_method"]) for n, r in rows.items()} == {
        "Beta ord": ("cik:0000000222", "lei"),
        "Beta 2035": ("cik:0000000222", "lei"),
        "Swap on Beta": (None, None),
    }
    # And in the other fund, where the bond's own CUSIP says nothing.
    gamma = _rows(db, "0009000001-26-000002")["Gamma 2029"]
    assert gamma["issuer_key"] == "cik:0000000222"


@pytest.mark.integration
def test_a_bought_companys_bonds_do_not_name_the_buyers(world):
    """Its old bonds carry the buyer's LEI: they keep their own issuer, and the
    buyer's positions do not take it."""
    db, ids, edgar = world
    db.execute(
        "UPDATE core.security SET is_actively_trading = false WHERE security_id = %s",
        (ids["BET"],),
    )
    accession = _foreign_issuer(edgar)
    _load(db, edgar)
    rows = _rows(db, accession)
    assert rows["Beta ord"]["issuer_key"] == f"lei:{BETA_LEI}"
    assert (rows["Beta 2035"]["issuer_cik"], rows["Beta 2035"]["issuer_method"]) == (
        "0000000222",
        "cusip6",
    )


@pytest.mark.integration
def test_a_resolved_position_outweighs_what_a_cusip_shows(world):
    """Alpha's LEI is on its shares; a bond with Beta's CUSIP and that LEI changes
    nothing, however many there are."""
    db, ids, edgar = world
    bonds = "".join(
        position(f"Odd {i}", cusip=f"22222BA{i}0", lei=ALPHA_LEI, cat="DBT", pct="1")
        for i in range(9)
    )
    edgar.add(7, UIT, D(2026, 9, 25), header(), report(bonds, series=None))
    _load(db, edgar)
    link = db.fetchone(
        "SELECT cik, agreeing, observed FROM core.issuer_identifier "
        "WHERE scheme = 'lei' AND identifier = %s",
        (ALPHA_LEI,),
    )
    assert (link["cik"], link["agreeing"]) == ("0000000111", link["observed"])


@pytest.mark.integration
def test_a_cusip_on_two_securities_is_settled_by_trading_dates_or_not_at_all(world):
    db, ids, edgar = world
    old = _security(
        db,
        "BETQ",
        cusip="22222B101",
        cik="0000000222",
        is_actively_trading=False,
        delisted_date=D(2024, 3, 1),
        bars=[D(2024, 1, 2)],
    )
    _load(db, edgar)
    row = _rows(db, "0009000001-26-000001")["Beta"]
    assert (row["security_id"], row["resolution"]) == (None, "ambiguous")
    for day in (D(2026, 7, 1), D(2026, 8, 3)):
        db.execute(
            "INSERT INTO core.daily_price (security_id, trade_date, open, high, low, "
            "close, volume, source) VALUES (%s, %s, 1, 1, 1, 1, 1, 'sharadar')",
            (ids["BET"], day),
        )
    before = len(edgar.requests)
    assert hld.rebuild_holdings(db).reports_written == 3
    assert len(edgar.requests) == before
    row = _rows(db, "0009000001-26-000001")["Beta"]
    assert (row["security_id"], row["resolution"]) == (ids["BET"], "cusip")
    assert old != ids["BET"]


@pytest.mark.integration
def test_a_second_run_reads_only_the_index_and_changes_nothing(world):
    db, _, edgar = world
    _load(db, edgar)
    snap = "SELECT * FROM core.fund_holding ORDER BY accession_no, line_no"
    before, edgar.requests = db.fetchall(snap), []
    again = _load(db, edgar)
    assert len(edgar.requests) == 1 and "/full-index/" in edgar.requests[0]
    assert (again.headers_already_landed, again.reports_already_loaded) == (4, 3)
    assert (again.headers_landed, again.reports_written) == (0, 0)
    assert db.fetchall(snap) == before


@pytest.mark.integration
def test_a_dry_run_reads_everything_and_writes_nothing(world):
    db, _, edgar = world
    result = _load(db, edgar, dry_run=True)
    assert result.reports_written == 3 and result.trial["loaded"] == 3
    for table in (
        "landing.nport_filing",
        "core.fund_identity",
        "core.fund_report",
        "core.issuer_identifier",
        "ops.ingestion_run",
    ):
        assert db.fetchval(f"SELECT count(*) FROM {table}") == 0, table


@pytest.mark.integration
def test_an_amendment_is_known_only_from_its_acceptance(world):
    db, ids, edgar = world
    _load(db, edgar)
    amended = edgar.add(
        8,
        TRUST,
        D(2026, 11, 2),
        header(
            series_block("S000099001", (("C000099001", "ZZT"),)),
            accepted="20261102090000",
        ),
        report(position("Alpha A", cusip="11111A107", pct="99")),
        form="NPORT-P/A",
    )
    _load(db, edgar, quarter=(2026, 4))
    sid = ids["ZZT"]
    assert repo.fund_report_as_of(db, sid)["accession_no"] == amended
    then = repo.fund_report_as_of(
        db,
        sid,
        known_by=hld.parse_nport_header(header(accepted="20261102085959")).accepted_at,
    )
    assert then["accession_no"] == "0009000001-26-000001"
    before = repo.fund_report_as_of(
        db,
        sid,
        known_by=hld.parse_nport_header(header(accepted="20260923130004")).accepted_at,
    )
    assert before is None
    # Two reports of one period: neither replaced the other.
    assert (
        db.fetchval(
            "SELECT count(*) FROM core.fund_report WHERE fund_key = 'S000099001'"
        )
        == 2
    )


@pytest.mark.integration
def test_what_edgar_does_not_answer_is_read_by_the_next_run(world):
    db, _, edgar = world
    late = "0009000001-26-000002"
    edgar.failing = {late}
    first = _load(db, edgar)
    assert first.unanswered == [late] and first.reports_written == 2
    assert first.unlinked == ["ZZU"]
    edgar.failing = set()
    second = _load(db, edgar)
    assert (second.unanswered, second.reports_written) == ([], 1)


@pytest.mark.integration
def test_edgar_down_ends_the_run(world, monkeypatch):
    db, _, edgar = world
    monkeypatch.setattr(hld, "UNANSWERED_IN_A_ROW", 2)
    edgar.failing = set(edgar.filings)
    with pytest.raises(TransientSourceError, match="in a row"):
        _load(db, edgar)


@pytest.mark.integration
def test_a_report_that_does_not_read_is_refused_and_kept(world):
    db, _, edgar = world
    acc = "0009000001-26-000001"
    cik, form, day, head, document = edgar.filings[acc]
    edgar.filings[acc] = (cik, form, day, head, document.replace(b">50<", b">x<"))
    result = _load(db, edgar)
    assert len(result.refused) == 1 and "position 1" in result.refused[0]
    assert db.fetchval("SELECT status FROM ops.ingestion_run") == "partial"
    assert repo.nport_document(db, acc) is not None
    assert acc not in repo.loaded_fund_reports(db, [acc])


@pytest.mark.integration
def test_a_report_of_another_series_than_its_header_is_refused(world):
    db, _, edgar = world
    acc = "0009000001-26-000001"
    cik, form, day, head, document = edgar.filings[acc]
    other = document.replace(b"S000099001", b"S000099003")
    edgar.filings[acc] = (cik, form, day, head, other)
    assert "its header for S000099001" in _load(db, edgar).refused[0]


@pytest.mark.integration
def test_the_trial_measures_each_fund_and_names_what_is_missing(world):
    db, ids, edgar = world
    lost = _security(db, "ZZL", cik=TRUST, is_etf=True)
    repo.set_holdings_fund(
        db, lost, purpose="other", files_nport=True, note=None, added_by="test"
    )
    _load(db, edgar)
    found = hld.trial(db, Q)
    by = {f["symbol"]: f for f in found["funds"]}
    assert {s: f["status"] for s, f in by.items()} == {
        "ZZT": "loaded",
        "ZZU": "loaded",
        "ZZS": "loaded",
        "ZZG": "exception",
        "ZZL": "unlinked",
    }
    t = by["ZZT"]
    assert (t["weight"], t["weight_resolved"]) == (Decimal(100), Decimal(96))
    assert (t["us_equity_weight"], t["us_equity_resolved"]) == (99, 96)
    assert (t["us_equity_fund"], t["covered"]) == (True, True)
    assert t["days_to_public"] == (D(2026, 9, 23) - D(2026, 7, 31)).days
    b = by["ZZU"]
    assert (b["us_equity_fund"], b["corporate_weight"]) == (False, 85)
    assert (b["corporate_issuer_cik"], b["corporate_issuer_any"]) == (65, 85)
    assert (found["us_equity_funds"], found["us_equity_covered"]) == (2, 2)
    assert (found["loaded"], found["unlinked"], found["exceptions"]) == (3, 1, 1)
    assert found["size"]["holdings"] == 14 and found["size"]["core_bytes"] > 0


@pytest.mark.integration
def test_a_merge_takes_the_holdings_along(world):
    db, ids, edgar = world
    _load(db, edgar)
    twin = _security(db, "ZZTN", cik=TRUST, is_etf=True)
    repo._fold_security_descriptions(db, from_id=ids["ZZT"], to_id=twin)
    repo._fold_security_descriptions(db, from_id=ids["BET"], to_id=ids["ALA"])
    assert repo.fund_identity_rows(db, ids["ZZT"]) == []
    assert repo.fund_identity_rows(db, twin)[0]["fund_key"] == "S000099001"
    assert _rows(db, "0009000001-26-000001")["Beta"]["security_id"] == ids["ALA"]


@pytest.mark.integration
def test_what_cannot_be_loaded_is_said(world):
    db, ids, edgar = world
    with pytest.raises(ValueError, match="start in 2019Q4"):
        _load(db, edgar, quarter=(2019, 3))
    with pytest.raises(ValueError, match="none of the funds named"):
        _load(db, edgar, security_ids=[ids["ZZG"]])
    with pytest.raises(SourceError):
        hld.load_holdings(db, _Down().client(), Q)


class _Down(FakeEdgar):
    def get(self, url, **kw):
        return _Resp(404)


@pytest.mark.integration
def test_the_commands_follow_load_and_show(world, migrated_dsn, tmp_path, monkeypatch):
    db, ids, edgar = world
    monkeypatch.setenv("FAFNIR_DSN", migrated_dsn)
    monkeypatch.setenv("FAFNIR_EDGAR_USER_AGENT", "fafnir-test admin@example.invalid")
    monkeypatch.setattr(
        "fafnir.sources.edgar.EdgarClient", lambda *a, **k: edgar.client()
    )

    def run(*args, ok=True):
        done = CliRunner().invoke(main, list(args))
        assert (done.exit_code == 0) is ok, done.output
        return done.output

    assert "removed" in run("holdings", "funds", "remove", "ZZS")
    run("holdings", "funds", "add", "ZZS", "--purpose", "index_tracker", "--by", "me")
    assert "needs --note" in run(
        "holdings", "funds", "add", "ZZG", "--purpose", "other", "--no-nport", ok=False
    )
    listed = json.loads(run("holdings", "funds", "list", "--json"))
    assert {r["symbol"]: r["purpose"] for r in listed}["ZZS"] == "index_tracker"
    assert "grantor trust" in run("holdings", "funds", "list")

    assert "say which" in run("ingest", "holdings", ok=False)
    out = run("ingest", "holdings", "--quarter", "2026Q3", "--fund", "ZZT", "--dry-run")
    assert "nothing written" in out and "1 written with 5 positions" in out
    assert "no report loaded" in run("holdings", "show", "ZZT", ok=False)
    out = run("ingest", "holdings", "--quarter", "2026Q3")
    assert "3 written with 14 positions" in out
    assert "US-equity funds at 95% resolved: 2 of 2" in out
    assert "3 loaded" in run("holdings", "trial", "2026Q3")
    assert "3 written" in run("ingest", "holdings", "--rebuild")
    shown = run("holdings", "show", "ZZT", "--by-issuer")
    assert "80.00  cik:0000000111" in shown and "ALA ALB" in shown
    assert "Beta" in run("holdings", "show", f"sid:{ids['ZZT']}", "--top", "3")
    assert "with those dates" in run(
        "holdings", "show", "ZZT", "--known-by", "2026-09-22", ok=False
    )
    run("holdings", "show", "ZZT", "--known-by", "2026-09-23")
