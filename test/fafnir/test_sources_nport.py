"""The N-PORT header and report parsers (ADR 0045), on SYNTHETIC files.

The files are written here in the layout of filings read on sec.gov on 2026-12-31
(SPY's 0001410368-26-123764, iShares' 0001004726-26-006424 and -008828): the tags
and their nesting are theirs, the funds and amounts are not.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from fafnir.sources import nport
from fafnir.sources.base import SourceError

ET = ZoneInfo("America/New_York")


def header(series="", accepted="20260923130005", period="20260731", end=True) -> str:
    return (
        "<SEC-DOCUMENT>0009999999-26-000001.txt : 20260923\n"
        "<SEC-HEADER>0009999999-26-000001.hdr.sgml : 20260923\n"
        f"<ACCEPTANCE-DATETIME>{accepted}\n"
        "ACCESSION NUMBER:\t\t0009999999-26-000001\n"
        "CONFORMED SUBMISSION TYPE:\tNPORT-P\n"
        f"CONFORMED PERIOD OF REPORT:\t{period}\n"
        "FILED AS OF DATE:\t\t20260923\n\nFILER:\n\n\tCOMPANY DATA:\t\n"
        "\t\tCENTRAL INDEX KEY:\t\t\t0009999999\n\n"
        + series
        + ("</SEC-HEADER>\n<DOCUMENT>\n<TYPE>NPORT-P\n" if end else "")
    )


def series_block(series_id="S000099001", classes=(("C000099001", "ZZT"),)) -> str:
    body = "".join(
        f"<CLASS-CONTRACT>\n<CLASS-CONTRACT-ID>{cid}\n"
        f"<CLASS-CONTRACT-NAME>Class {cid}\n"
        + (f"<CLASS-CONTRACT-TICKER-SYMBOL>{ticker}\n" if ticker else "")
        + "</CLASS-CONTRACT>\n"
        for cid, ticker in classes
    )
    return (
        "<SERIES-AND-CLASSES-CONTRACTS-DATA>\n<EXISTING-SERIES-AND-CLASSES-CONTRACTS>\n"
        f"<SERIES>\n<OWNER-CIK>0009999999\n<SERIES-ID>{series_id}\n"
        f"<SERIES-NAME>Synthetic {series_id}\n{body}</SERIES>\n"
        "</EXISTING-SERIES-AND-CLASSES-CONTRACTS>\n"
        "</SERIES-AND-CLASSES-CONTRACTS-DATA>\n"
    )


def test_a_header_gives_the_series_its_classes_and_when_it_was_accepted():
    got = nport.parse_nport_header(
        header(series_block(classes=(("C000099001", "ZZT"), ("C000099002", None))))
    )
    assert got.accepted_at == datetime(2026, 9, 23, 13, 0, 5, tzinfo=ET)
    assert got.period_end == date(2026, 7, 31)
    assert (got.series_id, got.series_name) == ("S000099001", "Synthetic S000099001")
    assert [(c.class_id, c.ticker) for c in got.classes] == [
        ("C000099001", "ZZT"),
        ("C000099002", None),
    ]


def test_a_unit_investment_trust_has_no_series():
    got = nport.parse_nport_header(header())
    assert got.series_id is None and got.classes == ()


@pytest.mark.parametrize(
    "text, why",
    [
        (header(end=False), "no end tag"),
        (header(accepted=""), "no ACCEPTANCE-DATETIME"),
        (header(accepted="20261399000000"), "bad date"),
        (header(series_block() + series_block("S000099002")), "names 2 series"),
    ],
)
def test_a_header_that_does_not_read_is_refused(text, why):
    with pytest.raises(SourceError, match=why):
        nport.parse_nport_header(text)


def report(positions: str, *, net="1000.00", series="S000099001") -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<edgarSubmission xmlns="http://www.sec.gov/edgar/nport"
  xmlns:com="http://www.sec.gov/edgar/common">
 <headerData><submissionType>NPORT-P</submissionType></headerData>
 <formData>
  <genInfo><regName>Synthetic Trust</regName><regCik>0009999999</regCik>
   <seriesName>Synthetic Fund</seriesName>
   {f'<seriesId>{series}</seriesId>' if series else ''}
   <repPdEnd>2026-12-31</repPdEnd><repPdDate>2026-07-31</repPdDate></genInfo>
  <fundInfo><totAssets>1010.00</totAssets><totLiabs>10.00</totLiabs>
   <netAssets>{net}</netAssets></fundInfo>
  <invstOrSecs>{positions}</invstOrSecs>
 </formData>
</edgarSubmission>""".encode()


EQUITY = """<invstOrSec><name>Alpha Inc</name><lei>549300ZZZZZZZZZZZZ01</lei>
 <title>Alpha Inc Class A</title><cusip>11111A107</cusip>
 <identifiers><isin value="US11111A1079"/></identifiers>
 <balance>10.5</balance><units>NS</units><curCd>USD</curCd><valUSD>700.25</valUSD>
 <pctVal>70.025</pctVal><payoffProfile>Long</payoffProfile><assetCat>EC</assetCat>
 <issuerCat>CORP</issuerCat><invCountry>US</invCountry>
 <isRestrictedSec>N</isRestrictedSec><fairValLevel>1</fairValLevel></invstOrSec>"""

BOND = """<invstOrSec><name>Alpha Inc</name><lei>N/A</lei>
 <title>Alpha Inc 3.5% 2031</title><cusip>11111AAB3</cusip>
 <identifiers><isin value="US11111AAB35"/></identifiers>
 <balance>200</balance><units>PA</units><curCd>USD</curCd><valUSD>190</valUSD>
 <pctVal>19</pctVal><payoffProfile>Long</payoffProfile><assetCat>DBT</assetCat>
 <issuerCat>CORP</issuerCat><invCountry>US</invCountry>
 <isRestrictedSec>Y</isRestrictedSec><fairValLevel>2</fairValLevel>
 <debtSec><maturityDt>2031-02-15</maturityDt><couponKind>Fixed</couponKind>
  <annualizedRt>3.5</annualizedRt></debtSec></invstOrSec>"""

FOREIGN = """<invstOrSec><name>Beta Ltd</name><lei>N/A</lei><title>Beta Ltd</title>
 <cusip>000000000</cusip><identifiers><isin value="ZA0000000001"/>
  <ticker value="NA"/></identifiers>
 <balance>1</balance><units>OU</units><descOthUnits>Units</descOthUnits>
 <currencyConditional curCd="ZAR" exchangeRt="17.5"/><valUSD>-1E2</valUSD>
 <pctVal>-10</pctVal><payoffProfile>N/A</payoffProfile>
 <assetConditional assetCat="OTHER" desc="Rights"/>
 <issuerConditional issuerCat="OTHER" desc="Fund"/><invCountry>NA</invCountry>
 <fairValLevel>N/A</fairValLevel></invstOrSec>"""


def test_a_report_reads_every_field_as_filed():
    got = nport.parse_nport(report(EQUITY + BOND + FOREIGN))
    assert (got.cik, got.series_id) == ("0009999999", "S000099001")
    assert (got.report_date, got.fiscal_year_end) == (
        date(2026, 7, 31),
        date(2026, 12, 31),
    )
    assert got.net_assets == Decimal("1000.00")
    a, b, c = got.holdings
    assert [h.line_no for h in got.holdings] == [1, 2, 3]
    assert (a.cusip, a.isin, a.lei) == (
        "11111A107",
        "US11111A1079",
        "549300ZZZZZZZZZZZZ01",
    )
    assert (a.balance, a.value_usd, a.weight_pct) == (
        Decimal("10.5"),
        Decimal("700.25"),
        Decimal("70.025"),
    )
    assert (a.is_restricted, b.is_restricted, c.is_restricted) == (False, True, None)
    assert (b.maturity_date, b.coupon_kind, b.coupon_rate, b.lei) == (
        date(2031, 2, 15),
        "Fixed",
        Decimal("3.5"),
        None,
    )
    # A CUSIP of zeros is none; NA is a country (Namibia) and a ticker, not "none".
    assert (c.cusip, c.ticker, c.country) == (None, "NA", "NA")
    assert (c.currency, c.exchange_rate, c.units) == ("ZAR", Decimal("17.5"), "Units")
    assert (c.asset_category, c.issuer_category) == ("Rights", "Fund")
    assert (c.payoff_profile, c.fair_value_level) == (None, None)
    assert c.value_usd == Decimal("-100")


@pytest.mark.parametrize(
    "document, why",
    [
        (b"not xml", "not XML"),
        (b"<!DOCTYPE x><x/>", "declares a DTD"),
        (report(EQUITY.replace("70.025", "seventy")), "position 1: pctVal"),
        (report(EQUITY.replace("700.25", "NaN")), "position 1: valUSD"),
        (report(EQUITY).replace(b"<repPdDate>2026-07-31", b"<repPdDate>"), "repPdDate"),
    ],
)
def test_a_report_that_does_not_read_is_refused_whole(document, why):
    with pytest.raises(SourceError, match=why):
        nport.parse_nport(document)
