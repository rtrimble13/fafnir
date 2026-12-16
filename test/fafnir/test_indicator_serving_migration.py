"""Migration 0061 (serving the indicator reads: EI-6; ADR 0033 §6, ADR 0034 §4).

What could silently go wrong:

* a key issued before 0061 is served third_party series, because the new column
  defaulted to true or was left NULL; or a default survives, so a key inserted
  without saying is served or withheld by accident;
* a derived series or a composite is served as public when an input or a member
  is third_party (ADR 0034 §4: served as its most restrictive input);
* the calendar view drops a release date, or names the wrong series;
* the down leaves an object behind, or loses a key.

Every row is SYNTHETIC.
"""

from __future__ import annotations

from test.fafnir.indicator_reads_fixture import Rows

import psycopg
import pytest

from fafnir.db import migrate as m

pytestmark = pytest.mark.integration

VIEWS = ("mart.v_indicator_release_calendar", "mart.v_indicator_licence")
KEY_COLUMNS = (
    "SELECT attname FROM pg_attribute WHERE attrelid = 'ops.api_key'::regclass "
    "AND attnum > 0 AND NOT attisdropped ORDER BY attnum"
)


def _version() -> str:
    found = [
        mig.version
        for mig in m.discover_migrations()
        if mig.name == "indicator_serving"
    ]
    assert len(found) == 1, found
    return found[0]


def _since(version: str) -> list[str]:
    return [mig.version for mig in m.discover_migrations() if mig.version >= version]


def _key(db, key_id: str, name: str, **extra) -> None:
    columns = ["key_id", "name", "key_sha256", "created_by", *extra]
    db.execute(
        f"INSERT INTO ops.api_key ({', '.join(columns)}) VALUES "
        f"({', '.join(['%s'] * len(columns))})",
        (key_id, name, "0" * 64, "tester", *extra.values()),
    )


@pytest.fixture()
def keys_emptied(indicator_db):
    indicator_db.execute("DELETE FROM ops.api_key WHERE created_by = 'tester'")
    yield indicator_db
    indicator_db.execute("DELETE FROM ops.api_key WHERE created_by = 'tester'")


def test_0061_runs_up_down_and_up_and_withholds_every_existing_key(keys_emptied):
    db = keys_emptied
    serving = _version()
    since = _since(serving)
    assert m.rollback(db.dsn, steps=len(since)) == since[::-1]
    before = [r["attname"] for r in db.fetchall(KEY_COLUMNS)]
    assert "serves_third_party" not in before
    for view in VIEWS:
        assert db.fetchval("SELECT to_regclass(%s)", (view,)) is None
    _key(db, "aaaaaaaaaaaa", "laptop")

    assert m.migrate(db.dsn, target=serving)[-1] == serving
    assert db.fetchall(
        "SELECT key_id, serves_third_party FROM ops.api_key "
        "WHERE created_by = 'tester'"
    ) == [{"key_id": "aaaaaaaaaaaa", "serves_third_party": False}]
    assert (
        db.fetchval(
            "SELECT column_default FROM information_schema.columns WHERE "
            "table_schema = 'ops' AND table_name = 'api_key' AND "
            "column_name = 'serves_third_party'"
        )
        is None
    )
    for view in VIEWS:
        assert db.fetchval("SELECT to_regclass(%s)", (view,)) == view

    # Only 0061 is applied of the migrations since it: the migrate above stopped
    # there. The down keeps the key and removes everything 0061 added.
    assert m.rollback(db.dsn, steps=1) == [serving]
    assert [r["attname"] for r in db.fetchall(KEY_COLUMNS)] == before
    assert (
        db.fetchval("SELECT count(*) FROM ops.api_key WHERE created_by = 'tester'") == 1
    )
    for view in VIEWS:
        assert db.fetchval("SELECT to_regclass(%s)", (view,)) is None
    assert m.migrate(db.dsn) == since


def test_every_key_says_whether_it_is_served_third_party(keys_emptied):
    with pytest.raises(psycopg.errors.NotNullViolation, match="serves_third_party"):
        _key(keys_emptied, "bbbbbbbbbbbb", "nobody-said")
    _key(keys_emptied, "cccccccccccc", "owner", serves_third_party=True)


def test_the_tiers_read_the_new_views(indicator_db):
    for view in VIEWS:
        for role in ("fafnir_read", "fafnir_app", "fafnir_ops"):
            assert indicator_db.fetchval(
                "SELECT has_table_privilege(%s, %s, 'SELECT')", (role, view)
            ), (role, view)


# ---------------------------------------------------------------------------
# mart.v_indicator_licence: served as the most restrictive input
# ---------------------------------------------------------------------------
def _derived(db, code: str, inputs: list[str], **extra) -> None:
    columns = {
        "code": code,
        "source": "derived",
        "title": "Synthetic",
        "frequency": "M",
        "geography": "US",
        "tier": "core",
        "licence": "derived",
        "derivation": "synthetic",
        "derivation_version": 1,
        "inputs": inputs,
        **extra,
    }
    db.execute(
        f"INSERT INTO core.indicator_series ({', '.join(columns)}) VALUES "
        f"({', '.join(['%s'] * len(columns))})",
        tuple(columns.values()),
    )


def test_a_derived_series_and_a_composite_are_served_as_their_inputs(indicator_db):
    db = indicator_db
    rows = Rows(db)
    rows.series("PUB")
    rows.series("TP", panel="coincident")
    rows.series("TPLATER", panel="lagging")
    db.execute(
        "UPDATE core.indicator_series SET licence = 'third_party' "
        "WHERE code IN ('TP', 'TPLATER')"
    )
    _derived(db, "SPREAD", ["treasury:DGS10", "treasury:DGS3MO"])
    _derived(db, "FROMPUB", ["indicator:PUB"])
    _derived(db, "FROMTP", ["indicator:TP", "indicator:PUB"])
    _derived(db, "TWOSTEP", ["indicator:FROMTP"])  # reaches TP through FROMTP
    _derived(
        db,
        "COMP_C",
        None,
        composite_of="coincident",
        base_year=2016,
        min_member_share="0.5",
    )
    _derived(
        db, "COMP_L", None, composite_of="leading", base_year=2016,
        min_member_share="0.5",
    )  # fmt: skip
    # TPLATER is a member of the leading composite by its own declaration.
    db.execute(
        "UPDATE core.indicator_series SET composite = 'leading', "
        "composite_basis = 'level', composite_change = 'sym_pct', sign = 1 "
        "WHERE code = 'TPLATER'"
    )
    got = {
        r["code"]: (r["licence"], r["served_as"], list(r["third_party_inputs"]))
        for r in db.fetchall("SELECT * FROM mart.v_indicator_licence")
    }
    assert got == {
        "PUB": ("public", "public", []),
        "TP": ("third_party", "third_party", []),
        "TPLATER": ("third_party", "third_party", []),
        "SPREAD": ("derived", "public", []),
        "FROMPUB": ("derived", "public", []),
        "FROMTP": ("derived", "third_party", ["TP"]),
        "TWOSTEP": ("derived", "third_party", ["TP"]),
        "COMP_C": ("derived", "third_party", ["TP"]),
        "COMP_L": ("derived", "third_party", ["TPLATER"]),
    }


def test_the_calendar_names_each_releases_series(indicator_db):
    db = indicator_db
    rows = Rows(db)
    rows.series("SYNA")
    rows.series("SYNB")
    release = db.fetchval(
        "INSERT INTO core.indicator_release (source, source_release_id, name) "
        "VALUES ('fred', '9002', 'Synthetic') RETURNING release_id"
    )
    db.execute(
        "UPDATE core.indicator_series SET release_id = %s WHERE code IN "
        "('SYNB', 'SYNA')",
        (release,),
    )
    db.execute(
        "INSERT INTO core.indicator_release_date (release_id, release_date) "
        "VALUES (%s, '2024-05-03'), (%s, '2024-06-07')",
        (release, release),
    )
    assert db.fetchall(
        "SELECT release_date::text, source_release_id, codes, kind "
        "FROM mart.v_indicator_release_calendar ORDER BY release_date"
    ) == [
        {
            "release_date": "2024-05-03",
            "source_release_id": "9002",
            "codes": ["SYNA", "SYNB"],
            "kind": None,
        },
        {
            "release_date": "2024-06-07",
            "source_release_id": "9002",
            "codes": ["SYNA", "SYNB"],
            "kind": None,
        },
    ]
