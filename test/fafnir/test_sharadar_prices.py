"""
`fafnir ingest sharadar-prices` (plan SA-0601, #75; the integration tests need
FAFNIR_TEST_DSN).

Sharadar's bars, raw recovered: the whole history of a security it minted, and,
fill-only, the dates a linked FMP security lacks. Every key, ticker and price is
synthetic (ADR 0012 §8).
"""

from __future__ import annotations

import hashlib
from collections import Counter
from datetime import date
from decimal import Decimal

import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.db import repository as repo
from fafnir.ingest import daily_price as dp
from fafnir.ingest import sharadar_map
from fafnir.ingest import sharadar_prices as sp

D = Decimal
Y = date
integration = pytest.mark.integration

PRICES = "ticker,date,open,high,low,close,volume,closeadj,closeunadj,lastupdated\n"
ACTIONS = "date,action,ticker,name,value,contraticker,contraname\n"


# ---------------------------------------------------------------------------
# Pure
# ---------------------------------------------------------------------------


def test_ratio_agrees_within_the_two_closes_rounding():
    assert sp.ratio_agrees(D("50.000"), D("100.000"), D("2"))
    # A 3-dp close of a low-priced bar: 0.333 x 3 = 0.999, inside the rounding.
    assert sp.ratio_agrees(D("0.333"), D("0.999"), D("3"))
    assert not sp.ratio_agrees(D("50.000"), D("150.000"), D("2"))


def test_recovered_bar_uses_actions_where_it_agrees():
    splits = [(Y(2005, 6, 1), D("2"))]
    row = {
        "ticker": "ZZ",
        "date": Y(2005, 3, 1),
        "open": D("49"),
        "high": D("51"),
        "low": D("48"),
        "close": D("50"),
        "volume": D("200"),
        "closeunadj": D("100"),
    }
    bar, agrees = sp.recovered_bar(row, splits)
    assert agrees is True
    assert (bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"]) == (
        D("98.000000"),
        D("102.000000"),
        D("96.000000"),
        D("100.000000"),
        100,
    )
    # ACTIONS says 2, the vendor's own ratio 3: the ratio wins, and it is reported.
    bar, agrees = sp.recovered_bar(dict(row, closeunadj=D("150")), splits)
    assert agrees is False and bar["open"] == D("147.000000")
    # No close to recover from.
    bar, agrees = sp.recovered_bar(dict(row, close=None), splits)
    assert (bar["close"], agrees) == (None, None)


# PFFBQ's shape (1998, a 2.1 split product): 20 7/8 adjusted is 9.940, and 9.940 x
# 2.1 is 20.874, a tenth of a cent under the exact close of 20.875.
PFFBQ = {
    "ticker": "ZZP",
    "date": Y(1998, 3, 2),
    "open": D("9.900"),
    "high": D("9.940"),
    "low": D("9.900"),
    "close": D("9.940"),
    "volume": D("100"),
    "closeunadj": D("20.875"),
}
SPLIT_2_1 = [(Y(2001, 6, 1), D("2.1"))]


def test_a_high_rounded_below_the_close_is_set_to_it():
    counts = Counter()
    bar, agrees = sp.recovered_bar(PFFBQ, SPLIT_2_1, counts)
    assert agrees is True
    assert (bar["high"], bar["close"], bar["low"]) == (
        D("20.875"),
        D("20.875000"),
        D("20.790000"),
    )
    assert counts["rounding_clamped"] == 1
    # Without the clamp the validator refused it: a bar the vendor had right.
    raw = sharadar_map.recover_raw(PFFBQ, factor=D("2.1"))
    assert dp._validate_bar(dict(raw, date="1998-03-02"))[1] == "cross_field_violation"
    assert dp._validate_bar(bar)[1] is None


def test_a_low_rounded_above_the_close_is_set_to_it():
    row = dict(PFFBQ, high=D("10.000"), low=D("9.940"), closeunadj=D("20.873"))
    bar, agrees = sp.recovered_bar(row, SPLIT_2_1)
    assert agrees is True and bar["low"] == bar["close"] == D("20.873000")


def test_a_violation_beyond_the_rounding_is_left_for_the_validator():
    # The vendor's own high is 4 cents under its close: not the recovery's doing.
    counts = Counter()
    bar, _ = sp.recovered_bar(dict(PFFBQ, high=D("9.920")), SPLIT_2_1, counts)
    assert bar["high"] == D("20.832000") and counts["rounding_clamped"] == 0
    assert dp._validate_bar(bar)[1] == "cross_field_violation"


def test_the_vendors_ratio_scales_the_close_and_high_alike():
    # No split in ACTIONS: the ratio is used, and a high at the close stays there.
    counts = Counter()
    bar, agrees = sp.recovered_bar(PFFBQ, [], counts)
    assert agrees is False and bar["high"] == bar["close"]
    assert counts["rounding_clamped"] == 0


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _file(db, tmp_path, table, body):
    data = body.encode()
    sha = hashlib.sha256(data).hexdigest()
    (tmp_path / f"{sha}.csv").write_bytes(data)
    repo.record_sharadar_file(
        db,
        vendor_table=table,
        kind="full",
        filters={},
        path=f"{sha}.csv",
        member=None,
        sha256=sha,
        nbytes=len(data),
        rows=body.count("\n") - 1,
        columns=None,
        ingestion_run_id=None,
    )


def _bar(ticker, day, close, unadj, *, low=None):
    lo = low if low is not None else close
    return f"{ticker},{day},{close},{close},{lo},{close},100,{close},{unadj},{day}\n"


def _vendor(db, key, ticker):
    db.execute(
        "INSERT INTO core.vendor_security (vendor, vendor_table, vendor_key, ticker) "
        "VALUES ('sharadar', 'stocks', %s, %s)",
        (key, ticker),
    )


def _security(db, symbol, *, source):
    repo.ensure_exchange(db, "NYSE", "NYSE", "US")
    return repo.upsert_security(
        db,
        primary_symbol=symbol,
        company_name=f"{symbol} Co",
        exchange_code="NYSE",
        is_actively_trading=source == "fmp",
        delisted_date=None if source == "fmp" else Y(2006, 1, 3),
        source=source,
    )


def _link(db, sid, key, valid_from, *, feed):
    repo.insert_vendor_link(
        db,
        security_id=sid,
        vendor="sharadar",
        vendor_key=key,
        valid_from=valid_from,
        match_method="minted" if feed else "manual",
        confidence=None,
        evidence={},
        created_by="tester",
        is_feed=feed,
    )


def _bars(db, sid):
    return {
        r["trade_date"]: r
        for r in db.fetchall(
            "SELECT * FROM core.daily_price WHERE security_id = %s", (sid,)
        )
    }


def _flags(db, check):
    return db.fetchall(
        "SELECT security_id, record_key, detail FROM ops.data_quality_flag "
        "WHERE check_name = %s AND resolved_at IS NULL",
        (check,),
    )


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


@integration
def test_backfill_loads_a_dead_issuers_raw_history(db, tmp_path):
    dead = _security(db, "ZZD1", source="sharadar")
    _vendor(db, "900001", "ZZD1")
    _link(db, dead, "900001", Y(2005, 1, 3), feed=True)
    _file(
        db,
        tmp_path,
        "stocks",
        PRICES
        + _bar("ZZOTHER", "2005-03-01", "10", "10")  # not in scope
        + _bar("ZZD1", "2005-03-01", "50", "100")  # before the 2:1
        + _bar("ZZD1", "2005-03-02", "50", "100", low="60")  # low above close
        + _bar("ZZD1", "2005-07-01", "55", "55")  # after it
        + _bar("ZZD1", "2030-01-02", "55", "55"),  # not yet
    )
    _file(db, tmp_path, "actions", ACTIONS + "2005-06-01,split,ZZD1,ZZD1 Co,2,,\n")
    result = sp.load(db, tmp_path, backfill=True, gap_fill=False, as_of=Y(2026, 1, 2))
    assert (result.securities, result.written, result.mismatched_securities) == (
        1,
        2,
        0,
    )
    assert result.counts["quarantined:cross_field_violation"] == 1
    bars = _bars(db, dead)
    assert set(bars) == {Y(2005, 3, 1), Y(2005, 7, 1)}
    assert (bars[Y(2005, 3, 1)]["close"], bars[Y(2005, 3, 1)]["volume"]) == (
        D("100"),
        50,
    )
    assert {b["source"] for b in bars.values()} == {"sharadar"}
    assert repo.get_watermark(db, "sharadar", "SEP", dead) == Y(2005, 7, 1)
    (flag,) = _flags(db, "price_cross_field_violation")
    assert flag["record_key"] == {"symbol": "ZZD1", "date": "2005-03-02"}
    again = sp.load(db, tmp_path, backfill=True, gap_fill=False, as_of=Y(2026, 1, 2))
    assert again.written == 0


@integration
def test_a_split_missing_from_actions_is_flagged_and_the_ratio_used(db, tmp_path):
    dead = _security(db, "ZZR1", source="sharadar")
    _vendor(db, "900002", "ZZR1")
    _link(db, dead, "900002", Y(2005, 1, 3), feed=True)
    _file(
        db,
        tmp_path,
        "stocks",
        PRICES
        + _bar("ZZR1", "2005-03-01", "50", "100")
        + _bar("ZZR1", "2005-03-02", "50", "100")
        + _bar("ZZR1", "2005-07-01", "55", "55"),
    )
    _file(db, tmp_path, "actions", ACTIONS)  # no split recorded
    result = sp.load(db, tmp_path, backfill=True, gap_fill=False, as_of=Y(2026, 1, 2))
    assert result.mismatched_securities == 1
    assert _bars(db, dead)[Y(2005, 3, 1)]["close"] == D("100")
    (flag,) = _flags(db, "sharadar_split_ratio_mismatch")
    assert flag["security_id"] == dead
    assert flag["detail"] == {"bars": 2, "first": "2005-03-01", "last": "2005-03-02"}


@integration
def test_gap_fill_adds_only_the_dates_fmp_lacks_from_the_link(db, tmp_path):
    fmp = _security(db, "ZZL", source="fmp")
    _vendor(db, "900003", "ZZL")
    _link(db, fmp, "900003", Y(2010, 1, 4), feed=False)
    repo.upsert_daily_prices(
        db,
        [
            {
                "security_id": fmp,
                "trade_date": Y(2010, 1, 5),
                "open": D("20"),
                "high": D("20"),
                "low": D("20"),
                "close": D("20"),
                "volume": 7,
            }
        ],
    )
    repo.upsert_corporate_action(
        db,
        security_id=fmp,
        action_type="dividend",
        ex_date=Y(2010, 1, 7),
        dividend_amount=D("0.2"),
    )
    # An operator deleted this bar: the vendor's copy is set aside.
    db.execute(
        "INSERT INTO ops.operator_override (security_id, target, key_date, "
        "operation, note, created_by) VALUES (%s, 'daily_price', '2010-01-08', "
        "'delete', 'bad', 't')",
        (fmp,),
    )
    _file(
        db,
        tmp_path,
        "stocks",
        PRICES
        + _bar("ZZL", "2009-12-31", "10", "10")  # before the link
        + _bar("ZZL", "2010-01-05", "21", "21")  # FMP holds it
        + _bar("ZZL", "2010-01-06", "21", "21")  # missing: filled
        + _bar("ZZL", "2010-01-08", "21", "21"),  # suppressed
    )
    _file(db, tmp_path, "actions", ACTIONS)
    plan = sp.load(
        db, tmp_path, backfill=False, gap_fill=True, dry_run=True, as_of=Y(2026, 1, 2)
    )
    assert (plan.counts["to_write"], plan.counts["held_or_outside"]) == (1, 2)
    assert plan.counts["suppressed"] == 1 and plan.run_id is None
    assert set(_bars(db, fmp)) == {Y(2010, 1, 5)}  # the dry run wrote nothing
    result = sp.load(db, tmp_path, backfill=False, gap_fill=True, as_of=Y(2026, 1, 2))
    bars = _bars(db, fmp)
    assert {d: b["source"] for d, b in bars.items()} == {
        Y(2010, 1, 5): "fmp",
        Y(2010, 1, 6): "sharadar",
    }
    assert bars[Y(2010, 1, 5)]["close"] == D("20")  # FMP's, untouched
    assert result.adjusted == 1  # it holds a dividend: factors recomputed
    assert repo.get_watermark(db, "sharadar", "SEP", fmp) is None  # FMP feeds it


@integration
def test_backfill_bounds_a_fed_row_another_vendor_minted_by_the_link(db, tmp_path):
    # Since the cutover (#125) `vendor feed` feeds every linked FMP-minted security,
    # so `--backfill` reads them. Before the link the FMP row may hold another
    # issuer's era (#68): only a security Sharadar minted is read before its link.
    fmp = _security(db, "ZZF", source="fmp")
    _vendor(db, "900006", "ZZF")
    _link(db, fmp, "900006", Y(2010, 1, 4), feed=True)
    repo.upsert_daily_prices(
        db,
        [
            {
                "security_id": fmp,
                "trade_date": Y(2010, 1, 5),
                "open": D("20"),
                "high": D("20"),
                "low": D("20"),
                "close": D("20"),
                "volume": 7,
            }
        ],
    )
    dead = _security(db, "ZZS1", source="sharadar")
    _vendor(db, "900007", "ZZS1")
    _link(db, dead, "900007", Y(2010, 1, 4), feed=True)
    _file(
        db,
        tmp_path,
        "stocks",
        PRICES
        + _bar("ZZF", "2009-12-31", "10", "10")  # before the link: not read
        + _bar("ZZF", "2010-01-05", "21", "21")  # FMP holds it
        + _bar("ZZF", "2010-01-06", "21", "21")  # missing: filled
        + _bar("ZZS1", "2009-12-31", "30", "30")  # its own: read all the same
        + _bar("ZZS1", "2010-01-05", "31", "31"),
    )
    _file(db, tmp_path, "actions", ACTIONS)
    plan = sp.load(
        db, tmp_path, backfill=True, gap_fill=False, dry_run=True, as_of=Y(2026, 1, 2)
    )
    assert (plan.securities, plan.counts["to_write"]) == (2, 3)
    assert plan.counts["held_or_outside"] == 2
    result = sp.load(db, tmp_path, backfill=True, gap_fill=False, as_of=Y(2026, 1, 2))
    assert result.written == 3
    bars = _bars(db, fmp)
    assert {d: b["source"] for d, b in bars.items()} == {
        Y(2010, 1, 5): "fmp",
        Y(2010, 1, 6): "sharadar",
    }
    assert bars[Y(2010, 1, 5)]["close"] == D("20")  # FMP's, untouched
    assert repo.get_watermark(db, "sharadar", "SEP", fmp) == Y(2010, 1, 6)
    assert set(_bars(db, dead)) == {Y(2009, 12, 31), Y(2010, 1, 5)}
    # `--gap-fill` reads only the linked FMP securities Sharadar does not feed.
    assert sp.load(db, tmp_path, backfill=False, gap_fill=True).securities == 0


@integration
def test_backfill_takes_its_own_bar_on_a_date_a_history_split_moved(db, tmp_path):
    # GPUS, 2026-11-06: a split moved another issuer's FMP bars off the row
    # Sharadar feeds (Blue Nile off NILE). Sharadar's bar for such a date is the
    # source issuer's own and is loaded; a date an operator deleted is still not.
    fed = _security(db, "ZZG", source="fmp")
    _vendor(db, "900004", "ZZG")
    _link(db, fed, "900004", Y(2010, 1, 4), feed=True)
    db.execute(
        "INSERT INTO ops.operator_override (security_id, target, key_date, "
        "operation, note, created_by, detail) VALUES (%s, 'daily_price', "
        "'2010-01-06', 'delete', 'another issuer', 't', %s::jsonb)",
        (
            fed,
            '{"row": {"close": "3", "source": "fmp"}, '
            '"split": {"kind": "moved", "source_security_id": 1, '
            '"destination_security_id": 2}}',
        ),
    )
    db.execute(
        "INSERT INTO ops.operator_override (security_id, target, key_date, "
        "operation, note, created_by) VALUES (%s, 'daily_price', '2010-01-07', "
        "'delete', 'bad print', 't')",
        (fed,),
    )
    _file(
        db,
        tmp_path,
        "stocks",
        PRICES
        + _bar("ZZG", "2010-01-05", "21", "21")
        + _bar("ZZG", "2010-01-06", "22", "22")  # the split moved FMP's: loaded
        + _bar("ZZG", "2010-01-07", "23", "23"),  # the operator deleted: not
    )
    _file(db, tmp_path, "actions", ACTIONS)
    result = sp.load(db, tmp_path, backfill=True, gap_fill=False, as_of=Y(2026, 1, 2))
    assert result.counts["suppressed"] == 1
    bars = _bars(db, fed)
    assert set(bars) == {Y(2010, 1, 5), Y(2010, 1, 6)}
    assert bars[Y(2010, 1, 6)]["source"] == "sharadar"
    assert bars[Y(2010, 1, 6)]["close"] == D("22")


def _date_major(db, tmp_path):
    """Two dead issuers whose rows the file interleaves by date, as SEP does."""
    sids = []
    for symbol, key in (("ZZDA", "900011"), ("ZZDB", "900012")):
        sid = _security(db, symbol, source="sharadar")
        _vendor(db, key, symbol)
        _link(db, sid, key, Y(2005, 1, 3), feed=True)
        sids.append(sid)
    body = "".join(
        _bar(symbol, day, close, close)
        for day in ("2005-03-01", "2005-03-02", "2005-03-03")
        for symbol, close in (("ZZDA", "10"), ("ZZDB", "20"))
    )
    _file(db, tmp_path, "stocks", PRICES + body)
    _file(db, tmp_path, "actions", ACTIONS)
    return sids


def _spy_batches(monkeypatch, on_call=None):
    calls = []
    real = sp._load_run

    def spy(db, t, table, rows, **kw):
        if on_call is not None:
            on_call(db, kw["run"])
        calls.append((t.symbol, len(rows)))
        return real(db, t, table, rows, **kw)

    monkeypatch.setattr(sp, "_load_run", spy)
    return calls


@integration
def test_a_date_major_file_is_one_batch_per_security(db, tmp_path, monkeypatch):
    a, b = _date_major(db, tmp_path)
    batches = _spy_batches(monkeypatch)
    result = sp.load(db, tmp_path, backfill=True, gap_fill=False, as_of=Y(2026, 1, 2))
    # In file order this was six batches of one row each.
    assert batches == [("ZZDA", 3), ("ZZDB", 3)]
    assert result.written == 6
    assert len(_bars(db, a)) == len(_bars(db, b)) == 3
    assert repo.get_watermark(db, "sharadar", "SEP", b) == Y(2005, 3, 3)
    assert not list(tmp_path.glob(".sharadar-sort-*"))  # the buckets are gone


@integration
def test_progress_is_written_to_the_open_run(db, tmp_path, monkeypatch):
    _date_major(db, tmp_path)
    monkeypatch.setattr(sp, "PROGRESS_SECONDS", 0)
    seen = []

    def look(db, run):
        seen.append(
            db.fetchone(
                "SELECT status, rows_inserted, params FROM ops.ingestion_run "
                "WHERE ingestion_run_id = %s",
                (run.run_id,),
            )
        )

    _spy_batches(monkeypatch, look)
    result = sp.load(db, tmp_path, backfill=True, gap_fill=False, as_of=Y(2026, 1, 2))
    # Before the second security, the first one's work is on the open run.
    assert "progress" not in seen[0]["params"]
    assert (seen[1]["status"], seen[1]["rows_inserted"]) == ("started", 3)
    assert seen[1]["params"]["progress"] == {
        "table": "stocks",
        "ticker": "ZZDA",
        "tickers_done": 1,
        "tickers": 2,
        "read": 3,
        "written": 3,
    }
    final = db.fetchone(
        "SELECT status, rows_inserted, params FROM ops.ingestion_run "
        "WHERE ingestion_run_id = %s",
        (result.run_id,),
    )
    assert (final["status"], final["rows_inserted"]) == ("success", 6)
    assert "progress" not in final["params"]  # the final counts replace it


@integration
def test_a_missing_price_file_is_an_error(db, tmp_path):
    dead = _security(db, "ZZM1", source="sharadar")
    _vendor(db, "900004", "ZZM1")
    _link(db, dead, "900004", Y(2005, 1, 3), feed=True)
    with pytest.raises(sp.PricesError, match="no current stocks file"):
        sp.load(db, tmp_path, backfill=True, gap_fill=False)


@integration
def test_the_command(db, tmp_path, monkeypatch):
    dead = _security(db, "ZZC1", source="sharadar")
    _vendor(db, "900005", "ZZC1")
    _link(db, dead, "900005", Y(2005, 1, 3), feed=True)
    _file(db, tmp_path, "stocks", PRICES + _bar("ZZC1", "2005-03-01", "10", "10"))
    monkeypatch.setenv("FAFNIR_DSN", db.dsn)
    rc = tmp_path / "fafnirrc"
    rc.write_text(f'[sharadar]\nbulk_dir = "{tmp_path}"\n')

    def run(*args):
        return CliRunner().invoke(
            cli.main, ["--config", str(rc), "ingest", "sharadar-prices", *args]
        )

    assert "Give --backfill, --gap-fill or both" in run().output
    out = run("--backfill", "--dry-run")
    assert out.exit_code == 0, out.output
    assert "Dry run: nothing written. 1 securities in scope; 1 rows read; 1 bars" in (
        out.output
    )
    out = run("--backfill")
    assert out.exit_code == 0, out.output
    assert "1 written" in out.output
    assert len(_bars(db, dead)) == 1


@integration
def test_the_command_by_security_id(db, tmp_path, monkeypatch):
    """--security-id scopes a backfill to one row, for a ticker --symbols would
    resolve to another security (SVM: ServiceMaster's row beside Silvercorp's)."""
    one = _security(db, "ZZD1", source="sharadar")
    two = _security(db, "ZZD2", source="sharadar")
    _vendor(db, "900011", "ZZD1")
    _vendor(db, "900012", "ZZD2")
    _link(db, one, "900011", Y(2005, 1, 3), feed=True)
    _link(db, two, "900012", Y(2005, 1, 3), feed=True)
    _file(
        db,
        tmp_path,
        "stocks",
        PRICES
        + _bar("ZZD1", "2005-03-01", "10", "10")
        + _bar("ZZD2", "2005-03-01", "20", "20"),
    )
    monkeypatch.setenv("FAFNIR_DSN", db.dsn)
    rc = tmp_path / "fafnirrc"
    rc.write_text(f'[sharadar]\nbulk_dir = "{tmp_path}"\n')

    def run(*args):
        return CliRunner().invoke(
            cli.main, ["--config", str(rc), "ingest", "sharadar-prices", *args]
        )

    out = run("--backfill", "--security-id", "999999999", "--dry-run")
    assert out.exit_code != 0
    assert "No security for: security_id 999999999" in out.output
    out = run("--backfill", "--security-id", str(two), "--dry-run")
    assert out.exit_code == 0, out.output
    assert "1 securities in scope" in out.output
    out = run("--backfill", "--security-id", str(two))
    assert out.exit_code == 0, out.output
    assert len(_bars(db, two)) == 1
    assert _bars(db, one) == {}
    # Both options together are one list, a repeat counted once.
    out = run("--backfill", "--symbols", "ZZD1", "--security-id", str(one), "--dry-run")
    assert out.exit_code == 0, out.output
    assert "1 securities in scope" in out.output
