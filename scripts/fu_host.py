#!/usr/bin/python3 -I
"""fu_host.py -- the one way the operations agent runs `fu` on the host (fu#60).

Installed root-owned as /usr/local/sbin/fu-host, outside /opt/fafnir so that no
deploy can change it, and granted to the agent by one sudoers line
(etc/agent/sudoers.example). It runs a fixed list of `fu` commands as the `fafnir`
OS user under `systemd-run`, with fixed paths and the backfill budget, and refuses
everything else. The agent never names a path to a binary, a map, a state
directory or an output directory: those come from this file and its root-owned
configuration.

The agent calls it by its absolute path, without sudo; it runs itself again through
`sudo -n` (its sudoers line), so the agent's permission settings can allow or ask
for each verb by name.

    fu-host compute  --model-file M --from D --to D           research run, <= 2 calendar years
    fu-host backfill --model-file M --from D --to D [--chunk] <= 2 calendar years
    fu-host backfill-history --model-file M --from D --to D   no range limit (level B)
    fu-host diagnose RUN_ID [--research]
    fu-host stage-model FILE          copy /opt/fu/models/FILE into <artifact_dir>/models/
    fu-host publish FILE (--dry-run | --yes)
    fu-host export FILE               <artifact_dir>/models/<stem>.registry.json
    fu-host --show VERB ...           print what would run; run nothing

M is a built-in version (`us_equity_v1@1`) or the name of a file in
<artifact_dir>/models/ (put there by `stage-model`). A draft model file's runs,
and every research run, go to <artifact_dir>/research/ with a state directory of
their own, never to the nightly's state or the artefact folder fafnir loads from.

The levels (fafnir ADR 0010, amendment 2026-12-21) are the skill's rules and the
agent's permission settings: this script holds the mechanical half (which commands,
which paths, how big a range, when, under which lock and memory cap). It cannot
tell whether the owner authorized a publish; the permission settings ask for one.

Standard library only; `python3 -I` so nothing on the caller's path or in the
current directory is imported. Exit codes: fu's own (systemd-run --wait passes
them through); 2 a refused or malformed request; 75 the backfill lock is held or
the clock is in the nightly window (try later).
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

CONFIG_PATH = Path("/etc/fafnir/fu-host.toml")
INSTALLED = "/usr/local/sbin/fu-host"

DEFAULTS = {
    "fu_bin": "/opt/fu/.venv/bin/fu",
    "fu_models_dir": "/opt/fu/models",
    "sic_map": "/opt/fu/maps/siccodes49.txt",
    "industry_map": "/opt/fu/maps/industry_map.csv",
    "state_dir": "/mnt/fafnir-data/fu-state",
    "artifact_dir": "/mnt/fafnir-data/factor-artifacts",
    "env_file": "/etc/fafnir/fafnir.env",
    "dsn": "host=/var/run/postgresql dbname=fafnir user=fu_app",
    "lock_file": "/var/log/fafnir/backfill.lock",
    "log_file": "/var/log/fafnir/fu-host.log",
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
REGISTRY_SUFFIX = ".registry.json"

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
    if path.exists():
        if not trusted(path):
            raise Refused(f"{path} must be owned by root and writable by nobody else")
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        unknown = sorted(set(data) - set(DEFAULTS))
        if unknown:
            raise Refused(f"{path}: unknown setting(s) {', '.join(unknown)}")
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


def dsn(cfg: dict) -> str:
    return read_env_value(Path(cfg["env_file"]), "FAFNIR_FU_DSN") or cfg["dsn"]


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
            f"{max_years} without the owner's authorization (backfill-history)"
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


def models_dir(cfg: dict) -> Path:
    return Path(cfg["artifact_dir"]) / "models"


def model_file(cfg: dict, name: str) -> Path:
    """A file in <artifact_dir>/models/, by its bare name, and nothing else."""
    if not MODEL_FILE.match(name) or name.endswith(REGISTRY_SUFFIX):
        raise Refused(
            f"{name!r}: give a model file's name in {models_dir(cfg)}/ (no path), "
            "or a built-in version such as us_equity_v1@1"
        )
    path = models_dir(cfg) / name
    if not path.is_file() or path.is_symlink() or not inside(path, models_dir(cfg)):
        raise Refused(
            f"{path} is not a model file (stage it first: fu-host stage-model)"
        )
    return path


def model_status(path: Path) -> str:
    try:
        status = json.loads(path.read_text()).get("status")
    except (OSError, ValueError, AttributeError):
        raise Refused(f"{path} is not a model file fu wrote") from None
    if status not in ("draft", "published"):
        raise Refused(f"{path}: status {status!r}, not draft or published")
    return status


@dataclass
class Model:
    arg: str  # what fu's --model-file gets
    draft: bool


def resolve_model(cfg: dict, name: str) -> Model:
    if BUILTIN_MODEL.match(name):
        return Model(arg=name, draft=False)
    path = model_file(cfg, name)
    return Model(arg=str(path), draft=model_status(path) == "draft")


# ---------------------------------------------------------------------------
# The plan: what runs
# ---------------------------------------------------------------------------
@dataclass
class Plan:
    verb: str
    fu_args: list[str] = field(default_factory=list)
    lock: bool = False
    history: bool = False
    copy: Optional[tuple[Path, Path]] = None  # stage-model: (source, destination)
    note: str = ""

    def command(self, cfg: dict) -> list[str]:
        return [
            "systemd-run",
            "--quiet",
            "--collect",
            "--wait",
            "--pipe",
            f"--unit=fu-host-{self.verb}-{os.getpid()}",
            f"--uid={cfg['user']}",
            f"--gid={cfg['group']}",
            "-p",
            f"MemoryMax={cfg['memory_max']}",
            "-p",
            "MemorySwapMax=0",
            cfg["fu_bin"],
            "--format",
            "json",
            *self.fu_args,
        ]


def run_area(cfg: dict, research: bool) -> tuple[str, str]:
    """(--out, --state-dir): the nightly's for a published version's backfill;
    a separate area for research runs and drafts, which fafnir never loads."""
    if research:
        base = Path(cfg["artifact_dir"]) / "research"
        return str(base / "runs"), str(base / "state")
    return cfg["artifact_dir"], cfg["state_dir"]


def maps(cfg: dict) -> list[str]:
    return ["--sic-map", cfg["sic_map"], "--industry-map", cfg["industry_map"]]


def plan(args: argparse.Namespace, cfg: dict) -> Plan:
    verb = args.verb
    if verb in ("compute", "backfill", "backfill-history"):
        history = verb == "backfill-history"
        check_range(
            args.date_from,
            args.date_to,
            None if history else int(cfg["max_calendar_years"]),
        )
        model = resolve_model(cfg, args.model_file)
        research = verb == "compute" or model.draft
        out, state = run_area(cfg, research)
        fu = ["compute"] if verb == "compute" else ["backfill", "--chunk", args.chunk]
        fu += ["--from", args.date_from, "--to", args.date_to]
        if verb == "compute":
            fu += ["--run-type", "research"]
        fu += ["--model-file", model.arg, "--dsn", dsn(cfg), *maps(cfg)]
        fu += ["--state-dir", state, "--out", out]
        where = "research area (never loaded)" if research else "the artefact folder"
        return Plan(
            verb, fu, lock=True, history=history, note=f"outputs: {where}, {out}"
        )
    if verb == "diagnose":
        if not RUN_ID.match(args.run_id):
            raise Refused(f"{args.run_id!r} is not a run id")
        out, _ = run_area(cfg, args.research)
        run = Path(out) / args.run_id
        if not (run / "manifest.json").is_file() or not inside(run, Path(out)):
            raise Refused(f"{run} is not a run artifact")
        return Plan(verb, ["diagnose", str(run)])
    if verb == "stage-model":
        if not MODEL_FILE.match(args.file) or args.file.endswith(REGISTRY_SUFFIX):
            raise Refused(
                f"{args.file!r}: give a model file's name in {cfg['fu_models_dir']}/"
            )
        src = Path(cfg["fu_models_dir"]) / args.file
        if not src.is_file() or not inside(src, Path(cfg["fu_models_dir"])):
            raise Refused(f"{src} is not a file of the deployed fu")
        model_status(src)
        dst = models_dir(cfg) / args.file
        if dst.exists() and dst.read_bytes() != src.read_bytes():
            raise Refused(
                f"{dst} exists and differs from {src}; a staged file is never replaced"
            )
        return Plan(verb, copy=(src, dst), note=f"copy {src} to {dst}")
    if verb == "publish":
        if args.dry_run == args.yes:
            raise Refused("give exactly one of --dry-run and --yes")
        path = model_file(cfg, args.file)
        return Plan(
            verb,
            ["model", "publish", str(path), "--dry-run" if args.dry_run else "--yes"],
        )
    if verb == "export":
        path = model_file(cfg, args.file)
        out = path.with_name(path.name[: -len(".json")] + REGISTRY_SUFFIX)
        return Plan(
            verb,
            [
                "registry",
                "export",
                "--model-file",
                str(path),
                *maps(cfg),
                "--out",
                str(out),
            ],
        )
    raise Refused(f"unknown verb {verb!r}")  # argparse prevents this


# ---------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------
def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="fu-host",
        description="Run a fixed set of fu commands as fafnir, with fixed paths (fu#60).",
    )
    p.add_argument(
        "--show", action="store_true", help="print what would run; run nothing"
    )
    sub = p.add_subparsers(dest="verb", required=True, metavar="VERB")
    for name, text in (
        ("compute", "a research run of at most max_calendar_years calendar years"),
        ("backfill", "a backfill of at most max_calendar_years calendar years"),
        (
            "backfill-history",
            "a backfill of any length: the owner authorizes it (level B)",
        ),
    ):
        s = sub.add_parser(name, help=text)
        s.add_argument(
            "--model-file", required=True, help="NAME@VERSION or a staged file's name"
        )
        s.add_argument("--from", dest="date_from", required=True)
        s.add_argument("--to", dest="date_to", required=True)
        if name != "compute":
            s.add_argument(
                "--chunk", choices=("month", "quarter", "year"), default="year"
            )
    s = sub.add_parser("diagnose", help="fu diagnose on a run in the artefact folder")
    s.add_argument("run_id")
    s.add_argument("--research", action="store_true", help="a run in the research area")
    s = sub.add_parser(
        "stage-model", help="copy a model file of the deployed fu to be published"
    )
    s.add_argument("file")
    s = sub.add_parser("publish", help="fu model publish on a staged file (level B)")
    s.add_argument("file")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--yes", action="store_true")
    s = sub.add_parser("export", help="fu registry export of a staged file")
    s.add_argument("file")
    return p


def log(cfg: dict, record: dict) -> None:
    try:
        with open(cfg["log_file"], "a") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
    except OSError as exc:  # the run itself is not refused for want of a log line
        print(f"fu-host: could not write {cfg['log_file']}: {exc}", file=sys.stderr)


def redact(argv: Sequence[str], secret: str) -> list[str]:
    return ["<dsn>" if a == secret else a for a in argv]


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


def execute(p: Plan, cfg: dict, now: dt.datetime) -> int:
    if p.copy:
        stage(cfg, *p.copy)
        print(json.dumps({"status": "ok", "staged": str(p.copy[1])}))
        return 0
    if not p.lock:
        return subprocess.run(p.command(cfg)).returncode
    check_clock(now, p.history)
    lock = open(cfg["lock_file"], "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise TryLater(
            f"{cfg['lock_file']} is held: another backfill is running"
        ) from None
    try:  # held until fu exits: systemd-run --wait returns when the unit ends
        return subprocess.run(p.command(cfg)).returncode
    finally:
        lock.close()


def reexec_allowed() -> bool:
    """Only the installed, root-owned copy runs itself again under sudo."""
    try:
        return os.path.realpath(sys.argv[0]) == INSTALLED
    except (IndexError, OSError):
        return False


def now_local(cfg: dict) -> dt.datetime:
    from zoneinfo import ZoneInfo

    return dt.datetime.now(ZoneInfo(cfg["timezone"]))


def main(argv: Optional[Sequence[str]] = None, config_path: Path = CONFIG_PATH) -> int:
    if argv is None and os.geteuid() != 0 and reexec_allowed():
        # The agent calls /usr/local/sbin/fu-host without sudo, so that its
        # permission settings can name each verb (an ask rule on `sudo` would
        # shadow any allow rule beneath it). sudoers is still the boundary: this
        # is the same file, run again as root through its one sudoers line.
        os.execv("/usr/bin/sudo", ["sudo", "-n", INSTALLED, *sys.argv[1:]])
    args = parser().parse_args(argv)
    record = {
        "argv": list(argv if argv is not None else sys.argv[1:]),
        "by": os.environ.get("SUDO_USER", ""),
    }
    cfg = dict(DEFAULTS)
    try:
        cfg = load_config(config_path)
        p = plan(args, cfg)
        secret = dsn(cfg)
        if args.show:
            shown = shlex.join(redact(p.command(cfg), secret)) if not p.copy else p.note
            out = {
                "status": "show",
                "verb": p.verb,
                "lock": p.lock,
                "run": shown,
                "note": p.note,
            }
            if p.lock:
                try:
                    check_clock(now_local(cfg), p.history)
                except TryLater as exc:
                    out["would_wait"] = str(exc)
            print(json.dumps(out))
            return 0
        if os.geteuid() != 0:
            raise Refused(
                "run it with sudo: fu-host runs fu as fafnir and reads root-owned files"
            )
        record["run"] = redact(p.command(cfg), secret) if not p.copy else p.note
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
