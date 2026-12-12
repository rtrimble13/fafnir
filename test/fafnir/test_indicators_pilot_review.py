"""The pilot review's evidence (milestone EI-8, #343): `fafnir indicators pilot-review`.

A SYNTHETIC pilot, loaded through the loader with a stand-in for dismal:

- TESTA and TESTB backfilled in one run (``indicators-backfill``);
- TESTB's landed document lists a vintage date (2010-03-05) the rows never
  start on: ALFRED's count is above the stored one;
- TESTA's bound is set so its 2009-04 value lies above it, and
  ``indicator_out_of_range`` is open on it;
- TESTN is registered with no lag rule (written as the loader's tests write rows
  sync would refuse), and nothing is loaded for it;
- TESTD is derived: computed on read, it stores and backfills nothing;
- TESTX is asked for and not registered;
- dorq's shadow run judged TESTA only.

Every number the review reports is checked against the rows it reads, computed
here independently; the command is checked to write nothing, to print JSON with
no float in it, and to print the same thing twice apart from its run stamp.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from test.conftest import INDICATOR_TABLES
from test.fafnir import dismal_documents as docs
from test.fafnir.indicator_dq_fixture import Book
from test.fafnir.test_indicators_loader import HISTORY_A, HISTORY_B, _sync

import pytest
from click.testing import CliRunner

from fafnir import __version__, cli
from fafnir.dq import checks
from fafnir.dq import dorq as dorq_engine
from fafnir.dq import dorq_indicators
from fafnir.indicators import pilot
from fafnir.ingest import indicators as loader

D = dt.date.fromisoformat
TODAY = D("2026-12-07")
END = "9999-12-31"

INVENTORY = """\
schema_version = 1
geography_default = "US"

[[series]]
code = "TESTA"
source = "fred"
source_code = "TESTA"
title = "Synthetic A"
units = "Index"
seasonal_adjustment = "Seasonally Adjusted"
frequency = "M"
tier = "core"
panel = "coincident"
licence = "public"
canonical = "Synthetic list"
lag_rule_days = 42
bounds = ["0", "12.6"]
release_id = 50
release_time_et = "08:30"
vintages_measured = 3

[[series]]
code = "TESTB"
source = "fred"
source_code = "TESTB"
title = "Synthetic B"
units = "Percent"
seasonal_adjustment = "Not Seasonally Adjusted"
frequency = "M"
tier = "core"
panel = "coincident"
licence = "public"
canonical = "Synthetic list"
lag_rule_days = 42
bounds = ["-50", "50"]
release_id = 50

[[series]]
code = "TESTD"
source = "derived"
title = "Synthetic A minus B"
frequency = "M"
tier = "core"
panel = "none"
licence = "derived"
canonical = "Synthetic input"
derivation = "TESTA - TESTB"
derivation_version = 1
inputs = ["indicator:TESTA", "indicator:TESTB"]
bounds = ["-1000", "1000"]
"""

SERIES = ["TESTA", "TESTB", "TESTD", "TESTN", "TESTX"]


def _fake():
    f = docs.FakeDismal()
    f.vintages["TESTA"] = list(HISTORY_A)
    f.info["TESTA"] = {"title": "Synthetic A"}
    f.info["TESTB"] = {
        "title": "Synthetic B",
        "units": "Percent",
        "seasonal_adjustment": "Not Seasonally Adjusted",
    }
    # ALFRED lists a third vintage date that no row of the document starts on.
    f.override["TESTB"] = docs.vintages(
        "TESTB",
        HISTORY_B,
        vintage_dates=["2010-01-15", "2010-02-05", "2010-03-05"],
    )
    f.releases["TESTA"] = [(50, "Synthetic Release", "2000-01-01", END)]
    f.releases["TESTB"] = [(50, "Synthetic Release", "2000-01-01", END)]
    return f


def _shadow(tmp_path):
    settings = dorq_engine.DorqSettings(shadow_dir=str(tmp_path / "sh"))
    path = dorq_indicators.shadow_path(settings, TODAY)

    def row(code, day, check, dq):
        return {
            "security_id": code,
            "table_name": dorq_indicators.TABLE,
            "record_key": {"trade_date": day},
            "check_name": check,
            "severity": "error",
            "detail": {"series": code, "code": dq, "message": "synthetic"},
        }

    dorq_engine.write_shadow(
        [
            row("TESTA", "2009-04-01", "dorq_out_of_bounds", "DQ108"),
            row("TESTA", "2009-01-01", "dorq_bad_print", "DQ201"),
        ],
        path,
    )
    run = dorq_indicators.IndicatorRun(
        as_of=TODAY, version="9.9.9-fake", series=["TESTA"]
    )
    dorq_indicators._write_meta(run.meta(), dorq_indicators.meta_path(path))
    return settings, path


@pytest.fixture()
def piloted(indicator_db, tmp_path):
    db = indicator_db
    _sync(db, tmp_path, INVENTORY)
    result = loader.load_indicators(
        db,
        loader.Sources.from_path("dismal", _fake()),
        series_codes=["TESTA", "TESTB"],
        backfill=True,
        seen_on=TODAY,
        pause=0,
    )
    assert not result.failed
    Book(db).series("TESTN", lag=None)
    assert checks.check_indicator_out_of_range(db) == 1
    settings, shadow = _shadow(tmp_path)
    # Settle the tables, so no autovacuum between two reviews moves a size.
    for table in ("core.indicator_vintage", "landing.economic_payload"):
        db.execute(f"VACUUM ANALYZE {table}")
    return {
        "db": db,
        "run_id": result.run_id,
        "settings": settings,
        "shadow": shadow,
        "inventory": tmp_path / "repo" / "inventory.toml",
        "tmp": tmp_path,
    }


def _rc(p) -> str:
    rc = p["tmp"] / "fafnirrc"
    rc.write_text(
        f'[database]\ndsn = "{p["db"].dsn}"\n'
        f'[dq]\ndorq_shadow_dir = "{p["settings"].shadow_dir}"\n'
    )
    return str(rc)


def _invoke(p, *args):
    return CliRunner().invoke(
        cli.main,
        [
            "--config",
            _rc(p),
            "indicators",
            "pilot-review",
            "--series",
            ",".join(SERIES),
            "--inventory",
            str(p["inventory"]),
            *args,
        ],
    )


def _seconds(delta: dt.timedelta) -> Decimal:
    return (
        Decimal(delta.days * 86400 + delta.seconds)
        + Decimal(delta.microseconds) / Decimal(1_000_000)
    ).quantize(Decimal("0.001"))


def _counts(db) -> dict:
    tables = INDICATOR_TABLES + ("ops.ingestion_run", "ops.data_quality_flag")
    return {t: db.fetchval(f"SELECT count(*) FROM {t}") for t in tables}


@pytest.mark.integration
def test_every_section_reports_what_the_tables_hold(piloted):
    db, run_id = piloted["db"], piloted["run_id"]
    s = pilot.build(
        db,
        SERIES,
        measured={"TESTA": 3, "TESTB": None},
        shadow_file=piloted["shadow"],
    )
    assert s["fafnir_version"] == __version__ and s["series"] == SERIES

    # registry
    reg = {r["code"]: r for r in s["registry"]}
    assert reg["TESTA"]["state"] == "active"
    assert reg["TESTA"]["state_from"] == "-infinity"
    assert reg["TESTA"]["lag_rule_days"] == 42
    assert (reg["TESTA"]["bound_low"], reg["TESTA"]["bound_high"]) == (
        Decimal("0"),
        Decimal("12.6"),
    )
    assert reg["TESTN"]["lag_rule_days"] is None and reg["TESTN"]["registered"]
    assert reg["TESTX"] == {"code": "TESTX", "registered": False}

    # vintages: TESTA as ALFRED lists it; TESTB one short
    v = {x["code"]: x for x in s["vintages"]}
    assert (v["TESTA"]["stored"], v["TESTA"]["alfred"], v["TESTA"]["difference"]) == (
        3,
        3,
        0,
    )
    assert v["TESTA"]["vintages_measured"] == 3
    assert v["TESTA"]["document"]["ingestion_run_id"] == run_id
    assert v["TESTA"]["document"]["last_vintage_date"] == D("2010-04-09")
    assert (
        v["TESTB"]["stored_to_document"],
        v["TESTB"]["alfred"],
        v["TESTB"]["difference"],
    ) == (2, 3, -1)
    assert v["TESTB"]["missing"] == [D("2010-03-05")] and v["TESTB"]["extra"] == []
    assert v["TESTN"]["compared"] == "no: no full-vintage document is landed"
    assert v["TESTD"]["compared"] == "no: a derived series stores no vintages"
    assert reg["TESTD"]["lag_rule_days"] is None

    # size, per series, against the rows themselves
    size = {x["code"]: x for x in s["size"]["series"]}
    for code, rows in (("TESTA", 6), ("TESTB", 2), ("TESTD", 0), ("TESTN", 0)):
        assert size[code]["vintage_rows"] == rows
        assert size[code]["vintage_bytes"] == db.fetchval(
            "SELECT coalesce(sum(pg_column_size(v.*)), 0) FROM core.indicator_vintage "
            "v JOIN core.indicator_series s USING (indicator_id) WHERE s.code = %s",
            (code,),
        )
    landed = db.fetchone(
        "SELECT count(*) AS docs, sum(pg_column_size(payload)) AS stored, "
        "sum(bytes) AS received, sum(pg_column_size(payload)) FILTER (WHERE "
        "contract = 'dismal.fred.vintages') AS vstored FROM landing.economic_payload "
        "l JOIN core.indicator_series s USING (indicator_id) WHERE s.code = 'TESTA'"
    )
    a = size["TESTA"]
    # The backfill lands the vintages and the series' release: two documents.
    assert a["landing_documents"] == landed["docs"] == 2
    assert a["landing_stored_bytes"] == landed["stored"]
    assert a["landing_received_bytes"] == landed["received"]
    assert a["landing_periods"] == 6
    assert a["landing_stored_bytes_per_period"] == (
        Decimal(landed["vstored"]) / 6
    ).quantize(Decimal("0.1"))
    total = s["size"]["total"]
    assert total["vintage_rows"] == 8 and total["landing_periods"] == 8
    assert total["landing_documents"] == 4

    # the tables, scaled linearly to the core tier's 27 series
    vt, lt = s["size"]["tables"]
    assert (vt["table"], vt["rows"], vt["series"]) == ("core.indicator_vintage", 8, 2)
    assert vt["estimate_core_rows"] == 108  # 8 x 27 / 2
    assert vt["total_relation_bytes"] == db.fetchval(
        "SELECT pg_total_relation_size('core.indicator_vintage')"
    )
    assert vt["estimate_core_bytes"] == round(vt["total_relation_bytes"] * 27 / 2)
    assert (lt["rows"], lt["series"], lt["estimate_core_rows"]) == (4, 2, 54)
    assert s["size"]["scale_to"] == 27 and "ESTIMATE" in s["size"]["scaling_rule"]

    # time: one backfill run, its wall time, and each series' share by its stamp
    run = db.fetchone(
        "SELECT started_at, finished_at FROM ops.ingestion_run "
        "WHERE ingestion_run_id = %s",
        (run_id,),
    )
    stamps = {
        r["code"]: r["began"]
        for r in db.fetchall(
            "SELECT s.code, min(l.landed_at) AS began FROM landing.economic_payload l "
            "JOIN core.indicator_series s USING (indicator_id) "
            "WHERE l.ingestion_run_id = %s GROUP BY s.code",
            (run_id,),
        )
    }
    t = {x["code"]: x["runs"] for x in s["time"]}
    assert t["TESTN"] == [] and "TESTD" not in t
    (ra,) = t["TESTA"]
    (rb,) = t["TESTB"]
    assert ra["run_id"] == rb["run_id"] == run_id and ra["status"] == "success"
    assert ra["run_seconds"] == _seconds(run["finished_at"] - run["started_at"])
    assert ra["run_series"] == 2
    assert ra["series_seconds"] == _seconds(stamps["TESTB"] - stamps["TESTA"])
    assert rb["series_seconds"] == _seconds(run["finished_at"] - stamps["TESTB"])
    assert (ra["series_new"], ra["series_rejected"], rb["series_new"]) == (6, 0, 2)
    assert ra["run_rows_inserted"] == 8

    # DQ, and dorq beside it
    assert [
        (f["code"], f["check_name"], f["severity"], f["open"])
        for f in s["dq"]["open_flags"]
    ] == [("TESTA", "indicator_out_of_range", "error", 1)]
    d = s["dq"]["dorq"]
    # TESTD is derived: dorq never judges a derived series, so it is not missed
    assert d["judged"] == ["TESTA"] and d["not_judged"] == [
        "TESTB",
        "TESTN",
        "TESTX",
    ]
    assert d["by_check"] == {"dorq_bad_print": 1, "dorq_out_of_bounds": 1}
    assert d["bounds"]["both"] == [("TESTA", "2009-04-01")]

    # hand checks: nearest-rank 25th/50th/75th percentile vintage dates
    h = [
        (
            x["code"],
            x["percentile_vintage"],
            x["obs_date"],
            x["as_of"],
            x["served_value"],
            x["served_realtime_start"],
        )
        for x in s["hand_checks"]
    ]
    assert h == [
        ("TESTA", D("2010-01-15"), D("2009-03-01"), D("2010-01-16"), Decimal("12.0"),
         D("2010-01-15")),
        ("TESTA", D("2010-03-05"), D("2009-04-01"), D("2010-03-06"), Decimal("13.0"),
         D("2010-03-05")),
        # The withdrawal: fafnir serves the gap ALFRED shows as ".".
        ("TESTA", D("2010-04-09"), D("2009-02-01"), D("2010-04-10"), None,
         D("2010-04-09")),
        ("TESTB", D("2010-01-15"), D("2009-01-01"), D("2010-01-16"), Decimal("1.5"),
         D("2010-01-15")),
        ("TESTB", D("2010-02-05"), D("2009-02-01"), D("2010-02-06"), Decimal("-0.25"),
         D("2010-02-05")),
    ]  # fmt: skip
    first = s["hand_checks"][0]
    assert first["alfred_url"] == "https://alfred.stlouisfed.org/series?seid=TESTA"
    assert first["fred_api_url"] == (
        "https://api.stlouisfed.org/fred/series/observations?series_id=TESTA"
        "&realtime_start=2010-01-15&realtime_end=2010-01-15"
        "&observation_start=2009-03-01&observation_end=2009-03-01&file_type=json"
    )

    assert s["problems"] == [
        "TESTB: 2 realtime period(s) stored to 2010-03-05, ALFRED lists 3 "
        "(difference -1); not stored: 2010-03-05",
        "TESTN has no lag rule (lag_rule_days)",
        "TESTN: no full-vintage document is landed, so nothing to compare",
        "TESTN: no backfill run (indicators-backfill) names it",
        "TESTX is not registered: nothing was loaded for it",
        "TESTA: 1 open indicator_out_of_range flag(s) at error: clean or "
        "explained before the full load",
        "dorq's newest shadow run did not judge TESTB, TESTD, TESTN, TESTX",
    ]


@pytest.mark.integration
def test_the_text_form_names_its_problems(piloted):
    before = _counts(piloted["db"])
    result = _invoke(piloted)
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert (
        lines[0]
        == "Pilot review (EI-8, https://github.com/rtrimble13/fafnir/issues/343)"
    )
    assert lines[1] == f"fafnir {__version__}; series TESTA, TESTB, TESTD, TESTN, TESTX"
    assert lines[2].startswith("Run at ") and "not evidence" in lines[2]
    text = "\n".join(lines)
    assert "  TESTA       3            3       3     0" in text
    assert "  TESTB       2            2       3    -1" in text
    assert "  TESTX  not registered" in text
    table = next(x for x in lines if x.startswith("  core.indicator_vintage "))
    assert table.split()[:3] == ["core.indicator_vintage", "8", "2"]
    assert table.split()[-6:] == [
        "300,000",
        "rows,",
        "60,000,000",
        "B",
        "(60.00",
        "MB)",
    ]
    assert sum(1 for line in lines if line.startswith("!! ")) == 7
    assert "!! TESTN has no lag rule (lag_rule_days)" in lines
    assert _counts(piloted["db"]) == before


@pytest.mark.integration
def test_json_has_no_float_and_two_runs_differ_only_in_their_stamp(piloted):
    db = piloted["db"]
    before = _counts(db)

    def no_float(text):
        raise AssertionError(f"a float in the JSON: {text}")

    first = _invoke(piloted, "--format", "json")
    second = _invoke(piloted, "--format", "json")
    assert first.exit_code == 0 and second.exit_code == 0, first.output
    a = json.loads(first.stdout, parse_float=no_float)
    b = json.loads(second.stdout, parse_float=no_float)
    assert a.pop("run_at") and b.pop("run_at")
    assert a == b
    assert a["inventory_read"] is True
    assert a["registry"][0]["bound_high"] == "12.6"
    assert a["hand_checks"][0]["served_value"] == "12.0"
    assert a["size"]["series"][0]["landing_stored_bytes_per_period"].count(".") == 1
    assert a["time"][0]["runs"][0]["run_seconds"].count(".") == 1
    assert list(a) == sorted(a)

    for fmt in ("table", "markdown"):
        one = _invoke(piloted, "--format", fmt).stdout.splitlines()
        two = _invoke(piloted, "--format", fmt).stdout.splitlines()
        stamp = [i for i, line in enumerate(one) if "Run at" in line]
        assert len(stamp) == 1
        del one[stamp[0]], two[stamp[0]]
        assert one == two
    # Read-only: nothing written, nothing left behind.
    assert _counts(db) == before


@pytest.mark.integration
def test_the_markdown_form_is_the_gates_evidence(piloted):
    result = _invoke(piloted, "--format", "markdown")
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0] == "## Pilot review evidence (EI-8)"
    assert f"- fafnir version: {__version__}" in lines
    assert "- Series: TESTA, TESTB, TESTD, TESTN, TESTX" in lines
    run_at = next(line for line in lines if line.startswith("- Run at: "))
    assert "the database's now() when the review ran; not evidence" in run_at
    assert "| CODE | SOURCE | TIER | FREQ | STATE | LAG RULE | BOUNDS |" in lines
    assert (
        "| TESTA | fred | core | M | active from -infinity | 42 days | 0 to 12.6 |"
        in lines
    )
    assert (
        "- !! TESTB: 2 realtime period(s) stored to 2010-03-05, ALFRED lists 3 "
        "(difference -1); not stored: 2010-03-05" in lines
    )
    assert "- `df -h` and `free -h` on the host" in lines


@pytest.mark.integration
def test_without_an_inventory_or_a_shadow_run_it_still_reports(piloted, tmp_path):
    p = dict(piloted, settings=dorq_engine.DorqSettings(shadow_dir=str(tmp_path / "x")))
    p["inventory"] = tmp_path / "missing.toml"
    result = _invoke(p, "--format", "json")
    assert result.exit_code == 0, result.output
    assert "!! the inventory was not read" in result.stderr
    out = json.loads(result.stdout)
    assert out["inventory_read"] is False and out["dq"]["dorq"] is None
    assert out["vintages"][0]["vintages_measured"] is None
    assert (
        "no dorq shadow run on file: dorq's results are part of the review "
        "(fafnir dq run --indicators-only)" in out["problems"]
    )


@pytest.mark.integration
def test_a_warehouse_without_the_tables_is_refused(piloted, monkeypatch):
    monkeypatch.setattr(
        pilot,
        "tables_ready",
        lambda db: "no indicator tables: migration 0057 is not applied",
    )
    result = _invoke(piloted)
    assert result.exit_code == 1
    assert "no indicator tables: migration 0057 is not applied" in result.output


class _Answers:
    def __init__(self, row):
        self.row = row

    def fetchone(self, sql, params=None):
        return self.row


def test_what_a_warehouse_lacks_is_named():
    assert pilot.tables_ready(_Answers({"tables": True, "reads": True})) is None
    assert pilot.tables_ready(_Answers({"tables": False, "reads": False})) == (
        "no indicator tables: migration 0057 is not applied"
    )
    assert pilot.tables_ready(_Answers({"tables": True, "reads": False})) == (
        "no indicator reads: migration 0058 is not applied"
    )


def test_the_sample_is_the_nearest_rank_percentiles():
    days = [D("2020-01-01") + dt.timedelta(days=i) for i in range(10)]
    # ceil(2.5) = 3rd, ceil(5) = 5th, ceil(7.5) = 8th
    assert pilot.sample_dates(days) == [days[2], days[4], days[7]]
    assert pilot.sample_dates(days[:2]) == [days[0], days[1]]
    assert pilot.sample_dates(days[:1]) == [days[0]]
    assert pilot.sample_dates([]) == []


def test_the_scale_up_is_linear_in_the_series():
    assert pilot._scaled(6_000, 6) == 27_000
    assert pilot._scaled(100, 7) == 386  # 385.71...
    # halves round to even: 13.5 and 40.5
    assert (pilot._scaled(1, 2), pilot._scaled(3, 2)) == (14, 40)
    assert pilot._scaled(5, 0) is None


@pytest.mark.integration
def test_its_transaction_is_read_only(piloted, monkeypatch):
    """A write slipped into the review fails: the transaction is READ ONLY."""
    real = pilot.build

    def writes(db, *args, **kwargs):
        db.execute("INSERT INTO ops.ingestion_run (source, endpoint) VALUES ('x', 'y')")
        return real(db, *args, **kwargs)

    monkeypatch.setattr(pilot, "build", writes)
    before = _counts(piloted["db"])
    result = _invoke(piloted)
    assert result.exit_code != 0
    assert "read-only transaction" in str(result.exception)
    assert _counts(piloted["db"]) == before
