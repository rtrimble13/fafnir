"""The nightly regime step's shell around ``fafnir regime nightly`` (ADR 0036 §4).

The deciding is tested in test/fafnir/test_regime_nightly.py. Here the script runs
for real under bash with a stub ``fafnir`` first on PATH, and what is checked is
the plumbing an operator relies on: the step's exit status passed on unchanged,
tonight's summary in the log and never last night's, no second step while one runs,
and the unit ordered after the load and before the DQ sweep.
"""

from __future__ import annotations

import fcntl
import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
REGIME_UPDATE = REPO_ROOT / "scripts" / "regime_update.sh"
INSTALL_TIMERS = REPO_ROOT / "scripts" / "install_timers.sh"

STUB = """#!/usr/bin/env bash
echo "$*" >> "$STUB_CALLS"
case "$*" in
    "config get log_dir") echo "$STUB_LOG_DIR" ;;
    "regime nightly")
        if [ -z "${STUB_NO_SUMMARY:-}" ]; then
            echo '{"status": "'"$STUB_STATUS"'", "exit_code": '"$STUB_RC"'}' \\
                >> "$STUB_LOG_DIR/regime-nightly.jsonl"
        fi
        exit "$STUB_RC"
        ;;
esac
"""


def _env(tmp_path: Path, **extra) -> dict:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "fafnir"
    stub.write_text(STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "log"
    log.mkdir(exist_ok=True)
    env = dict(
        os.environ,
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        STUB_CALLS=str(tmp_path / "calls"),
        STUB_LOG_DIR=str(log),
        STUB_STATUS="loaded",
        STUB_RC="0",
    )
    env.update(extra)
    return env


def _regime_update(tmp_path, **extra):
    return subprocess.run(
        ["bash", str(REGIME_UPDATE)],
        env=_env(tmp_path, **extra),
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("rc", ["0", "1", "3", "4"])
def test_the_steps_exit_status_is_passed_on(tmp_path, rc):
    run = _regime_update(tmp_path, STUB_RC=rc, STUB_STATUS="x")
    assert run.returncode == int(rc)
    assert (tmp_path / "calls").read_text().splitlines() == [
        "config get log_dir",
        "regime nightly",
    ]
    if rc == "0":
        assert "==> regime_update finished" in run.stdout
    else:
        assert f"the regime step stopped (exit {rc})" in run.stdout


def test_tonights_summary_goes_in_the_log_and_never_last_nights(tmp_path):
    run = _regime_update(tmp_path, STUB_STATUS="nothing_to_do")
    assert 'SUMMARY {"status": "nothing_to_do"' in run.stdout
    run = _regime_update(tmp_path, STUB_NO_SUMMARY="1", STUB_RC="1")
    assert "SUMMARY" not in run.stdout
    assert "no summary was written tonight" in run.stdout


def test_a_second_step_does_not_start_while_one_runs(tmp_path):
    env = _env(tmp_path)
    lock = Path(env["STUB_LOG_DIR"]) / "regime_update.lock"
    with lock.open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run = subprocess.run(
            ["bash", str(REGIME_UPDATE)], env=env, capture_output=True, text=True
        )
    assert run.returncode == 1
    assert "another regime step holds" in run.stdout
    assert "regime nightly" not in (tmp_path / "calls").read_text()


def test_the_unit_runs_after_the_load_and_before_the_sweep(tmp_path):
    run = subprocess.run(
        ["bash", str(INSTALL_TIMERS), "--dry-run", "--force", "regime", "dq"],
        env=dict(
            os.environ,
            FAFNIR_HOME=str(REPO_ROOT),
            FAFNIR_ENV_FILE=str(tmp_path / "absent.env"),
        ),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    units = run.stdout.split("----- ")
    service = next(
        u for u in units if u.startswith("/etc/systemd/system/fafnir-regime.service")
    )
    timer = next(
        u for u in units if u.startswith("/etc/systemd/system/fafnir-regime.timer")
    )
    dq = next(u for u in units if u.startswith("/etc/systemd/system/fafnir-dq.service"))
    assert "After=postgresql.service fafnir-daily.service" in service
    assert "Before=fafnir-dq.service" in service
    assert f"ExecStart={REPO_ROOT}/scripts/regime_update.sh" in service
    assert "OnCalendar=Mon..Fri 22:50 America/New_York" in timer
    assert "RandomizedDelaySec=0" in timer
    assert "fafnir-regime.service" in dq.split("After=", 1)[1].splitlines()[0]
