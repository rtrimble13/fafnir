"""CLI behaviour for `duk sc` (doc/plans/duk-screen.md), and `ls`'s deprecations.

The read is monkeypatched: what is under test is the command's contract -- the
warehouse-only refusal, how flags become the structured request, the refusals
that need no database, the output formats and the funnel beside the rows. The
SQL is test_db_cross_section.py's; the request's own checks are
test_screen_request.py's. Every value is synthetic.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import date
from decimal import Decimal

import pandas as pd
import pytest
from click.testing import CliRunner

from duk.cli import _parse_screen_filter, _parse_screen_sort, main
from duk.datasource import db as ds_db
from duk.datasource import live as ds_live

COLUMNS = [*ds_db.SCREEN_ALWAYS, "roic", "roic_pct"]
ROW = {
    "security_id": 7,
    "symbol": "ZZA",
    "primary_symbol": "ZZA",
    "company_name": "ZZA Inc",
    "as_of_date": date(2015, 6, 30),
    "price_date": date(2015, 6, 30),
    "close_raw": Decimal("20.0000"),
    "market_cap": Decimal("2000000000.000000"),
    "trading_currency": "USD",
    "sector_name": "Technology",
    "industry_name": "Software",
    "exchange_code": "NASDAQ",
    "basis": "ttm",
    "fiscal_date": date(2015, 3, 31),
    "known_from": date(2015, 5, 1),
    "knowledge_source": "filed",
    "days_since_filing": 60,
    "currency_mismatch": False,
    "dq_open_flags": 0,
    "feed_frozen_on": None,
    "roic": 0.1534567,
    "roic_pct": float("nan"),
}
FUNNEL = [
    {
        "step": "universe (mart.fundamental_panel 2015-06-30)",
        "kind": "universe",
        "remaining": 4,
        "removed": None,
        "removed_null": None,
    },
    {
        "step": "roic > 0.12",
        "kind": "filter",
        "remaining": 1,
        "removed": 3,
        "removed_null": 1,
    },
    {
        "step": "matched",
        "kind": "matched",
        "remaining": 1,
        "removed": None,
        "removed_null": None,
    },
    {
        "step": "returned",
        "kind": "returned",
        "remaining": 1,
        "removed": None,
        "removed_null": None,
    },
]


def _result(rows):
    return {
        "as_of_date": date(2015, 6, 30),
        "source": "mart.fundamental_panel",
        "lag_days": 0,
        "exact_date": False,
        "refreshed_as_of": date(2026, 10, 30),
        "funnel": FUNNEL,
        "matched": len(rows),
        "columns": COLUMNS,
        "frame": pd.DataFrame(rows, columns=COLUMNS),
    }


@pytest.fixture()
def run(monkeypatch, tmp_path):
    monkeypatch.setenv("FAFNIR_DSN", "host=/nonexistent dbname=fafnir")
    monkeypatch.setattr(ds_db, "sector_names", lambda **kw: ["Technology", "Energy"])
    monkeypatch.setattr(ds_db, "industry_names", lambda **kw: ["Software"])
    calls = []
    rows = [dict(ROW)]

    def cross_section(**kw):
        calls.append(kw)
        return _result(rows)

    monkeypatch.setattr(ds_db, "cross_section", cross_section)
    cfg = tmp_path / "dukrc.toml"
    cfg.write_text("")
    runner = CliRunner()

    def invoke(args):
        return runner.invoke(main, ["-c", str(cfg), *args])

    invoke.calls = calls
    invoke.rows = rows
    return invoke


class TestRefusals:
    @pytest.mark.parametrize("source", ["fmp", "live", "sharadar"])
    def test_a_vendor_source_is_refused(self, run, source):
        result = run(["-S", source, "sc"])
        assert result.exit_code == 1
        assert "sc reads the warehouse; re-run with -S db" in result.output
        assert run.calls == []

    def test_a_lag_without_an_as_of(self, run):
        result = run(["sc", "--lag", "0"])
        assert result.exit_code == 1
        assert "--lag needs --as-of" in result.output

    def test_an_unreadable_filter(self, run):
        result = run(["sc", "--where", "roic is big"])
        assert result.exit_code == 1
        assert "expected COLUMN OP VALUE" in result.output

    def test_an_unknown_sector_names_the_nearest(self, run):
        result = run(["sc", "--sector", "tecnology"])
        assert result.exit_code == 1
        assert "Unknown sector 'tecnology'. Did you mean: Technology?" in result.output

    def test_the_reads_refusal_is_one_line_exit_1(self, run, monkeypatch):
        def refuse(**kw):
            raise ds_db.DataSourceError(
                "`delisted_date` is today's state; filtering a screen as of "
                "2015-06-30 on it is look-ahead"
            )

        monkeypatch.setattr(ds_db, "cross_section", refuse)
        result = run(
            ["sc", "--as-of", "2015-06-30", "--where", "delisted_date<2020-01-01"]
        )
        assert result.exit_code == 1
        assert result.output.strip().endswith("is look-ahead")


class TestRequest:
    def test_flags_become_the_structured_request(self, run):
        result = run(
            [
                "sc",
                "--as-of",
                "2015-06-30",
                "--exact-date",
                "--lag",
                "45",
                "--sector",
                "technology,ENERGY",
                "--industry",
                "software",
                "--exchange",
                "nasdaq",
                "--currency",
                "usd",
                "--min-mcap",
                "2e9",
                "--max-mcap",
                "5e10",
                "--exclude-currency-mismatch",
                "--exclude-estimated",
                "--where",
                "roic > 0.12",
                "--where",
                "roic_pct>=0.8",
                "--pct",
                "roic,fcf_yield",
                "--pct",
                "roe",
                "--within",
                "industry",
                "--columns",
                "roe, net_margin",
                "--sort",
                "fcf_yield:desc",
                "--sort",
                "security_id",
                "-n",
                "25",
                "--csv",
            ]
        )
        assert result.exit_code == 0, result.output
        (kw,) = run.calls
        assert kw["as_of"] == "2015-06-30" and kw["exact_date"] is True
        assert kw["lag_days"] == 45
        assert kw["universe"] == {
            "sector": ["Technology", "Energy"],
            "industry": ["Software"],
            "exchange": "nasdaq",
            "currency": "usd",
            "min_mcap": "2e9",
            "max_mcap": "5e10",
            "exclude_currency_mismatch": True,
            "exclude_estimated": True,
        }
        assert kw["where"] == [
            {"column": "roic", "op": ">", "value": "0.12"},
            {"column": "roic_pct", "op": ">=", "value": "0.8"},
        ]
        assert kw["pct"] == ["roic", "fcf_yield", "roe"]
        assert kw["within"] == "industry"
        assert kw["columns"] == ["roe", "net_margin"]
        assert kw["sort"] == [
            {"column": "fcf_yield", "descending": True},
            {"column": "security_id", "descending": False},
        ]
        assert kw["limit"] == 25

    def test_no_flags_is_the_latest_snapshot_by_cap(self, run):
        assert run(["sc", "--csv"]).exit_code == 0
        (kw,) = run.calls
        assert kw["as_of"] is None and kw["lag_days"] == 0
        assert kw["universe"] == {} and kw["where"] == [] and kw["sort"] is None

    @pytest.mark.parametrize(
        "text, parsed",
        [
            ("roic>0.12", {"column": "roic", "op": ">", "value": "0.12"}),
            (
                " market_cap >= 1e9 ",
                {"column": "market_cap", "op": ">=", "value": "1e9"},
            ),
            ("accruals<-0.2", {"column": "accruals", "op": "<", "value": "-0.2"}),
            ("roic = 1", {"column": "roic", "op": "=", "value": "1"}),
        ],
    )
    def test_the_filter_spelling(self, text, parsed):
        # '=' is read so that the datasource refuses it by name.
        assert _parse_screen_filter(text) == parsed

    def test_the_sort_spelling(self):
        assert _parse_screen_sort("roic") == {"column": "roic", "descending": False}
        assert _parse_screen_sort("roic:DESC") == {"column": "roic", "descending": True}
        with pytest.raises(ValueError, match="COLUMN:asc|desc"):
            _parse_screen_sort("roic:down")


class TestOutput:
    def test_csv_is_every_column_in_full_with_the_funnel_on_stderr(self, run):
        result = run(["sc", "--csv"])
        assert result.exit_code == 0, result.output
        rows = list(csv.DictReader(io.StringIO(result.stdout)))
        assert list(rows[0]) == COLUMNS
        assert rows[0]["market_cap"] == "2000000000.000000"
        assert rows[0]["roic"] == "0.1534567"
        assert rows[0]["roic_pct"] == "" and rows[0]["feed_frozen_on"] == ""
        assert "step,remaining,removed,removed_null" in result.stderr
        assert "roic > 0.12,1,3,1" in result.stderr
        assert "1 of 1 matched · mart.fundamental_panel · as of 2015-06-30" in (
            result.stderr
        )

    def test_json_is_one_object_with_provenance_funnel_and_rows(self, run):
        result = run(["sc", "--json"])
        assert result.exit_code == 0, result.output
        body = json.loads(result.stdout)
        assert body["as_of_date"] == "2015-06-30"
        assert body["source"] == "mart.fundamental_panel"
        assert body["refreshed_as_of"] == "2026-10-30"
        assert body["matched"] == 1 and body["funnel"] == FUNNEL
        (row,) = body["rows"]
        assert row["roic"] == 0.1534567 and row["roic_pct"] is None

    def test_funnel_only(self, run):
        result = run(["sc", "--json", "--funnel"])
        body = json.loads(result.stdout)
        assert "rows" not in body and body["funnel"] == FUNNEL
        result = run(["sc", "--csv", "--funnel"])
        assert result.stdout.splitlines()[0] == "step,remaining,removed,removed_null"
        assert "ZZA" not in result.stdout

    def test_a_table_shows_identity_the_asked_columns_and_the_funnel(self, run):
        result = run(["sc", "--table", "-p", "2"])
        assert result.exit_code == 0, result.output
        assert "ZZA Inc" in result.stdout and "0.15" in result.stdout
        assert "Funnel" in result.stdout and "roic > 0.12" in result.stdout
        assert "classification and DQ are today's" in result.stdout

    def test_an_empty_screen_is_an_answer(self, run):
        run.rows.clear()
        result = run(["sc", "--table"])
        assert result.exit_code == 0
        assert "No security passed the screen" in result.stdout
        assert "Funnel" in result.stdout
        result = run(["sc", "--json"])
        assert result.exit_code == 0 and json.loads(result.stdout)["rows"] == []

    def test_a_csv_file_gets_its_funnel_beside_it(self, run, tmp_path):
        target = tmp_path / "out" / "screen.csv"
        result = run(["sc", "--csv", "-q", "-o", str(target)])
        assert result.exit_code == 0 and result.stdout == ""
        assert target.read_text().startswith("security_id,symbol,")
        side = tmp_path / "out" / "screen.funnel.csv"
        assert side.read_text().startswith("step,remaining,removed,removed_null")

    def test_a_directory_gets_a_dated_name(self, run, tmp_path):
        result = run(["sc", "--json", "-o", str(tmp_path)])
        assert result.exit_code == 0
        written = tmp_path / "screen_2015-06-30.json"
        assert json.loads(written.read_text())["rows"][0]["symbol"] == "ZZA"


class TestLsDeprecations:
    @pytest.fixture(autouse=True)
    def _fmp(self, monkeypatch):
        monkeypatch.setenv("FMP_API_KEY", "dummy")
        monkeypatch.setattr(
            ds_live, "screen", lambda **kw: pd.DataFrame([{"symbol": "XOM"}])
        )

    def test_fmp_ls_warns_on_stderr_and_keeps_stdout(self, run):
        result = run(["-S", "fmp", "ls", "--market-cap", ">1e9", "--csv"])
        assert result.exit_code == 0, result.output
        assert "deprecated and will be removed in duk 4.0.0" in result.stderr
        assert "Warning" not in result.stdout and "XOM" in result.stdout

    def test_dividend_names_its_replacement(self, run):
        result = run(["-S", "fmp", "ls", "--dividend", ">2", "--csv"])
        assert result.exit_code == 0, result.output
        assert 'duk sc --where "dividend_yield_ttm > 0.03"' in result.stderr

    def test_the_warehouse_refusal_names_it_too(self, run, monkeypatch):
        monkeypatch.setattr(ds_db, "_connect", lambda dsn: pytest.fail("no query"))
        result = run(["ls", "--dividend", ">2"])
        assert result.exit_code == 1
        assert "dividend_yield_ttm" in result.output

    def test_db_ls_does_not_warn(self, run, monkeypatch):
        monkeypatch.setattr(
            ds_db, "list_actively_trading", lambda **kw: pd.DataFrame([{"symbol": "A"}])
        )
        result = run(["ls", "--csv"])
        assert result.exit_code == 0 and "deprecated" not in result.output
