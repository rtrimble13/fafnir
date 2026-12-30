#!/usr/bin/python3 -I
"""agent_host.py -- the way the operations agent runs fu, norn, dismal, keyed fafnir
commands, a night's re-run and a deploy on the host (fu#60; ADR 0010, amendments
2026-12-21).

Installed root-owned as /usr/local/sbin/fafnir-host, and as a second copy named
/usr/local/sbin/fu-host (which means `fafnir-host fu`), outside /opt/fafnir so that
no deploy changes it, and granted to the agent by one sudoers line per name
(etc/agent/sudoers.example). It runs a fixed set of commands as the `fafnir` OS user
with fixed paths, the backfill lock and a memory cap, supplies the DSNs and the API
keys from /etc/fafnir/fafnir.env without showing them, and refuses everything else.

    fafnir-host fu VERB ...       compute | backfill | backfill-history | diagnose |
                                  stage-model | publish | export   (as fu-host VERB)
    fafnir-host fu regime VERB .. new | compute | backfill | backfill-history |
                                  evaluate | publish: fu's regime model (fu ADR 0012)
    fafnir-host norn VERB ...     the same verbs for norn, and score
    fafnir-host dismal ARGS ...   dismal fred|bls|bea ..., with the keys
    fafnir-host fafnir ARGS ...   the fafnir CLI with the env file (vendor keys)
    fafnir-host night UNIT        start fafnir-UNIT.service (daily, factors,
                                  forecasts, regime, dq): a night's re-run
    fafnir-host deploy TOOL vX.Y.Z  install a released tag of fu, norn, dismal or fafnir
    fafnir-host --show ...        print what would run; run nothing

Which of these ask the owner first is not this script's business: the agent's
permission hook (scripts/agent_permission_hook.py) and settings decide that. This
script holds the mechanical half: which programs, which paths, how long a range,
when, under which lock and memory cap, and never a secret on the agent's screen.

The agent calls it by its absolute path, without sudo; it runs itself again through
`sudo -n` (its sudoers line), so the agent's permission rules see the verb.

Standard library only; `python3 -I` so nothing on the caller's path or in the
current directory is imported. Exit codes: the program's own (systemd-run --wait
passes them through); 2 a refused or malformed request; 75 the backfill lock is
held, a unit is running, or the clock is in the nightly window (try later).
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

CONFIG_PATH = Path("/etc/fafnir/fafnir-host.toml")
LEGACY_CONFIG_PATH = Path("/etc/fafnir/fu-host.toml")
INSTALLED = {
    "/usr/local/sbin/fafnir-host": None,
    "/usr/local/sbin/fu-host": "fu",
}

DEFAULTS = {
    # fu
    "fu_bin": "/opt/fu/.venv/bin/fu",
    "fu_home": "/opt/fu",
    "fu_models_dir": "/opt/fu/models",
    "sic_map": "/opt/fu/maps/siccodes49.txt",
    "industry_map": "/opt/fu/maps/industry_map.csv",
    "state_dir": "/mnt/fafnir-data/fu-state",
    "artifact_dir": "/mnt/fafnir-data/factor-artifacts",
    "dsn": "host=/var/run/postgresql dbname=fafnir user=fu_app",
    # fu's regime model: [regime] artifact_dir in fafnir's rc, which the operator
    # creates (it is not made here: the agent's read ACL is set with it)
    "regime_artifact_dir": "/mnt/fafnir-data/regime-artifacts",
    # norn
    "norn_bin": "/opt/norn/.venv/bin/norn",
    "norn_home": "/opt/norn",
    "norn_models_dir": "/opt/norn/models",
    "norn_state_dir": "/mnt/fafnir-data/norn-state",
    "norn_artifact_dir": "/mnt/fafnir-data/forecast-artifacts",
    "norn_dsn": "host=/var/run/postgresql dbname=fafnir user=norn_app",
    "norn_max_workers": 4,
    # fafnir and dismal
    "fafnir_bin": "/opt/fafnir/.venv/bin/fafnir",
    "fafnir_home": "/opt/fafnir",
    "dismal_bin": "/opt/dismal/.venv/bin/dismal",
    "dismal_home": "/opt/dismal",
    # shared
    "env_file": "/etc/fafnir/fafnir.env",
    "lock_file": "/var/log/fafnir/backfill.lock",
    "log_file": "/var/log/fafnir/fafnir-host.log",
    "user": "fafnir",
    "group": "fafnir",
    "memory_max": "4G",
    "max_calendar_years": 2,
    "timezone": "America/New_York",
}

EXIT_REFUSED = 2
EXIT_TEMPFAIL = 75

BUILTIN_MODEL = re.compile(r"^[a-z][a-z0-9_]*@[0-9]+$")
MODEL_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.json$")
RUN_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MONTH = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])$")
TAG = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")
REGISTRY_SUFFIX = ".registry.json"
LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MODEL_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
SET_PAIR = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*=[^\s]+$")
NBER = ("USREC", "USRECM")

UNITS = ("daily", "factors", "forecasts", "regime", "dq")
DEPLOYABLE = ("fu", "norn", "dismal", "fafnir")
DISMAL_SOURCES = ("fred", "bls", "bea", "version")
DISMAL_REFUSED = ("config", "doctor", "cache")
# fafnir commands this wrapper never runs, whatever the permission settings say:
# they are denied to the agent outright (ADR 0010, amendment 2026-12-21 (2)).
FAFNIR_REFUSED = (("db", "rollback"), ("security", "descope"), ("config",))

# Start windows, local time in `timezone`, as (from, to) minutes after midnight.
# The nightly and its DQ run hold 22:00-01:00 and the dump and offsite copy
# 03:45-05:30 (doc/operations.md, "A backfill of a date range"). A bounded run must
# not start in the hour before either; a full history (about 7 hours) starts
# between 05:30 and 14:30 so that it ends before 22:00.
BOUNDED_BLOCKED = ((21 * 60, 24 * 60), (0, 60), (2 * 60 + 45, 5 * 60 + 30))
HISTORY_ALLOWED = (5 * 60 + 30, 14 * 60 + 30)


class Refused(Exception):
    """A request this wrapper will not run; the message says why."""

    exit_code = EXIT_REFUSED


class TryLater(Refused):
    exit_code = EXIT_TEMPFAIL


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def trusted(path: Path) -> bool:
    """A file root owns and nobody else can write: the only configuration this
    script will read, since it runs as root on the agent's behalf."""
    st = path.stat()
    return st.st_uid == 0 and not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def load_config(path: Path) -> dict:
    cfg = dict(DEFAULTS)
    for p in (LEGACY_CONFIG_PATH, path) if path == CONFIG_PATH else (path,):
        if not p.exists():
            continue
        if not trusted(p):
            raise Refused(f"{p} must be owned by root and writable by nobody else")
        with p.open("rb") as fh:
            data = tomllib.load(fh)
        unknown = sorted(set(data) - set(DEFAULTS))
        if unknown:
            raise Refused(f"{p}: unknown setting(s) {', '.join(unknown)}")
        cfg.update(data)
    return cfg


def read_env_value(path: Path, key: str) -> Optional[str]:
    """``KEY=value`` from a shell environment file, without running it. Quotes
    around the whole value are removed; anything else is taken as written."""
    if not path.exists():
        return None
    for line in path.read_text().splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if not line.startswith(key + "="):
            continue
        value = line[len(key) + 1 :].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        return value
    return None


# ---------------------------------------------------------------------------
# The two model tools, fu and norn
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Tool:
    name: str
    bin_key: str
    models_key: str
    artifact_key: str
    state_key: str
    dsn_key: str  # the setting
    dsn_env: str  # the variable in the env file, which wins

    def dsn(self, cfg: dict) -> str:
        return read_env_value(Path(cfg["env_file"]), self.dsn_env) or cfg[self.dsn_key]

    def models_dir(self, cfg: dict) -> Path:
        return Path(cfg[self.artifact_key]) / "models"


FU = Tool(
    "fu", "fu_bin", "fu_models_dir", "artifact_dir", "state_dir", "dsn", "FAFNIR_FU_DSN"
)
NORN = Tool(
    "norn",
    "norn_bin",
    "norn_models_dir",
    "norn_artifact_dir",
    "norn_state_dir",
    "norn_dsn",
    "FAFNIR_NORN_DSN",
)
TOOLS = {"fu": FU, "norn": NORN}


def dsn(cfg: dict) -> str:  # fu's, kept for the callers of fu-host's first release
    return FU.dsn(cfg)


# ---------------------------------------------------------------------------
# Checks on the request
# ---------------------------------------------------------------------------
def parse_date(text: str) -> dt.date:
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise Refused(f"{text!r} is not a date (YYYY-MM-DD)") from None


def check_range(date_from: str, date_to: str, max_years: Optional[int]) -> None:
    a, b = parse_date(date_from), parse_date(date_to)
    if b < a:
        raise Refused(f"--to {b} is before --from {a}")
    if max_years is not None and b.year - a.year + 1 > max_years:
        raise Refused(
            f"{a} to {b} covers {b.year - a.year + 1} calendar years; at most "
            f"{max_years} without the owner's approval (backfill-history)"
        )


def check_clock(now: dt.datetime, history: bool) -> None:
    minute = now.hour * 60 + now.minute
    stamp = now.strftime("%H:%M %Z")
    if history:
        lo, hi = HISTORY_ALLOWED
        if not lo <= minute < hi:
            raise TryLater(
                f"it is {stamp}: a full-history backfill starts between 05:30 and "
                "14:30 ET, so that it ends before the nightly"
            )
        return
    for lo, hi in BOUNDED_BLOCKED:
        if lo <= minute < hi:
            raise TryLater(
                f"it is {stamp}: no run starts from 21:00 to 01:00 or from 02:45 to "
                "05:30 ET (the nightly, the DQ run, the dump and the offsite copy)"
            )


def inside(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=True).relative_to(root.resolve(strict=True))
        return True
    except (ValueError, FileNotFoundError):
        return False


def model_file(cfg: dict, name: str, tool: Tool = FU) -> Path:
    """A file in <artifact_dir>/models/, by its bare name, and nothing else."""
    models = tool.models_dir(cfg)
    if not MODEL_FILE.match(name) or name.endswith(REGISTRY_SUFFIX):
        raise Refused(
            f"{name!r}: give a model file's name in {models}/ (no path), "
            "or a built-in version such as us_equity_v1@1"
        )
    path = models / name
    if not path.is_file() or path.is_symlink() or not inside(path, models):
        raise Refused(
            f"{path} is not a model file (stage it first: {tool.name} stage-model)"
        )
    return path


def model_status(path: Path) -> str:
    try:
        status = json.loads(path.read_text()).get("status")
    except (OSError, ValueError, AttributeError):
        raise Refused(f"{path} is not a model file fu or norn wrote") from None
    if status not in ("draft", "published"):
        raise Refused(f"{path}: status {status!r}, not draft or published")
    return status


@dataclass
class Model:
    args: list[str]  # the model's flags for the tool
    draft: bool
    # norn keeps state for a volatility model alone, and refuses --state-dir for the
    # realized set, a CMA or a return model; fu's models all keep it.
    keeps_state: bool = True


def resolve_model(cfg: dict, name: str, tool: Tool = FU) -> Model:
    if tool is NORN and name == "realized":
        return Model(args=["--realized"], draft=False, keeps_state=False)
    keeps = tool is not NORN or "_vol_" in name
    if BUILTIN_MODEL.match(name):
        flag = "--model" if tool is NORN else "--model-file"
        return Model(args=[flag, name], draft=False, keeps_state=keeps)
    path = model_file(cfg, name, tool)
    return Model(
        args=["--model-file", str(path)],
        draft=model_status(path) == "draft",
        keeps_state=keeps,
    )


# ---------------------------------------------------------------------------
# The plan: what runs
# ---------------------------------------------------------------------------
@dataclass
class Plan:
    verb: str
    argv: list[str] = field(default_factory=list)  # the program and its arguments
    lock: bool = False
    history: bool = False
    env_file: bool = False  # the fafnir env file, read by systemd as root
    cwd: Optional[str] = None
    copy: Optional[tuple[Path, Path]] = None  # stage-model: (source, destination)
    steps: list[list[str]] = field(default_factory=list)  # deploy and night
    secrets: list[str] = field(default_factory=list)  # never printed
    note: str = ""

    # kept for the first release's callers and tests
    @property
    def fu_args(self) -> list[str]:
        return self.argv[3:]

    def command(self, cfg: dict) -> list[str]:
        props = ["-p", f"MemoryMax={cfg['memory_max']}", "-p", "MemorySwapMax=0"]
        if self.env_file:
            props += ["-p", f"EnvironmentFile={cfg['env_file']}"]
        if self.cwd:
            props += [f"--working-directory={self.cwd}"]
        return [
            "systemd-run",
            "--quiet",
            "--collect",
            "--wait",
            "--pipe",
            f"--unit=fafnir-host-{self.verb}-{os.getpid()}",
            f"--uid={cfg['user']}",
            f"--gid={cfg['group']}",
            *props,
            *self.argv,
        ]

    def shown(self, cfg: dict) -> str:
        if self.copy:
            return self.note
        if self.steps:
            return " && ".join(shlex.join(redact(s, self.secrets)) for s in self.steps)
        return shlex.join(redact(self.command(cfg), self.secrets))


def run_area(cfg: dict, research: bool, tool: Tool = FU) -> tuple[str, str]:
    """(--out, --state-dir): the nightly's for a published version's backfill;
    a separate area for research runs and drafts, which fafnir never loads."""
    if research:
        base = Path(cfg[tool.artifact_key]) / "research"
        return str(base / "runs"), str(base / "state")
    return cfg[tool.artifact_key], cfg[tool.state_key]


def maps(cfg: dict) -> list[str]:
    return ["--sic-map", cfg["sic_map"], "--industry-map", cfg["industry_map"]]


def run_dir(cfg: dict, tool: Tool, run_id: str, research: bool) -> Path:
    if not RUN_ID.match(run_id):
        raise Refused(f"{run_id!r} is not a run id")
    out, _ = run_area(cfg, research, tool)
    run = Path(out) / run_id
    if not (run / "manifest.json").is_file() or not inside(run, Path(out)):
        raise Refused(f"{run} is not a run artifact")
    return run


def plan_model_tool(args: argparse.Namespace, cfg: dict, tool: Tool) -> Plan:
    verb = args.verb
    if tool is FU and verb == "regime":
        return plan_regime(args, cfg)
    prog = [cfg[tool.bin_key], "--format", "json"]
    secret = tool.dsn(cfg)
    if verb in ("compute", "backfill", "backfill-history"):
        history = verb == "backfill-history"
        check_range(
            args.date_from,
            args.date_to,
            None if history else int(cfg["max_calendar_years"]),
        )
        model = resolve_model(cfg, args.model_file, tool)
        research = verb == "compute" or model.draft
        out, state = run_area(cfg, research, tool)
        a = ["compute"] if verb == "compute" else ["backfill", "--chunk", args.chunk]
        if getattr(args, "recompute", False):
            a += ["--recompute"]
        a += ["--from", args.date_from, "--to", args.date_to]
        if verb == "compute":
            a += ["--run-type", "research"]
        a += [*model.args, "--dsn", secret]
        if tool is FU:
            a += maps(cfg)
        elif args.workers:
            if not 1 <= args.workers <= int(cfg["norn_max_workers"]):
                raise Refused(f"--workers is 1 to {cfg['norn_max_workers']}")
            a += ["--workers", str(args.workers)]
        if model.keeps_state:
            a += ["--state-dir", state]
        a += ["--out", out]
        where = "research area (never loaded)" if research else "the artefact folder"
        return Plan(
            verb,
            prog + a,
            lock=True,
            history=history,
            secrets=[secret],
            note=f"outputs: {where}, {out}",
        )
    if verb == "score":
        parse_date(args.as_of)
        research = args.run_type == "research"
        out, _ = run_area(cfg, research, tool)
        a = ["score", "--as-of", args.as_of, "--run-type", args.run_type]
        for m in (args.month_from, args.month_to):
            if m is not None and not MONTH.match(m):
                raise Refused(f"{m!r} is not a month (YYYY-MM)")
        if args.month_from:
            a += ["--from", args.month_from]
        if args.month_to:
            a += ["--to", args.month_to]
        if args.rescore_pending:
            a += ["--rescore-pending"]
        for r in args.artifact or []:
            a += ["--artifact", str(run_dir(cfg, tool, r, research=False))]
        a += ["--dsn", secret, "--out", out]
        return Plan(verb, prog + a, secrets=[secret])
    if verb == "diagnose":
        run = run_dir(cfg, tool, args.run_id, args.research)
        return Plan(verb, prog + ["diagnose", str(run)])
    if verb == "stage-model":
        src_dir = Path(cfg[tool.models_key])
        if not MODEL_FILE.match(args.file) or args.file.endswith(REGISTRY_SUFFIX):
            raise Refused(f"{args.file!r}: give a model file's name in {src_dir}/")
        src = src_dir / args.file
        if not src.is_file() or not inside(src, src_dir):
            raise Refused(f"{src} is not a file of the deployed {tool.name}")
        model_status(src)
        dst = tool.models_dir(cfg) / args.file
        if dst.exists() and dst.read_bytes() != src.read_bytes():
            raise Refused(
                f"{dst} exists and differs from {src}; a staged file is never replaced"
            )
        return Plan(verb, copy=(src, dst), note=f"copy {src} to {dst}")
    if verb == "publish":
        if args.dry_run == args.yes:
            raise Refused("give exactly one of --dry-run and --yes")
        path = model_file(cfg, args.file, tool)
        flag = "--dry-run" if args.dry_run else "--yes"
        return Plan(verb, prog + ["model", "publish", str(path), flag])
    if verb == "export":
        path = model_file(cfg, args.file, tool)
        out = path.with_name(path.name[: -len(".json")] + REGISTRY_SUFFIX)
        a = ["registry", "export", "--model-file", str(path)]
        a += maps(cfg) if tool is FU else []
        return Plan(verb, prog + a + ["--out", str(out)])
    raise Refused(f"unknown verb {verb!r}")  # argparse prevents this


# ---------------------------------------------------------------------------
# fu's regime model (fu ADR 0012; fafnir ADR 0036 and its EI-14 issues)
# ---------------------------------------------------------------------------
def regime_root(cfg: dict) -> Path:
    """[regime] artifact_dir: the runs fafnir loads, with models/ and research/
    beside them. The operator makes it, with the agent's read ACL; never this."""
    root = Path(cfg["regime_artifact_dir"])
    if not root.is_dir() or root.is_symlink():
        raise Refused(
            f"{root} does not exist: the operator creates it, owned by "
            f"{cfg['user']} and readable by the agent, as the factor artefacts are"
        )
    return root


def regime_model_file(cfg: dict, name: str, new: bool = False) -> Path:
    """A regime model file in <regime_artifact_dir>/models/, by its bare name. A new
    one (fu regime new --out) must not exist: a model file is never overwritten."""
    models = regime_root(cfg) / "models"
    if not MODEL_FILE.match(name) or name.endswith(REGISTRY_SUFFIX):
        raise Refused(
            f"{name!r}: give a regime model file's name in {models}/ (no path)"
        )
    path = models / name
    if new:
        if path.exists() or path.is_symlink():
            raise Refused(f"{path} exists: a model file is never overwritten")
        return path
    if not path.is_file() or path.is_symlink() or not inside(path, models):
        raise Refused(f"{path} is not a regime model file (write one: regime new)")
    return path


def regime_research(cfg: dict, path: Path) -> Path:
    """A model file's own research folder: fu regime evaluate refuses a folder
    holding another version's runs, so each file has one."""
    return regime_root(cfg) / "research" / "runs" / path.name[: -len(".json")]


def plan_regime(args: argparse.Namespace, cfg: dict) -> Plan:
    verb = args.regime_verb
    prog = [cfg["fu_bin"], "--format", "json", "regime"]
    secret = FU.dsn(cfg)
    if verb == "new":
        if not LABEL.match(args.version):
            raise Refused(f"{args.version!r} is not a version label")
        a = ["new", "--version", args.version]
        if args.source:
            a += ["--from", str(regime_model_file(cfg, args.source))]
        if args.name:
            if not MODEL_NAME.match(args.name):
                raise Refused(f"{args.name!r} is not a model name")
            a += ["--name", args.name]
        for pair in args.set or []:
            if not SET_PAIR.match(pair):
                raise Refused(f"--set {pair!r}: give KEY=VALUE, KEY a dotted path")
            a += ["--set", pair]
        out = regime_model_file(cfg, args.out, new=True)
        a += ["--out", str(out)]
        if args.dry_run:
            a += ["--dry-run"]
        return Plan("regime-new", prog + a, note=f"writes {out} (a draft)")
    if verb in ("compute", "backfill", "backfill-history"):
        history = verb == "backfill-history"
        path = regime_model_file(cfg, args.model_file)
        draft = model_status(path) == "draft"
        if verb == "compute":
            parse_date(args.as_of)
            a = ["compute", "--as-of", args.as_of]
        else:
            check_range(
                args.date_from,
                args.date_to,
                None if history else int(cfg["max_calendar_years"]),
            )
            a = ["backfill", "--from", args.date_from, "--to", args.date_to]
        # A draft runs only as research (fu refuses otherwise), and so does every
        # compute: only a published version's backfill reaches the folder fafnir
        # loads from, as for the factor models.
        research = verb == "compute" or draft
        out = regime_research(cfg, path) if research else regime_root(cfg)
        a += ["--model-file", str(path)]
        a += ["--run-type", "research" if research else "backfill"]
        if args.include_lag_rule:
            if not research:
                raise Refused(
                    "--include-lag-rule is for research runs: a published version's "
                    "backfill reads only what was published (fu ADR 0012, decision 16)"
                )
            a += ["--include-lag-rule"]
        a += ["--dsn", secret, "--out", str(out)]
        where = (
            "research area (never loaded)" if research else "the folder fafnir loads"
        )
        return Plan(
            f"regime-{verb}",
            prog + a,
            lock=True,
            history=history,
            secrets=[secret],
            note=f"outputs: {where}, {out}",
        )
    if verb == "evaluate":
        path = regime_model_file(cfg, args.model_file)
        runs = regime_research(cfg, path)
        if not runs.is_dir():
            raise Refused(f"{runs} holds no runs: backfill the model file first")
        if not LABEL.match(args.out):
            raise Refused(f"{args.out!r}: give a label for the evaluation (no path)")
        out = regime_root(cfg) / "research" / "evaluations" / args.out
        report = out.with_name(out.name + ".md")
        if out.exists() or report.exists():
            raise Refused(f"{out} exists: an evaluation is never overwritten")
        a = ["evaluate", "--runs", str(runs), "--model-file", str(path)]
        if args.nber:
            a += ["--nber", args.nber]
        if args.level is not None:
            if not 0 < args.level < 1:
                raise Refused("--level lies strictly between 0 and 1")
            a += ["--level", repr(args.level)]
        if args.confirm_months is not None:
            if args.confirm_months < 1:
                raise Refused("--confirm-months is at least 1")
            a += ["--confirm-months", str(args.confirm_months)]
        a += ["--dsn", secret, "--out", str(out), "--report", str(report)]
        if args.dry_run:
            a += ["--dry-run"]
        return Plan(
            "regime-evaluate",
            prog + a,
            secrets=[secret],
            note=f"the report: {report}; research outputs: {out}",
        )
    if verb == "publish":
        if args.dry_run == args.yes:
            raise Refused("give exactly one of --dry-run and --yes")
        path = regime_model_file(cfg, args.file)
        flag = "--dry-run" if args.dry_run else "--yes"
        return Plan("regime-publish", prog + ["publish", str(path), flag])
    raise Refused(f"unknown regime verb {verb!r}")  # argparse prevents this


def plan_dismal(args: argparse.Namespace, cfg: dict) -> Plan:
    rest = list(args.rest)
    if not rest or rest[0] not in DISMAL_SOURCES:
        raise Refused(f"dismal takes a source first: {', '.join(DISMAL_SOURCES)}")
    if any(t in DISMAL_REFUSED for t in rest[:3]):
        raise Refused("dismal's config, doctor and cache commands are the operator's")
    return Plan("dismal", [cfg["dismal_bin"], *rest], env_file=True)


def plan_fafnir(args: argparse.Namespace, cfg: dict) -> Plan:
    rest = list(args.rest)
    words = [t for t in rest if not t.startswith("-")][:2]
    for refused in FAFNIR_REFUSED:
        if tuple(words[: len(refused)]) == refused:
            raise Refused(f"`fafnir {' '.join(refused)}` is never the agent's")
    if not words:
        raise Refused("give a fafnir command")
    return Plan(
        "fafnir", [cfg["fafnir_bin"], *rest], env_file=True, cwd=cfg["fafnir_home"]
    )


def plan_night(args: argparse.Namespace, cfg: dict) -> Plan:
    unit = f"fafnir-{args.unit}.service"
    return Plan(
        "night",
        steps=[["systemctl", "start", "--no-block", unit]],
        note=f"starts {unit}; it runs as it does every night, with its own settings",
    )


def _as_user(cfg: dict, *argv: str) -> list[str]:
    return ["sudo", "-n", "-u", cfg["user"], "-H", *argv]


def plan_deploy(args: argparse.Namespace, cfg: dict) -> Plan:
    tool, tag = args.target, args.tag
    if not TAG.match(tag):
        raise Refused(f"{tag!r} is not a release tag (vX.Y.Z)")
    home = cfg[f"{tool}_home"]
    git = ["git", "-C", home]
    steps = [
        _as_user(cfg, *git, "fetch", "--quiet", "--tags", "origin", "main"),
        # a released tag: on origin's main, where the release workflow made it
        _as_user(
            cfg, *git, "merge-base", "--is-ancestor", f"refs/tags/{tag}", "FETCH_HEAD"
        ),
        _as_user(cfg, *git, "diff", "--quiet", "HEAD"),  # nothing uncommitted
    ]
    if tool == "fafnir":
        steps.append(
            _as_user(cfg, *git, "merge", "--ff-only", "--quiet", f"refs/tags/{tag}")
        )
        steps.append(
            _as_user(cfg, f"{home}/.venv/bin/pip", "install", "--quiet", "-e", home)
        )
        # fu and norn read the warehouse through the duk of the fafnir installed in
        # their own environments (doc/releasing.md): it follows every fafnir deploy
        for other in ("fu_home", "norn_home"):
            pip = Path(cfg[other]) / ".venv" / "bin" / "pip"
            if pip.exists():
                steps.append(_as_user(cfg, str(pip), "install", "--quiet", "-e", home))
        steps.append(_as_user(cfg, cfg["fafnir_bin"], "--version"))
    else:
        steps.append(_as_user(cfg, *git, "checkout", "--quiet", tag))
        if tool == "norn":
            steps.append(
                _as_user(
                    cfg,
                    "env",
                    f"PREFIX={home}/.venv",
                    "LINK_DIR=",
                    f"{home}/scripts/install.sh",
                )
            )
        else:
            steps.append(
                _as_user(cfg, f"{home}/.venv/bin/pip", "install", "--quiet", "-e", home)
            )
        steps.append(_as_user(cfg, cfg[f"{tool}_bin"], "--version"))
    if tool == "dismal":
        pin = dismal_pin(cfg)
        if pin and tag != f"v{pin}":
            raise Refused(
                f"fafnir pins dismal {pin}; deploy v{pin} or the fafnir that pins {tag}"
            )
    return Plan(
        "deploy",
        steps=steps,
        lock=True,
        note=f"{tool} {tag}: {len(steps)} steps, stopping at the first that fails",
    )


def dismal_pin(cfg: dict) -> Optional[str]:
    src = Path(cfg["fafnir_home"]) / "src" / "fafnir" / "sources" / "dismal.py"
    if not src.exists():
        return None
    m = re.search(r'^DISMAL_RELEASE\s*=\s*"([^"]+)"', src.read_text(), re.M)
    return m.group(1) if m else None


def plan(args: argparse.Namespace, cfg: dict) -> Plan:
    if args.tool in TOOLS:
        return plan_model_tool(args, cfg, TOOLS[args.tool])
    return {
        "dismal": plan_dismal,
        "fafnir": plan_fafnir,
        "night": plan_night,
        "deploy": plan_deploy,
    }[args.tool](args, cfg)


# ---------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------
def _model_verbs(sub: argparse._SubParsersAction, tool: str) -> None:
    for name, text in (
        ("compute", "a research run of at most max_calendar_years calendar years"),
        ("backfill", "a backfill of at most max_calendar_years calendar years"),
        ("backfill-history", "a backfill of any length: the owner approves it"),
    ):
        s = sub.add_parser(name, help=text)
        s.add_argument(
            "--model-file",
            "--model",
            dest="model_file",
            required=True,
            help="NAME@VERSION, a staged file's name"
            + (", or realized (the realized set)" if tool == "norn" else ""),
        )
        s.add_argument("--from", dest="date_from", required=True)
        s.add_argument("--to", dest="date_to", required=True)
        if name != "compute":
            s.add_argument(
                "--chunk", choices=("month", "quarter", "year"), default="year"
            )
        if tool == "fu" and name == "backfill-history":
            # Not on `backfill`: whatever the range, every later run then continues
            # from the recompute, so it is the owner's decision (fu ADR 0006,
            # amendment 2026-12-25).
            s.add_argument(
                "--recompute",
                action="store_true",
                help="compute years already computed again, after a repair of their "
                "inputs (fu 0.30.0); resume it without this flag",
            )
        if tool == "norn":
            s.add_argument("--workers", type=int)
    s = sub.add_parser(
        "diagnose", help=f"{tool} diagnose on a run in the artefact folder"
    )
    s.add_argument("run_id")
    s.add_argument("--research", action="store_true", help="a run in the research area")
    s = sub.add_parser("stage-model", help=f"copy a model file of the deployed {tool}")
    s.add_argument("file")
    s = sub.add_parser("publish", help=f"{tool} model publish on a staged file")
    s.add_argument("file")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--yes", action="store_true")
    s = sub.add_parser("export", help=f"{tool} registry export of a staged file")
    s.add_argument("file")
    if tool == "fu":
        _regime_verbs(sub)
    if tool == "norn":
        s = sub.add_parser("score", help="norn score: matured targets and accuracy")
        s.add_argument("--as-of", required=True)
        s.add_argument(
            "--artifact", action="append", help="a run id in the artefact folder"
        )
        s.add_argument("--from", dest="month_from")
        s.add_argument("--to", dest="month_to")
        s.add_argument("--rescore-pending", action="store_true")
        s.add_argument(
            "--run-type", choices=("daily", "backfill", "research"), default="backfill"
        )


LAG_RULE_HELP = (
    "research only: read lag_rule values before they were published (pseudo real "
    "time); the manifest marks the run"
)


def _regime_verbs(sub: argparse._SubParsersAction) -> None:
    r = sub.add_parser("regime", help="fu's regime model: drafts, runs, the review")
    rsub = r.add_subparsers(dest="regime_verb", required=True, metavar="VERB")
    s = rsub.add_parser("new", help="write a draft regime model file")
    s.add_argument("--version", required=True)
    s.add_argument("--from", dest="source", help="a regime model file's name")
    s.add_argument("--name")
    s.add_argument("--set", action="append", help="KEY=VALUE (repeatable)")
    s.add_argument("--out", required=True, help="the new file's name")
    s.add_argument("--dry-run", action="store_true")
    s = rsub.add_parser("compute", help="one research run as of a date")
    s.add_argument("--model-file", required=True)
    s.add_argument("--as-of", required=True)
    s.add_argument("--include-lag-rule", action="store_true", help=LAG_RULE_HELP)
    for name, text in (
        ("backfill", "a backfill of at most max_calendar_years calendar years"),
        ("backfill-history", "a backfill of any length: the owner approves it"),
    ):
        s = rsub.add_parser(name, help=text)
        s.add_argument("--model-file", required=True)
        s.add_argument("--from", dest="date_from", required=True)
        s.add_argument("--to", dest="date_to", required=True)
        s.add_argument("--include-lag-rule", action="store_true", help=LAG_RULE_HELP)
    s = rsub.add_parser("evaluate", help="the review report on a file's research runs")
    s.add_argument("--model-file", required=True)
    s.add_argument("--out", required=True, help="a label for the evaluation")
    s.add_argument("--nber", choices=NBER)
    s.add_argument("--level", type=float)
    s.add_argument(
        "--confirm-months",
        type=int,
        metavar="N",
        help="contraction only from the Nth consecutive month at or above --level",
    )
    s.add_argument("--dry-run", action="store_true")
    s = rsub.add_parser("publish", help="fu regime publish on a model file")
    s.add_argument("file")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--yes", action="store_true")


def parser(tool: Optional[str] = None) -> argparse.ArgumentParser:
    prog = "fu-host" if tool == "fu" else "fafnir-host"
    p = argparse.ArgumentParser(
        prog=prog,
        description="Run fu, norn, dismal and keyed fafnir commands as fafnir (fu#60).",
    )
    p.add_argument(
        "--show", action="store_true", help="print what would run; run nothing"
    )
    if tool == "fu":
        sub = p.add_subparsers(dest="verb", required=True, metavar="VERB")
        _model_verbs(sub, "fu")
        p.set_defaults(tool="fu")
        return p
    tools = p.add_subparsers(dest="tool", required=True, metavar="TOOL")
    for name in TOOLS:
        t = tools.add_parser(name, help=f"{name}'s commands")
        _model_verbs(t.add_subparsers(dest="verb", required=True, metavar="VERB"), name)
    for name, text in (
        ("dismal", "dismal fred|bls|bea ..., with the API keys"),
        ("fafnir", "the fafnir CLI with the env file (the vendor keys)"),
    ):
        t = tools.add_parser(name, help=text)
        t.add_argument("rest", nargs=argparse.REMAINDER)
    t = tools.add_parser("night", help="start a night's unit again")
    t.add_argument("unit", choices=UNITS)
    t = tools.add_parser("deploy", help="install a released tag")
    t.add_argument("target", choices=DEPLOYABLE, metavar="TOOL")
    t.add_argument("tag")
    return p


def log(cfg: dict, record: dict) -> None:
    try:
        with open(cfg["log_file"], "a") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
    except OSError as exc:  # the run itself is not refused for want of a log line
        print(f"fafnir-host: could not write {cfg['log_file']}: {exc}", file=sys.stderr)


def redact(argv: Sequence[str], secrets: Sequence[str]) -> list[str]:
    return ["<dsn>" if a in secrets else a for a in argv]


def stage(cfg: dict, src: Path, dst: Path) -> None:
    import grp
    import pwd

    uid, gid = pwd.getpwnam(cfg["user"]).pw_uid, grp.getgrnam(cfg["group"]).gr_gid
    if not dst.parent.exists():
        dst.parent.mkdir(mode=0o750)
        os.chown(dst.parent, uid, gid)
    if dst.exists():
        return  # identical (plan() refused a different file)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}")
    shutil.copyfile(src, tmp)
    os.chown(tmp, uid, gid)
    os.chmod(tmp, 0o640)
    os.rename(tmp, dst)


def units_running() -> list[str]:
    out = []
    for u in UNITS:
        r = subprocess.run(
            ["systemctl", "is-active", "--quiet", f"fafnir-{u}.service"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if r.returncode == 0:
            out.append(f"fafnir-{u}")
    return out


def run_steps(steps: list[list[str]]) -> int:
    for s in steps:
        code = subprocess.run(s).returncode
        if code != 0:
            print(json.dumps({"status": "failed", "step": s, "exit": code}))
            return code
    return 0


def execute(p: Plan, cfg: dict, now: dt.datetime) -> int:
    if p.copy:
        stage(cfg, *p.copy)
        print(json.dumps({"status": "ok", "staged": str(p.copy[1])}))
        return 0
    if p.verb == "night":
        return run_steps(p.steps)
    if not p.lock:
        return subprocess.run(p.command(cfg)).returncode
    if p.verb != "deploy":
        check_clock(now, p.history)
    lock = open(cfg["lock_file"], "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise TryLater(f"{cfg['lock_file']} is held: a backfill is running") from None
    try:  # held until the program exits: systemd-run --wait returns when it ends
        if p.verb == "deploy":
            running = units_running()
            if running:
                raise TryLater(f"{', '.join(running)} running; deploy after it ends")
            return run_steps(p.steps)
        return subprocess.run(p.command(cfg)).returncode
    finally:
        lock.close()


def invoked_as() -> Optional[str]:
    """The installed name this process runs as, or None (a checkout, a test)."""
    try:
        path = os.path.realpath(sys.argv[0])
    except (IndexError, OSError):
        return None
    return path if path in INSTALLED else None


def reexec_allowed() -> bool:
    """Only an installed, root-owned copy runs itself again under sudo."""
    return invoked_as() is not None


def now_local(cfg: dict) -> dt.datetime:
    from zoneinfo import ZoneInfo

    return dt.datetime.now(ZoneInfo(cfg["timezone"]))


def main(
    argv: Optional[Sequence[str]] = None,
    config_path: Path = CONFIG_PATH,
    tool: Optional[str] = None,
) -> int:
    installed = invoked_as()
    if argv is None and installed is not None:
        tool = INSTALLED[installed]
        if os.geteuid() != 0:
            # The agent calls the installed copy without sudo, so its permission
            # rules see the verb; sudoers is still the boundary.
            os.execv("/usr/bin/sudo", ["sudo", "-n", installed, *sys.argv[1:]])
    args = parser(tool).parse_args(argv)
    record = {
        "argv": list(argv if argv is not None else sys.argv[1:]),
        "by": os.environ.get("SUDO_USER", ""),
    }
    cfg = dict(DEFAULTS)
    try:
        cfg = load_config(config_path)
        p = plan(args, cfg)
        if args.show:
            out = {
                "status": "show",
                "verb": p.verb,
                "lock": p.lock,
                "run": p.shown(cfg),
                "note": p.note,
            }
            if p.lock and p.verb != "deploy":
                try:
                    check_clock(now_local(cfg), p.history)
                except TryLater as exc:
                    out["would_wait"] = str(exc)
            print(json.dumps(out))
            return 0
        if os.geteuid() != 0:
            raise Refused(
                "run it with sudo: fafnir-host runs programs as fafnir and reads "
                "root-owned files"
            )
        record["run"] = p.shown(cfg)
        code = execute(p, cfg, now_local(cfg))
    except Refused as exc:
        print(json.dumps({"status": "refused", "error": str(exc)}))
        code = exc.exit_code
    record.update(
        exit=code, at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    )
    if not args.show and os.geteuid() == 0:
        log(cfg, record)
    return code


if __name__ == "__main__":
    sys.exit(main())
