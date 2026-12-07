"""The NBER turn file: read, checked and planned (#383; ADR 0031 §4).

What could silently go wrong: a turn loaded with a date the committee never
announced (a typo, a turn month in place of the announcement), a loaded date
quietly edited, a file that drops a turn. Each refusal is tested on SYNTHETIC
entries; the real file is only checked to parse (a person checks its dates
against the pages it cites).
"""

from __future__ import annotations

import datetime as dt
import textwrap

import pytest

from fafnir.indicators import nber

D = dt.date.fromisoformat
SRC = "https://www.nber.org/synthetic"


def _entry(month, kind, announced, **extra) -> dict:
    return {
        "turn_month": D(month),
        "turn_type": kind,
        "announced_on": D(announced),
        "source_ref": SRC,
        "evidence": "DOCUMENTED",
        **extra,
    }


def _doc(*entries) -> dict:
    return {"schema_version": 1, "turn": list(entries)}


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
        "source_ref": SRC,
    }
    assert turns[0].note == "synthetic"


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
    assert any("schema_version" in p for p in _problems({"schema_version": 2}))
    assert any(
        "unknown top-level key 'turns'" in p
        for p in _problems({"schema_version": 1, "turns": []})
    )
    assert any("[[turn]]" in p for p in _problems({"schema_version": 1, "turn": {}}))
    assert any(
        "is not a table" in p for p in _problems({"schema_version": 1, "turn": [3]})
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
            schema_version = 1
            [[turn]]
            turn_month = 2030-02-01
            turn_type = "peak"
            announced_on = 2030-09-10
            source_ref = "{SRC}"
            evidence = "DOCUMENTED"
            """),
        encoding="utf-8",
    )
    assert [t.label() for t in nber.load(path)] == ["peak 2030-02"]


# -- plan -------------------------------------------------------------------
def _turn(month, kind, announced, source=SRC) -> nber.Turn:
    return nber.Turn(D(month), kind, D(announced), source)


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


def test_plan_never_edits_a_loaded_turn():
    stored = [_turn("2030-02-01", "peak", "2030-09-10")]
    for changed in (
        _turn("2030-02-01", "peak", "2030-09-11"),
        _turn("2030-02-01", "peak", "2030-09-10", SRC + "-corrected"),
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
    """The format only: whether each date is NBER's is checked by a person
    against the page its ``source_ref`` names."""
    turns = nber.load(nber.find_turns_file())
    assert turns, "the reviewed file lists no turn"
    assert all(t.source_ref.startswith(nber.SOURCE_PREFIX) for t in turns)
    assert all(t.evidence == "DOCUMENTED" for t in turns)
    assert len({t.source_ref for t in turns}) == len(turns)


def test_find_turns_file_honours_the_environment(tmp_path, monkeypatch):
    path = tmp_path / "x.toml"
    monkeypatch.setenv("FAFNIR_NBER_TURNS", str(path))
    with pytest.raises(FileNotFoundError, match="FAFNIR_NBER_TURNS"):
        nber.find_turns_file()
    path.write_text("schema_version = 1\n", encoding="utf-8")
    assert nber.find_turns_file() == path
