"""The stored forecast checks after promotion (VM-A10, fafnir#366; ADR 0042 §3-§4).

Integration tests (need FAFNIR_TEST_DSN). The clean fixture is norn's golden run,
loaded and designated; each check is then tripped by a run made from it (a later
backfill over some of its origins, which the loader designates in its place), or by
the store or the register changed under it.
"""

from __future__ import annotations

import datetime as dt
from test.duk.factor_support import factor_calendar, factor_loaded  # noqa: F401
from test.fafnir import forecast_artifact_fixture as F
from test.fafnir.test_forecast_load import _sync, fdb, load, store  # noqa: F401

import pyarrow as pa
import pyarrow.compute as pc
import pytest

from fafnir.dq import checks
from fafnir.forecast import stored

pytestmark = pytest.mark.integration

ORIGINS = F.origins()
EARLY = dt.date(2024, 12, 31)  # pending targets not yet overdue


def _run(db, store, **kw):  # noqa: F811
    return checks.run_forecast_checks(db, str(store.root), today=EARLY, **kw)


def _flags(db, check: str) -> list[dict]:
    return db.fetchall(
        "SELECT security_id, table_name, record_key, severity, detail "
        "FROM ops.data_quality_flag WHERE check_name = %s ORDER BY dq_flag_id",
        (check,),
    )


@pytest.fixture()
def clean(fdb, load):  # noqa: F811
    _sync(fdb)
    result = load("golden_vol.1")
    assert result.status == "loaded", result.message
    fdb.execute(
        "DELETE FROM ops.data_quality_flag WHERE check_name LIKE 'forecast\\_%%'"
    )
    yield fdb
    fdb.execute(
        "DELETE FROM ops.data_quality_flag WHERE check_name LIKE 'forecast\\_%%'"
    )


def test_the_clean_fixture_raises_nothing(clean, store):  # noqa: F811
    assert checks.FORECAST_CHECKS == stored.CHECKS
    out = _run(clean, store)
    assert list(out) == list(stored.CHECKS)
    assert out == {c: 0 for c in stored.CHECKS}, {
        c: [f["detail"] for f in _flags(clean, c)] for c, n in out.items() if n
    }


def _set(table: pa.Table, column: str, sid: int, value, origin=None) -> pa.Table:
    """``column`` set to ``value`` on security ``sid``'s rows (at ``origin`` only,
    when given)."""
    mask = pc.equal(table["security_id"], sid)
    if origin is not None:
        mask = pc.and_(
            mask, pc.equal(table["origin_date"], pa.scalar(origin, pa.date32()))
        )
    col = table[column]
    new = pc.if_else(mask, pa.scalar(value, col.type), col)
    return table.set_column(table.schema.get_field_index(column), column, new)


def _later(tmp_path, load, origins, mutate):  # noqa: F811
    """A later backfill over ``origins``, made from the golden run and changed by
    ``mutate(table)`` on its state file; the loader designates it in place of the
    golden run there."""
    art = F.variant(
        tmp_path,
        origins=origins,
        mutate=lambda ds, t: mutate(t) if ds == "security_state" else t,
    )
    result = load(art)
    assert result.status == "loaded", result.message
    return result


SID = 1001
D = ORIGINS[200]  # 2024-10-16: well inside the year, with history before it


def test_bounds(clean, store, load, tmp_path):  # noqa: F811
    _later(tmp_path, load, [D],
           lambda t: _set(t, "sec_vol_garch_t__var_h1", SID, 1.0, D))  # fmt: skip
    out = _run(clean, store)
    assert out["forecast_bounds"] == 1
    (flag,) = _flags(clean, "forecast_bounds")
    assert flag["record_key"] == {
        "model": "golden_vol.1",
        "origin": str(D),
        "series": "sec_vol_garch_t",
    }
    assert flag["severity"] == "warn" and flag["table_name"] == "security_state"
    assert flag["detail"]["examples"][0]["security_id"] == SID
    assert flag["detail"]["examples"][0]["annual_vol"] == pytest.approx(252**0.5)
    # Written once: the next run finds it open.
    assert _run(clean, store)["forecast_bounds"] == 0


def test_ewma_floor_boundary(clean, store, load, tmp_path):  # noqa: F811
    # Halving the EWMA variance at D breaks σ²_D ≥ λ σ²_{D-1} across the boundary
    # with the golden run, which the loader cannot see; inside the run it can.
    def halve(t):
        v = t["sec_vol_ewma__var_h1"]
        mask = pc.equal(t["security_id"], SID)
        new = pc.if_else(mask, pc.multiply(v, 0.5), v)
        return t.set_column(
            t.schema.get_field_index("sec_vol_ewma__var_h1"),
            "sec_vol_ewma__var_h1",
            new,
        )

    _later(tmp_path, load, [D], halve)
    out = _run(clean, store)
    assert out["forecast_ewma_floor_boundary"] == 1
    (flag,) = _flags(clean, "forecast_ewma_floor_boundary")
    assert flag["record_key"]["origin"] == str(D)
    ex = flag["detail"]["examples"][0]
    assert ex["security_id"] == SID and ex["ratio"] < 0.94**0.5
    assert ex["prev_run"] == F.MODEL_RUN
    assert out["forecast_bounds"] == 0


def test_stale_run(clean, store, load, tmp_path):  # noqa: F811
    days = ORIGINS[200:203]
    _later(tmp_path, load, days,
           lambda t: _set(t, "sec_vol_garch_t__var_h1", SID, 2.5e-4))  # fmt: skip
    out = _run(clean, store)
    assert out["forecast_stale_run"] == 1
    (flag,) = _flags(clean, "forecast_stale_run")
    assert flag["record_key"]["origin"] == str(days[2])  # where the run reaches 3
    assert flag["detail"]["retire_on"].endswith("rtrimble13/dorq/issues/71")


def test_missing_session(clean, store, load, tmp_path):  # noqa: F811
    def drop(t):
        return t.filter(pc.invert(pc.equal(t["security_id"], SID)))

    _later(tmp_path, load, [D], drop)
    # Without a price bar the security did not trade: nothing is missing.
    assert _run(clean, store)["forecast_missing_session"] == 0
    clean.execute(
        "INSERT INTO core.daily_price (security_id, trade_date, open, high, low, close) "
        "VALUES (%s, %s, 10, 10, 10, 10)",
        (SID, D),
    )
    try:
        assert _run(clean, store)["forecast_missing_session"] == 1
        (flag,) = _flags(clean, "forecast_missing_session")
        assert flag["record_key"] == {"model": "golden_vol.1", "origin": str(D)}
        assert flag["detail"]["examples"] == [{"security_id": SID}]
        assert flag["detail"]["retire_on"].endswith("rtrimble13/dorq/issues/72")
    finally:
        clean.execute("DELETE FROM core.daily_price WHERE security_id = %s", (SID,))


def test_coverage(clean, store, load, tmp_path):  # noqa: F811
    def halve(t):
        return t.filter(pc.less(t["security_id"], 1026))

    _later(tmp_path, load, [D], halve)
    out = _run(clean, store)
    assert out["forecast_coverage"] == 1
    (flag,) = _flags(clean, "forecast_coverage")
    assert flag["record_key"] == {"model": "golden_vol.1", "origin": str(D)}
    detail = flag["detail"]
    assert detail["securities"] < 0.75 * detail["trailing_median"]
    assert set(detail["refused"]) == set(F.SERIES) and set(detail["fallbacks"]) == set(
        F.SERIES
    )


def test_store_register(clean, store):  # noqa: F811
    (path,) = [
        p for p in store.root.rglob("security_param/**/*.parquet") if "2025" in str(p)
    ]
    path.unlink()
    out = _run(clean, store)
    assert out["forecast_store_register"] >= 1
    flags = _flags(clean, "forecast_store_register")
    assert {f["severity"] for f in flags} == {"error"}
    assert any(f["record_key"].get("path", "").endswith(path.name) for f in flags)


def test_run_gap(clean, store):  # noqa: F811
    # Only a production version owes every origin.
    assert _run(clean, store)["forecast_run_gap"] == 0
    clean.execute("ALTER TABLE forecast.model_def DISABLE TRIGGER USER")
    clean.execute(
        "UPDATE forecast.model_def SET status = 'production', promoted_at = now(), "
        "start_date = '2023-12-27'"
    )
    clean.execute("ALTER TABLE forecast.model_def ENABLE TRIGGER USER")
    assert _run(clean, store)["forecast_run_gap"] == 3  # 27, 28 and 29 December
    origins = sorted(
        f["record_key"]["origin"] for f in _flags(clean, "forecast_run_gap")
    )
    assert origins == ["2023-12-27", "2023-12-28", "2023-12-29"]
    # dq recheck closes them once the version no longer owes them.
    from fafnir.dq import recheck

    clean.execute("ALTER TABLE forecast.model_def DISABLE TRIGGER USER")
    clean.execute("UPDATE forecast.model_def SET start_date = '2024-01-02'")
    clean.execute("ALTER TABLE forecast.model_def ENABLE TRIGGER USER")
    (result,) = recheck.recheck(clean, checks=["forecast_run_gap"])
    assert (result.open_flags, len(result.stale_flag_ids)) == (3, 3)


def test_pending_age(clean, store, load):  # noqa: F811
    assert load(F.SCORE_TARGETS).status == "loaded"
    assert _run(clean, store)["forecast_pending_age"] == 0  # 84 sessions by 2024's end
    out = checks.run_forecast_checks(
        clean, str(store.root), today=dt.date(2025, 12, 31)
    )
    pending = clean.fetchval(
        "SELECT count(*) FROM forecast.pending_target WHERE resolved_run_id IS NULL"
    )
    assert out["forecast_pending_age"] == pending > 0
    flag = _flags(clean, "forecast_pending_age")[0]
    assert flag["severity"] == "info" and flag["security_id"] == 1006
    assert set(flag["record_key"]) == {"origin", "horizon"}


def test_scoped_to_a_nights_runs(clean, store, load, tmp_path):  # noqa: F811
    later = _later(tmp_path, load, [D],
                   lambda t: _set(t, "sec_vol_garch_t__var_h1", SID, 1.0, D))  # fmt: skip
    run_id = clean.fetchval(
        "SELECT run_id::text FROM forecast.designated_run WHERE origin_date = %s", (D,)
    )
    assert run_id != F.MODEL_RUN, later
    # Scoped to the golden run: D is not its origin any more, so nothing at D.
    assert _run(clean, store, run_ids=[F.MODEL_RUN])["forecast_bounds"] == 0
    assert _run(clean, store, run_ids=[run_id])["forecast_bounds"] == 1


def test_pending_resolvable(fdb, load, factor_loaded, migrated_dsn):  # noqa: F811
    """As fafnir forecast status's test: a pending target registered for one of fu's
    securities becomes resolvable once its row after the delisting is imputed; it is
    flagged, and dq recheck closes the flag once a rescoring run resolves it."""
    from test.duk import factor_support as fs

    import pyarrow.parquet as pq

    from fafnir.dq import recheck

    _sync(fdb)
    assert load(F.SCORE_TARGETS).status == "loaded"
    targets_run = fdb.fetchval(
        "SELECT run_id::text FROM forecast.run WHERE model_id IS NULL"
    )
    (path,) = [
        p
        for p in factor_loaded["store"].root.rglob("exposure/**/*.parquet")
        if fs.RUN2B in p.name
    ]
    table = pq.read_table(path)
    sid = table.column("security_id")[0].as_py()
    day = table.column("date")[0].as_py()
    fdb.execute(
        "INSERT INTO core.security (security_id, primary_symbol) OVERRIDING SYSTEM "
        "VALUE VALUES (%s, 'FUSEC') ON CONFLICT DO NOTHING",
        (sid,),
    )
    origin = day - dt.timedelta(days=20)
    fdb.execute(
        """
        INSERT INTO forecast.pending_target
               (security_id, origin_date, horizon_sessions, delisting_date, reason, run_id)
        VALUES (%s, %s, 21, %s, 'delisting_return_not_loaded', %s)
        """,
        (sid, origin, day - dt.timedelta(days=1), targets_run),
    )
    today = dt.date(2025, 1, 31)
    assert stored.pending_conditions(migrated_dsn, today) == ([], "")
    flags = [i == 0 for i in range(table.num_rows)]
    i = table.schema.get_field_index("return_imputed")
    pq.write_table(
        table.set_column(i, "return_imputed", pa.array(flags, pa.bool_())), path
    )
    found, note = stored.pending_conditions(migrated_dsn, today)
    assert note == ""
    assert [(c.check, c.severity, c.key) for c in found] == [
        (
            "forecast_pending_resolvable",
            "warn",
            {"security_id": sid, "origin": str(origin), "horizon": 21},
        )
    ]
    out = checks.run_forecast_checks(fdb, None, today=today)
    assert out["forecast_pending_resolvable"] == 1
    (flag,) = _flags(fdb, "forecast_pending_resolvable")
    assert (
        flag["security_id"] == sid and flag["table_name"] == "forecast.pending_target"
    )
    (still,) = recheck.recheck(fdb, checks=["forecast_pending_resolvable"])
    assert still.stale_flag_ids == []
    fdb.execute(
        "UPDATE forecast.pending_target SET resolved_run_id = run_id, resolved_at = now() "
        "WHERE security_id = %s",
        (sid,),
    )
    (gone,) = recheck.recheck(fdb, checks=["forecast_pending_resolvable"])
    assert len(gone.stale_flag_ids) == 1
    fdb.execute(
        "DELETE FROM ops.data_quality_flag WHERE check_name LIKE 'forecast\\_%%'"
    )
