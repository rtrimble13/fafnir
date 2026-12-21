"""
`scripts/agent_permission_hook.py`, the operations agent's PreToolUse hook (ADR
0010, amendment 2026-12-21 (2); fu#60): reads, dry runs and routine recovery run at
once; a change to production data in fafnir, a publication, a full history and a
deploy ask; `db rollback` and `security descope` never run.

What can silently go wrong is a command that writes being let through, so the
tests hold the table to the CLI: every fafnir command is classified, and every
command the nightly scripts run is one the hook allows (routine recovery is exempt
because the nights already run it unattended).
"""

from __future__ import annotations

import fnmatch
import importlib.util
import io
import json
import re
import sys
from pathlib import Path

import click
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "agent_permission_hook.py"

spec = importlib.util.spec_from_file_location("agent_permission_hook", SCRIPT)
hook = importlib.util.module_from_spec(spec)
sys.modules["agent_permission_hook"] = hook
spec.loader.exec_module(hook)

F = "sudo -u fafnir /opt/fafnir/.venv/bin/fafnir"
H = "/usr/local/sbin/fafnir-host"


def _cli_commands() -> set[str]:
    import fafnir.cli as cli

    root = max(
        (v for v in vars(cli).values() if isinstance(v, click.Group)),
        key=lambda g: len(g.commands),
    )
    out: set[str] = set()

    def walk(cmd, path):
        if isinstance(cmd, click.Group):
            if path and cmd.invoke_without_command:
                out.add(" ".join(path))
            for name, sub in cmd.commands.items():
                walk(sub, path + [name])
        else:
            out.add(" ".join(path))

    walk(root, [])
    return out


def test_every_fafnir_command_is_classified_and_none_is_stale():
    cli = _cli_commands()
    missing = sorted(cli - set(hook.FAFNIR))
    stale = sorted(set(hook.FAFNIR) - cli)
    assert not missing, f"classify these in scripts/agent_permission_hook.py: {missing}"
    assert not stale, f"no longer commands of the CLI: {stale}"


def _night_commands():
    """Every `fafnir …` line the nightly automations run."""
    out = []
    for name in (
        "daily_update.sh",
        "factor_update.sh",
        "forecast_update.sh",
        "regime_update.sh",
        "run_dq_checks.sh",
    ):
        for line in (REPO_ROOT / "scripts" / name).read_text().splitlines():
            if line.lstrip().startswith("#"):
                continue
            m = re.search(r"(?:^|\s)fafnir ([a-z][^\n]*)", line)
            if not m:
                continue
            text = m.group(1).split("$(")[0].split("||")[0].split("&&")[0]
            text = text.split(">")[0].rstrip(" \\\"'")
            out.append((name, text))
    return out


def test_what_the_nights_run_is_routine_and_allowed():
    found = _night_commands()
    assert len(found) >= 20, found  # the scan sees the scripts
    for name, text in found:
        decision, reason = hook.classify_fafnir(text.split())
        assert decision == hook.ALLOW, (name, text, reason)


ALLOWED = [
    f"{F} status",
    f"{F} dq list --detail --check gap",
    f"{F} factor status --json | jq .",
    f"{F} dq resolve --check gap --symbol AAPL --note x --dry-run",
    f"{F} factor promote --model us_equity_v1 --version 3 --dry-run",
    f"{F} factor load /mnt/fafnir-data/factor-artifacts/x",
    f"{F} ingest prices --symbols AAPL",
    f"{F} security thaw --unfed --yes",
    f"{F} vendor link --vendor sharadar --new",
    f"{F} db price-span",
    f"{F} indicators measure-lags --series PAYEMS",
    f"{H} fu backfill --model-file us_equity_v1@3 --from 2025-01-02 --to 2025-12-31",
    f"{H} norn score --as-of 2026-12-18",
    f"{H} dismal fred data UNRATE",
    f"{H} fafnir ingest indicators --series PAYEMS",
    f"{H} night factors",
    f"{H} --show deploy fu v0.27.0",
    "/usr/local/sbin/fu-host publish us_equity_v1-4.json --dry-run",
    f"{F} factor promote --help",
    f"{F} status 2>&1 | head -40",
    f"{F} dq list 2>/dev/null | jq .",
    f"{F} factor status \\\n    --json",
    f"{F} dq list --note 'two\nlines'",
]


@pytest.mark.parametrize("command", ALLOWED)
def test_allowed(command):
    assert hook.decide(command)[0] == hook.ALLOW, hook.decide(command)


ASKED = [
    f"{F} dq resolve --check gap --symbol AAPL --note x --yes",
    f"{F} factor promote --model us_equity_v1 --version 3 --yes",
    f"{F} factor purge --model us_equity_v1 --version 1 --yes",
    f"{F} factor registry sync models/x.registry.json",
    f"{F} db migrate",
    f"{F} prices set --security-id 1 --date 2025-01-02 --close 1 --yes",
    f"{F} security merge --from 1 --into 2 --yes",
    f"{F} security thaw --yes",  # not the nightly's --unfed form
    f"{F} vendor link --vendor sharadar --symbols AAPL",
    f"{F} db price-span --repair",
    f"{F} ingest prices --from 1999-01-04",  # a history, not recovery
    f"{F} ingest fundamentals --backfill",
    f"{F} indicators backfill --series PAYEMS",
    f"{F} track add NVDA",
    f"{F} dq resolve --dry-run --yes",
    f"{F} nonsense verb",  # unknown: asks
    f"{H} fu backfill-history --model-file us_equity_v1@3 --from 1999-01-04 --to 2026-12-18",
    f"{H} norn publish us_vol_v1-2.json --yes",
    "/usr/local/sbin/fu-host publish us_equity_v1-4.json --yes",
    f"{H} deploy fu v0.27.0",
    f"{H} norn backfill-history --model us_vol_v1@2 --from 2000-01 --to 2026-11",
    "/usr/local/sbin/fu-host backfill-history --model-file m@3 --from D --to D",
    f"{F} forecast promote --model us_vol_v1 --version 2 --yes",
    f"{F} forecast purge --model us_vol_v1 --version 1 --yes",
    f"{F} indicators purge --series OLD --yes",
    f"{H} fafnir dq resolve --check gap --yes",
    f"{H} something-new",
    f"{F} status && {F} factor promote --model m --version 2 --yes",
    f"echo $({F} factor purge --model m --version 1 --yes)",
    "fafnir-host night factors",  # not by its absolute path
    f"echo 1 | xargs {F} dq resolve --check gap --yes",
    f"bash -c '{F} factor purge --model m --version 1 --yes'",
]


@pytest.mark.parametrize("command", ASKED)
def test_asks(command):
    assert hook.decide(command)[0] == hook.ASK, hook.decide(command)


DENIED = [
    f"{F} db rollback --steps 1",
    f"{F} security descope --kind fund --yes",
    f"{F} status; {F} db rollback",
    f"{F} status\n{F} db rollback",  # a newline separates commands too
]


@pytest.mark.parametrize("command", DENIED)
def test_denied(command):
    assert hook.decide(command)[0] == hook.DENY


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "df -h",
        "git status",
        "systemctl list-timers",
        f"{F} status && rm -rf /tmp/x",  # an allowed part beside an unknown one
        f"{F} status > ~/.claude/settings.json",  # a read that writes a file
        f"{F} dq list >> /tmp/flags.txt",
    ],
)
def test_no_answer_outside_its_commands(command):
    assert hook.decide(command)[0] is None


def test_the_answer_on_stdout_is_claude_codes_shape():
    out = io.StringIO()
    event = {"tool_name": "Bash", "tool_input": {"command": f"{F} factor purge --yes"}}
    hook.main(io.StringIO(json.dumps(event)), out)
    body = json.loads(out.getvalue())["hookSpecificOutput"]
    assert body["hookEventName"] == "PreToolUse"
    assert body["permissionDecision"] == "ask"
    assert "production data" in body["permissionDecisionReason"]


def test_other_tools_and_bad_input_get_no_answer():
    for raw in (json.dumps({"tool_name": "Read", "tool_input": {}}), "not json"):
        out = io.StringIO()
        assert hook.main(io.StringIO(raw), out) == 0 and out.getvalue() == ""


# -- the host agent's settings (etc/agent/claude-settings.json.example) ----------

SETTINGS = REPO_ROOT / "etc" / "agent" / "claude-settings.json.example"


def _rules(kind):
    rules = json.loads(SETTINGS.read_text())["permissions"][kind]
    out = []
    for rule in rules:
        m = re.fullmatch(r"Bash\((.*)\)", rule)
        if m:
            out.append(m.group(1).replace(":*", "*"))
    return out


def _matches(command, patterns):
    return [p for p in patterns if fnmatch.fnmatchcase(command, p)]


def test_settings_run_the_hook_and_nothing_shadows_its_allow():
    settings = json.loads(SETTINGS.read_text())
    (entry,) = settings["hooks"]["PreToolUse"]
    assert entry["matcher"] == "Bash"
    assert [h["command"] for h in entry["hooks"]] == [
        "/usr/local/sbin/fafnir-agent-hook"
    ]
    # an ask or deny rule wins over the hook's allow: none may match a command
    # the hook allows (a blanket ask on sudo would ask for every read)
    for command in ALLOWED:
        assert not _matches(command, _rules("ask") + _rules("deny")), command


def test_the_settings_belt_asks_only_for_what_the_hook_asks_for():
    for pattern in _rules("ask"):
        hits = [c for c in ASKED if fnmatch.fnmatchcase(c, pattern)]
        assert hits, f"no sample for the ask rule {pattern}; add one to ASKED"


def test_the_settings_deny_what_the_hook_denies():
    for command in DENIED:
        assert _matches(command, _rules("deny")), command
