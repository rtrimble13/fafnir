"""The inventory's parser and the catalogue generated from it (ADR 0031 §2; #335).

The docs gate runs ``PYTHONPATH=src python3 -m fafnir.indicators.catalogue
--check`` from a bare checkout: these hold the committed catalogue to the
inventory, show a drift fails the check, and keep the modules importable without
installing anything. The parser tests are the refusals that keep a malformed
file from rendering a plausible catalogue or reaching a sync. No database.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from decimal import Decimal
from pathlib import Path
from test.fafnir import indicator_samples as samples

import pytest

from fafnir.indicators import catalogue
from fafnir.indicators import inventory as inv

REPO = Path(__file__).resolve().parents[2]
INVENTORY = REPO / "doc" / "indicators" / "inventory.toml"
CATALOGUE = REPO / "doc" / "indicators" / "catalogue.md"


# -- the catalogue --------------------------------------------------------
def test_the_committed_catalogue_is_what_the_inventory_renders_to():
    assert catalogue.check(INVENTORY, CATALOGUE) == []


def test_a_drifted_catalogue_fails_the_check_with_a_diff(tmp_path, capsys):
    inventory = tmp_path / "inventory.toml"
    text = INVENTORY.read_text("utf-8").replace(
        'title = "Initial Claims"', 'title = "Initial Claims, renamed"'
    )
    inventory.write_text(text, encoding="utf-8")
    stale = tmp_path / "catalogue.md"
    stale.write_text(CATALOGUE.read_text("utf-8"), encoding="utf-8")

    assert catalogue.main(["--inventory", str(inventory), "--check"]) == 1
    err = capsys.readouterr().err
    assert "+| `ICSA` | Initial Claims, renamed |" in err
    assert "is stale" in err

    assert catalogue.main(["--inventory", str(inventory)]) == 0
    assert catalogue.main(["--inventory", str(inventory), "--check"]) == 0


def test_a_malformed_inventory_fails_the_check_even_if_the_catalogue_matches(
    tmp_path, capsys
):
    inventory = tmp_path / "inventory.toml"
    inventory.write_text(
        INVENTORY.read_text("utf-8").replace(
            '\ncode = "ICSA"\n', '\ncode = "ICSA"\nlag_rule_day = 14\n'
        ),
        encoding="utf-8",
    )
    (tmp_path / "catalogue.md").write_text(CATALOGUE.read_text("utf-8"), "utf-8")
    assert catalogue.main(["--inventory", str(inventory), "--check"]) == 1
    assert "ICSA: unknown key 'lag_rule_day'" in capsys.readouterr().err


def test_the_gate_runs_from_the_checkout_on_the_standard_library_alone():
    """The docs gate installs nothing. The three modules must import with only
    src/ on the path, and pull in nothing outside the standard library."""
    probe = (
        "import sys; sys.path.insert(0, 'src'); before = set(sys.modules);"
        "import fafnir.indicators.catalogue, fafnir.indicators.registry;"
        "names = {m.split('.')[0] for m in set(sys.modules) - before};"
        "print(sorted(n for n in names - set(sys.stdlib_module_names) "
        "if n != 'fafnir'))"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", probe],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == "[]"
    gate = subprocess.run(
        [sys.executable, "-m", "fafnir.indicators.catalogue", "--check"],
        cwd=REPO,
        env={"PYTHONPATH": "src", "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert gate.returncode == 0, gate.stderr


# -- the parser -----------------------------------------------------------
def test_the_real_inventory_parses_to_the_approved_counts():
    inventory = inv.load(INVENTORY)
    entries = list(inventory.series.values())
    # 47 until the owner dropped BAA10Y from the core tier on 2026-12-09 (ADR 0034)
    # and 49 since DFII5, DFII7 and HQMCB7YR joined as norn's inputs (2026-12-25),
    # and 53 since CPIAUCNS, DFII10, DFII20 and DFII30 joined for TIPS (LP-5,
    # 2026-12-31)
    assert len(entries) == 53
    assert inventory.composites == ("EI_LEADING", "EI_COINCIDENT", "EI_LAGGING")
    core = [s for s in entries if s.tier == "core" and not s.is_composite]
    assert len(core) == 38  # 26 panel series, 2 labels, 10 inputs
    assert len([s for s in entries if s.tier == "extended"]) == 12
    assert len([s for s in entries if s.is_derived and not s.is_composite]) == 4
    # Since 2026-12-12 every core series carries its measured lines (#414 for the
    # EI-8 pilot, then the full core load, #344), and since 2026-12-18 the composites
    # their measured bounds (EI-13, #347; a composite has no lag rule). The extended
    # tier does not, and nothing it leaves unset is filled in by the parser.
    composites = [s for s in entries if s.is_composite]
    assert len(composites) == 3
    assert all(s.bound_low is not None and s.lag_rule_days is None for s in composites)
    rest = [s for s in entries if s.tier != "core" or s.is_composite]
    assert len(rest) == 15
    assert all(s.lag_rule_days is None for s in rest)
    assert all(s.bound_low is None for s in rest if not s.is_composite)
    assert all(s.release is None for s in rest)
    # Units are the source's to state (the loader records them): the file states
    # them for the series fafnir derives and, as measure-lags read them, the core.
    assert all(s.units is None for s in rest if not s.is_derived)
    for s in core:
        assert s.bound_low is not None
        if not s.is_derived:
            assert s.lag_rule_days and s.release and s.units and s.seasonal_adjustment
    assert inventory.series["T10Y3M"].lag_rule_days is None  # derived: none needed


def _problems(text: str) -> str:
    with pytest.raises(inv.InventoryRefused) as caught:
        samples.parse(text)
    return " | ".join(caught.value.problems)


@pytest.mark.parametrize(
    "code, old, new, problem",
    [
        ("TESTA", "lag_rule_days = 35", "lag_rule_days = 30", "multiple of 7"),
        ("TESTA", 'bounds = ["0", "1000"]', 'bounds = ["5", "5"]', "below high"),
        ("TESTA", 'bounds = ["0", "1000"]', 'bounds = ["0"]', "[low, high]"),
        ("TESTA", 'bounds = ["0", "1000"]', 'bounds = ["0", "NaN"]', "finite"),
        ("TESTA", 'frequency = "M"', 'frequency = "monthly"', "frequency"),
        ("TESTA", 'canonical = "Synthetic list"\n', "", "canonical is required"),
        ("TESTA", 'licence = "public"', 'licence = "derived"', "does not fit source"),
        ("TESTA", "release_id = 50", 'release_id = "fifty"', "numeric release id"),
        ("TESTA", 'release_time_et = "08:30"', 'release_time_et = "8.30"', "HH:MM"),
        ("TESTA", "sign = 1", "sign = 2", "sign must be 1 or -1"),
        ("TESTA", 'composite = "leading"', 'composite = "lagging"', "no [[composite]]"),
        ("TESTD", 'source = "derived"', 'source = "fred"', "needs source_code"),
        ("TESTD", '"indicator:TESTB"', '"indicator:NOPE"', "not a series in the"),
        ("TESTD", '"indicator:TESTB"', '"fred:TESTB"', "treasury:CODE or indicator"),
        ("TESTB", 'tier = "extended"', 'tier = "core"\ntier2 = 1', "unknown key"),
        ("EI_LEADING", "min_member_share = 0.5", "min_member_share = 1.5", "at most 1"),
        (
            "TESTA",
            "lag_rule_days = 35",
            'lag_rule_days = 35\npublished_within_period = "yes"',
            "published_within_period must be true or false",
        ),
        (
            "TESTD",
            'source = "derived"',
            'source = "derived"\npublished_within_period = true',
            "published_within_period is for a fetched series",
        ),
    ],
)
def test_a_malformed_entry_is_refused_naming_it(code, old, new, problem):
    assert problem in _problems(samples.edit(samples.SAMPLE, code, old, new))


def test_the_real_inventory_declares_the_two_surveys_published_within_period():
    """ADR 0035 (2026-12-09 decision 3; 2026-12-15 surveys): Michigan's sentiment
    and the Philadelphia Fed's survey publish their month before it ends, and no
    other core series does."""
    inventory = inv.load(inv.find_inventory())
    declared = {c for c, s in inventory.series.items() if s.published_within_period}
    assert declared == {"UMCSENT", "NOCDFSA066MSFRBPHI"}


def test_every_problem_is_listed_at_once():
    text = samples.edit(
        samples.SAMPLE, "TESTA", "lag_rule_days = 35", "lag_rule_days = 30"
    )
    text = samples.edit(text, "TESTB", 'frequency = "M"', 'frequency = "X"')
    found = _problems(text)
    assert "TESTA" in found and "TESTB" in found


def test_file_level_refusals(tmp_path):
    assert "schema_version" in _problems(
        samples.SAMPLE.replace("schema_version = 1", "schema_version = 2")
    )
    assert "listed twice" in _problems(
        samples.SAMPLE + samples.SAMPLE.split("\n\n", 3)[3]
    )
    bad = samples.SAMPLE.replace('code = "EI_LEADING"', 'code = "EI_OTHER"')
    assert "EI_LEADING, EI_COINCIDENT or EI_LAGGING" in _problems(bad)
    path = tmp_path / "inventory.toml"
    path.write_text("code = [", encoding="utf-8")
    with pytest.raises(inv.InventoryRefused, match="not TOML"):
        inv.read_toml(path)


def test_dates_and_exact_numbers():
    text = samples.add_line(samples.SAMPLE, "TESTB", "retired_from = 2027-01-01")
    assert samples.parse(text).series["TESTB"].retired_from == "2027-01-01"
    both = samples.add_line(text, "TESTB", "active_from = 2027-02-01")
    assert "retired_from must be after active_from" in _problems(both)
    entry = samples.parse(
        samples.edit(
            samples.SAMPLE, "TESTB", 'bounds = ["-50", "50"]', "bounds = [-0.1, 0.3]"
        )
    ).series["TESTB"]
    # A TOML number is read by its shortest decimal spelling, never as the binary
    # fraction nearest it.
    assert (entry.bound_low, entry.bound_high) == (Decimal("-0.1"), Decimal("0.3"))


def test_a_composite_takes_its_fixed_fields_from_the_adrs():
    composite = samples.parse().series["EI_LEADING"]
    assert (composite.frequency, composite.tier, composite.licence) == (
        "M",
        "core",
        "derived",
    )
    assert composite.composite_of == "leading" and composite.is_derived
    assert tomllib.loads(samples.SAMPLE)["composite"][0]["code"] == "EI_LEADING"
