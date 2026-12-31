"""``fafnir regime load`` against Postgres (migration 0065; EI-14, #349).

The input is a SYNTHETIC stored composite (the composite tests' ``Built``: a
leading composite of invented members, stored by ``fafnir indicators composite
update``), read through duk as fu reads it. An artifact whose input record is that
read loads, registers its model and is idempotent; one computed from other data
is refused (``regime_input_mismatch``), as are invalid probabilities
(``regime_probability_invalid``) and conflicts with the registry. The real-time
view serves one run per date, daily before backfill, never research.
``regime_run_missing`` is raised by a composite vintage no run has used and closed
by the run that uses it. Every value and date is invented.
"""

from __future__ import annotations

import datetime as dt
import json
import types
from test.fafnir import regime_artifacts as ra
from test.fafnir.test_indicator_composite_integration import Built

import psycopg
import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.dq import checks
from fafnir.regime import load as rl

pytestmark = pytest.mark.integration

D = dt.date.fromisoformat
CODE = "EI_LEADING"
START = "2014-01-01"
T1 = "2017-03-15"
T2 = "2017-07-15"


@pytest.fixture()
def built(indicator_db):
    b = Built(indicator_db)
    b.history(months=40)
    _update(indicator_db)
    yield b


def _update(db):
    result = CliRunner().invoke(
        cli.indicators,
        ["composite", "update", "--format", "json"],
        obj={"config": types.SimpleNamespace(dsn=db.dsn)},
    )
    assert result.exit_code == 0, result.output


def _record(db, as_of: str) -> dict:
    """The input record fu writes for a read as of ``as_of``."""
    rows = rl.duk_input_read(
        db.dsn,
        {
            "as_of": as_of,
            "codes": [CODE],
            "real_time": "strict",
            "grid": "native",
            "transform": "log_diff",
            "start_date": START,
            "end_date": None,
        },
    )
    s = rl._summarize(rows)
    assert s["months"] > 10 and s["derivation_versions"] == [1]
    return {
        "derivation_version": 1,
        **{
            k: s[k]
            for k in (
                "first_month",
                "last_month",
                "months",
                "last_realtime_start",
                "dated_by_rule",
                "values_sha256",
            )
        },
    }


def _artifact(tmp_path, db, as_of=T1, record_as_of=None, name="run", **kw):
    return ra.write(
        tmp_path / name,
        as_of=as_of,
        code=CODE,
        start_month=START,
        input_record=_record(db, record_as_of or as_of),
        **kw,
    )


def _flags(db, check):
    return db.fetchall(
        "SELECT record_key, severity, detail, resolved_at FROM ops.data_quality_flag "
        "WHERE check_name = %s ORDER BY dq_flag_id",
        (check,),
    )


def _count(db, table):
    return db.fetchval(f"SELECT count(*) FROM {table}")


def test_a_run_loads_registers_its_model_and_is_idempotent(built, tmp_path):
    db = built.db
    run = _artifact(tmp_path, db)
    dry = rl.load_regime_artifact(db.dsn, run, dry_run=True)
    assert (dry.status, dry.exit_code) == ("dry_run", 0), dry.message
    assert "would register us_cycle_v1@1" in dry.message
    assert _count(db, "core.regime_run") == 0
    assert _count(db, "ops.ingestion_run WHERE endpoint = 'regime_load'") == 0

    out = rl.load_regime_artifact(db.dsn, run)
    assert (out.status, out.exit_code) == ("loaded", 0), out.message
    assert out.registered_model
    row = db.fetchone(
        "SELECT r.run_type, r.as_of, r.reference_month, r.real_time, "
        "r.parameters, m.name, m.version, m.input_code FROM core.regime_run r "
        "JOIN core.regime_model m USING (model_id)"
    )
    manifest = json.loads((run / "manifest.json").read_text())
    assert row["as_of"] == D(T1)
    assert row["reference_month"].isoformat() == manifest["reference_month"]
    assert (row["name"], row["version"], row["input_code"]) == (
        "us_cycle_v1",
        "1",
        CODE,
    )
    assert row["parameters"]["mu_contraction"]["estimate"] == -0.004
    view = db.fetchall(
        "SELECT state, probability FROM mart.v_regime_realtime ORDER BY state"
    )
    assert [(r["state"], r["probability"]) for r in view] == [
        ("contraction", 0.125),
        ("expansion", 0.875),
    ]
    status = db.fetchval(
        "SELECT status FROM ops.ingestion_run WHERE ingestion_run_id = %s",
        (out.ingestion_run_id,),
    )
    assert status == "success"

    again = rl.load_regime_artifact(db.dsn, run)
    assert (again.status, again.exit_code) == ("already_loaded", 0)
    assert _count(db, "core.regime_probability") == 2

    # The same run id from a different manifest is a different result.
    other = _artifact(
        tmp_path,
        db,
        name="other",
        run_id=manifest["run_id"],
        probabilities=(0.5, 0.5),
    )
    refused = rl.load_regime_artifact(db.dsn, other)
    assert (refused.status, refused.exit_code) == ("invalid", 3)
    assert "already loaded from a different manifest" in refused.message


def test_a_run_computed_from_other_data_is_refused_and_flagged_once(built, tmp_path):
    db = built.db
    assert _record(db, T1) != _record(db, T2)  # the composite moved between them
    run = _artifact(tmp_path, db, as_of=T2, record_as_of=T1)
    for _ in range(2):
        out = rl.load_regime_artifact(db.dsn, run)
        assert (out.status, out.exit_code) == ("dq_failed", 4), out.message
    [c] = out.conditions
    assert c["check"] == "regime_input_mismatch"
    assert "values_sha256" in c["detail"]
    [flag] = _flags(db, "regime_input_mismatch")
    assert flag["severity"] == "error" and flag["resolved_at"] is None
    assert flag["record_key"] == {
        "run_id": json.loads((run / "manifest.json").read_text())["run_id"],
        "model": "us_cycle_v1@1",
    }
    assert _count(db, "core.regime_run") == 0
    assert _count(db, "core.regime_model") == 0


def test_a_read_fafnir_refuses_is_a_mismatch(built, tmp_path):
    db = built.db
    run = _artifact(tmp_path, db)
    ra.rewrite(
        run,
        lambda m: m["inputs"][0]["args"].update(start_date="not a date"),
    )
    out = rl.load_regime_artifact(db.dsn, run)
    assert (out.status, out.exit_code) == ("dq_failed", 4), out.message
    assert "read" in out.conditions[0]["detail"]


def test_invalid_probabilities_are_refused(built, tmp_path):
    db = built.db
    out = rl.load_regime_artifact(
        db.dsn, _artifact(tmp_path, db, probabilities=(0.3, 0.6))
    )
    assert (out.status, out.exit_code) == ("dq_failed", 4)
    [flag] = _flags(db, "regime_probability_invalid")
    assert flag["detail"]["reason"] == "the states do not sum to 1"
    assert _count(db, "core.regime_run") == 0


def test_the_registry_keeps_one_document_per_label_and_one_run_per_date(
    built, tmp_path
):
    db = built.db
    assert rl.load_regime_artifact(db.dsn, _artifact(tmp_path, db)).exit_code == 0

    def refused(directory) -> str:
        out = rl.load_regime_artifact(db.dsn, directory)
        assert (out.status, out.exit_code) == ("invalid", 3), out.message
        return out.message

    changed = {"starts": {"split_quantiles": [0.1], "n_random": 7, "seed": 1}}
    assert "a model version is immutable" in refused(
        _artifact(tmp_path, db, as_of=T2, name="edited", document_changes=changed)
    )
    assert "one document is one model version" in refused(
        _artifact(tmp_path, db, as_of=T2, name="relabelled", version="2")
    )
    assert "already loaded" in refused(_artifact(tmp_path, db, name="twice"))
    # A backfill and a research run of the same date load beside the daily one;
    # research may repeat a date.
    for name, kind in (("b", "backfill"), ("r1", "research"), ("r2", "research")):
        out = rl.load_regime_artifact(
            db.dsn, _artifact(tmp_path, db, name=name, run_type=kind)
        )
        assert out.exit_code == 0, out.message
    view = db.fetchall("SELECT DISTINCT run_type FROM mart.v_regime_realtime")
    assert [r["run_type"] for r in view] == ["daily"]
    assert _count(db, "core.regime_model") == 1


def test_the_realtime_view_takes_backfill_where_there_is_no_daily_run(built, tmp_path):
    db = built.db
    for name, as_of, kind in (
        ("b1", T1, "backfill"),
        ("r2", T2, "research"),
        ("b2", T2, "backfill"),
        ("d2", T2, "daily"),
    ):
        out = rl.load_regime_artifact(
            db.dsn, _artifact(tmp_path, db, as_of=as_of, name=name, run_type=kind)
        )
        assert out.exit_code == 0, out.message
    rows = db.fetchall(
        "SELECT as_of, run_type, count(*) AS n FROM mart.v_regime_realtime "
        "GROUP BY as_of, run_type ORDER BY as_of"
    )
    assert [(r["as_of"], r["run_type"], r["n"]) for r in rows] == [
        (D(T1), "backfill", 2),
        (D(T2), "daily", 2),
    ]


def test_loaded_rows_are_append_only(built, tmp_path):
    db = built.db
    assert rl.load_regime_artifact(db.dsn, _artifact(tmp_path, db)).exit_code == 0
    for sql in (
        "UPDATE core.regime_probability SET probability = 0.5",
        "DELETE FROM core.regime_run",
        "UPDATE core.regime_model SET version = '9'",
    ):
        with pytest.raises(psycopg.errors.RestrictViolation):
            db.execute(sql)


def _member_vintages(built, obs: str, available_on: str) -> None:
    for code in ("SYNA", "SYNB", "SYNC", "SYNN", "SYND"):
        built.vintage(code, obs, "100.5" if code != "SYNB" else "5.5", available_on)


def test_a_composite_vintage_no_run_used_is_flagged_and_the_next_run_closes_it(
    built, tmp_path
):
    db = built.db
    last_before = db.fetchval(
        "SELECT max(available_on) FROM core.indicator_vintage v JOIN "
        "core.indicator_series s USING (indicator_id) WHERE s.code = %s",
        (CODE,),
    )
    first = (last_before + dt.timedelta(days=1)).isoformat()
    # A research run alone does not start the step's watch.
    assert (
        rl.load_regime_artifact(
            db.dsn, _artifact(tmp_path, db, as_of=first, name="r", run_type="research")
        ).exit_code
        == 0
    )
    assert checks.check_regime_run_missing(db, D(first) + dt.timedelta(days=30)) == 0
    assert (
        rl.load_regime_artifact(db.dsn, _artifact(tmp_path, db, as_of=first)).exit_code
        == 0
    )
    assert checks.check_regime_run_missing(db, D(first) + dt.timedelta(days=30)) == 0

    # The members gain a month; the composite gains a vintage.
    last_obs = db.fetchval(
        "SELECT max(obs_date) FROM core.indicator_vintage v JOIN "
        "core.indicator_series s USING (indicator_id) WHERE s.code = 'SYNA'"
    )
    month = (last_obs + dt.timedelta(days=32)).replace(day=1).isoformat()
    _member_vintages(built, month, (D(first) + dt.timedelta(days=3)).isoformat())
    _update(db)
    vintage = db.fetchval(
        "SELECT max(available_on) FROM core.indicator_vintage v JOIN "
        "core.indicator_series s USING (indicator_id) WHERE s.code = %s",
        (CODE,),
    )
    assert vintage >= D(first)
    # Judged the night its run is due, there is no flag yet; the night after, one.
    assert checks.check_regime_run_missing(db, vintage + dt.timedelta(days=1)) == 0
    assert checks.check_regime_run_missing(db, vintage + dt.timedelta(days=2)) == 1
    assert checks.check_regime_run_missing(db, vintage + dt.timedelta(days=5)) == 0
    [flag] = _flags(db, "regime_run_missing")
    assert flag["record_key"] == {
        "model": "us_cycle_v1@1",
        "available_on": vintage.isoformat(),
    }
    assert flag["detail"]["last_run_as_of"] == first

    late = (vintage + dt.timedelta(days=1)).isoformat()
    out = rl.load_regime_artifact(db.dsn, _artifact(tmp_path, db, as_of=late, name="d"))
    assert out.exit_code == 0, out.message
    assert out.closed_flags == 1
    [flag] = _flags(db, "regime_run_missing")
    assert flag["resolved_at"] is not None
    assert checks.check_regime_run_missing(db, vintage + dt.timedelta(days=9)) == 0


def test_run_all_ends_with_the_regime_check_and_then_the_forecast_checks(db):
    out = checks.run_all(db)
    # The corporate-action (#490), market cap (#515), short interest (0077) and TIPS
    # (0078) checks' keys come after them.
    after = (
        len(checks.ACTION_CHECKS)
        + len(checks.CAP_CHECKS)
        + len(checks.SHORT_INTEREST_CHECKS)
        + len(checks.TIPS_CHECKS)
    )
    keys = list(out)[:-after]
    tail = len(checks.FORECAST_CHECKS)
    n = len(checks.REGIME_CHECKS)
    assert keys[-n - tail : -tail] == list(checks.REGIME_CHECKS)
    assert keys[-tail:] == list(checks.FORECAST_CHECKS)


def test_the_command_exits_with_the_loaders_code(built, tmp_path):
    db = built.db
    run = _artifact(tmp_path, db, probabilities=(0.3, 0.6))
    result = CliRunner().invoke(
        cli.regime,
        ["load", str(run), "--json"],
        obj={"config": types.SimpleNamespace(dsn=db.dsn)},
    )
    assert result.exit_code == 4, result.output
    body = json.loads(result.output)
    assert body["status"] == "dq_failed"
    assert body["label"] == "filtered probability; not a forecast"
