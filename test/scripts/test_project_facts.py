"""`scripts/project_facts.py`, the evidence behind the standard reports (doc/reports.md).

No network: a fake GitHub serves canned API answers, and a fake runner stands in for
systemctl, df and the version commands. What is checked is what the reports rely on:
the registry parses and every project in it is well formed; an item's project comes
from its label before any guess; a failed read is reported as missing evidence, never
as an empty list; and the host mode's comparisons (deployed versus released, disk
growth) say what they found.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "project_facts.py"
REGISTRY = REPO_ROOT / "doc" / "plans" / "projects.toml"
TODAY = dt.date(2026, 12, 18)


def _load():
    spec = importlib.util.spec_from_file_location("project_facts", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["project_facts"] = module
    spec.loader.exec_module(module)
    return module


pf = _load()


def _issue(
    number,
    title,
    labels=(),
    milestone="",
    pr=False,
    updated="2026-12-16",
    body="",
    milestone_state="open",
):
    raw = {
        "number": number,
        "title": title,
        "labels": [{"name": n} for n in labels],
        "milestone": (
            {"title": milestone, "state": milestone_state} if milestone else None
        ),
        "updated_at": f"{updated}T00:00:00Z",
        "created_at": "2026-12-01T00:00:00Z",
        "body": body,
    }
    if pr:
        raw["pull_request"] = {}
    return raw


class FakeGitHub(pf.GitHub):
    """Answers API paths from a dict; a path mapped to an Exception fails."""

    def __init__(self, answers, files=None):
        self.answers = answers
        self.files = files or {}
        self.calls = 0
        self.errors = []
        self.transport = "fake"
        self.timeout = 1

    def get(self, path):
        self.calls += 1
        base = re.sub(r"[?&](per_page|page)=\d+", "", path)
        page = re.search(r"[?&]page=(\d+)", path)
        if page and int(page.group(1)) > 1:
            return []
        answer = self.answers.get(base)
        if isinstance(answer, Exception):
            self.errors.append(f"{path}: {answer}")
            return None
        return answer

    def raw(self, owner, repo, path, ref="main"):
        return self.files.get(f"{repo}:{path}")


def _section(text, title):
    """The body of the first section whose header starts with `title`."""
    head = text.index(f"===== {title}")
    body = text[text.index("\n", head) + 1 :]
    end = body.find("\n===== ")
    return body if end < 0 else body[:end]


@pytest.fixture
def reg():
    return pf.load_registry(REGISTRY.read_text())


# ------------------------------------------------------------------------- registry


def test_the_registry_parses_and_every_project_is_well_formed(reg):
    keys = [p.key for p in reg.projects]
    assert len(keys) == len(set(keys))
    assert {"factors", "indicators", "forecasts", "dorq-efficacy", "portable"} <= set(
        keys
    )
    repo_names = {r.name for r in reg.repos}
    for p in reg.projects:
        assert p.state in {"active", "paused", "done"}
        assert re.fullmatch(r"rtrimble13/[\w.-]+:\S+\.md", p.roadmap), p.roadmap
        assert set(p.repos) <= repo_names, f"{p.key} names a repo the registry lacks"
        for pattern in (p.infer_milestone, p.infer_title):
            re.compile(pattern)


def test_local_roadmaps_named_by_the_registry_exist(reg):
    for p in reg.projects:
        for spec in [p.roadmap, *p.repo_roadmaps]:
            owner, repo, path = pf.split_ref(spec)
            if repo == "fafnir":
                assert (REPO_ROOT / path).exists(), spec


# -------------------------------------------------------------------- classification


def _item(repo, raw):
    return pf.item_from_api(repo, raw)


def test_a_project_label_wins_over_every_guess(reg):
    item = _item(
        "fafnir",
        _issue(
            1, "EI-9: something", labels=["project:forecasts"], milestone="EI-9 · x"
        ),
    )
    assert pf.classify(item, reg) == (["forecasts"], "label")


@pytest.mark.parametrize(
    "repo, raw, expected",
    [
        ("fafnir", _issue(2, "x", milestone="EI-14 · Regime"), ["indicators"]),
        (
            "norn",
            _issue(3, "A6-6 — Model versions", milestone="VM-A6 · Artifacts"),
            ["forecasts"],
        ),
        ("fafnir", _issue(4, "x", milestone="M9 · Backfill"), ["factors"]),
        ("dorq", _issue(5, "D1 — Stale runs", labels=["op-forecasts"]), ["forecasts"]),
        ("dorq", _issue(6, "[DE-22] Optional per-bar source"), ["dorq-efficacy"]),
        (
            "fafnir",
            _issue(7, "The statements cutover: the SQL checks retire"),
            ["dorq-efficacy"],
        ),
        ("fafnir", _issue(8, "duk forecast: a pinned --run", pr=True), ["forecasts"]),
        (
            "portable",
            _issue(9, "risky: VaR and CVaR", milestone="v0.4 risky"),
            ["portable"],
        ),
        ("portable", _issue(10, "core: something"), ["portable"]),
        (
            "beans",
            _issue(11, "x", milestone="SOP-1 · Economic balance sheet"),
            ["sops"],
        ),
        ("fafnir", _issue(12, "x", milestone="BLOG-1 · Foundation"), ["blog"]),
        ("tb-drafts", _issue(13, "Pitch: an article"), ["blog"]),
    ],
)
def test_the_inference_rules_find_the_project(reg, repo, raw, expected):
    keys, how = pf.classify(_item(repo, raw), reg)
    assert keys == expected
    assert how.startswith("inferred")


def test_an_item_nothing_matches_is_unassigned(reg):
    item = _item("arima-garch", _issue(11, "`ag fit` silently fits the wrong column"))
    assert pf.classify(item, reg) == ([], "unassigned")


# ------------------------------------------------------------------------ markdown


ROADMAP = """# A roadmap

- Status (2026-12-16): **in build.** The next gate is G3,
  then the pilot.
- Another bullet

## Milestones

| ID | Status |
|---|---|
| VM-A1 | done |

## Operator actions

| Action | Needed by |
|---|---|
| Install norn | VM-A11 |

## Known limitations
"""


def test_the_status_bullet_and_sections_are_read_from_a_roadmap():
    assert pf.status_lines(ROADMAP).splitlines() == [
        "- Status (2026-12-16): **in build.** The next gate is G3,",
        "  then the pilot.",
    ]
    assert "| Install norn | VM-A11 |" in pf.md_section(ROADMAP, "Operator actions")
    assert "Known limitations" not in pf.md_section(ROADMAP, "Operator actions")
    assert pf.md_section(ROADMAP, "Nothing") == ""


def test_issue_references_resolve_to_their_repository():
    refs = pf.referenced_issues("see #12, rtrimble13/norn#31 and fu#4", "fafnir")
    assert refs == {("fafnir", 12), ("norn", 31), ("fu", 4)}


# ------------------------------------------------------------------------- projects


def _answers(reg, issues_by_repo, fail=()):
    answers = {}
    for name in reg.repo_names():
        key = f"repos/rtrimble13/{name}/issues?state=open"
        answers[key] = (
            RuntimeError("HTTP 403") if name in fail else issues_by_repo.get(name, [])
        )
        answers[
            f"repos/rtrimble13/{name}/pulls?state=closed&sort=updated&direction=desc"
        ] = []
        answers[f"repos/rtrimble13/{name}/releases/latest"] = {
            "tag_name": "v1.0.0",
            "published_at": "2026-12-01T00:00:00Z",
        }
        answers[f"repos/rtrimble13/{name}/labels"] = []
    return answers


def test_projects_mode_groups_items_and_names_host_work(reg):
    issues = {
        "fafnir": [
            _issue(
                360,
                "A3.2 — Apply the panel_bars migration",
                labels=["owner:operator", "project:forecasts"],
                milestone="VM-A3 · panel_bars",
            ),
            _issue(999, "Something nobody filed under a project"),
        ],
    }
    gh = FakeGitHub(
        _answers(reg, issues),
        files={
            "fafnir:doc/plans/operation-fafnir-forecasts-master-roadmap.md": ROADMAP
        },
    )
    text = pf.collect_projects(gh, reg, 7, TODAY)
    forecasts = _section(text, "PROJECT forecasts")
    assert "fafnir#360 (issue, HOST)" in forecasts
    assert "open items: 1 (1 need the host)" in forecasts
    assert "| Install norn | VM-A11 |" in forecasts
    assert "fafnir#999" in _section(text, "UNASSIGNED")
    assert "every GitHub read succeeded" in text


def test_a_failed_read_is_missing_evidence_not_an_empty_project(reg):
    gh = FakeGitHub(_answers(reg, {}, fail=("norn",)))
    text = pf.collect_projects(gh, reg, 7, TODAY)
    assert "!! 1 GitHub reads failed" in text
    assert "repos/rtrimble13/norn/issues" in text


@pytest.mark.parametrize("transport", ["http", "gh"])
def test_a_private_repository_is_missing_evidence_not_an_empty_one(
    transport, monkeypatch
):
    """GitHub answers 404 for a private repository read without a token (the host)."""
    gh = pf.GitHub(transport)
    monkeypatch.setattr(gh, "_http_json", lambda url: None)
    monkeypatch.setattr(
        pf.subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(
            returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)"
        ),
    )
    assert pf.open_items(gh, "rtrimble13", ["portable"]) == []
    # a repository with no release is ordinary, and is not a failed read
    assert pf.latest_release(gh, "rtrimble13", "portable") == ("", "")
    text = "\n".join(pf.collection_lines(gh))
    assert "!! 1 GitHub reads failed" in text
    assert "repos/rtrimble13/portable/issues" in text and "private" in text


# -------------------------------------------------------------------------- hygiene


def test_hygiene_ranks_a_closing_keyword_first_and_suggests_labels(reg):
    issues = {
        "fafnir": [
            _issue(331, "dq: dorq shadow files — keep the nights"),
            _issue(
                267,
                "[DE] dorq efficacy plan",
                labels=["tracking", "project:dorq-efficacy"],
            ),
            _issue(12, "Two labels", labels=["project:factors", "project:forecasts"]),
        ],
    }
    answers = _answers(reg, issues)
    answers[
        "repos/rtrimble13/fafnir/pulls?state=closed&sort=updated&direction=desc"
    ] = [
        {
            "number": 450,
            "title": "dq: shadow-prune (#331)",
            "body": "Closes #331",
            "merged_at": "2026-12-16T00:00:00Z",
            "labels": [],
        },
        {
            "number": 468,
            "title": "audit: rulings",
            "body": "Part of #267",
            "merged_at": "2026-12-17T00:00:00Z",
            "labels": [],
        },
    ]
    text = pf.collect_hygiene(FakeGitHub(answers), reg, 30, 45, TODAY)
    close = _section(text, "CLOSE CANDIDATES: open issues named")
    assert close.index("fafnir#331") < close.index("fafnir#267")
    assert "closing keyword in 1 merged PR(s)" in close
    assert "[tracking issue]" in close
    contract = _section(text, "LABEL CONTRACT: open items")
    assert "suggest: project:dorq-efficacy" in contract  # #331, by its title
    assert "has 2: project:factors, project:forecasts" in contract
    missing = _section(text, "LABEL CONTRACT: repositories")
    assert "project:none" in missing and "owner:operator" in missing


# ----------------------------------------------------------------------------- host


def test_versions_compare_numerically():
    assert pf.compare_versions("0.14.0", "v0.21.1") == "BEHIND"
    assert pf.compare_versions("3.72.0", "v3.72.0") == "current"
    assert pf.compare_versions("3.10.0", "v3.9.0") == "ahead of the release"
    assert pf.compare_versions("unreadable (no such file)", "v1.0.0") == "?"


def test_disk_growth_is_against_the_last_snapshot_and_a_full_volume_is_marked():
    gib = 1024**3
    now = {
        "/": {"used": 90 * gib, "avail": 10 * gib, "size": 100 * gib},
        "/mnt/fafnir-data": {"used": 50 * gib, "avail": 100 * gib, "size": 150 * gib},
    }
    prev = {
        "taken": "2026-12-17T08:00",
        "volumes": {
            "/": {"used": 88 * gib, "avail": 12 * gib, "size": 100 * gib},
            "/var/backups/fafnir": {"used": 1, "avail": 1, "size": 2},
        },
    }
    lines = pf.disk_lines(now, prev)
    assert lines[0].startswith("!! /") and "+2.00 GiB" in lines[0]
    assert "(no earlier snapshot)" in lines[1]
    assert any("/var/backups/fafnir" in ln and ln.startswith("!!") for ln in lines)


def test_host_mode_reports_units_versions_and_the_operator_queue(
    reg, tmp_path, monkeypatch
):
    monkeypatch.setenv("FAFNIR_REPORT_STATE_DIR", str(tmp_path / "report"))

    def runner(cmd):
        if cmd[0] == "systemctl":
            return 0, (
                "Result=success\nExecMainStatus=0\n"
                "ExecMainStartTimestamp=Thu 2026-12-17 22:30:00 EST\n"
                "ExecMainExitTimestamp=Thu 2026-12-17 22:52:30 EST"
            )
        if cmd[0] == "df":
            return 0, "Used Avail Size\n1073741824 1073741824 2147483648"
        if cmd[0] == "git":
            return 0, "v3.70.0-2-gabc1234"
        if cmd[-2:] == ["db", "status"]:
            return 0, "applied: 0072; pending: none"
        if "fu" in cmd[0]:
            return 0, "fu 0.14.0"
        if cmd[0].endswith("/dorq"):
            return 127, "FileNotFoundError: no such file"
        if "--version" in cmd:
            return 0, "fafnir 3.72.0"
        return 127, "FileNotFoundError: no such file"

    answers = _answers(reg, {})
    answers["repos/rtrimble13/fu/issues?state=open&labels=owner:operator"] = [
        _issue(
            40,
            "Deploy fu 0.18.0 to the host",
            labels=["owner:operator", "project:factors"],
            body="Run the install script, then time the reads.",
        )
    ]
    for name in reg.repo_names():
        answers.setdefault(
            f"repos/rtrimble13/{name}/issues?state=open&labels=owner:operator", []
        )
    answers["repos/rtrimble13/fu/releases/latest"] = {
        "tag_name": "v0.21.1",
        "published_at": "2026-12-18T00:00:00Z",
    }
    answers["repos/rtrimble13/fafnir/releases/latest"] = {
        "tag_name": "v3.72.0",
        "published_at": "2026-12-18T00:00:00Z",
    }
    gh = FakeGitHub(answers)

    text = pf.collect_host(
        gh, reg, TODAY, ["/"], tmp_path / "standto", record=True, runner=runner
    )
    assert "fafnir-daily" in text and "duration=22.5 min" in text
    assert "!! fu " in text and "BEHIND" in text
    assert re.search(r"fafnir\s+deployed 3\.72\.0\s+released v3\.72\.0.*current", text)
    # a version that cannot be read is said so, not guessed
    assert re.search(r"dorq\s+deployed unreadable", text)
    assert re.search(r"dismal\s+deployed 3\.72\.0", text)  # its own binary
    assert "[factors] - fu#40 (issue, HOST)" in text
    assert "body: Run the install script" in text
    assert "applied: 0072" in text
    assert "last_facts.txt not found" in text
    # a roadmap that cannot be read is said so, not shown as one with no actions
    assert "!! rtrimble13/portable:docs/roadmap.md could not be read" in text
    snap = json.loads((tmp_path / "standto" / "last_disk.json").read_text())
    assert snap["volumes"]["/"]["used"] == 1073741824
