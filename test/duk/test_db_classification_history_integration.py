"""The `classification` read against fafnir (needs FAFNIR_TEST_DSN).

What `fu` gets when it asks for industries (fafnir ADR 0025, 0028): every interval,
or the one in force on a date, with a lineage block it copies into a run manifest.
Every interval here is SYNTHETIC. How intervals are built is tested in
test/fafnir/test_classification.py; that the read answers the same over the HTTP API
is in test/fafnir_api/test_api_integration.py.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from duk.datasource import db as ds_db
from duk.datasource.base import DataSourceError
from fafnir.db import repository as repo

pytestmark = pytest.mark.integration

MANIFEST_SCHEMA = (
    Path(__file__).resolve().parents[2] / "doc/schemas/factor-manifest.schema.json"
)


@pytest.fixture()
def history(db, migrated_dsn):
    repo.ensure_exchange(db, "NYSE", "NYSE", "US")
    ids = []
    for symbol in ("ZZA", "ZZB"):
        ids.append(
            repo.upsert_security(
                db,
                primary_symbol=symbol,
                company_name=f"{symbol} Corp",
                asset_type="equity",
                exchange_code="NYSE",
                is_actively_trading=True,
            )
        )
    run_id = db.fetchval(
        "INSERT INTO ops.ingestion_run (source, endpoint, status, started_at) "
        "VALUES ('edgar', 'filing-headers', 'success', now()) "
        "RETURNING ingestion_run_id"
    )
    rows = [
        (ids[0], "2731", "2019-01-01", "2020-03-29", "carried_back", "a-1"),
        (ids[0], "2731", "2020-03-30", "2022-03-29", "filed", "a-1"),
        (ids[0], "5961", "2022-03-30", None, "filed", "a-2"),
        (ids[1], "3571", "2021-06-01", None, "filed", "b-1"),
    ]
    for sid, code, start, end, how, ref in rows:
        db.execute(
            "INSERT INTO core.security_classification_history (security_id, scheme, "
            "code, valid_from, valid_to, knowledge_source, source, source_ref, "
            "ingestion_run_id) VALUES (%s, 'sic', %s, %s, %s, %s, 'edgar', %s, %s)",
            (sid, code, start, end, how, ref, run_id),
        )
    db.execute(
        "INSERT INTO ref.industry_map_version (map_version, scheme, provenance, "
        "source_file, source_sha256, codes) VALUES ('g-test', 'sic', 'grouped', "
        "'g.csv', repeat('a', 64), 1)"
    )
    db.execute(
        "INSERT INTO ref.industry_map VALUES ('g-test', 'sic', '5961', 43, 'Rtail', "
        "'Retail')"
    )
    return migrated_dsn, ids, run_id


def test_the_whole_history_and_the_answer_on_a_date(history):
    dsn, (a, b), _ = history
    everything = ds_db.classification(dsn=dsn)
    assert [
        (r["security_id"], r["code"], r["valid_to"]) for r in everything["rows"]
    ] == [
        (a, "2731", date(2020, 3, 29)),
        (a, "2731", date(2022, 3, 29)),
        (a, "5961", None),
        (b, "3571", None),
    ]
    on = ds_db.classification(dsn=dsn, as_of="2022-03-29")
    assert {r["security_id"]: r["code"] for r in on["rows"]} == {a: "2731", b: "3571"}
    # An as-of answer carries no interval end: that is known only after the date.
    assert all("valid_to" not in r for r in on["rows"])
    early = ds_db.classification(dsn=dsn, as_of="2019-06-01")["rows"]
    assert [(r["security_id"], r["knowledge_source"]) for r in early] == [
        (a, "carried_back")
    ]
    only_b = ds_db.classification(dsn=dsn, security_ids=[b])["rows"]
    assert {r["security_id"] for r in only_b} == {b}


def test_a_named_map_version_joins_and_an_unknown_one_is_refused(history):
    dsn, (a, b), _ = history
    rows = ds_db.classification(dsn=dsn, as_of=date(2023, 1, 1), map_version="g-test")
    got = {
        r["security_id"]: (r["ff49_code"], r["model_industry"]) for r in rows["rows"]
    }
    # 3571 is not in the version: unmapped, said as None, never guessed.
    assert got == {a: (43, "Retail"), b: (None, None)}
    assert rows["lineage"]["map"]["provenance"] == "grouped"
    with pytest.raises(DataSourceError, match="no industry map version"):
        ds_db.classification(dsn=dsn, map_version="ff49-nope")


def test_the_lineage_block_names_the_state_and_fits_the_manifest(history):
    dsn, _, run_id = history
    lineage = ds_db.classification(dsn=dsn, as_of="2023-01-01")["lineage"]
    assert lineage["read"] == "classification"
    assert lineage["relations"][0] == "mart.fn_classification_as_of"
    (source,) = lineage["sources"]
    assert source["relation"] == "core.security_classification_history"
    assert source["max_ingestion_run_id"] == run_id
    assert (source["intervals"], source["securities"]) == (4, 2)
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(MANIFEST_SCHEMA.read_text("utf-8"))
    block = {"$ref": "#/$defs/lineage_block", "$defs": schema["$defs"]}
    jsonschema.Draft202012Validator(
        block, format_checker=jsonschema.FormatChecker()
    ).validate(json.loads(json.dumps(lineage)))
