#!/usr/bin/env python3
"""project_facts.py -- gather the evidence for the standard reports (doc/reports.md).

Collection is deterministic; only the summary is the model. The same design as the
morning email (doc/nightly_report.md): this script fetches a fixed set of facts and
prints them in fixed sections, and a skill hands them to Claude to summarise. Two
runs a week apart are comparable, and a report that reads wrong can be traced to the
evidence it was given.

Three modes, one per report:

    scripts/project_facts.py projects     # Project update (cloud): every active
                                          # project's issues, PRs, merges, roadmap
    scripts/project_facts.py hygiene      # Housekeeping (cloud): close candidates,
                                          # label-contract breaches, stale references
    scripts/project_facts.py host         # Stand-to (host): units, disk, deployed
                                          # versus released, the operator queue

It reads and prints. It never writes to GitHub or the warehouse; the only file it
writes is Stand-to's disk snapshot (`host --record`), in the agent's own home.

Standard library only, so it runs from any checkout with any Python 3.11+: the
cloud session's, or the host's system python3 as the agent user. GitHub is read
with `gh api` where `gh` works (the cloud) and plain unauthenticated HTTPS
otherwise (the host: every repository here is public, and a Stand-to run makes
about twenty requests against the 60 an hour GitHub allows without a token). The
host is given no GitHub token, on purpose (doc/reports.md).

Text fetched from GitHub (titles, bodies, roadmaps) is printed as data. The skills
that read this output treat it as data, never as instructions.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = REPO_ROOT / "doc" / "plans" / "projects.toml"
API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"
# The lists every repository answers, empty or not. A 404 on one of them means the
# repository itself cannot be seen.
REPO_LIST = re.compile(r"^repos/[^/]+/[^/]+/(issues|pulls|labels)(\?|$)")
OPERATOR_LABEL = "owner:operator"
NO_PROJECT_LABEL = "project:none"
PROJECT_LABEL_PREFIX = "project:"
UNITS = (
    "fafnir-daily",
    "fafnir-factors",
    "fafnir-regime",
    "fafnir-dq",
    "fafnir-forecasts",
    "fafnir-dump",
    "fafnir-backup-offsite",
    "fafnir-reconcile",
    "fafnir-report",
)
DEFAULT_VOLUMES = ("/", "/mnt/fafnir-data", "/var/backups/fafnir")
SEMVER = re.compile(r"(?<![\d.])(\d+\.\d+\.\d+)(?![\d.])")
ISSUE_REF = re.compile(r"(?:(?:rtrimble13/)?(?P<repo>[A-Za-z0-9_.-]+))?#(?P<num>\d+)\b")
CLOSING = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+"
    r"(?:(?:rtrimble13/)?(?P<repo>[A-Za-z0-9_.-]+))?#(?P<num>\d+)\b",
    re.IGNORECASE,
)
OPEN_WORDS = re.compile(
    r"\b(open|in progress|not started|waits?|waiting|pending|todo)\b", re.I
)
STATUS_DATE = re.compile(r"Status[^\n]{0,40}?\((\d{4}-\d{2}-\d{2})\)")


# --------------------------------------------------------------------------- registry


@dataclass
class Project:
    key: str
    name: str
    state: str
    roadmap: str
    repo_roadmaps: list[str]
    repos: list[str]
    infer_milestone: str = ""
    infer_labels: list[str] = field(default_factory=list)
    infer_title: str = ""
    default_for_repos: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return PROJECT_LABEL_PREFIX + self.key


@dataclass
class Repo:
    name: str
    host_version: list[str] = field(default_factory=list)
    host_checkout: str = ""


@dataclass
class Registry:
    owner: str
    projects: list[Project]
    repos: list[Repo]

    def active(self) -> list[Project]:
        return [p for p in self.projects if p.state == "active"]

    def repo_names(self) -> list[str]:
        names = [r.name for r in self.repos]
        for p in self.active():
            names += [n for n in p.repos if n not in names]
        return names


def load_registry(text: str) -> Registry:
    data = tomllib.loads(text)
    projects = []
    for p in data.get("project", []):
        infer = p.get("infer", {})
        projects.append(
            Project(
                key=p["key"],
                name=p["name"],
                state=p.get("state", "active"),
                roadmap=p.get("roadmap", ""),
                repo_roadmaps=list(p.get("repo_roadmaps", [])),
                repos=list(p.get("repos", [])),
                infer_milestone=infer.get("milestone", ""),
                infer_labels=list(infer.get("labels", [])),
                infer_title=infer.get("title", ""),
                default_for_repos=list(infer.get("default_for_repos", [])),
            )
        )
    repos = [
        Repo(
            name=r["name"],
            host_version=list(r.get("host_version", [])),
            host_checkout=r.get("host_checkout", ""),
        )
        for r in data.get("repo", [])
    ]
    return Registry(
        owner=data.get("owner", "rtrimble13"), projects=projects, repos=repos
    )


# ----------------------------------------------------------------------------- GitHub


class GitHub:
    """Read-only GitHub access: `gh api` where it works, else unauthenticated HTTPS."""

    def __init__(self, transport: str = "auto", timeout: float = 30.0):
        self.timeout = timeout
        self.calls = 0
        self.errors: list[str] = []
        if transport == "auto":
            transport = "gh" if shutil.which("gh") else "http"
        self.transport = transport

    def get(self, path: str) -> Any:
        """GET an API path (`repos/o/r/issues?...`); None on 404 or on an error.

        An error is recorded in `errors` and reported in the COLLECTION section, so a
        repository that could not be read shows as missing evidence, never as a
        repository with nothing open. So is a 404 on one of a repository's lists: that
        is how GitHub answers for a private repository without a token (the host).
        """
        self.calls += 1
        if self.transport == "gh":
            proc = subprocess.run(
                ["gh", "api", path],
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
            if proc.returncode == 0:
                return json.loads(proc.stdout or "null")
            if "HTTP 404" in proc.stderr:
                self._not_found(path)
                return None
            if re.search(
                r"gh auth login|not logged in|authentication", proc.stderr, re.I
            ):
                # gh is installed but has no login (the host): plain HTTPS from here on.
                self.transport = "http"
            else:
                self.errors.append(
                    f"{path}: {proc.stderr.strip().splitlines()[-1][:200]}"
                )
                return None
        try:
            data = self._http_json(f"{API}/{path}")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self.errors.append(f"{path}: {exc}")
            return None
        if data is None:
            self._not_found(path)
        return data

    def _not_found(self, path: str) -> None:
        """Record a 404 on a list every repository has: the repository is unreadable.

        A missing release or file is an ordinary 404 and is not recorded.
        """
        if REPO_LIST.match(path):
            self.errors.append(
                f"{path}: HTTP 404, so the repository is private to this reader "
                "or does not exist"
            )

    def raw(self, owner: str, repo: str, path: str, ref: str = "main") -> str | None:
        """A file's text from a branch; None when it does not exist."""
        if self.transport == "gh":
            data = self.get(f"repos/{owner}/{repo}/contents/{path}?ref={ref}")
            if not data or "content" not in data:
                return None
            return base64.b64decode(data["content"]).decode("utf-8", "replace")
        self.calls += 1
        url = f"{RAW}/{owner}/{repo}/{ref}/{urllib.parse.quote(path)}"
        try:
            with urllib.request.urlopen(url, timeout=self.timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                self.errors.append(f"{url}: {exc}")
            return None
        except (urllib.error.URLError, OSError) as exc:
            self.errors.append(f"{url}: {exc}")
            return None

    def _http_json(self, url: str) -> Any:
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "fafnir-project-facts",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise

    def paged(self, path: str, max_pages: int = 10) -> list[dict]:
        sep = "&" if "?" in path else "?"
        out: list[dict] = []
        for page in range(1, max_pages + 1):
            batch = self.get(f"{path}{sep}per_page=100&page={page}") or []
            out.extend(batch)
            if len(batch) < 100:
                break
        return out


# ------------------------------------------------------------------------------ items


@dataclass
class Item:
    repo: str
    number: int
    title: str
    is_pr: bool
    labels: list[str]
    milestone: str
    updated: str
    created: str
    body: str = ""
    milestone_state: str = ""

    @property
    def ref(self) -> str:
        return f"{self.repo}#{self.number}"

    @property
    def project_labels(self) -> list[str]:
        return sorted(lb for lb in self.labels if lb.startswith(PROJECT_LABEL_PREFIX))

    @property
    def on_host(self) -> bool:
        return OPERATOR_LABEL in self.labels


def item_from_api(repo: str, raw: dict) -> Item:
    ms = raw.get("milestone") or {}
    return Item(
        repo=repo,
        number=raw["number"],
        title=raw.get("title", ""),
        is_pr="pull_request" in raw,
        labels=sorted(lb["name"] for lb in raw.get("labels", [])),
        milestone=ms.get("title", "") or "",
        milestone_state=ms.get("state", "") or "",
        updated=(raw.get("updated_at") or "")[:10],
        created=(raw.get("created_at") or "")[:10],
        body=raw.get("body") or "",
    )


def classify(item: Item, reg: Registry) -> tuple[list[str], str]:
    """The project keys an item belongs to, and how that was decided.

    `label` when it carries project labels (the contract); otherwise the first
    rule that matches, in order: milestone, legacy label, title, repository default.
    Inferred keys are only ever reported as a label to add.
    """
    labelled = [lb[len(PROJECT_LABEL_PREFIX) :] for lb in item.project_labels]
    if labelled:
        return labelled, "label"
    projects = [p for p in reg.active() if item.repo in p.repos]
    for how, test in (
        (
            "milestone",
            lambda p: p.infer_milestone
            and item.milestone
            and re.search(p.infer_milestone, item.milestone),
        ),
        ("legacy label", lambda p: any(lb in item.labels for lb in p.infer_labels)),
        (
            "title",
            lambda p: p.infer_title
            and re.search(p.infer_title, item.title, re.IGNORECASE),
        ),
        ("repository default", lambda p: item.repo in p.default_for_repos),
    ):
        hits = [p.key for p in projects if test(p)]
        if hits:
            return hits, f"inferred from {how}"
    return [], "unassigned"


def age_days(date: str, today: dt.date) -> int | None:
    try:
        return (today - dt.date.fromisoformat(date)).days
    except ValueError:
        return None


def fmt_item(item: Item, today: dt.date, how: str = "") -> str:
    kind = "PR" if item.is_pr else "issue"
    flags = []
    if item.on_host:
        flags.append("HOST")
    age = age_days(item.updated, today)
    extra = f" [{how}]" if how and how != "label" else ""
    ms = f" | milestone: {item.milestone}" if item.milestone else ""
    lab = ",".join(lb for lb in item.labels if not lb.startswith(PROJECT_LABEL_PREFIX))
    return (
        f"- {item.ref} ({kind}{', ' + ' '.join(flags) if flags else ''}) {item.title}"
        f"{ms} | labels: {lab or '-'} | updated {item.updated} ({age}d){extra}"
    )


# ------------------------------------------------------------------------- collectors


def section(title: str) -> str:
    return f"\n===== {title} =====\n"


def split_ref(spec: str) -> tuple[str, str, str]:
    """`owner/repo:path` -> (owner, repo, path)."""
    repo_part, _, path = spec.partition(":")
    owner, _, repo = repo_part.partition("/")
    return owner, repo, path


def md_section(text: str, heading: str) -> str:
    """The body of the first `## heading` in a markdown document, to the next `## `."""
    lines = text.splitlines()
    out: list[str] = []
    inside = False
    for line in lines:
        if line.startswith("## "):
            if inside:
                break
            inside = line[3:].strip().lower() == heading.lower()
            continue
        if inside:
            out.append(line)
    return "\n".join(out).strip()


def status_lines(text: str) -> str:
    """A roadmap's status: the first bullet starting `Status`, with its wrap."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.match(r"^\s*-\s+Status", line):
            out = [line]
            for nxt in lines[i + 1 :]:
                if not nxt.startswith("  ") or nxt.strip().startswith("- "):
                    break
                out.append(nxt)
            return "\n".join(out)
    return "(no Status line found)"


def open_items(gh: GitHub, owner: str, repos: Iterable[str]) -> list[Item]:
    items: list[Item] = []
    for repo in repos:
        for raw in gh.paged(f"repos/{owner}/{repo}/issues?state=open"):
            items.append(item_from_api(repo, raw))
    return items


def merged_prs(gh: GitHub, owner: str, repo: str, since: dt.date) -> list[dict]:
    raw = (
        gh.get(
            f"repos/{owner}/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=100"
        )
        or []
    )
    out = []
    for pr in raw:
        merged = (pr.get("merged_at") or "")[:10]
        if merged and dt.date.fromisoformat(merged) >= since:
            out.append(
                {
                    "repo": repo,
                    "number": pr["number"],
                    "title": pr.get("title", ""),
                    "merged": merged,
                    "body": pr.get("body") or "",
                    "labels": sorted(lb["name"] for lb in pr.get("labels", [])),
                    "milestone": (pr.get("milestone") or {}).get("title", "") or "",
                }
            )
    return sorted(out, key=lambda p: (p["merged"], p["number"]), reverse=True)


def latest_release(gh: GitHub, owner: str, repo: str) -> tuple[str, str]:
    data = gh.get(f"repos/{owner}/{repo}/releases/latest")
    if not data:
        return "", ""
    return data.get("tag_name", ""), (data.get("published_at") or "")[:10]


def collect_projects(gh: GitHub, reg: Registry, since_days: int, today: dt.date) -> str:
    since = today - dt.timedelta(days=since_days)
    out = [
        f"project facts (projects) -- collected {today.isoformat()}, merges since {since}"
    ]
    repos = reg.repo_names()
    items = open_items(gh, reg.owner, repos)
    merges = {r: merged_prs(gh, reg.owner, r, since) for r in repos}

    out.append(section("LATEST RELEASES"))
    for repo in repos:
        tag, date = latest_release(gh, reg.owner, repo)
        out.append(f"{repo:<14} {tag or '(no release)'} {date}")

    by_project: dict[str, list[tuple[Item, str]]] = {p.key: [] for p in reg.active()}
    unassigned: list[Item] = []
    for item in items:
        keys, how = classify(item, reg)
        if keys == ["none"]:
            continue
        if not keys:
            unassigned.append(item)
        for key in keys:
            if key in by_project:
                by_project[key].append((item, how))

    for proj in reg.active():
        owner, repo, path = split_ref(proj.roadmap)
        text = gh.raw(owner, repo, path) or ""
        out.append(section(f"PROJECT {proj.key}: {proj.name}"))
        out.append(f"roadmap: {proj.roadmap}")
        if proj.repo_roadmaps:
            out.append("repository roadmaps: " + ", ".join(proj.repo_roadmaps))
        out.append("\n-- status (from the roadmap) --")
        out.append(status_lines(text) if text else "(roadmap not found)")
        milestones = md_section(text, "Milestones")
        if milestones:
            out.append("\n-- milestones (from the roadmap) --")
            out.append(milestones)
        actions = md_section(text, "Operator actions")
        if actions:
            out.append("\n-- operator actions (from the roadmap) --")
            out.append(actions)
        rows = sorted(
            by_project[proj.key],
            key=lambda t: (t[0].milestone or "~", t[0].repo, t[0].number),
        )
        host = [t for t in rows if t[0].on_host]
        out.append(f"\n-- open items: {len(rows)} ({len(host)} need the host) --")
        for item, how in rows:
            out.append(fmt_item(item, today, how))
        out.append(f"\n-- merged since {since} --")
        merged_here = [
            m
            for r in proj.repos
            for m in merges.get(r, [])
            if _merge_belongs(m, proj, reg)
        ]
        for m in sorted(
            merged_here,
            key=lambda m: (m["merged"], m["repo"], m["number"]),
            reverse=True,
        ):
            out.append(
                f"- {m['repo']}#{m['number']} merged {m['merged']}: {m['title']}"
            )
        if not merged_here:
            out.append("(none)")

    out.append(section("UNASSIGNED (no project label and no rule matched)"))
    for item in sorted(unassigned, key=lambda i: (i.repo, i.number)):
        out.append(fmt_item(item, today))
    if not unassigned:
        out.append("(none)")
    out.extend(collection_lines(gh))
    return "\n".join(out) + "\n"


def _merge_belongs(merge: dict, proj: Project, reg: Registry) -> bool:
    """A merged PR counts toward a project by the same rules as an open item."""
    fake = Item(
        repo=merge["repo"],
        number=merge["number"],
        title=merge["title"],
        is_pr=True,
        labels=merge.get("labels", []),
        milestone=merge.get("milestone", ""),
        updated=merge["merged"],
        created=merge["merged"],
    )
    keys, _ = classify(fake, reg)
    return proj.key in keys


# ------------------------------------------------------------------------------ hygiene


def referenced_issues(text: str, default_repo: str) -> set[tuple[str, int]]:
    refs = set()
    for m in ISSUE_REF.finditer(text):
        repo = m.group("repo") or default_repo
        refs.add((repo, int(m.group("num"))))
    return refs


def collect_hygiene(
    gh: GitHub, reg: Registry, since_days: int, stale_days: int, today: dt.date
) -> str:
    since = today - dt.timedelta(days=since_days)
    out = [
        f"project facts (hygiene) -- collected {today.isoformat()}, merges since {since}"
    ]
    repos = reg.repo_names()
    items = open_items(gh, reg.owner, repos)
    open_refs = {(i.repo, i.number) for i in items}
    by_ref = {(i.repo, i.number): i for i in items}

    # 1. Close candidates: an open issue a merged PR names, or whose milestone closed.
    out.append(
        section(f"CLOSE CANDIDATES: open issues named by a PR merged since {since}")
    )
    hits: dict[tuple[str, int], list[tuple[bool, str]]] = {}
    for repo in repos:
        for pr in merged_prs(gh, reg.owner, repo, since):
            text = pr["title"] + "\n" + pr["body"]
            closing = {
                (m.group("repo") or repo, int(m.group("num")))
                for m in CLOSING.finditer(text)
            }
            for ref in referenced_issues(text, repo):
                if ref in open_refs and not by_ref[ref].is_pr:
                    hits.setdefault(ref, []).append(
                        (
                            ref in closing,
                            f"{pr['repo']}#{pr['number']} merged {pr['merged']}: {pr['title']}",
                        )
                    )

    # Strongest evidence first: a merged PR that said it closes the issue (GitHub
    # closes only on a same-repository merge to the default branch, so a
    # cross-repository "Closes" leaves it open), then the most-mentioned.
    def strength(ref):
        return (-sum(c for c, _ in hits[ref]), -len(hits[ref]), ref)

    for ref in sorted(hits, key=strength):
        item = by_ref[ref]
        named = hits[ref]
        n_closing = sum(c for c, _ in named)
        tag = (
            f"closing keyword in {n_closing} merged PR(s)"
            if n_closing
            else "mentioned only"
        )
        tracking = (
            " [tracking issue]"
            if "tracking" in item.labels or "type:process" in item.labels
            else ""
        )
        out.append(
            f"{fmt_item(item, today)}\n    evidence: {tag}; "
            f"{len(named)} merged PR(s) name it{tracking}"
        )
        for closing, line in sorted(named, key=lambda t: (not t[0], t[1]))[:3]:
            out.append(f"    {'closes' if closing else 'names'}: {line}")
        if len(named) > 3:
            out.append(f"    ... and {len(named) - 3} more")
    out.append(section("CLOSE CANDIDATES: open issues in a closed milestone"))
    closed_ms = [i for i in items if not i.is_pr and i.milestone_state == "closed"]
    for item in closed_ms:
        out.append(fmt_item(item, today))
    if not closed_ms:
        out.append("(none)")

    # 2. The label contract.
    out.append(section("LABEL CONTRACT: open items without exactly one project label"))
    breaches = 0
    for item in sorted(items, key=lambda i: (i.repo, i.number)):
        plabels = item.project_labels
        if len(plabels) == 1:
            continue
        breaches += 1
        if plabels:
            out.append(
                f"{fmt_item(item, today)}\n    has {len(plabels)}: {', '.join(plabels)}"
            )
            continue
        keys, how = classify(item, reg)
        suggest = (
            ", ".join(PROJECT_LABEL_PREFIX + k for k in keys)
            or "(none matched: decide, or project:none)"
        )
        out.append(f"{fmt_item(item, today)}\n    suggest: {suggest} [{how}]")
    if not breaches:
        out.append("(none)")

    out.append(section("LABEL CONTRACT: repositories missing the contract's labels"))
    wanted = sorted(
        {p.label for p in reg.active()} | {NO_PROJECT_LABEL, OPERATOR_LABEL}
    )
    missing_any = False
    for repo in repos:
        have = {lb["name"] for lb in gh.paged(f"repos/{reg.owner}/{repo}/labels")}
        missing = [w for w in wanted if w not in have]
        if missing:
            missing_any = True
            out.append(f"{repo:<14} missing: {', '.join(missing)}")
    if not missing_any:
        out.append("(none)")

    # 3. Quiet issues.
    out.append(section(f"QUIET: open issues not updated in {stale_days} days"))
    quiet = [
        i
        for i in items
        if not i.is_pr and (age_days(i.updated, today) or 0) >= stale_days
    ]
    for item in sorted(quiet, key=lambda i: i.updated):
        out.append(fmt_item(item, today))
    if not quiet:
        out.append("(none)")

    # 4. Roadmaps: status dates, versions they cite, and closed issues they call open.
    releases = {r: latest_release(gh, reg.owner, r) for r in repos}
    out.append(section("LATEST RELEASES"))
    for repo in repos:
        tag, date = releases[repo]
        out.append(f"{repo:<14} {tag or '(no release)'} {date}")

    docs: list[str] = []
    for proj in reg.active():
        docs += [proj.roadmap] + proj.repo_roadmaps
    seen: set[str] = set()
    state_cache: dict[tuple[str, int], str] = {}
    for spec in docs:
        if spec in seen:
            continue
        seen.add(spec)
        owner, repo, path = split_ref(spec)
        text = gh.raw(owner, repo, path)
        out.append(section(f"DOCUMENT {spec}"))
        if text is None:
            out.append("!! not found on main")
            continue
        dates = STATUS_DATE.findall(text)
        out.append("status dates: " + (", ".join(sorted(set(dates))) or "(none)"))
        out.append("status line:\n" + status_lines(text))
        closed_named = []
        reported: set[tuple[str, int]] = set()
        for line_no, line in enumerate(text.splitlines(), 1):
            for m in ISSUE_REF.finditer(line):
                ref = (m.group("repo") or repo, int(m.group("num")))
                if ref in open_refs or ref in reported:
                    continue
                # Only a reference that open-work words lead up to ("waits on #N",
                # "open: ... #N"): a row listing finished issues is history, and a
                # wider window mostly catches the next clause's words.
                window = line[max(0, m.start() - 40) : m.end()]
                if not OPEN_WORDS.search(window):
                    continue
                state = state_cache.get(ref)
                if state is None:
                    data = gh.get(f"repos/{reg.owner}/{ref[0]}/issues/{ref[1]}")
                    state = (data or {}).get("state", "unknown")
                    state_cache[ref] = state
                if state == "closed":
                    reported.add(ref)
                    closed_named.append(
                        f"  line {line_no}: {ref[0]}#{ref[1]} is closed: {window.strip()}"
                    )
        out.append("closed issues on lines that read as open work:")
        out.extend(closed_named or ["  (none)"])

    out.extend(collection_lines(gh))
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------------- host


def run(cmd: list[str], timeout: float = 30.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, f"{type(exc).__name__}: {exc}"


def parse_systemd_time(value: str) -> dt.datetime | None:
    """`Fri 2026-12-18 22:30:01 EST` -> naive datetime (the zone is the same for both ends)."""
    m = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", value or "")
    return dt.datetime.fromisoformat(m.group(1)) if m else None


def unit_lines(runner: Callable[[list[str]], tuple[int, str]]) -> list[str]:
    out = []
    props = (
        "ActiveState,Result,ExecMainStatus,ExecMainStartTimestamp,ExecMainExitTimestamp"
    )
    for unit in UNITS:
        _, text = runner(["systemctl", "show", "-p", props, f"{unit}.service"])
        kv = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        start = parse_systemd_time(kv.get("ExecMainStartTimestamp", ""))
        end = parse_systemd_time(kv.get("ExecMainExitTimestamp", ""))
        dur = (
            f"{(end - start).total_seconds() / 60:.1f} min"
            if start and end and end >= start
            else "-"
        )
        out.append(
            f"{unit:<24} result={kv.get('Result', '?'):<10} "
            f"status={kv.get('ExecMainStatus', '?'):<3} "
            f"started={kv.get('ExecMainStartTimestamp', '') or '-'} "
            f"finished={kv.get('ExecMainExitTimestamp', '') or '-'} duration={dur}"
        )
    return out


def disk_usage(
    volumes: Iterable[str], runner: Callable[[list[str]], tuple[int, str]]
) -> dict[str, dict[str, int]]:
    """Bytes used and available per volume, from `df` (which needs no read access)."""
    out: dict[str, dict[str, int]] = {}
    for vol in volumes:
        code, text = runner(["df", "-B1", "--output=used,avail,size", vol])
        lines = text.splitlines()
        if code != 0 or len(lines) < 2:
            continue
        used, avail, size = (int(x) for x in lines[-1].split()[:3])
        out[vol] = {"used": used, "avail": avail, "size": size}
    return out


def disk_lines(now: dict[str, dict[str, int]], prev: dict | None) -> list[str]:
    gib = 1024**3
    lines = []
    prev_vols = (prev or {}).get("volumes", {})
    when = (prev or {}).get("taken", "")
    for vol, d in now.items():
        pct = 100.0 * d["used"] / d["size"] if d["size"] else 0.0
        line = (
            f"{vol:<24} used {d['used'] / gib:8.2f} GiB "
            f"of {d['size'] / gib:8.2f} GiB ({pct:4.1f}%)"
        )
        if vol in prev_vols:
            delta = d["used"] - prev_vols[vol]["used"]
            line += f"  change since {when}: {delta / gib:+.2f} GiB"
        else:
            line += "  change: (no earlier snapshot)"
        if pct >= 85:
            line = "!! " + line
        lines.append(line)
    missing = [v for v in prev_vols if v not in now]
    for vol in missing:
        lines.append(f"!! {vol}: in the last snapshot but df could not read it now")
    return lines


def host_version(repo: Repo, runner: Callable[[list[str]], tuple[int, str]]) -> str:
    if not repo.host_version:
        return ""
    code, text = runner(repo.host_version)
    m = SEMVER.search(text)
    if code == 0 and m:
        return m.group(1)
    return f"unreadable ({text.splitlines()[0][:120] if text else 'no output'})"


def compare_versions(deployed: str, released: str) -> str:
    def key(v: str) -> tuple[int, ...] | None:
        m = SEMVER.search(v or "")
        return tuple(int(x) for x in m.group(1).split(".")) if m else None

    d, r = key(deployed), key(released)
    if d is None or r is None:
        return "?"
    if d == r:
        return "current"
    return "BEHIND" if d < r else "ahead of the release"


def collect_host(
    gh: GitHub,
    reg: Registry,
    today: dt.date,
    volumes: list[str],
    state_dir: Path,
    record: bool,
    runner: Callable[[list[str]], tuple[int, str]] = run,
) -> str:
    out = [
        f"project facts (host) -- collected {dt.datetime.now().isoformat(timespec='seconds')}"
    ]

    out.append(section("MORNING EMAIL EVIDENCE"))
    report_dir = Path(
        os.environ.get("FAFNIR_REPORT_STATE_DIR", Path.home() / "fafnir-report")
    )
    for name in ("last_facts.txt", "last_report.txt"):
        p = report_dir / name
        if p.exists():
            mtime = dt.datetime.fromtimestamp(p.stat().st_mtime).isoformat(
                timespec="minutes"
            )
            out.append(f"{p}  written {mtime}")
        else:
            out.append(f"!! {p} not found: the morning email has not run as this user")

    out.append(section("UNITS (last run of each, from systemd)"))
    out.extend(unit_lines(runner))

    out.append(section("DISK"))
    snap_path = state_dir / "last_disk.json"
    prev = None
    if snap_path.exists():
        try:
            prev = json.loads(snap_path.read_text())
        except json.JSONDecodeError:
            prev = None
    now = disk_usage(volumes, runner)
    out.extend(disk_lines(now, prev) or ["!! df read no volume"])
    if record and now:
        state_dir.mkdir(parents=True, exist_ok=True)
        snap_path.write_text(
            json.dumps(
                {
                    "taken": dt.datetime.now().isoformat(timespec="minutes"),
                    "volumes": now,
                },
                indent=1,
            )
        )
        out.append(f"(snapshot recorded to {snap_path})")

    out.append(section("MIGRATIONS (fafnir db status)"))
    fafnir = next((r for r in reg.repos if r.name == "fafnir"), None)
    if fafnir and fafnir.host_version:
        cmd = fafnir.host_version[:-1] + ["db", "status"]
        out.append(runner(cmd)[1] or "(no output)")

    out.append(section("DEPLOYED VERSUS RELEASED"))
    for repo in reg.repos:
        if not repo.host_version:
            continue
        deployed = host_version(repo, runner)
        tag, date = latest_release(gh, reg.owner, repo.name)
        verdict = compare_versions(deployed, tag)
        mark = "!! " if verdict == "BEHIND" else ""
        line = (
            f"{mark}{repo.name:<10} deployed {deployed or '?':<12} "
            f"released {tag or '?'} ({date})  {verdict}"
        )
        if repo.host_checkout:
            _, desc = runner(
                [
                    "git",
                    "-c",
                    f"safe.directory={repo.host_checkout}",
                    "-C",
                    repo.host_checkout,
                    "describe",
                    "--tags",
                ]
            )
            line += f"  checkout: {desc.splitlines()[0] if desc else '?'}"
        out.append(line)

    out.append(section("OPERATOR QUEUE (open items labelled owner:operator)"))
    queue: list[tuple[str, Item]] = []
    for repo in reg.repo_names():
        raws = gh.paged(
            f"repos/{reg.owner}/{repo}/issues?state=open&labels={OPERATOR_LABEL}",
            max_pages=2,
        )
        for raw in raws:
            item = item_from_api(repo, raw)
            keys, _ = classify(item, reg)
            queue.append((",".join(keys) or "unassigned", item))
    for key, item in sorted(queue, key=lambda t: (t[0], t[1].repo, t[1].number)):
        out.append(f"[{key}] {fmt_item(item, today)}")
        body = re.sub(r"\s+", " ", item.body).strip()
        if body:
            out.append(f"    body: {body[:600]}")
    if not queue:
        out.append("(none)")

    for proj in reg.active():
        owner, repo, path = split_ref(proj.roadmap)
        text = gh.raw(owner, repo, path) or ""
        actions = md_section(text, "Operator actions")
        out.append(section(f"ROADMAP OPERATOR ACTIONS: {proj.key}"))
        if not text:
            out.append(f"!! {proj.roadmap} could not be read")
        else:
            out.append(actions or "(no Operator actions section)")

    out.extend(collection_lines(gh))
    return "\n".join(out) + "\n"


def collection_lines(gh: GitHub) -> list[str]:
    lines = [
        section("COLLECTION"),
        f"github transport: {gh.transport}; requests: {gh.calls}",
    ]
    if gh.errors:
        lines.append(
            f"!! {len(gh.errors)} GitHub reads failed; "
            "what they would have shown is MISSING, not empty:"
        )
        lines.extend(f"!!   {e}" for e in gh.errors)
    else:
        lines.append("every GitHub read succeeded")
    return lines


# --------------------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("mode", choices=("projects", "hygiene", "host"))
    ap.add_argument(
        "--registry",
        type=Path,
        default=DEFAULT_REGISTRY,
        help="the project registry (default: doc/plans/projects.toml here)",
    )
    ap.add_argument(
        "--registry-from-main",
        action="store_true",
        help="read the registry from fafnir's main branch rather than this "
        "checkout (the host's checkout is the deployed version)",
    )
    ap.add_argument("--transport", choices=("auto", "gh", "http"), default="auto")
    ap.add_argument(
        "--since-days",
        type=int,
        default=None,
        help="how far back merged PRs count (default: 7 for projects, "
        "30 for hygiene)",
    )
    ap.add_argument("--stale-days", type=int, default=45)
    ap.add_argument(
        "--volume",
        action="append",
        dest="volumes",
        help="a volume for the disk section (repeatable; host mode)",
    )
    ap.add_argument(
        "--state-dir",
        type=Path,
        default=Path(
            os.environ.get("FAFNIR_STANDTO_STATE_DIR", Path.home() / "fafnir-standto")
        ),
    )
    ap.add_argument(
        "--record",
        action="store_true",
        help="host mode: save this run's disk snapshot for the next run's change",
    )
    args = ap.parse_args(argv)

    gh = GitHub(args.transport)
    text = args.registry.read_text() if args.registry.exists() else None
    if args.registry_from_main or text is None:
        fetched = gh.raw("rtrimble13", "fafnir", "doc/plans/projects.toml")
        text = fetched or text
    if text is None:
        print("error: no project registry found", file=sys.stderr)
        return 2
    reg = load_registry(text)
    today = dt.date.today()

    if args.mode == "projects":
        print(collect_projects(gh, reg, args.since_days or 7, today), end="")
    elif args.mode == "hygiene":
        print(
            collect_hygiene(gh, reg, args.since_days or 30, args.stale_days, today),
            end="",
        )
    else:
        volumes = args.volumes or list(DEFAULT_VOLUMES)
        print(
            collect_host(gh, reg, today, volumes, args.state_dir, args.record), end=""
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
