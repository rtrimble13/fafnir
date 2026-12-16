"""``doc/indicators/catalogue.md``, rendered from the inventory (ADR 0031 §2, EI-R8).

The catalogue is generated, never edited: ``fafnir indicators catalogue`` writes it,
and ``--check`` fails when the committed file is not what the inventory renders to.
The docs gate runs the check on every pull request, from a bare checkout and
without installing fafnir::

    PYTHONPATH=src python3 -m fafnir.indicators.catalogue --check

so this module and :mod:`fafnir.indicators.inventory` use the standard library
only. The inventory is checked before it is rendered: a malformed file fails the
gate even when the catalogue happens to match it.

The rendering reproduces the Phase 1 planning script's output byte for byte, with
one change: the opening comment names this generator instead of the script.
"""

from __future__ import annotations

import argparse
import difflib
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from fafnir.indicators import inventory as inv

#: Panels in catalogue order.
_ORDER = {"leading": 0, "coincident": 1, "lagging": 2, "label": 3, "none": 4}

_HEADER = """\
<!-- Generated from inventory.toml by `fafnir indicators catalogue`. Do not edit by hand:
     change the inventory and regenerate. The docs gate runs `--check` and fails when this
     file and the inventory drift (ADR 0031). -->
# Economic indicator catalogue

- Status: **Approved at Gate B, 2026-12-06** (Operation Fafnir: Economic Indicators).
  Nothing here is loaded yet.
- Source of truth: [`inventory.toml`](inventory.toml), the desired state of the indicator
  registry ([ADR 0031](../adr/0031-indicator-registry-lifecycle-and-classification.md)).
- Vintages, availability and the next-session rule:
  [ADR 0032](../adr/0032-indicator-vintages-and-availability.md). Panels, transforms and
  composites: [ADR 0033](../adr/0033-indicator-panels-transforms-and-composites.md). Sources and
  licences: [ADR 0034](../adr/0034-indicator-sources-precedence-and-licensing.md).
- **Peaks / Troughs**: median turn in months at NBER turning points, negative a lead
  (Phase 0 measurement `tp-phase0`, on revised data; evidence for a classification, not a
  dating rule). **ALFRED from**: the first vintage ALFRED holds; before it, real-time history
  is dated by the series' lag rule and flagged `lag_rule`. Counts and dates MEASURED
  2026-12-05. **Sign** −1: countercyclical, inverted in its composite.
- Lag rules, bounds, units and FRED release ids are set in EI-1 and EI-3 and are not shown
  until then; a series without them cannot be synced active.

"""

_DIFFERENCES = """
**Differences from the Conference Board's indexes** (ADR 0033 §5): no S&P 500 member until an
equity index proxy from fafnir's prices is approved; the Philadelphia Fed's new orders replace
ISM's, NFCI replaces the Leading Credit Index, and `UMCSENT` replaces consumer expectations; no
trend adjustment of the leading index; the quarterly unit labour cost member is left out of the
lagging composite. These are composites in the Conference Board's style, never its indexes.

"""

_TABLE_HEAD = (
    "| Code | Title | Source | Freq | Panel | Sign | Composite | Peaks | Troughs "
    "| ALFRED from | Vintages | Licence | Canonical basis | Note |\n"
    "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|\n"
)


def _turn(median: Optional[float], n: Optional[int]) -> str:
    return f"{median:+g} (n={n})" if median is not None else "—"


def _evidence(entry: dict) -> tuple[str, str]:
    e = entry.get("empirical")
    if not e:
        return "—", "—"
    return (
        _turn(e.get("peaks_median"), e.get("peaks_n")),
        _turn(e.get("troughs_median"), e.get("troughs_n")),
    )


def _row(s: dict) -> str:
    peaks, troughs = _evidence(s)
    src = s["source"] if s["source"] != "derived" else f"derived: `{s['derivation']}`"
    comp = s.get("composite", "")
    if comp:
        comp += f" ({s['composite_change']}"
        comp += ", yoy" if s.get("composite_basis") == "yoy" else ""
        comp += ")"
    sign = {1: "+1", -1: "−1"}.get(s.get("sign"), "")
    note = s.get("note", "")
    if s.get("licence_note"):
        note += ("; " if s.get("note") else "") + s["licence_note"]
    return (
        f"| `{s['code']}` | {s.get('title', '')} | {src} | {s['frequency']} "
        f"| {s['panel']} | {sign} | {comp} | {peaks} | {troughs} "
        f"| {s.get('alfred_from', '—')} | {s.get('vintages_measured', '—')} "
        f"| {s['licence']} | {s.get('canonical', '')} | {note} |\n"
    )


def _table(rows: list[dict], title: str) -> str:
    return f"## {title}\n\n" + _TABLE_HEAD + "".join(_row(s) for s in rows) + "\n"


def render(doc: dict) -> str:
    """The catalogue for a parsed inventory document (the TOML as read).

    The document is checked first (:func:`fafnir.indicators.inventory.parse`), so a
    file the sync would refuse cannot render a plausible catalogue.
    """
    inv.parse(doc)
    series: list[dict] = doc["series"]
    out = [_HEADER]

    core = sorted(
        (s for s in series if s["tier"] == "core"), key=lambda s: _ORDER[s["panel"]]
    )
    out.append(
        _table(
            [s for s in core if s["panel"] in ("leading", "coincident", "lagging")],
            "Core panels (v1)",
        )
    )
    out.append(
        _table(
            [s for s in core if s["panel"] in ("label", "none")],
            "Core labels and inputs (v1)",
        )
    )

    out.append(
        "## Composites (v1)\n\n"
        "| Code | Title | Derivation | Members | Base year "
        "| Minimum share of members |\n"
        "|---|---|---|---|---|---|\n"
    )
    for c in doc["composite"]:
        panel = c["code"].split("_")[1].lower()
        members = ", ".join(
            f"`{s['code']}`" for s in series if s.get("composite") == panel
        )
        out.append(
            f"| `{c['code']}` | {c['title']} | `{c['derivation']}` | {members} "
            f"| {c['base_year']} | {c['min_member_share']} |\n"
        )
    out.append(_DIFFERENCES)

    out.append(
        _table(
            sorted(
                (s for s in series if s["tier"] == "extended"),
                key=lambda s: _ORDER[s["panel"]],
            ),
            "Extended (later, through the add-series workflow: EI-L3)",
        )
    )

    def count(test: Callable[[dict], Any]) -> int:
        return sum(1 for s in series if test(s))

    def panel(s: dict) -> bool:
        return s["panel"] in ("leading", "coincident", "lagging")

    out.append(
        "## Counts\n\n"
        "| | Series |\n"
        "|---|---|\n"
        f"| Core panel series | {count(lambda s: s['tier'] == 'core' and panel(s))} "
        f"({count(lambda s: s['tier'] == 'core' and panel(s) and s['source'] == 'derived')}"
        " derived by fafnir) |\n"
        f"| Core labels | {count(lambda s: s['tier'] == 'core' and s['panel'] == 'label')} |\n"
        "| Core inputs (panel `none`) | "
        f"{count(lambda s: s['tier'] == 'core' and s['panel'] == 'none')} |\n"
        "| Fetched from FRED in v1 | "
        f"{count(lambda s: s['tier'] == 'core' and s['source'] == 'fred')} |\n"
        f"| Composites | {len(doc['composite'])} |\n"
        f"| Extended | {count(lambda s: s['tier'] == 'extended')} |\n"
    )
    return "".join(out)


def catalogue_path(inventory_path: Path) -> Path:
    """The catalogue beside an inventory."""
    return inventory_path.with_name("catalogue.md")


def check(inventory_path: Path, catalogue: Path) -> list[str]:
    """The unified diff from the committed catalogue to the rendered one; empty
    when they agree. Raises :class:`~fafnir.indicators.inventory.InventoryRefused`
    for a malformed inventory."""
    rendered = render(inv.read_toml(inventory_path))
    current = catalogue.read_text("utf-8") if catalogue.is_file() else ""
    if current == rendered:
        return []
    return list(
        difflib.unified_diff(
            current.splitlines(keepends=True),
            rendered.splitlines(keepends=True),
            fromfile=f"{catalogue} (committed)",
            tofile=f"{catalogue} (from {inventory_path.name})",
        )
    )


def write(inventory_path: Path, catalogue: Path) -> bool:
    """Render the catalogue to ``catalogue``; True when the file changed."""
    rendered = render(inv.read_toml(inventory_path))
    if catalogue.is_file() and catalogue.read_text("utf-8") == rendered:
        return False
    catalogue.write_text(rendered, "utf-8")
    return True


def main(argv: Optional[list[str]] = None) -> int:
    """The docs gate's entry point: ``python3 -m fafnir.indicators.catalogue``."""
    parser = argparse.ArgumentParser(
        prog="python3 -m fafnir.indicators.catalogue",
        description="Render doc/indicators/catalogue.md from inventory.toml.",
    )
    parser.add_argument("--inventory", type=Path, help="default: the repository's")
    parser.add_argument("--output", type=Path, help="default: catalogue.md beside it")
    parser.add_argument(
        "--check", action="store_true", help="fail when the catalogue is stale"
    )
    args = parser.parse_args(argv)
    path = args.inventory or inv.find_inventory()
    target = args.output or catalogue_path(path)
    try:
        if args.check:
            diff = check(path, target)
            if diff:
                sys.stderr.writelines(diff)
                print(
                    f"{target} is stale: it is not what {path} renders to. Run "
                    "`fafnir indicators catalogue` and commit the result.",
                    file=sys.stderr,
                )
                return 1
            print(f"{target} matches {path.name}.")
            return 0
        changed = write(path, target)
    except inv.InventoryRefused as exc:
        for problem in exc.problems:
            print(f"{path.name}: {problem}", file=sys.stderr)
        return 1
    print(f"{'Wrote' if changed else 'Unchanged:'} {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
