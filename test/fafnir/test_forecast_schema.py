"""The forecast schema (the forecast_schema migration; ADR 0037, ADR 0038; VM-A2, A2.1).

Integration tests (need FAFNIR_TEST_DSN). Three kinds:

- The refusals a silently wrong registry or record would get past: two production
  versions of a model, a published version that changes, a stored horizon that is
  not served, two designated runs for one origin, a file registered outside the
  store, a live claim upgraded, a NaN stored as a variance.
- The documentation the schema carries: every table and column has a comment, and
  every table's names its grain.
- RV17, purely additive: up, down and up again, on a fresh database and on one at
  the migration before, with the catalog outside `forecast` and the new
  mart.v_forecast_* views compared before and after.

The migration is found by its name, not its number, so a renumbering (the number is
taken when the pull request opens) is a rename of the two files and nothing here.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from fafnir.db import migrate as m
from fafnir.db.connection import Database

pytestmark = pytest.mark.integration

MIGRATION_NAME = "forecast_schema"
DATA_DICTIONARY = Path(__file__).resolve().parents[2] / "doc" / "data_dictionary.md"
HASH_A = "a" * 64
HASH_B = "b" * 64

TABLES = (
    "model_def",
    "series_def",
    "model_series",
    "aggregate_def",
    "asset_class_def",
    "run",
    "designated_run",
    "partition",
    "param",
    "aggregate_state",
    "aggregate_forecast",
    "cma",
    "asset_class_covariance",
    "aggregate_target",
    "pending_target",
    "accuracy",
    "diagnostic",
)
VIEWS = tuple(
    f"mart.v_forecast_{v}"
    for v in (
        "model",
        "series",
        "aggregate_def",
        "asset_class_def",
        "run",
        "designated_run",
        "partition",
        "param",
        "aggregate_state",
        "aggregate_forecast",
        "cma",
        "asset_class_covariance",
        "aggregate_target",
        "pending_target",
        "accuracy",
        "diagnostic",
    )
)
#: The forecast objects later migrations add, which the database at head also holds:
#: the reverse-optimization cross-check (0068) and every file for a pinned read (0071).
LATER_TABLES = ("cma_implied",)
LATER_VIEWS = ("mart.v_forecast_cma_implied", "mart.v_forecast_run_partition")


def _version() -> str:
    (version,) = [
        mig.version for mig in m.discover_migrations() if mig.name == MIGRATION_NAME
    ]
    return version


@pytest.fixture()
def fdb(db):
    """The per-test database with the forecast schema emptied.

    A published model version cannot be deleted (that is the point of it), so the
    cleanup switches the freeze triggers off for its own statements.
    """

    def empty():
        db.execute("ALTER TABLE forecast.model_def DISABLE TRIGGER USER")
        db.execute("ALTER TABLE forecast.model_series DISABLE TRIGGER USER")
        db.execute(
            "TRUNCATE "
            + ", ".join(f"forecast.{t}" for t in TABLES)
            + " RESTART IDENTITY CASCADE"
        )
        db.execute("ALTER TABLE forecast.model_def ENABLE TRIGGER USER")
        db.execute("ALTER TABLE forecast.model_series ENABLE TRIGGER USER")

    empty()
    yield db
    empty()


# -- helpers ----------------------------------------------------------------
def _model(db, name="us_vol_v1", version="1", status="draft", config_hash=HASH_A):
    model_id = db.fetchval(
        """
        INSERT INTO forecast.model_def
               (name, version, model_family, config, config_hash, start_date)
        VALUES (%s, %s, 'volatility', '{"window": 2520}'::jsonb, %s, '2001-01-02')
        RETURNING model_id
        """,
        (name, version, config_hash),
    )
    if status != "draft":
        _set_status(db, model_id, status)
    return model_id


def _set_status(db, model_id: int, status: str) -> None:
    db.execute(
        "UPDATE forecast.model_def SET status = %s, "
        "published_at = COALESCE(published_at, now()), "
        "promoted_at = CASE WHEN %s = 'production' THEN now() ELSE promoted_at END "
        "WHERE model_id = %s",
        (status, status, model_id),
    )


def _series(db, code="sec_vol_ewma", horizons=(1, 5, 21), stored=()) -> int:
    return db.fetchval(
        """
        INSERT INTO forecast.series_def
               (code, name, target, level, method, unit, horizons, stored_horizons,
                cadence, definition_ref, definition_version)
        VALUES (%s, %s, 'variance', 'security', 'ewma', 'variance_per_session', %s,
                %s, 'daily', 'norn.volatility.ewma', '1')
        RETURNING series_id
        """,
        (code, code, list(horizons), list(stored)),
    )


def _attach(db, model_id: int, series_id: int, position=0, role="benchmark"):
    db.execute(
        "INSERT INTO forecast.model_series "
        "(model_id, series_id, position, role, definition_version) "
        "VALUES (%s, %s, %s, %s, '1')",
        (model_id, series_id, position, role),
    )


def _run(db, model_id=None, run_type="daily", claimed="live", provenance="live"):
    run_id = str(uuid.uuid4())
    db.execute(
        """
        INSERT INTO forecast.run
               (run_id, model_id, run_type, claimed_provenance, provenance,
                date_from, date_to, norn_version, norn_git_sha, arch_version,
                config_hash, inputs, manifest, artifact_sha256, started_at,
                finished_at)
        VALUES (%s, %s, %s, %s, %s, '2026-12-01', '2026-12-02', '0.1.0', 'abc1234',
                '7.2.0', %s, '[]'::jsonb, '{}'::jsonb, %s, now(), now())
        """,
        (
            run_id,
            model_id,
            run_type,
            claimed,
            provenance,
            None if model_id is None else HASH_A,
            "c" * 64,
        ),
    )
    return run_id


# -- the registry -------------------------------------------------------------
def test_only_one_version_of_a_model_is_production(fdb):
    _model(fdb, version="1", status="production", config_hash=HASH_A)
    second = _model(fdb, version="2", status="published", config_hash=HASH_B)
    with pytest.raises(psycopg.errors.UniqueViolation):
        _set_status(fdb, second, "production")
    # Another model has its own production version.
    _model(fdb, name="us_ret_v1", status="production", config_hash="d" * 64)


def test_a_production_version_says_when_it_was_promoted(fdb):
    model_id = _model(fdb, status="published")
    with pytest.raises(psycopg.errors.CheckViolation):
        fdb.execute(
            "UPDATE forecast.model_def SET status = 'production' WHERE model_id = %s",
            (model_id,),
        )


def test_a_draft_model_may_change_and_be_deleted(fdb):
    model_id = _model(fdb)
    _attach(fdb, model_id, _series(fdb))
    fdb.execute(
        "UPDATE forecast.model_def SET config = '{\"window\": 504}'::jsonb, "
        "config_hash = %s WHERE model_id = %s",
        (HASH_B, model_id),
    )
    fdb.execute(
        "UPDATE forecast.model_series SET position = 3 WHERE model_id = %s", (model_id,)
    )
    fdb.execute("DELETE FROM forecast.model_def WHERE model_id = %s", (model_id,))
    assert fdb.fetchval("SELECT count(*) FROM forecast.model_series") == 0


FROZEN_CHANGES = (
    ("name", "name = 'us_vol_v2'"),
    ("version", "version = '9'"),
    ("model_family", "model_family = 'return'"),
    ("config", "config = '{\"window\": 504}'::jsonb"),
    ("config_hash", f"config_hash = '{HASH_B}'"),
    ("start_date", "start_date = '2002-01-02'"),
)


@pytest.mark.parametrize("status", ["published", "production", "superseded"])
@pytest.mark.parametrize("column,assignment", FROZEN_CHANGES)
def test_each_frozen_column_of_a_published_model_is_refused(
    fdb, status, column, assignment
):
    model_id = _model(fdb, status=status)
    with pytest.raises(
        psycopg.errors.RestrictViolation, match="definition cannot change"
    ):
        fdb.execute(
            f"UPDATE forecast.model_def SET {assignment} WHERE model_id = %s",
            (model_id,),
        )


@pytest.mark.parametrize("status", ["published", "production", "superseded"])
def test_a_published_model_cannot_return_to_draft_or_be_deleted(fdb, status):
    model_id = _model(fdb, status=status)
    frozen = psycopg.errors.RestrictViolation
    with pytest.raises(frozen, match="cannot return to draft"):
        fdb.execute(
            "UPDATE forecast.model_def SET status = 'draft', published_at = NULL "
            "WHERE model_id = %s",
            (model_id,),
        )
    with pytest.raises(frozen, match="cannot be deleted"):
        fdb.execute("DELETE FROM forecast.model_def WHERE model_id = %s", (model_id,))


@pytest.mark.parametrize("status", ["published", "production", "superseded"])
def test_a_published_models_series_are_frozen(fdb, status):
    model_id = _model(fdb)
    first, other = _series(fdb, "sec_vol_ewma"), _series(fdb, "sec_vol_garch_t")
    _attach(fdb, model_id, first)
    _set_status(fdb, model_id, status)
    frozen = psycopg.errors.RestrictViolation
    with pytest.raises(frozen, match="series cannot change"):
        _attach(fdb, model_id, other, position=1, role="challenger")
    with pytest.raises(frozen, match="series cannot change"):
        fdb.execute(
            "UPDATE forecast.model_series SET position = 5 WHERE model_id = %s",
            (model_id,),
        )
    with pytest.raises(frozen, match="series cannot change"):
        fdb.execute(
            "UPDATE forecast.model_series SET definition_version = '2' WHERE model_id = %s",
            (model_id,),
        )
    with pytest.raises(frozen, match="series cannot change"):
        fdb.execute(
            "DELETE FROM forecast.model_series WHERE model_id = %s", (model_id,)
        )
    # Nor can a draft's row be moved onto it, or its row moved off it.
    draft = _model(fdb, version="2", config_hash=HASH_B)
    _attach(fdb, draft, other)
    with pytest.raises(frozen, match="series cannot change"):
        fdb.execute(
            "UPDATE forecast.model_series SET model_id = %s, position = 1 "
            "WHERE model_id = %s",
            (model_id, draft),
        )
    with pytest.raises(frozen, match="series cannot change"):
        fdb.execute(
            "UPDATE forecast.model_series SET model_id = %s WHERE model_id = %s",
            (draft, model_id),
        )


def test_a_published_models_status_may_still_move_forward(fdb):
    model_id = _model(fdb, status="published")
    _set_status(fdb, model_id, "production")
    _set_status(fdb, model_id, "superseded")
    assert (
        fdb.fetchval(
            "SELECT status FROM forecast.model_def WHERE model_id = %s", (model_id,)
        )
        == "superseded"
    )


def test_stored_horizons_are_a_subset_of_those_served(fdb):
    _series(fdb, "sec_vol_har", horizons=(1, 5, 21, 63), stored=(5, 21))
    with pytest.raises(psycopg.errors.CheckViolation, match="stored_horizons"):
        _series(fdb, "sec_vol_bad", horizons=(1, 5, 21), stored=(63,))
    for code, horizons in (("sec_vol_zero", (0, 5)), ("sec_vol_null", (1, None))):
        with pytest.raises(psycopg.errors.CheckViolation, match="horizons"):
            _series(fdb, code, horizons=horizons)


def test_a_realized_series_has_no_horizon_and_a_series_is_not_its_own_benchmark(fdb):
    insert = """
        INSERT INTO forecast.series_def
               (code, name, target, level, method, unit, horizons, cadence,
                definition_ref, definition_version)
        VALUES (%s, %s, 'realized', 'security', 'yang_zhang', 'variance_per_session',
                %s, 'daily', 'norn.realized', '1')
        RETURNING series_id
        """
    series_id = fdb.fetchval(insert, ("sec_rv_yz_21", "YZ 21", []))
    with pytest.raises(psycopg.errors.CheckViolation, match="realized_horizons"):
        fdb.execute(insert, ("sec_rv_yz_63", "YZ 63", [63]))
    with pytest.raises(psycopg.errors.CheckViolation, match="benchmark"):
        fdb.execute(
            "UPDATE forecast.series_def SET benchmark_series_id = series_id "
            "WHERE series_id = %s",
            (series_id,),
        )


def test_a_series_is_retired_exactly_when_it_says_so(fdb):
    series_id = _series(fdb)
    with pytest.raises(psycopg.errors.CheckViolation, match="retired_at"):
        fdb.execute(
            "UPDATE forecast.series_def SET status = 'retired' WHERE series_id = %s",
            (series_id,),
        )
    fdb.execute(
        "UPDATE forecast.series_def SET status = 'retired', retired_at = now() "
        "WHERE series_id = %s",
        (series_id,),
    )
    with pytest.raises(psycopg.errors.CheckViolation, match="fu_model_ref"):
        fdb.execute(
            "UPDATE forecast.series_def SET fu_model_ref = 'us_equity_v1' "
            "WHERE series_id = %s",
            (series_id,),
        )


def test_an_asset_class_names_exactly_the_source_its_construction_needs(fdb):
    insert = """
        INSERT INTO forecast.asset_class_def
               (code, name, construction, proxy_aggregate_id, curve_series,
                duration_bucket, status)
        VALUES (%s, %s, %s, %s, %s, %s, 'active')
        """
    aggregate_id = fdb.fetchval(
        "INSERT INTO forecast.aggregate_def (code, name, kind, universe, weighting, "
        "definition, definition_version, status) VALUES ('us_market', 'US market', "
        "'market', 'common_stock', 'cap_prior_close', '{}', '1', 'active') "
        "RETURNING aggregate_id"
    )
    fdb.execute(insert, ("us_equity", "US equity", "aggregate", aggregate_id, [], None))
    fdb.execute(
        insert, ("ust_short", "UST 1-3y", "treasury_curve", None, ["DGS2"], "short")
    )
    fdb.execute(insert, ("cash", "Cash", "risk_free", None, ["DTB3"], None))
    for bad in (
        ("x1", "x", "aggregate", None, [], None),  # no aggregate
        ("x2", "x", "treasury_curve", None, ["DGS5"], None),  # no bucket
        ("x3", "x", "treasury_curve", None, [], "long"),  # no curve
        ("x4", "x", "risk_free", aggregate_id, ["DTB3"], None),  # stray aggregate
        ("x5", "x", "proxy_security", None, [], None),  # no security
    ):
        with pytest.raises(psycopg.errors.CheckViolation):
            fdb.execute(insert, bad)
    # A gated aggregate says what it waits on.
    with pytest.raises(psycopg.errors.CheckViolation, match="gate"):
        fdb.execute(
            "INSERT INTO forecast.aggregate_def (code, name, kind, universe, "
            "weighting, definition, definition_version, status) VALUES "
            "('us_sic_10', 'Mining', 'sector', 'common_stock', 'cap_prior_close', "
            "'{}', '1', 'gated')"
        )


# -- the run record -----------------------------------------------------------
def test_a_run_is_live_only_if_daily_and_a_claim_is_never_upgraded(fdb):
    model_id = _model(fdb)
    _run(fdb, model_id)  # daily, claimed live, live
    _run(fdb, model_id, claimed="live", provenance="backfilled")  # a failed claim
    _run(fdb, model_id, claimed="live", provenance="mixed")
    _run(
        fdb,
        model_id,
        run_type="backfill",
        claimed="backfilled",
        provenance="backfilled",
    )
    for run_type, claimed, provenance in (
        ("backfill", "backfilled", "live"),
        ("research", "backfilled", "mixed"),
        ("daily", "backfilled", "live"),  # upgraded
        ("daily", "backfilled", "mixed"),
    ):
        with pytest.raises(psycopg.errors.CheckViolation):
            _run(fdb, model_id, run_type, claimed, provenance)
    # A model run names its configuration; a realized-set run has none.
    with pytest.raises(psycopg.errors.CheckViolation, match="model_hash"):
        fdb.execute(
            "UPDATE forecast.run SET config_hash = NULL WHERE model_id = %s",
            (model_id,),
        )


def test_one_run_is_designated_per_model_and_origin(fdb):
    model_id = _model(fdb)
    first, second = _run(fdb, model_id), _run(fdb, model_id)
    insert = (
        "INSERT INTO forecast.designated_run (model_id, origin_date, run_id, "
        "provenance, reason) VALUES (%s, %s, %s, 'live', 'first')"
    )
    fdb.execute(insert, (model_id, "2026-12-01", first))
    fdb.execute(insert, (model_id, "2026-12-02", first))
    with pytest.raises(psycopg.errors.UniqueViolation):
        fdb.execute(insert, (model_id, "2026-12-02", second))
    # Designating the second run is a change of the row, with the run it replaced.
    with pytest.raises(psycopg.errors.CheckViolation, match="replaced"):
        fdb.execute(
            "UPDATE forecast.designated_run SET run_id = %s, reason = 'later_live' "
            "WHERE origin_date = '2026-12-02'",
            (second,),
        )
    fdb.execute(
        "UPDATE forecast.designated_run SET run_id = %s, replaced_run_id = %s, "
        "reason = 'later_live' WHERE origin_date = '2026-12-02'",
        (second, first),
    )


def test_one_realized_run_is_designated_per_origin(fdb):
    """model_id NULL is the realized set, and NULLs count as equal in the key:
    without that, every realized run could be designated for one origin."""
    first, second = _run(fdb), _run(fdb)
    insert = (
        "INSERT INTO forecast.designated_run (model_id, origin_date, run_id, "
        "provenance, reason) VALUES (NULL, '2026-12-02', %s, 'live', 'first')"
    )
    fdb.execute(insert, (first,))
    with pytest.raises(psycopg.errors.UniqueViolation):
        fdb.execute(insert, (second,))


def test_a_designations_reason_agrees_with_its_provenance(fdb):
    first, second = _run(fdb), _run(fdb)
    insert = (
        "INSERT INTO forecast.designated_run (model_id, origin_date, run_id, "
        "provenance, reason, replaced_run_id) VALUES (NULL, %s, %s, %s, %s, %s)"
    )
    fdb.execute(insert, ("2026-12-01", second, "live", "live_over_backfill", first))
    for day, provenance, reason in (
        ("2026-12-02", "backfilled", "live_over_backfill"),
        ("2026-12-03", "backfilled", "later_live"),
        ("2026-12-04", "live", "later_backfill"),
    ):
        with pytest.raises(psycopg.errors.CheckViolation):
            fdb.execute(insert, (day, second, provenance, reason, first))
    with pytest.raises(psycopg.errors.CheckViolation, match="not_itself"):
        fdb.execute(insert, ("2026-12-05", second, "live", "later_live", second))


def test_a_registered_file_stays_inside_the_store_and_its_dataset(fdb):
    model_id = _model(fdb)
    run_id = _run(fdb, model_id)
    insert = """
        INSERT INTO forecast.partition
               (run_id, dataset, model_id, year, path, sha256, row_count,
                date_from, date_to, columns)
        VALUES (%s, %s, %s, 2026, %s, %s, 10, '2026-12-01', '2026-12-02', '[]')
        """
    sha = "e" * 64
    fdb.execute(
        insert,
        (
            run_id,
            "security_realized",
            None,
            "security_realized/year=2026/a.parquet",
            sha,
        ),
    )
    fdb.execute(
        insert,
        (
            run_id,
            "security_state",
            model_id,
            f"security_state/model={model_id}/year=2026/a.parquet",
            sha,
        ),
    )
    for path in (
        "/etc/passwd",
        "security_realized/../../x.parquet",
        "../x.parquet",
        ".staging/r/security_realized/year=2026/b.parquet",
        "security_target/year=2026/b.parquet",  # another dataset's directory
    ):
        with pytest.raises(psycopg.errors.CheckViolation, match="ck_partition_path"):
            fdb.execute(insert, (run_id, "security_realized", None, path, sha))
    # The realized set's files have no model; every other dataset's has one.
    for dataset, model in (
        ("security_target", model_id),
        ("security_monthend", None),
        ("security_param", None),
    ):
        with pytest.raises(psycopg.errors.CheckViolation, match="ck_partition_model"):
            fdb.execute(
                insert, (run_id, dataset, model, f"{dataset}/year=2026/c.parquet", sha)
            )
    # A path is registered once, and a removed file is never current.
    with pytest.raises(psycopg.errors.UniqueViolation):
        fdb.execute(
            insert,
            (
                run_id,
                "security_realized",
                None,
                "security_realized/year=2026/a.parquet",
                sha,
            ),
        )
    with pytest.raises(psycopg.errors.CheckViolation, match="removed"):
        fdb.execute("UPDATE forecast.partition SET removed_at = now()")
    fdb.execute("UPDATE forecast.partition SET is_current = false, removed_at = now()")


# -- the small results ----------------------------------------------------------
def test_a_model_output_is_a_finite_number(fdb):
    model_id = _model(fdb)
    series_id = _series(fdb, "agg_vol_ewma")
    run_id = _run(fdb, model_id)
    insert = (
        "INSERT INTO forecast.aggregate_state (model_id, series_id, level, entity_id, "
        "origin_date, var_h1, run_id, provenance) "
        "VALUES (%s, %s, 'aggregate', 1, %s, %s::float8, %s, 'live')"
    )
    fdb.execute(insert, (model_id, series_id, "2026-12-01", "0.0001", run_id))
    for day, bad in (
        ("2026-12-02", "NaN"),
        ("2026-12-03", "Infinity"),
        ("2026-12-04", "0"),
        ("2026-12-05", "-0.0001"),
    ):
        with pytest.raises(psycopg.errors.CheckViolation, match="var_h1"):
            fdb.execute(insert, (model_id, series_id, day, bad, run_id))
    # A value that may be undefined is NULL, never NaN.
    with pytest.raises(psycopg.errors.CheckViolation, match="value_finite"):
        fdb.execute(
            "INSERT INTO forecast.diagnostic (run_id, scope, name, value) "
            "VALUES (%s, 'fit', 'ljung_box_sq_p', 'NaN')",
            (run_id,),
        )


def test_a_parameter_set_uses_only_data_known_at_its_refit(fdb):
    model_id = _model(fdb)
    series_id = _series(fdb, "agg_vol_garch_t")
    run_id = _run(fdb, model_id)
    insert = (
        "INSERT INTO forecast.param (model_id, series_id, level, entity_id, refit_date, "
        "training_start, training_end, n_obs, params, converged, run_id) "
        "VALUES (%s, %s, 'aggregate', 1, '2026-11-30', '2016-11-30', %s, 2520, "
        "'{\"omega\": 1e-6}', true, %s)"
    )
    fdb.execute(insert, (model_id, series_id, "2026-11-30", run_id))
    fdb.execute("DELETE FROM forecast.param")
    with pytest.raises(psycopg.errors.CheckViolation, match="training_end"):
        fdb.execute(insert, (model_id, series_id, "2026-12-01", run_id))


def test_a_covariance_row_holds_a_whole_finite_upper_triangle(fdb):
    model_id = _model(fdb, name="us_cma_v1")
    series_id = _series(fdb, "ac_cov_lw")
    run_id = _run(fdb, model_id)
    insert = """
        INSERT INTO forecast.asset_class_covariance
               (model_id, series_id, method, origin_date, n_classes, classes,
                packed_upper, n_months, shrinkage, psd_min_eig, run_id, provenance)
        VALUES (%s, %s, %s, %s, 3, %s, %s::float8[], 120, %s, 0.0001, %s, 'live')
        """
    good = ["0.002", "0.0001", "0", "0.003", "0.0002", "0.004"]
    fdb.execute(
        insert, (model_id, series_id, "lw", "2026-11-30", [1, 2, 3], good, 0.2, run_id)
    )
    for day, classes, packed, method, shrink in (
        ("2026-10-30", [1, 2, 3], good[:5], "lw", 0.2),  # short triangle
        ("2026-09-30", [1, 2], good, "lw", 0.2),  # classes disagree with n
        ("2026-08-31", [1, 2, 3], good[:5] + ["NaN"], "lw", 0.2),
        ("2026-07-31", [1, 2, 3], good[:5] + ["Infinity"], "lw", 0.2),
        ("2026-06-30", [1, 2, 3], good, "lw", None),  # LW without its shrinkage
        ("2026-05-29", [1, 2, 3], good, "ewma", 0.2),  # EWMA with one
    ):
        with pytest.raises(psycopg.errors.CheckViolation):
            fdb.execute(
                insert,
                (model_id, series_id, method, day, classes, packed, shrink, run_id),
            )


def test_a_pending_target_has_no_value_and_says_why(fdb):
    run_id = _run(fdb)
    insert = (
        "INSERT INTO forecast.aggregate_target (level, entity_id, origin_date, "
        "horizon_sessions, matured_on, realized_log_return, realized_variance, "
        "pending, pending_reason, n_members, n_members_pending, run_id) "
        "VALUES ('aggregate', 1, %s, 21, '2026-12-31', %s, %s, %s, %s, 500, %s, %s)"
    )
    fdb.execute(insert, ("2026-11-30", 0.01, 0.002, False, None, 0, run_id))
    fdb.execute(insert, ("2026-11-27", None, None, True, "member_pending", 1, run_id))
    for day, ret, var, pending, reason in (
        ("2026-11-26", 0.0, 0.0, True, "member_pending"),  # pending with a value
        ("2026-11-25", None, None, False, None),  # a blank that is not pending
        ("2026-11-24", None, None, True, None),  # pending without a reason
        ("2026-11-23", 0.01, None, False, None),  # half a value
    ):
        with pytest.raises(psycopg.errors.CheckViolation):
            fdb.execute(insert, (day, ret, var, pending, reason, 0, run_id))


def test_accuracy_is_one_row_per_key_even_when_pooled(fdb):
    model_id = _model(fdb)
    series_id = _series(fdb)
    run_id = _run(fdb, model_id)
    insert = (
        "INSERT INTO forecast.accuracy (model_id, series_id, horizon_sessions, level, "
        "entity_id, origin_month, measure, provenance, value, n, n_pending, n_refused, "
        "n_flagged_input, complete_through, run_id, computed_at) VALUES "
        "(%s, %s, 21, 'security', NULL, %s, 'qlike', 'live', 1.2, 100, 0, 0, 0, "
        "'2026-12-31', %s, now())"
    )
    fdb.execute(insert, (model_id, series_id, "2026-11-01", run_id))
    with pytest.raises(psycopg.errors.UniqueViolation):
        fdb.execute(insert, (model_id, series_id, "2026-11-01", run_id))
    with pytest.raises(psycopg.errors.CheckViolation, match="origin_month"):
        fdb.execute(insert, (model_id, series_id, "2026-11-02", run_id))


def test_a_diagnostic_is_one_row_per_key_even_with_no_date_or_entity(fdb):
    run_id = _run(fdb)
    insert = (
        "INSERT INTO forecast.diagnostic (run_id, scope, name, value) "
        "VALUES (%s, 'output', 'fallback_share', 0.01)"
    )
    fdb.execute(insert, (run_id,))
    with pytest.raises(psycopg.errors.UniqueViolation):
        fdb.execute(insert, (run_id,))


# -- the mart views -------------------------------------------------------------
def test_the_mart_views_read_what_the_tables_hold(fdb):
    model_id = _model(fdb, name="us_cma_v1", status="production")
    series_id = _series(fdb, "ac_cov_lw")
    _set_status(fdb, model_id, "production")
    run_id = _run(fdb, model_id)
    aggregate_id = fdb.fetchval(
        "INSERT INTO forecast.aggregate_def (code, name, kind, universe, weighting, "
        "definition, definition_version, status) VALUES ('us_market', 'US market', "
        "'market', 'common_stock', 'cap_prior_close', '{}', '1', 'active') "
        "RETURNING aggregate_id"
    )
    ids = [
        fdb.fetchval(
            "INSERT INTO forecast.asset_class_def (code, name, construction, "
            "proxy_aggregate_id, curve_series, status) VALUES (%s, %s, %s, %s, %s, "
            "'active') RETURNING asset_class_id",
            row,
        )
        for row in (
            ("us_equity", "US equity", "aggregate", aggregate_id, []),
            ("cash", "Cash", "risk_free", None, ["DTB3"]),
        )
    ]
    fdb.execute(
        "INSERT INTO forecast.asset_class_covariance (model_id, series_id, method, "
        "origin_date, n_classes, classes, packed_upper, n_months, shrinkage, "
        "psd_min_eig, run_id, provenance) VALUES (%s, %s, 'lw', '2026-11-30', 2, %s, "
        "ARRAY[0.002, 0.0, 0.00001], 120, 0.3, 0.00001, %s, 'backfilled')",
        (model_id, series_id, [ids[1], ids[0]], run_id),
    )
    row = fdb.fetchone("SELECT * FROM mart.v_forecast_asset_class_covariance")
    assert row["class_codes"] == ["cash", "us_equity"]  # matrix order, not id order
    assert row["model_name"] == "us_cma_v1" and row["series_code"] == "ac_cov_lw"
    proxy = fdb.fetchone(
        "SELECT * FROM mart.v_forecast_asset_class_def WHERE code = 'us_equity'"
    )
    assert proxy["proxy_aggregate_code"] == "us_market"
    run = fdb.fetchone("SELECT * FROM mart.v_forecast_run")
    assert str(run["run_id"]) == run_id
    # The seam leaves the operations tier's columns behind.
    assert not {
        "manifest",
        "inputs",
        "host",
        "artifact_sha256",
        "ingestion_run_id",
    } & set(run)
    model = fdb.fetchone("SELECT * FROM mart.v_forecast_model")
    # The configuration is served: duk derives horizons from it (ADR 0044).
    assert model["config"] == {"window": 2520} and model["series_code"] is None


def test_the_partition_view_holds_only_files_in_the_store(fdb):
    run_id = _run(fdb)
    for name, current, removed in (
        ("a", True, None),
        ("b", False, None),
        ("c", False, "now"),
    ):
        fdb.execute(
            "INSERT INTO forecast.partition (run_id, dataset, year, path, sha256, "
            "row_count, date_from, date_to, columns, is_current, removed_at) VALUES "
            "(%s, 'security_target', 2026, %s, %s, 1, '2026-12-01', '2026-12-01', "
            "'[]', %s, %s::timestamptz)",
            (
                run_id,
                f"security_target/year=2026/{name}.parquet",
                "f" * 64,
                current,
                removed,
            ),
        )
    paths = [
        r["path"] for r in fdb.fetchall("SELECT path FROM mart.v_forecast_partition")
    ]
    assert paths == ["security_target/year=2026/a.parquet"]


# -- the documentation the schema carries ---------------------------------------
def test_every_table_states_its_grain_and_every_column_is_commented(db):
    tables = db.fetchall("""
        SELECT c.relname, obj_description(c.oid, 'pg_class') AS comment
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'forecast' AND c.relkind = 'r'
        """)
    assert {t["relname"] for t in tables} == set(TABLES + LATER_TABLES)
    assert not [t["relname"] for t in tables if "Grain:" not in (t["comment"] or "")]
    uncommented = db.fetchall("""
        SELECT c.relname, a.attname
          FROM pg_attribute a
          JOIN pg_class c ON c.oid = a.attrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'forecast' AND c.relkind = 'r'
           AND a.attnum > 0 AND NOT a.attisdropped
           AND coalesce(col_description(c.oid, a.attnum), '') = ''
        """)
    assert not uncommented, uncommented
    views = db.fetchall("""
        SELECT c.relname, obj_description(c.oid, 'pg_class') AS comment
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'mart' AND c.relname LIKE 'v\\_forecast\\_%'
        """)
    assert sorted(f"mart.{v['relname']}" for v in views) == sorted(VIEWS + LATER_VIEWS)
    assert all(v["comment"] for v in views), views


def _dictionary_section(text: str, heading: str) -> str:
    """The text under a heading of doc/data_dictionary.md, up to the next one as high."""
    level = heading.split(" ", 1)[0]
    start = text.index(heading + "\n")
    rest = text[start + len(heading) :]
    ends = [rest.find("\n" + "#" * n + " ") for n in range(1, len(level) + 1)]
    ends = [e for e in ends if e >= 0]
    return rest[: min(ends)] if ends else rest


def test_the_data_dictionary_documents_every_table_column_and_view(db):
    """A2.1: the dictionary's forecast section names every column of every table,
    and its views section every column of every view, from the catalog itself."""
    text = DATA_DICTIONARY.read_text(encoding="utf-8")
    schema = _dictionary_section(text, "## Schema: `forecast`")
    views = _dictionary_section(text, "### The forecast platform's views (VIEWS)")
    columns = db.fetchall("""
        SELECT n.nspname, c.relname, a.attname
          FROM pg_attribute a
          JOIN pg_class c ON c.oid = a.attrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE ((n.nspname = 'forecast' AND c.relkind = 'r')
                OR (n.nspname = 'mart' AND c.relname LIKE 'v\\_forecast\\_%'))
           AND a.attnum > 0 AND NOT a.attisdropped
         ORDER BY 1, 2, a.attnum
        """)
    missing = []
    for r in columns:
        if r["nspname"] == "forecast":
            table = _dictionary_section(schema, f"#### `forecast.{r['relname']}`")
            if f"| `{r['attname']}` |" not in table:
                missing.append(f"forecast.{r['relname']}.{r['attname']}")
        else:
            row = next(
                (
                    ln
                    for ln in views.splitlines()
                    if ln.startswith(f"| `mart.{r['relname']}` |")
                ),
                "",
            )
            if f"`{r['attname']}`" not in row.rsplit("|", 2)[-2]:
                missing.append(f"mart.{r['relname']}.{r['attname']}")
    assert not missing, missing


# ---------------------------------------------------------------------------
# RV17: purely additive
# ---------------------------------------------------------------------------
# Everything a migration could alter, outside `forecast` and the new views. Each
# query returns rows that name objects by name, never by oid, so two snapshots of
# one database compare equal exactly when nothing outside changed.
_OUTSIDE = """
    n.nspname NOT IN ('forecast', 'pg_catalog', 'information_schema', 'pg_toast')
    AND n.nspname NOT LIKE 'pg\\_temp\\_%' AND n.nspname NOT LIKE 'pg\\_toast\\_temp\\_%'
"""
_NEW_VIEW = "(n.nspname = 'mart' AND c.relname LIKE 'v\\_forecast\\_%')"

CATALOG_QUERIES = {
    "schemas": f"""
        SELECT n.nspname, pg_get_userbyid(n.nspowner) AS owner, n.nspacl::text AS acl,
               obj_description(n.oid, 'pg_namespace') AS comment
          FROM pg_namespace n WHERE {_OUTSIDE}
    """,
    "relations": f"""
        SELECT n.nspname, c.relname, c.relkind, pg_get_userbyid(c.relowner) AS owner,
               c.relacl::text AS acl, c.reloptions::text AS options,
               c.relpersistence, c.relispartition, c.relrowsecurity,
               obj_description(c.oid, 'pg_class') AS comment,
               CASE WHEN c.relkind IN ('v', 'm') THEN pg_get_viewdef(c.oid) END AS def
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE {_OUTSIDE} AND NOT {_NEW_VIEW}
    """,
    "columns": f"""
        SELECT n.nspname, c.relname, a.attnum, a.attname,
               format_type(a.atttypid, a.atttypmod) AS type, a.attnotnull,
               pg_get_expr(d.adbin, d.adrelid) AS default, a.attidentity,
               a.attgenerated, a.attacl::text AS acl,
               col_description(c.oid, a.attnum) AS comment
          FROM pg_attribute a
          JOIN pg_class c ON c.oid = a.attrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
          LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
         WHERE {_OUTSIDE} AND NOT {_NEW_VIEW} AND a.attnum > 0 AND NOT a.attisdropped
    """,
    "constraints": f"""
        SELECT n.nspname, coalesce(c.relname, '') AS relname, k.conname, k.contype,
               pg_get_constraintdef(k.oid) AS def, k.convalidated
          FROM pg_constraint k
          JOIN pg_namespace n ON n.oid = k.connamespace
          LEFT JOIN pg_class c ON c.oid = k.conrelid
         WHERE {_OUTSIDE}
    """,
    "indexes": f"""
        SELECT n.nspname, i.relname, pg_get_indexdef(i.oid) AS def
          FROM pg_index x
          JOIN pg_class i ON i.oid = x.indexrelid
          JOIN pg_namespace n ON n.oid = i.relnamespace
         WHERE {_OUTSIDE}
    """,
    # Internal triggers are named by oid, so they are compared by what they do. The
    # ones the forecast tables' own foreign keys put on core.security and
    # ops.ingestion_run belong to those constraints (in `forecast`) and are left out.
    "triggers": f"""
        SELECT n.nspname, c.relname,
               CASE WHEN t.tgisinternal THEN kn.nspname || '.' || k.conname
                    ELSE t.tgname END AS name,
               t.tgtype, t.tgenabled, t.tgfoid::regprocedure::text AS function,
               CASE WHEN t.tgisinternal THEN NULL ELSE pg_get_triggerdef(t.oid) END AS def
          FROM pg_trigger t
          JOIN pg_class c ON c.oid = t.tgrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
          LEFT JOIN pg_constraint k ON k.oid = t.tgconstraint
          LEFT JOIN pg_namespace kn ON kn.oid = k.connamespace
         WHERE {_OUTSIDE} AND coalesce(kn.nspname, '') <> 'forecast'
    """,
    "functions": f"""
        SELECT n.nspname, p.proname,
               pg_get_function_identity_arguments(p.oid) AS args,
               pg_get_function_result(p.oid) AS result, md5(p.prosrc) AS src,
               p.prosecdef, p.provolatile, p.proacl::text AS acl,
               pg_get_userbyid(p.proowner) AS owner, p.proconfig::text AS config,
               obj_description(p.oid, 'pg_proc') AS comment
          FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE {_OUTSIDE}
    """,
    "default_privileges": """
        SELECT pg_get_userbyid(d.defaclrole) AS role, coalesce(n.nspname, '') AS nspname,
               d.defaclobjtype, d.defaclacl::text AS acl
          FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace
         WHERE coalesce(n.nspname, '') <> 'forecast'
    """,
    "policies": f"""
        SELECT n.nspname, c.relname, p.polname, p.polcmd, p.polpermissive,
               pg_get_expr(p.polqual, p.polrelid) AS qual
          FROM pg_policy p
          JOIN pg_class c ON c.oid = p.polrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE {_OUTSIDE}
    """,
    "roles": """
        SELECT rolname, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin,
               rolbypassrls FROM pg_roles WHERE rolname LIKE 'fafnir%'
    """,
    "memberships": """
        SELECT r.rolname AS role, u.rolname AS member
          FROM pg_auth_members a
          JOIN pg_roles r ON r.oid = a.roleid
          JOIN pg_roles u ON u.oid = a.member
         WHERE r.rolname LIKE 'fafnir%'
    """,
    "extensions": "SELECT extname, extversion FROM pg_extension",
}


def _catalog(dsn: str) -> dict:
    with Database(dsn, autocommit=True) as db:
        return {
            name: sorted(tuple(str(v) for v in r.values()) for r in db.fetchall(query))
            for name, query in CATALOG_QUERIES.items()
        }


def _forecast_objects(dsn: str) -> tuple[int, int]:
    """(tables in `forecast`, mart.v_forecast_* views)."""
    with Database(dsn, autocommit=True) as db:
        return (
            db.fetchval("SELECT count(*) FROM pg_tables WHERE schemaname = 'forecast'"),
            db.fetchval(
                "SELECT count(*) FROM pg_views WHERE schemaname = 'mart' "
                "AND viewname LIKE 'v\\_forecast\\_%'"
            ),
        )


def _diff(before: dict, after: dict) -> dict:
    out = {}
    for key in before:
        gone = sorted(set(before[key]) - set(after[key]))
        new = sorted(set(after[key]) - set(before[key]))
        if gone or new:
            out[key] = {"gone": gone[:5], "new": new[:5]}
    return out


def _round_trip(dsn: str) -> None:
    """Up, down and up again from the migration before this one, comparing the
    catalog outside the forecast objects at each step."""
    version = _version()
    before = _catalog(dsn)
    assert _forecast_objects(dsn) == (0, 0)

    assert m.migrate(dsn, target=version) == [version]
    assert _forecast_objects(dsn) == (len(TABLES), len(VIEWS))
    up = _catalog(dsn)
    assert _diff(before, up) == {}, "the up migration changed what exists"

    assert m.rollback(dsn, steps=1) == [version]
    assert _forecast_objects(dsn) == (0, 0)
    down = _catalog(dsn)
    assert _diff(before, down) == {}, "the down migration left something behind"

    assert m.migrate(dsn, target=version) == [version]
    assert _catalog(dsn) == up
    assert _forecast_objects(dsn) == (len(TABLES), len(VIEWS))


def test_the_catalog_snapshot_sees_a_change_outside_forecast(migrated_dsn):
    """The comparison below proves something only if it can fail: an ALTER of an
    existing object is a difference it reports."""
    before = _catalog(migrated_dsn)
    with Database(migrated_dsn, autocommit=True) as db:
        attnum = db.fetchval(
            "SELECT attnum FROM pg_attribute WHERE attrelid = 'core.security'::regclass "
            "AND attname = 'beta'"
        )
        comment = db.fetchval(
            "SELECT col_description('core.security'::regclass, %s)", (attnum,)
        )
        probe = sql.SQL("COMMENT ON COLUMN core.security.beta IS {}")
        db.execute(probe.format(sql.Literal(f"{comment} (probe)")).as_string(db.conn))
        try:
            assert "columns" in _diff(before, _catalog(migrated_dsn))
        finally:
            db.execute(probe.format(sql.Literal(comment)).as_string(db.conn))
    assert _catalog(migrated_dsn) == before


def test_up_down_up_on_a_database_at_the_migration_before(db, migrated_dsn):
    """The upgrade path a warehouse takes: a database that holds data at the
    migration before this one. Nothing outside the forecast objects changes, and
    the rows already there come through untouched."""
    from test.fafnir import upgrade_rows

    version = _version()
    later = [
        v
        for v, _, state in m.status(migrated_dsn)
        if v >= version and state == "applied"
    ]
    m.rollback(migrated_dsn, steps=len(later))
    try:
        sid = db.fetchval(
            "INSERT INTO core.security (primary_symbol, company_name) "
            "VALUES ('ZZFC', 'Forecast Probe') RETURNING security_id"
        )
        db.execute(
            "INSERT INTO ops.ingestion_run (source, endpoint, status) "
            "VALUES ('fmp', 'probe', 'success')"
        )
        tables = ("core.security", "ops.ingestion_run")
        rows = upgrade_rows.snapshot(db, tables)
        _round_trip(migrated_dsn)
        now, then = upgrade_rows.on_shared_columns(
            upgrade_rows.snapshot(db, tables), rows
        )
        assert now == then
        assert sid is not None
    finally:
        m.migrate(migrated_dsn)


def test_up_down_up_on_a_fresh_database(migrated_dsn):
    """From nothing to the migration before, then this one up, down and up."""
    admin_dsn = os.environ["FAFNIR_TEST_DSN"]
    with Database(admin_dsn, autocommit=True) as admin:
        row = admin.fetchone(
            "SELECT rolsuper, rolcreatedb FROM pg_roles WHERE rolname = current_user"
        )
        if not (row and (row["rolsuper"] or row["rolcreatedb"])):
            pytest.skip("the test DSN's role cannot create a database")
        name = admin.fetchval("SELECT current_database()") + "_forecast_rt"
        admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin.execute(f'CREATE DATABASE "{name}"')
    parts = conninfo_to_dict(admin_dsn)
    parts["dbname"] = name
    fresh = make_conninfo(**parts)
    try:
        before = [
            mig.version for mig in m.discover_migrations() if mig.version < _version()
        ]
        assert m.migrate(fresh, target=before[-1]) == before
        _round_trip(fresh)
    finally:
        with Database(admin_dsn, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
