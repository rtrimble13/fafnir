"""The indicator loader against a database (#337, #338; ADR 0032, ADR 0035 §1–§2).

A SYNTHETIC registry (synced from a throwaway inventory) and a stand-in for
dismal that answers with SYNTHETIC v1 contract documents. Covers: every
vintage_source, a revision and a withdrawal, a re-pull that adds nothing,
quarantine with the stored row unchanged, an unknown contract refused before any
write, metadata drift refused and flagged, one series failing while the others
commit (its watermark unmoved), a dry run that writes nothing, a stopped
backfill restarted to the same rows, a replay from landing that matches, a
retired series not loaded, and the release calendar.
"""

from __future__ import annotations

import json
import types
from datetime import date
from test.conftest import INDICATOR_TABLES
from test.fafnir import dismal_documents as docs
from test.fafnir import indicator_samples as samples

import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.ingest import indicators as loader

pytestmark = pytest.mark.integration

END = "9999-12-31"
TODAY = date(2026, 12, 7)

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
bounds = ["0", "1000"]
release_id = 50
release_time_et = "08:30"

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
code = "TESTL"
source = "bls"
source_code = "TESTBLS01"
title = "Synthetic BLS"
frequency = "M"
tier = "core"
panel = "coincident"
licence = "public"
canonical = "Synthetic list"
lag_rule_days = 21
bounds = ["0", "1000"]
release_id = 10
release_time_et = "08:30"

[[series]]
code = "TESTE"
source = "bea"
source_code = "NIPA/T00001/TESTKEY"
title = "Synthetic BEA"
frequency = "Q"
tier = "extended"
panel = "coincident"
licence = "public"
canonical = "Synthetic list"
lag_rule_days = 35
bounds = ["0", "100000"]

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

WRITE = ("--yes", "--reason", "synthetic test", "--pr", "7", "--by", "tester")

#: ALFRED's first vintage (2010-01-15) republishes 2009-01..2009-03; 2009-04 is
#: first released on 2010-03-05, when 2009-03 is revised; 2009-02 is withdrawn
#: on 2010-04-09.
HISTORY_A = [
    ("2009-01-01", "2010-01-15", END, "10.0"),
    ("2009-02-01", "2010-01-15", "2010-04-08", "11.0"),
    ("2009-02-01", "2010-04-09", END, "."),
    ("2009-03-01", "2010-01-15", "2010-03-04", "12.0"),
    ("2009-03-01", "2010-03-05", END, "12.5"),
    ("2009-04-01", "2010-03-05", END, "13.0"),
]
HISTORY_B = [
    ("2009-01-01", "2010-01-15", END, "1.5"),
    ("2009-02-01", "2010-02-05", END, "-0.25"),
]


def _sync(db, tmp_path, text: str = INVENTORY) -> None:
    path = samples.git_inventory(tmp_path / "repo", text)
    result = CliRunner().invoke(
        cli.indicators,
        ["sync", "--inventory", str(path), *WRITE],
        obj={"config": types.SimpleNamespace(dsn=db.dsn)},
    )
    assert result.exit_code == 0, result.output


@pytest.fixture()
def registry(indicator_db, tmp_path):
    _sync(indicator_db, tmp_path)
    return indicator_db


@pytest.fixture()
def fake():
    f = docs.FakeDismal()
    f.vintages["TESTA"] = list(HISTORY_A)
    f.vintages["TESTB"] = list(HISTORY_B)
    f.info["TESTA"] = {"title": "Synthetic A"}
    f.info["TESTB"] = {
        "title": "Synthetic B",
        "units": "Percent",
        "seasonal_adjustment": "Not Seasonally Adjusted",
    }
    f.releases["TESTA"] = [(50, "Synthetic Release", "2000-01-01", END)]
    f.releases["TESTB"] = [(50, "Synthetic Release", "2000-01-01", END)]
    f.bls["TESTBLS01"] = [
        ("2026", "M01", "300.0"),
        ("2026", "M10", "310.0"),
        ("2026", "M11", "-"),
        ("2025", "M13", "290.0"),
    ]
    f.bea[("NIPA", "T00001", "TESTKEY")] = [
        ("2026Q1", "20,000.5"),
        ("2026Q2", "(NA)"),
        ("2026", "80,000"),
    ]
    return f


def _load(db, fake, **kwargs):
    kwargs.setdefault("seen_on", TODAY)
    kwargs.setdefault("pause", 0)
    return loader.load_indicators(
        db, loader.Sources.from_path("dismal", fake), **kwargs
    )


def _rows(db, code: str) -> list[tuple]:
    return [
        (
            str(r["obs_date"]),
            str(r["realtime_start"]),
            r["value_text"],
            None if r["value"] is None else str(r["value"]),
            r["vintage_source"],
            str(r["available_on"]),
        )
        for r in db.fetchall(
            "SELECT v.* FROM core.indicator_vintage v JOIN core.indicator_series s "
            "USING (indicator_id) WHERE s.code = %s ORDER BY v.obs_date, v.realtime_start",
            (code,),
        )
    ]


def _counts(db) -> dict:
    tables = INDICATOR_TABLES + ("ops.ingestion_run", "ops.data_quality_flag")
    return {t: db.fetchval(f"SELECT count(*) FROM {t}") for t in tables}


def _flags(db, check: str) -> list[dict]:
    return db.fetchall(
        "SELECT record_key, detail FROM ops.data_quality_flag WHERE check_name = %s "
        "ORDER BY dq_flag_id",
        (check,),
    )


def _by(result) -> dict:
    return {s.code: s for s in result.series}


# -- FRED: every ALFRED vintage, dated ---------------------------------------
def test_a_first_load_writes_every_vintage_dated_and_landed(registry, fake):
    result = _load(registry, fake, series_codes=["TESTA"])
    one = _by(result)["TESTA"]
    assert one.error is None and one.mode == "first" and one.request == "all"
    assert _rows(registry, "TESTA") == [
        ("2009-01-01", "2010-01-15", "10.0", "10.0", "lag_rule", "2009-03-14"),
        ("2009-02-01", "2010-01-15", "11.0", "11.0", "lag_rule", "2009-04-11"),
        ("2009-02-01", "2010-04-09", ".", None, "alfred", "2010-04-09"),
        ("2009-03-01", "2010-01-15", "12.0", "12.0", "lag_rule", "2009-05-12"),
        ("2009-03-01", "2010-03-05", "12.5", "12.5", "alfred", "2010-03-05"),
        ("2009-04-01", "2010-03-05", "13.0", "13.0", "alfred", "2010-03-05"),
    ]
    assert one.watermark_after == date(2010, 4, 9)
    # Landed first, with its hash and versions; the rows name the document.
    landed = registry.fetchall(
        "SELECT landing_id, contract, contract_version, dismal_version "
        "FROM landing.economic_payload ORDER BY landing_id"
    )
    assert [
        (r["contract"], r["contract_version"], r["dismal_version"]) for r in landed
    ] == [
        ("dismal.fred.series_release", 1, "0.2.1"),
        ("dismal.fred.vintages", 1, "0.2.1"),
    ]
    assert registry.fetchval(
        "SELECT array_agg(DISTINCT landing_id) FROM core.indicator_vintage"
    ) == [landed[1]["landing_id"]]
    # The release is recorded from dismal's series-release lookup.
    assert (
        registry.fetchval(
            "SELECT name FROM core.indicator_release WHERE source_release_id = '50'"
        )
        == "Synthetic Release"
    )
    run = registry.fetchone("SELECT * FROM ops.ingestion_run")
    assert (run["source"], run["endpoint"], run["status"]) == (
        "dismal",
        "indicators",
        "success",
    )
    assert run["rows_inserted"] == 6
    assert [
        "fred",
        "data",
        "TESTA",
        "--vintages",
        "all",
        "--format",
        "json",
    ] in fake.commands


def test_a_re_pull_adds_nothing(registry, fake):
    _load(registry, fake, series_codes=["TESTA"])
    before = _rows(registry, "TESTA")
    result = _load(registry, fake, series_codes=["TESTA"])
    one = _by(result)["TESTA"]
    assert one.new == 0 and one.rejected == 0 and one.mode == "incremental"
    assert one.request == "from 2010-04-09"
    assert _rows(registry, "TESTA") == before


def test_a_revision_and_a_withdrawal_are_new_rows_from_the_watermark(registry, fake):
    fake.vintages["TESTA"] = [r for r in HISTORY_A if r[1] < "2010-03-05"]
    fake.vintages["TESTA"] = [
        (o, s, END if o != "2009-03-01" and o != "2009-02-01" else e, v)
        for o, s, e, v in fake.vintages["TESTA"]
    ]
    fake.vintages["TESTA"][1] = ("2009-02-01", "2010-01-15", END, "11.0")
    fake.vintages["TESTA"][2] = ("2009-03-01", "2010-01-15", END, "12.0")
    _load(registry, fake, series_codes=["TESTA"])
    assert len(_rows(registry, "TESTA")) == 3
    fake.vintages["TESTA"] = list(HISTORY_A)
    result = _load(registry, fake, series_codes=["TESTA"])
    one = _by(result)["TESTA"]
    assert one.request == "from 2010-01-15"
    assert one.counts["alfred"] == 3 and one.counts["withdrawn"] == 1
    assert one.rejected == 0
    assert _rows(registry, "TESTA")[2] == (
        "2009-02-01", "2010-04-09", ".", None, "alfred", "2010-04-09",
    )  # fmt: skip


def test_a_changed_value_under_a_stored_key_is_quarantined_and_the_row_kept(
    registry, fake
):
    _load(registry, fake, series_codes=["TESTA"])
    before = _rows(registry, "TESTA")
    rewritten = list(HISTORY_A)
    rewritten[5] = ("2009-04-01", "2010-03-05", END, "13.1")
    rewritten.append(("2009-05-01", "2010-04-09", END, "14.0"))
    fake.vintages["TESTA"] = rewritten
    # The nightly read starts at the watermark, so FRED clips the rewritten
    # period to start there: it is compared with the value held current then.
    result = _load(registry, fake, series_codes=["TESTA"])
    one = _by(result)["TESTA"]
    assert one.rejected == 1 and one.new == 1
    rows = _rows(registry, "TESTA")
    assert [r for r in rows if r[0] == "2009-04-01"] == [
        r for r in before if r[0] == "2009-04-01"
    ]
    [flag] = _flags(registry, "indicator_rejected")
    assert flag["record_key"] == {
        "series_code": "TESTA",
        "obs_date": "2009-04-01",
        "realtime_start": "2010-04-09",
    }
    assert "current on 2010-04-09" in flag["detail"]["reason"]
    assert (
        flag["detail"]["stored_value_text"],
        flag["detail"]["received_value_text"],
    ) == (
        "13.0",
        "13.1",
    )
    assert flag["detail"]["landing_id"] is not None
    # The same conflict on the next night is the same open flag, not another.
    _load(registry, fake, series_codes=["TESTA"])
    assert len(_flags(registry, "indicator_rejected")) == 1


# -- refusals ---------------------------------------------------------------
@pytest.mark.parametrize(
    "change",
    [{"contract_version": 2}, {"contract": "dismal.fred.vintages_v9"}],
)
def test_an_unknown_contract_is_refused_before_anything_is_written(
    registry, fake, change
):
    fake.override["TESTA"] = {**docs.vintages("TESTA", HISTORY_A), **change}
    result = _load(registry, fake, series_codes=["TESTA", "TESTB"])
    assert "not one this fafnir reads" in (_by(result)["TESTA"].error or "") or (
        "names contract" in (_by(result)["TESTA"].error or "")
    )
    assert _rows(registry, "TESTA") == []
    assert (
        registry.fetchval(
            "SELECT count(*) FROM landing.economic_payload WHERE subject = 'TESTA' "
            "AND contract = 'dismal.fred.vintages'"
        )
        == 0
    )
    assert _by(result)["TESTB"].error is None and len(_rows(registry, "TESTB")) == 2


def test_a_document_breaking_its_schema_is_refused_before_landing(registry, fake):
    broken = docs.vintages("TESTA", HISTORY_A)
    del broken["chunks"]
    fake.override["TESTA"] = broken
    result = _load(registry, fake, series_codes=["TESTA"])
    assert "chunks" in _by(result)["TESTA"].error
    assert (
        registry.fetchval(
            "SELECT count(*) FROM landing.economic_payload WHERE contract = 'dismal.fred.vintages'"
        )
        == 0
    )


@pytest.mark.parametrize(
    "info, field",
    [
        ({"units": "Percent"}, "units"),
        ({"seasonal_adjustment": "Not Seasonally Adjusted"}, "seasonal_adjustment"),
        ({"frequency": "Quarterly"}, "frequency"),
    ],
)
def test_metadata_drift_is_refused_and_flagged(registry, fake, info, field):
    fake.info["TESTA"] = {"title": "Synthetic A", **info}
    result = _load(registry, fake, series_codes=["TESTA", "TESTB"])
    one = _by(result)["TESTA"]
    assert one.error and [r["field"] for r in one.refused] == [field]
    assert _rows(registry, "TESTA") == []
    [flag] = _flags(registry, "indicator_metadata_drift")
    assert flag["record_key"] == {"series_code": "TESTA", "field": field}
    assert flag["detail"]["refused"] is True
    assert len(_rows(registry, "TESTB")) == 2


def test_a_changed_title_is_flagged_and_the_series_still_loads(registry, fake):
    fake.info["TESTA"] = {"title": "Synthetic A, renamed"}
    result = _load(registry, fake, series_codes=["TESTA"])
    assert _by(result)["TESTA"].error is None
    assert len(_rows(registry, "TESTA")) == 6
    [flag] = _flags(registry, "indicator_metadata_drift")
    assert flag["record_key"] == {"series_code": "TESTA", "field": "title"}
    assert flag["detail"]["refused"] is False


def test_a_series_published_in_another_release_is_refused(registry, fake):
    fake.releases["TESTA"] = [
        (50, "Synthetic Release", "2000-01-01", "2020-12-31"),
        (51, "Another Release", "2021-01-01", END),
    ]
    result = _load(registry, fake, series_codes=["TESTA"])
    assert [r["field"] for r in _by(result)["TESTA"].refused] == ["release"]
    assert _rows(registry, "TESTA") == []


def test_a_registry_without_units_refuses_the_series_pointing_at_measure_lags(
    indicator_db, tmp_path, fake
):
    text = INVENTORY.replace('units = "Index"\n', "", 1)
    _sync(indicator_db, tmp_path, text)
    result = _load(indicator_db, fake, series_codes=["TESTA"])
    assert "measure-lags" in _by(result)["TESTA"].error
    assert _rows(indicator_db, "TESTA") == []


def test_naming_a_derived_or_unknown_series_is_refused(registry, fake):
    with pytest.raises(ValueError, match="derived"):
        _load(registry, fake, series_codes=["TESTD"])
    with pytest.raises(ValueError, match="not registered"):
        _load(registry, fake, series_codes=["NOPE"])
    assert registry.fetchval("SELECT count(*) FROM ops.ingestion_run") == 0


# -- isolation, dry run, restart ---------------------------------------------
def test_one_series_failing_leaves_the_others_and_its_watermark(registry, fake):
    _load(registry, fake, series_codes=["TESTB"])
    before = _rows(registry, "TESTB")
    fake.vintages["TESTA"] = list(HISTORY_A)
    fake.vintages["TESTB"] = HISTORY_B + [("2009-03-01", "2010-03-05", END, "2")]
    fake.fail["TESTB"] = (3, "synthetic: FRED said no")
    result = _load(registry, fake)
    by = _by(result)
    assert by["TESTB"].error and "synthetic" in by["TESTB"].error
    assert by["TESTA"].error is None and len(_rows(registry, "TESTA")) == 6
    assert _rows(registry, "TESTB") == before
    assert [s.code for s in result.failed] == ["TESTB"]
    run = registry.fetchone(
        "SELECT * FROM ops.ingestion_run ORDER BY ingestion_run_id DESC LIMIT 1"
    )
    assert run["params"]["failed_series"] == ["TESTB"]
    # Next night it continues from its own watermark, not the night's.
    del fake.fail["TESTB"]
    again = _by(_load(registry, fake, series_codes=["TESTB"]))["TESTB"]
    assert again.request == "from 2010-02-05" and again.new == 1


def test_a_failure_after_landing_rolls_back_the_landing_too(registry, fake):
    fake.bls["TESTBLS01"] = [("2026", "M01", "n/a")]
    result = _load(registry, fake, series_codes=["TESTL"])
    assert _by(result)["TESTL"].error
    assert (
        registry.fetchval(
            "SELECT count(*) FROM landing.economic_payload WHERE source = 'bls'"
        )
        == 0
    )


def test_a_dry_run_writes_nothing_not_even_a_run_row(registry, fake):
    before = _counts(registry)
    result = _load(registry, fake, dry_run=True)
    assert result.run_id is None
    assert _by(result)["TESTA"].new == 6
    assert _counts(registry) == before
    calendar = loader.load_release_calendar(
        registry,
        loader.Sources.from_path("dismal", fake).fred,
        start=date(2010, 1, 1),
        end=date(2010, 12, 31),
        dry_run=True,
        pause=0,
    )
    assert calendar.run_id is None
    assert _counts(registry) == before


def test_a_stopped_backfill_restarted_gives_the_rows_an_unbroken_one_does(
    registry, fake
):
    fake.fail["TESTB"] = (5, "synthetic: the network went away")
    stopped = _load(registry, fake, backfill=True, tier="core")
    assert [s.code for s in stopped.failed] == ["TESTB"]
    assert all(s.transient for s in stopped.failed)
    del fake.fail["TESTB"]
    _load(registry, fake, backfill=True, tier="core")
    restarted = {c: _rows(registry, c) for c in ("TESTA", "TESTB", "TESTL")}

    registry.execute(
        "TRUNCATE core.indicator_vintage, landing.economic_payload, "
        "ops.ingestion_run, ops.data_quality_flag CASCADE"
    )
    unbroken = _load(registry, fake, backfill=True, tier="core")
    assert not unbroken.failed
    assert {c: _rows(registry, c) for c in restarted} == restarted
    assert {s.code for s in unbroken.series} == {"TESTA", "TESTB", "TESTL"}
    run = registry.fetchone("SELECT endpoint FROM ops.ingestion_run")
    assert run["endpoint"] == "indicators-backfill"


# -- BLS and BEA --------------------------------------------------------------
def test_bls_and_bea_first_loads_are_dated_by_lag_rule_and_when_seen(registry, fake):
    result = _load(registry, fake, series_codes=["TESTL", "TESTE"])
    by = _by(result)
    assert by["TESTL"].skipped_periods == {"A": 1}
    assert by["TESTE"].skipped_periods == {"A": 1}
    assert _rows(registry, "TESTL") == [
        ("2026-01-01", "2026-12-07", "300.0", "300.0", "lag_rule", "2026-02-21"),
        ("2026-10-01", "2026-12-07", "310.0", "310.0", "lag_rule", "2026-11-21"),
        ("2026-11-01", "2026-12-07", "-", None, "observed", "2026-12-07"),
    ]
    assert _rows(registry, "TESTE") == [
        ("2026-01-01", "2026-12-07", "20,000.5", "20000.5", "lag_rule", "2026-05-05"),
        ("2026-04-01", "2026-12-07", "(NA)", None, "lag_rule", "2026-08-04"),
    ]
    assert ["bls", "data", "TESTBLS01", "--document", "--start", "1913-01", "--end",
            "2026-12", "--format", "json"] in fake.commands  # fmt: skip


def test_an_agency_revision_is_dated_by_the_release_calendar_since_the_last_load(
    registry, fake
):
    _load(registry, fake, series_codes=["TESTL"])
    # A release date of the series' release after the last load.
    release_id = registry.fetchval(
        "SELECT release_id FROM core.indicator_series WHERE code = 'TESTL'"
    )
    registry.execute(
        "INSERT INTO core.indicator_release_date (release_id, release_date) "
        "VALUES (%s, '2026-12-10')",
        (release_id,),
    )
    fake.bls["TESTBLS01"] = [
        ("2026", "M01", "300.0"),
        ("2026", "M10", "310.4"),
        ("2026", "M11", "311.0"),
    ]
    result = _load(registry, fake, series_codes=["TESTL"], seen_on=date(2026, 12, 11))
    assert _by(result)["TESTL"].request == "2024-01..2026-12"
    rows = [r for r in _rows(registry, "TESTL") if r[1] == "2026-12-10"]
    assert rows == [
        ("2026-10-01", "2026-12-10", "310.4", "310.4", "calendar", "2026-12-10"),
        ("2026-11-01", "2026-12-10", "311.0", "311.0", "calendar", "2026-12-10"),
    ]
    assert (
        registry.fetchval(
            "SELECT count(*) FROM core.indicator_vintage WHERE vintage_source = 'calendar' "
            "AND release_date_id IS NOT NULL AND available_at IS NOT NULL"
        )
        == 2
    )


# -- replay -------------------------------------------------------------------
def test_replaying_from_landing_gives_the_stored_rows(registry, fake):
    fake.vintages["TESTA"] = [
        ("2009-01-01", "2010-01-15", END, "10.0"),
        ("2009-02-01", "2010-01-15", END, "11.0"),
    ]
    _load(registry, fake, series_codes=["TESTA", "TESTL", "TESTE"])
    fake.vintages["TESTA"] = [
        ("2009-01-01", "2010-01-15", END, "10.0"),
        ("2009-02-01", "2010-01-15", "2010-04-08", "11.0"),
        ("2009-02-01", "2010-04-09", END, "."),
        ("2009-03-01", "2010-04-09", END, "12.0"),
    ]
    fake.bls["TESTBLS01"].append(("2026", "M12", "312.0"))
    _load(registry, fake, series_codes=["TESTA", "TESTL"], seen_on=date(2027, 1, 15))
    for code in ("TESTA", "TESTL", "TESTE"):
        replay = loader.replay_series(registry, code)
        assert replay.matches, replay.as_dict()
        assert replay.rebuilt == replay.stored > 0
    # A row no landed document holds is found.
    registry.execute(
        "INSERT INTO core.indicator_vintage (indicator_id, obs_date, period_end, "
        "realtime_start, value_text, value, vintage_source, available_on, landing_id) "
        "SELECT indicator_id, '2009-09-01', '2009-09-30', '2011-01-01', '1', 1, "
        "'alfred', '2011-01-01', (SELECT min(landing_id) FROM landing.economic_payload) "
        "FROM core.indicator_series WHERE code = 'TESTA'"
    )
    replay = loader.replay_series(registry, "TESTA")
    assert not replay.matches
    assert replay.missing == [
        {"obs_date": "2009-09-01", "realtime_start": "2011-01-01"}
    ]


# -- retirement ---------------------------------------------------------------
def test_a_retired_series_stops_loading_from_its_date(indicator_db, tmp_path, fake):
    text = samples.add_line(INVENTORY, "TESTB", "retired_from = 2026-06-01")
    _sync(indicator_db, tmp_path, text)
    result = _load(indicator_db, fake)
    assert "TESTB" not in {s.code for s in result.series}
    assert not any(c[:3] == ["fred", "data", "TESTB"] for c in fake.commands)
    named = _by(_load(indicator_db, fake, series_codes=["TESTB"]))["TESTB"]
    assert (
        named.skipped == "retired from 2026-06-01"
        and _rows(indicator_db, "TESTB") == []
    )
    # Before its retirement date it was active.
    earlier = _by(
        _load(indicator_db, fake, series_codes=["TESTB"], seen_on=date(2026, 5, 1))
    )
    assert earlier["TESTB"].skipped is None and len(_rows(indicator_db, "TESTB")) == 2


# -- the release calendar -----------------------------------------------------
def test_the_calendar_loads_an_explicit_range_and_dates_alfred_rows(registry, fake):
    fake.calendars[50] = ["2010-02-05", "2010-03-05", "2010-04-09", "2011-01-07"]
    fred = loader.Sources.from_path("dismal", fake).fred
    result = loader.load_release_calendar(
        registry, fred, start=date(2010, 1, 1), end=date(2010, 12, 31), pause=0
    )
    [one] = result.releases
    assert (one.release, one.dates, one.new) == ("50", 3, 3)
    assert ["fred", "releases", "calendar", "50", "--start", "2010-01-01", "--end",
            "2010-12-31", "--format", "json"] in fake.commands  # fmt: skip
    again = loader.load_release_calendar(
        registry, fred, start=date(2010, 1, 1), end=date(2010, 12, 31), pause=0
    )
    assert again.releases[0].new == 0
    assert registry.fetchval("SELECT count(*) FROM core.indicator_release_date") == 3
    assert (
        registry.fetchval(
            "SELECT count(*) FROM landing.economic_payload "
            "WHERE contract = 'dismal.fred.release_calendar' AND release_id IS NOT NULL"
        )
        == 2
    )
    _load(registry, fake, series_codes=["TESTA"])
    dated = registry.fetchall(
        "SELECT v.realtime_start, d.release_date FROM core.indicator_vintage v "
        "LEFT JOIN core.indicator_release_date d USING (release_date_id) "
        "WHERE v.vintage_source = 'alfred' ORDER BY 1"
    )
    assert all(r["release_date"] == r["realtime_start"] for r in dated)
    assert loader.replay_series(registry, "TESTA").matches
    with pytest.raises(ValueError, match="not a FRED release the registry knows"):
        loader.load_release_calendar(
            registry,
            fred,
            start=date(2010, 1, 1),
            end=date(2010, 2, 1),
            releases=["99"],
        )


# -- the commands -------------------------------------------------------------
@pytest.fixture()
def run(registry, fake, monkeypatch):
    """Invoke a command; every dismal client it makes answers from ``fake``."""
    from fafnir.sources.dismal import DismalCommand

    real = DismalCommand.__init__

    def init(self, dismal_path="dismal", *, runner=None, timeout=600.0):
        real(self, dismal_path, runner=fake, timeout=timeout)

    monkeypatch.setattr(DismalCommand, "__init__", init)
    monkeypatch.setattr(loader, "eastern_today", lambda: TODAY)

    def invoke(group, *args):
        return CliRunner().invoke(
            group,
            list(args),
            obj={
                "config": types.SimpleNamespace(dsn=registry.dsn, dismal_path="dismal")
            },
        )

    return invoke


def test_the_commands_load_report_and_replay(run, registry):
    result = run(
        cli.ingest, "indicators", "--series", "TESTA", "--dry-run", "--format", "json"
    )
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["dry_run"] is True and body["series"][0]["new"] == 6
    assert registry.fetchval("SELECT count(*) FROM ops.ingestion_run") == 0

    result = run(cli.indicators, "backfill", "--series", "TESTA,TESTL", "--pause", "0")
    assert result.exit_code == 0, result.output
    assert "TESTA" in result.output and "TESTL" in result.output
    # dismal --version says "dismal 0.2.1": the header names dismal once
    assert f"; dismal {docs.DISMAL_VERSION}." in result.output
    assert "dismal dismal" not in result.output

    result = run(cli.indicators, "replay", "--format", "json")
    assert result.exit_code == 0, result.output
    assert {s["code"]: s["matches"] for s in json.loads(result.output)["series"]} == {
        "TESTA": True,
        "TESTB": True,
        "TESTE": True,
        "TESTL": True,
    }

    result = run(
        cli.indicators, "calendar", "--start", "2010-01-01", "--end", "2010-12-31"
    )
    assert result.exit_code == 0, result.output
    assert "Synthetic Release" in result.output


def test_a_failed_series_exits_non_zero_and_a_backfill_needs_a_selection(run, fake):
    fake.fail["TESTB"] = (3, "synthetic: FRED said no")
    result = run(cli.ingest, "indicators", "--format", "json")
    assert result.exit_code == 1
    assert json.loads(result.output)["failed"] == ["TESTB"]
    fake.fail["TESTB"] = (5, "synthetic: the network went away")
    result = run(cli.ingest, "indicators", "--series", "TESTB")
    assert result.exit_code == 75
    result = run(cli.indicators, "backfill")
    assert result.exit_code == 2
