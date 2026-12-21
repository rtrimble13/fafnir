"""
`scripts/fu_host.py`, the wrapper through which the operations agent runs `fu` on
the host (fu#60; ADR 0010, amendment 2026-12-21).

What is tested is what the wrapper refuses and what it would run: the range limit,
the model files it accepts, where outputs go (a draft's and a research run's never
reach the folder fafnir loads from), the clock, the lock, the configuration it
trusts, and the DSN kept out of what it prints. Nothing here runs `fu` or
`systemd-run`: `--show` prints the command, and `execute` is called with
`subprocess.run` replaced.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "fu_host.py"

spec = importlib.util.spec_from_file_location("fu_host", SCRIPT)
fu_host = importlib.util.module_from_spec(spec)
sys.modules["fu_host"] = fu_host  # dataclasses look their module up
spec.loader.exec_module(fu_host)

ET = ZoneInfo("America/New_York")
TRUSTED = fu_host.trusted  # the real check; the host fixture replaces it


def _model(path: Path, status: str) -> Path:
    path.write_text(json.dumps({"status": status, "config": {}}))
    return path


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A host layout under tmp_path and a configuration naming it."""
    art = tmp_path / "factor-artifacts"
    (art / "models").mkdir(parents=True)
    fu_models = tmp_path / "opt-fu-models"
    fu_models.mkdir()
    env = tmp_path / "fafnir.env"
    env.write_text(
        "FAFNIR_API_KEY=k\n"
        "export FAFNIR_FU_DSN='host=/run dbname=fafnir application_name=dsn-marker'\n"
    )
    cfg = tmp_path / "fu-host.toml"
    cfg.write_text(
        "\n".join(
            [
                f'artifact_dir = "{art}"',
                f'state_dir = "{tmp_path / "fu-state"}"',
                f'fu_models_dir = "{fu_models}"',
                f'env_file = "{env}"',
                f'lock_file = "{tmp_path / "backfill.lock"}"',
                f'log_file = "{tmp_path / "fu-host.log"}"',
            ]
        )
    )
    # CI does not run as root, so the file it wrote is not root's.
    monkeypatch.setattr(fu_host, "trusted", lambda p: True)
    return SimpleNamespace(tmp=tmp_path, art=art, fu_models=fu_models, cfg=cfg)


def show(host, capsys, *argv):
    code = fu_host.main(["--show", *argv], config_path=host.cfg)
    return code, json.loads(capsys.readouterr().out)


# --- the range ---------------------------------------------------------------
def test_two_calendar_years_run_and_three_are_refused(host, capsys):
    code, out = show(
        host,
        capsys,
        "backfill",
        "--model-file",
        "us_equity_v1@3",
        "--from",
        "1999-01-04",
        "--to",
        "2000-12-29",
    )
    assert code == 0 and out["status"] == "show"
    code, out = show(
        host,
        capsys,
        "backfill",
        "--model-file",
        "us_equity_v1@3",
        "--from",
        "1999-12-31",
        "--to",
        "2001-01-02",
    )
    assert code == fu_host.EXIT_REFUSED
    assert "3 calendar years" in out["error"] and "backfill-history" in out["error"]


def test_backfill_history_has_no_range_limit(host, capsys):
    code, out = show(
        host,
        capsys,
        "backfill-history",
        "--model-file",
        "us_equity_v1@3",
        "--from",
        "1999-01-04",
        "--to",
        "2026-12-18",
    )
    assert code == 0, out


@pytest.mark.parametrize(
    "a,b", [("2025-02-01", "2025-01-31"), ("2025-13-01", "2025-12-31")]
)
def test_a_backwards_or_malformed_range_is_refused(host, capsys, a, b):
    code, _ = show(
        host,
        capsys,
        "compute",
        "--model-file",
        "us_equity_v1@3",
        "--from",
        a,
        "--to",
        b,
    )
    assert code == fu_host.EXIT_REFUSED


# --- model files --------------------------------------------------------------
@pytest.mark.parametrize(
    "name",
    [
        "../x.json",
        "/etc/passwd",
        "sub/m.json",
        "m.registry.json",
        "missing.json",
        "m.toml",
    ],
)
def test_only_a_staged_file_by_its_bare_name(host, capsys, name):
    code, out = show(
        host,
        capsys,
        "backfill",
        "--model-file",
        name,
        "--from",
        "2025-01-02",
        "--to",
        "2025-12-31",
    )
    assert code == fu_host.EXIT_REFUSED, out


def test_a_symlink_in_the_models_folder_is_refused(host, capsys):
    target = _model(host.tmp / "elsewhere.json", "published")
    (host.art / "models" / "link.json").symlink_to(target)
    code, _ = show(host, capsys, "export", "link.json")
    assert code == fu_host.EXIT_REFUSED


def test_a_published_version_backfills_into_the_folder_fafnir_loads(host, capsys):
    _model(host.art / "models" / "us_equity_v1-4.json", "published")
    code, out = show(
        host,
        capsys,
        "backfill",
        "--model-file",
        "us_equity_v1-4.json",
        "--from",
        "1999-01-04",
        "--to",
        "1999-12-31",
    )
    assert code == 0
    run = out["run"]
    assert (
        f"--out {host.art} " in run + " "
        and f"--state-dir {host.tmp / 'fu-state'}" in run
    )
    assert "research" not in run


def test_a_draft_and_every_compute_go_to_the_research_area(host, capsys):
    _model(host.art / "models" / "us_equity_v1-4.json", "draft")
    research = host.art / "research"
    code, out = show(
        host,
        capsys,
        "backfill",
        "--model-file",
        "us_equity_v1-4.json",
        "--from",
        "1999-01-04",
        "--to",
        "1999-12-31",
    )
    assert code == 0
    assert (
        f"--out {research / 'runs'}" in out["run"]
        and f"--state-dir {research / 'state'}" in out["run"]
    )
    code, out = show(
        host,
        capsys,
        "compute",
        "--model-file",
        "us_equity_v1@3",
        "--from",
        "2025-01-02",
        "--to",
        "2025-01-31",
    )
    assert (
        "--run-type research" in out["run"]
        and f"--out {research / 'runs'}" in out["run"]
    )


# --- the command --------------------------------------------------------------
def test_fu_runs_as_fafnir_under_the_backfill_budget_and_the_dsn_is_not_printed(
    host, capsys
):
    code, out = show(
        host,
        capsys,
        "backfill",
        "--model-file",
        "us_equity_v1@3",
        "--from",
        "2025-01-02",
        "--to",
        "2025-12-31",
    )
    run = out["run"]
    assert run.startswith("systemd-run ") and out["lock"] is True
    for part in (
        "--uid=fafnir",
        "--gid=fafnir",
        "MemoryMax=4G",
        "MemorySwapMax=0",
        "--wait",
        "/opt/fu/.venv/bin/fu",
    ):
        assert part in run
    assert "dsn-marker" not in run and "--dsn '<dsn>'" in run


def test_the_dsn_falls_back_to_the_setting_without_the_env_file(host):
    cfg = dict(
        fu_host.DEFAULTS,
        env_file=str(host.tmp / "absent.env"),
        dsn="host=/run user=fu_app",
    )
    assert fu_host.dsn(cfg) == "host=/run user=fu_app"


def test_publish_takes_exactly_one_of_dry_run_and_yes(host, capsys):
    _model(host.art / "models" / "us_equity_v1-4.json", "draft")
    assert (
        show(host, capsys, "publish", "us_equity_v1-4.json")[0] == fu_host.EXIT_REFUSED
    )
    assert (
        show(host, capsys, "publish", "us_equity_v1-4.json", "--dry-run", "--yes")[0]
        == fu_host.EXIT_REFUSED
    )
    code, out = show(host, capsys, "publish", "us_equity_v1-4.json", "--dry-run")
    assert code == 0 and out["run"].endswith("--dry-run") and out["lock"] is False


def test_export_writes_the_registry_file_beside_the_model_file(host, capsys):
    _model(host.art / "models" / "us_equity_v1-4.json", "published")
    code, out = show(host, capsys, "export", "us_equity_v1-4.json")
    assert code == 0
    assert f"--out {host.art / 'models' / 'us_equity_v1-4.registry.json'}" in out["run"]


def test_diagnose_takes_a_run_id_in_the_folder(host, capsys):
    run_id = "0b9c3c5e-7f7a-4d1e-9a51-2f6c0d9e8a11"
    assert show(host, capsys, "diagnose", "../etc")[0] == fu_host.EXIT_REFUSED
    assert (
        show(host, capsys, "diagnose", run_id)[0] == fu_host.EXIT_REFUSED
    )  # no artifact yet
    (host.art / run_id).mkdir()
    (host.art / run_id / "manifest.json").write_text("{}")
    code, out = show(host, capsys, "diagnose", run_id)
    assert code == 0 and out["run"].endswith(f"diagnose {host.art / run_id}")


# --- stage-model ----------------------------------------------------------------
def test_stage_model_never_replaces_a_staged_file(host, capsys, monkeypatch):
    src = _model(host.fu_models / "us_equity_v1-4.json", "draft")
    code, out = show(host, capsys, "stage-model", "us_equity_v1-4.json")
    assert code == 0 and str(host.art / "models" / "us_equity_v1-4.json") in out["run"]
    (host.art / "models" / "us_equity_v1-4.json").write_text(
        src.read_text().replace("draft", "published")
    )
    code, out = show(host, capsys, "stage-model", "us_equity_v1-4.json")
    assert code == fu_host.EXIT_REFUSED and "never replaced" in out["error"]


def test_stage_model_copies_with_the_service_users_ownership(host, monkeypatch):
    src = _model(host.fu_models / "m.json", "draft")
    dst = host.art / "models" / "new" / "m.json"
    owners = []
    monkeypatch.setattr(
        fu_host.os, "chown", lambda p, u, g: owners.append(Path(p).parent)
    )
    monkeypatch.setitem(
        sys.modules,
        "pwd",
        SimpleNamespace(getpwnam=lambda n: SimpleNamespace(pw_uid=999)),
    )
    monkeypatch.setitem(
        sys.modules,
        "grp",
        SimpleNamespace(getgrnam=lambda n: SimpleNamespace(gr_gid=999)),
    )
    fu_host.stage(dict(fu_host.DEFAULTS), src, dst)
    assert dst.read_bytes() == src.read_bytes()
    assert oct(dst.stat().st_mode & 0o777) == "0o640"
    assert not list(dst.parent.glob(".*"))  # no temporary file left


# --- the clock and the lock -----------------------------------------------------
@pytest.mark.parametrize(
    "hhmm,history,refused",
    [
        ("12:00", False, False),
        ("21:15", False, True),
        ("00:30", False, True),
        ("03:00", False, True),
        ("05:30", False, False),
        ("06:00", True, False),
        ("14:29", True, False),
        ("14:30", True, True),
        ("04:00", True, True),
    ],
)
def test_the_clock(hhmm, history, refused):
    h, m = map(int, hhmm.split(":"))
    now = dt.datetime(2026, 12, 21, h, m, tzinfo=ET)
    if refused:
        with pytest.raises(fu_host.TryLater):
            fu_host.check_clock(now, history)
    else:
        fu_host.check_clock(now, history)


def test_a_held_backfill_lock_refuses_at_once(host, monkeypatch):
    cfg = fu_host.load_config(host.cfg)
    p = fu_host.Plan("backfill", ["backfill"], lock=True)
    monkeypatch.setattr(
        fu_host.subprocess, "run", lambda *a, **k: pytest.fail("ran while locked")
    )
    noon = dt.datetime(2026, 12, 21, 12, 0, tzinfo=ET)
    with open(
        cfg["lock_file"], "a"
    ) as other:  # as `flock -n` around norn's backfill holds it
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(fu_host.TryLater) as exc:
            fu_host.execute(p, cfg, noon)
    assert exc.value.exit_code == fu_host.EXIT_TEMPFAIL


def test_the_lock_is_held_while_fu_runs_and_its_exit_code_passes_through(
    host, monkeypatch
):
    cfg = fu_host.load_config(host.cfg)
    seen = {}

    def run(cmd):
        with open(cfg["lock_file"], "a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen["held"] = False
            except BlockingIOError:
                seen["held"] = True
        return SimpleNamespace(returncode=5)

    monkeypatch.setattr(fu_host.subprocess, "run", run)
    noon = dt.datetime(2026, 12, 21, 12, 0, tzinfo=ET)
    assert (
        fu_host.execute(fu_host.Plan("backfill", ["backfill"], lock=True), cfg, noon)
        == 5
    )
    assert seen["held"] is True


# --- configuration and identity ---------------------------------------------------
def test_configuration_must_be_roots_and_unwritable_by_others(tmp_path, monkeypatch):
    # On a stat result, since CI can neither chown a file to root nor run as root.
    f = tmp_path / "fu-host.toml"
    st = SimpleNamespace(st_uid=0, st_mode=0o100644)
    monkeypatch.setattr(Path, "stat", lambda self, **k: st)
    assert TRUSTED(f) is True
    st.st_mode = 0o100664  # group-writable
    assert TRUSTED(f) is False
    st.st_mode, st.st_uid = 0o100644, 1000  # not root's
    assert TRUSTED(f) is False


def test_an_unknown_setting_is_refused(host):
    host.cfg.write_text(host.cfg.read_text() + '\nfu_bin_extra = "/bin/sh"\n')
    with pytest.raises(fu_host.Refused):
        fu_host.load_config(host.cfg)


def test_without_sudo_nothing_runs(host, capsys, monkeypatch):
    monkeypatch.setattr(fu_host.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(fu_host.subprocess, "run", lambda *a, **k: pytest.fail("ran"))
    code = fu_host.main(
        [
            "backfill",
            "--model-file",
            "us_equity_v1@3",
            "--from",
            "2025-01-02",
            "--to",
            "2025-12-31",
        ],
        config_path=host.cfg,
    )
    assert (
        code == fu_host.EXIT_REFUSED
        and "sudo" in json.loads(capsys.readouterr().out)["error"]
    )


def test_every_call_as_root_is_logged_without_the_dsn(host, capsys, monkeypatch):
    monkeypatch.setattr(fu_host.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        fu_host, "now_local", lambda cfg: dt.datetime(2026, 12, 21, 12, 0, tzinfo=ET)
    )
    monkeypatch.setattr(
        fu_host.subprocess, "run", lambda cmd: SimpleNamespace(returncode=0)
    )
    monkeypatch.setenv("SUDO_USER", "claude")
    code = fu_host.main(
        [
            "backfill",
            "--model-file",
            "us_equity_v1@3",
            "--from",
            "2025-01-02",
            "--to",
            "2025-12-31",
        ],
        config_path=host.cfg,
    )
    assert code == 0
    line = json.loads((host.tmp / "fu-host.log").read_text().splitlines()[-1])
    assert line["by"] == "claude" and line["exit"] == 0
    assert "<dsn>" in line["run"] and "dsn-marker" not in json.dumps(line)


def test_only_the_installed_copy_runs_itself_again_under_sudo(monkeypatch):
    monkeypatch.setattr(fu_host.sys, "argv", [str(SCRIPT), "--show", "compute"])
    assert fu_host.reexec_allowed() is False
    monkeypatch.setattr(fu_host.os.path, "realpath", lambda p: fu_host.INSTALLED)
    assert fu_host.reexec_allowed() is True
