"""The NBER turn file: read, checked and planned (#383; ADR 0031 §4).

What could silently go wrong: a turn loaded with a date the committee never
announced (a typo, a turn month in place of the announcement), a loaded date
quietly edited, a file that drops a turn; a turn before 1980 passed off as an
announcement, or given a known-from date other than the stated one (migration
0060). Each refusal is tested on SYNTHETIC entries; the real file is only checked
for its shape (a person checks its dates against the pages it cites).
"""

from __future__ import annotations

import datetime as dt
import textwrap
import tomllib

import pytest

from fafnir.indicators import nber

D = dt.date.fromisoformat
SRC = nber.ANNOUNCEMENT_PREFIX + "synthetic"
STATED = nber.STATED_KNOWN_FROM


def _entry(month, kind, announced, **extra) -> dict:
    return {
        "turn_month": D(month),
        "turn_type": kind,
        "announced_on": D(announced),
        "basis": "announced",
        "source_ref": SRC,
        "evidence": "DOCUMENTED",
        **extra,
    }


def _stated(month, kind, **extra) -> dict:
    return _entry(
        month,
        kind,
        STATED.isoformat(),
        **{"basis": "stated", "source_ref": nber.CHRONOLOGY_PAGE, **extra},
    )


def _doc(*entries, stated_known_from=STATED) -> dict:
    doc = {"schema_version": 2, "turn": list(entries)}
    if stated_known_from is not None:
        doc["stated_known_from"] = stated_known_from
    return doc


def _problems(doc) -> list[str]:
    with pytest.raises(nber.TurnsRefused) as caught:
        nber.parse(doc)
    return caught.value.problems


def test_a_file_parses_in_month_order():
    turns = nber.parse(
        _doc(
            _entry("2031-06-01", "trough", "2032-01-05"),
            _entry("2030-02-01", "peak", "2030-09-10", note="synthetic"),
        )
    )
    assert [t.label() for t in turns] == ["peak 2030-02", "trough 2031-06"]
    assert turns[0].row() == {
        "turn_month": "2030-02-01",
        "turn_type": "peak",
        "announced_on": "2030-09-10",
        "basis": "announced",
        "source_ref": SRC,
    }
    assert turns[0].note == "synthetic"


def test_stated_and_announced_turns_parse_together():
    """The real file's boundary: the last stated trough and the first announced
    peak are both known from 1980-06-03."""
    turns = nber.parse(
        _doc(
            _entry("1980-01-01", "peak", "1980-06-03"),
            _stated("1975-03-01", "trough"),
            _stated("1973-11-01", "peak"),
        )
    )
    assert [(t.label(), t.basis) for t in turns] == [
        ("peak 1973-11", "stated"),
        ("trough 1975-03", "stated"),
        ("peak 1980-01", "announced"),
    ]
    assert {t.announced_on for t in turns} == {STATED}
    assert turns[0].row()["basis"] == "stated"


@pytest.mark.parametrize(
    "entry, expected",
    [
        # basis is never defaulted.
        (
            {k: v for k, v in _stated("1975-03-01", "trough").items() if k != "basis"},
            "basis must be one of announced, stated",
        ),
        (
            {
                k: v
                for k, v in _entry("1980-01-01", "peak", "1980-06-03").items()
                if k != "basis"
            },
            "basis must be one of announced, stated",
        ),
        (_stated("1975-03-01", "trough", basis="known"), "basis must be one of"),
        # A stated turn is known from the stated date, and no other.
        (
            {**_stated("1975-03-01", "trough"), "announced_on": D("1980-06-04")},
            "known from the stated date 1980-06-03, not 1980-06-04",
        ),
        (
            {**_stated("1975-03-01", "trough"), "announced_on": D("1976-01-02")},
            "known from the stated date 1980-06-03, not 1976-01-02",
        ),
        # A stated turn predates the committee's first announced turn.
        (_stated("1980-01-01", "peak"), "predates the committee's first announced"),
        (
            {**_stated("2030-02-01", "peak"), "announced_on": D("2030-09-10")},
            "predates the committee's first announced",
        ),
        # Each kind cites its own page.
        (
            {**_stated("1975-03-01", "trough"), "source_ref": SRC},
            "cites NBER's chronology page",
        ),
        (
            {
                **_entry("1980-01-01", "peak", "1980-06-03"),
                "source_ref": nber.CHRONOLOGY_PAGE,
            },
            "cites the committee's announcement page",
        ),
    ],
)
def test_each_bad_basis_is_refused(entry, expected):
    problems = _problems(_doc(entry))
    assert any(expected in p for p in problems), problems


def test_the_stated_date_is_the_owners_and_is_stated_in_the_file():
    """The file states the known-from date once; a stated turn needs it, and a
    different date is refused (changing it is the owner's decision, an ADR)."""
    problems = _problems(_doc(_stated("1975-03-01", "trough"), stated_known_from=None))
    assert any("needs the file's stated_known_from" in p for p in problems), problems
    problems = _problems(
        _doc(
            {**_stated("1975-03-01", "trough"), "announced_on": D("1981-01-02")},
            stated_known_from=D("1981-01-02"),
        )
    )
    assert any("stated_known_from is" in p for p in problems), problems
    # A file of announced turns alone needs no stated date.
    assert nber.parse(
        _doc(_entry("2030-02-01", "peak", "2030-09-10"), stated_known_from=None)
    )


@pytest.mark.parametrize(
    "entry, expected",
    [
        (_entry("2030-02-15", "peak", "2030-09-10"), "not the first of a month"),
        (
            {**_entry("2030-02-01", "peak", "2030-09-10"), "turn_month": "2030-02"},
            "turn_month must be a date",
        ),
        (_entry("2030-02-01", "top", "2030-09-10"), "peak or trough"),
        (_entry("2030-02-01", "peak", "2030-02-01"), "not after the turn month"),
        (_entry("2030-02-01", "peak", "2029-12-01"), "not after the turn month"),
        (
            {**_entry("2030-02-01", "peak", "2030-09-10"), "announced_on": None},
            "announced_on must be a date",
        ),
        (
            {
                **_entry("2030-02-01", "peak", "2030-09-10"),
                "source_ref": "https://example.org/x",
            },
            "must cite NBER",
        ),
        (
            {**_entry("2030-02-01", "peak", "2030-09-10"), "evidence": "REMEMBERED"},
            "evidence must be one of",
        ),
        (
            {**_entry("2030-02-01", "peak", "2030-09-10"), "evidence": None},
            "evidence must be one of",
        ),
        (
            {**_entry("2030-02-01", "peak", "2030-09-10"), "note": 3},
            "note must be text",
        ),
        (
            {**_entry("2030-02-01", "peak", "2030-09-10"), "annouced_on": "x"},
            "unknown key 'annouced_on'",
        ),
    ],
)
def test_each_bad_entry_is_refused(entry, expected):
    problems = _problems(_doc(entry))
    assert any(expected in p for p in problems), problems


def test_the_file_level_refusals():
    assert any("schema_version" in p for p in _problems({"turn": []}))
    # Version 1 (before basis) is refused: its entries state no basis.
    assert any("schema_version" in p for p in _problems({"schema_version": 1}))
    assert any("schema_version" in p for p in _problems({"schema_version": 3}))
    assert any(
        "unknown top-level key 'turns'" in p
        for p in _problems({"schema_version": 2, "turns": []})
    )
    assert any("[[turn]]" in p for p in _problems({"schema_version": 2, "turn": {}}))
    assert any(
        "is not a table" in p for p in _problems({"schema_version": 2, "turn": [3]})
    )


def test_a_turn_listed_twice_is_refused():
    one = _entry("2030-02-01", "peak", "2030-09-10")
    assert any("listed twice" in p for p in _problems(_doc(one, one)))


def test_two_peaks_in_a_row_are_refused():
    problems = _problems(
        _doc(
            _entry("2030-02-01", "peak", "2030-09-10"),
            _entry("2032-02-01", "peak", "2032-09-10"),
        )
    )
    assert any("alternate" in p for p in problems), problems


def test_a_later_turn_announced_before_an_earlier_one_is_refused():
    problems = _problems(
        _doc(
            _entry("2030-02-01", "peak", "2031-09-10"),
            _entry("2030-10-01", "trough", "2031-03-01"),
        )
    )
    assert any("before the earlier peak 2030-02" in p for p in problems), problems


def test_every_problem_is_listed_at_once():
    problems = _problems(
        _doc(
            _entry("2030-02-15", "peak", "2030-09-10"),
            {**_entry("2031-02-01", "trough", "2031-09-10"), "evidence": "GUESS"},
        )
    )
    assert len(problems) == 2


def test_load_refuses_text_that_is_not_toml(tmp_path):
    path = tmp_path / "turns.toml"
    path.write_text("schema_version = \n", encoding="utf-8")
    with pytest.raises(nber.TurnsRefused, match="not TOML"):
        nber.load(path)


def test_load_reads_a_file(tmp_path):
    path = tmp_path / "turns.toml"
    path.write_text(
        textwrap.dedent(f"""\
            schema_version = 2
            stated_known_from = 1980-06-03
            [[turn]]
            turn_month = 1975-03-01
            turn_type = "trough"
            announced_on = 1980-06-03
            basis = "stated"
            source_ref = "{nber.CHRONOLOGY_PAGE}"
            evidence = "DOCUMENTED"
            [[turn]]
            turn_month = 2030-02-01
            turn_type = "peak"
            announced_on = 2030-09-10
            basis = "announced"
            source_ref = "{SRC}"
            evidence = "DOCUMENTED"
            """),
        encoding="utf-8",
    )
    assert [(t.label(), t.basis) for t in nber.load(path)] == [
        ("trough 1975-03", "stated"),
        ("peak 2030-02", "announced"),
    ]


def test_load_refuses_an_entry_without_a_basis(tmp_path):
    path = tmp_path / "turns.toml"
    path.write_text(
        textwrap.dedent(f"""\
            schema_version = 2
            [[turn]]
            turn_month = 2030-02-01
            turn_type = "peak"
            announced_on = 2030-09-10
            source_ref = "{SRC}"
            evidence = "DOCUMENTED"
            """),
        encoding="utf-8",
    )
    with pytest.raises(nber.TurnsRefused, match="basis must be one of"):
        nber.load(path)


# -- plan -------------------------------------------------------------------
def _turn(month, kind, announced, source=SRC, basis="announced") -> nber.Turn:
    return nber.Turn(D(month), kind, D(announced), source, basis)


def test_plan_adds_what_the_table_lacks_and_keeps_what_matches():
    stored = [_turn("2030-02-01", "peak", "2030-09-10")]
    wanted = stored + [_turn("2031-06-01", "trough", "2032-01-05")]
    plan = nber.plan(wanted, stored)
    assert [t.label() for t in plan.add] == ["trough 2031-06"]
    assert [t.label() for t in plan.unchanged] == ["peak 2030-02"]
    assert not plan.drift
    assert plan.summary()["counts"] == {
        "add": 1,
        "refused": 0,
        "unchanged": 1,
        "not_in_file": 0,
    }
    assert plan.summary()["add_by_basis"] == {"announced": 1, "stated": 0}


def test_plan_adds_stated_turns_as_new_keys_beside_announced_ones():
    stored = [_turn("1980-01-01", "peak", "1980-06-03")]
    wanted = stored + [
        _turn("1975-03-01", "trough", "1980-06-03", nber.CHRONOLOGY_PAGE, "stated")
    ]
    plan = nber.plan(wanted, stored)
    assert [(t.label(), t.basis) for t in plan.add] == [("trough 1975-03", "stated")]
    assert plan.summary()["add_by_basis"] == {"announced": 0, "stated": 1}
    assert plan.summary()["add"][0]["basis"] == "stated"


def test_plan_never_edits_a_loaded_turn():
    stored = [_turn("2030-02-01", "peak", "2030-09-10")]
    for changed in (
        _turn("2030-02-01", "peak", "2030-09-11"),
        _turn("2030-02-01", "peak", "2030-09-10", SRC + "-corrected"),
        # A loaded turn's basis is part of what is never edited.
        _turn("2030-02-01", "peak", "2030-09-10", basis="stated"),
    ):
        plan = nber.plan([changed], stored)
        assert plan.add == [] and plan.drift
        [(turn, why)] = plan.refused
        assert turn == changed and "never edited" in why
        assert plan.summary()["refused"][0]["reason"] == why


def test_plan_reports_a_loaded_turn_missing_from_the_file():
    stored = [_turn("2030-02-01", "peak", "2030-09-10")]
    plan = nber.plan([], stored)
    assert plan.not_in_file == stored and plan.drift and plan.add == []


def test_the_reviewed_file_parses():
    """The shape only: whether each date is NBER's is checked by a person
    against the page its ``source_ref`` names. The counts are the file's by
    basis: twelve committee announcements and the 57 turns before 1980 (the
    owner's decision of 2026-12-07), 69 in all, which is NBER's chronology."""
    path = nber.find_turns_file()
    with open(path, "rb") as handle:
        raw = tomllib.load(handle)
    turns = nber.load(path)  # every date parses and every rule holds
    by_basis = {b: [t for t in turns if t.basis == b] for b in nber.BASES}
    assert {b: len(ts) for b, ts in by_basis.items()} == {
        "announced": 12,
        "stated": 57,
    }
    assert all(t.evidence == "DOCUMENTED" for t in turns)
    # The file is written in month order, and lists no turn twice.
    keys = [(e["turn_month"], e["turn_type"]) for e in raw["turn"]]
    assert keys == sorted(keys) and len(set(keys)) == len(keys)
    # Each announcement page is cited once; every stated turn cites the table.
    announced = [t.source_ref for t in by_basis["announced"]]
    assert len(set(announced)) == len(announced)
    assert {t.source_ref for t in by_basis["stated"]} == {nber.CHRONOLOGY_PAGE}


def test_find_turns_file_honours_the_environment(tmp_path, monkeypatch):
    path = tmp_path / "x.toml"
    monkeypatch.setenv("FAFNIR_NBER_TURNS", str(path))
    with pytest.raises(FileNotFoundError, match="FAFNIR_NBER_TURNS"):
        nber.find_turns_file()
    path.write_text("schema_version = 2\n", encoding="utf-8")
    assert nber.find_turns_file() == path
