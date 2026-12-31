"""
Integration tests for the privileges the migrations actually require.

These exist because the ordinary suite cannot catch the failure they guard: the
CI Postgres service role is a superuser, so migrations always take the privileged
path there. Migration 0001 was for a long time unappliable by a non-superuser
(COMMENT ON ROLE requires it) and the suite stayed green throughout. Each test
below provisions its own unprivileged role and migrates a scratch database as
that role, which is the arrangement a least-privilege install actually uses.

Skipped automatically when FAFNIR_TEST_DSN's role cannot create roles/databases.
"""

from __future__ import annotations

import os

import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from fafnir.db import migrate as m
from fafnir.db.connection import Database

pytestmark = pytest.mark.integration

TEST_DSN = os.environ.get("FAFNIR_TEST_DSN", "")

LP_ROLE = "fafnir_lp_test_owner"
LP_PASSWORD = "lp_test_password"
LP_DB = "fafnir_lp_test"
# 0021 adds fafnir_ops, and like the other three it will not create itself without
# CREATEROLE -- so the fixture pre-creates it exactly as install_hetzner.md §3.5
# does. Its NOLOGIN default is overridden here only for the member role below;
# fafnir_ops itself stays a group that holds grants.
FAFNIR_ROLES = ("fafnir_ingest", "fafnir_read", "fafnir_app", "fafnir_ops")

# A login role that is a MEMBER of fafnir_app, rather than fafnir_app itself.
#
# Two reasons. Practically, fafnir_app has no password, and a test DSN pointed at
# a password-authenticated server (CI's, and any real install) cannot log in as
# it -- giving the shared role a password to suit a test would be worse. But it is
# also the more faithful test: ADR 0008 deploys exactly this shape, per person and
# per agent (`CREATE ROLE rob LOGIN IN ROLE fafnir_app`), so what is asserted here
# is what a laptop or an MCP server actually connects as.
APP_MEMBER_ROLE = "fafnir_app_member_test"
APP_MEMBER_PASSWORD = "app_member_test_password"

# The same shape one tier up: what an on-host operations agent connects as
# (`CREATE ROLE claude_ops LOGIN IN ROLE fafnir_ops`, ADR 0010). Kept separate from
# APP_MEMBER_ROLE because the whole point of the tier is that the two see different
# things, which only two live connections can demonstrate.
OPS_MEMBER_ROLE = "fafnir_ops_member_test"
OPS_MEMBER_PASSWORD = "ops_member_test_password"


def _admin() -> Database:
    return Database(TEST_DSN, autocommit=True)


def _can_provision() -> bool:
    """True when the test DSN's role may create roles and databases."""
    with _admin() as db:
        row = db.fetchone(
            "SELECT rolsuper, rolcreaterole, rolcreatedb FROM pg_roles "
            "WHERE rolname = current_user"
        )
    if row is None:
        return False
    return bool(row["rolsuper"] or (row["rolcreaterole"] and row["rolcreatedb"]))


def _lp_dsn() -> str:
    """The test DSN rewritten to connect as the unprivileged role to its own db."""
    parts = conninfo_to_dict(TEST_DSN)
    parts.update(user=LP_ROLE, password=LP_PASSWORD, dbname=LP_DB)
    return make_conninfo(**parts)


@pytest.fixture()
def least_privilege_dsn():
    """A scratch database owned by a NOSUPERUSER / NOCREATEROLE role."""
    if not TEST_DSN or not _can_provision():
        pytest.skip("test DSN role cannot create roles/databases")

    with _admin() as db:
        # The migration grants to these three and will not create them itself
        # without CREATEROLE, exactly as a real install pre-creates them.
        for role in FAFNIR_ROLES:
            if not db.fetchval("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)):
                # fafnir_ops is a group that holds grants, never a principal that
                # connects (ADR 0010) -- per-agent roles are members of it. The
                # other three keep LOGIN because deployments do connect as them.
                login = "NOLOGIN" if role == "fafnir_ops" else "LOGIN"
                db.execute(f"CREATE ROLE {role} {login}")
        # Inherits fafnir_app's grants and nothing else; password so it can log
        # in over TCP the way CI and every real install authenticate.
        if not db.fetchval(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (APP_MEMBER_ROLE,)
        ):
            db.execute(
                f"CREATE ROLE {APP_MEMBER_ROLE} LOGIN PASSWORD "
                f"'{APP_MEMBER_PASSWORD}' IN ROLE fafnir_app"
            )
        else:
            db.execute(
                f"ALTER ROLE {APP_MEMBER_ROLE} LOGIN PASSWORD "
                f"'{APP_MEMBER_PASSWORD}'"
            )
            db.execute(f"GRANT fafnir_app TO {APP_MEMBER_ROLE}")
        if not db.fetchval(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (OPS_MEMBER_ROLE,)
        ):
            db.execute(
                f"CREATE ROLE {OPS_MEMBER_ROLE} LOGIN PASSWORD "
                f"'{OPS_MEMBER_PASSWORD}' IN ROLE fafnir_ops"
            )
        else:
            db.execute(
                f"ALTER ROLE {OPS_MEMBER_ROLE} LOGIN PASSWORD "
                f"'{OPS_MEMBER_PASSWORD}'"
            )
            db.execute(f"GRANT fafnir_ops TO {OPS_MEMBER_ROLE}")

        db.execute(f"DROP DATABASE IF EXISTS {LP_DB}")
        if not db.fetchval("SELECT 1 FROM pg_roles WHERE rolname = %s", (LP_ROLE,)):
            db.execute(
                f"CREATE ROLE {LP_ROLE} LOGIN PASSWORD '{LP_PASSWORD}' "
                f"NOSUPERUSER NOCREATEROLE NOCREATEDB"
            )
        else:
            db.execute(f"ALTER ROLE {LP_ROLE} NOSUPERUSER NOCREATEROLE NOCREATEDB")
        db.execute(f"CREATE DATABASE {LP_DB} OWNER {LP_ROLE}")

    try:
        yield _lp_dsn()
    finally:
        with _admin() as db:
            db.execute(f"DROP DATABASE IF EXISTS {LP_DB}")


def test_migrations_apply_as_a_non_superuser_owner(least_privilege_dsn):
    """The whole schema must be installable without granting superuser."""
    with Database(least_privilege_dsn, autocommit=True) as db:
        row = db.fetchone(
            "SELECT rolsuper, rolcreaterole FROM pg_roles WHERE rolname = current_user"
        )
    assert row == {"rolsuper": False, "rolcreaterole": False}, row

    applied = m.migrate(least_privilege_dsn)

    assert applied, "no migrations applied"
    states = m.status(least_privilege_dsn)
    assert all(state == "applied" for _, _, state in states), states


def test_non_superuser_owner_can_create_partitions(least_privilege_dsn):
    """
    Ownership is the reason migrations run as this role rather than as postgres:
    the nightly `fafnir db ensure-horizon` attaches partitions to
    core.daily_price, which only the owner of the parent table may do.
    """
    from fafnir.db import maintenance

    m.migrate(least_privilege_dsn)
    with Database(least_privilege_dsn, autocommit=True) as db:
        created = maintenance.ensure_year_partition(db, 2035)
        assert created
        assert db.fetchval("SELECT 1 FROM pg_class WHERE relname = 'daily_price_y2035'")


def test_skipped_role_comments_are_reported(least_privilege_dsn, caplog):
    """
    The role comments cannot be set without superuser, so they are skipped -- but
    the operator has to be told. psycopg drops server messages unless a handler is
    registered, so this asserts the warning actually reaches the log.
    """
    with caplog.at_level("WARNING"):
        m.migrate(least_privilege_dsn)

    assert any(
        "skipped COMMENT ON ROLE" in record.getMessage() for record in caplog.records
    ), [r.getMessage() for r in caplog.records]


# ---------------------------------------------------------------------------
# The mart read seam (migration 0020, ADR 0008 §4 / ADR 0009)
#
# These are the tests the `ph`-as-fafnir_app breakage survived for want of. The
# grants alone do not tell you whether duk can run: `fafnir_app` held SELECT on
# core's TABLES via default privileges the whole time and still could not read
# them, because it has no USAGE on the schema. Only an actual SELECT as that role
# answers the question, so that is what these do.
# ---------------------------------------------------------------------------

# The forecast schema (the forecast_schema migration, ADR 0038; VM-A2): its
# seventeen tables and the sixteen mart views over them, and the cross-checks table
# and view (0068).
FORECAST_TABLES = (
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
    "cma_implied",
    "asset_class_covariance",
    "aggregate_target",
    "pending_target",
    "accuracy",
    "diagnostic",
)
FORECAST_VIEWS = (
    "model",
    "series",
    "aggregate_def",
    "asset_class_def",
    "run",
    "designated_run",
    "partition",
    "run_partition",
    "param",
    "aggregate_state",
    "aggregate_forecast",
    "cma",
    "cma_implied",
    "asset_class_covariance",
    "aggregate_target",
    "pending_target",
    "accuracy",
    "diagnostic",
)

# Every relation duk's db datasource reads. If duk grows a read, it goes here --
# that is the point of the list.
DUK_MART_RELATIONS = (
    "mart.v_symbol_lookup",
    "mart.v_daily_price_raw",
    "mart.v_daily_price_adjusted",
    "mart.v_security_profile",
    "mart.v_security_price_coverage",
    "mart.v_security_action_summary",
    "mart.v_security_dq_open",
    "mart.security_latest",
    "ref.sector",
    "ref.industry",
)

# Relations a fafnir_app client other than duk reads. Each is a mart view added
# for that client; if one is dropped or renamed, the client breaks on a mart-only
# role exactly as `ph` once did.
CLIENT_MART_RELATIONS = (
    # portable's `pt ca sync`: corporate actions at event grain (#174).
    "mart.v_corporate_action",
    # research readers (MCP `sql_read`, notebooks): why a security stopped trading
    # and who acquired it, without core.vendor_* (#79).
    "mart.v_security_lifecycle",
    # the same readers: the fundamentals taxonomy, so a mart reader can tell a flow
    # from a stock in the statement views (#87, #95).
    "ref.statement_line_item",
    # the statements, point in time and TTM (0036, #95): every version, and today's.
    "mart.v_income_statement_versions",
    "mart.v_balance_sheet_versions",
    "mart.v_cash_flow_statement_versions",
    "mart.v_statements_current",
    "mart.v_fundamentals_ttm",
    # SF1's share factor per income version (0042): the one key of extra mart reads.
    "mart.v_share_factor_versions",
    # The factor platform's seam (0049, ADR 0024): the registry, the run record and
    # the small results. `factor` itself is in FORBIDDEN_TO_APP.
    "mart.v_factor_def",
    "mart.v_factor_model",
    "mart.v_factor_run",
    "mart.v_factor_return",
    "mart.v_factor_regression_stat",
    "mart.v_factor_covariance",
    "mart.v_factor_index_level",
    "mart.v_factor_diagnostic",
    "mart.v_factor_partition",
    "mart.v_factor_current_run",
    # Treasury rates (0050, ADR 0027): the curve duk yc reads, every vintage of it,
    # and the state a bulk read's lineage block reports.
    "mart.v_treasury_rate",
    "mart.v_treasury_rate_vintage",
    "mart.v_treasury_rate_state",
    # Classification history (0052, ADR 0028): the intervals, their state for a
    # lineage block, and the industry map versions.
    "mart.v_classification_history",
    "mart.v_classification_state",
    "mart.v_industry_map_version",
    # The bulk panel reads (0053, ADR 0025): the bars with their load, the line
    # items unpivoted, the universe and the input state.
    "mart.v_daily_price_lineage",
    "mart.v_statement_item_versions",
    "mart.v_security_universe",
    "mart.v_panel_input_state",
    # SEC filings and the attribute snapshot (0054, ADR 0030): each security's CIK,
    # its landed EDGAR headers, and its recorded attributes.
    "mart.v_security_cik",
    "mart.v_security_filing",
    "mart.v_security_attribute_snapshot",
    # The model configuration (0055, M7): config.artifact declares how each style's
    # transformed exposure is served.
    "mart.v_factor_model_config",
    # The indicator reads (0058, EI-4) that `duk macro`, the API and MCP serve
    # (EI-6), and what serving them added (0061): each series' licence as served,
    # and the release calendar.
    "mart.v_indicator_series",
    "mart.v_indicator_state",
    "mart.v_indicator_classification",
    "mart.v_indicator_lifecycle",
    "mart.v_indicator_licence",
    "mart.v_indicator_release_calendar",
    # The forecast platform's seam (the forecast_schema migration, ADR 0038): norn
    # reads as norn_app, a fafnir_app member. `forecast` itself is in
    # FORBIDDEN_TO_APP.
    *(f"mart.v_forecast_{v}" for v in FORECAST_VIEWS),
    # The regime runs (0065, ADR 0036): the model versions, the runs, their
    # probabilities and the real-time path that duk macro regime, the API and MCP
    # serve.
    "mart.v_regime_model",
    "mart.v_regime_run",
    "mart.v_regime_probability",
    "mart.v_regime_realtime",
    # FINRA short interest (0077): the files held, their rows matched to securities,
    # and the latest version of each settlement date.
    "mart.v_short_interest_file",
    "mart.v_short_interest_versions",
    "mart.v_short_interest",
    # TIPS (0078, ADR 0046): `duk tips` reads them.
    "mart.v_tips_security",
    "mart.v_tips_auction",
    "mart.v_tips_reference_cpi",
    "mart.v_tips_price",
    "mart.v_tips_price_estimate",
    "mart.v_tips_state",
    # Funds' splits (0079, ADR 0047): `duk fund mix` reads them.
    "mart.v_fund_mix",
    "mart.v_fund_mix_state",
)

# The statement functions (0036, #95) and the factor panel's (0037, #100). Not
# relations, so not in the lists above: a mart reader calls them, and EXECUTE is
# granted to the read roles, not to PUBLIC.
STATEMENT_FUNCTIONS = (
    "mart.fn_statements_as_of(current_date)",
    "mart.fn_statements_as_of(current_date, now())",
    "mart.fn_fundamentals_ttm(current_date)",
    "mart.fn_fundamental_panel(ARRAY[current_date])",
    "mart.fn_fundamental_snapshot(current_date)",
    "mart.fn_ratio(1, 2)",
    "mart.fn_growth(2, 1)",
    # Daily market cap (0042): duk mc, ph --mcap and the MCP tool call it.
    "mart.fn_daily_market_cap(ARRAY[1]::bigint[], current_date - 30, current_date)",
)

# The Treasury rate functions (0050): the curve as known on a date, and the
# risk-free return. On the same terms as the statement functions.
RATE_FUNCTIONS = (
    "mart.fn_treasury_rate_as_of(current_date)",
    "mart.fn_risk_free(current_date - 30, current_date)",
    # The classification in force on a date (0052).
    "mart.fn_classification_as_of(current_date, NULL)",
    # The total-return panel (0053): every security, a month.
    "mart.fn_total_return_panel(current_date - 30, current_date)",
    # Adjusted open, high, low and close (0056, ADR 0041): every security, a month.
    "mart.fn_bars_panel(current_date - 30, current_date)",
    # The data-quality flags on bars, open or resolved (0066, ADR 0042 §1).
    "mart.fn_dq_flags_panel(current_date - 30, current_date)",
    # FINRA short interest (0077): the schedule, and what was known on a date.
    "mart.fn_short_interest_schedule(current_date - 30, current_date)",
    "mart.fn_short_interest_as_of(current_date)",
    # Treasury's index ratio (0078).
    "mart.fn_tips_index_ratio(2, 1)",
)

# What the seam must NOT reach. core.daily_price is the one that matters most: it
# is readable through mart.v_daily_price_raw and must not be readable directly, or
# the view is decoration rather than a boundary.
FORBIDDEN_TO_APP = (
    "core.daily_price",
    "core.symbol_xref",
    "core.security",
    "core.corporate_action",
    "ops.data_quality_flag",
    "landing.fmp_raw",
    "landing.sharadar_file",
    "core.vendor_security",
    "core.security_vendor_xref",
    "core.vendor_security_event",
    "core.security_vendor_rejection",
    # The statements (0035, #87): mart views expose them (#95), never the tables.
    "core.income_statement",
    "core.balance_sheet",
    "core.cash_flow_statement",
    # The factor schema (0049): mart.v_factor_* expose it, and factor.run's manifest
    # and input lineage are the operations tier's alone.
    "factor.factor_def",
    "factor.model_def",
    "factor.run",
    "factor.partition",
    "factor.factor_return",
    "factor.factor_covariance",
    # The economic series (0050): mart.v_treasury_rate* expose the rates.
    "core.economic_series",
    "core.economic_observation",
    # The classification history and the headers it is built from (0052):
    # mart.v_classification_history exposes the intervals.
    "core.security_classification_history",
    "landing.edgar_filing_header",
    # The fund holdings (0076): no mart view exposes them yet (ADR 0045 §8).
    "landing.nport_filing",
    "core.fund_identity",
    "core.fund_report",
    "core.fund_holding",
    "core.issuer_identifier",
    # The short interest archive (0077): mart.v_short_interest* expose it.
    "landing.short_interest_file",
    "landing.short_interest",
    # The attribute snapshot (0054): mart.v_security_attribute_snapshot exposes it.
    "core.security_attribute_snapshot",
    # The indicator registry (0057): its reads are mart objects (EI-4), never the
    # tables, which hold third-party series too (ADR 0034 §4).
    "core.indicator_series",
    "core.indicator_vintage",
    "core.indicator_event",
    "landing.economic_payload",
    # The release calendar (0057): mart.v_indicator_release_calendar exposes it
    # (0061).
    "core.indicator_release",
    "core.indicator_release_date",
    # The forecast schema: mart.v_forecast_* expose it, and forecast.run's manifest
    # and input lineage are the operations tier's alone.
    *(f"forecast.{t}" for t in FORECAST_TABLES),
    # The regime tables (0065): mart.v_regime_* expose them, and a run's manifest
    # and input lineage are the operations tier's alone.
    "core.regime_model",
    "core.regime_run",
    "core.regime_probability",
    # TIPS (0078): mart.v_tips_* expose them, but for the curve, an input only.
    "core.tips_security",
    "core.tips_price",
    "core.tips_price_estimate",
    "core.tips_real_curve",
    # Funds' splits (0079): mart.v_fund_mix exposes them.
    "core.fund_mix",
    "core.fund_mix_weight",
)


def _as_app_dsn(dsn: str) -> str:
    """The LP database, connected to as a member of fafnir_app."""
    parts = conninfo_to_dict(dsn)
    parts.update(user=APP_MEMBER_ROLE, password=APP_MEMBER_PASSWORD)
    return make_conninfo(**parts)


def _migrate_and_open_as_app(dsn: str):
    """Migrate the LP database, then open it as the fafnir_app member.

    CONNECT is granted explicitly rather than relying on PUBLIC's default: an
    installation that has revoked it should still be able to run this test, and
    the grant says out loud what the role needs.
    """
    m.migrate(dsn)
    with Database(dsn, autocommit=True) as owner:
        owner.execute(f"GRANT CONNECT ON DATABASE {LP_DB} TO fafnir_app")
    return Database(_as_app_dsn(dsn), autocommit=True)


def test_fafnir_app_can_read_every_relation_duk_uses(least_privilege_dsn):
    """duk connects as a mart-only role (ADR 0008), so every relation it names
    must be readable by a member of `fafnir_app` -- including the views 0020
    added."""
    failures = []
    with _migrate_and_open_as_app(least_privilege_dsn) as app:
        for relation in DUK_MART_RELATIONS:
            try:
                app.fetchval(f"SELECT count(*) FROM {relation}")
            except Exception as exc:  # noqa: BLE001 -- the message is the report
                failures.append(f"{relation}: {type(exc).__name__}: {exc}")
    assert not failures, "fafnir_app cannot read:\n  " + "\n  ".join(failures)


def test_fafnir_app_can_read_every_relation_other_clients_use(least_privilege_dsn):
    """The same promise as above, for the views added for clients that are not duk
    -- mart.v_corporate_action for portable (#174). The table beneath it is in
    FORBIDDEN_TO_APP, so the two together say the view is the only way in."""
    failures = []
    with _migrate_and_open_as_app(least_privilege_dsn) as app:
        for relation in CLIENT_MART_RELATIONS:
            try:
                app.fetchval(f"SELECT count(*) FROM {relation}")
            except Exception as exc:  # noqa: BLE001 -- the message is the report
                failures.append(f"{relation}: {type(exc).__name__}: {exc}")
    assert not failures, "fafnir_app cannot read:\n  " + "\n  ".join(failures)


def test_fafnir_app_still_cannot_reach_core_ops_or_landing(least_privilege_dsn):
    """The other half of the argument for definer-rights views.

    A mart view readable by `fafnir_app` is only a boundary if the underlying
    table is not. If this test ever fails, the seam has been widened by a stray
    GRANT and mart.v_security_dq_open stopped being a narrowing of the DQ queue.
    """
    reachable = []
    with _migrate_and_open_as_app(least_privilege_dsn) as app:
        for relation in FORBIDDEN_TO_APP:
            try:
                app.fetchval(f"SELECT count(*) FROM {relation}")
                reachable.append(relation)
            except Exception:  # noqa: BLE001 -- denial is the expected outcome
                pass
    assert not reachable, f"fafnir_app should not reach: {reachable}"


def test_fafnir_app_can_call_the_statement_functions(least_privilege_dsn):
    """A mart-only role reads the statements point in time through the functions:
    they run with its rights and read only definer-rights mart views (0036)."""
    failures = []
    with _migrate_and_open_as_app(least_privilege_dsn) as app:
        for call in STATEMENT_FUNCTIONS:
            try:
                app.fetchval(f"SELECT count(*) FROM {call}")
            except Exception as exc:  # noqa: BLE001 -- the message is the report
                failures.append(f"{call}: {type(exc).__name__}: {exc}")
    assert not failures, "fafnir_app cannot call:\n  " + "\n  ".join(failures)


def test_fafnir_app_can_call_the_rate_functions_and_public_cannot(
    least_privilege_dsn,
):
    """The curve as of a date and the risk-free return are plain functions over
    definer-rights mart views and ref (0050): a mart-only role calls them, PUBLIC
    does not, and the views beneath them are not security_invoker."""
    failures = []
    with _migrate_and_open_as_app(least_privilege_dsn) as app:
        for call in RATE_FUNCTIONS:
            try:
                app.fetchval(f"SELECT count(*) FROM {call}")
            except Exception as exc:  # noqa: BLE001 -- the message is the report
                failures.append(f"{call}: {type(exc).__name__}: {exc}")
    assert not failures, "fafnir_app cannot call:\n  " + "\n  ".join(failures)
    with Database(least_privilege_dsn, autocommit=True) as owner:
        rows = owner.fetchall("""
            SELECT p.proname,
                   has_function_privilege('public', p.oid, 'EXECUTE') AS public_can,
                   has_function_privilege('fafnir_app', p.oid, 'EXECUTE') AS app_can,
                   p.prosecdef AS definer
              FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'mart'
               AND p.proname IN ('fn_treasury_rate_as_of', 'fn_risk_free',
                                 'fn_classification_as_of',
                                 'fn_total_return_panel', 'fn_bars_panel',
                                 'fn_dq_flags_panel',
                                 'fn_short_interest_schedule',
                                 'fn_short_interest_as_of',
                                 'fn_tips_index_ratio')
            """)
        assert len(rows) == len(RATE_FUNCTIONS)
        assert all(r["app_can"] and not r["public_can"] for r in rows), rows
        assert not any(r["definer"] for r in rows), rows
        invoker = owner.fetchall("""
            SELECT c.relname FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'mart'
               AND (left(c.relname, 15) = 'v_treasury_rate'
                    OR left(c.relname, 16) = 'v_classification'
                    OR left(c.relname, 7) = 'v_tips_'
                    OR left(c.relname, 10) = 'v_fund_mix'
                    OR c.relname IN ('v_industry_map_version',
                                     'v_daily_price_lineage',
                                     'v_statement_item_versions',
                                     'v_security_universe', 'v_panel_input_state',
                                     'v_security_cik', 'v_security_filing',
                                     'v_security_attribute_snapshot',
                                     'v_factor_model_config', 'v_dq_flag_bar',
                                     'v_short_interest_file',
                                     'v_short_interest_versions',
                                     'v_short_interest'))
               AND coalesce(c.reloptions::text, '') LIKE '%security_invoker=true%'
            """)
        assert not invoker, invoker
        # fafnir_ingest writes the two tables and fafnir_read reads them (0001's
        # default privileges); neither is granted anything by name.
        for role, privilege, expected in (
            ("fafnir_ingest", "INSERT", True),
            ("fafnir_read", "SELECT", True),
            ("fafnir_read", "INSERT", False),
            ("fafnir_app", "SELECT", False),
        ):
            for table in ("core.economic_series", "core.economic_observation"):
                usable = owner.fetchval(
                    "SELECT has_table_privilege(%s, %s, %s) "
                    "AND has_schema_privilege(%s, 'core', 'USAGE')",
                    (role, table, privilege, role),
                )
                assert usable is expected, (role, privilege, table)


def test_fafnir_app_can_read_the_factor_panel(least_privilege_dsn):
    """The panel is created empty and filled by `fafnir db refresh-marts` as the
    owner (0037, #100); then a mart-only role reads it. Not in
    CLIENT_MART_RELATIONS: before the first refresh a read of it is refused."""
    with _migrate_and_open_as_app(least_privilege_dsn) as app:
        with Database(least_privilege_dsn, autocommit=True) as owner:
            owner.execute("REFRESH MATERIALIZED VIEW mart.fundamental_panel")
        assert app.fetchval("SELECT count(*) FROM mart.fundamental_panel") >= 0


def test_fafnir_app_can_read_the_fundamentals_aggregates(least_privilege_dsn):
    """The industry aggregates read the panel, and the latest snapshot is a matview of
    its own (0038, #101): once the owner has refreshed them, a mart-only role reads
    both."""
    with _migrate_and_open_as_app(least_privilege_dsn) as app:
        with Database(least_privilege_dsn, autocommit=True) as owner:
            owner.execute("REFRESH MATERIALIZED VIEW mart.fundamental_panel")
            owner.execute("REFRESH MATERIALIZED VIEW mart.security_fundamentals_latest")
        for relation in (
            "mart.v_industry_fundamentals",
            "mart.security_fundamentals_latest",
        ):
            assert app.fetchval(f"SELECT count(*) FROM {relation}") >= 0, relation


def test_the_statement_functions_are_not_executable_by_public(least_privilege_dsn):
    """PostgreSQL grants EXECUTE on a new function to PUBLIC; 0036 revokes it, so
    only the read roles may call them."""
    m.migrate(least_privilege_dsn)
    with Database(least_privilege_dsn, autocommit=True) as owner:
        rows = owner.fetchall("""
            SELECT p.oid::regprocedure::text AS fn,
                   has_function_privilege('public', p.oid, 'EXECUTE') AS public_can,
                   has_function_privilege('fafnir_app', p.oid, 'EXECUTE') AS app_can,
                   has_function_privilege('fafnir_ingest', p.oid, 'EXECUTE')
                       AS ingest_can
              FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'mart'
               AND p.proname IN ('fn_statements_as_of', 'fn_fundamentals_ttm',
                                 'fn_fundamental_panel', 'fn_fundamental_snapshot',
                                 'fn_ratio', 'fn_growth', 'fn_daily_market_cap')
            """)
    assert len(rows) == len(STATEMENT_FUNCTIONS)
    assert all(r["app_can"] and not r["public_can"] for r in rows), rows
    assert not any(r["ingest_can"] for r in rows), rows


def test_dq_seam_exposes_no_resolution_provenance(least_privilege_dsn):
    """`mart.v_security_dq_open` must not carry `detail` or the human judgements.

    `detail` is excluded because `adjustment_failed` writes a raw Python exception
    string into it. `resolved_by`/`resolution_note` are excluded structurally by
    the open-only filter (0017's CHECK forces them NULL while `resolved_at` is) --
    this asserts the columns are absent too, so relaxing the WHERE cannot quietly
    put human-written text on an agent-readable seam.
    """
    m.migrate(least_privilege_dsn)
    with Database(least_privilege_dsn, autocommit=True) as db:
        columns = {
            r["column_name"]
            for r in db.fetchall(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'mart' AND table_name = 'v_security_dq_open'"
            )
        }
    assert "record_key" in columns, columns
    assert not columns & {"detail", "resolved_by", "resolution_note"}, columns


def test_the_bar_flag_seam_shows_resolved_flags_without_their_judgements(
    least_privilege_dsn,
):
    """`mart.v_dq_flag_bar` (0066) is the one mart view with resolved flags, so its
    WHERE clause no longer keeps the human judgements off it: its columns must.
    No detail, no record_key, no resolution or acceptance text."""
    m.migrate(least_privilege_dsn)
    with Database(least_privilege_dsn, autocommit=True) as db:
        columns = {
            r["column_name"]
            for r in db.fetchall(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'mart' AND table_name = 'v_dq_flag_bar'"
            )
        }
    assert columns == {
        "flag_id",
        "security_id",
        "trade_date",
        "check_name",
        "severity",
        "detected_at",
        "resolved_at",
    }, columns


# ---------------------------------------------------------------------------
# The ops read tier (migration 0021, ADR 0010)
#
# Three properties, and the third is the one that decays silently. The tier is
# only a tier while `fafnir_ops` reads MORE than `fafnir_app` and writes NOTHING,
# and while adding it has not widened `fafnir_app` as a side effect -- which is
# precisely what would happen if someone served the agent's need for `detail` by
# relaxing mart.v_security_dq_open instead of using this role.
# ---------------------------------------------------------------------------

# The operational record an agent triaging the DQ queue has to be able to read.
# meta.schema_migration is here because "is this host running the schema the repo
# expects?" is an operations question with an operations answer.
OPS_READABLE = (
    "ops.data_quality_flag",
    "ops.ingestion_run",
    "ops.load_watermark",
    "ops.vendor_correction",
    "ops.dq_label",
    "ops.dq_audit_cycle",
    "ops.dq_audit_item",
    "landing.fmp_raw",
    "landing.sharadar_file",
    "core.vendor_security",
    "core.security_vendor_xref",
    "core.vendor_security_event",
    "core.security_vendor_rejection",
    "core.income_statement",
    "core.balance_sheet",
    "core.cash_flow_statement",
    "ref.statement_line_item",
    "meta.schema_migration",
    # The factor run record (0049): what a run read, and its manifest.
    "factor.run",
    "factor.partition",
    "factor.current_run",
    "factor.model_def",
    "factor.diagnostic",
    # The indicator registry (0057): `fafnir indicators status` and the nightly
    # report read it; the agent reads the same.
    "core.indicator_series",
    "core.indicator_lifecycle",
    "core.indicator_classification",
    "core.indicator_event",
    "core.indicator_vintage",
    "landing.economic_payload",
    # The forecast run record and its register (the forecast_schema migration).
    "forecast.run",
    "forecast.designated_run",
    "forecast.partition",
    "forecast.model_def",
    "forecast.diagnostic",
    # The regime run record (0065): what a run read, and its manifest.
    "core.regime_model",
    "core.regime_run",
    "core.regime_probability",
    # Everything fafnir_read reaches is included by design: triage starts from a
    # flag and ends in the bars and actions that explain it.
    "core.daily_price",
    "core.security",
    "core.corporate_action",
    "core.symbol_change",
    "mart.v_daily_price_adjusted",
    "mart.security_latest",
    "ref.exchange",
)

# One write of each shape, against a relation the role can definitely SELECT --
# so a failure here means the privilege is missing, never that the table is.
OPS_FORBIDDEN_WRITES = (
    ("INSERT", "INSERT INTO ops.data_quality_flag (check_name) VALUES ('probe')"),
    ("UPDATE", "UPDATE ops.data_quality_flag SET severity = 'error'"),
    ("DELETE", "DELETE FROM ops.data_quality_flag"),
    ("INSERT core", "INSERT INTO core.security (primary_symbol) VALUES ('PROBE')"),
    ("DELETE core", "DELETE FROM core.daily_price"),
    ("CREATE ops", "CREATE TABLE ops.privilege_probe (i int)"),
    ("CREATE core", "CREATE TABLE core.privilege_probe (i int)"),
    ("CREATE mart", "CREATE TABLE mart.privilege_probe (i int)"),
    (
        "INSERT factor",
        "INSERT INTO factor.factor_def (code, name, factor_family) "
        "VALUES ('probe', 'probe', 'style')",
    ),
    ("DELETE factor", "DELETE FROM factor.run"),
    ("CREATE factor", "CREATE TABLE factor.privilege_probe (i int)"),
    # The indicator registry (0057): an agent never changes it, and never purges.
    (
        "INSERT indicator event",
        "INSERT INTO core.indicator_event (actor, command, action, code, change, "
        "reason) VALUES ('probe', 'add', 'add', 'PROBE', '{}', 'probe')",
    ),
    ("DELETE indicator series", "DELETE FROM core.indicator_series"),
    (
        "purge an indicator",
        "SELECT core.fn_indicator_purge('PROBE', 'probe', 'probe', NULL)",
    ),
    (
        "INSERT forecast",
        "INSERT INTO forecast.aggregate_def (code, name, kind, universe, weighting, "
        "definition, definition_version, status) VALUES ('probe', 'probe', 'market', "
        "'common_stock', 'cap_prior_close', '{}', '1', 'active')",
    ),
    ("UPDATE forecast", "UPDATE forecast.series_def SET name = 'probe'"),
    ("DELETE forecast", "DELETE FROM forecast.run"),
    ("CREATE forecast", "CREATE TABLE forecast.privilege_probe (i int)"),
)


def _as_ops_dsn(dsn: str) -> str:
    """The LP database, connected to as a member of fafnir_ops."""
    parts = conninfo_to_dict(dsn)
    parts.update(user=OPS_MEMBER_ROLE, password=OPS_MEMBER_PASSWORD)
    return make_conninfo(**parts)


def _migrate_and_open_as_ops(dsn: str):
    m.migrate(dsn)
    with Database(dsn, autocommit=True) as owner:
        owner.execute(f"GRANT CONNECT ON DATABASE {LP_DB} TO fafnir_ops")
    return Database(_as_ops_dsn(dsn), autocommit=True)


def test_fafnir_app_can_read_the_attribute_precedence(least_privilege_dsn):
    """0039 (#109): a mart-only role reads the precedence view, the re-created
    screener and the re-defined profile; the classification under them is core's,
    out of its reach."""
    with _migrate_and_open_as_app(least_privilege_dsn) as app:
        for relation in (
            "mart.v_security_attributes",
            "mart.security_latest",
            "mart.v_security_profile",
        ):
            assert app.fetchval(f"SELECT count(*) FROM {relation}") >= 0, relation
        with pytest.raises(Exception, match="permission denied"):
            app.fetchval("SELECT count(*) FROM core.v_security_classification")
    with Database(least_privilege_dsn, autocommit=True) as owner:
        can = owner.fetchone("""
            SELECT has_function_privilege('public', f, 'EXECUTE') AS public_can,
                   has_function_privilege('fafnir_app', f, 'EXECUTE') AS app_can,
                   has_function_privilege('fafnir_ingest', f, 'EXECUTE') AS ingest_can
              FROM CAST('mart.fn_security_betas(date)' AS regprocedure) f
            """)
    assert (can["public_can"], can["app_can"], can["ingest_can"]) == (
        False,
        True,
        False,
    )


def test_fafnir_read_and_ingest_can_read_the_classification(least_privilege_dsn):
    """fafnir_read reads core; the DQ check that reads the classification runs as
    the ingest role."""
    with _open_as_read_member(least_privilege_dsn) as reader:
        assert not _unreadable(reader, ("core.v_security_classification",))
    with Database(least_privilege_dsn, autocommit=True) as owner:
        assert owner.fetchval(
            "SELECT has_table_privilege('fafnir_ingest', "
            "'core.v_security_classification', 'SELECT')"
        )


# The vendor identity tables (0031, #55) are core: fafnir_read reads them, as it
# reads the rest of core, and no mart view exposes them yet (a mart view is a
# grant, #79). The read member is created here because no other test needs one.
READ_MEMBER_ROLE = "fafnir_read_member_test"
READ_MEMBER_PASSWORD = "read_member_test_password"
VENDOR_IDENTITY = (
    "core.vendor_security",
    "core.security_vendor_xref",
    "core.vendor_security_event",
    "core.security_vendor_rejection",
)


def _open_as_read_member(dsn: str):
    """Migrate the LP database, then open it as a member of fafnir_read."""
    m.migrate(dsn)
    with _admin() as admin:
        if admin.fetchval(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (READ_MEMBER_ROLE,)
        ):
            admin.execute(
                f"ALTER ROLE {READ_MEMBER_ROLE} LOGIN PASSWORD '{READ_MEMBER_PASSWORD}'"
            )
            admin.execute(f"GRANT fafnir_read TO {READ_MEMBER_ROLE}")
        else:
            admin.execute(
                f"CREATE ROLE {READ_MEMBER_ROLE} LOGIN PASSWORD "
                f"'{READ_MEMBER_PASSWORD}' IN ROLE fafnir_read"
            )
    with Database(dsn, autocommit=True) as owner:
        owner.execute(f"GRANT CONNECT ON DATABASE {LP_DB} TO fafnir_read")
    parts = conninfo_to_dict(dsn)
    parts.update(user=READ_MEMBER_ROLE, password=READ_MEMBER_PASSWORD)
    return Database(make_conninfo(**parts), autocommit=True)


def _unreadable(db, relations) -> list[str]:
    failures = []
    for relation in relations:
        try:
            db.fetchval(f"SELECT count(*) FROM {relation}")
        except Exception as exc:  # noqa: BLE001 -- the message is the report
            failures.append(f"{relation}: {type(exc).__name__}: {exc}")
    return failures


def test_fafnir_read_can_read_the_vendor_identity_tables(least_privilege_dsn):
    with _open_as_read_member(least_privilege_dsn) as reader:
        failures = _unreadable(reader, VENDOR_IDENTITY)
    assert not failures, "fafnir_read cannot read:\n  " + "\n  ".join(failures)


# The statement tables and their taxonomy (0035, #87) are core and ref: fafnir_read
# reads them as it reads the rest, through 0035's explicit grants as well as the
# default privileges.
FUNDAMENTALS = (
    "core.income_statement",
    "core.balance_sheet",
    "core.cash_flow_statement",
    "ref.statement_line_item",
)


def test_fafnir_read_can_read_the_statement_tables(least_privilege_dsn):
    with _open_as_read_member(least_privilege_dsn) as reader:
        failures = _unreadable(reader, FUNDAMENTALS)
    assert not failures, "fafnir_read cannot read:\n  " + "\n  ".join(failures)


def test_fafnir_ops_can_read_the_operational_record(least_privilege_dsn):
    """The reason the tier exists: ops, landing and meta are readable by it.

    Grants alone would not prove this -- `fafnir_app` held SELECT on core's tables
    via default privileges for months while being unable to read one of them, for
    want of USAGE on the schema (ADR 0009). Only a real SELECT as the role answers
    it, so that is what this does.
    """
    failures = []
    with _migrate_and_open_as_ops(least_privilege_dsn) as ops:
        for relation in OPS_READABLE:
            try:
                ops.fetchval(f"SELECT count(*) FROM {relation}")
            except Exception as exc:  # noqa: BLE001 -- the message is the report
                failures.append(f"{relation}: {type(exc).__name__}: {exc}")
    assert not failures, "fafnir_ops cannot read:\n  " + "\n  ".join(failures)


def test_fafnir_ops_cannot_write_anything(least_privilege_dsn):
    """The tier boundary. A reader that can write is not a read tier.

    This is the assertion that matters most, because the ops role is the one an
    agent connects as: ADR 0010 puts every mutation on the `fafnir` CLI as
    `fafnir_ingest` precisely so that the agent's own credential cannot change
    data even if every tool argument goes wrong at once.
    """
    succeeded = []
    with _migrate_and_open_as_ops(least_privilege_dsn) as ops:
        for label, statement in OPS_FORBIDDEN_WRITES:
            try:
                ops.execute(statement)
                succeeded.append(label)
            except Exception:  # noqa: BLE001 -- denial is the expected outcome
                pass
    assert not succeeded, f"fafnir_ops should not be able to: {succeeded}"


def test_ops_tier_did_not_widen_the_app_tier(least_privilege_dsn):
    """0021 must open a second door, not widen the first one.

    ADR 0009's rule is that a `mart` view is a grant to every mart reader, so the
    tempting way to give an agent `ops.data_quality_flag.detail` -- relaxing
    mart.v_security_dq_open -- would hand it to every laptop and app as well. The
    two roles are compared directly here so that mistake fails a test rather than
    passing review.
    """
    m.migrate(least_privilege_dsn)
    with Database(least_privilege_dsn, autocommit=True) as owner:
        owner.execute(f"GRANT CONNECT ON DATABASE {LP_DB} TO fafnir_app")
        owner.execute(f"GRANT CONNECT ON DATABASE {LP_DB} TO fafnir_ops")

    ops_only = ("ops.data_quality_flag", "landing.fmp_raw")

    reachable_by_app = []
    with Database(_as_app_dsn(least_privilege_dsn), autocommit=True) as app:
        for relation in ops_only:
            try:
                app.fetchval(f"SELECT count(*) FROM {relation}")
                reachable_by_app.append(relation)
            except Exception:  # noqa: BLE001
                pass
    assert (
        not reachable_by_app
    ), f"0021 widened fafnir_app, which it must not: {reachable_by_app}"

    # And the same relations ARE reachable one tier up -- otherwise this test
    # would pass just as well if 0021 had never run.
    with Database(_as_ops_dsn(least_privilege_dsn), autocommit=True) as ops:
        for relation in ops_only:
            assert ops.fetchval(f"SELECT count(*) FROM {relation}") is not None


# ---------------------------------------------------------------------------
# The factor schema (migration 0049, ADR 0024)
#
# A new schema starts with no privileges at all: 0001's defaults are per schema.
# So each tier is asserted here, including the two that get nothing.
# ---------------------------------------------------------------------------
FACTOR_TABLES = (
    "factor_def",
    "model_def",
    "model_factor",
    "run",
    "current_run",
    "partition",
    "factor_return",
    "regression_stat",
    "factor_covariance",
    "index_def",
    "index_level",
    "diagnostic",
)


def test_the_factor_schema_is_written_by_ingest_and_read_by_ops_only(
    least_privilege_dsn,
):
    """fafnir_ingest writes every factor table and cannot create in the schema;
    fafnir_ops reads; fafnir_read and fafnir_app have no way in but mart."""
    m.migrate(least_privilege_dsn)
    with Database(least_privilege_dsn, autocommit=True) as owner:
        tables = {
            r["tablename"]
            for r in owner.fetchall(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'factor'"
            )
        }
        assert tables == set(FACTOR_TABLES)
        usage = {
            role: owner.fetchval(
                "SELECT has_schema_privilege(%s, 'factor', 'USAGE')", (role,)
            )
            for role in FAFNIR_ROLES
        }
        assert usage == {
            "fafnir_ingest": True,
            "fafnir_ops": True,
            "fafnir_read": False,
            "fafnir_app": False,
        }
        assert not any(
            owner.fetchval(
                "SELECT has_schema_privilege(%s, 'factor', 'CREATE')", (role,)
            )
            for role in FAFNIR_ROLES
        )
        for table in FACTOR_TABLES:
            relation = f"factor.{table}"
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert owner.fetchval(
                    "SELECT has_table_privilege('fafnir_ingest', %s, %s)",
                    (relation, privilege),
                ), (relation, privilege)
            assert owner.fetchval(
                "SELECT has_table_privilege('fafnir_ops', %s, 'SELECT')", (relation,)
            ), relation
            for privilege in ("INSERT", "UPDATE", "DELETE"):
                assert not owner.fetchval(
                    "SELECT has_table_privilege('fafnir_ops', %s, %s)",
                    (relation, privilege),
                ), (relation, privilege)
            for role in ("fafnir_read", "fafnir_app"):
                assert not owner.fetchval(
                    "SELECT has_table_privilege(%s, %s, 'SELECT')", (role, relation)
                ), (role, relation)


def test_the_factor_views_have_definer_rights_and_hide_the_manifest(
    least_privilege_dsn,
):
    """A mart-only role has no USAGE on `factor`, so the views work only with their
    owner's rights (ADR 0009): security_invoker on one would break it for every
    reader but the migrator. And the run view carries no manifest or lineage."""
    m.migrate(least_privilege_dsn)
    with Database(least_privilege_dsn, autocommit=True) as owner:
        views = owner.fetchall("""
            SELECT c.relname, c.reloptions
              FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'mart' AND left(c.relname, 9) = 'v_factor_'
            """)
        # 0049's ten, and 0055's model configuration (M7).
        assert len(views) == 11, views
        assert "v_factor_model_config" in {v["relname"] for v in views}
        assert not [
            v["relname"]
            for v in views
            if any("security_invoker" in o for o in (v["reloptions"] or ()))
        ]
        columns = {
            r["column_name"]
            for r in owner.fetchall(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'mart' AND table_name = 'v_factor_run'"
            )
        }
    assert "run_id" in columns, columns
    assert not columns & {"manifest", "inputs", "host", "artifact_sha256"}, columns


def test_the_factor_trigger_functions_are_not_callable(least_privilege_dsn):
    """PostgreSQL grants EXECUTE on a new function to PUBLIC; 0049 takes it back."""
    m.migrate(least_privilege_dsn)
    with Database(least_privilege_dsn, autocommit=True) as owner:
        rows = owner.fetchall("""
            SELECT p.proname,
                   has_function_privilege('public', p.oid, 'EXECUTE') AS public_can
              FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'factor'
            """)
    assert len(rows) == 2, rows
    assert not any(r["public_can"] for r in rows), rows


def test_the_classification_tables_take_the_schemas_default_privileges(
    least_privilege_dsn,
):
    """0052 grants nothing by name on its tables: fafnir_ingest writes the landing,
    core and ref tables; fafnir_read reads core and ref; fafnir_app reads the map in
    ref (mart.fn_classification_as_of joins it as the caller) and nothing else."""
    with _migrate_and_open_as_app(least_privilege_dsn):
        pass
    with Database(least_privilege_dsn, autocommit=True) as owner:
        for role, privilege, table, expected in (
            ("fafnir_ingest", "INSERT", "landing.edgar_filing_header", True),
            ("fafnir_ingest", "INSERT", "core.security_classification_history", True),
            ("fafnir_ingest", "INSERT", "ref.industry_map", True),
            ("fafnir_ingest", "INSERT", "ref.industry_map_version", True),
            ("fafnir_read", "SELECT", "core.security_classification_history", True),
            ("fafnir_read", "INSERT", "core.security_classification_history", False),
            ("fafnir_app", "SELECT", "ref.industry_map", True),
            ("fafnir_app", "INSERT", "ref.industry_map", False),
        ):
            schema = table.split(".")[0]
            usable = owner.fetchval(
                "SELECT has_table_privilege(%s, %s, %s) "
                "AND has_schema_privilege(%s, %s, 'USAGE')",
                (role, table, privilege, role, schema),
            )
            assert usable is expected, (role, privilege, table)


# ---------------------------------------------------------------------------
# The indicator registry (migration 0057, ADR 0031)
# ---------------------------------------------------------------------------
def test_the_indicator_purge_is_the_operators_alone(least_privilege_dsn):
    """Only fafnir_ingest, the operator's CLI, may call the purge; no trigger
    function is callable by anyone (0057; 0062 adds the composites' two).
    fafnir_ops is the tier an agent connects as (ADR 0010): it can read the
    registry and can neither write nor purge."""
    m.migrate(least_privilege_dsn)
    purge = "core.fn_indicator_purge(text, text, text, text)"
    with Database(least_privilege_dsn, autocommit=True) as owner:
        triggers = owner.fetchall("""
            SELECT p.proname,
                   has_function_privilege('public', p.oid, 'EXECUTE') AS public_can
              FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'core' AND p.proname LIKE 'tg_indicator_%'
            """)
        assert len(triggers) == 7, triggers
        assert not any(r["public_can"] for r in triggers), triggers
        for role, expected in (
            ("fafnir_ingest", True),
            ("fafnir_ops", False),
            ("fafnir_read", False),
            ("fafnir_app", False),
        ):
            assert (
                owner.fetchval(
                    "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, purge)
                )
                is expected
            ), role
        for role, privilege, table, expected in (
            ("fafnir_ingest", "INSERT", "core.indicator_series", True),
            ("fafnir_ingest", "INSERT", "core.indicator_vintage", True),
            ("fafnir_ingest", "INSERT", "landing.economic_payload", True),
            ("fafnir_ingest", "TRUNCATE", "core.indicator_vintage", False),
            ("fafnir_read", "SELECT", "core.indicator_series", True),
            ("fafnir_read", "INSERT", "core.indicator_series", False),
            ("fafnir_ops", "SELECT", "landing.economic_payload", True),
            ("fafnir_ops", "INSERT", "core.indicator_event", False),
        ):
            schema = table.split(".")[0]
            usable = owner.fetchval(
                "SELECT has_table_privilege(%s, %s, %s) "
                "AND has_schema_privilege(%s, %s, 'USAGE')",
                (role, table, privilege, role, schema),
            )
            assert usable is expected, (role, privilege, table)


# The forecast schema (the forecast_schema migration, ADR 0038; VM-A2)
#
# As the factor schema: a new schema starts with no privileges, so each tier is
# asserted, including the two that get nothing but the views.
# ---------------------------------------------------------------------------
def test_the_forecast_schema_is_written_by_ingest_and_read_by_ops_only(
    least_privilege_dsn,
):
    """fafnir_ingest writes every forecast table and its sequences and cannot create
    in the schema; fafnir_ops reads and cannot write; fafnir_read and fafnir_app
    have no way in but mart."""
    m.migrate(least_privilege_dsn)
    with Database(least_privilege_dsn, autocommit=True) as owner:
        tables = {
            r["tablename"]
            for r in owner.fetchall(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'forecast'"
            )
        }
        assert tables == set(FORECAST_TABLES)
        usage = {
            role: owner.fetchval(
                "SELECT has_schema_privilege(%s, 'forecast', 'USAGE')", (role,)
            )
            for role in FAFNIR_ROLES
        }
        assert usage == {
            "fafnir_ingest": True,
            "fafnir_ops": True,
            "fafnir_read": False,
            "fafnir_app": False,
        }
        assert not any(
            owner.fetchval(
                "SELECT has_schema_privilege(%s, 'forecast', 'CREATE')", (role,)
            )
            for role in FAFNIR_ROLES
        )
        for table in FORECAST_TABLES:
            relation = f"forecast.{table}"
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert owner.fetchval(
                    "SELECT has_table_privilege('fafnir_ingest', %s, %s)",
                    (relation, privilege),
                ), (relation, privilege)
            assert owner.fetchval(
                "SELECT has_table_privilege('fafnir_ops', %s, 'SELECT')", (relation,)
            ), relation
            for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                assert not owner.fetchval(
                    "SELECT has_table_privilege('fafnir_ops', %s, %s)",
                    (relation, privilege),
                ), (relation, privilege)
            for role in ("fafnir_read", "fafnir_app"):
                assert not owner.fetchval(
                    "SELECT has_table_privilege(%s, %s, 'SELECT')", (role, relation)
                ), (role, relation)
        sequences = owner.fetchall(
            "SELECT schemaname || '.' || sequencename AS s FROM pg_sequences "
            "WHERE schemaname = 'forecast'"
        )
        assert sequences
        for row in sequences:
            assert owner.fetchval(
                "SELECT has_sequence_privilege('fafnir_ingest', %s, 'USAGE')",
                (row["s"],),
            ), row


def test_fafnir_read_reads_the_forecast_views_and_nothing_in_forecast(
    least_privilege_dsn,
):
    """The issue's words: fafnir_read and fafnir_app read every mart.v_forecast_*
    view and nothing in `forecast` (fafnir_app is covered by the client and
    forbidden lists above; this is the read tier, as a real login)."""
    with _open_as_read_member(least_privilege_dsn) as reader:
        failures = _unreadable(reader, [f"mart.v_forecast_{v}" for v in FORECAST_VIEWS])
        assert not failures, "fafnir_read cannot read:\n  " + "\n  ".join(failures)
        reachable = [
            t for t in FORECAST_TABLES if not _unreadable(reader, [f"forecast.{t}"])
        ]
    assert not reachable, f"fafnir_read should not reach: {reachable}"


def test_fafnir_ingest_writes_the_forecast_schema_as_a_login(least_privilege_dsn):
    """Grants are not the whole answer (ADR 0009's lesson): a real write as a
    member of fafnir_ingest, through a sequence, and a refused CREATE."""
    m.migrate(least_privilege_dsn)
    role, password = "fafnir_ingest_member_test", "ingest_member_test_password"
    with _admin() as admin:
        if admin.fetchval("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)):
            admin.execute(f"ALTER ROLE {role} LOGIN PASSWORD '{password}'")
            admin.execute(f"GRANT fafnir_ingest TO {role}")
        else:
            admin.execute(
                f"CREATE ROLE {role} LOGIN PASSWORD '{password}' IN ROLE fafnir_ingest"
            )
    with Database(least_privilege_dsn, autocommit=True) as owner:
        owner.execute(f"GRANT CONNECT ON DATABASE {LP_DB} TO fafnir_ingest")
    parts = conninfo_to_dict(least_privilege_dsn)
    parts.update(user=role, password=password)
    with Database(make_conninfo(**parts), autocommit=True) as ingest:
        aggregate_id = ingest.fetchval(
            "INSERT INTO forecast.aggregate_def (code, name, kind, universe, "
            "weighting, definition, definition_version, status) VALUES ('us_market', "
            "'US market', 'market', 'common_stock', 'cap_prior_close', '{}', '1', "
            "'active') RETURNING aggregate_id"
        )
        assert aggregate_id == 1
        ingest.execute("DELETE FROM forecast.aggregate_def")
        with pytest.raises(Exception, match="permission denied"):
            ingest.execute("CREATE TABLE forecast.privilege_probe (i int)")


def test_fafnir_ingest_loads_and_derives_the_fund_holdings_as_a_login(
    least_privilege_dsn,
):
    """The holdings loader's writes and its issuer step (0076, ADR 0045 §5) need
    nothing beyond fafnir_ingest: no mart view, and a temporary table."""
    from fafnir.db import repository as repo

    m.migrate(least_privilege_dsn)
    role, password = "fafnir_ingest_member_test", "ingest_member_test_password"
    with _admin() as admin:
        if admin.fetchval("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)):
            admin.execute(f"ALTER ROLE {role} LOGIN PASSWORD '{password}'")
            admin.execute(f"GRANT fafnir_ingest TO {role}")
        else:
            admin.execute(
                f"CREATE ROLE {role} LOGIN PASSWORD '{password}' IN ROLE fafnir_ingest"
            )
    with Database(least_privilege_dsn, autocommit=True) as owner:
        owner.execute(f"GRANT CONNECT ON DATABASE {LP_DB} TO fafnir_ingest")
    parts = conninfo_to_dict(least_privilege_dsn)
    parts.update(user=role, password=password)
    with Database(make_conninfo(**parts)) as ingest:
        repo.holdings_funds(ingest)
        repo.nport_filings(ingest, with_document=True)
        repo.holding_candidates(ingest, cusips=["11111A107"], isins=["US11111A1079"])
        with ingest.transaction():
            done = repo.refresh_issuers(ingest, ingestion_run_id=None)
        assert done == {"issuer_links": 0, "positions_changed": 0}
        ingest.rollback()


def test_the_forecast_views_have_definer_rights_and_hide_the_manifest(
    least_privilege_dsn,
):
    """A mart-only role has no USAGE on `forecast`, so the views work only with their
    owner's rights (ADR 0009). And the run view carries no manifest or lineage."""
    m.migrate(least_privilege_dsn)
    with Database(least_privilege_dsn, autocommit=True) as owner:
        views = owner.fetchall("""
            SELECT c.relname, c.reloptions
              FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'mart' AND left(c.relname, 11) = 'v_forecast_'
            """)
        assert sorted(v["relname"] for v in views) == sorted(
            f"v_forecast_{v}" for v in FORECAST_VIEWS
        )
        assert not [
            v["relname"]
            for v in views
            if any("security_invoker" in o for o in (v["reloptions"] or ()))
        ]
        columns = {
            r["column_name"]
            for r in owner.fetchall(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'mart' AND table_name = 'v_forecast_run'"
            )
        }
    assert {"run_id", "provenance", "claimed_provenance"} <= columns, columns
    assert not columns & {
        "manifest",
        "inputs",
        "host",
        "artifact_sha256",
        "ingestion_run_id",
    }, columns


def test_the_forecast_trigger_functions_are_not_callable(least_privilege_dsn):
    """PostgreSQL grants EXECUTE on a new function to PUBLIC; the migration takes
    it back."""
    m.migrate(least_privilege_dsn)
    with Database(least_privilege_dsn, autocommit=True) as owner:
        rows = owner.fetchall("""
            SELECT p.proname,
                   has_function_privilege('public', p.oid, 'EXECUTE') AS public_can
              FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'forecast'
            """)
    assert sorted(r["proname"] for r in rows) == [
        "tg_model_def_frozen",
        "tg_model_series_frozen",
    ]
    assert not any(r["public_can"] for r in rows), rows


# ---------------------------------------------------------------------------
# NBER's stated turns (migration 0060, ADR 0033 §6 amendment)
# ---------------------------------------------------------------------------
def test_0060_runs_down_and_up_as_a_non_superuser_and_keeps_the_read_grants(
    least_privilege_dsn,
):
    """0060 adds a column, replaces the turn view in place and the label function,
    and its down drops and recreates the view: as the unprivileged owner, both
    directions apply, and afterwards the three read tiers still read the view
    (basis included) and call the label function, and PUBLIC still cannot."""
    m.migrate(least_privilege_dsn)
    stated = [
        mig.version
        for mig in m.discover_migrations()
        if mig.name == "nber_stated_turns"
    ]
    assert len(stated) == 1, stated
    since = [mig.version for mig in m.discover_migrations() if mig.version >= stated[0]]
    assert m.rollback(least_privilege_dsn, steps=len(since)) == since[::-1]
    with Database(least_privilege_dsn, autocommit=True) as owner:
        assert not owner.fetchval(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = "
            "'core' AND table_name = 'nber_turn_announcement' AND column_name = "
            "'basis'"
        )
    assert m.migrate(least_privilege_dsn) == since
    label = "mart.fn_indicator_label_value(text, mart.indicator_value, date, boolean)"
    with Database(least_privilege_dsn, autocommit=True) as owner:
        for role in ("fafnir_read", "fafnir_app", "fafnir_ops"):
            assert owner.fetchval(
                "SELECT has_column_privilege(%s, 'mart.v_nber_turn_announcement', "
                "'basis', 'SELECT') AND has_schema_privilege(%s, 'mart', 'USAGE')",
                (role, role),
            ), role
            assert owner.fetchval(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, label)
            ), role
        assert not owner.fetchval(
            "SELECT has_function_privilege('public', %s, 'EXECUTE')", (label,)
        )
        # The loader's identity writes a turn, stating its basis.
        assert owner.fetchval(
            "SELECT has_table_privilege('fafnir_ingest', "
            "'core.nber_turn_announcement', 'INSERT')"
        )
    # A read tier reads the view's basis through mart alone.
    with Database(_as_app_dsn(least_privilege_dsn), autocommit=True) as app:
        assert app.fetchall("SELECT basis FROM mart.v_nber_turn_announcement") == []
