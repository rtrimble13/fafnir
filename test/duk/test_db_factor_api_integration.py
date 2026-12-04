"""The duk factor API's reads (roadmap M7) against a loaded store (needs
FAFNIR_TEST_DSN).

The rows are fu's own fixture runs, loaded by `fafnir factor load` into the test
database and a temporary store (test/duk/factor_support.py). What is tested is
what would hand a reader a silently wrong number: a superseded run's rows, a
transformed exposure computed by a rule the model does not declare, an imputed
value given a transformed value, a date before a factor is fully observed passed
off as complete, and a model resolved to the wrong version.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path
from test.duk import factor_support as fs

import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest

from duk.datasource import db as ds_db
from duk.datasource import factors as F
from duk.datasource.base import DataSourceError

pytestmark = pytest.mark.integration

STYLES = [
    "size",
    "nonlinear_size",
    "beta",
    "residual_volatility",
    "momentum",
    "short_term_reversal",
    "value",
    "earnings_yield",
    "growth",
    "leverage",
    "liquidity",
    "dividend_yield",
    "profitability",
    "investment",
]


def _file(run: str, dataset: str = "exposure"):
    name = {fs.RUN1: "run1", fs.RUN2: "run2", fs.RUN2B: "run2b"}[run]
    where = fs.FIXTURES / name / dataset
    return pq.read_table(next(where.rglob("*.parquet")))


def _sids(table) -> list[int]:
    return sorted(set(table.column("security_id").to_pylist()))


# -- the registry and model resolution ----------------------------------------------
def test_the_registry_lists_every_factor_in_position_order(factor_loaded):
    table, prov = ds_db.factor_models(dsn=factor_loaded["dsn"])
    rows = table.to_pylist()
    assert [r["position"] for r in rows] == list(range(17))
    assert rows[0]["factor_code"] == "market" and rows[0]["role"] == "market"
    assert [r["factor_code"] for r in rows if r["role"] == "style"] == STYLES
    assert {r["model_status"] for r in rows} == {"production"}
    assert prov["read"] == "factor_models" and prov["model"] is None
    assert any("first_observed_date is null" in n for n in prov["notes"])


def test_an_unknown_model_or_version_is_refused_with_the_nearest_names(factor_loaded):
    dsn = factor_loaded["dsn"]
    with pytest.raises(
        DataSourceError, match="unknown model 'us_equity_v2'.*us_equity_v1"
    ):
        ds_db.factor_returns(
            dsn=dsn,
            model="us_equity_v2",
            start_date="2020-06-01",
            end_date="2020-06-05",
        )
    with pytest.raises(DataSourceError, match="unknown version us_equity_v1@2.*@1"):
        ds_db.factor_models(dsn=dsn, model="us_equity_v1@2")
    with pytest.raises(DataSourceError, match="unknown model"):
        ds_db.factor_models(dsn=dsn, model="nope")


def test_without_a_production_version_a_read_names_one(factor_loaded):
    db, dsn = factor_loaded["db"], factor_loaded["dsn"]
    db.execute("UPDATE factor.model_def SET status = 'published'")
    with pytest.raises(DataSourceError, match="no model version is in production"):
        ds_db.factor_returns(dsn=dsn, start_date="2020-06-01", end_date="2020-06-05")
    with pytest.raises(DataSourceError, match="has no production version.*@1"):
        ds_db.factor_returns(
            dsn=dsn,
            model="us_equity_v1",
            start_date="2020-06-01",
            end_date="2020-06-05",
        )
    _, prov = ds_db.factor_returns(
        dsn=dsn,
        model="us_equity_v1@1",
        start_date="2020-06-01",
        end_date="2020-06-05",
    )
    assert prov["production"] is False
    assert prov["notes"][0] == (
        "model us_equity_v1@1 is published, not a production version"
    )


# -- exposures --------------------------------------------------------------------
def test_each_session_is_read_from_its_current_run_only(factor_loaded):
    dsn, db = factor_loaded["dsn"], factor_loaded["db"]
    # Even with run2's superseded file marked current again, as a partly superseded
    # older file is, a read takes each session's rows from the run current for it.
    db.execute("UPDATE factor.partition SET is_current = true")
    sids = _sids(_file(fs.RUN1))[:5]
    table, prov = ds_db.factor_exposures(
        dsn=dsn, security_ids=sids, start_date="2020-05-15", end_date="2020-06-16"
    )
    by_date = {}
    for d, r in zip(
        table.column("date").to_pylist(), table.column("run_id").to_pylist()
    ):
        by_date.setdefault(d, set()).add(r)
    assert all(len(v) == 1 for v in by_date.values())
    assert {next(iter(v)) for d, v in by_date.items() if d <= dt.date(2020, 6, 5)} == {
        fs.RUN1
    }
    assert {next(iter(v)) for d, v in by_date.items() if d >= dt.date(2020, 6, 8)} == {
        fs.RUN2B
    }
    assert prov["run_ids"] == sorted([fs.RUN1, fs.RUN2B])
    assert set(table.column("security_id").to_pylist()) <= set(sids)


def test_a_cross_section_is_every_row_of_the_current_run_that_day(factor_loaded):
    day = dt.date(2020, 6, 10)
    table, prov = ds_db.factor_exposures(dsn=factor_loaded["dsn"], date=day)
    raw = _file(fs.RUN2B)
    expect = raw.filter(pc.equal(raw.column("date"), day))
    assert table.num_rows == expect.num_rows > 0
    assert set(table.column("date").to_pylist()) == {day}
    assert prov["start_date"] == prov["end_date"] == day.isoformat()
    names = table.column_names
    assert names[:9] == [
        "security_id",
        "date",
        "run_id",
        "in_estu",
        "covered",
        "industry_code",
        "industry_carried_back",
        "imputed",
        STYLES[0],
    ] or names[:8] == [
        "security_id",
        "date",
        "run_id",
        "in_estu",
        "covered",
        "industry_code",
        "industry_carried_back",
        "imputed",
    ]
    for style in STYLES:
        assert names.index(f"{style}__transformed") == names.index(style) + 1
        assert names.index(f"{style}__imputed") == names.index(style) + 2
    # Contract version 1 files carry no market cap, and the read needs none.
    assert "market_cap" not in names


def _imputed_rows(table, style):
    return [i for i, v in enumerate(table.column(f"{style}__imputed").to_pylist()) if v]


def test_a_version_1_model_serves_its_stored_styles_and_says_the_rest_are_not(
    factor_loaded,
):
    sids = _sids(_file(fs.RUN1))
    table, prov = ds_db.factor_exposures(
        dsn=factor_loaded["dsn"],
        security_ids=sids,
        start_date="2020-05-15",
        end_date="2020-06-05",
    )
    raw = _file(fs.RUN1).sort_by([("security_id", "ascending"), ("date", "ascending")])
    assert table.num_rows == raw.num_rows
    for style in ("nonlinear_size", "residual_volatility"):
        got = table.column(f"{style}__transformed").to_pylist()
        stored = raw.column(f"{style}__transformed").to_pylist()
        imputed = set(_imputed_rows(table, style))
        for i, (g, s) in enumerate(zip(got, stored)):
            if i in imputed or s is None:
                assert g is None
            else:
                assert math.isclose(g, s, rel_tol=1e-6)
    for style in ("size", "beta", "growth"):
        assert table.column(f"{style}__transformed").null_count == table.num_rows
    assert prov["transformed_rule"]["nonlinear_size"] == "stored"
    assert prov["transformed_rule"]["beta"] is None
    assert any("declares no transformed-value rule" in n for n in prov["notes"])


def test_the_imputed_bits_are_the_styles_in_position_order(factor_loaded):
    sids = _sids(_file(fs.RUN1))
    table, _ = ds_db.factor_exposures(
        dsn=factor_loaded["dsn"],
        security_ids=sids,
        start_date="2020-05-15",
        end_date="2020-06-05",
    )
    masks = table.column("imputed").to_pylist()
    assert any(masks), "the fixture has imputed values"
    for i, style in enumerate(STYLES):
        flags = table.column(f"{style}__imputed").to_pylist()
        assert flags == [bool(m & (1 << i)) for m in masks]


def test_a_date_before_a_factors_first_observed_date_says_so(factor_loaded):
    factor_loaded["db"].execute(
        "UPDATE factor.factor_def SET first_observed_date = '2020-06-01' "
        "WHERE code = 'growth'"
    )
    _, prov = ds_db.factor_exposures(dsn=factor_loaded["dsn"], date="2020-05-20")
    assert (
        "growth: first fully observed on 2020-06-01; on earlier dates its exposures "
        "are partly imputed"
    ) in prov["notes"]
    _, later = ds_db.factor_exposures(dsn=factor_loaded["dsn"], date="2020-06-10")
    assert not any(n.startswith("growth:") for n in later["notes"])
    assert any(
        "no first fully observed date is recorded for size" in n for n in later["notes"]
    )


def test_raw_descriptors_are_read_from_the_current_run_without_a_model(factor_loaded):
    factor_loaded["db"].execute("UPDATE factor.model_def SET status = 'published'")
    table, prov = ds_db.factor_exposures(
        dsn=factor_loaded["dsn"], date="2020-06-10", raw=True
    )
    assert prov["model"] is None and prov["dataset"] == "descriptor"
    assert set(table.column("run_id").to_pylist()) == {fs.RUN2B}
    assert {"log_cap", "knowledge_date", "estimated_fundamentals"} <= set(
        table.column_names
    )


def test_specific_returns_and_risk(factor_loaded):
    sids = _sids(_file(fs.RUN2B))[:3]
    table, prov = ds_db.factor_specific(
        dsn=factor_loaded["dsn"],
        security_ids=sids,
        start_date="2020-06-08",
        end_date="2020-06-16",
    )
    assert table.column_names == list(F._SPECIFIC_COLUMNS)
    assert set(table.column("run_id").to_pylist()) == {fs.RUN2B}
    assert prov["run_ids"] == [fs.RUN2B]


def test_a_missing_store_file_is_an_error_not_an_empty_answer(factor_loaded):
    for path in Path(factor_loaded["store"].root).rglob("exposure/**/*.parquet"):
        path.unlink()
    with pytest.raises(DataSourceError, match="registered but not in the store"):
        ds_db.factor_exposures(dsn=factor_loaded["dsn"], date="2020-06-10")


# -- the declared rule ----------------------------------------------------------------
@pytest.fixture()
def declared(factor_calendar, migrated_dsn, tmp_path, monkeypatch):
    """run1 loaded under a model whose configuration declares every style's rule."""
    rule = {s: "recovered" for s in STYLES}
    rule.update(size="equal", nonlinear_size="stored", residual_volatility="stored")
    artifact = {
        "transformed_rule": rule,
        "transformed_stored_for": ["nonlinear_size", "residual_volatility"],
        "transformed_recovered_from": [
            "diagnostic:exposure/restandardize_shift",
            "diagnostic:exposure/restandardize_scale",
        ],
    }
    doc = fs.registry_doc("draft", artifact=artifact)
    fs.sync(factor_calendar, doc)
    art = tmp_path / "run1"
    import shutil

    shutil.copytree(fs.FIXTURES / "run1", art)
    manifest = json.loads((art / "manifest.json").read_text())
    manifest["model"]["config_hash"] = doc["models"][0]["config_hash"]
    (art / "manifest.json").write_text(json.dumps(manifest))
    from fafnir.factor.store import Store
    from fafnir.ingest import factors as loader

    root = tmp_path / "store"
    result = loader.load_artifact(migrated_dsn, Store(root), art)
    assert result.exit_code == 0, result.message
    fs.sync(factor_calendar, fs.registry_doc("published", artifact=artifact))
    factor_calendar.execute("UPDATE factor.model_def SET status = 'production'")
    monkeypatch.setenv(F.STORE_ENV, str(root))
    return {"dsn": migrated_dsn}


def test_each_declared_rule_is_applied_exactly(declared):
    raw = _file(fs.RUN1).sort_by([("security_id", "ascending"), ("date", "ascending")])
    table, prov = ds_db.factor_exposures(
        dsn=declared["dsn"],
        security_ids=_sids(raw),
        start_date="2020-05-15",
        end_date="2020-06-05",
    )
    assert prov["transformed_rule"]["size"] == "equal"
    assert not any("declares no transformed-value rule" in n for n in prov["notes"])
    diag = pq.read_table(fs.FIXTURES / "run1" / "diagnostic.parquet").to_pylist()
    constants = {
        (r["date"], r["name"], r["factor_code"]): r["value"]
        for r in diag
        if r["name"] in F.RESTANDARDIZE
    }
    dates = table.column("date").to_pylist()
    for style in STYLES:
        final = table.column(style).to_pylist()
        got = table.column(f"{style}__transformed").to_pylist()
        imputed = table.column(f"{style}__imputed").to_pylist()
        stored = (
            raw.column(f"{style}__transformed").to_pylist()
            if f"{style}__transformed" in raw.column_names
            else None
        )
        for i, (f, g, imp) in enumerate(zip(final, got, imputed)):
            if imp or f is None:
                assert g is None, (style, i)
            elif style == "size":
                assert g == f
            elif stored is not None:
                assert math.isclose(g, stored[i], rel_tol=1e-6)
            else:
                d = dates[i]
                want = (
                    f * constants[(d, "restandardize_scale", style)]
                    + constants[(d, "restandardize_shift", style)]
                )
                assert math.isclose(g, want, rel_tol=1e-12), (style, d)


# -- returns, covariance, indices, runs, diagnostics ----------------------------------
def test_factor_returns_come_from_the_current_run_and_compound(factor_loaded):
    table, prov = ds_db.factor_returns(
        dsn=factor_loaded["dsn"],
        start_date="2020-06-01",
        end_date="2020-06-16",
        factors=["size", "beta"],
        cumulative=True,
    )
    rows = table.to_pylist()
    assert {r["factor_code"] for r in rows} == {"size", "beta"}
    assert {r["run_id"] for r in rows if r["trade_date"] >= dt.date(2020, 6, 8)} == {
        fs.RUN2B
    }
    level = 1.0
    for r in (r for r in rows if r["factor_code"] == "size"):
        level *= 1 + r["factor_return"]
        assert math.isclose(r["cumulative_return"], level - 1, rel_tol=1e-12)
    assert prov["run_ids"] == sorted([fs.RUN1, fs.RUN2B])
    with pytest.raises(DataSourceError, match="no factor 'sise'.*size"):
        ds_db.factor_returns(
            dsn=factor_loaded["dsn"],
            start_date="2020-06-01",
            end_date="2020-06-16",
            factors=["sise"],
        )


def test_the_covariance_is_labelled_symmetric_and_the_latest_on_or_before(
    factor_loaded,
):
    table, prov = ds_db.factor_covariance(dsn=factor_loaded["dsn"], date="2020-12-31")
    codes = table.column("factor").to_pylist()
    assert codes[0] == "market" and len(codes) == 17
    assert table.column_names == ["factor", *codes]
    m = [[table.column(c)[i].as_py() for c in codes] for i in range(len(codes))]
    assert all(m[i][j] == m[j][i] for i in range(17) for j in range(17))
    assert prov["as_of"] <= "2020-06-16" and prov["notes"]
    corr, _ = ds_db.factor_covariance(
        dsn=factor_loaded["dsn"], date="2020-12-31", correlation=True
    )
    for i, code in enumerate(codes):
        value = corr.column(code)[i].as_py()
        assert value is None or math.isclose(value, 1.0, rel_tol=1e-12)
    with pytest.raises(DataSourceError, match="no factor covariance"):
        ds_db.factor_covariance(dsn=factor_loaded["dsn"], date="2019-01-02")


def test_index_levels_follow_their_returns(factor_loaded):
    table, _ = ds_db.factor_indices(
        dsn=factor_loaded["dsn"],
        start_date="2020-05-15",
        end_date="2020-06-16",
        factors=["momentum"],
    )
    rows = table.to_pylist()
    assert rows and {r["method"] for r in rows} == {"pure_factor"}
    for prev, cur in zip(rows, rows[1:]):
        assert math.isclose(
            cur["level"], prev["level"] * (1 + cur["index_return"]), rel_tol=1e-9
        )


def test_runs_list_the_superseded_one_as_such(factor_loaded):
    table, prov = ds_db.factor_runs(dsn=factor_loaded["dsn"])
    status = dict(
        zip(table.column("run_id").to_pylist(), table.column("status").to_pylist())
    )
    assert status == {fs.RUN1: "promoted", fs.RUN2: "superseded", fs.RUN2B: "promoted"}
    assert any("factor.run.inputs" in n for n in prov["notes"])


def test_diagnostics_by_date_and_by_run(factor_loaded):
    table, prov = ds_db.factor_diagnostics(dsn=factor_loaded["dsn"], date="2020-06-10")
    runs = set(table.column("run_id").to_pylist())
    assert runs == {fs.RUN2B}
    days = set(table.column("trade_date").to_pylist())
    assert days <= {dt.date(2020, 6, 10), None}
    assert table.column("breached").null_count == 0
    old, prov_old = ds_db.factor_diagnostics(dsn=factor_loaded["dsn"], run_id=fs.RUN2)
    assert set(old.column("run_id").to_pylist()) == {fs.RUN2}
    assert f"run {fs.RUN2} is superseded" in prov_old["notes"]
    with pytest.raises(DataSourceError, match="a date or a run id"):
        ds_db.factor_diagnostics(dsn=factor_loaded["dsn"])
