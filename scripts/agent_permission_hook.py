#!/usr/bin/python3 -I
"""agent_permission_hook.py -- the operations agent's PreToolUse hook: which host
commands run at once, which ask the owner first, and which never run (ADR 0010,
amendments 2026-12-21 (2) and (3); fu#60).

Installed root-owned as /usr/local/sbin/fafnir-agent-hook and named in the agent's
settings (etc/agent/claude-settings.json.example). Claude Code passes it each Bash
call as JSON on stdin; it answers with a permission decision on stdout:

    allow  reads, dry runs, routine recovery, and everything fu, norn and dismal do
           that leaves the warehouse alone
    (none) any other change to production data: a write, a history-sized routine
           command, a model publication or promotion, a full-history backfill. The
           owner's approval of the plan it carries out is the authorization, and
           auto mode's classifier judges each command against that plan, so the
           hook adds no prompt of its own (amendment (3))
    ask    the one-way steps: `fafnir db migrate`, the three purges, a deploy; a
           vendor link's accept or reject, which the owner decides link by link;
           and any fafnir command it does not know
    deny   `fafnir db rollback`, `fafnir security descope`

It decides only for the commands it recognises: the fafnir CLI (with or without
`sudo -u fafnir`), /usr/local/sbin/fafnir-host and fu-host, seen through `nice`,
`ionice`, `nohup`, `setsid`, `stdbuf`, `timeout` and `time`, inside `bash -c`, and
in a shell script the line runs (scanned for the steps that ask or are denied).
Anything else gets no answer, and the session's own rules and auto mode's classifier
decide as before. A recognised command inside a pipeline or a list decides for the
whole line by its most cautious part; a substitution that holds a fafnir command
asks. A command whose output goes to a file is judged as the command: a read so
redirected gets no answer (a read must not become a way to write a file), a step
that asks or is denied still does.

The table of fafnir commands is FAFNIR. A test (test/scripts/test_agent_permission
_hook.py) fails when a command of the CLI is missing from it or a nightly script
runs a command the table would ask for, so a new command is classified in the pull
request that adds it.

The rule (Roger, 2026-12-21): the agent runs everything that calls fafnir, fu, norn
and dismal; once the owner approves a plan of action, the agent executes the commands
that carry it out without asking command by command; the one-way steps (a
migration, a purge, a deploy) still ask; the agent never changes its own access.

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
WRITE = "write"  # changes production data: no answer (the approved plan and auto
# mode decide), or allowed as a --dry-run
ONE_WAY = "one-way"  # cannot be undone without a backup: asks, unless a --dry-run
PER_ITEM = "per-item"  # the owner decides each one (a vendor link): asks
NEVER = "never"  # denied outright

# Flags that turn a routine command into a history-sized one: a write.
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
        "--zero-shares",  # a repair of stored share counts (#491)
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
    "db migrate": ONE_WAY,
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
    "dq export-calibration": READ,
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
    "factor purge": ONE_WAY,
    "factor registry sync": WRITE,
    "factor runs": READ,
    "factor status": READ,
    "factor verify": ROUTINE,
    "forecast dq": ROUTINE,
    "forecast load": ROUTINE,
    "forecast nightly": ROUTINE,
    "forecast promote": WRITE,
    "forecast purge": ONE_WAY,
    "forecast registry sync": WRITE,
    "forecast runs": READ,
    "forecast status": READ,
    "forecast verify": ROUTINE,
    "fund add": WRITE,
    "fund delete-mix": WRITE,
    "fund list": READ,
    "fund mix": WRITE,
    "fund prices": WRITE,
    "fund remove": WRITE,
    "holdings funds add": WRITE,
    "holdings funds list": READ,
    "holdings funds remove": WRITE,
    "holdings show": READ,
    "holdings trial": READ,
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
    "indicators purge": ONE_WAY,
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
    # Not in the nightly, and a quarter past the first waits for the owner's review
    # of the trial (ADR 0045 §8).
    "ingest holdings": WRITE,
    "ingest indicators": ROUTINE,
    "ingest prices": ROUTINE,
    "ingest rates": ROUTINE,
    "ingest securities": ROUTINE,
    "ingest sharadar": ROUTINE,
    "ingest short-interest": ROUTINE,
    "ingest sharadar-actions": ROUTINE,
    "ingest sharadar-master": ROUTINE,
    "ingest sharadar-prices": ROUTINE,
    "ingest sharadar-universe": ROUTINE,
    "ingest symbol-changes": ROUTINE,
    "ingest tips": ROUTINE,
    "ingest tips-estimates": ROUTINE,
    "ingest tips-prices": ROUTINE,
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
    "security set-cik": WRITE,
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
    "vendor link accept": PER_ITEM,
    "vendor link reject": PER_ITEM,
    "vendor link show": READ,
    "vendor mint-delisted": WRITE,
    "vendor overlap": WRITE,
}

# Commands of the wrapper (fafnir-host TOOL VERB; fu-host VERB is `fu VERB`) that
# change production data or take the host for hours: no answer, as a fafnir write.
HOST_WRITE = {
    ("fu", "backfill-history"),
    ("norn", "backfill-history"),
    ("fu regime", "backfill-history"),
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

# Programs that run another command the hook cannot see: a fafnir command run
# through one of them asks.
WRAPPERS = frozenset(
    {
        "eval",
        "exec",
        "xargs",
        "watch",
        "script",
        "parallel",
        "su",
        "runuser",
        "systemd-run",
        "flock",
    }
)
# Programs that run the rest of the line as it stands: judged as that command. The
# value is the options that take an argument; `timeout` also takes a duration.
RUNNERS = {
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata"},
    "nohup": set(),
    "setsid": set(),
    "stdbuf": {"-i", "-o", "-e"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "time": {"-f", "-o", "--format", "--output"},
}
SHELLS = frozenset({"bash", "sh", "dash", "zsh"})
# In a script the hook cannot parse line by line (a function, a variable it cannot
# resolve), these words ask: the one-way steps and the denied ones.
SCRIPT_ASK = re.compile(
    r"\bdb\s+(migrate|rollback)\b|\b(factor|forecast|indicators)\s+purge\b"
    r"|\bsecurity\s+descope\b|\bdeploy\s+(fafnir|fu|norn|dismal)\b|reset_data\.sh"
)
SCRIPT_MAX_BYTES = 1 << 20
MAX_DEPTH = 3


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
            # a history, not recovery: a write, which the approved plan authorizes
            return None, ""
        else:
            return ALLOW, f"`fafnir {key}` is routine recovery"
    if "--dry-run" in flags and "--yes" not in flags:
        return ALLOW, f"`fafnir {key} --dry-run`"
    if cls == ONE_WAY:
        return ASK, f"`fafnir {key}` is one-way: it asks even inside an approved plan"
    if cls == PER_ITEM:
        return ASK, f"`fafnir {key}`: the owner decides each link (dba rule 12)"
    # a change to production data: the owner's approval of the plan is the
    # authorization, and auto mode judges the command against it (amendment (3))
    return None, ""


def classify_host(tokens: Sequence[str], fu_host: bool) -> tuple[Optional[str], str]:
    args = list(tokens)
    if "--help" in args or "-h" in args:
        return ALLOW, "help"
    if "--show" in args:
        return ALLOW, "fafnir-host --show runs nothing"
    tool = "fu" if fu_host else (args.pop(0) if args else "")
    if tool in ("fu", "norn"):
        verb = args[0] if args else ""
        if tool == "fu" and verb == "regime":
            # fu regime VERB: the same rules one level down (a regime history and
            # a publication are the owner's, as for the factor models)
            args = args[1:]
            verb = args[0] if args else ""
            tool = "fu regime"
        if (tool, verb) in HOST_WRITE:
            return None, ""  # a full history: the approved plan authorizes it
        if verb == "publish":
            if "--yes" in args:
                return None, ""  # a publication: the approved plan authorizes it
            return ALLOW, f"{tool} publish --dry-run"
        return ALLOW, f"{tool} {verb}: files only"
    if tool == "dismal":
        return ALLOW, "dismal reads official sources"
    if tool == "fafnir":
        return classify_fafnir(args)
    if tool == "night":
        return ALLOW, "a night's re-run is routine recovery"
    if tool == "deploy":
        return ASK, "a deploy replaces the code that writes production data: it asks"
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


def strip_runners(tokens: list[str]) -> list[str]:
    """Drop `nice`, `timeout`, `time` and the like with their options, and any
    environment or sudo prefix after them: what is left is the command they run."""
    while tokens:
        name = os.path.basename(tokens[0])
        if name not in RUNNERS:
            return tokens
        takes = RUNNERS[name]
        tokens = tokens[1:]
        while tokens and tokens[0].startswith("-") and tokens[0] != "--":
            opt = tokens.pop(0)
            if opt.split("=", 1)[0] in takes and "=" not in opt and tokens:
                tokens.pop(0)
        if tokens and tokens[0] == "--":
            tokens.pop(0)
        if name == "timeout" and tokens:
            tokens.pop(0)  # the duration
        tokens = strip_prefix(tokens)
    return tokens


def _script_path(prog: str, rest: list[str], cwd: str) -> Optional[str]:
    """The file a segment runs as a shell script, if it is one."""
    if os.path.basename(prog) in SHELLS:
        args = [t for t in rest if not t.startswith("-")]
        path = args[0] if args else None
    elif "/" in prog:
        path = prog
    else:
        return None
    if path is None:
        return None
    path = os.path.expanduser(path)
    return path if os.path.isabs(path) else os.path.join(cwd, path)


def classify_script(
    path: str, depth: int, via_shell: bool = False
) -> tuple[Optional[str], str]:
    """A shell script the line runs: its lines are judged as commands where the hook
    can parse them (simple VAR=value assignments resolved), and any one-way or denied
    step named in it asks. Nothing else in it adds a prompt."""
    try:
        with open(path, "rb") as fh:
            text = fh.read(SCRIPT_MAX_BYTES + 1)
    except OSError:
        return None, ""
    if b"\0" in text[:4096]:
        return None, ""  # a program, not a script
    if not (via_shell or path.endswith(".sh") or text.startswith(b"#!")):
        return None, ""
    if len(text) > SCRIPT_MAX_BYTES:
        return ASK, f"a script too large to read ({path})"
    text = text.decode("utf-8", "replace")
    if not MENTION.search(text):
        return None, ""
    names: dict[str, str] = {}
    for m in re.finditer(
        r"^\s*(?:export\s+)?([A-Za-z_]\w*)=([^\s;$`'\"]+)\s*$", text, re.M
    ):
        names[m.group(1)] = m.group(2)

    def resolve(line: str) -> str:
        return re.sub(
            r"\$\{?([A-Za-z_]\w*)\}?", lambda m: names.get(m.group(1), m.group(0)), line
        )

    worst: tuple[Optional[str], str] = (None, "")
    for raw in text.replace("\\\n", " ").splitlines():
        line = resolve(raw.strip())
        if not line or line.startswith("#") or "$" in line or "`" in line:
            continue
        decision, reason = decide(line, depth + 1, os.path.dirname(path))
        if decision in (ASK, DENY) and RANK[decision] > RANK[worst[0]]:
            worst = (ASK, f"{path}: {reason}")
    if worst[0] is None and SCRIPT_ASK.search(resolve(text)):
        worst = (ASK, f"{path} names a one-way or denied step")
    return worst


def classify_segment(
    tokens: list[str], depth: int = 0, cwd: str = "."
) -> tuple[Optional[str], str]:
    redirected = REDIRECT in tokens
    tokens = strip_runners(strip_prefix([t for t in tokens if t != REDIRECT]))
    if not tokens:
        return None, ""
    decision, reason = _classify_tokens(tokens, depth, cwd)
    if redirected and decision == ALLOW:
        # a read that writes a file: the settings and auto mode decide the file
        return None, ""
    return decision, reason


def _classify_tokens(
    tokens: list[str], depth: int, cwd: str
) -> tuple[Optional[str], str]:
    prog, rest = tokens[0], tokens[1:]
    if prog in FAFNIR_BINS:
        return classify_fafnir(rest)
    if prog in HOST_BINS:
        return classify_host(rest, fu_host=prog.endswith("/fu-host"))
    if os.path.basename(prog) in ("fafnir-host", "fu-host"):
        return ASK, "call fafnir-host by its absolute path"
    if os.path.basename(prog) in SHELLS and "-c" in rest:
        i = rest.index("-c")
        if i + 1 < len(rest):
            return decide(rest[i + 1], depth + 1, cwd)
        return None, ""
    if os.path.basename(prog) in WRAPPERS and any(MENTION.search(t) for t in rest):
        return ASK, f"a fafnir command run through {os.path.basename(prog)}"
    script = _script_path(prog, rest, cwd)
    if script is not None and depth < MAX_DEPTH:
        return classify_script(
            script, depth, via_shell=os.path.basename(prog) in SHELLS
        )
    if prog in SAFE_FILTERS:
        return ALLOW, ""
    return None, ""


def _without_plain_substitutions(command: str) -> Optional[str]:
    """The line with each $(...) or `...` that holds no fafnir command replaced by a
    word; None when a substitution holds one, or one cannot be read."""
    out = command
    for pattern in (r"\$\(([^()]*)\)", r"`([^`]*)`", r"<\(([^()]*)\)"):
        while True:
            m = re.search(pattern, out)
            if not m:
                break
            if MENTION.search(m.group(1)):
                return None
            out = out[: m.start()] + "SUBST" + out[m.end() :]
    if "$(" in out or "`" in out or "<(" in out:
        return None
    return out


def _classify_line(command: str, depth: int, cwd: str) -> list:
    """Each segment's answer, following `cd DIR` for the scripts after it."""
    parts = []
    for seg in segments(command):
        bare = strip_prefix([t for t in seg if t != REDIRECT])
        if bare and bare[0] in ("cd", "pushd"):
            target = os.path.expanduser(bare[1] if len(bare) > 1 else "~")
            cwd = target if os.path.isabs(target) else os.path.join(cwd, target)
            continue
        parts.append(classify_segment(seg, depth, cwd))
    return parts or [(None, "")]


def decide(command: str, depth: int = 0, cwd: str = ".") -> tuple[Optional[str], str]:
    if depth > MAX_DEPTH:
        return ASK, "commands nested too deep to read"
    if not MENTION.search(command):
        # no fafnir command on the line itself; only a script it runs can hold one
        if "/" not in command and not any(f"{sh} " in command for sh in SHELLS):
            return None, ""
        try:
            parts = _classify_line(command, depth, cwd)
        except ValueError:
            return None, ""
        worst = max(parts, key=lambda p: RANK[p[0]])
        return worst if worst[0] in (ASK, DENY) else (None, "")
    plain = _without_plain_substitutions(command)
    if plain is None:
        return ASK, "a fafnir command inside a substitution"
    command = plain
    try:
        parts = _classify_line(command, depth, cwd)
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
        decision, reason = decide(
            event.get("tool_input", {}).get("command", ""),
            cwd=event.get("cwd") or os.getcwd(),
        )
    except Exception:  # noqa: BLE001 -- no answer is safer than a wrong one
        return 0
    if decision is not None:
        json.dump(respond(decision, reason), stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
