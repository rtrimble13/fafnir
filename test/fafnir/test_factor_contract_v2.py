"""Manifest contract version 2 (ADR 0026, amendment 2026-12-03; ADR 0030).

Version 2 adds a ``market_cap`` column to the exposure file, so the loader checks
the cap-weighted half of ``factor_standardization``, and makes the model's
configuration name every style's transformed-value rule
(``config.artifact.transformed_rule``), so a recovered style that lost its
diagnostics is refused. Version 1 is retired (amendment 2026-12-04): the loader
refuses it.

The unit tests build a small run by hand. The integration tests load fu's own
version 2 artifacts (fu 0.6.0; fixtures README), and variants of run1 that break
one version 2 rule each.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import shutil
from pathlib import Path

# The loader tests' fixtures: the emptied factor schema with 2020's NYSE sessions,
# the store, and the load call.
from test.fafnir.test_factor_load import fdb, load, store  # noqa: F401

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from fafnir.db import repository as repo
from fafnir.factor import artifact as fa
from fafnir.factor import checks as fc
from fafnir.factor import registry as fr

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "factor"


# -- the cap-weighted mean, on a run built by hand -----------------------------------
def _standardized(rng, cap: np.ndarray) -> np.ndarray:
    """Values with a cap-weighted mean of 0 and an equal-weighted sd of 1."""
    x = rng.normal(size=cap.size)
    x = x - np.average(x, weights=cap)
    return x / np.std(x)


def _run(with_cap: bool = True) -> fc.RunData:
    rng = np.random.default_rng(7)
    rows = []
    days = [dt.date(2024, 1, d) for d in (2, 3, 4)]
    for day in days:
        cap = rng.lognormal(20, 1.5, size=30)
        a, b = _standardized(rng, cap), _standardized(rng, cap)
        for i in range(30):
            rows.append(
                {
                    "security_id": i + 1,
                    "date": day,
                    "in_estu": True,
                    "market_cap": cap[i],
                    "alpha": a[i],
                    "beta": b[i],
                }
            )
    frame = pd.DataFrame(rows)
    if not with_cap:
        frame = frame.drop(columns=["market_cap"])
    return fc.RunData(
        run_id="r", sessions=days, styles=["alpha", "beta"], exposure=frame
    )


def test_a_standardized_run_passes_both_halves():
    assert fc.check_standardization(_run()) == []


def test_the_cap_weighted_mean_trips_on_a_shifted_style():
    run = _run()
    day = run.sessions[1]
    e = run.exposure
    e.loc[e["date"] == day, "beta"] += 0.01  # the sd is unchanged by a shift
    found = fc.check_standardization(run)
    assert [(c.key["date"], c.key["factor"], c.key.get("moment")) for c in found] == [
        (str(day), "beta", "cap_weighted_mean")
    ]
    assert found[0].detail["cap_weighted_mean"] == pytest.approx(0.01, rel=1e-6)


def test_an_estu_row_without_a_cap_is_an_error_and_its_day_is_not_judged():
    run = _run()
    day = run.sessions[0]
    e = run.exposure
    e.loc[(e["date"] == day) & (e["security_id"] == 3), "market_cap"] = np.nan
    e.loc[e["date"] == day, "alpha"] += 0.5  # would trip the mean if judged
    found = fc.check_standardization(run)
    assert [(c.key["date"], c.key["factor"]) for c in found] == [
        (str(day), "market_cap")
    ]
    assert found[0].detail["rows_without_market_cap"] == 1


def test_an_exposure_file_without_market_cap_is_an_error():
    run = _run(with_cap=False)
    found = fc.check_standardization(run)
    assert [(c.check, c.severity, c.key["factor"]) for c in found] == [
        ("factor_standardization", "error", "market_cap")
    ]
    assert "factor_standardization" not in fc.not_checked()


# -- the loader's version 2 rules --------------------------------------------------
def _registry_doc(rule) -> dict:
    """fu's fixture registry with ``rule`` as the model's transformed_rule (None:
    no rule at all), rehashed."""
    doc = json.loads((FIXTURES / "registry.json").read_text("utf-8"))
    model = doc["models"][0]
    if rule is None:
        model["config"]["artifact"].pop("transformed_rule", None)
    else:
        model["config"]["artifact"]["transformed_rule"] = rule
    try:
        fr.load_registry(json.dumps(doc))
    except fr.RegistryRefused as exc:
        model["config_hash"] = re.search(r"hashes to ([0-9a-f]{64})", str(exc)).group(1)
    fr.load_registry(json.dumps(doc))
    return doc


def _fixture_rule() -> dict:
    """The rule fu's fixture model declares: two stored, Size equal, the rest
    recovered from the run's restandardize_* diagnostics."""
    doc = json.loads((FIXTURES / "registry.json").read_text("utf-8"))
    return dict(doc["models"][0]["config"]["artifact"]["transformed_rule"])


def _sync_doc(db, doc) -> None:
    parsed = fr.load_registry(json.dumps(doc))
    with db.transaction():
        repo.lock_factor_registry(db)
        plan = fr.plan_sync(parsed, repo.factor_registry_state(db))
        assert not plan.refusals
        repo.apply_factor_registry_sync(db, plan)


_KEEP = object()


def _variant(tmp_path: Path, doc: dict, cap=_KEEP, rule_rows=True) -> Path:
    """fu's run1 (version 2) naming ``doc``'s model, with one thing changed:
    ``cap`` a number sets every exposure row's ``market_cap`` to it, None drops the
    column; ``rule_rows`` False drops the beta style's restandardize_* rows."""
    art = tmp_path / "artifacts" / "run1"
    shutil.copytree(FIXTURES / "run1", art)
    manifest = json.loads((art / "manifest.json").read_text())
    manifest["model"]["config_hash"] = doc["models"][0]["config_hash"]
    for out in manifest["outputs"]:
        path = art / out["path"]
        if out["dataset"] == "exposure" and cap is not _KEEP:
            table = pq.read_table(path)
            table = table.drop_columns(["market_cap"])
            if cap is not None:
                table = table.append_column(
                    "market_cap", pa.array([cap] * table.num_rows, pa.float64())
                )
            pq.write_table(table, path, compression="zstd")
        elif out["dataset"] == "diagnostic" and not rule_rows:
            table = pq.read_table(path)
            frame = table.to_pandas()
            drop = frame["name"].str.startswith("restandardize_") & (
                frame["factor_code"] == "beta"
            )
            pq.write_table(
                pa.Table.from_pandas(frame[~drop], preserve_index=False).cast(
                    table.schema
                ),
                path,
                compression="zstd",
            )
        else:
            continue
        written = pq.read_table(path)
        out["sha256"] = fa.sha256_file(path)
        out["row_count"] = written.num_rows
        out["columns"] = [{"name": f.name, "type": str(f.type)} for f in written.schema]
    (art / "manifest.json").write_text(json.dumps(manifest))
    return art


@pytest.mark.integration
class TestTheLoaderReadsVersion2:
    @pytest.fixture(autouse=True)
    def _db(self, fdb, load, tmp_path):  # noqa: F811 -- the imported fixtures
        self.fdb, self.load, self.tmp = fdb, load, tmp_path

    def test_fus_version_2_run_loads_with_the_cap_weighted_mean_judged(self):
        _sync_doc(self.fdb, json.loads((FIXTURES / "registry.json").read_text()))
        result = self.load("run1")
        assert (result.status, result.exit_code) == ("loaded", 0), result.message
        assert result.conditions == []
        assert "factor_standardization" not in result.not_checked

    def test_a_version_1_manifest_is_refused_naming_version_2(self):
        doc = json.loads((FIXTURES / "registry.json").read_text())
        _sync_doc(self.fdb, doc)
        art = _variant(self.tmp, doc)
        manifest = json.loads((art / "manifest.json").read_text())
        manifest["contract_version"] = 1
        (art / "manifest.json").write_text(json.dumps(manifest))
        result = self.load(art)
        assert (result.status, result.exit_code) == ("invalid", 3)
        assert "contract_version 1 is retired" in result.message
        assert fa.FU_WRITES_V2 in result.message

    def test_a_run_whose_caps_do_not_weight_its_exposures_to_zero_is_refused(self):
        doc = _registry_doc(_fixture_rule())
        _sync_doc(self.fdb, doc)
        result = self.load(_variant(self.tmp, doc, cap=1.0))
        # Equal caps make the cap-weighted mean the equal-weighted one, which fu's
        # standardization does not set to zero.
        assert (result.status, result.exit_code) == ("dq_failed", 4), result.message
        moments = {
            c["key"].get("moment")
            for c in result.conditions
            if c["check"] == "factor_standardization"
        }
        assert moments == {"cap_weighted_mean"}
        assert "factor_standardization" not in result.not_checked

    def test_version_2_needs_the_market_cap_column(self):
        doc = _registry_doc(_fixture_rule())
        _sync_doc(self.fdb, doc)
        result = self.load(_variant(self.tmp, doc, cap=None))
        assert (result.status, result.exit_code) == ("invalid", 3)
        assert "market_cap" in result.message

    def test_version_2_needs_a_rule_for_every_style(self):
        no_rule = _registry_doc(None)
        _sync_doc(self.fdb, no_rule)
        result = self.load(_variant(self.tmp, no_rule))
        assert result.exit_code == 3 and "transformed_rule" in result.message

    def test_a_rule_that_disagrees_with_the_stored_columns_is_refused(self):
        rule = _fixture_rule()
        rule["nonlinear_size"] = "recovered"
        doc = _registry_doc(rule)
        _sync_doc(self.fdb, doc)
        result = self.load(_variant(self.tmp, doc))
        assert result.exit_code == 3 and "transformed_stored_for" in result.message

    def test_a_recovered_style_without_its_diagnostics_is_refused(self):
        doc = _registry_doc(_fixture_rule())
        _sync_doc(self.fdb, doc)
        result = self.load(_variant(self.tmp, doc, rule_rows=False))
        assert result.exit_code == 3
        assert "restandardize" in result.message and "beta" in result.message


# -- fu's diagnostics (its M8): undated rows and the fu_diagnostics input ------------
@pytest.mark.integration
def test_fus_diagnostic_rows_and_their_configuration_load_as_written(
    fdb, load, tmp_path  # noqa: F811 -- the imported fixtures
):
    """fu's M8 writes whole-run statistics with no date, model-wide ones with no
    factor, an undefined value as null (never NaN), ``breached`` always, and for a
    bias statistic its band's half-width as ``threshold``; and records its
    diagnostics configuration as a ``fu_diagnostics`` input shaped like
    ``fu_state``. fu's run1 carries both; two rows are added for the null value and
    the bias band, which this run happens not to have."""
    from test.fafnir.test_factor_load import RUN1, _rewrite, _sync

    _sync(fdb)
    art = tmp_path / "artifacts" / "run1"
    shutil.copytree(FIXTURES / "run1", art)
    diag = pq.read_table(art / "diagnostic.parquet").to_pandas()
    extra = pd.DataFrame(
        [
            # Whole-run, model-wide, undefined.
            {
                "date": None,
                "scope": "return",
                "name": "share_abs_t_over_2_test",
                "factor_code": None,
                "value": None,
                "threshold": None,
                "breached": False,
            },
            # Whole-run bias statistic for one factor, its band's half-width.
            {
                "date": None,
                "scope": "risk",
                "name": "bias_statistic_test",
                "factor_code": "size",
                "value": 1.12,
                "threshold": 0.31,
                "breached": False,
            },
        ]
    )
    table = pa.Table.from_pandas(
        pd.concat([diag, extra], ignore_index=True), preserve_index=False
    ).cast(pq.read_schema(art / "diagnostic.parquet"))
    _rewrite(art, "diagnostic.parquet", table)
    manifest = json.loads((art / "manifest.json").read_text())
    (written,) = [b for b in manifest["inputs"] if b["read"] == "fu_diagnostics"]
    configuration = written["sources"][0]["configuration"]
    undated = int(diag["date"].isna().sum())
    assert undated > 0  # fu's own whole-run rows, besides the two added here

    result = load(art)
    assert (result.status, result.exit_code) == ("loaded", 0), result.message
    rows = fdb.fetchall(
        "SELECT d.name, d.trade_date, f.code, d.value, d.threshold, d.breached "
        "FROM factor.diagnostic d LEFT JOIN factor.factor_def f USING (factor_id) "
        "WHERE d.run_id = %s AND d.trade_date IS NULL ORDER BY d.name",
        (RUN1,),
    )
    assert len(rows) == undated + 2
    found = {(r["name"], r["code"]): tuple(r.values()) for r in rows}
    assert found[("bias_statistic_test", "size")] == (
        "bias_statistic_test",
        None,
        "size",
        1.12,
        0.31,
        False,
    )
    assert found[("share_abs_t_over_2_test", None)] == (
        "share_abs_t_over_2_test",
        None,
        None,
        None,
        None,
        False,
    )
    inputs = fdb.fetchval("SELECT inputs FROM factor.run WHERE run_id = %s", (RUN1,))
    (block,) = [b for b in inputs if b["read"] == "fu_diagnostics"]
    assert block["sources"][0]["configuration"] == configuration
