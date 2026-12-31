"""Funds loaded by hand (ADR 0047, migration 0079): `fafnir fund` and `duk fund mix`.

What can go silently wrong here, and so what is tested:

* a distribution counted twice, or left out of total returns without a word;
* a value already stored replaced, a vendor's above all;
* a file half loaded;
* a share read in the wrong unit, or a shortfall hidden;
* a split read before it was published, or an older version read as current.

Every fund, price and split here is SYNTHETIC.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal as D

import pytest
from click.testing import CliRunner

from duk.cli import main as duk
from duk.datasource import db as ds_db
from duk.datasource.base import DataSourceError
from fafnir.cli import main
from fafnir.db import repository as repo
from fafnir.dq import checks
from fafnir.ingest import funds

TODAY = date(2026, 12, 31)


# ---------------------------------------------------------------------------
# Reading files
# ---------------------------------------------------------------------------
def _refused(call, *said):
    with pytest.raises(funds.FileRefused) as err:
        call()
    for text in said:
        assert text in str(err.value), err.value
    return err.value


def test_a_download_reads_as_it_comes():
    file = funds.parse_prices(
        b"\xef\xbb\xbf\r\nDate,Open,Close,Adj Close,Dividends\r\n"
        b'"Dec 30, 2026",1,"$1,012.34",1000.1,\r\n12/31/2026,,18.129999,17,0.25\r\n,,,,\r\n',
        fund="zzgrx",
    )
    assert [(r.line, r.fund, r.day, r.nav, r.paid) for r in file.rows] == [
        (3, "ZZGRX", date(2026, 12, 30), D("1012.34"), {}),
        (4, "ZZGRX", date(2026, 12, 31), D("18.129999"), {"dividends": D("0.25")}),
    ]
    assert file.ignored == ["Open", "Adj Close"]


@pytest.mark.parametrize("sep", [",", ";", "\t"])
def test_a_file_may_hold_several_funds_and_several_kinds_of_distribution(sep):
    text = "Fund,NAV Date,NAV,Income,Long-Term Gain\nzza,20261230,10,0.1,0.2\n"
    text += "ZZB,2026-12-30,n/a,,1.5\n"
    file = funds.parse_prices(text.replace(",", sep).encode())
    assert [(r.fund, r.nav, sum(r.paid.values())) for r in file.rows] == [
        ("ZZA", D(10), D("0.3")),
        ("ZZB", None, D("1.5")),
    ]


def test_a_price_file_that_cannot_be_read_says_why():
    def parse(text, **kw):
        return lambda: funds.parse_prices(text, **kw)

    _refused(parse(b""), "empty")
    _refused(parse(b"PK\x03\x04\x00\x00"), "save the sheet as CSV")
    _refused(parse(b"date,nav\n", fund="A"), "no rows")
    _refused(parse(b"date,nav\n2026-12-30,1\n"), "use --fund")
    _refused(parse(b"date,nav,symbol\n2026-12-30,1,A\n", fund="B"), "leave one out")
    _refused(parse(b"date,nav,close\n2026-12-30,1,1\n", fund="B"), "nav, close")
    _refused(parse(b"date,value\n2026-12-30,1\n", fund="B"), "no NAV column")
    _refused(parse(b"date,nav,NAV\n2026-12-30,1,1\n", fund="B"), "'nav' twice")
    # A distribution is never left out, or counted twice, without a word.
    _refused(parse(b"date,nav,Total Income\n2026-12-30,1,1\n", fund="B"), "is 'Total")
    _refused(
        parse(b"date,nav,distributions,income\n2026-12-30,1,1,1\n", fund="B"),
        "is 'distributions' the total of 'income'?",
    )
    # Every problem at once, each with its line.
    _refused(
        parse(
            b"date,nav,income\n30.12.2026,1,\n2026-12-30,x,\n2026-12-30,-1,\n"
            b"2026-12-30,,\n2026-12-30,1,-2\n",
            fund="B",
        ),
        "line 2: not a date",
        "line 3: not a number: 'x'",
        "line 4: a NAV of -1",
        "line 5: no NAV and no distribution",
        "line 6: a distribution of -2",
    )
    _refused(
        parse(b"date,nav\n" + b"x,1\n" * 30, fund="B"), "line 21", "... and 10 more"
    )


def test_a_split_file_states_its_unit_and_gets_fafnirs_labels():
    percent = funds.parse_mix(
        b"symbol,as of,dimension,label,percent\n"
        b"zza,2026-12-31,Sector,Information  Technology,35.1%\n"
        b"zza,2026-12-31,sectors,Health Care,20\n"
        b"zza,2026-12-31,sector,Widgets,1\n"
        b"zza,2026-12-31,Country,United Kingdom,10\n"
        b"zza,2026-12-31,country,JP,5\n"
        b"zza,2026-12-31,Asset Class,US Equity,(2.5)\n"
    )
    by = {m.dimension: m for m in percent.mixes}
    assert by["sector"].weights == {
        "Technology": ("Information Technology", D("0.351")),
        "Healthcare": ("Health Care", D("0.2")),
        "Widgets": ("Widgets", D("0.01")),
    }
    assert by["sector"].unknown == ["Widgets"]
    assert set(by["country"].weights) == {"GB", "JP"}
    assert by["asset_class"].weights["US Equity"][1] == D("-0.025")
    weight = funds.parse_mix(
        b"dimension,label,weight\nregion,Europe,0.35\n", fund="A", as_of=TODAY
    )
    assert weight.mixes[0].total == D("0.35")


def test_a_split_file_that_cannot_be_read_says_why():
    head = b"symbol,as_of,dimension,label,percent"
    for text, kw, said in (
        (b"dimension,label,value\nsector,Energy,1\n", {}, "'percent' (35 for 35%)"),
        (head + b",weight\nA,2026-12-31,sector,Energy,1,1\n", {}, "name one column"),
        (b"label,percent\nEnergy,1\n", {}, "no dimension column"),
        (b"dimension,label,percent\nsector,Energy,1\n", {}, "use --as-of"),
        (head + b"\nA,2026-12-31,sector,Energy,1\n", {"fund": "A"}, "--fund is given"),
        (head + b"\nA,2026-12-31,style,Growth,1\n", {}, "line 2: not a dimension"),
        (head + b"\nA,2026-12-31,sector,,1\n", {}, "no label"),
        (head + b"\nA,2026-12-31,sector,Energy,\n", {}, "not a number"),
        (
            head + b"\nA,2026-12-31,sector,Financials,1\n"
            b"A,2026-12-31,sector,Financial Services,1\n",
            {},
            "'Financials' is the same sector",
        ),
        (
            b"symbol,as_of,dimension,label,weight\nA,2026-12-31,sector,Energy,35%\n",
            {},
            "name it 'percent'",
        ),
        (
            b"symbol,as_of,dimension,label,weight\nA,2026-12-31,sector,Energy,35\n",
            {},
            "not a share",
        ),
    ):
        _refused(lambda: funds.parse_mix(text, **kw), said)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
@pytest.fixture()
def cal(db):
    """The funds' calendar around the days the tests use, Christmas closed."""
    clear = "DELETE FROM ref.trading_calendar WHERE trade_date >= '2026-01-01'"
    db.execute(clear)
    db.execute(
        "INSERT INTO ref.trading_calendar (exchange_code, trade_date, is_open) "
        "SELECT x, d, true FROM generate_series(date '2026-11-02', "
        "date '2027-01-29', '1 day') d, unnest(ARRAY['MUTF', 'NASDAQ']) x "
        "WHERE extract(isodow FROM d) < 6 "
        "AND d NOT IN ('2026-11-26', '2026-12-25', '2027-01-01')"
    )
    db.commit()
    yield db
    db.rollback()
    db.execute(clear)  # the db fixture keeps the calendar between tests
    db.commit()


def _add(db, symbol="ZZGRX", name="Example Growth Fund", **kw):
    added = funds.add_fund(db, symbol, name=name, added_by="test", **kw)
    db.commit()
    return added


def _load(db, text, fund="ZZGRX", **kw):
    kw.setdefault("today", TODAY)
    return funds.load_prices(db, funds.parse_prices(text.encode(), fund=fund), **kw)


WEEK = """date,nav,distribution
2026-12-21,20.00,
2026-12-22,20.20,
2026-12-23,18.18,2.02
2026-12-24,18.36,
"""


@pytest.mark.integration
def test_a_new_fund_is_a_security_like_any_other(cal):
    db = cal
    added = _add(db, " zzgrx ", cik="1234567", cusip="99999z 10 9")
    assert (added.symbol, added.status) == ("ZZGRX", "new")
    row = repo.fund_security(db, added.security_id)
    assert (row["asset_type"], row["is_fund"], row["exchange_code"]) == (
        "fund",
        True,
        "MUTF",
    )
    assert (row["cik"], row["cusip"], row["source"]) == (
        "0001234567",
        "99999Z109",
        "operator",
    )
    assert repo.resolve_security_id(db, "ZZGRX") == added.security_id
    # Again: the same fund, its name changed.
    again = _add(db, name="Example Growth Fund II")
    assert (again.security_id, again.status) == (added.security_id, "listed")
    assert again.name == "Example Growth Fund II"
    # The CIK is what the N-PORT load finds a fund by (ADR 0045).
    repo.set_holdings_fund(
        db,
        added.security_id,
        purpose="other",
        files_nport=True,
        note=None,
        added_by="t",
    )
    assert repo.holdings_funds(db)[0]["cik"].lstrip("0") == "1234567"


@pytest.mark.integration
def test_a_fund_no_vendor_feeds_any_more_is_taken_over(cal):
    db = cal
    repo.ensure_exchange(db, "NASDAQ", "NASDAQ", "US")

    def security(symbol, **kw):
        return repo.upsert_security(
            db, primary_symbol=symbol, company_name=f"{symbol} Name", **kw
        )

    sid = security("ZZOLD", exchange_code="NASDAQ", is_fund=True, cusip="99999Z109")
    db.execute(
        "INSERT INTO core.daily_price (security_id, trade_date, open, high, low, close, "
        "volume, source) VALUES (%s, '2026-11-06', 10, 10, 10, 10, 0, 'fmp')",
        (sid,),
    )
    with pytest.raises(ValueError, match="a vendor feeds its prices already"):
        _add(db, "ZZOLD")
    repo.freeze_feed(db, [sid], note=repo.UNFED_FREEZE_NOTE)
    with pytest.raises(ValueError, match="CUSIP 99999Z109, not 88888Z109"):
        _add(db, "ZZOLD", cusip="88888Z109")
    added = _add(db, "ZZOLD", name=None, isin="US99999Z1099")
    assert (added.security_id, added.status, added.name) == (
        sid,
        "adopted",
        "ZZOLD Name",
    )
    # Its history carries on. A vendor's bar is never changed, not even with revise.
    text = "date,nav\n2026-11-06,10.00\n2026-11-09,10.10\n"
    out = _load(db, text, fund="ZZOLD").funds[0]
    assert (out.new, out.unchanged) == (1, 1)
    text = "date,nav\n2026-11-06,10.50\n2026-11-09,10.10\n"
    _refused(
        lambda: _load(db, text, fund="ZZOLD"),
        "2026-11-06: the file says 10.5",
        "holds 10 from fmp",
    )
    out = _load(db, text, fund="ZZOLD", revise=True).funds[0]
    assert (out.vendor_kept, out.new, out.revised) == ([date(2026, 11, 6)], 0, 0)
    held = repo.stored_bars_on(db, sid, [date(2026, 11, 6)])[date(2026, 11, 6)]
    assert (held["close"], held["source"]) == (10, "fmp")
    # The note still says why the vendor's feed ended; the date moved on.
    row = repo.frozen_securities(db, security_ids=[sid])[0]
    assert row["feed_frozen_note"] == repo.UNFED_FREEZE_NOTE
    assert row["feed_frozen_on"] == date(2026, 11, 9)

    security("ZZSTK", exchange_code="NASDAQ")
    security("ZZETF", exchange_code="NASDAQ", is_etf=True, is_fund=True)
    for symbol in ("ZZSTK", "ZZETF"):
        with pytest.raises(ValueError, match="not a mutual fund"):
            _add(db, symbol)
    with pytest.raises(ValueError, match="give its --name"):
        _add(db, "ZZNEW", name=None)
    with pytest.raises(ValueError, match="not a ticker"):
        _add(db, "ZZ NEW")
    with pytest.raises(ValueError, match="not a CUSIP"):
        _add(db, "ZZNEW", cusip="123")


@pytest.mark.integration
def test_prices_and_distributions_serve_like_any_securitys(cal, migrated_dsn):
    db = cal
    sid = _add(db).security_id
    dry = _load(db, WEEK, dry_run=True)
    assert dry.funds[0].new == 4 and dry.funds[0].last_nav == D("18.36")
    assert repo.max_price_date(db, sid) is None
    out = _load(db, WEEK, filename="zz.csv").funds[0]
    assert (out.new, out.new_distributions, out.large_moves) == (4, 1, [])
    assert out.last_distribution == date(2026, 12, 23)

    bars = db.fetchall(
        "SELECT open, high, low, close, volume, source FROM core.daily_price "
        "WHERE security_id = %s ORDER BY trade_date",
        (sid,),
    )
    assert [b["close"] for b in bars] == [20, D("20.2"), D("18.18"), D("18.36")]
    assert all(b["open"] == b["high"] == b["low"] == b["close"] for b in bars)
    assert {(b["volume"], b["source"]) for b in bars} == {(0, "operator")}
    # 2.02 on a prior 20.20 is a factor of 0.9: the ex-date's fall is not a loss.
    done = CliRunner().invoke(
        duk,
        ["ph", "ZZGRX", "-s", "2026-12-21", "-e", "2026-12-24", "--csv", "--adj"],
        env={"FAFNIR_DSN": migrated_dsn},
    )
    assert done.exit_code == 0, done.output
    closes = [round(float(c), 4) for c in _column(done.stdout, "close")]
    assert closes == [18.0, 18.18, 18.18, 18.36]

    run = db.fetchone(
        "SELECT source, endpoint, status, rows_inserted, params "
        "FROM ops.ingestion_run ORDER BY ingestion_run_id DESC LIMIT 1"
    )
    assert (run["source"], run["endpoint"]) == ("operator", "fund-prices")
    assert (run["status"], run["rows_inserted"]) == ("success", 5)
    assert run["params"]["file"] == "zz.csv"


def _column(text, name):
    lines = [x.split(",") for x in text.strip().splitlines() if "," in x]
    i = [h.strip().lower() for h in lines[0]].index(name)
    return [r[i] for r in lines[1:]]


@pytest.mark.integration
def test_the_next_file_may_overlap_and_a_difference_stops_it(cal):
    db = cal
    sid = _add(db).security_id
    _load(db, WEEK)
    more = WEEK + "2026-12-28,18.50,\n"
    out = _load(db, more).funds[0]
    assert (out.new, out.unchanged, out.new_distributions) == (1, 4, 0)

    changed = more.replace("20.20", "20.40").replace("2.02", "2.00")
    changed += "2026-12-29,18.60,\n"
    _refused(
        lambda: _load(db, changed),
        "2026-12-22: the file says 20.40",
        "20.2 from an earlier file",
        "a distribution of 2.00, fafnir holds 2.02",
    )
    assert repo.max_price_date(db, sid) == date(2026, 12, 28)  # nothing was loaded
    out = _load(db, changed, revise=True).funds[0]
    assert (out.new, out.revised, out.revised_distributions) == (1, 1, 1)
    factor = db.fetchval(
        "SELECT cumulative_price_factor FROM core.adjustment_factor "
        "WHERE security_id = %s",
        (sid,),
    )
    assert round(factor, 6) == round((D("20.40") - 2) / D("20.40"), 6)


@pytest.mark.integration
def test_what_a_price_file_may_not_say(cal):
    db = cal
    _add(db)
    head = "date,nav,distribution\n"
    for text, said in (
        ("2027-01-04,20,\n", "2027-01-04: has not happened yet"),
        ("2026-12-25,20,\n", "2026-12-25: a Friday the market was closed"),
        ("2026-12-26,,1\n", "a Saturday the market was closed"),
        ("2026-12-21,20,\n2026-12-21,20,\n", "line 3: ZZGRX has two NAVs"),
        ("2026-12-21,,1\n2026-12-21,,1\n", "same distribution twice on 2026-12-21"),
        ("2026-12-21,19.8712,\n2026-12-22,20.01,\n", "look adjusted for distributions"),
        ("2026-12-21,0.0000001,\n", "is not a NAV"),
    ):
        _refused(lambda: _load(db, head + text), said)
    _refused(lambda: _load(db, head + "2026-12-21,20,\n", fund="ZZNONE"), "fund add")
    # Several rows for a day are one distribution.
    paid = "date,income,capital gains\n2026-12-21,0.10,\n2026-12-21,,0.40\n"
    out = _load(db, paid).funds[0]
    assert (out.navs, out.new_distributions, out.last_nav) == (0, 1, None)
    # A NAV in fractions of a cent, where that is how it is published.
    exact = head + "2026-12-21,19.8712,\n2026-12-22,30.0012,\n"
    out = _load(db, exact, any_precision=True).funds[0]
    assert out.new == 2 and out.large_moves[0]["date"] == date(2026, 12, 22)


@pytest.mark.integration
def test_a_date_an_operator_deleted_stays_deleted(cal):
    db = cal
    sid = _add(db).security_id
    _load(db, WEEK)
    db.execute(
        "INSERT INTO ops.operator_override (security_id, target, operation, key_date, "
        "note, created_by) VALUES (%s, 'daily_price', 'delete', '2026-12-22', 'x', 'x')",
        (sid,),
    )
    db.execute(
        "DELETE FROM core.daily_price WHERE security_id = %s "
        "AND trade_date = '2026-12-22'",
        (sid,),
    )
    db.commit()
    out = _load(db, WEEK).funds[0]
    assert (out.set_aside, out.new, out.unchanged) == ([date(2026, 12, 22)], 0, 3)


@pytest.mark.integration
def test_a_fund_loaded_monthly_raises_no_flag(cal):
    db = cal
    sid = _add(db).security_id
    _load(db, "date,nav\n2026-11-02,20\n")
    checks.check_freshness(db)
    checks.check_missing_classification(db)
    flags = db.fetchall(
        "SELECT check_name FROM ops.data_quality_flag WHERE security_id = %s", (sid,)
    )
    assert flags == []
    row = repo.frozen_securities(db, security_ids=[sid])[0]
    assert row["feed_frozen_note"] == repo.MANUAL_FUND_FREEZE_NOTE


MIX = """symbol,as_of,published,dimension,label,percent,source
ZZGRX,2026-09-30,2026-10-20,sector,Financials,60,fact sheet
ZZGRX,2026-09-30,2026-10-20,sector,Energy,30.5,fact sheet
ZZGRX,2026-11-30,2026-12-15,sector,Financials,55,fact sheet
ZZGRX,2026-11-30,2026-12-15,sector,Energy,45,fact sheet
ZZGRX,2026-11-30,,region,Europe,100,fact sheet
"""


def _mix(db, text, **kw):
    kw.setdefault("today", TODAY)
    return funds.load_mix(db, funds.parse_mix(text.encode()), loaded_by="test", **kw)


def _shares(answer, dimension="sector"):
    return {
        r["label"]: r["weight"] for r in answer["rows"] if r["dimension"] == dimension
    }


@pytest.mark.integration
def test_the_newest_published_split_is_read_and_a_correction_wins(cal, migrated_dsn):
    db = cal
    _add(db)
    assert [m.status for m in _mix(db, MIX, dry_run=True).mixes] == ["new"] * 3
    assert db.fetchval("SELECT count(*) FROM core.fund_mix") == 0
    loaded = _mix(db, MIX).mixes
    assert [m.total for m in loaded] == [D("0.905"), D(1), D(1)]

    def read(**kw):
        return ds_db.fund_mix(dsn=migrated_dsn, symbols=["zzgrx"], **kw)

    now = read()
    assert _shares(now) == {"Financial Services": D("0.55"), "Energy": D("0.45")}
    assert _shares(now, "region") == {"Europe": D(1)}
    assert now["lineage"]["without_mix"] == []
    assert now["rows"][-1]["label_given"] in ("Financials", "Energy")
    # Before the November split came out, September's; before that, nothing.
    then = read(as_of="2026-12-14", dimensions=["sector"])
    assert _shares(then) == {"Financial Services": D("0.6"), "Energy": D("0.305")}
    before = read(as_of="2026-10-19")
    assert before["rows"] == [] and before["lineage"]["without_mix"] == ["zzgrx"]

    assert [m.status for m in _mix(db, MIX).mixes] == ["unchanged"] * 3
    again = _mix(db, MIX.replace(",55,", ",54,"))
    assert [m.status for m in again.mixes] == ["unchanged", "corrected", "unchanged"]
    assert _shares(read())["Financial Services"] == D("0.54")
    assert db.fetchval("SELECT count(*) FROM core.fund_mix") == 4  # the old one stays

    sid = repo.resolve_security_id(db, "ZZGRX")
    assert _shares(ds_db.fund_mix(dsn=migrated_dsn, symbols=[f"sid:{sid}"]))
    with pytest.raises(DataSourceError, match="no security found for ZZNONE"):
        ds_db.fund_mix(dsn=migrated_dsn, symbols=["ZZGRX", "ZZNONE"])
    with pytest.raises(DataSourceError, match="not a dimension: style"):
        read(dimensions=["style"])


@pytest.mark.integration
def test_what_a_split_file_may_not_say(cal):
    db = cal
    _add(db)
    repo.upsert_security(db, primary_symbol="ZZSTK", company_name="Stock Corp")
    head = "symbol,as_of,dimension,label,percent\n"
    row = "ZZGRX,2026-11-30,sector,"
    _refused(
        lambda: _mix(db, head + row + "Energy,60\n" + row + "Utilities,42\n"),
        "adds up to 102.00%",
        "no source",
    )
    for text, said in (
        ("ZZNONE,2026-11-30,sector,Energy,1\n", "fafnir has no ZZNONE"),
        ("ZZSTK,2026-11-30,sector,Energy,1\n", "not a fund"),
        ("ZZGRX,2027-11-30,sector,Energy,1\n", "has not happened yet"),
    ):
        _refused(lambda: _mix(db, head + text, source="s"), said)
    _refused(
        lambda: _mix(
            db, head + row + "Energy,1\n", source="s", published=date(2026, 11, 1)
        ),
        "published 2026-11-01",
    )
    # Borrowing: the shares net to 100%.
    ok = head + row + "Energy,130\n" + row + "Cash,-30\n"
    assert _mix(db, ok, source="s").mixes[0].total == 1


@pytest.mark.integration
def test_a_merge_takes_the_splits_and_the_listing_along(cal):
    db = cal
    old = _add(db).security_id
    new = _add(db, "ZZNEW").security_id
    _mix(db, MIX)
    repo._fold_security_descriptions(db, from_id=old, to_id=new)
    assert [r["security_id"] for r in repo.manual_funds(db)] == [new]
    assert set(repo.manual_funds(db)[0]["mix"]) == {"sector", "region"}


@pytest.mark.integration
def test_the_commands(cal, migrated_dsn, tmp_path, monkeypatch):
    monkeypatch.setenv("FAFNIR_DSN", migrated_dsn)
    monkeypatch.setattr(funds, "eastern_today", lambda: TODAY)

    def run(*args, app=main, ok=True, **kw):
        done = CliRunner().invoke(app, list(args), **kw)
        assert (done.exit_code == 0) is ok, done.output
        return done.stdout if ok else done.output

    assert "no fund is loaded by hand" in run("fund", "list")
    out = run("fund", "add", "ZZGRX", "--name", "Example Growth Fund", "--by", "me")
    assert "added to the security master" in out
    assert "not a CIK" in run("fund", "add", "ZZG2", "--cik", "x", ok=False).replace(
        "Not", "not"
    )

    prices = tmp_path / "prices.csv"
    prices.write_text("date,nav,adj close\n2026-12-21,20,19\n2026-12-22,26,25\n")
    dry = run("fund", "prices", str(prices), "--fund", "ZZGRX", "--dry-run")
    assert "Dry run: nothing written" in dry
    out = run("fund", "prices", str(prices), "--fund", "ZZGRX")
    assert "2 new NAVs" in out and "check 2026-12-22: 20.00 to 26.00" in out
    assert "no distributions are on file" in out
    assert "Columns not read: adj close" in out
    out = run("fund", "prices", "-", "--fund", "ZZGRX", input=WEEK, ok=False)
    assert "nothing was loaded" in out
    out = run("fund", "prices", "-", "--fund", "ZZGRX", "--revise", input=WEEK)
    assert "2 new NAVs, 1 unchanged, 1 revised; 1 new distribution." in out
    told = json.loads(
        run("fund", "prices", "-", "--fund", "ZZGRX", "--json", input=WEEK)
    )
    assert told["funds"][0]["unchanged"] == 4

    out = run("fund", "mix", "-", input=MIX)
    assert "9.50% of the fund is not in the file" in out
    listed = run("fund", "list", env={"COLUMNS": "300"})
    assert "18.36" in listed and "2026-11-30" in listed
    row = json.loads(run("fund", "list", "--json"))[0]
    assert row["mix"] == {"region": "2026-11-30", "sector": "2026-11-30"}

    shown = run("fund", "mix", "ZZGRX", "--table", app=duk)
    assert "Financial Services" in shown and "55.00" in shown
    rows = json.loads(run("fund", "mix", "ZZGRX", "--json", app=duk))["rows"]
    assert D(rows[0]["weight"]) == 1 and isinstance(rows[0]["weight"], str)

    args = ("fund", "delete-mix", "ZZGRX", "--as-of", "2026-11-30")
    assert "region, sector" in run(*args)
    assert "no such splits" in run(*args, ok=False)
    assert "removed" in run("fund", "remove", "ZZGRX")
    assert "not a fund loaded by hand" in run(
        "fund", "prices", str(prices), "--fund", "ZZGRX", ok=False
    )
