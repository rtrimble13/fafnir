"""`fafnir forecast load` of norn score's runs, and `fafnir forecast status`'s pending
count (VM-A8, fafnir#363; ADR 0039 and its amendment of 2026-12-16, ADR 0040 §7-§8).

Integration tests (need FAFNIR_TEST_DSN). The artifacts are norn's own: `norn score`
over the fixture run golden_vol.1, and the rescoring after fu's delisting return for
security 1006 arrived (test/fixtures/forecast/README.md). What is tested is what
would leave the warehouse silently wrong: a pending target lost or read as scored, a
resolved one left pending, a score run that displaces the forecasts it scored, an
accuracy row that an older run overwrites, a score run whose scored runs are not the
ones loaded.
"""

from __future__ import annotations

import datetime as dt
import json
from test.duk import factor_support as fs
from test.duk.factor_support import factor_calendar, factor_loaded  # noqa: F401
from test.fafnir import forecast_artifact_fixture as F
from test.fafnir.test_forecast_load import _sync, fdb, invoke, load, store  # noqa: F401
from test.fafnir.test_forecast_small_tables import CMA, _sync_cma

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest

from fafnir import cli
from fafnir.forecast.artifact import sha256_file
from fafnir.ingest import forecasts as loader

pytestmark = pytest.mark.integration

TARGETS_RUN = "e368bcdb-3677-5f82-93d4-881007e49d31"
ACCURACY_RUN = "aa0a2986-91d7-5a52-80b3-0ed8198660e5"
RESCORE_TARGETS_RUN = "280f743c-081c-52d3-aea9-f4aad75bf336"
RESCORE_ACCURACY_RUN = "cc9f2162-9a59-52d5-9a21-de1cc7e1c6f7"
DELISTED = 1006  # last bar 2024-08-30 in norn's golden fixture
CLOSED_FUND = 1043  # an ETF that closes in norn's golden fixture


def _loaded(result, status: str = "loaded") -> None:
    assert (result.status, result.exit_code) == (status, 0), result.message


@pytest.fixture()
def scored(fdb, load):  # noqa: F811
    """The model run and norn score's two runs of it loaded."""
    _sync(fdb)
    _loaded(load("golden_vol.1"))
    targets = load(F.SCORE_TARGETS)
    accuracy = load(F.SCORE_ACCURACY)
    _loaded(targets)
    _loaded(accuracy)
    return {"db": fdb, "targets": targets, "accuracy": accuracy}


def _snapshot(db) -> dict:
    return {
        t: db.fetchval(f"SELECT count(*) FROM {t}")
        for t in (
            "forecast.run",
            "forecast.designated_run",
            "forecast.partition",
            "forecast.pending_target",
            "forecast.aggregate_target",
            "forecast.accuracy",
            "forecast.diagnostic",
        )
    }


def _latest_targets(db, store, security_id: int) -> dict:  # noqa: F811
    """The security's targets as a reader keeps them: every current file, the
    latest-loaded row per key (ADR 0040 §8; duk forecast's read is VM-A9)."""
    files = db.fetchall("""
        SELECT p.path FROM forecast.partition p JOIN forecast.run r USING (run_id)
         WHERE p.dataset = 'security_target' AND p.is_current
         ORDER BY r.loaded_at, r.run_id
        """)
    rows: dict = {}
    for f in files:
        table = pq.read_table(store.root / f["path"])
        table = table.filter(pc.equal(table.column("security_id"), security_id))
        for r in table.to_pylist():
            rows[(r["origin_date"], r["horizon_sessions"])] = r
    return rows


def test_a_score_run_loads_beside_the_run_it_scored(scored, load, store):  # noqa: F811
    db = scored["db"]
    targets, accuracy = scored["targets"], scored["accuracy"]
    assert targets.purpose == accuracy.purpose == "score"
    assert targets.scoring["pending_registered"] == 59
    assert targets.scoring["pending_resolved"] == 0
    assert accuracy.scoring["accuracy"] == {"inserted": 1400, "replaced": 0, "kept": 0}
    assert accuracy.scoring["diagnostic"] == 126 and accuracy.scoring["breached"] == 1

    # Designated for no origin, and the compute run is still the designated one.
    designated = db.fetchall(
        "SELECT DISTINCT run_id::text AS run_id FROM forecast.designated_run"
    )
    assert designated == [{"run_id": F.MODEL_RUN}]
    status = {
        r["run_id"]: r["status"]
        for r in db.fetchall("SELECT run_id::text AS run_id, status FROM forecast.run")
    }
    assert status == {F.MODEL_RUN: "promoted", TARGETS_RUN: "promoted",
                      ACCURACY_RUN: "promoted"}  # fmt: skip

    # The targets are in the store, current; the register holds the pending ones.
    (part,) = db.fetchall(
        "SELECT path, is_current, model_id FROM forecast.partition "
        "WHERE run_id = %s",
        (TARGETS_RUN,),
    )
    assert part["is_current"] and part["model_id"] is None
    assert (store.root / part["path"]).is_file()
    pending = db.fetchall(
        "SELECT DISTINCT security_id, delisting_date, reason, run_id::text AS run_id "
        "FROM forecast.pending_target WHERE resolved_run_id IS NULL"
    )
    assert pending == [
        {
            "security_id": DELISTED,
            "delisting_date": dt.date(2024, 8, 30),
            "reason": "delisting_return_not_loaded",
            "run_id": TARGETS_RUN,
        }
    ]

    # A fund that closes (1043) gets zero after its last bar: never pending.
    fund = _latest_targets(db, store, CLOSED_FUND)
    assert fund and not any(r["pending"] for r in fund.values())
    assert fund[(dt.date(2024, 9, 30), 63)]["realized_log_return"] == 0.0

    # Accuracy rows are the model's, with their pending counts; a breach is data.
    row = db.fetchone(
        """
        SELECT count(*) AS n, sum(n_pending) AS pending,
               count(DISTINCT model_id) AS models, min(computed_at) AS at
          FROM forecast.accuracy WHERE run_id = %s
        """,
        (ACCURACY_RUN,),
    )
    assert (row["n"], row["pending"], row["models"]) == (1400, 4596, 1)
    finished = json.loads((F.FIXTURES / F.SCORE_ACCURACY / "manifest.json").read_text())
    assert row["at"] == loader._ts(finished["finished_at"])
    breach = db.fetchone(
        "SELECT series_code, name, value, threshold FROM mart.v_forecast_diagnostic "
        "WHERE breached"
    )
    assert breach["series_code"] == "sec_vol_ewma"
    assert breach["name"] == "kupiec_p_99_h1_backfilled"
    assert breach["value"] < breach["threshold"] == 0.01

    # A second load of either changes nothing.
    before = _snapshot(db)
    _loaded(load(F.SCORE_TARGETS), "already_loaded")
    _loaded(load(F.SCORE_ACCURACY), "already_loaded")
    assert _snapshot(db) == before


def test_the_rescoring_resolves_the_pending_targets(scored, load, store):  # noqa: F811
    db = scored["db"]
    before = _latest_targets(db, store, DELISTED)
    assert before[(dt.date(2024, 8, 1), 63)]["pending"] is True

    targets = load(F.RESCORE_TARGETS)
    accuracy = load(F.RESCORE_ACCURACY)
    _loaded(targets)
    _loaded(accuracy)
    assert targets.purpose == "rescore_pending"
    assert targets.scoring["pending_resolved"] == 59
    assert targets.scoring["retired"] == []

    rows = db.fetchall(
        "SELECT DISTINCT resolved_run_id::text AS run, resolved_at "
        "FROM forecast.pending_target"
    )
    loaded_at = db.fetchval(
        "SELECT loaded_at FROM forecast.run WHERE run_id = %s", (RESCORE_TARGETS_RUN,)
    )
    assert rows == [{"run": RESCORE_TARGETS_RUN, "resolved_at": loaded_at}]

    # The earlier file stays current; the reader's latest row is the scored one.
    current = db.fetchall(
        "SELECT run_id::text AS run_id FROM forecast.partition "
        "WHERE dataset = 'security_target' AND is_current ORDER BY run_id"
    )
    assert [r["run_id"] for r in current] == sorted([TARGETS_RUN, RESCORE_TARGETS_RUN])
    after = _latest_targets(db, store, DELISTED)
    row = after[(dt.date(2024, 8, 1), 63)]
    assert row["pending"] is False and row["realized_log_return"] is not None
    assert row["delisting_return_source"] == "fu-run-2"

    # The month's accuracy rows are replaced: no pending left in them.
    acc = db.fetchone(
        "SELECT count(*) AS n, count(DISTINCT run_id) AS runs, sum(n_pending) AS p "
        "FROM forecast.accuracy"
    )
    assert (acc["n"], acc["runs"], acc["p"]) == (1400, 1, 0)
    assert accuracy.scoring["accuracy"] == {"inserted": 0, "replaced": 1400, "kept": 0}
    # Diagnostics are per run: both runs' stay readable.
    assert db.fetchval("SELECT count(DISTINCT run_id) FROM forecast.diagnostic") == 2


def test_an_older_score_loaded_late_never_undoes_a_recomputation(
    fdb, load  # noqa: F811
):  # noqa: F811
    _sync(fdb)
    _loaded(load("golden_vol.1"))
    _loaded(load(F.RESCORE_ACCURACY))
    late = load(F.SCORE_ACCURACY)
    _loaded(late)
    assert late.scoring["accuracy"] == {"inserted": 0, "replaced": 0, "kept": 1400}
    assert (
        fdb.fetchval(
            "SELECT count(*) FROM forecast.accuracy WHERE run_id = %s",
            (RESCORE_ACCURACY_RUN,),
        )
        == 1400
    )


def test_a_later_full_score_run_retires_the_earlier_targets(
    scored, load, tmp_path  # noqa: F811
):  # noqa: F811
    db = scored["db"]
    later = F.rerun(tmp_path, F.SCORE_TARGETS)
    result = load(later)
    _loaded(result)
    assert len(result.scoring["retired"]) == 1
    assert result.superseded == [TARGETS_RUN]
    rows = db.fetchall(
        "SELECT run_id::text AS run_id, is_current FROM forecast.partition "
        "WHERE dataset = 'security_target' ORDER BY is_current"
    )
    assert [(r["run_id"], r["is_current"]) for r in rows] == [
        (TARGETS_RUN, False),
        (later.name, True),
    ]
    # The register keeps the run that first wrote each target pending.
    assert result.scoring["pending_registered"] == 0
    assert (
        db.fetchval(
            "SELECT count(*) FROM forecast.pending_target WHERE run_id = %s",
            (TARGETS_RUN,),
        )
        == 59
    )
    # The model's compute run is untouched.
    assert (
        db.fetchval("SELECT status FROM forecast.run WHERE run_id = %s", (F.MODEL_RUN,))
        == "promoted"
    )


def test_the_runs_scored_must_be_the_ones_loaded(fdb, load, tmp_path):  # noqa: F811
    _sync(fdb)
    first = load(F.SCORE_ACCURACY)
    assert first.exit_code == 3 and "is not loaded" in first.message
    _loaded(load("golden_vol.1"))

    def named(change):
        def edit(doc):
            (run,) = [i for i in doc["inputs"] if i.get("read") == "norn_run"]
            change(run)

        return edit

    cases = {
        "manifest sha256": lambda r: r.update(manifest_sha256="0" * 64),
        "is not the loaded run's": lambda r: r["model"].update(version="2"),
        "but the run is stored backfilled": lambda r: r.update(provenance="live"),
    }
    for message, change in cases.items():
        art = F.rerun(tmp_path, F.SCORE_ACCURACY, manifest=named(change))
        result = load(art)
        assert result.exit_code == 3, (message, result.message)
        assert message in result.message
    assert fdb.fetchval("SELECT count(*) FROM forecast.accuracy") == 0


def test_a_return_run_names_runs_of_the_models_it_read(
    fdb, load, tmp_path  # noqa: F811
):  # noqa: F811
    """A compute run's norn_run inputs are other models' (contract 1's amendment of
    2026-12-25), and are held to everything else a score run's are."""
    _sync(fdb)
    _sync_cma(fdb)
    _sync_cma(fdb, name="ret-registry.json")
    _loaded(load("golden_vol.1"))
    first = load("golden_ret.1")
    assert first.exit_code == 3 and "is not loaded" in first.message
    assert "this run read" in first.message
    _loaded(load(CMA))

    def named(change):
        def edit(doc):
            change([i for i in doc["inputs"] if i.get("read") == "norn_run"][0])

        return edit

    cases = {
        "manifest sha256": lambda r: r.update(manifest_sha256="0" * 64),
        "is not the loaded run's": lambda r: r["model"].update(version="2"),
        "but the run is stored backfilled": lambda r: r.update(provenance="live"),
    }
    for message, change in cases.items():
        result = load(F.rerun(tmp_path, "golden_ret.1", manifest=named(change)))
        assert result.exit_code == 3, (message, result.message)
        assert message in result.message
    _loaded(load("golden_ret.1"))


def test_a_score_run_of_another_models_run_is_refused(
    fdb, load, tmp_path  # noqa: F811
):  # noqa: F811
    _sync(fdb)
    _sync_cma(fdb)
    _loaded(load("golden_vol.1"))
    _loaded(load(CMA))
    cma = json.loads((F.FIXTURES / CMA / "manifest.json").read_text("utf-8"))
    sha = sha256_file(F.FIXTURES / CMA / "manifest.json")

    def other(doc):
        (run,) = [i for i in doc["inputs"] if i.get("read") == "norn_run"]
        run.update(run_id=cma["run_id"], manifest_sha256=sha)
        run["model"] = {k: cma["model"][k] for k in run["model"]}

    result = load(F.rerun(tmp_path, F.SCORE_ACCURACY, manifest=other))
    assert result.exit_code == 3 and "not of this run's model" in result.message


def test_a_scoring_output_without_a_purpose_is_refused(
    fdb, load, tmp_path  # noqa: F811
):  # noqa: F811
    _sync(fdb)
    art = F.rerun(tmp_path, F.SCORE_TARGETS, manifest=lambda d: d.pop("purpose"))
    result = load(art)
    assert result.exit_code == 3 and "states no purpose" in result.message


def test_a_series_or_entity_fafnir_does_not_hold_is_refused(
    fdb, load, tmp_path  # noqa: F811
):  # noqa: F811
    _sync(fdb)
    _loaded(load("golden_vol.1"))

    def series(dataset, table):
        if dataset != "accuracy":
            return table
        codes = table.column("series_code").to_pylist()
        codes[0] = "sec_vol_unknown"
        i = table.schema.get_field_index("series_code")
        return table.set_column(i, "series_code", pa.array(codes, pa.string()))

    result = load(F.rerun(tmp_path, F.SCORE_ACCURACY, mutate=series))
    assert result.exit_code == 3 and "sec_vol_unknown" in result.message

    def entity(dataset, table):
        if dataset != "diagnostic":
            return table
        codes = table.column("entity_code").to_pylist()
        codes[0] = "999999"  # a security fafnir does not hold
        i = table.schema.get_field_index("entity_code")
        return table.set_column(i, "entity_code", pa.array(codes, pa.string()))

    result = load(F.rerun(tmp_path, F.SCORE_ACCURACY, mutate=entity))
    assert result.exit_code == 3 and "'999999'" in result.message


def _set(table: pa.Table, column: str, values) -> pa.Table:
    i = table.schema.get_field_index(column)
    return table.set_column(i, column, pa.array(values, table.schema.field(i).type))


def test_a_pending_target_must_be_exactly_a_missing_value(
    fdb, load, tmp_path  # noqa: F811
):  # noqa: F811
    _sync(fdb)

    def valued(dataset, table):
        if dataset != "security_target":
            return table
        pending = table.column("pending").to_pylist()
        values = table.column("realized_log_return").to_pylist()
        values[pending.index(True)] = 0.0  # a pending target read as a zero
        return _set(table, "realized_log_return", values)

    result = load(F.rerun(tmp_path, F.SCORE_TARGETS, mutate=valued))
    assert result.exit_code == 4, result.message
    rules = {c["key"]["rule"] for c in result.conditions}
    assert "pending exactly when realized_log_return is null" in rules

    def unregistered(dataset, table):
        return table.slice(1) if dataset == "pending_target" else table

    result = load(F.rerun(tmp_path, F.SCORE_TARGETS, mutate=unregistered))
    assert result.exit_code == 4, result.message
    rules = {c["key"]["rule"] for c in result.conditions}
    assert "a pending security target is not in pending_target" in rules
    assert fdb.fetchval("SELECT count(*) FROM forecast.pending_target") == 0


def test_the_pending_count_is_held_to_the_targets(fdb, load, tmp_path):  # noqa: F811
    _sync(fdb)

    def more(doc):
        doc["counts"]["pending"] = {"delisting_return_not_loaded": 60}

    result = load(F.rerun(tmp_path, F.SCORE_TARGETS, manifest=more))
    assert result.exit_code == 4
    assert {"count": "pending"} in [c["key"] for c in result.conditions]


def _market(db) -> int:
    return db.fetchval("""
        INSERT INTO forecast.aggregate_def
               (code, name, kind, universe, weighting, definition,
                definition_version, status)
        VALUES ('mkt_test', 'Test market', 'market', 'coverage', 'cap_prior_close',
                '{}'::jsonb, '1', 'active')
        RETURNING aggregate_id
        """)


def _aggregate_targets(pending_value: bool) -> pa.Table:
    origin = dt.date(2024, 8, 1)
    return pa.table(
        {
            "level": pa.array(["aggregate"] * 2, pa.string()),
            "entity_code": pa.array(["mkt_test"] * 2, pa.string()),
            "origin_date": pa.array([origin, origin], pa.date32()),
            "horizon_sessions": pa.array([1, 63], pa.int32()),
            "matured_on": pa.array(
                [dt.date(2024, 8, 2), dt.date(2024, 10, 30)], pa.date32()
            ),
            "realized_log_return": pa.array(
                [0.001, None if pending_value else -0.02], pa.float64()
            ),
            "realized_variance": pa.array(
                [1e-4, None if pending_value else 3e-3], pa.float64()
            ),
            "pending": pa.array([False, pending_value], pa.bool_()),
            "pending_reason": pa.array(
                [None, "member_pending" if pending_value else None], pa.string()
            ),
            "n_members": pa.array([45, 45], pa.int32()),
            "n_members_pending": pa.array([0, 1 if pending_value else 0], pa.int32()),
        }
    )


def _with_aggregates(tmp_path, source, pending_value: bool, pending: dict):
    def counts(doc):
        doc["counts"]["pending"] = pending

    art = F.rerun(tmp_path, source, manifest=counts)
    table = _aggregate_targets(pending_value)
    run_id = pa.array([art.name] * table.num_rows, pa.string())
    F.add_output(art, "aggregate_target", table.append_column("run_id", run_id))
    return art


def test_an_aggregate_target_is_replaced_by_key(fdb, load, tmp_path):  # noqa: F811
    _sync(fdb)
    market = _market(fdb)
    first = _with_aggregates(
        tmp_path,
        F.SCORE_TARGETS,
        True,
        {"delisting_return_not_loaded": 59, "member_pending": 1},
    )
    _loaded(load(first))
    held = fdb.fetchone(
        "SELECT pending, pending_reason, realized_log_return, run_id::text AS run "
        "FROM forecast.aggregate_target WHERE entity_id = %s AND horizon_sessions = 63",
        (market,),
    )
    assert held == {
        "pending": True,
        "pending_reason": "member_pending",
        "realized_log_return": None,
        "run": first.name,
    }
    second = _with_aggregates(tmp_path, F.RESCORE_TARGETS, False, {})
    _loaded(load(second))
    rows = fdb.fetchall(
        "SELECT horizon_sessions, pending, realized_log_return, run_id::text AS run "
        "FROM forecast.aggregate_target ORDER BY horizon_sessions"
    )
    assert rows == [
        {"horizon_sessions": 1, "pending": False, "realized_log_return": 0.001,
         "run": second.name},
        {"horizon_sessions": 63, "pending": False, "realized_log_return": -0.02,
         "run": second.name},
    ]  # fmt: skip


def test_an_aggregate_with_a_pending_member_is_pending(
    fdb, load, tmp_path  # noqa: F811
):  # noqa: F811
    _sync(fdb)
    _market(fdb)
    art = F.rerun(tmp_path, F.SCORE_TARGETS)
    table = _aggregate_targets(False)
    table = _set(table, "n_members_pending", [0, 1])
    F.add_output(
        art,
        "aggregate_target",
        table.append_column("run_id", pa.array([art.name] * 2, pa.string())),
    )
    result = load(art)
    assert result.exit_code == 4, result.message
    rules = {c["key"]["rule"] for c in result.conditions}
    assert "an aggregate with a pending member is pending" in rules


def test_status_counts_the_pending_targets_fu_now_serves(
    fdb, load, factor_loaded, migrated_dsn  # noqa: F811
):
    """fu's fixture covers 2020 and other securities than norn's, so a pending
    target is registered here for one of fu's securities; one of its rows after
    the delisting is then marked imputed in the stored file (as the duk factor
    tests do), and the target becomes resolvable."""
    _sync(fdb)
    _loaded(load(F.SCORE_TARGETS))
    store = factor_loaded["store"]  # noqa: F811
    (path,) = [
        p for p in store.root.rglob("exposure/**/*.parquet") if fs.RUN2B in p.name
    ]
    table = pq.read_table(path)
    sid = table.column("security_id")[0].as_py()
    day = table.column("date")[0].as_py()
    fdb.execute(
        "INSERT INTO core.security (security_id, primary_symbol) OVERRIDING SYSTEM "
        "VALUE VALUES (%s, 'FUSEC') ON CONFLICT DO NOTHING",
        (sid,),
    )
    fdb.execute(
        """
        INSERT INTO forecast.pending_target
               (security_id, origin_date, horizon_sessions, delisting_date, reason,
                run_id)
        VALUES (%s, %s, 21, %s, 'delisting_return_not_loaded', %s)
        """,
        (sid, day - dt.timedelta(days=20), day - dt.timedelta(days=1), TARGETS_RUN),
    )
    today = dt.date(2025, 1, 31)
    before = loader.pending_status(migrated_dsn, today=today)
    assert (before.pending, before.resolvable) == (60, 0)

    flags = [i == 0 for i in range(table.num_rows)]
    i = table.schema.get_field_index("return_imputed")
    pq.write_table(
        table.set_column(i, "return_imputed", pa.array(flags, pa.bool_())), path
    )
    after = loader.pending_status(migrated_dsn, today=today)
    assert (after.pending, after.resolved, after.resolvable) == (60, 0, 1)
    assert after.fu_run_ids == [fs.RUN2B]
    assert after.oldest_delisting == day - dt.timedelta(days=1)


def test_status_says_when_resolvable_is_not_known(fdb, load, invoke):  # noqa: F811
    """No production factor model: the count is unknown, never a zero."""
    _sync(fdb)
    _loaded(load(F.SCORE_TARGETS))
    out = invoke(cli.forecast_status)
    assert out.exit_code == 0, out.output
    assert "pending targets: 59 open (oldest delisting 2024-08-30)" in out.output
    assert "resolvable now: unknown" in out.output
    assert "!! resolvable not known" in out.output
    data = json.loads(invoke(cli.forecast_status, "--json").output)
    assert data["pending"]["pending"] == 59 and data["pending"]["resolvable"] is None


def test_the_cli_loads_a_score_run(fdb, invoke):  # noqa: F811
    _sync(fdb)
    out = invoke(cli.forecast_load, str(F.FIXTURES / F.SCORE_TARGETS), "--json")
    assert out.exit_code == 0, out.output
    data = json.loads(out.output)
    assert data["purpose"] == "score" and data["scoring"]["pending_registered"] == 59
    runs = invoke(cli.forecast_runs)
    assert "backfill/score" in runs.output
