"""The three TIPS sources' parsers (ADR 0046): no test here reaches the network.

The auction and price rows are Treasury's own, read on 2026-12-31; the curve rows
are the Fed's. All are public-domain figures. The damaged ones are made up.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest

from fafnir.sources import fedcurve, fedinvest, fiscaldata
from fafnir.sources.base import SourceError

AUCTION = {
    "cusip": "91282CPH8", "security_type": "Note", "original_security_term": "5-Year",
    "int_rate": "1.125", "dated_date": "2025-10-15", "maturity_date": "2030-10-15",
    "ref_cpi_on_orig_dated_date": "323.46710", "reopening": "Yes",
    "announcemt_date": "2025-12-11", "comp_auction_close_date": "2025-12-18",
    "issue_date": "2025-12-31", "high_yield": "1.433", "adj_price": "99.222140",
    "index_ratio_on_issue_date": "1.00653", "grand_total_par_awarded": "26557802400",
}  # fmt: skip
INDEX = {
    "cusip": "91282CPH8",
    "index_date": "2025-12-01",
    "ref_cpi": "324.80000",
    "index_ratio": "1.00412",
    "xml_link": "CPI_20251126.xml",
}


# -- Fiscal Data ----------------------------------------------------------------
def test_an_auction_row_is_read_as_exact_decimals_and_dates():
    a = fiscaldata.parse_auction(AUCTION)
    assert (a.coupon_pct, a.ref_cpi_dated_date) == (D("1.125"), D("323.46710"))
    assert a.is_reopening and a.auction_date == date(2025, 12, 18)


@pytest.mark.parametrize(
    "field, value, says",
    [
        ("int_rate", "null", "int_rate of 91282CPH8 is missing"),
        ("int_rate", "abc", "not a number"),
        ("int_rate", "NaN", "not a number"),
        ("maturity_date", "10/15/2030", "not a date"),
        ("reopening", "Maybe", "not Yes or No"),
        ("cusip", None, "is missing"),
    ],
)
def test_an_auction_row_that_is_not_what_it_says_is_refused(field, value, says):
    with pytest.raises(SourceError, match=says):
        fiscaldata.parse_auction({**AUCTION, field: value})


def test_an_index_row_takes_its_publication_day_from_its_files_name():
    assert fiscaldata.parse_index_row(INDEX).published_on == date(2025, 11, 26)
    for name in ("CPI_20251340.xml", "index.xml"):
        with pytest.raises(SourceError, match="publication day"):
            fiscaldata.parse_index_row({**INDEX, "xml_link": name})


def test_pages_are_followed_and_a_short_answer_is_refused(monkeypatch):
    client = fiscaldata.FiscalDataClient(base_url="http://example.invalid")
    pages = {1: [INDEX], 2: [{**INDEX, "index_date": "2025-12-02"}], 3: []}
    asked = []

    def get(url, params):
        asked.append((url.rsplit("/", 1)[1], params["filter"], params["page[number]"]))
        return (
            {
                "data": pages[params["page[number]"]],
                "meta": {"total-count": total},
            },
            200,
            1,
        )

    monkeypatch.setattr(client, "_get", get)
    total = 2
    rows = list(
        client.tips_index(
            start=date(2025, 12, 1), before=date(2025, 12, 3), retiring=True
        )
    )
    assert [r.index_date.day for r in rows] == [1, 2]
    where = "index_date:gte:2025-12-01,index_date:lt:2025-12-03"
    assert asked == [("tips_cpi_data_detail", where, n) for n in (1, 2)]
    total = 3
    with pytest.raises(SourceError, match="2 of 3 rows"):
        list(client.tips_index(start=date(2025, 12, 1)))


# -- Treasury's price page --------------------------------------------------------
ROWS = [
    (
        "912797VJ3",
        "MARKET BASED BILL",
        "0.000%",
        "12/31/2026",
        "",
        "0.000000",
        "99.988694",
        "100.000000",
    ),
    (
        "912810TE8",
        "TIPS",
        "0.125%",
        "02/15/2052",
        "",
        "45.578125",
        "45.500000",
        "45.468750",
    ),
    (
        "912810PS1",
        "TIPS",
        "2.375%",
        "01/15/2027",
        "",
        "0.000000",
        "99.687500",
        "0.000000",
    ),
]
HEAD = "CUSIP,SECURITY TYPE,RATE,MATURITY DATE,CALL DATE,BUY,SELL,END OF DAY"


def page(rows=ROWS, heading="Prices For: December 30, 2026") -> bytes:
    cells = "".join(
        "<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows
    )
    return (
        f"<!DOCTYPE html><html><body><h2>{heading}</h2><table><tr><td>menu</td></tr>"
        f"</table><table><tr><th>CUSIP</th></tr>{cells}</table></body></html>"
    ).encode()


def as_csv(rows=ROWS, head=True) -> bytes:
    lines = ([HEAD] if head else []) + [",".join(r) for r in rows]
    return ("\r\n".join(lines) + "\r\n").encode()


def test_a_saved_page_gives_its_own_day_and_only_the_tips():
    got = fedinvest.parse(page())
    assert (got.price_date, got.securities) == (date(2026, 12, 30), 3)
    bond, soon = got.tips
    assert (bond.cusip, bond.coupon_pct) == ("912810TE8", D("0.125"))
    assert (bond.buy, bond.end_of_day) == (D("45.578125"), D("45.468750"))
    # 0.000000 is "no price posted", never a price of nothing.
    assert (soon.buy, soon.sell, soon.end_of_day) == (None, D("99.687500"), None)


@pytest.mark.parametrize("head", [True, False])
def test_a_csv_reads_the_same_but_needs_its_day(head):
    day = date(2026, 12, 30)
    got = fedinvest.parse(as_csv(head=head), price_date=day)
    assert got.tips == fedinvest.parse(page()).tips
    with pytest.raises(SourceError, match="--date"):
        fedinvest.parse(as_csv(head=head))


@pytest.mark.parametrize(
    "content, day, says",
    [
        (page(), date(2026, 12, 29), "are for 2026-12-30, not 2026-12-29"),
        (page(heading="Select a date"), None, "does not say which day"),
        (page(rows=[]), None, "holds no prices"),
        (page(rows=ROWS[:1]), None, "holds no TIPS"),
        (page(rows=[ROWS[1], ROWS[1]]), None, "a TIPS twice"),
        (as_csv(rows=[r[:7] for r in ROWS]), date(2026, 12, 30), "a row is not"),
        (page(rows=[(*ROWS[1][:5], "-1", "0", "0")]), None, "not a price"),
        (page(rows=[(*ROWS[1][:5], "0", "0", "0")]), None, "no price at all"),
        (page(rows=[(*ROWS[1][:3], "2052-02-15", *ROWS[1][4:])]), None, "maturity"),
    ],
)
def test_a_file_that_is_not_a_days_prices_is_refused(content, day, says):
    with pytest.raises(SourceError, match=says):
        fedinvest.parse(content, price_date=day)


# -- the Fed's curve --------------------------------------------------------------
CURVE_HEAD = "Date,BETA0,BETA1,BETA2,BETA3,TAU1,TAU2,TIPSY10"
CURVE = [
    "1999-01-04,3.06962563723278,0.57951953820227,1.84680096578377,NA,4.02150011062622,NA,3.8",
    "1999-01-18,NA,NA,NA,NA,NA,NA,NA",
    "2026-12-24,1.3,3.25,1.6e-05,6.57,0.9,14.1,2.8",
]  # fmt: skip


def curve_file(rows=CURVE, head=CURVE_HEAD) -> bytes:
    note = '"Note: This is not an official release, and\nmay be revised."'
    return (
        "\ufeff" + "\n".join([note, "", "Series,Mnemonic", "", head, *rows])
    ).encode()


def test_the_curve_file_reads_past_its_notes_and_leaves_out_holidays():
    old, new = fedcurve.parse(curve_file())
    assert (old.curve_date, old.beta3, old.tau2) == (date(1999, 1, 4), None, None)
    assert (new.beta2, new.tau2) == (D("0.000016"), D("14.1"))


@pytest.mark.parametrize(
    "content, says",
    [
        (curve_file(head="Date,BETA0"), "no column BETA1"),
        (b"<html>moved</html>", "no column"),
        (curve_file(rows=[CURVE[2][:20]]), "breaks off"),
        (curve_file(rows=["2026-12-24,1,2,3,4,5,NA,6"]), "not a whole curve"),
        (curve_file(rows=["2026-12-24,1,2,3,NA,-5,NA,6"]), "not a whole curve"),
        (curve_file(rows=["2026-12-24,1,2,x,NA,5,NA,6"]), "not a day's parameters"),
        (curve_file(rows=CURVE[1:2]), "holds no curve"),
        (curve_file(rows=[CURVE[2], CURVE[0]]), "in order"),
    ],
)
def test_a_curve_file_that_is_not_whole_is_refused(content, says):
    with pytest.raises(SourceError, match=says):
        fedcurve.parse(content)


def test_the_curve_is_downloaded_as_bytes(monkeypatch):
    client = fedcurve.FedCurveClient(url="http://example.invalid/c.csv")

    class Response:
        status_code, headers, content = 200, {}, curve_file()

        def raise_for_status(self):
            pass

    monkeypatch.setattr(client._session, "get", lambda *a, **k: Response())
    assert len(client.curve()) == 2
    assert client.bytes_downloaded == len(curve_file())
