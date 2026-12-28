"""dismal's contracts as fafnir reads them (#336; dismal v0.2.2).

The vendored schemas are byte copies of dismal v0.2.2's, held to their checksums
here; a document naming a contract or version fafnir does not read is refused
before anything is written; values stay as the source's text; each parser
refuses a document that breaks its contract; and every mode is the command
dismal takes. All documents are SYNTHETIC (dismal_documents.py).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import date
from importlib import resources
from test.fafnir import dismal_documents as docs

import pytest

from fafnir.indicators import contracts
from fafnir.sources import bea, bls, dismal
from fafnir.sources.base import SourceError, TransientSourceError
from fafnir.sources.fred import (
    FredClient,
    current_release,
    parse_release_calendar,
    parse_series_release,
    parse_vintages,
)

#: dismal v0.2.2's schemas/contracts/*.schema.json (the same bytes as v0.2.1's).
#: To refresh for a new dismal release: copy its files into
#: src/fafnir/indicators/schemas/ unchanged, run `sha256sum` on them, and update
#: these with the release named in fafnir.sources.dismal.DISMAL_RELEASE.
CHECKSUMS = {
    "dismal.bea.values.v1.schema.json": (
        "dff6d9876c582b6a80d36a6b2a9166d2900a113f0d0cff198b4f824de27eebc7"
    ),
    "dismal.bls.values.v1.schema.json": (
        "8fdf20f3ab4cabb6afc25beaa8cb05295d3e0bfd33e6b8c10e71eb8d5feb9cc0"
    ),
    "dismal.fred.release_calendar.v1.schema.json": (
        "e526e0753863ec4f41687486b1963b1261023297bcbd1a1d8a7bf1e45d2ad0b9"
    ),
    "dismal.fred.series_release.v1.schema.json": (
        "a310caaa3d54262f25fbaa6e68ca4f8e3a3eadd248fe5cf90b2a8fa60d88dc8c"
    ),
    "dismal.fred.vintages.v1.schema.json": (
        "bd4a79a3d3d22dc6ea5176621169d851f3c4506c6c0d59fbec914e84eaf49ef6"
    ),
}

VINTAGE_ROWS = [
    ("2020-01-01", "2020-02-07", "2020-03-05", "100.1"),
    ("2020-01-01", "2020-03-06", "9999-12-31", "100.10"),
    ("2020-02-01", "2020-03-06", "2020-04-02", "."),
    ("2020-02-01", "2020-04-03", "9999-12-31", "-0.5"),
]


def _valid_documents():
    return {
        dismal.FRED_VINTAGES: docs.vintages("TESTA", VINTAGE_ROWS),
        dismal.FRED_SERIES_RELEASE: docs.series_release(
            "TESTA", [(50, "Synthetic Release", "2000-01-01", "9999-12-31")]
        ),
        dismal.FRED_RELEASE_CALENDAR: docs.release_calendar(
            50, "2020-01-01", "2020-12-31", ["2020-02-07", "2020-03-06"]
        ),
        dismal.BLS_VALUES: docs.bls("TESTBLS01", [("2020", "M01", "250.5")]),
        dismal.BEA_VALUES: docs.bea(
            "NIPA", "T00001", "TESTKEY", [("2020Q1", "1,234.5")]
        ),
    }


# -- the vendored schemas --------------------------------------------------
def test_the_vendored_schemas_are_dismal_0_2_2s_byte_for_byte():
    assert dismal.DISMAL_RELEASE == "0.2.2"
    folder = resources.files("fafnir.indicators.schemas")
    found = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in folder.iterdir()
        if p.name.endswith(".json")
    }
    assert found == CHECKSUMS


def test_every_contract_fafnir_reads_has_its_schema():
    for contract, versions in dismal.CONTRACTS.items():
        for version in versions:
            schema = contracts.load_schema(contract, version)
            assert schema["properties"]["contract"]["const"] == contract


@pytest.mark.parametrize("contract", sorted(dismal.CONTRACTS))
def test_the_synthetic_documents_validate_against_dismals_schemas(contract):
    payload = _valid_documents()[contract]
    contracts.validate(payload, contract, 1)


# -- refusals before anything is written -----------------------------------
@pytest.mark.parametrize(
    "change, says",
    [
        ({"contract_version": 2}, "version 2 is not one this fafnir reads"),
        ({"contract_version": True}, "version True is not one"),
        ({"contract": "dismal.fred.vintages_v2"}, "names contract"),
        ({"contract": "dismal.fred.series_release"}, "names contract"),
        ({"dismal_version": None}, "no dismal_version"),
    ],
)
def test_an_unknown_contract_or_version_is_refused(change, says):
    payload = {**_valid_documents()[dismal.FRED_VINTAGES], **change}
    with pytest.raises(dismal.ContractRefused, match=says):
        dismal.read_document(json.dumps(payload), dismal.FRED_VINTAGES)


def test_a_document_that_is_not_json_or_not_an_object_is_refused():
    with pytest.raises(dismal.ContractRefused):
        dismal.read_document("not json", dismal.FRED_VINTAGES)
    with pytest.raises(dismal.ContractRefused):
        dismal.read_document("[1, 2]", dismal.FRED_VINTAGES)


def test_a_document_that_breaks_its_schema_is_refused_naming_the_error():
    payload = _valid_documents()[dismal.FRED_VINTAGES]
    payload["observations"][0]["value"] = "1e5"
    with pytest.raises(dismal.ContractRefused, match="observations"):
        contracts.validate(payload, dismal.FRED_VINTAGES, 1)


def test_a_field_added_within_a_version_is_read():
    """dismal only adds fields within a contract version: fafnir reads past them."""
    payload = {**_valid_documents()[dismal.FRED_VINTAGES], "added_later": {"x": 1}}
    document = dismal.read_document(json.dumps(payload), dismal.FRED_VINTAGES)
    assert parse_vintages(document.payload).rows


# -- values stay text ------------------------------------------------------
def test_values_are_kept_as_the_sources_text():
    text = json.dumps(_valid_documents()[dismal.FRED_VINTAGES])
    document = dismal.read_document(text, dismal.FRED_VINTAGES)
    assert document.text == text
    assert document.sha256 == hashlib.sha256(text.encode()).hexdigest()
    rows = parse_vintages(document.payload, "TESTA").rows
    assert [r.value_text for r in rows] == ["100.1", "100.10", ".", "-0.5"]


def test_bls_and_bea_values_are_their_text_markers_and_separators_included():
    rows = bls.parse_values(
        docs.bls(
            "TESTBLS01",
            [("2020", "M01", "250.5"), ("2020", "M02", "-"), ("2020", "M13", "251")],
        ),
        "TESTBLS01",
    )
    assert [(r.obs_date, r.frequency, r.value_text) for r in rows] == [
        (date(2020, 1, 1), "M", "250.5"),
        (date(2020, 2, 1), "M", "-"),
        (date(2020, 1, 1), "A", "251"),
    ]
    rows = bea.parse_values(
        docs.bea(
            "NIPA",
            "T00001",
            "TESTKEY",
            [("2020Q2", "1,234.5"), ("2020M03", "(NA)"), ("2020", "7")],
        ),
        "TESTKEY",
    )
    assert [(r.obs_date, r.frequency, r.value_text) for r in rows] == [
        (date(2020, 4, 1), "Q", "1,234.5"),
        (date(2020, 3, 1), "M", "(NA)"),
        (date(2020, 1, 1), "A", "7"),
    ]


# -- the parsers' own refusals ---------------------------------------------
def test_a_vintage_document_breaking_its_contract_is_refused():
    base = _valid_documents()[dismal.FRED_VINTAGES]
    twice = json.loads(json.dumps(base))
    twice["observations"].append(dict(twice["observations"][0]))
    with pytest.raises(dismal.ContractRefused, match="second row"):
        parse_vintages(twice)
    backwards = json.loads(json.dumps(base))
    backwards["observations"][0]["realtime_end"] = "2020-01-01"
    with pytest.raises(dismal.ContractRefused, match="ends before"):
        parse_vintages(backwards)
    early = docs.vintages("TESTA", VINTAGE_ROWS[1:], start="2020-03-06")
    early["observations"][0]["realtime_start"] = "2020-03-01"
    with pytest.raises(dismal.ContractRefused, match="before the window"):
        parse_vintages(early)
    with pytest.raises(dismal.ContractRefused, match="not TESTB"):
        parse_vintages(base, "TESTB")


def test_a_window_is_whole_only_from_freds_first_real_time_date():
    assert parse_vintages(docs.vintages("TESTA", VINTAGE_ROWS)).is_full
    clipped = docs.vintages("TESTA", VINTAGE_ROWS[1:], start="2020-03-06")
    assert not parse_vintages(clipped).is_full


def test_the_current_release_is_the_single_row_still_current():
    rows = parse_series_release(
        docs.series_release(
            "TESTA",
            [
                (40, "Old Release", "2000-01-01", "2010-12-31"),
                (50, "Synthetic Release", "2011-01-01", "9999-12-31"),
            ],
        ),
        "TESTA",
    )
    assert current_release(rows).release_id == 50
    two = [r for r in rows] + [rows[-1]]
    assert current_release(two) is None


def test_a_release_calendar_date_outside_its_window_is_refused():
    calendar = docs.release_calendar(50, "2020-01-01", "2020-12-31", ["2020-02-07"])
    assert parse_release_calendar(calendar, 50).dates == (date(2020, 2, 7),)
    calendar["release_dates"].append({"release_id": 50, "date": "2021-01-08"})
    with pytest.raises(dismal.ContractRefused, match="outside"):
        parse_release_calendar(calendar, 50)
    with pytest.raises(dismal.ContractRefused, match="not 51"):
        parse_release_calendar(
            docs.release_calendar(50, "2020-01-01", "2020-12-31", []), 51
        )


def test_a_period_code_the_agency_does_not_define_refuses_the_document():
    bad = docs.bls("TESTBLS01", [("2020", "M01", "1")])
    bad["series"][0]["observations"][0]["period"] = "W01"
    with pytest.raises(dismal.ContractRefused, match="W01"):
        bls.parse_values(bad, "TESTBLS01")
    bad = docs.bea("NIPA", "T00001", "TESTKEY", [("2020W1", "1")])
    with pytest.raises(dismal.ContractRefused, match="2020W1"):
        bea.parse_values(bad, "TESTKEY")
    with pytest.raises(ValueError, match="DATASET/TABLE/SERIES_KEY"):
        bea.split_source_code("NIPA/T00001")


# -- the commands dismal takes ---------------------------------------------
class Runner:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr
        self.commands = []

    def __call__(self, command, **kwargs):
        self.commands.append(list(command))
        return subprocess.CompletedProcess(
            command, self.returncode, self.stdout, self.stderr
        )


def test_each_mode_is_the_command_dismal_takes():
    fake = docs.FakeDismal()
    fake.vintages["TESTA"] = VINTAGE_ROWS
    fake.releases["TESTA"] = [(50, "Synthetic Release", "2000-01-01", "9999-12-31")]
    fake.calendars[50] = ["2020-02-07"]
    fake.bls["TESTBLS01"] = [("2020", "M01", "1")]
    fake.bea[("NIPA", "T00001", "TESTKEY")] = [("2020Q1", "1")]
    fred = FredClient("dismal", runner=fake)
    fred.vintages("TESTA")
    fred.vintages("TESTA", realtime_start=date(2020, 3, 6))
    fred.series_release("TESTA")
    fred.release_calendar(50, date(2020, 1, 1), date(2020, 12, 31))
    fred.series_info("TESTA")
    bls.BlsClient("dismal", runner=fake).values("TESTBLS01", "2019-01", "2020-12")
    bea.BeaClient("dismal", runner=fake).values("NIPA", "T00001", "Q", "2019", "2020")
    assert fake.commands == [
        ["fred", "data", "TESTA", "--vintages", "all", "--format", "json"],
        ["fred", "data", "TESTA", "--realtime-start", "2020-03-06", "--format", "json"],
        ["fred", "series", "release", "TESTA", "--format", "json"],
        ["fred", "releases", "calendar", "50", "--start", "2020-01-01", "--end",
         "2020-12-31", "--format", "json"],
        ["fred", "data", "TESTA", "--format", "json", "--raw", "--meta", "--latest"],
        ["bls", "data", "TESTBLS01", "--document", "--start", "2019-01", "--end",
         "2020-12", "--format", "json"],
        ["bea", "data", "NIPA", "--table", "T00001", "--frequency", "Q", "--start",
         "2019", "--end", "2020", "--document", "--format", "json"],
    ]  # fmt: skip


def test_a_document_of_another_contract_is_refused_by_the_mode_that_asked():
    runner = Runner(stdout=json.dumps(_valid_documents()[dismal.FRED_SERIES_RELEASE]))
    with pytest.raises(dismal.ContractRefused, match="dismal.fred.vintages"):
        FredClient("dismal", runner=runner).vintages("TESTA")


@pytest.mark.parametrize(
    "client, code, error, says",
    [
        (bls.BlsClient, 7, SourceError, "BLS_API_KEY"),
        (bea.BeaClient, 7, SourceError, "BEA_API_KEY"),
        (FredClient, 7, SourceError, "FRED_API_KEY"),
        (bls.BlsClient, 5, TransientSourceError, "could not reach BLS"),
        (bea.BeaClient, 4, TransientSourceError, "could not reach BEA"),
        (FredClient, 3, SourceError, "exit 3"),
    ],
)
def test_each_failure_names_its_agency_and_whether_waiting_helps(
    client, code, error, says
):
    runner = Runner(returncode=code, stderr="synthetic failure\n")
    with pytest.raises(error, match=says) as caught:
        client("dismal", runner=runner).version()
    if error is SourceError:
        assert not isinstance(caught.value, TransientSourceError)
