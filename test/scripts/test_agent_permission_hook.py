"""
`scripts/agent_permission_hook.py`, the operations agent's PreToolUse hook (ADR
0010, amendments 2026-12-21 (2) and (3); fu#60): reads, dry runs and routine
recovery run at once; any other change to production data gets no answer, because
the owner's approval of the plan it carries out is the authorization and auto mode
judges the command against that plan; the one-way steps (a migration, a purge, a
deploy) and a vendor link's decision ask; `db rollback` and `security descope`
never run.

What can silently go wrong is a command that writes being let through, or a one-way
step reaching no prompt because of how it was written. So the tests hold the table
to the CLI (every fafnir command is classified, and every command the nightly
scripts run is one the hook allows), and hold the one-way steps to a prompt however
they are run: redirected to a file, under `nice` or `timeout`, in `bash -c`, or
from a script.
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
    # fu's regime model: drafts, research runs, a bounded backfill, the review
    f"{H} fu regime new --version 1 --out us_cycle_v1-1.json",
    f"{H} fu regime compute --model-file us_cycle_v1-1.json --as-of 2026-12-01",
    f"{H} fu regime backfill --model-file us_cycle_v1-1.json --from 2025-01-02 --to 2026-12-01",
    f"{H} fu regime evaluate --model-file us_cycle_v1-1.json --out review1",
    f"{H} fu regime publish us_cycle_v1-1.json --dry-run",
    "/usr/local/sbin/fu-host regime publish us_cycle_v1-1.json --dry-run",
    f"{F} factor promote --help",
    f"{F} status 2>&1 | head -40",
    f"{F} dq list 2>/dev/null | jq .",
    f"{F} factor status \\\n    --json",
    f"{F} dq list --note 'two\nlines'",
]


@pytest.mark.parametrize("command", ALLOWED)
def test_allowed(command):
    assert hook.decide(command)[0] == hook.ALLOW, hook.decide(command)


# Changes to production data that an approved plan authorizes: the hook gives no
# answer, so it adds no prompt, and auto mode judges each against the plan.
PLAN = [
    f"{F} dq resolve --check gap --symbol AAPL --note x --yes",
    f"{F} factor promote --model us_equity_v1 --version 3 --yes",
    f"{F} factor registry sync models/x.registry.json",
    f"{F} prices set --security-id 1 --date 2025-01-02 --close 1 --yes",
    f"{F} security merge --from 1 --into 2 --yes",
    f"{F} security thaw --yes",  # not the nightly's --unfed form
    f"{F} vendor link --vendor sharadar --symbols AAPL",
    f"{F} db price-span --repair",
    f"{F} ingest prices --from 1999-01-04",  # a history, not recovery
    f"{F} ingest fundamentals --backfill",
    f"{F} ingest fundamentals --zero-shares --yes",  # a repair (#491)
    f"{F} indicators backfill --series PAYEMS",
    f"{F} track add NVDA",
    f"{F} dq resolve --dry-run --yes",
    f"{H} fu backfill-history --model-file us_equity_v1@3 --from 1999-01-04 --to 2026-12-18",
    f"{H} fu backfill-history --recompute --model-file m@3 --from 2003-01-02 --to D",
    f"{H} norn backfill-history --model us_vol_v1@2 --from 2000-01 --to 2026-11",
    "/usr/local/sbin/fu-host backfill-history --model-file m@3 --from D --to D",
    f"{H} norn publish us_vol_v1-2.json --yes",
    "/usr/local/sbin/fu-host publish us_equity_v1-4.json --yes",
    # a regime history and a regime publication are the owner's, as a factor one's
    f"{H} fu regime backfill-history --model-file f.json --from 1970-01-02 --to 2026-12-01",
    f"{H} fu regime publish us_cycle_v1-1.json --yes",
    "/usr/local/sbin/fu-host regime publish us_cycle_v1-1.json --yes",
    "/usr/local/sbin/fu-host regime backfill-history --model-file f.json --from D --to D",
    f"{F} forecast promote --model us_vol_v1 --version 2 --yes",
    f"{H} fafnir dq resolve --check gap --yes",
    f"{F} status && {F} factor promote --model m --version 2 --yes",
    # the shapes the skills prescribe: a mutation's output goes to a file (dba
    # rule 11), long ones run under nice, a plan's steps run from a script
    f"{F} actions delete 4454090 -m x --by claude --yes > R1.yes.txt 2>&1",
    f"{F} dq recheck --check gap --yes > r.txt 2>&1",
    f"nice -n 10 {F} vendor correct --symbols ROK --yes > vc.txt 2>&1",
    f"timeout 3600 {F} dq accept 1 2 --by claude --note x --yes >> log.txt",
    f"bash -c '{F} dq accept 1 --by claude --note x --yes > a.txt'",
]


@pytest.mark.parametrize("command", PLAN)
def test_a_plans_writes_get_no_prompt_from_the_hook(command):
    assert hook.decide(command)[0] is None, hook.decide(command)


ASKED = [
    f"{F} factor purge --model us_equity_v1 --version 1 --yes",
    f"{F} db migrate",
    f"{F} nonsense verb",  # unknown: asks
    f"{H} deploy fu v0.27.0",
    f"{F} forecast purge --model us_vol_v1 --version 1 --yes",
    f"{F} indicators purge --series OLD --yes",
    f"{F} vendor link accept FOO 123 --by claude --yes",
    f"{F} vendor link reject FOO 123 --by claude --yes",
    f"{H} something-new",
    f"echo $({F} factor purge --model m --version 1 --yes)",
    "fafnir-host night factors",  # not by its absolute path
    f"echo 1 | xargs {F} dq resolve --check gap --yes",
    f"bash -c '{F} factor purge --model m --version 1 --yes'",
    # a one-way step asks however it is written
    f"{F} db migrate > migrate.txt 2>&1",
    f"nice -n 10 {F} db migrate",
    f"timeout -s INT 600 {F} factor purge --model m --version 1 --yes > p.txt",
    f"nohup {H} deploy fafnir v3.76.0 > d.txt 2>&1",
    f"{F} vendor link accept FOO 123 --by claude --yes > link.txt 2>&1",
]


@pytest.mark.parametrize("command", ASKED)
def test_asks(command):
    assert hook.decide(command)[0] == hook.ASK, hook.decide(command)


DENIED = [
    f"{F} db rollback --steps 1",
    f"{F} security descope --kind fund --yes",
    f"{F} status; {F} db rollback",
    f"{F} status\n{F} db rollback",  # a newline separates commands too
    f"{F} db rollback > rb.txt 2>&1",
    f"nice {F} security descope --kind fund --yes",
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
    assert "one-way" in body["permissionDecisionReason"]


# -- scripts: a plan's steps are often a script the line runs -----------------------


def _script(tmp_path, name, body):
    path = tmp_path / name
    path.write_text("#!/bin/bash\nset -euo pipefail\n" + body)
    path.chmod(0o755)
    return path


def test_a_script_of_writes_adds_no_prompt(tmp_path):
    _script(
        tmp_path,
        "go.sh",
        f'F="{F}"\nFLAG=--dry-run; [ "${{1:-}}" = yes ] && FLAG=--yes\n'
        f"$F actions delete 1 -m x --by claude $FLAG > R1.$1.txt 2>&1\n"
        f"{F} dq recheck --check gap --yes > r.txt 2>&1\n",
    )
    for command in (
        f"cd {tmp_path} && ./go.sh yes",
        f"{tmp_path}/go.sh yes > out.txt 2>&1",
        f"bash {tmp_path}/go.sh yes",
    ):
        assert hook.decide(command, cwd="/")[0] is None, command
    # the session's working directory, as Claude Code passes it
    assert hook.decide("./go.sh yes", cwd=str(tmp_path))[0] is None


@pytest.mark.parametrize(
    "line",
    [
        f"{F} db migrate",
        f"nice {F} factor purge --model m --version 1 --yes > p.txt",
        f"{H} deploy fu v0.28.0",
        f"{F} vendor link accept FOO 1 --by claude --yes",
        # through a variable the hook cannot resolve: the words still ask
        'F="sudo -u fafnir /opt/fafnir/.venv/bin/fafnir"\n$F db migrate',
        "X=forecast\n$F $X purge --model m --version 1 --yes  # fafnir",
    ],
)
def test_a_script_with_a_one_way_step_asks(tmp_path, line):
    _script(tmp_path, "go.sh", f"{F} status\n{line}\n")
    assert hook.decide(f"cd {tmp_path} && ./go.sh yes", cwd="/")[0] == hook.ASK


def test_a_script_with_a_denied_step_asks_and_names_it(tmp_path):
    _script(tmp_path, "go.sh", f"{F} db rollback --steps 1\n")
    decision, reason = hook.decide(f"bash {tmp_path}/go.sh", cwd="/")
    assert decision == hook.ASK and "rollback" in reason


def test_scripts_without_fafnir_and_programs_get_no_answer(tmp_path):
    _script(tmp_path, "build.sh", "make -j1\n")
    assert hook.decide(f"{tmp_path}/build.sh", cwd="/")[0] is None
    assert hook.decide("/usr/bin/python3 -c 'print(1)'", cwd="/")[0] is None
    assert hook.decide("./missing.sh yes", cwd=str(tmp_path))[0] is None


def test_a_substitution_without_fafnir_does_not_ask():
    assert hook.decide(f"{F} dq list --since $(date +%F)")[0] == hook.ALLOW
    line = f"{F} dq accept $(cat ids.txt) --by claude --note x --yes > a.txt"
    assert hook.decide(line)[0] is None
    assert hook.decide(f"{F} db migrate --to $(cat v)")[0] == hook.ASK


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
