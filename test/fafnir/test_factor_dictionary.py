"""doc/data_dictionary.md matches the factor platform's objects (milestone M12, #509).

The dictionary is written by hand, because its notes say what a column means and the
catalog does not. These tests hold its columns to the catalog, both ways: a column the
schema has and the page does not name fails, and so does one the page still names after
the schema dropped it. Covered: the ``factor`` tables and their ``mart`` views, the
Treasury rates, the classification history, the attribute snapshot, and the columns of
the Parquet files, read from fu's own fixture artifacts.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pyarrow.parquet as pq
import pytest

ROOT = Path(__file__).resolve().parents[2]
DICTIONARY = (ROOT / "doc" / "data_dictionary.md").read_text(encoding="utf-8")
RUN = ROOT / "test" / "fixtures" / "factor" / "run2b"
REGISTRY = "### The registry: `factor.factor_def`"
RUNS = "### The run record: `factor.run`"
RESULTS = "### The results: `factor.factor_return`"
STORE = "### The factor store (Parquet files"

#: Each table, and the start of the heading its columns are documented under.
TABLES = {
    "factor.factor_def": REGISTRY,
    "factor.model_def": REGISTRY,
    "factor.model_factor": REGISTRY,
    "factor.index_def": REGISTRY,
    "factor.run": RUNS,
    "factor.current_run": RUNS,
    "factor.partition": RUNS,
    "factor.factor_return": RESULTS,
    "factor.regression_stat": RESULTS,
    "factor.factor_covariance": RESULTS,
    "factor.index_level": RESULTS,
    "factor.diagnostic": RESULTS,
    "core.economic_series": "#### `core.economic_series`",
    "core.economic_observation": "#### `core.economic_observation`",
    "landing.edgar_filing_header": "#### `landing.edgar_filing_header`",
    "core.security_classification_history": (
        "#### `core.security_classification_history`"
    ),
    "ref.industry_map_version": "#### `ref.industry_map_version`",
    "ref.industry_map": "#### `ref.industry_map_version`",
    "core.security_attribute_snapshot": "### Attribute snapshot (",
}
#: The headings whose rows are one view or function each, with its columns in the row.
SEAM = (
    "### The factor platform's views (VIEWS)",
    "### Treasury rates (VIEWS and FUNCTIONS)",
    "### Classification history (VIEWS and FUNCTION)",
    "### SEC filings and the attribute snapshot (VIEWS)",
)


def _section(heading: str) -> str:
    """The text under the one heading that starts so, up to the next one as high."""
    level = heading.split(" ", 1)[0]
    (start,) = [
        m.start() for m in re.finditer("^" + re.escape(heading), DICTIONARY, re.M)
    ]
    rest = DICTIONARY[DICTIONARY.index("\n", start) :]
    end = re.search(rf"\n#{{2,{len(level)}}} ", rest)
    return DICTIONARY[start : DICTIONARY.index("\n", start)] + (
        rest[: end.start()] if end else rest
    )


def _rows(text: str) -> Iterator[list[str]]:
    for line in text.splitlines():
        if line.startswith("| ") and not line.startswith("|---"):
            yield [c.strip() for c in re.split(r"(?<!\\)\|", line)[1:-1]]


def _names(text: str) -> list[str]:
    return re.findall(r"`([a-z_][a-z0-9_.]*)`", text)


def _documented(table: str) -> set[str]:
    """The columns the dictionary names for ``table``.

    A section holds one table or several. In one that holds several, a first cell
    naming ``table.column`` starts that table's rows, and the grain line gives each
    table's key columns, in the heading's order. ``(every table)`` means that.
    """
    section = _section(TABLES[table])
    heading, _, body = section.partition("\n")
    held = [n for n in _names(heading) if n in TABLES]
    if len(held) < 2:
        return {n for cells in _rows(body) for n in _names(cells[0])}
    short = table.partition(".")[2]
    shorts = [t.partition(".")[2] for t in held]
    grain = re.search(r"\*\*Grain:\*\*(.*?)\.\s", body, re.S)
    assert grain, heading
    keys = [set(re.findall(r"[a-z_]+", g)) for g in re.findall(r"`([^`]+)`", grain[1])]
    assert len(keys) == len(held), f"{heading}: a grain for each table"
    found = set(keys[held.index(table)])
    current = shorts[0]
    for cells in _rows(body):
        for name in _names(cells[0]):
            owner, dot, column = name.partition(".")
            if dot:
                current = owner
            if current == short or "(every table)" in cells[0]:
                found.add(column if dot else name)
    return found


def _columns(db, relation: str) -> set[str]:
    return {
        r["attname"]
        for r in db.fetchall(
            """
            SELECT attname FROM pg_attribute
             WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped
            """,
            (relation,),
        )
    }


@pytest.mark.integration
def test_every_factor_table_is_covered(db):
    """A table added to the schema is added to this check, and so to the page."""
    tables = db.fetchall(
        "SELECT schemaname || '.' || tablename AS name FROM pg_tables "
        "WHERE schemaname = 'factor'"
    )
    assert {t["name"] for t in tables} == {t for t in TABLES if t.startswith("factor.")}


@pytest.mark.integration
@pytest.mark.parametrize("table", TABLES)
def test_a_tables_columns_are_the_dictionarys(db, table):
    actual, documented = _columns(db, table), _documented(table)
    assert not actual - documented, "not in the dictionary"
    assert not documented - actual, "in the dictionary, not in the schema"


@pytest.mark.integration
@pytest.mark.parametrize("heading", SEAM)
def test_a_views_columns_are_the_dictionarys(db, heading):
    wrong = {}
    for cells in _rows(_section(heading)):
        match = re.match(r"`(mart\.[a-z_]+)", cells[0])
        if match is None:
            continue
        name = match[1]
        if name.startswith("mart.fn_"):
            actual = {
                r["name"]
                for r in db.fetchall(
                    """
                    SELECT unnest(proargnames) AS name, unnest(proargmodes) AS mode
                      FROM pg_proc WHERE oid = %s::regproc
                    """,
                    (name,),
                )
                if r["mode"] == "t"
            }
        else:
            actual = _columns(db, name)
        missing = actual - set(_names(cells[2]))
        if missing:
            wrong[name] = sorted(missing)
    assert not wrong


@pytest.mark.integration
def test_every_factor_view_has_a_row(db):
    views = db.fetchall(
        "SELECT 'mart.' || viewname AS name FROM pg_views "
        "WHERE schemaname = 'mart' AND viewname LIKE 'v\\_factor\\_%'"
    )
    text = _section(SEAM[0])
    assert views
    assert not [v["name"] for v in views if f"| `{v['name']}` |" not in text]


@pytest.mark.parametrize("dataset", ["exposure", "descriptor"])
def test_the_parquet_files_columns_are_the_dictionarys(dataset):
    """The columns every model has. A style's, or a descriptor's, is named by the model."""
    documented: set[str] = set()
    current = ""
    for cells in _rows(_section(STORE).partition("**What a reader gets**")[0]):
        current = cells[0] or current
        if current == dataset and not cells[1].startswith("one column per"):
            documented.update(_names(cells[1]))
    (path,) = sorted((RUN / dataset).rglob("*.parquet"))
    actual = set(pq.read_schema(path).names)
    model = json.loads((RUN.parent / "registry.json").read_text("utf-8"))["models"][0]
    styles = [f for f in model["factors"] if f["role"] == "style"]
    if dataset == "exposure":
        rules = model["config"]["artifact"]["transformed_rule"]
        by_model = {f["code"] for f in styles} | {
            f"{code}__transformed" for code, rule in rules.items() if rule == "stored"
        }
    else:
        by_model = {d for f in styles for d in f["descriptor_weights"]} - {"size_cubed"}
    assert actual == documented | by_model
