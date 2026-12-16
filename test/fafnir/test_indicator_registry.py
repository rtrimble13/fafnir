"""Planning a registry sync, and the checks around it (ADR 0031; #334). No database.

The plan is what `fafnir indicators sync` applies, so every rule that can let a
wrong row in is tested here, against a registry built by hand: activation needs a
lag rule and bounds, identity never changes, history is appended in date order,
nothing leaves by sync, and one refused part refuses its whole entry. The
integration suite (test_indicators_cli.py) runs the same plans against a database.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from pathlib import Path
from test.fafnir import indicator_samples as samples

import pytest

from fafnir.indicators import inventory as inv
from fafnir.indicators import registry as reg


def _stored(entry: inv.Series, *, state="active", state_from="-infinity", **fields):
    """The registry as a sync of ``entry`` leaves it."""
    canonical = None
    empirical = None
    if not entry.is_composite:
        canonical = {
            "panel": entry.panel,
            "source": entry.canonical,
            "effective_from": "-infinity",
        }
        if entry.empirical:
            empirical = {
                "method": entry.empirical["method"],
                "evidence": inv.evidence_of(entry.empirical),
                "effective_from": "-infinity",
            }
    stored_fields = entry.fields()
    if stored_fields["inputs"] is not None:
        stored_fields["inputs"] = list(stored_fields["inputs"])  # TEXT[] reads a list
    stored_fields.update(fields)
    return reg.Stored(
        indicator_id=1,
        fields=stored_fields,
        state=state,
        state_from=state_from,
        canonical=canonical,
        empirical=empirical,
    )


def _synced(inventory: inv.Inventory, **overrides) -> reg.State:
    series = {code: _stored(entry) for code, entry in inventory.series.items()}
    series.update(overrides)
    return reg.State(series=series)


def _only(plan: reg.Plan, code: str) -> list[reg.Change]:
    return [c for c in plan.changes if c.code == code]


def _reasons(plan: reg.Plan, code: str) -> str:
    return " | ".join(r for x in plan.refusals if x.code == code for r in x.reasons)


# -- adding ---------------------------------------------------------------
def test_an_empty_registry_gets_every_series_with_its_first_records():
    plan = reg.plan_sync(samples.parse(), reg.State(series={}))
    assert not plan.refusals and not plan.drift
    assert [c.code for c in plan.changes] == [
        "EI_LEADING",
        "TESTA",
        "TESTW",
        "TESTB",
        "TESTD",
    ]
    assert {c.action for c in plan.changes} == {"add"}

    add = _only(plan, "TESTA")[0]
    assert add.lifecycle == ({"state": "active", "effective_from": "-infinity"},)
    canonical, empirical = add.classifications
    assert canonical == {
        "basis": "canonical",
        "panel": "leading",
        "source": "Synthetic list",
        "method": None,
        "evidence": None,
        "is_record_of_use": True,
        "effective_from": "-infinity",
    }
    # The empirical record is evidence: no panel, never the record of use.
    assert empirical["panel"] is None and empirical["is_record_of_use"] is False
    assert empirical["method"] == "tp-t"
    assert empirical["evidence"] == {
        "peaks_median": -3.0,
        "peaks_n": 4,
        "troughs_median": -1.0,
        "troughs_n": 4,
    }
    # Bounds are exact decimals, from text and from TOML numbers alike.
    assert add.fields["bound_high"] == Decimal("1000")
    assert _only(plan, "TESTW")[0].fields["bound_high"] == Decimal("9000000")
    # A composite is not classified: composite_of is its panel.
    assert _only(plan, "EI_LEADING")[0].classifications == ()
    assert _only(plan, "EI_LEADING")[0].fields["composite_of"] == "leading"


@pytest.mark.parametrize(
    "code, old, new, gap",
    [
        ("TESTA", "lag_rule_days = 35\n", "", "no lag_rule_days"),
        ("TESTA", 'bounds = ["0", "1000"]\n', "", "no bounds"),
        ("EI_LEADING", 'bounds = ["0", "500"]\n', "", "no bounds"),
    ],
)
def test_a_series_without_a_lag_rule_or_bounds_is_never_made_active(
    code, old, new, gap
):
    text = samples.edit(samples.SAMPLE, code, old, new)
    plan = reg.plan_sync(samples.parse(text), reg.State(series={}))
    assert code not in {c.code for c in plan.changes}
    assert gap in _reasons(plan, code)
    assert plan.drift
    # The other entries are still applied.
    assert len(plan.changes) == 4


def test_a_derived_series_needs_bounds_but_no_lag_rule():
    """Its availability is its inputs' (ADR 0032 §2), so a lag rule would never be
    read; a value outside its bounds is still possible."""
    plan = reg.plan_sync(samples.parse(), reg.State(series={}))
    assert _only(plan, "TESTD")[0].fields["lag_rule_days"] is None
    text = samples.edit(samples.SAMPLE, "TESTD", 'bounds = ["-1000", "1000"]\n', "")
    plan = reg.plan_sync(samples.parse(text), reg.State(series={}))
    assert _reasons(plan, "TESTD") == (
        "cannot be added active: no bounds (the inventory must set them; nothing "
        "is defaulted, ADR 0031)"
    )


def test_the_real_inventory_adds_the_core_and_refuses_the_rest():
    """What a sync into an empty registry does (#335, #343, #344): add the 31 core
    series, which carry their measured lag rules and bounds, and refuse the other
    15 entries: the 12 extended series lack a lag rule and bounds, the 3
    composites lack bounds until EI-13. Nothing is defaulted."""
    inventory = inv.load(inv.find_inventory())
    plan = reg.plan_sync(inventory, reg.State(series={}))
    core = {
        c
        for c, s in inventory.series.items()
        if s.tier == "core" and not s.is_composite
    }
    assert len(core) == 31
    assert {c.code for c in plan.changes} == core
    assert all(c.action == "add" for c in plan.changes)
    assert len(plan.refusals) == 15
    reasons = {r.code: r.reasons[0] for r in plan.refusals}
    assert not core & set(reasons)
    extended = [c for c, s in inventory.series.items() if s.tier == "extended"]
    assert len(extended) == 12
    assert all("no lag_rule_days, no bounds" in reasons[c] for c in extended)
    assert all(": no bounds (" in reasons[c] for c in inventory.composites)


# -- idempotence and updates ----------------------------------------------
def test_a_registry_that_matches_the_file_changes_nothing():
    inventory = samples.parse()
    plan = reg.plan_sync(inventory, _synced(inventory))
    assert plan.changes == [] and plan.refusals == [] and not plan.drift
    assert sorted(plan.unchanged) == sorted(inventory.series)


def test_a_changed_field_is_an_update_with_before_and_after():
    inventory = samples.parse(
        samples.edit(samples.SAMPLE, "TESTA", 'title = "Synthetic A"', 'title = "A2"')
    )
    plan = reg.plan_sync(inventory, _synced(samples.parse()))
    (change,) = plan.changes
    assert (change.code, change.action, change.fields) == (
        "TESTA",
        "update",
        {"title": "A2"},
    )
    assert change.event_change() == {
        "fields": {"title": {"before": "Synthetic A", "after": "A2"}}
    }


def test_declaring_a_survey_published_within_period_is_an_update():
    """Migration 0069 adds the column false for every registered series; the
    inventory's declaration then reaches the registry through sync, as an update
    the owner authorises (ADR 0031), and nothing else changes."""
    inventory = samples.parse(
        samples.edit(
            samples.SAMPLE,
            "TESTA",
            "lag_rule_days = 35",
            "lag_rule_days = 35\npublished_within_period = true",
        )
    )
    plan = reg.plan_sync(inventory, _synced(samples.parse()))
    (change,) = plan.changes
    assert (change.code, change.action, change.fields) == (
        "TESTA",
        "update",
        {"published_within_period": True},
    )
    assert change.event_change() == {
        "fields": {"published_within_period": {"before": False, "after": True}}
    }


def test_a_source_stated_field_the_file_leaves_out_is_left_alone():
    """Units are recorded from the source by the loader (EI-3); a file that does
    not state them must not clear them."""
    inventory = samples.parse()
    state = _synced(
        inventory,
        TESTB=_stored(
            inventory.series["TESTB"], units="Percent", seasonal_adjustment="SA"
        ),
    )
    assert reg.plan_sync(inventory, state).changes == []


@pytest.mark.parametrize(
    "field, value",
    [
        ("source_code", "OTHER"),
        ("frequency", "Q"),
        ("geography", "CA"),
        ("source", "bls"),
    ],
)
def test_an_identity_field_never_changes(field, value):
    inventory = samples.parse()
    state = _synced(
        inventory, TESTB=_stored(inventory.series["TESTB"], **{field: value})
    )
    plan = reg.plan_sync(inventory, state)
    assert "TESTB" not in {c.code for c in plan.changes}
    assert f"{field} is " in _reasons(plan, "TESTB")
    assert "it never changes" in _reasons(plan, "TESTB")


def test_one_refused_part_refuses_the_whole_entry():
    """A title change rides with an identity change: neither is written."""
    text = samples.edit(
        samples.SAMPLE, "TESTB", 'title = "Synthetic B"', 'title = "B2"'
    )
    inventory = samples.parse(text)
    state = _synced(
        inventory, TESTB=_stored(samples.parse().series["TESTB"], frequency="Q")
    )
    plan = reg.plan_sync(inventory, state)
    assert _only(plan, "TESTB") == []
    assert "frequency" in _reasons(plan, "TESTB")


def test_removing_the_bounds_of_an_active_series_is_refused():
    text = samples.edit(samples.SAMPLE, "TESTB", 'bounds = ["-50", "50"]\n', "")
    plan = reg.plan_sync(samples.parse(text), _synced(samples.parse()))
    assert _only(plan, "TESTB") == []
    assert "cannot be active: no bounds" in _reasons(plan, "TESTB")


# -- lifecycle ------------------------------------------------------------
def test_retirement_is_a_dated_record_after_the_last():
    text = samples.add_line(samples.SAMPLE, "TESTB", "retired_from = 2027-01-01")
    plan = reg.plan_sync(samples.parse(text), _synced(samples.parse()))
    (change,) = plan.changes
    assert change.action == "retire"
    assert change.lifecycle == ({"state": "retired", "effective_from": "2027-01-01"},)


def test_a_retirement_not_after_the_record_it_follows_is_refused():
    inventory = samples.parse(
        samples.add_line(samples.SAMPLE, "TESTB", "retired_from = 2026-01-01")
    )
    state = _synced(
        samples.parse(),
        TESTB=_stored(samples.parse().series["TESTB"], state_from="2026-01-01"),
    )
    plan = reg.plan_sync(inventory, state)
    assert "not after the active record from 2026-01-01" in _reasons(plan, "TESTB")


def test_a_retirement_is_not_moved():
    inventory = samples.parse(
        samples.add_line(samples.SAMPLE, "TESTB", "retired_from = 2027-02-01")
    )
    stored = _stored(
        samples.parse().series["TESTB"], state="retired", state_from="2027-01-01"
    )
    plan = reg.plan_sync(inventory, _synced(samples.parse(), TESTB=stored))
    assert "a retirement is not moved" in _reasons(plan, "TESTB")


def test_a_retired_series_stays_retired_while_the_file_says_so():
    inventory = samples.parse(
        samples.add_line(samples.SAMPLE, "TESTB", "retired_from = 2027-01-01")
    )
    stored = _stored(
        inventory.series["TESTB"], state="retired", state_from="2027-01-01"
    )
    plan = reg.plan_sync(inventory, _synced(inventory, TESTB=stored))
    assert plan.changes == [] and not plan.drift


def test_reactivation_needs_active_from_after_the_retirement():
    stored = _stored(
        samples.parse().series["TESTB"], state="retired", state_from="2027-01-01"
    )
    state = _synced(samples.parse(), TESTB=stored)
    plan = reg.plan_sync(samples.parse(), state)
    assert "to reactivate it, set active_from" in _reasons(plan, "TESTB")

    early = samples.add_line(samples.SAMPLE, "TESTB", "active_from = 2026-06-01")
    plan = reg.plan_sync(samples.parse(early), state)
    assert "not after the retirement from 2027-01-01" in _reasons(plan, "TESTB")

    late = samples.add_line(samples.SAMPLE, "TESTB", "active_from = 2027-06-01")
    (change,) = reg.plan_sync(samples.parse(late), state).changes
    assert change.action == "reactivate"
    assert change.lifecycle == ({"state": "active", "effective_from": "2027-06-01"},)


def test_a_new_series_with_a_retirement_is_added_then_retired():
    text = samples.add_line(samples.SAMPLE, "TESTB", "retired_from = 2027-01-01")
    plan = reg.plan_sync(samples.parse(text), reg.State(series={}))
    assert [c.action for c in _only(plan, "TESTB")] == ["add", "retire"]


# -- classification -------------------------------------------------------
def test_a_reclassification_needs_a_date_after_the_record_in_force():
    moved = samples.edit(
        samples.SAMPLE, "TESTB", 'panel = "coincident"', 'panel = "lagging"'
    )
    synced = _synced(samples.parse())

    plan = reg.plan_sync(samples.parse(moved), synced)
    assert "needs classification_from" in _reasons(plan, "TESTB")

    dated = samples.add_line(moved, "TESTB", "classification_from = 2027-03-01")
    (change,) = reg.plan_sync(samples.parse(dated), synced).changes
    assert change.action == "reclassify"
    (record,) = change.classifications
    assert (record["basis"], record["panel"], record["effective_from"]) == (
        "canonical",
        "lagging",
        "2027-03-01",
    )
    assert record["is_record_of_use"] is True

    stored = _stored(samples.parse().series["TESTB"])
    stored.canonical["effective_from"] = "2027-03-01"
    plan = reg.plan_sync(samples.parse(dated), _synced(samples.parse(), TESTB=stored))
    assert "not after the canonical record in force from 2027-03-01" in _reasons(
        plan, "TESTB"
    )


def test_new_evidence_is_a_new_empirical_record():
    text = samples.edit(samples.SAMPLE, "TESTA", "peaks_n = 4", "peaks_n = 5")
    text = samples.add_line(text, "TESTA", "classification_from = 2027-03-01")
    (change,) = reg.plan_sync(samples.parse(text), _synced(samples.parse())).changes
    (record,) = change.classifications
    assert record["basis"] == "empirical" and record["evidence"]["peaks_n"] == 5


def test_an_empirical_record_is_never_withdrawn():
    text = samples.edit(
        samples.SAMPLE,
        "TESTA",
        'empirical = { method = "tp-t", peaks_median = -3, peaks_n = 4, '
        "troughs_median = -1, troughs_n = 4 }\n",
        "",
    )
    plan = reg.plan_sync(samples.parse(text), _synced(samples.parse()))
    assert "never withdrawn" in _reasons(plan, "TESTA")


# -- what sync never does -------------------------------------------------
def test_a_registered_series_missing_from_the_file_is_reported_not_removed():
    inventory = samples.parse()
    extra = _stored(inventory.series["TESTB"])
    state = _synced(inventory, OLDONE=extra)
    plan = reg.plan_sync(inventory, state)
    assert plan.not_in_file == ["OLDONE"] and plan.drift
    assert plan.changes == []


def test_a_purged_code_is_never_registered_again():
    state = reg.State(series={}, purged={"TESTB": "2027-05-01T00:00:00+00:00"})
    plan = reg.plan_sync(samples.parse(), state)
    assert "TESTB" not in {c.code for c in plan.changes}
    assert "was purged at 2027-05-01" in _reasons(plan, "TESTB")


# -- single changes -------------------------------------------------------
def test_retire_prints_the_edit_the_file_needs():
    plan, edit = reg.plan_retire(_synced(samples.parse()), "TESTB", "2027-01-01")
    assert [c.action for c in plan.changes] == ["retire"]
    assert '[[series]] whose code = "TESTB"' in edit
    assert "    retired_from = 2027-01-01\n" in edit

    _, edit = reg.plan_retire(_synced(samples.parse()), "EI_LEADING", "2027-01-01")
    assert '[[composite]] whose code = "EI_LEADING"' in edit

    plan, _ = reg.plan_retire(reg.State(series={}), "TESTB", "2027-01-01")
    assert "not registered" in _reasons(plan, "TESTB")


def test_reclassify_prints_the_edit_and_keeps_the_record_source_unless_given():
    state = _synced(samples.parse())
    plan, edit = reg.plan_reclassify(state, "TESTB", "lagging", "2027-03-01")
    (record,) = plan.changes[0].classifications
    assert record["source"] == "Synthetic paper"
    assert 'panel = "lagging"' in edit and "classification_from = 2027-03-01" in edit
    assert "canonical =" not in edit

    plan, edit = reg.plan_reclassify(
        state, "TESTB", "lagging", "2027-03-01", "New paper"
    )
    assert 'canonical = "New paper"' in edit

    plan, _ = reg.plan_reclassify(state, "TESTB", "coincident", "2027-03-01")
    assert "already says coincident" in _reasons(plan, "TESTB")
    plan, _ = reg.plan_reclassify(state, "EI_LEADING", "lagging", "2027-03-01")
    assert "composite is not classified" in _reasons(plan, "EI_LEADING")


def test_add_prints_the_entry_as_the_file_holds_it(tmp_path):
    path = tmp_path / "inventory.toml"
    path.write_text(samples.SAMPLE, encoding="utf-8")
    edit = reg.add_edit(path, "TESTB")
    block = edit.split("\n\n", 1)[1]
    assert block.startswith('[[series]]\ncode = "TESTB"\n')
    assert block.rstrip().endswith('bounds = ["-50", "50"]')
    assert "TESTD" not in block
    with pytest.raises(KeyError):
        reg.entry_block(samples.SAMPLE, "NOPE")


# -- the inventory's commit -----------------------------------------------
def test_the_inventory_commit_and_whether_the_file_differs(tmp_path):
    path = samples.git_inventory(tmp_path / "repo")
    found = reg.inventory_commit(path)
    assert found.commit == samples.head(tmp_path / "repo") and not found.dirty

    path.write_text(samples.SAMPLE + "\n# edited\n", encoding="utf-8")
    assert reg.inventory_commit(path).dirty

    loose = tmp_path / "loose" / "inventory.toml"
    loose.parent.mkdir()
    loose.write_text(samples.SAMPLE, encoding="utf-8")
    outside = reg.inventory_commit(loose)
    assert outside.commit is None and outside.dirty and outside.problem


# -- the dump a purge needs -----------------------------------------------
# A pg_restore -l listing of the shape PostgreSQL 16 prints, trimmed.
TOC = """\
;
; Archive created at 2027-05-01 03:00:07 UTC
;     dbname: fafnir
;     TOC Entries: 1235
;     Format: CUSTOM
;
; Selected TOC Entries:
;
6; 2615 16395 SCHEMA - core fafnir
4912; 0 32627 TABLE DATA core indicator_classification fafnir
4908; 0 32581 TABLE DATA core indicator_event fafnir
4910; 0 32601 TABLE DATA core indicator_lifecycle fafnir
4906; 0 32538 TABLE DATA core indicator_series fafnir
4918; 0 32719 TABLE DATA core indicator_vintage fafnir
4914; 0 32657 TABLE DATA landing economic_payload fafnir
4999; 0 32700 TABLE DATA core daily_price_2027 fafnir
"""
_UTC = dt.timezone.utc


def test_the_listing_is_read_for_time_database_and_tables():
    archive = reg.parse_toc("x.dump", TOC)
    assert archive.created_at == dt.datetime(2027, 5, 1, 3, 0, 7, tzinfo=_UTC)
    assert archive.dbname == "fafnir"
    assert set(reg.DUMP_TABLES) <= archive.tables
    assert archive.problem is None
    assert reg.parse_toc("y.dump", "garbage\n").problem


@pytest.mark.parametrize(
    "toc, dbname, after, refusal",
    [
        (TOC, "fafnir", dt.datetime(2027, 5, 1, 3, 0, 6, tzinfo=_UTC), None),
        # The listing is to the second: a write in the same second refuses.
        (
            TOC,
            "fafnir",
            dt.datetime(2027, 5, 1, 3, 0, 7, 500, tzinfo=_UTC),
            "not after",
        ),
        (TOC, "fafnir", dt.datetime(2027, 5, 2, tzinfo=_UTC), "not after"),
        (
            TOC,
            "fafnir_other",
            dt.datetime(2027, 4, 1, tzinfo=_UTC),
            "not 'fafnir_other'",
        ),
        (
            TOC.replace("TABLE DATA landing economic_payload", "TABLE landing x"),
            "fafnir",
            dt.datetime(2027, 4, 1, tzinfo=_UTC),
            "no data for landing.economic_payload",
        ),
    ],
)
def test_a_dump_counts_only_if_it_is_this_databases_complete_and_newer(
    toc, dbname, after, refusal
):
    got = reg.judge_archive(reg.parse_toc("x.dump", toc), dbname, after)
    if refusal is None:
        assert got is None
    else:
        assert refusal in got


def test_find_dump_takes_the_newest_good_one_and_says_why_others_were_passed(
    tmp_path, monkeypatch
):
    for name in ("fafnir_2027-04-30.dump", "fafnir_2027-05-01.dump", "other.dump"):
        (tmp_path / name).write_bytes(b"")
    listings = {
        "fafnir_2027-04-30.dump": TOC.replace(
            "2027-05-01 03:00:07", "2027-04-30 03:00:00"
        ),
        "fafnir_2027-05-01.dump": TOC,
    }
    monkeypatch.setattr(
        reg, "read_archive", lambda p: reg.parse_toc(str(p), listings[Path(p).name])
    )
    after = dt.datetime(2027, 4, 30, 12, tzinfo=_UTC)
    dump, passed = reg.find_dump(tmp_path, "fafnir", after)
    assert Path(dump.path).name == "fafnir_2027-05-01.dump"
    assert [name for name, _ in passed] == ["fafnir_2027-04-30.dump"]

    dump, passed = reg.find_dump(tmp_path / "missing", "fafnir", after)
    assert dump is None and "not a directory" in passed[0][1]


def test_an_unreadable_dump_is_never_a_match(tmp_path):
    bad = tmp_path / "fafnir_2027-05-01.dump"
    bad.write_bytes(b"not a dump")
    archive = reg.read_archive(bad)
    assert archive.problem
    assert reg.judge_archive(archive, "fafnir", dt.datetime(2000, 1, 1, tzinfo=_UTC))


def test_no_mcp_tool_writes_the_registry_or_purges():
    """Purge is never reachable by an agent through MCP (ADR 0031 §3), and no MCP
    tool writes the registry: the server's source names none of the writing
    functions. (The ops role cannot execute the purge either: see
    test_migrations_least_privilege.)"""
    import fafnir_mcp

    source = "\n".join(
        p.read_text("utf-8") for p in Path(fafnir_mcp.__file__).parent.rglob("*.py")
    )
    for name in (
        "fn_indicator_purge",
        "purge_indicator",
        "apply_indicator_changes",
        "indicators_sync",
        "indicator_event",
    ):
        assert name not in source, name
