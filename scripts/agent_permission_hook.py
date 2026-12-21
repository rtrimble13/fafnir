#!/usr/bin/python3 -I
"""agent_permission_hook.py -- the operations agent's PreToolUse hook: which host
commands run at once, which ask the owner first, and which never run (ADR 0010,
amendment 2026-12-21 (2); fu#60).

Installed root-owned as /usr/local/sbin/fafnir-agent-hook and named in the agent's
settings (etc/agent/claude-settings.json.example). Claude Code passes it each Bash
call as JSON on stdin; it answers with a permission decision on stdout:

    allow  reads, dry runs, routine recovery, and everything fu, norn and dismal do
           that leaves the warehouse alone
    ask    a command that changes production data in fafnir, a model publication,
           a full-history backfill, a deploy, and any fafnir command it does not know
    deny   `fafnir db rollback`, `fafnir security descope`

It decides only for the commands it recognises: the fafnir CLI (with or without
`sudo -u fafnir`), /usr/local/sbin/fafnir-host and fu-host. Anything else gets no
answer, and the session's own rules and auto mode's classifier decide as before. A
recognised command inside a pipeline or a list decides for the whole line by its
most cautious part; a command substitution or backticks around one asks.

The table of fafnir commands is FAFNIR. A test (test/scripts/test_agent_permission
_hook.py) fails when a command of the CLI is missing from it or a nightly script
runs a command the table would ask for, so a new command is classified in the pull
request that adds it.

The rule (Roger, 2026-12-21): the agent runs everything that calls fafnir, fu, norn
and dismal; commands that modify production data in fafnir ask; routine recovery
(what the nightly automations run themselves) is exempt; publishing a model
version and deploys ask; the agent never changes its own access.

Standard library only. On any error it gives no answer rather than a wrong one.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from typing import Iterable, Optional, Sequence

ALLOW, ASK, DENY = "allow", "ask", "deny"
RANK = {None: 0, ALLOW: 1, ASK: 2, DENY: 3}

FAFNIR_BINS = ("/opt/fafnir/.venv/bin/fafnir", "fafnir")
HOST_BINS = ("/usr/local/sbin/fafnir-host", "/usr/local/sbin/fu-host")
MENTION = re.compile(r"\bfafnir\b|fafnir-host|fu-host")

# Classes of fafnir command.
READ = "read"  # writes nothing in the warehouse
ROUTINE = "routine"  # writes, and is what the nightly automations run themselves
WRITE = "write"  # changes production data: asks, unless it is a --dry-run
NEVER = "never"  # denied outright

# Flags that turn a routine command into a history-sized one: asks.
ESCALATE = frozenset(
    {
        "--backfill",
        "--full",
        "--rebuild",
        "--from",
        "--since",
        "--gap-fill",
        "--prune-outside-span",
        "--from-file",
        "--as-if-fed",
        "--estimate-vintage",
        "--include-inactive",
        "--force",
    }
)

# Every command of the fafnir CLI. A tuple value is (class, condition): the
# condition names the flag that makes it that class; without the flag it is WRITE
# (security freeze and thaw are routine only as the nightly runs them, --unfed;
# `vendor link` only with --new; `adjust` only with --changed) or, for the READ
# ones, the flag makes it WRITE.
FAFNIR: dict[str, object] = {
    "actions add": WRITE,
    "actions delete": WRITE,
    "actions kind": WRITE,
    "actions list": READ,
    "actions mark-spins": WRITE,
    "actions redate": WRITE,
    "adjust": (ROUTINE, "--changed"),
    "api key create": WRITE,
    "api key list": READ,
    "api key revoke": WRITE,
    "classification map load": WRITE,
    "classification show": READ,
    "config get": READ,
    "db ensure-horizon": ROUTINE,
    "db ensure-partitions": ROUTINE,
    "db migrate": WRITE,
    "db price-span": (READ, "--repair"),
    "db refresh-marts": ROUTINE,
    "db rollback": NEVER,
    "db seed": WRITE,
    "db status": READ,
    "dq accept": WRITE,
    "dq audit list": READ,
    "dq audit verdicts": WRITE,
    "dq audit withdraw": WRITE,
    "dq audit worksheet": READ,
    "dq compare": READ,
    "dq export-labels": (
        READ,
        "--restore",
        "--restore-actions",
        "--restore-statements",
        "--drop-unverified",
    ),
    "dq label add": WRITE,
    "dq label import": WRITE,
    "dq label list": READ,
    "dq label revoke": WRITE,
    "dq list": READ,
    "dq recheck": ROUTINE,
    "dq reopen": WRITE,
    "dq resolve": WRITE,
    "dq run": ROUTINE,
    "dq sample": WRITE,
    "dq shadow-prune": WRITE,
    "factor load": ROUTINE,
    "factor nightly": ROUTINE,
    "factor promote": WRITE,
    "factor purge": WRITE,
    "factor registry sync": WRITE,
    "factor runs": READ,
    "factor status": READ,
    "factor verify": ROUTINE,
    "forecast dq": ROUTINE,
    "forecast load": ROUTINE,
    "forecast nightly": ROUTINE,
    "forecast promote": WRITE,
    "forecast purge": WRITE,
    "forecast registry sync": WRITE,
    "forecast runs": READ,
    "forecast status": READ,
    "forecast verify": ROUTINE,
    "indicators add": WRITE,
    "indicators backfill": WRITE,
    "indicators calendar": ROUTINE,
    "indicators catalogue": READ,
    "indicators composite measure": READ,
    "indicators composite rebuild": READ,
    "indicators composite update": ROUTINE,
    "indicators measure-lags": READ,
    "indicators nber-sync": WRITE,
    "indicators pilot-review": READ,
    "indicators purge": WRITE,
    "indicators reclassify": WRITE,
    "indicators replay": READ,
    "indicators report": READ,
    "indicators retire": WRITE,
    "indicators status": READ,
    "indicators sync": WRITE,
    "ingest actions": ROUTINE,
    "ingest attribute-snapshot": ROUTINE,
    "ingest classification": ROUTINE,
    "ingest delisted": ROUTINE,
    "ingest fundamentals": ROUTINE,
    "ingest indicators": ROUTINE,
    "ingest prices": ROUTINE,
    "ingest rates": ROUTINE,
    "ingest securities": ROUTINE,
    "ingest sharadar": ROUTINE,
    "ingest sharadar-actions": ROUTINE,
    "ingest sharadar-master": ROUTINE,
    "ingest sharadar-prices": ROUTINE,
    "ingest sharadar-universe": ROUTINE,
    "ingest symbol-changes": ROUTINE,
    "ingest tracked": ROUTINE,
    "override list": READ,
    "override revoke": WRITE,
    "override set-reason": WRITE,
    "prices delete": WRITE,
    "prices fund-seams": READ,
    "prices rescale": WRITE,
    "prices set": WRITE,
    "prices shift": WRITE,
    "prices unadjust-fund": WRITE,
    "regime load": ROUTINE,
    "regime nightly": ROUTINE,
    "regime status": READ,
    "security dedupe": WRITE,
    "security delist": WRITE,
    "security descope": NEVER,
    "security dismiss-rename": WRITE,
    "security freeze": (ROUTINE, "--unfed"),
    "security merge": WRITE,
    "security merge-rename": WRITE,
    "security relist": WRITE,
    "security split-history": WRITE,
    "security thaw": (ROUTINE, "--unfed"),
    "security venue-transfer": WRITE,
    "source ping": READ,
    "source probe-actions": READ,
    "source probe-fund": READ,
    "source probe-fundamentals": READ,
    "source probe-prices": READ,
    "source probe-sharadar": READ,
    "source reconcile": READ,
    "source sharadar-bulk": WRITE,
    "source sharadar-delta": ROUTINE,
    "source sharadar-prune": WRITE,
    "source vendor-gaps": READ,
    "status": READ,
    "track add": WRITE,
    "track list": READ,
    "track rm": WRITE,
    "vendor correct": WRITE,
    "vendor corrections list": READ,
    "vendor corrections revert": WRITE,
    "vendor feed": WRITE,
    "vendor link": (ROUTINE, "--new"),
    "vendor link accept": WRITE,
    "vendor link reject": WRITE,
    "vendor link show": READ,
    "vendor mint-delisted": WRITE,
    "vendor overlap": WRITE,
}

# Commands of the wrapper (fafnir-host TOOL VERB; fu-host VERB is `fu VERB`).
HOST_ASK = {
    ("fu", "backfill-history"),
    ("norn", "backfill-history"),
}
SAFE_FILTERS = frozenset(
    {
        "head",
        "tail",
        "grep",
        "egrep",
        "fgrep",
        "jq",
        "wc",
        "sort",
        "uniq",
        "cut",
        "column",
        "cat",
        "true",
        "echo",
    }
)
SEPARATORS = frozenset({";", "&&", "||", "|", "&", "|&", ";;"})
REDIRECTS = frozenset({">", ">>", "<", "&>", "&>>", ">|", ">&", "<&", "<<", "<<<"})
REDIRECT = "\0redirect"  # marks a segment that writes a file

# Programs that run another command: a fafnir command run through one of them asks.
WRAPPERS = frozenset(
    {
        "bash",
        "sh",
        "dash",
        "zsh",
        "eval",
        "exec",
        "xargs",
        "timeout",
        "nice",
        "ionice",
        "nohup",
        "setsid",
        "stdbuf",
        "watch",
        "script",
        "parallel",
        "su",
        "runuser",
        "systemd-run",
        "flock",
    }
)


def classify_fafnir(tokens: Sequence[str]) -> tuple[Optional[str], str]:
    """(decision, reason) for the fafnir CLI's arguments."""
    if "--help" in tokens or "-h" in tokens:
        return ALLOW, "help"
    words = [t for t in tokens if not t.startswith("-")]
    flags = {t.split("=", 1)[0] for t in tokens if t.startswith("--")}
    for n in (3, 2, 1):
        key = " ".join(words[:n])
        if key in FAFNIR:
            break
    else:
        return ASK, f"`fafnir {' '.join(words[:2])}` is not in the hook's table"
    entry = FAFNIR[key]
    cls, conds = (entry[0], entry[1:]) if isinstance(entry, tuple) else (entry, ())
    if cls == NEVER:
        return DENY, f"`fafnir {key}` is never the agent's"
    if cls == READ:
        if conds and flags & set(conds):
            cls = WRITE
        else:
            return ALLOW, f"`fafnir {key}` reads"
    if cls == ROUTINE:
        if conds and not flags & set(conds):
            cls = WRITE
        elif flags & ESCALATE:
            return (
                ASK,
                f"`fafnir {key}` over a history ({', '.join(sorted(flags & ESCALATE))})",
            )
        else:
            return ALLOW, f"`fafnir {key}` is routine recovery"
    if "--dry-run" in flags and "--yes" not in flags:
        return ALLOW, f"`fafnir {key} --dry-run`"
    return ASK, f"`fafnir {key}` changes production data"


def classify_host(tokens: Sequence[str], fu_host: bool) -> tuple[Optional[str], str]:
    args = list(tokens)
    if "--help" in args or "-h" in args:
        return ALLOW, "help"
    if "--show" in args:
        return ALLOW, "fafnir-host --show runs nothing"
    tool = "fu" if fu_host else (args.pop(0) if args else "")
    if tool in ("fu", "norn"):
        verb = args[0] if args else ""
        if (tool, verb) in HOST_ASK:
            return ASK, f"{tool} {verb}: a full history"
        if verb == "publish":
            if "--yes" in args:
                return ASK, f"{tool} model publish: one-way"
            return ALLOW, f"{tool} publish --dry-run"
        return ALLOW, f"{tool} {verb}: files only"
    if tool == "dismal":
        return ALLOW, "dismal reads official sources"
    if tool == "fafnir":
        return classify_fafnir(args)
    if tool == "night":
        return ALLOW, "a night's re-run is routine recovery"
    if tool == "deploy":
        return ASK, "a deploy replaces the code that writes production data"
    return ASK, f"fafnir-host {tool}: not known to the hook"


def strip_prefix(tokens: list[str]) -> list[str]:
    """Drop environment assignments, `env`, and sudo with its options."""
    i = 0
    while i < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[i]):
        i += 1
    tokens = tokens[i:]
    if tokens and tokens[0] in ("env", "/usr/bin/env"):
        tokens = tokens[1:]
        while tokens and "=" in tokens[0] and not tokens[0].startswith("-"):
            tokens = tokens[1:]
    if tokens and tokens[0] in ("sudo", "/usr/bin/sudo"):
        tokens = tokens[1:]
        while tokens and tokens[0].startswith("-"):
            opt = tokens.pop(0)
            if opt in ("-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U") and tokens:
                tokens.pop(0)
    return tokens


def segments(command: str) -> Iterable[list[str]]:
    """The simple commands of a line, split at ; & | && || and newlines.

    A redirection to /dev/null or to another descriptor is dropped; one to a file
    ends the segment with REDIRECT, so that the line is not allowed by this hook
    (a fafnir read must not become a way to write a file the agent may not edit).
    """
    command = command.replace("\\\n", " ")
    lex = shlex.shlex(command, posix=True, punctuation_chars=";&|<>\n")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = ""
    seg: list[str] = []
    tokens = iter(lex)
    for tok in tokens:
        if tok in SEPARATORS or not tok.strip("\n"):
            if seg:
                yield seg
            seg = []
        elif tok in REDIRECTS:
            target = next(tokens, "")
            if tok.endswith("&") or target in ("/dev/null", "-") or target.isdigit():
                if seg and seg[-1].isdigit():
                    seg.pop()  # the descriptor of 2>&1, 2>/dev/null
                continue
            seg.append(REDIRECT)
        else:
            seg.append(tok)
    if seg:
        yield seg


def classify_segment(tokens: list[str]) -> tuple[Optional[str], str]:
    tokens = strip_prefix(list(tokens))
    if not tokens:
        return None, ""
    if REDIRECT in tokens:
        return None, ""
    prog, rest = tokens[0], tokens[1:]
    if prog in FAFNIR_BINS:
        return classify_fafnir(rest)
    if prog in HOST_BINS:
        return classify_host(rest, fu_host=prog.endswith("/fu-host"))
    if os.path.basename(prog) in ("fafnir-host", "fu-host"):
        return ASK, "call fafnir-host by its absolute path"
    if os.path.basename(prog) in WRAPPERS and any(MENTION.search(t) for t in rest):
        return ASK, f"a fafnir command run through {os.path.basename(prog)}"
    if prog in SAFE_FILTERS:
        return ALLOW, ""
    return None, ""


def decide(command: str) -> tuple[Optional[str], str]:
    if not MENTION.search(command):
        return None, ""
    if "$(" in command or "`" in command or "<(" in command:
        return ASK, "a fafnir command inside a substitution"
    try:
        parts = [classify_segment(s) for s in segments(command)]
    except ValueError:
        return ASK, "a fafnir command the hook could not parse"
    ours = [p for p in parts if p[0] is not None and p[1]]
    if not ours:
        return None, ""
    worst = max(parts, key=lambda p: RANK[p[0]])
    if worst[0] == ALLOW and any(p[0] is None for p in parts):
        # an allowed fafnir command beside something the hook does not know:
        # the session's own rules decide the line
        return None, ""
    return worst[0], worst[1] or next(p[1] for p in ours)


def respond(decision: str, reason: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": f"fafnir-agent-hook: {reason}",
        }
    }


def main(stdin=sys.stdin, stdout=sys.stdout) -> int:
    try:
        event = json.load(stdin)
        if event.get("tool_name") != "Bash":
            return 0
        decision, reason = decide(event.get("tool_input", {}).get("command", ""))
    except Exception:  # noqa: BLE001 -- no answer is safer than a wrong one
        return 0
    if decision is not None:
        json.dump(respond(decision, reason), stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
