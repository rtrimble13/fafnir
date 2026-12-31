"""The HTTP API against a real warehouse (ADR 0021; needs FAFNIR_TEST_DSN).

The claim under test is the one the design rests on: a read answers the same over
the API as over a DSN, value for value and type for type, while the service is
connected as a role that can write nothing. So the warehouse is seeded once per
test, each read is run both ways, and the two answers are compared.

The API side is the whole path: a key issued by `fafnir api key create`, looked up
in ops.api_key by a login role created the way the install creates it, over real
HTTP.
"""

from __future__ import annotations

import datetime as dt
import os
from datetime import date, timedelta
from test.duk.test_db_fundamentals import _history, _price, _security, _year
from test.duk.test_forecast_values import _rates
from test.fafnir import forecast_artifact_fixture as F
from test.fafnir import regime_artifacts as ra
from test.fafnir.indicator_reads_fixture import Rows
from test.fafnir.test_forecast_load import _sync, fdb, load, store  # noqa: F401
from test.fafnir.test_forecast_small_tables import CMA, _sync_cma

import pandas as pd
import psycopg
import pytest
from click.testing import CliRunner
from psycopg.conninfo import make_conninfo

from duk import identifiers
from duk.cli import main as duk_main
from duk.datasource import db as ds_db
from duk.datasource import forecasts
from duk.datasource.base import ApiAddress, DataSourceError, Panel
from fafnir.cli import main as fafnir_main
from fafnir.db import maintenance
from fafnir.db import repository as repo
from fafnir.ingest import adjustments
from fafnir_api import cli as api_cli
from fafnir_api.app import make_app
from fafnir_api.keys import DatabaseKeyStore

pytestmark = pytest.mark.integration

DSN = os.environ.get("FAFNIR_TEST_DSN", "")
API_ROLE = "fafnir_api_test"
API_PASSWORD = "fafnir_api_test"


def _fafnir(*args) -> str:
    """Run the fafnir CLI against the test database; return its stdout."""
    result = CliRunner().invoke(fafnir_main, list(args), env={"FAFNIR_DSN": DSN})
    assert result.exit_code == 0, result.output
    return result.stdout


@pytest.fixture()
def api_role_dsn(db):
    """A login role as doc/install_hetzner.md §13 creates one: in fafnir_app, able
    to read ops.api_key and nothing else of ops, read-only, with a timeout."""
    (
        db.execute(f"DROP OWNED BY {API_ROLE}")
        if db.fetchone("SELECT 1 AS x FROM pg_roles WHERE rolname = %s", (API_ROLE,))
        else None
    )
    db.execute(f"DROP ROLE IF EXISTS {API_ROLE}")
    db.execute(
        f"CREATE ROLE {API_ROLE} LOGIN PASSWORD '{API_PASSWORD}' IN ROLE fafnir_app"
    )
    db.execute(f"ALTER ROLE {API_ROLE} SET default_transaction_read_only = on")
    db.execute(f"ALTER ROLE {API_ROLE} SET statement_timeout = '30s'")
    db.execute(f"GRANT USAGE ON SCHEMA ops TO {API_ROLE}")
    db.execute(f"GRANT SELECT ON ops.api_key TO {API_ROLE}")
    db.execute("TRUNCATE ops.api_key")
    yield make_conninfo(DSN, user=API_ROLE, password=API_PASSWORD)
    db.execute("TRUNCATE ops.api_key")
    db.execute(f"DROP OWNED BY {API_ROLE}")
    db.execute(f"DROP ROLE {API_ROLE}")


@pytest.fixture()
def address(api_role_dsn, serve_wsgi):
    """The API, serving as the read role, and a key issued for it by the CLI."""
    token = _fafnir("api", "key", "create", "test-laptop", "--note", "ci").strip()
    # ttl=0: a revocation in a test bites at once, not after the cache's 30s.
    app = make_app(
        dsn=api_role_dsn, lookup=DatabaseKeyStore(api_role_dsn, ttl=0).lookup
    )
    return ApiAddress(serve_wsgi(app), token)


@pytest.fixture()
def warehouse(db):
    """One issuer with two classes, statements, a split, a dividend and a second
    ticker period; every mart refreshed."""
    today = date.today()
    # ref.sector and ref.industry are not seeded, and the db fixture keeps ref:
    # without these, the name reads are empty -- or not, depending on which
    # tests happened to run first in the same database.
    repo.get_or_create_sector(db, "Technology")
    repo.get_or_create_industry(db, "Software - Application")
    sid = _security(db, "ZZP", cik="0000900107")
    secondary = _security(db, "ZZPB", cik="900107")
    _history(db, sid)
    _year(db, sid, today.year - 1, today - timedelta(days=100), today - timedelta(200))
    for offset, close in ((400, 40), (300, 42), (20, 21), (3, 22), (1, 25)):
        _price(db, sid, today - timedelta(days=offset), close)
    _price(db, secondary, today - timedelta(days=1), 24)
    repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="split",
        ex_date=today - timedelta(days=30),
        split_numerator=2,
        split_denominator=1,
    )
    repo.upsert_corporate_action(
        db,
        security_id=sid,
        action_type="dividend",
        ex_date=today - timedelta(days=10),
        dividend_amount=0.25,
    )
    adjustments.compute_for_security(db, sid)
    # A flag on one of its bars, for panel_dq_flags (0066).
    repo.add_dq_flag(
        db,
        check_name="outlier",
        severity="error",
        security_id=sid,
        table_name="core.daily_price",
        record_key={"trade_date": (today - timedelta(days=20)).isoformat()},
    )
    db.execute(
        "INSERT INTO core.symbol_xref (security_id, symbol, valid_from, valid_to, "
        "is_primary) VALUES (%s, 'ZZOLD', %s, %s, false)",
        (sid, date(2015, 1, 1), date(2019, 12, 31)),
    )
    # Synthetic Treasury rates (0050): a curve of two tenors and the bill rate.
    for code, rows in {
        "DGS3MO": [("2024-01-02", "5.46"), ("2024-01-03", "5.48")],
        "DGS10": [("2024-01-02", "3.95"), ("2024-01-03", "3.91")],
        "DTB3": [("2024-01-02", "5.22"), ("2024-01-03", "5.24")],
    }.items():
        for obs, value in rows:
            db.execute(
                "INSERT INTO core.economic_observation (series_id, obs_date, "
                "vintage_date, vintage_source, value, source) "
                "SELECT series_id, %s, %s::date + 1, 'estimated', %s, 'fred' "
                "FROM core.economic_series WHERE series_code = %s",
                (obs, obs, value, code),
            )
    # Synthetic classification intervals (0052): a change of code in 2024.
    for start, end, code in (
        ("2023-01-02", "2024-03-31", "2731"),
        ("2024-04-01", None, "5961"),
    ):
        db.execute(
            "INSERT INTO core.security_classification_history (security_id, scheme, "
            "code, valid_from, valid_to, knowledge_source, source, source_ref) VALUES "
            "(%s, 'sic', %s, %s, %s, 'filed', 'edgar', '0000900107-24-000001')",
            (sid, code, start, end),
        )
    # A landed EDGAR header for the issuer's CIK (0052), and an attribute snapshot
    # recorded a while ago (0054): what panel_filings and panel_attribute_snapshots
    # read.
    db.execute(
        "INSERT INTO landing.edgar_filing_header (cik, accession_no, form_type, "
        "filing_date, sic_code, header_layout) VALUES ('0000900107', "
        "'0000900107-24-000001', '10-K', '2024-02-01', '5961', 'bracketed')"
    )
    repo.write_attribute_snapshot(db, today - timedelta(days=500), None)
    # One TIPS (0078), SYNTHETIC: its auctions, a week of reference CPI, Treasury's
    # price for a day and an estimate for the next.
    db.execute(
        "INSERT INTO core.tips_security (cusip, security_type, original_term, "
        "coupon_pct, dated_date, original_issue_date, maturity_date, "
        "ref_cpi_dated_date, first_known_on, source) VALUES ('ZZTIPS001', 'Note', "
        "'10-Year', 1.125, '2023-01-15', '2023-01-31', '2033-01-15', 300.12345, "
        "'2023-01-19', 'fiscaldata')"
    )
    db.execute(
        "INSERT INTO core.tips_auction (cusip, issue_date, announced_on, auction_date, "
        "is_reopening, high_yield_pct, adjusted_price, index_ratio, par_awarded, source) "
        "VALUES ('ZZTIPS001', '2023-01-31', '2023-01-12', '2023-01-19', false, 1.2, 99.5, "
        "1.001, 15000000000, 'fiscaldata'), ('ZZTIPS001', '2023-03-31', '2023-03-16', "
        "'2023-03-23', true, 1.3, 98.5, 1.004, 14000000000, 'fiscaldata')"
    )
    db.execute(
        "INSERT INTO core.tips_reference_cpi (index_date, ref_cpi, published_on, "
        "source_file, source) SELECT d, 310.5, '2023-12-12', 'CPI_20231212.xml', "
        "'fiscaldata' FROM generate_series(date '2024-01-01', '2024-01-07', '1 day') d"
    )
    db.execute(
        "INSERT INTO core.tips_price (cusip, price_date, buy, sell, end_of_day, source, "
        "source_sha256) VALUES ('ZZTIPS001', '2024-01-02', 95.5, 95.4, NULL, "
        "'fedinvest', 'ab')"
    )
    db.execute(
        "INSERT INTO core.tips_price_estimate (cusip, price_date, known_on, "
        "known_on_source, price, method, curve_date) VALUES ('ZZTIPS001', '2024-01-02', "
        "'2024-01-09', 'estimated', 95.4321, 'curve', '2024-01-02'), ('ZZTIPS001', "
        "'2024-01-03', '2024-01-04', 'observed', 95.5, 'curve_shifted', '2024-01-02')"
    )
    # One split of a fund (0079).
    mix = db.fetchval(
        "INSERT INTO core.fund_mix (security_id, dimension, as_of_date, published_on, "
        "source, source_sha256, loaded_by) VALUES (%s, 'sector', '2023-12-31', "
        "'2024-01-15', 'fact sheet', repeat('a', 64), 'test') RETURNING fund_mix_id",
        (sid,),
    )
    db.execute(
        "INSERT INTO core.fund_mix_weight (fund_mix_id, label, label_given, weight) "
        "VALUES (%s, 'Technology', 'Information Technology', 0.351), "
        "(%s, 'Energy', 'Energy', 0.04)",
        (mix, mix),
    )
    maintenance.refresh_marts(db)
    return {"sid": sid, "secondary": secondary, "today": today}


@pytest.fixture()
def indicators(indicator_db):
    """SYNTHETIC indicator rows (EI-6): a public series in the leading panel, a
    third_party one in the coincident, and a release with two dates."""
    rows = Rows(indicator_db)
    rows.series("SYNA")
    rows.series("SYNTP", panel="coincident")
    rows.vintage("SYNA", "2024-01-01", "2024-02-02", "100.0")
    rows.vintage("SYNA", "2024-01-01", "2024-03-08", "101.25")
    rows.vintage("SYNA", "2024-02-01", "2024-03-08", "102.5")
    rows.vintage("SYNTP", "2024-01-01", "2024-02-02", "7.5")
    indicator_db.execute(
        "UPDATE core.indicator_series SET licence = 'third_party' "
        "WHERE code = 'SYNTP'"
    )
    release = indicator_db.fetchval(
        "INSERT INTO core.indicator_release (source, source_release_id, name) "
        "VALUES ('fred', '9003', 'Synthetic') RETURNING release_id"
    )
    indicator_db.execute(
        "UPDATE core.indicator_series SET release_id = %s WHERE code = 'SYNA'",
        (release,),
    )
    indicator_db.execute(
        "INSERT INTO core.indicator_release_date (release_id, release_date) "
        "VALUES (%s, '2024-02-02'), (%s, '2024-03-08')",
        (release, release),
    )
    # The regime runs (EI-14): a model version with daily, backfill and research
    # runs, stored as `fafnir regime load` would.
    ra.seed(indicator_db)
    return rows


#: The reads a key's licence decides (ADR 0034 §4): over a DSN the comparison
#: asks for what a key not issued with --third-party is served.
GATED = ("panel_indicators", "panel_indicator_vintages")


def _same(over_dsn, over_api, where="result"):
    """Equal, and of the same type, all the way down."""
    assert type(over_api) is type(over_dsn), where
    if isinstance(over_dsn, pd.DataFrame):
        pd.testing.assert_frame_equal(over_api, over_dsn, obj=where)
        assert over_api.attrs == over_dsn.attrs, where
    elif isinstance(over_dsn, dict):
        assert list(over_api) == list(over_dsn), where
        for key in over_dsn:
            _same(over_dsn[key], over_api[key], f"{where}[{key!r}]")
    elif isinstance(over_dsn, list):
        assert len(over_api) == len(over_dsn), where
        for i, (a, b) in enumerate(zip(over_dsn, over_api)):
            _same(a, b, f"{where}[{i}]")
    else:
        assert over_api == over_dsn, where


def _cases(w) -> list[tuple[str, dict]]:
    sid, today = w["sid"], w["today"]
    year_ago = (today - timedelta(days=365)).isoformat()
    span = {"start_date": None, "end_date": None}
    return [
        ("ticker_periods", {"symbol": "ZZP"}),
        ("resolve_identifier", {"identifier": identifiers.parse("cik:900107")}),
        ("resolve_identifier", {"identifier": identifiers.parse("ZZOLD@2018-06-29")}),
        ("exact_bars", {"symbol": "ZZP", "adjusted": True, "market_cap": True}),
        ("price_history", {"symbol": "ZZP", **span}),
        ("price_history", {"symbol": "ZZP", **span, "adjusted": True, "exact": True}),
        (
            "price_history",
            {"security_id": sid, **span, "frequency": "month", "market_cap": True},
        ),
        ("price_history", {"symbol": "NOSUCH", **span}),
        ("resolve_symbols", {"symbols": ["ZZP", "ZZPB", "NOSUCH"]}),
        ("market_cap_rows", {"security_ids": [sid], "start_date": year_ago}),
        ("market_cap_history", {"security_ids": [sid], "frequency": "month"}),
        ("market_cap_history", {"security_ids": [w["secondary"]]}),
        ("issuer_class", {"security_id": w["secondary"]}),
        ("screen", {"limit": 10}),
        ("screen", {"includeDelisted": True, "exchange": "nasdaq"}),
        ("sector_names", {}),
        ("industry_names", {}),
        ("list_sectors", {}),
        ("list_industries", {"includeDelisted": True}),
        ("list_actively_trading", {"limit": 5}),
        ("resolve_company", {"query": "ZZP"}),
        ("resolve_company", {"query": "zzp inc"}),
        ("company_summary", {"security_id": sid}),
        ("statements", {"symbol": "ZZP", "statement": "income"}),
        (
            "statements",
            {"symbol": "ZZPB", "statement": "balance", "as_of": "2021-06-30"},
        ),
        ("factor_row", {"symbol": "ZZP"}),
        ("factor_row", {"security_id": sid, "as_of": date(2021, 7, 15)}),
        ("cross_section", {"columns": ["all"]}),
        (
            "cross_section",
            {
                "universe": {"min_mcap": "1"},
                "where": [{"column": "earnings_yield", "op": ">", "value": "-1"}],
                "pct": ["earnings_yield"],
                "within": "universe",
                "sort": [{"column": "earnings_yield", "descending": True}],
                "limit": 5,
            },
        ),
        ("ticker_history", {"symbols": ["zzp", "ZZOLD"]}),
        ("ticker_history", {"security_ids": [sid], "start_date": "2016-01-01"}),
        ("corporate_actions", {"symbol": "ZZP"}),
        ("corporate_actions", {"security_id": sid, "action_type": "split"}),
        ("calendars", {}),
        ("calendar_days", {"exchange": "NYSE", "start_date": "2024-01-01"}),
        ("treasury_rates", {"start_date": "2024-01-02", "limit": 2}),
        ("treasury_rates", {"as_of": date(2024, 1, 3)}),
        ("rates", {"start_date": "2024-01-02", "end_date": "2024-01-05"}),
        ("classification", {}),
        ("classification", {"as_of": date(2024, 3, 31), "security_ids": [sid]}),
        # TIPS (0078): dates, decimals and a list of dates in a row.
        ("tips_securities", {"include_matured": True}),
        (
            "tips_index",
            {
                "start_date": "2024-01-02",
                "end_date": date(2024, 1, 5),
                "cusip": "zztips001",
            },
        ),
        ("tips_prices", {}),
        # A fund's splits (0079).
        ("fund_mix", {"symbols": ["zzp"], "as_of": date(2024, 2, 1)}),
        (
            "tips_prices",
            {
                "start_date": "2024-01-02",
                "end_date": "2024-01-03",
                "as_of": "2024-01-31",
            },
        ),
        # The bulk panel reads (0053): an Arrow table and a lineage block each.
        (
            "panel_prices",
            {
                "start_date": year_ago,
                "end_date": today.isoformat(),
                "security_ids": [sid],
            },
        ),
        (
            "panel_statements",
            {
                "items": ["revenue", "shares_outstanding", "share_factor"],
                "start_date": "2015-01-01",
                "end_date": today.isoformat(),
                "security_ids": [sid],
            },
        ),
        ("panel_universe", {"start_date": year_ago, "end_date": today}),
        ("panel_classification", {}),
        ("panel_rates", {"start_date": "2024-01-02", "end_date": "2024-01-05"}),
        # The filer-status and attribute-snapshot reads (0054, ADR 0030).
        (
            "panel_filings",
            {
                "start_date": year_ago,
                "end_date": today.isoformat(),
                "security_ids": [sid, w["secondary"]],
            },
        ),
        (
            "panel_attribute_snapshots",
            {"start_date": year_ago, "end_date": today.isoformat()},
        ),
        # Adjusted open, high, low and close (0056, ADR 0041), across the seed's
        # split and dividend.
        (
            "panel_bars",
            {
                "start_date": year_ago,
                "end_date": today.isoformat(),
                "security_ids": [sid],
            },
        ),
        # The calendar and the curve with a lineage block (fafnir#396).
        ("panel_calendar", {"start_date": "2024-01-01", "end_date": "2024-01-31"}),
        (
            "panel_treasury_rates",
            {
                "start_date": "2024-01-02",
                "end_date": "2024-01-05",
                "as_of": "2024-01-04",
            },
        ),
        # The data-quality flags on bars (0066, ADR 0042 §1): every severity.
        (
            "panel_dq_flags",
            {
                "start_date": year_ago,
                "end_date": today.isoformat(),
                "min_severity": "info",
            },
        ),
        # The factor API (M7), over fu's fixture runs (test/duk/factor_support.py).
        ("factor_models", {}),
        ("factor_exposures", {"date": date(2020, 6, 10)}),
        (
            "factor_exposures",
            {
                "security_ids": [1003],
                "start_date": "2020-06-01",
                "end_date": "2020-06-12",
            },
        ),
        ("factor_exposures", {"date": "2020-06-10", "raw": True}),
        (
            "factor_specific",
            {
                "security_ids": [1003],
                "start_date": "2020-06-08",
                "end_date": "2020-06-16",
            },
        ),
        (
            "factor_returns",
            {"start_date": "2020-06-01", "end_date": "2020-06-16", "cumulative": True},
        ),
        ("factor_covariance", {"date": "2020-06-16", "correlation": True}),
        ("factor_indices", {"start_date": "2020-05-15", "end_date": "2020-06-16"}),
        ("factor_runs", {}),
        ("factor_diagnostics", {"date": "2020-06-10"}),
        # The indicator reads (EI-6): a third_party series is asked for, and
        # withheld on both sides.
        (
            "panel_indicators",
            {
                "panel": "leading",
                "codes": ["SYNTP"],
                "as_of": "2024-03-15",
                "grid": "session",
                "start_date": "2024-03-01",
                "end_date": "2024-03-15",
                "transform": "diff",
            },
        ),
        ("panel_indicator_vintages", {"codes": ["SYNA", "SYNTP"], "latest": True}),
        ("indicator_series", {}),
        (
            "indicator_calendar",
            {"start_date": "2024-01-01", "end_date": "2024-12-31"},
        ),
        # The regime read (EI-14): the real-time path as of a date.
        ("regime_probabilities", {"as_of": "2024-04-30"}),
        # The forecast API (VM-A9), over norn's golden run and its score runs.
        ("forecast_models", {}),
        ("forecast_series", {"model": "golden_vol@1"}),
        ("forecast_runs", {"model": "golden_vol@1"}),
        ("forecast_realized", {"date": "2024-08-15", "series": ["sec_rv_cc_21"]}),
        ("forecast_vol", {"model": "golden_vol@1", "date": "2024-08-15"}),
        # A read pinned to one run, and the long horizons of the aggregates.
        (
            "forecast_vol",
            {"model": "golden_vol@1", "date": "2024-08-15", "run_id": F.MODEL_RUN},
        ),
        (
            "forecast_vol",
            {
                "model": "golden_cma@1:gjr_skewt",
                "level": "aggregate",
                "date": "2025-01-31",
            },
        ),
        (
            "forecast_var",
            {"model": "golden_vol@1:gjr_skewt", "date": "2024-08-15", "horizon": [10]},
        ),
        (
            "forecast_returns",
            {"model": "golden_ret@1:capm", "date": "2024-08-30", "horizon": [252]},
        ),
        ("forecast_accuracy", {"model": "golden_vol@1", "horizon": [21]}),
        ("forecast_diagnostics", {"model": "golden_vol@1"}),
        (
            "forecast_cma",
            {"model": "golden_cma@1:cash_path", "date": "2025-01-31"},
        ),
        ("forecast_covariance", {"model": "golden_cma@1", "date": "2025-01-31"}),
    ]


@pytest.fixture()
def forecasts_loaded(fdb, load, store, monkeypatch):  # noqa: F811
    """norn's golden run, its realized set and two score runs, loaded
    (test/fixtures/forecast), the store named for the API, and a DTB3 rate for
    VaR."""
    _sync(fdb)
    _sync_cma(fdb)
    _sync_cma(fdb, name="ret-registry.json")
    arts = ("golden_vol.1", "realized", F.SCORE_TARGETS, F.SCORE_ACCURACY, CMA)
    for art in (*arts, "golden_ret.1"):
        result = load(art)
        assert result.status == "loaded", result.message
    monkeypatch.setenv(forecasts.STORE_ENV, str(store.root))
    _rates(fdb, [(date(2024, 8, 13), "5.20")])
    return fdb


def test_every_read_answers_the_same_over_the_api_as_over_a_dsn(
    warehouse, factor_loaded, indicators, forecasts_loaded, address
):
    cases = _cases(warehouse)
    assert {name for name, _ in cases} == set(ds_db.SERVED_READS), (
        "a served read has no case here: add one, so its result is known to "
        "survive the wire"
    )
    empty = []
    for name, kwargs in cases:
        read = getattr(ds_db, name)
        gate = {"withhold_third_party": True} if name in GATED else {}
        over_dsn = read(dsn=DSN, **kwargs, **gate)
        over_api = read(dsn=address, **kwargs)
        if gate:
            assert [w["code"] for w in over_api.lineage["withheld"]] == ["SYNTP"]
        blocks = ("rates", "classification", "tips_securities", "tips_index")
        if name in (*blocks, "tips_prices", "fund_mix") or isinstance(over_dsn, Panel):
            # A lineage or provenance block is stamped with the time of its own
            # read: the two reads differ there by construction, and nowhere else.
            for answer in (over_dsn, over_api):
                lineage = (
                    answer.lineage if isinstance(answer, Panel) else answer["lineage"]
                )
                assert isinstance(lineage.pop("read_at"), str), name
        if isinstance(over_dsn, Panel):
            assert over_dsn.table.num_rows > 0, name
        _same(over_dsn, over_api, f"{name}({kwargs})")
        if over_dsn is None or (hasattr(over_dsn, "__len__") and len(over_dsn) == 0):
            empty.append(name)
    # The comparison means little if the seed left the reads with nothing to say.
    assert set(empty) <= {"price_history", "market_cap_history"}, empty


def test_a_screen_computed_on_read_is_answered_over_a_dsn_only(warehouse, address):
    # The decision on the plan's open question 1: an exact-date or lagged screen
    # runs the panel's function over the whole universe, so the API refuses it.
    yesterday = warehouse["today"] - timedelta(days=1)
    exact = {"as_of": yesterday, "exact_date": True}
    over_dsn = ds_db.cross_section(dsn=DSN, **exact)
    assert over_dsn["source"] == "mart.fn_fundamental_snapshot"
    assert over_dsn["matched"] >= 1
    for kwargs in (exact, {"as_of": yesterday, "lag_days": 30}):
        with pytest.raises(DataSourceError, match="direct database connection"):
            ds_db.cross_section(dsn=address, **kwargs)
    # The served registry refuses it on the host, not only duk's client.
    from duk.datasource import remote

    with pytest.raises(DataSourceError, match="direct database connection"):
        remote.call(address, "cross_section", {"as_of": yesterday, "exact_date": True})


def test_a_reads_refusal_is_the_same_refusal(warehouse, address):
    for where in (DSN, address):
        with pytest.raises(DataSourceError, match="No security with security_id 0"):
            ds_db.company_summary(dsn=where, security_id=0)
        with pytest.raises(DataSourceError, match="Unknown statement 'nope'"):
            ds_db.statements(dsn=where, symbol="ZZP", statement="nope")
        with pytest.raises(identifiers.IdentifierError, match="not a CIK"):
            ds_db.resolve_company(dsn=where, query="cik:abc")


@pytest.mark.parametrize(
    "command",
    [
        ["ph", "ZZP", "--csv"],
        ["ph", "ZZP", "--adj", "--exact", "--csv"],
        ["ph", "cik:900107", "-f", "month", "--json"],
        ["mc", "ZZP", "--csv"],
        ["ls", "ZZP"],
        ["ls", "--sector-list"],
        ["fs", "ZZP", "--csv"],
        ["fa", "ZZP"],
        ["th", "ZZP", "--csv"],
        ["ca", "ZZP", "--csv"],
        ["tc", "--csv"],
        ["ph", "NOSUCH"],
    ],
    ids=lambda c: " ".join(c),
)
def test_a_duk_command_prints_the_same_over_both(
    warehouse, address, command, tmp_path, monkeypatch
):
    for name in ("FAFNIR_DSN", "FAFNIR_API_URL", "FAFNIR_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    cfg = tmp_path / "dukrc"
    cfg.write_text(f'[general]\nlog_dir = "{tmp_path}/log"\n')

    def run(env):
        result = CliRunner().invoke(duk_main, ["-c", str(cfg), *command], env=env)
        return result.exit_code, result.output

    over_dsn = run({"FAFNIR_DSN": DSN})
    over_api = run({"FAFNIR_API_URL": str(address), "FAFNIR_API_KEY": address.api_key})
    assert over_api == over_dsn
    assert over_dsn[1].strip(), "the command printed nothing: it compared nothing"


# -- the licence gate: by the key (ADR 0034 §4; EI-6) ----------------------------


def test_a_key_is_withheld_third_party_series_unless_issued_for_them(
    indicators, address, api_role_dsn, serve_wsgi
):
    from duk.datasource import macro

    withheld = macro.panel_indicators(dsn=address, latest=True, codes=["SYNA", "SYNTP"])
    assert set(withheld.table.column("code").to_pylist()) == {"SYNA"}
    assert withheld.lineage["third_party"] == "withheld"
    with pytest.raises(DataSourceError, match="withheld SYNTP"):
        macro.panel_indicator_vintages(dsn=address, latest=True, codes=["SYNTP"])
    with pytest.raises(DataSourceError, match="decided by the key"):
        macro.panel_indicators(
            dsn=address, latest=True, codes=["SYNA"], withhold_third_party=False
        )

    token = _fafnir("api", "key", "create", "owner", "--third-party").strip()
    assert "served" in _fafnir("api", "key", "list")
    app = make_app(
        dsn=api_role_dsn, lookup=DatabaseKeyStore(api_role_dsn, ttl=0).lookup
    )
    owner = ApiAddress(serve_wsgi(app), token)
    served = macro.panel_indicators(dsn=owner, latest=True, codes=["SYNA", "SYNTP"])
    assert set(served.table.column("code").to_pylist()) == {"SYNA", "SYNTP"}
    assert served.lineage["third_party"] == "served"
    assert served.lineage["withheld"] == []


def test_a_duk_macro_command_over_the_api_says_what_was_withheld(
    indicators, address, tmp_path, monkeypatch
):
    for name in ("FAFNIR_DSN", "FAFNIR_API_URL", "FAFNIR_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    cfg = tmp_path / "dukrc"
    cfg.write_text(f'[general]\nlog_dir = "{tmp_path}/log"\n')
    result = CliRunner().invoke(
        duk_main,
        ["-c", str(cfg), "macro", "panel", "coincident", "--codes", "SYNA",
         "--latest", "--csv"],
        env={"FAFNIR_API_URL": str(address), "FAFNIR_API_KEY": address.api_key},
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert "withheld, third_party" in result.stderr and "SYNTP" in result.stderr
    assert "SYNTP" not in result.stdout


def test_an_answer_over_the_apis_row_cap_is_refused(indicators, address, monkeypatch):
    from duk.datasource import macro

    monkeypatch.setattr(macro, "API_ROWS", 2)
    with pytest.raises(DataSourceError, match="more than the fafnir API answers"):
        macro.panel_indicator_vintages(dsn=address, latest=True, codes=["SYNA"])
    # Over a DSN there is no cap.
    assert (
        macro.panel_indicator_vintages(
            dsn=DSN, latest=True, codes=["SYNA"]
        ).table.num_rows
        == 3
    )


# -- keys, end to end ------------------------------------------------------------


def test_a_revoked_key_stops_working(warehouse, address):
    assert ds_db.calendars(dsn=address)
    assert "test-laptop" in _fafnir("api", "key", "list")
    _fafnir("api", "key", "revoke", "test-laptop")
    with pytest.raises(DataSourceError, match="refused the key: this key was revoked"):
        ds_db.calendars(dsn=address)
    assert "test-laptop" not in _fafnir("api", "key", "list")
    assert "revoked" in _fafnir("api", "key", "list", "--all")


def test_an_expired_key_stops_working(db, address):
    db.execute("UPDATE ops.api_key SET expires_at = now() - interval '1 second'")
    with pytest.raises(DataSourceError, match="this key has expired"):
        ds_db.calendars(dsn=address)


def test_a_key_made_up_by_the_caller_is_refused(address):
    from fafnir_api import keys

    with pytest.raises(DataSourceError, match="refused the key: unknown key"):
        ds_db.calendars(dsn=ApiAddress(str(address), keys.generate()[1]))


def test_the_table_holds_no_key(db, address):
    row = db.fetchone("SELECT * FROM ops.api_key")
    assert address.api_key not in " ".join(str(v) for v in row.values())
    assert row["key_id"] in address.api_key and row["name"] == "test-laptop"


def test_a_live_name_is_issued_once_and_a_revoked_one_again(db, address):
    again = CliRunner().invoke(
        fafnir_main, ["api", "key", "create", "test-laptop"], env={"FAFNIR_DSN": DSN}
    )
    assert again.exit_code != 0 and "a live key named" in again.output
    _fafnir("api", "key", "revoke", "test-laptop")
    assert _fafnir("api", "key", "create", "test-laptop").startswith("ffn_")
    assert db.fetchval("SELECT count(*) FROM ops.api_key") == 2


# -- the role is the boundary ------------------------------------------------------


def test_the_serving_role_passes_the_check_and_the_owner_does_not(api_role_dsn):
    found = api_cli.probe(api_role_dsn)
    assert api_cli.problems(found) == []
    assert (found["read_only"], found["writable"]) == ("on", False)
    assert api_cli.main(["--dsn", api_role_dsn, "--check"]) == 0
    # The test DSN owns the schema: exactly the identity the API must never be.
    assert api_cli.main(["--dsn", DSN, "--check"]) == 1


def test_the_serving_role_can_write_nothing(api_role_dsn):
    attempts = [
        "INSERT INTO ops.api_key (key_id, name, key_sha256, created_by) "
        f"VALUES ('{'a' * 12}', 'x', '{'0' * 64}', 'x')",
        "UPDATE ops.api_key SET revoked_at = NULL, revoked_by = NULL",
        "DELETE FROM ops.api_key",
        "SELECT * FROM ops.data_quality_flag",
        "SELECT * FROM core.daily_price",
        "CREATE TABLE mart.x (i int)",
    ]
    for sql in attempts:
        with psycopg.connect(api_role_dsn) as conn:
            with pytest.raises(psycopg.Error):
                conn.execute(sql)


def test_the_key_table_is_closed_to_the_shared_read_tiers(db):
    # 0046 grants it to nobody: not to every mart reader (fafnir_app), not to
    # research (fafnir_read), and not to the tier an agent reads with (fafnir_ops),
    # which 0021's default privileges would otherwise have handed it.
    for role in ("fafnir_app", "fafnir_read", "fafnir_ops"):
        assert not db.fetchval(
            "SELECT has_table_privilege(%s, 'ops.api_key', 'SELECT')", (role,)
        ), role
    assert db.fetchval(
        "SELECT has_table_privilege('fafnir_ingest', 'ops.api_key', 'INSERT')"
    )


def test_a_query_past_the_roles_time_limit_is_a_timeout_not_a_fault(
    api_role_dsn, serve_wsgi, address
):
    def slow(*, dsn):
        with psycopg.connect(dsn, options="-c statement_timeout=50") as conn:
            conn.execute("SELECT pg_sleep(2)")

    app = make_app(
        dsn=api_role_dsn,
        lookup=DatabaseKeyStore(api_role_dsn, ttl=0).lookup,
        reads={"calendars": slow},
    )
    started = dt.datetime.now()
    with pytest.raises(DataSourceError, match="HTTP 504.*time limit"):
        ds_db.calendars(dsn=ApiAddress(serve_wsgi(app), address.api_key))
    assert (dt.datetime.now() - started).total_seconds() < 2
