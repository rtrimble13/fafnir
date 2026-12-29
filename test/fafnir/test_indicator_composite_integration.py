"""The composites against Postgres (migration 0062; EI-13, #347).

`fafnir indicators composite update | measure | rebuild --verify` on SYNTHETIC
members (indicator_reads_fixture.py's Rows): what is stored is what the engine
computes from the same vintages as of every date, read back through the mart;
an update is incremental and change-only; a vintage loaded late is read from the
next computation and never rewrites a stored as-of value; rebuild --verify
matches, and a planted difference raises indicator_composite_mismatch once; a
composite only the inventory lists is measured and never written; a lag-rule
read makes the row dated, a strict gap; the panel composites is served; and an
input a stored composite read is not purged. Every value and date is invented.
"""

from __future__ import annotations

import datetime as dt
import json
import random
import types
from decimal import Decimal
from test.fafnir.indicator_reads_fixture import Rows, empty

import psycopg
import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.db.connection import Database
from fafnir.indicators import composite as cm
from fafnir.indicators import composite_run as cr

pytestmark = pytest.mark.integration

D = Decimal
day = dt.date.fromisoformat
MEMBERS = {
    # code: (change, sign)
    "SYNA": ("sym_pct", 1),
    "SYNB": ("diff", 1),
    "SYNC": ("sym_pct", -1),
}


class Built:
    """A registered leading composite of three monthly members and a ratio, with
    the engine's rows kept beside the database's."""

    def __init__(self, db, register=True):
        self.db = db
        self.rows = Rows(db)
        self.engine_rows: list[cm.Row] = []
        for code in MEMBERS:
            self.rows.series(code)
        self.rows.series("SYNN", units="Billions of Dollars")
        self.rows.series("SYND", units="Billions of Dollars")
        self.rows.series(
            "SYNR",
            units="Ratio",
            derivation="SYNN / SYND",
            inputs=["indicator:SYNN", "indicator:SYND"],
        )
        for code, (change, sign) in MEMBERS.items():
            self._member(code, change, sign)
        self._member("SYNR", "diff", 1)
        self.composite_id = (
            self._composite("EI_LEADING", "leading") if register else None
        )

    def _member(self, code, change, sign):
        self.db.execute(
            "UPDATE core.indicator_series SET composite = 'leading', composite_basis = "
            "'level', composite_change = %s, sign = %s WHERE code = %s",
            (change, sign, code),
        )

    def _composite(self, code, panel) -> int:
        cid = self.db.fetchval(
            "INSERT INTO core.indicator_series (code, source, title, frequency, "
            "geography, tier, licence, derivation, composite_of, base_year, "
            "min_member_share, bound_low, bound_high) VALUES (%s, 'derived', "
            "'Synthetic', 'M', 'US', 'core', 'derived', 'cb_style_v1', %s, 2016, 0.5, "
            "0, 1000) RETURNING indicator_id",
            (code, panel),
        )
        event = self.db.fetchval(
            "INSERT INTO core.indicator_event (actor, command, action, code, "
            "indicator_id, change, reason, pull_request, inventory_commit) VALUES "
            "('tester', 'sync', 'add', %s, %s, '{}', 'test', 1, %s) RETURNING event_id",
            (code, cid, "a" * 40),
        )
        self.db.execute(
            "INSERT INTO core.indicator_lifecycle (indicator_id, state, effective_from, "
            "event_id) VALUES (%s, 'active', '-infinity', %s)",
            (cid, event),
        )
        return cid

    def vintage(
        self, code, obs, value, available_on, *, realtime_start=None, source="alfred"
    ):
        rs = realtime_start or available_on
        vid = self.rows.vintage(
            code, obs, rs, value, source=source, available_on=available_on
        )
        self.engine_rows.append(
            cm.Row(
                f"indicator:{code}",
                day(obs),
                None if value == "." else D(value),
                day(available_on),
                day(rs),
                vid,
                source,
            )
        )
        return vid

    def history(self, months=40, seed=1, start=(2014, 1), revise=True):
        rng = random.Random(seed)
        levels = {
            "SYNA": D(100),
            "SYNB": D(5),
            "SYNC": D(200),
            "SYNN": D(4000),
            "SYND": D(20000),
        }
        y, m = start
        for _ in range(months):
            obs = dt.date(y, m, 1)
            end = cm.month_end(cm.month_of(obs))
            for k, code in enumerate(levels):
                step = {"SYNB": D(rng.randint(-5, 5)) / 10}.get(
                    code, D(rng.randint(-30, 40)) / 10 * (40 if code[3] in "ND" else 1)
                )
                levels[code] += step
                first = end + dt.timedelta(days=10 + k * 3)
                self.vintage(
                    code, obs.isoformat(), str(levels[code]), first.isoformat()
                )
                if revise and rng.random() < 0.3:
                    later = first + dt.timedelta(days=31)
                    self.vintage(
                        code,
                        obs.isoformat(),
                        str(levels[code] + D(rng.randint(-9, 9)) / 10),
                        later.isoformat(),
                    )
            m += 1
            if m == 13:
                y, m = y + 1, 1

    def spec(self) -> cm.Spec:
        [target] = cr.targets(self.db, ["EI_LEADING"])
        return target.spec


@pytest.fixture()
def built(indicator_db, request):
    empty(indicator_db)
    yield Built(indicator_db, register=getattr(request, "param", True))
    empty(indicator_db)


@pytest.fixture()
def invoke(indicator_db):
    def run(*args):
        return CliRunner().invoke(
            cli.indicators,
            ["composite", *args],
            obj={"config": types.SimpleNamespace(dsn=indicator_db.dsn)},
        )

    return run


def _json(result) -> dict:
    assert result.output.lstrip().startswith("{"), result.output
    return json.loads(result.output)


def _mart(db, as_of, mode="dated", code="EI_LEADING"):
    with psycopg.connect(db.dsn) as conn:
        return {
            r[0]: r[1:]
            for r in conn.execute(
                "SELECT obs_date, value_text, strict_gap, dated_by_rule FROM "
                "mart.fn_indicator_as_of(%s, %s, %s)",
                (as_of, [code], mode),
            ).fetchall()
        }


def _expected(spec, rows, as_of):
    return {
        cm.month_start(m): mv.value_text
        for m, mv in cm.as_of(spec, rows, as_of).items()
        if mv.present or mv.value is not None
    }


def _counts(db):
    return {
        t: db.fetchval(f"SELECT count(*) FROM {t}")
        for t in (
            "core.indicator_composite_computation",
            "core.indicator_composite_read",
            "core.indicator_composite_value",
            "core.indicator_vintage",
            "ops.ingestion_run",
            "ops.data_quality_flag",
        )
    }


# ---------------------------------------------------------------------------
# update: what is stored is the engine's composite as of every date
# ---------------------------------------------------------------------------
def test_an_update_stores_the_composite_as_known_on_every_date(built, invoke):
    built.history()
    before = _counts(built.db)
    dry = _json(invoke("update", "--dry-run", "--format", "json"))
    assert _counts(built.db) == before  # not even a run row
    [r] = _json(invoke("update", "--format", "json"))["composites"]
    assert r["computations"] == dry["composites"][0]["computations"] > 0
    assert r["rows"] == dry["composites"][0]["rows"]
    spec = built.spec()
    events = cm.events(sorted(built.engine_rows, key=cm._order))
    assert r["computations"] == len(events)
    for when in events[::7] + [events[-1], events[-1] + dt.timedelta(days=30)]:
        got = {k: v[0] for k, v in _mart(built.db, when).items()}
        assert got == _expected(spec, built.engine_rows, when), when
    # The row's dates are its computation's: realtime_start the as-of date and
    # available_on the day before it, the latest availability it read.
    bad = built.db.fetchval(
        "SELECT count(*) FROM core.indicator_vintage v JOIN "
        "core.indicator_composite_value x USING (vintage_id) JOIN "
        "core.indicator_composite_computation c USING (computation_id) WHERE "
        "v.vintage_source <> 'derived' OR v.realtime_start <> c.as_of OR "
        "v.available_on <> c.as_of - 1 OR v.derivation_version <> 1"
    )
    assert bad == 0
    reads = built.db.fetchval(
        "SELECT count(DISTINCT input) FROM core.indicator_composite_read"
    )
    assert reads == 5  # SYNA, SYNB, SYNC, SYNN, SYND
    assert (
        built.db.fetchval(
            "SELECT status FROM ops.ingestion_run WHERE endpoint = %s",
            (cr.RUN_ENDPOINT,),
        )
        == "success"
    )


def test_an_update_is_incremental_and_change_only(built, invoke):
    built.history(months=36)
    first = _json(invoke("update", "--format", "json"))["composites"][0]
    again = _json(invoke("update", "--format", "json"))["composites"][0]
    assert again["computations"] == 0 and again["rows"] == 0
    assert again["computed_after"] == first["last_as_of"]
    # One new release: one computation, and only the months it moves are rows.
    built.vintage("SYNA", "2017-01-01", "150.0", "2017-02-20")
    third = _json(invoke("update", "--format", "json"))["composites"][0]
    assert third["computations"] == 1 and third["first_as_of"] == "2017-02-21"
    assert 0 < third["rows"] <= 37
    spec = built.spec()
    got = {k: v[0] for k, v in _mart(built.db, day("2017-02-22")).items()}
    assert got == _expected(spec, built.engine_rows, day("2017-02-22"))


def test_update_as_of_stops_at_the_date(built, invoke):
    built.history(months=30)
    r = _json(invoke("update", "--as-of", "2015-06-30", "--format", "json"))
    assert r["composites"][0]["last_as_of"] <= "2015-06-30"
    rest = _json(invoke("update", "--format", "json"))["composites"][0]
    assert rest["first_as_of"] > "2015-06-30"


# ---------------------------------------------------------------------------
# Units restated by a later vintage, through the derived-on-read ratio
# ---------------------------------------------------------------------------
def test_a_ratio_input_restated_x1000_moves_no_stored_value(built, invoke):
    built.history(months=36, revise=False)
    invoke("update")
    before = {}
    for when in ("2015-08-01", "2016-06-15", "2017-01-25"):
        before[when] = _mart(built.db, day(when))
    # SYNN's whole history restated in millions, the day after its last release.
    restated = "2017-03-01"
    for obs in sorted(
        {r.obs_date for r in built.engine_rows if r.leg == "indicator:SYNN"}
    ):
        last = max(
            (
                r
                for r in built.engine_rows
                if r.leg == "indicator:SYNN" and r.obs_date == obs
            ),
            key=lambda r: r.key,
        )
        built.vintage("SYNN", obs.isoformat(), str(last.value * 1000), restated)
    after = _json(invoke("update", "--format", "json"))["composites"][0]
    assert after["computations"] == 1
    # Nothing the restatement reaches changes a level: the ratio's differences are
    # x1000, its standardised changes are not.
    assert after["rows"] == 0
    for when, held in before.items():
        assert _mart(built.db, day(when)) == held
    # The ratio member itself, as the mart serves it, is the engine's input.
    with psycopg.connect(built.db.dsn) as conn:
        mart = dict(
            conn.execute(
                "SELECT obs_date, value FROM mart.fn_indicator_as_of('2017-03-02', "
                "ARRAY['SYNR'], 'dated')"
            ).fetchall()
        )
    engine = cm.Engine(built.spec())
    engine.apply_all(
        [r for r in built.engine_rows if r.available_on < day("2017-03-02")]
    )
    engine.compute(day("2017-03-02"))
    synr = next(m for m in engine.members if m.m.code == "SYNR")
    assert {cm.month_start(k): v for k, v in synr.level.items()} == mart


# ---------------------------------------------------------------------------
# A vintage loaded late, and rebuild --verify
# ---------------------------------------------------------------------------
def test_rebuild_verify_matches_and_a_late_vintage_rewrites_no_stored_value(
    built, invoke
):
    built.history(months=36)
    invoke("update")
    ok = invoke("rebuild", "--verify", "--format", "json")
    assert ok.exit_code == 0, ok.output
    assert _json(ok)["composites"][0]["matches"] is True
    held = _mart(built.db, day("2015-10-01"))
    # A vintage dated long ago, loaded only now (a back-fill).
    built.vintage("SYNB", "2015-05-01", "9.9", "2015-07-02")
    assert _mart(built.db, day("2015-10-01")) == held
    invoke("update")
    assert _mart(built.db, day("2015-10-01")) == held  # never rewritten
    assert invoke("rebuild", "--verify").exit_code == 0


def test_rebuild_verify_finds_a_planted_difference_and_flags_it_once(built, invoke):
    built.history(months=36)
    invoke("update")
    vid = built.db.fetchval(
        "SELECT v.vintage_id FROM core.indicator_vintage v JOIN "
        "core.indicator_composite_value x USING (vintage_id) WHERE v.value IS NOT NULL "
        "ORDER BY v.vintage_id LIMIT 1 OFFSET 40"
    )
    # The append-only trigger refuses this; the table's owner plants it anyway.
    built.db.execute("ALTER TABLE core.indicator_vintage DISABLE TRIGGER USER")
    try:
        built.db.execute(
            "UPDATE core.indicator_vintage SET value = value + 1, value_text = "
            "(value + 1)::text WHERE vintage_id = %s",
            (vid,),
        )
    finally:
        built.db.execute("ALTER TABLE core.indicator_vintage ENABLE TRIGGER USER")
    bad = invoke("rebuild", "--verify", "--format", "json")
    assert bad.exit_code == 1
    out = _json(bad)
    assert out["flagged"] == ["EI_LEADING"]
    r = out["composites"][0]
    assert not r["matches"] and r["detail"][0]["kind"] == "value"
    flags = built.db.fetchall(
        "SELECT severity, record_key FROM ops.data_quality_flag WHERE check_name = %s",
        (cr.CHECK,),
    )
    assert len(flags) == 1 and flags[0]["severity"] == "error"
    assert flags[0]["record_key"]["series_code"] == "EI_LEADING"
    assert invoke("rebuild", "--verify").exit_code == 1
    assert (
        built.db.fetchval(
            "SELECT count(*) FROM ops.data_quality_flag WHERE check_name = %s",
            (cr.CHECK,),
        )
        == 1
    )
    assert invoke("rebuild").exit_code == 2  # --verify is required


# ---------------------------------------------------------------------------
# measure: a composite the inventory lists and the registry does not
# ---------------------------------------------------------------------------
def _inventory(*composites):
    series = {}
    for code, panel in composites:
        series[code] = types.SimpleNamespace(
            code=code,
            derivation="cb_style_v1",
            composite_of=panel,
            base_year=2016,
            min_member_share=D("0.5"),
            composite=None,
        )
    for code in (*MEMBERS, "SYNR"):
        series[code] = types.SimpleNamespace(code=code, composite="leading")
    return types.SimpleNamespace(
        composites=tuple(c for c, _ in composites), series=series
    )


@pytest.mark.parametrize("built", [False], indirect=True)
def test_measure_computes_an_unregistered_composite_and_writes_nothing(built):
    built.history(months=40)
    with pytest.raises(cm.CompositeRefused, match="not a composite registered"):
        cr.targets(built.db, ["EI_LEADING"])
    before = _counts(built.db)
    [target] = cr.targets(built.db, None, _inventory(("EI_LEADING", "leading")))
    assert not target.registered
    with Database(built.db.dsn) as db, Database(built.db.dsn) as reader:
        r = cr.run(db, reader, target, measure=True)
        with pytest.raises(cm.CompositeRefused, match="not registered"):
            cr.run(db, reader, target)
    assert _counts(built.db) == before
    assert r.computations > 0 and r.low is not None
    low, high = r.proposed_bounds
    assert low < r.low <= r.high < high


@pytest.mark.parametrize("built", [False], indirect=True)
def test_update_with_no_composite_registered_does_nothing_and_exits_0(built, invoke):
    """The nightly step runs before the first sync: nothing registered is nothing to
    compute, not a failure. A composite named and not registered is still refused."""
    built.history(months=30)
    before = _counts(built.db)
    quiet = invoke("update")
    assert quiet.exit_code == 0, quiet.output
    assert "No composite is registered: nothing to compute." in quiet.output
    assert _json(invoke("update", "--format", "json"))["composites"] == []
    assert _counts(built.db) == before  # not even a run row
    named = invoke("update", "--composite", "EI_LEADING")
    assert named.exit_code == 1
    assert "not a composite registered" in named.output


# ---------------------------------------------------------------------------
# Strict and dated reads of a composite that read a lag-rule value
# ---------------------------------------------------------------------------
def test_a_composite_that_read_a_lag_rule_value_is_a_strict_gap(built, invoke):
    built.history(months=30, revise=False)
    # SYNA's back history, dated by its lag rule: ordinary from 2016-09-01.
    built.vintage(
        "SYNA",
        "2013-12-01",
        "99.0",
        "2014-02-04",
        realtime_start="2016-09-01",
        source="lag_rule",
    )
    invoke("update")
    dated = _mart(built.db, day("2016-06-01"), "dated")
    strict = _mart(built.db, day("2016-06-01"), "strict")
    assert any(v[2] for v in dated.values())  # dated_by_rule
    assert all(v[1] and v[0] is None for k, v in strict.items() if dated[k][2])
    late = _mart(built.db, day("2016-09-03"), "strict")
    assert not any(v[1] for v in late.values())


# ---------------------------------------------------------------------------
# The panel, the latest view, and the purge
# ---------------------------------------------------------------------------
def test_the_composites_panel_and_the_latest_view_serve_them(built, invoke):
    built.history(months=30)
    invoke("update")
    with psycopg.connect(built.db.dsn) as conn:
        assert conn.execute(
            "SELECT array_agg(code) FROM mart.fn_indicator_panel_members('composites', "
            "NULL, true)"
        ).fetchone()[0] == ["EI_LEADING"]
        latest = conn.execute(
            "SELECT count(*), bool_and(derivation_version = 1) FROM "
            "mart.v_indicator_latest WHERE code = 'EI_LEADING'"
        ).fetchone()
        assert latest[0] > 0 and latest[1]
        rows = conn.execute(
            "SELECT count(*) FROM mart.fn_indicator_transform(ARRAY['EI_LEADING'], "
            "NULL, true, NULL, 'native', 'diff', NULL, NULL)"
        ).fetchone()[0]
        assert rows > 0
        for role in ("fafnir_app", "fafnir_read", "fafnir_ops"):
            conn.execute(f"SET ROLE {role}")
            assert (
                conn.execute(
                    "SELECT count(*) FROM mart.v_indicator_composite_read"
                ).fetchone()[0]
                > 0
            )
            conn.execute("RESET ROLE")


def test_an_input_a_stored_composite_read_is_not_purged(built, invoke):
    built.history(months=30)
    invoke("update")
    built.db.execute(
        "UPDATE core.indicator_series SET composite = NULL, composite_basis = NULL, "
        "composite_change = NULL, sign = NULL WHERE code = 'SYNB'"
    )
    event = built.db.fetchval("SELECT min(event_id) FROM core.indicator_event")
    built.db.execute(
        "INSERT INTO core.indicator_lifecycle (indicator_id, state, effective_from, "
        "event_id) VALUES (%s, 'retired', '2020-01-01', %s)",
        (built.rows.ids["SYNB"], event),
    )
    with pytest.raises(psycopg.errors.RestrictViolation, match="EI_LEADING"):
        built.db.fetchval("SELECT core.fn_indicator_purge('SYNB', 'tester', 'test')")


def test_a_spread_on_a_treasury_leg_is_the_value_the_mart_derives(indicator_db):
    """T10YFF's shape: DGS10 (a Treasury rate) less a daily indicator, read as of
    each date from both legs as known then, on the dates both observe."""
    from fafnir.db import repository as repo

    empty(indicator_db)
    rows = Rows(indicator_db)
    rows.series("SYNF", frequency="D", units="Percent")
    rows.series(
        "SYNS",
        frequency="D",
        units="pct_points",
        derivation="DGS10 - SYNF",
        inputs=["treasury:DGS10", "indicator:SYNF"],
    )
    rng = random.Random(4)
    for i in range(70):
        d = dt.date(2020, 1, 1) + dt.timedelta(days=i)
        if d.weekday() < 5:
            rows.treasury(
                "DGS10",
                d.isoformat(),
                (d + dt.timedelta(days=1)).isoformat(),
                f"{D(150 + rng.randint(-9, 9)) / 100}",
            )
        rows.vintage(
            "SYNF",
            d.isoformat(),
            (d + dt.timedelta(days=1)).isoformat(),
            f"{D(rng.randint(140, 160)) / 100}",
        )
        if i % 9 == 0:  # a revision of the indicator leg
            rows.vintage(
                "SYNF",
                d.isoformat(),
                (d + dt.timedelta(days=12)).isoformat(),
                f"{D(rng.randint(140, 160)) / 100}",
            )
    spread = cm.Member(
        "SYNS",
        "D",
        1,
        "level",
        "diff",
        ("treasury:DGS10", "indicator:SYNF"),
        op="-",
        percent_units=True,
    )
    spec = cm.Spec("EI_LEADING", "leading", "cb_style_v1", 1, 2016, D("0.5"), (spread,))
    with Database(indicator_db.dsn) as reader:
        high, loaded = repo.composite_high_water(reader, [rows.ids["SYNF"]], ["DGS10"])
        streamed = [
            cr._row(r)
            for r in repo.stream_composite_inputs(
                reader, ["SYNF"], ["DGS10"], high, loaded
            )
        ]
    for when in ("2020-01-20", "2020-02-11", "2020-03-15"):
        engine = cm.Engine(spec)
        engine.apply_all([r for r in streamed if r.available_on < day(when)])
        engine.compute(day(when))
        member = engine.members[0]
        with psycopg.connect(indicator_db.dsn) as conn:
            mart = dict(
                conn.execute(
                    "SELECT obs_date, value FROM mart.fn_indicator_as_of(%s, ARRAY['SYNS'], "
                    "'dated')",
                    (when,),
                ).fetchall()
            )
        ours = {
            obs: member._value(obs)
            for m in range(member.lo, member.hi + 1)
            for obs in member._observations(m)
        }
        assert len(mart) > 10 and ours == mart, when
    empty(indicator_db)


def test_duk_and_the_mcp_tool_read_the_composites_panel(built, invoke):
    import csv
    import io

    from duk.cli import main as duk_main
    from fafnir_mcp import tools as T

    built.history(months=30)
    invoke("update")
    result = CliRunner().invoke(
        duk_main,
        ["macro", "panel", "composites", "--latest", "--csv", "--wide"],
        env={"FAFNIR_DSN": built.db.dsn},
    )
    assert result.exit_code == 0, result.output
    table = list(csv.DictReader(io.StringIO(result.stdout)))
    assert table and set(table[0]) == {"date", "EI_LEADING"}
    served = {r["date"]: r["EI_LEADING"] for r in table}
    with psycopg.connect(built.db.dsn) as conn:
        latest = dict(
            conn.execute(
                "SELECT obs_date::text, value_text FROM mart.v_indicator_latest "
                "WHERE code = 'EI_LEADING'"
            ).fetchall()
        )
    assert {d: v for d, v in served.items() if v} == {
        d: v for d, v in latest.items() if v != "."
    }
    answer = T.macro_panel(dsn=built.db.dsn, panel="composites", as_of="2016-06-01")
    assert answer["rows"] and {r["code"] for r in answer["rows"]} == {"EI_LEADING"}


# ---------------------------------------------------------------------------
# Migration 0062
# ---------------------------------------------------------------------------
COMPOSITE_TABLES = (
    "core.indicator_composite_computation",
    "core.indicator_composite_read",
    "core.indicator_composite_value",
)


def test_every_composite_table_and_column_has_a_comment(indicator_db):
    for table in COMPOSITE_TABLES:
        assert indicator_db.fetchval("SELECT obj_description(%s::regclass)", (table,))
        missing = indicator_db.fetchall(
            "SELECT a.attname FROM pg_attribute a WHERE a.attrelid = %s::regclass "
            "AND a.attnum > 0 AND NOT a.attisdropped "
            "AND col_description(a.attrelid, a.attnum) IS NULL",
            (table,),
        )
        assert not missing, (table, missing)


def test_0075_changes_the_value_views_join_and_none_of_its_rows(built, invoke):
    from fafnir.db import migrate as m

    def view():
        rows = built.db.fetchall(
            "SELECT * FROM mart.v_indicator_composite_value ORDER BY vintage_id"
        )
        [definition] = built.db.fetchone(
            "SELECT pg_get_viewdef('mart.v_indicator_composite_value'::regclass) AS d"
        ).values()
        return rows, "v.indicator_id = x.indicator_id" in definition

    built.history(months=30)
    invoke("update")
    rows, joined = view()
    assert rows and joined
    later = [mig.version for mig in m.discover_migrations() if mig.version >= "0075"]
    try:
        assert m.rollback(built.db.dsn, steps=len(later)) == later[::-1]
        assert view() == (rows, False)
    finally:
        assert m.migrate(built.db.dsn) == later


def test_0062_refuses_to_roll_back_over_a_stored_computation_then_goes(built, invoke):
    from fafnir.db import migrate as m

    built.history(months=30)
    invoke("update")
    # The migrations after 0062 go first; none of them refuses over a composite.
    later = [mig.version for mig in m.discover_migrations() if mig.version > "0062"]
    assert m.rollback(built.db.dsn, steps=len(later)) == later[::-1]
    with pytest.raises(Exception, match="purge them before rolling 0062 back"):
        m.rollback(built.db.dsn, steps=1)
    empty(built.db)
    assert m.rollback(built.db.dsn, steps=1) == ["0062"]
    try:
        for table in COMPOSITE_TABLES:
            assert built.db.fetchval("SELECT to_regclass(%s)", (table,)) is None
        # 0058's refusal is back.
        Built(built.db)
        with pytest.raises(psycopg.errors.FeatureNotSupported, match="EI-13"):
            _mart(built.db, day("2016-01-01"))
        empty(built.db)
    finally:
        assert m.migrate(built.db.dsn) == ["0062", *later]
