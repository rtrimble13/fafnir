"""
`scripts/agent_host.py`, the wrapper through which the operations agent runs `fu`,
`norn`, `dismal`, keyed fafnir commands, a night's re-run and a deploy on the host
(fu#60; ADR 0010, amendments 2026-12-21). Its fu verbs are the first release's
`fu-host`, which is still installed under that name.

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
SCRIPT = REPO_ROOT / "scripts" / "agent_host.py"

spec = importlib.util.spec_from_file_location("agent_host", SCRIPT)
ah = importlib.util.module_from_spec(spec)
sys.modules["agent_host"] = ah  # dataclasses look their module up
spec.loader.exec_module(ah)

ET = ZoneInfo("America/New_York")
TRUSTED = ah.trusted  # the real check; the host fixture replaces it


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
    norn_art = tmp_path / "forecast-artifacts"
    (norn_art / "models").mkdir(parents=True)
    norn_models = tmp_path / "opt-norn-models"
    norn_models.mkdir()
    regime = tmp_path / "regime-artifacts"  # the operator's, with the read ACL
    (regime / "models").mkdir(parents=True)
    pin = tmp_path / "opt-fafnir" / "src" / "fafnir" / "sources"
    pin.mkdir(parents=True)
    (pin / "dismal.py").write_text('DISMAL_RELEASE = "0.2.1"\n')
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
                f'norn_artifact_dir = "{norn_art}"',
                f'norn_state_dir = "{tmp_path / "norn-state"}"',
                f'norn_models_dir = "{norn_models}"',
                f'fafnir_home = "{tmp_path / "opt-fafnir"}"',
                f'fu_home = "{tmp_path / "opt-fu"}"',
                f'norn_home = "{tmp_path / "opt-norn"}"',
                f'regime_artifact_dir = "{tmp_path / "regime-artifacts"}"',
            ]
        )
    )
    # CI does not run as root, so the file it wrote is not root's.
    monkeypatch.setattr(ah, "trusted", lambda p: True)
    return SimpleNamespace(
        tmp=tmp_path,
        art=art,
        fu_models=fu_models,
        norn_art=norn_art,
        norn_models=norn_models,
        regime=regime,
        cfg=cfg,
    )


def show(host, capsys, *argv, tool="fu"):
    code = ah.main(["--show", *argv], config_path=host.cfg, tool=tool)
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
    assert code == ah.EXIT_REFUSED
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
    assert code == ah.EXIT_REFUSED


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
    assert code == ah.EXIT_REFUSED, out


def test_a_symlink_in_the_models_folder_is_refused(host, capsys):
    target = _model(host.tmp / "elsewhere.json", "published")
    (host.art / "models" / "link.json").symlink_to(target)
    code, _ = show(host, capsys, "export", "link.json")
    assert code == ah.EXIT_REFUSED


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
        ah.DEFAULTS,
        env_file=str(host.tmp / "absent.env"),
        dsn="host=/run user=fu_app",
    )
    assert ah.dsn(cfg) == "host=/run user=fu_app"


def test_publish_takes_exactly_one_of_dry_run_and_yes(host, capsys):
    _model(host.art / "models" / "us_equity_v1-4.json", "draft")
    assert show(host, capsys, "publish", "us_equity_v1-4.json")[0] == ah.EXIT_REFUSED
    assert (
        show(host, capsys, "publish", "us_equity_v1-4.json", "--dry-run", "--yes")[0]
        == ah.EXIT_REFUSED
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
    assert show(host, capsys, "diagnose", "../etc")[0] == ah.EXIT_REFUSED
    assert (
        show(host, capsys, "diagnose", run_id)[0] == ah.EXIT_REFUSED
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
    assert code == ah.EXIT_REFUSED and "never replaced" in out["error"]


def test_stage_model_copies_with_the_service_users_ownership(host, monkeypatch):
    src = _model(host.fu_models / "m.json", "draft")
    dst = host.art / "models" / "new" / "m.json"
    owners = []
    monkeypatch.setattr(ah.os, "chown", lambda p, u, g: owners.append(Path(p).parent))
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
    ah.stage(dict(ah.DEFAULTS), src, dst)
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
        with pytest.raises(ah.TryLater):
            ah.check_clock(now, history)
    else:
        ah.check_clock(now, history)


def test_a_held_backfill_lock_refuses_at_once(host, monkeypatch):
    cfg = ah.load_config(host.cfg)
    p = ah.Plan("backfill", ["backfill"], lock=True)
    monkeypatch.setattr(
        ah.subprocess, "run", lambda *a, **k: pytest.fail("ran while locked")
    )
    noon = dt.datetime(2026, 12, 21, 12, 0, tzinfo=ET)
    with open(
        cfg["lock_file"], "a"
    ) as other:  # as `flock -n` around norn's backfill holds it
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ah.TryLater) as exc:
            ah.execute(p, cfg, noon)
    assert exc.value.exit_code == ah.EXIT_TEMPFAIL


def test_the_lock_is_held_while_fu_runs_and_its_exit_code_passes_through(
    host, monkeypatch
):
    cfg = ah.load_config(host.cfg)
    seen = {}

    def run(cmd):
        with open(cfg["lock_file"], "a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen["held"] = False
            except BlockingIOError:
                seen["held"] = True
        return SimpleNamespace(returncode=5)

    monkeypatch.setattr(ah.subprocess, "run", run)
    noon = dt.datetime(2026, 12, 21, 12, 0, tzinfo=ET)
    assert ah.execute(ah.Plan("backfill", ["backfill"], lock=True), cfg, noon) == 5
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
    with pytest.raises(ah.Refused):
        ah.load_config(host.cfg)


def test_without_sudo_nothing_runs(host, capsys, monkeypatch):
    monkeypatch.setattr(ah.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(ah.subprocess, "run", lambda *a, **k: pytest.fail("ran"))
    code = ah.main(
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
        tool="fu",
    )
    assert (
        code == ah.EXIT_REFUSED
        and "sudo" in json.loads(capsys.readouterr().out)["error"]
    )


def test_every_call_as_root_is_logged_without_the_dsn(host, capsys, monkeypatch):
    monkeypatch.setattr(ah.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        ah, "now_local", lambda cfg: dt.datetime(2026, 12, 21, 12, 0, tzinfo=ET)
    )
    monkeypatch.setattr(ah.subprocess, "run", lambda cmd: SimpleNamespace(returncode=0))
    monkeypatch.setenv("SUDO_USER", "claude")
    code = ah.main(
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
        tool="fu",
    )
    assert code == 0
    line = json.loads((host.tmp / "fu-host.log").read_text().splitlines()[-1])
    assert line["by"] == "claude" and line["exit"] == 0
    assert "<dsn>" in line["run"] and "dsn-marker" not in json.dumps(line)


def test_only_the_installed_copies_run_themselves_again_under_sudo(monkeypatch):
    monkeypatch.setattr(ah.sys, "argv", [str(SCRIPT), "--show", "fu", "compute"])
    assert ah.reexec_allowed() is False
    for path, tool in ah.INSTALLED.items():
        monkeypatch.setattr(ah.os.path, "realpath", lambda p, path=path: path)
        assert ah.reexec_allowed() is True and ah.invoked_as() == path
    assert ah.INSTALLED["/usr/local/sbin/fu-host"] == "fu"


# --- fafnir-host: norn ------------------------------------------------------------
def test_norn_takes_its_models_by_flag_and_the_realized_set(host, capsys):
    code, out = show(
        host,
        capsys,
        "norn",
        "backfill",
        "--model",
        "us_vol_v1@1",
        "--from",
        "2025-01-02",
        "--to",
        "2025-12-31",
        "--workers",
        "4",
        tool=None,
    )
    assert code == 0
    run = out["run"]
    assert "/opt/norn/.venv/bin/norn --format json backfill" in run
    assert "--model us_vol_v1@1" in run and "--workers 4" in run
    assert f"--out {host.norn_art}" in run and "dsn-marker" not in run
    code, out = show(
        host,
        capsys,
        "norn",
        "backfill",
        "--model",
        "realized",
        "--from",
        "2025-01-02",
        "--to",
        "2025-12-31",
        tool=None,
    )
    assert code == 0 and "--realized" in out["run"]
    # norn exits 2 on --state-dir for anything but a volatility model (2026-12-29)
    assert "--state-dir" in run and "--state-dir" not in out["run"]


def test_a_recompute_is_a_history_of_fu_only(host, capsys):
    """It moves the chain every later run continues, however short its range: the
    owner's decision, so never on the bounded `backfill` (fu#71)."""
    model = ("--model-file", "us_equity_v1@3", "--recompute")
    dates = ("--from", "2003-01-02", "--to", "2004-12-31")
    code, out = show(host, capsys, "backfill-history", *model, *dates)
    assert (
        code == 0
        and "backfill --chunk year --recompute --from 2003-01-02" in out["run"]
    )
    code, out = show(host, capsys, "backfill-history", *model[:2], *dates)
    assert code == 0 and "--recompute" not in out["run"]
    for argv in (
        ("fu", "backfill", *model, *dates),
        ("norn", "backfill-history", "--model", "us_vol_v1@1", "--recompute", *dates),
    ):
        with pytest.raises(SystemExit) as refused:
            show(host, capsys, *argv, tool=None)
        assert refused.value.code == 2
        capsys.readouterr()


def test_norn_keeps_fus_limits(host, capsys):
    long = ("--from", "1999-01-04", "--to", "2001-12-31")
    code, _ = show(
        host, capsys, "norn", "backfill", "--model", "us_vol_v1@1", *long, tool=None
    )
    assert code == ah.EXIT_REFUSED
    code, _ = show(
        host,
        capsys,
        "norn",
        "backfill-history",
        "--model",
        "us_vol_v1@1",
        *long,
        tool=None,
    )
    assert code == 0
    code, _ = show(
        host,
        capsys,
        "norn",
        "backfill",
        "--model",
        "us_vol_v1@1",
        "--from",
        "2025-01-02",
        "--to",
        "2025-12-31",
        "--workers",
        "64",
        tool=None,
    )
    assert code == ah.EXIT_REFUSED


def test_norn_score_takes_run_ids_in_its_folder_and_months(host, capsys):
    run_id = "0b9c3c5e-7f7a-4d1e-9a51-2f6c0d9e8a11"
    (host.norn_art / run_id).mkdir()
    (host.norn_art / run_id / "manifest.json").write_text("{}")
    code, out = show(
        host,
        capsys,
        "norn",
        "score",
        "--as-of",
        "2026-12-18",
        "--artifact",
        run_id,
        "--from",
        "2026-10",
        "--to",
        "2026-11",
        tool=None,
    )
    assert code == 0
    assert f"--artifact {host.norn_art / run_id}" in out["run"]
    assert "--from 2026-10 --to 2026-11" in out["run"]
    code, _ = show(
        host,
        capsys,
        "norn",
        "score",
        "--as-of",
        "2026-12-18",
        "--from",
        "2026-13",
        tool=None,
    )
    assert code == ah.EXIT_REFUSED


def test_norn_stages_and_publishes_from_its_own_folders(host, capsys):
    _model(host.norn_models / "us_vol_v1-2.json", "draft")
    code, out = show(host, capsys, "norn", "stage-model", "us_vol_v1-2.json", tool=None)
    assert (
        code == 0 and str(host.norn_art / "models" / "us_vol_v1-2.json") in out["run"]
    )
    _model(host.norn_art / "models" / "us_vol_v1-2.json", "draft")
    code, out = show(
        host, capsys, "norn", "publish", "us_vol_v1-2.json", "--yes", tool=None
    )
    assert code == 0 and out["run"].endswith(
        "model publish " + str(host.norn_art / "models" / "us_vol_v1-2.json") + " --yes"
    )
    code, out = show(host, capsys, "norn", "export", "us_vol_v1-2.json", tool=None)
    assert "--sic-map" not in out["run"]


# --- fafnir-host: dismal and fafnir -------------------------------------------------
def test_dismal_runs_with_the_keys_file_and_never_its_config(host, capsys):
    code, out = show(host, capsys, "dismal", "fred", "data", "UNRATE", tool=None)
    assert code == 0
    assert "EnvironmentFile=" in out["run"] and out["run"].endswith(
        "dismal fred data UNRATE"
    )
    for bad in (
        ["config"],
        ["fred", "config"],
        ["bls", "doctor"],
        ["fred", "cache", "clear"],
    ):
        assert show(host, capsys, "dismal", *bad, tool=None)[0] == ah.EXIT_REFUSED


def test_fafnir_runs_with_the_env_file_in_its_checkout(host, capsys):
    code, out = show(
        host, capsys, "fafnir", "ingest", "prices", "--symbols", "AAPL", tool=None
    )
    assert code == 0
    run = out["run"]
    assert "EnvironmentFile=" in run and "--uid=fafnir" in run
    assert run.endswith("/opt/fafnir/.venv/bin/fafnir ingest prices --symbols AAPL")


@pytest.mark.parametrize(
    "argv",
    [
        ["db", "rollback"],
        ["security", "descope", "--kind", "x"],
        ["config", "get", "x"],
    ],
)
def test_fafnir_never_runs_what_is_denied(host, capsys, argv):
    code, out = show(host, capsys, "fafnir", *argv, tool=None)
    assert code == ah.EXIT_REFUSED and "never" in out["error"]


# --- fafnir-host: night and deploy ---------------------------------------------------
def test_night_starts_the_unit_and_only_the_nights(host, capsys):
    code, out = show(host, capsys, "night", "factors", tool=None)
    assert (
        code == 0 and out["run"] == "systemctl start --no-block fafnir-factors.service"
    )
    with pytest.raises(SystemExit):
        ah.main(["--show", "night", "dump"], config_path=host.cfg, tool=None)


def test_deploy_installs_only_a_released_tag(host, capsys):
    code, out = show(host, capsys, "deploy", "fu", "v0.27.0", tool=None)
    assert code == 0 and out["lock"] is True
    run = out["run"]
    assert "merge-base --is-ancestor refs/tags/v0.27.0 FETCH_HEAD" in run
    assert run.index("diff --quiet HEAD") < run.index("checkout --quiet v0.27.0")
    assert show(host, capsys, "deploy", "fu", "main", tool=None)[0] == ah.EXIT_REFUSED
    assert show(host, capsys, "deploy", "fu", "v1.2", tool=None)[0] == ah.EXIT_REFUSED


def test_deploy_of_fafnir_fast_forwards_and_dismal_follows_the_pin(host, capsys):
    code, out = show(host, capsys, "deploy", "fafnir", "v3.76.0", tool=None)
    assert code == 0 and "merge --ff-only --quiet refs/tags/v3.76.0" in out["run"]
    assert show(host, capsys, "deploy", "dismal", "v0.2.1", tool=None)[0] == 0
    code, out = show(host, capsys, "deploy", "dismal", "v0.3.0", tool=None)
    assert code == ah.EXIT_REFUSED and "pins dismal 0.2.1" in out["error"]


def test_a_fafnir_deploy_reaches_the_duk_of_fu_and_norn(host, capsys):
    for tool in ("fu", "norn"):
        venv = host.tmp / f"opt-{tool}" / ".venv" / "bin"
        venv.mkdir(parents=True)
        (venv / "pip").write_text("")
    code, out = show(host, capsys, "deploy", "fafnir", "v3.76.0", tool=None)
    run = out["run"]
    fafnir = str(host.tmp / "opt-fafnir")
    for tool in ("fu", "norn"):
        assert f"{host.tmp}/opt-{tool}/.venv/bin/pip install --quiet -e {fafnir}" in run
    assert run.index("merge --ff-only") < run.index("opt-norn/.venv/bin/pip")


def test_deploy_waits_for_a_running_night(host, monkeypatch):
    cfg = ah.load_config(host.cfg)
    p = ah.plan(ah.parser().parse_args(["deploy", "fu", "v0.27.0"]), cfg)
    monkeypatch.setattr(ah, "units_running", lambda: ["fafnir-factors"])
    monkeypatch.setattr(ah, "run_steps", lambda steps: pytest.fail("deployed"))
    with pytest.raises(ah.TryLater):
        ah.execute(p, cfg, dt.datetime(2026, 12, 21, 12, 0, tzinfo=ET))


def test_a_failed_step_stops_the_deploy(monkeypatch, capsys):
    ran = []

    def run(cmd):
        ran.append(cmd)
        return SimpleNamespace(returncode=1 if len(ran) == 2 else 0)

    monkeypatch.setattr(ah.subprocess, "run", run)
    assert ah.run_steps([["a"], ["b"], ["c"]]) == 1
    assert ran == [["a"], ["b"]]


# --- fu's regime model (fu ADR 0012) ------------------------------------------
def _regime(host, name="us_cycle_v1-1.json", status="draft"):
    return _model(host.regime / "models" / name, status)


def test_regime_new_writes_a_new_file_in_the_regime_models_folder(host, capsys):
    code, out = show(
        host, capsys, "regime", "new", "--version", "1", "--out", "us_cycle_v1-1.json"
    )
    assert code == 0 and out["lock"] is False
    run = out["run"]
    assert "/opt/fu/.venv/bin/fu --format json regime new --version 1" in run
    assert f"--out {host.regime / 'models' / 'us_cycle_v1-1.json'}" in run
    assert "--dsn" not in run  # a draft is a file: nothing is read
    _regime(host)
    code, out = show(
        host, capsys, "regime", "new", "--version", "1", "--out", "us_cycle_v1-1.json"
    )
    assert code == ah.EXIT_REFUSED and "never overwritten" in out["error"]
    code, out = show(
        host,
        capsys,
        "regime",
        "new",
        "--from",
        "us_cycle_v1-1.json",
        "--version",
        "2",
        "--set",
        "estimation.sigma_floor=1e-5",
        "--out",
        "us_cycle_v1-2.json",
    )
    assert code == 0
    assert f"--from {host.regime / 'models' / 'us_cycle_v1-1.json'}" in out["run"]
    assert "--set estimation.sigma_floor=1e-5" in out["run"]


@pytest.mark.parametrize(
    "argv",
    [
        ["--version", "1", "--out", "../x.json"],
        ["--version", "1", "--out", "/etc/fafnir/regime/x.json"],
        ["--version", "1 2", "--out", "x.json"],
        ["--version", "1", "--name", "Us Cycle", "--out", "x.json"],
        ["--version", "1", "--set", "a b", "--out", "x.json"],
        ["--version", "1", "--from", "absent.json", "--out", "x.json"],
    ],
)
def test_regime_new_refuses_paths_and_malformed_values(host, capsys, argv):
    assert show(host, capsys, "regime", "new", *argv)[0] == ah.EXIT_REFUSED


def test_a_regime_draft_runs_as_research_in_its_own_folder(host, capsys):
    _regime(host)
    research = host.regime / "research" / "runs" / "us_cycle_v1-1"
    code, out = show(
        host,
        capsys,
        "regime",
        "backfill",
        "--model-file",
        "us_cycle_v1-1.json",
        "--from",
        "2025-01-02",
        "--to",
        "2026-12-01",
    )
    assert code == 0 and out["lock"] is True
    run = out["run"]
    assert run.startswith("systemd-run ") and "MemoryMax=4G" in run
    assert "--run-type research" in run and f"--out {research}" in run
    assert "dsn-marker" not in run and "--dsn '<dsn>'" in run
    code, out = show(
        host,
        capsys,
        "regime",
        "compute",
        "--model-file",
        "us_cycle_v1-1.json",
        "--as-of",
        "2026-12-01",
    )
    assert code == 0
    assert "regime compute --as-of 2026-12-01" in out["run"]
    assert "--run-type research" in out["run"] and f"--out {research}" in out["run"]


def test_a_published_regime_backfill_reaches_the_folder_fafnir_loads(host, capsys):
    _regime(host, status="published")
    code, out = show(
        host,
        capsys,
        "regime",
        "backfill",
        "--model-file",
        "us_cycle_v1-1.json",
        "--from",
        "2025-01-02",
        "--to",
        "2026-12-01",
    )
    assert code == 0
    run = out["run"]
    assert "--run-type backfill" in run and f"--out {host.regime}" in run + " "
    assert "research" not in run
    # but a compute is research whatever the status
    code, out = show(
        host,
        capsys,
        "regime",
        "compute",
        "--model-file",
        "us_cycle_v1-1.json",
        "--as-of",
        "2026-12-01",
    )
    assert "--run-type research" in out["run"]


def test_the_lag_rule_option_is_for_research_runs_only(host, capsys):
    args = ["--model-file", "us_cycle_v1-1.json", "--include-lag-rule"]
    dates = ["--from", "2025-01-02", "--to", "2026-12-01"]
    _regime(host)
    code, out = show(host, capsys, "regime", "backfill", *args, *dates)
    assert code == 0 and "--run-type research --include-lag-rule" in out["run"]
    code, out = show(host, capsys, "regime", "compute", *args, "--as-of", "2025-01-02")
    assert code == 0 and "--include-lag-rule" in out["run"]
    _regime(host, status="published")
    code, out = show(host, capsys, "regime", "backfill", *args, *dates)
    assert code == ah.EXIT_REFUSED and "research runs" in out["error"]


def test_a_regime_history_needs_backfill_history(host, capsys):
    _regime(host)
    args = ["--model-file", "us_cycle_v1-1.json", "--from", "1970-01-02"]
    args += ["--to", "2026-12-01"]
    code, out = show(host, capsys, "regime", "backfill", *args)
    assert code == ah.EXIT_REFUSED and "backfill-history" in out["error"]
    code, out = show(host, capsys, "regime", "backfill-history", *args)
    assert (
        code == 0
        and out["lock"] is True
        and "regime backfill --from 1970" in out["run"]
    )


def test_regime_evaluate_reads_the_files_research_runs_and_never_overwrites(
    host, capsys
):
    _regime(host)
    argv = ["regime", "evaluate", "--model-file", "us_cycle_v1-1.json"]
    code, out = show(host, capsys, *argv, "--out", "review1")
    assert code == ah.EXIT_REFUSED and "backfill the model file first" in out["error"]
    research = host.regime / "research" / "runs" / "us_cycle_v1-1"
    research.mkdir(parents=True)
    code, out = show(
        host, capsys, *argv, "--out", "review1", "--nber", "USREC", "--level", "0.5"
    )
    assert code == 0 and out["lock"] is False
    run = out["run"]
    evals = host.regime / "research" / "evaluations"
    assert f"--runs {research}" in run and "--nber USREC --level 0.5" in run
    assert f"--out {evals / 'review1'} --report {evals / 'review1.md'}" in run
    assert "dsn-marker" not in run
    for bad in ("../x", "a/b"):
        assert show(host, capsys, *argv, "--out", bad)[0] == ah.EXIT_REFUSED
    assert show(host, capsys, *argv, "--out", "r", "--level", "1")[0] == ah.EXIT_REFUSED
    assert "--confirm-months" not in run
    two = [*argv, "--out", "r", "--level", "0.8", "--confirm-months"]
    code, out = show(host, capsys, *two, "2")
    assert code == 0 and "--level 0.8 --confirm-months 2" in out["run"]
    assert show(host, capsys, *two, "0")[0] == ah.EXIT_REFUSED
    evals.mkdir()
    (evals / "review1.md").write_text("x")
    code, out = show(host, capsys, *argv, "--out", "review1")
    assert code == ah.EXIT_REFUSED and "never overwritten" in out["error"]


def test_regime_publish_takes_exactly_one_of_dry_run_and_yes(host, capsys):
    _regime(host)
    argv = ["regime", "publish", "us_cycle_v1-1.json"]
    assert show(host, capsys, *argv)[0] == ah.EXIT_REFUSED
    assert show(host, capsys, *argv, "--dry-run", "--yes")[0] == ah.EXIT_REFUSED
    code, out = show(host, capsys, *argv, "--yes")
    path = host.regime / "models" / "us_cycle_v1-1.json"
    assert code == 0 and out["run"].endswith(f"regime publish {path} --yes")


def test_a_regime_model_file_is_one_in_its_folder_and_no_other(host, capsys):
    _model(host.art / "models" / "us_cycle_v1-1.json", "draft")  # the factor folder
    code, out = show(
        host,
        capsys,
        "regime",
        "compute",
        "--model-file",
        "us_cycle_v1-1.json",
        "--as-of",
        "2026-12-01",
    )
    assert code == ah.EXIT_REFUSED and "regime new" in out["error"]
    (host.regime / "models" / "link.json").symlink_to(
        host.art / "models" / "us_cycle_v1-1.json"
    )
    code, _ = show(
        host,
        capsys,
        "regime",
        "compute",
        "--model-file",
        "link.json",
        "--as-of",
        "2026-12-01",
    )
    assert code == ah.EXIT_REFUSED


def test_without_the_operators_regime_folder_nothing_runs(host, capsys):
    import shutil as _sh

    _sh.rmtree(host.regime)
    code, out = show(
        host, capsys, "regime", "new", "--version", "1", "--out", "us_cycle_v1-1.json"
    )
    assert code == ah.EXIT_REFUSED and "the operator creates it" in out["error"]


def test_fafnir_host_takes_the_regime_verbs_under_fu(host, capsys):
    _regime(host)
    code = ah.main(
        ["--show", "fu", "regime", "publish", "us_cycle_v1-1.json", "--dry-run"],
        config_path=host.cfg,
    )
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["run"].endswith("--dry-run")
