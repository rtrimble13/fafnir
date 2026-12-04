"""The nightly factor step's shell around ``fafnir factor nightly`` (ADR 0029, M10).

The deciding is tested in test/fafnir/test_factor_nightly.py. Here the scripts run
for real under bash with a stub ``fafnir`` first on PATH, and what is checked is
the plumbing an operator relies on: the step's exit status passed on unchanged,
tonight's summary in the log and never last night's, no second step while one runs,
the units ordered after the load and before the DQ sweep with their memory cap, and
the monitor turning the status's "!!" lines into problems.
"""

from __future__ import annotations

import fcntl
import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
FACTOR_UPDATE = REPO_ROOT / "scripts" / "factor_update.sh"
INSTALL_TIMERS = REPO_ROOT / "scripts" / "install_timers.sh"
MONITOR = REPO_ROOT / "scripts" / "monitor.sh"

STUB = """#!/usr/bin/env bash
echo "$*" >> "$STUB_CALLS"
case "$*" in
    "config get log_dir") echo "$STUB_LOG_DIR" ;;
    "factor nightly")
        if [ -z "${STUB_NO_SUMMARY:-}" ]; then
            echo '{"status": "'"$STUB_STATUS"'", "exit_code": '"$STUB_RC"'}' \\
                >> "$STUB_LOG_DIR/factor-nightly.jsonl"
        fi
        exit "$STUB_RC"
        ;;
    factor\\ status*) printf '%b' "$STUB_STATUS_OUT" ;;
esac
"""


def _stub(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "fafnir"
    stub.write_text(STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    return bin_dir


def _env(tmp_path: Path, **extra) -> dict:
    log = tmp_path / "log"
    log.mkdir(exist_ok=True)
    env = dict(
        os.environ,
        PATH=f"{_stub(tmp_path)}{os.pathsep}{os.environ['PATH']}",
        STUB_CALLS=str(tmp_path / "calls"),
        STUB_LOG_DIR=str(log),
        STUB_STATUS="loaded",
        STUB_RC="0",
        STUB_STATUS_OUT="",
        FAFNIR_ENV_FILE=str(tmp_path / "absent.env"),
    )
    env.update(extra)
    return env


def _factor_update(tmp_path, **extra):
    return subprocess.run(
        ["bash", str(FACTOR_UPDATE)],
        env=_env(tmp_path, **extra),
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("rc", ["0", "1", "3", "4"])
def test_the_steps_exit_status_is_passed_on(tmp_path, rc):
    run = _factor_update(tmp_path, STUB_RC=rc, STUB_STATUS="x")
    assert run.returncode == int(rc)
    assert (tmp_path / "calls").read_text().splitlines() == [
        "config get log_dir",
        "factor nightly",
    ]
    if rc == "0":
        assert "==> factor_update finished" in run.stdout
    else:
        assert f"the factor step stopped (exit {rc})" in run.stdout


def test_tonights_summary_goes_in_the_log_and_never_last_nights(tmp_path):
    run = _factor_update(tmp_path, STUB_STATUS="loaded_with_breaches")
    assert 'SUMMARY {"status": "loaded_with_breaches"' in run.stdout
    # A night that wrote nothing (killed, say) must not repeat the last line.
    run = _factor_update(tmp_path, STUB_NO_SUMMARY="1", STUB_RC="1")
    assert "SUMMARY" not in run.stdout
    assert "no summary was written tonight" in run.stdout


def test_a_second_step_does_not_start_while_one_runs(tmp_path):
    env = _env(tmp_path)
    lock = Path(env["STUB_LOG_DIR"]) / "factor_update.lock"
    with lock.open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run = subprocess.run(
            ["bash", str(FACTOR_UPDATE)], env=env, capture_output=True, text=True
        )
    assert run.returncode == 1
    assert "another factor step holds" in run.stdout
    assert "factor nightly" not in (tmp_path / "calls").read_text()


def test_the_units_run_after_the_load_before_the_sweep_under_a_memory_cap(tmp_path):
    run = subprocess.run(
        ["bash", str(INSTALL_TIMERS), "--dry-run", "--force", "factors", "dq"],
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
    factors = next(
        u for u in units if u.startswith("/etc/systemd/system/fafnir-factors.service")
    )
    timer = next(
        u for u in units if u.startswith("/etc/systemd/system/fafnir-factors.timer")
    )
    dq = next(u for u in units if u.startswith("/etc/systemd/system/fafnir-dq.service"))
    assert "After=postgresql.service fafnir-daily.service" in factors
    assert "Before=fafnir-dq.service" in factors
    assert "MemoryMax=2G" in factors
    assert f"ExecStart={REPO_ROOT}/scripts/factor_update.sh" in factors
    # After fafnir-daily's latest start (22:30 + 300 s), before fafnir-dq's (23:00).
    assert "OnCalendar=Mon..Fri 22:50 America/New_York" in timer
    assert "RandomizedDelaySec=0" in timer
    assert "After=postgresql.service fafnir-daily.service fafnir-factors.service" in dq


def test_the_monitor_reports_each_problem_the_status_finds(tmp_path):
    out = "Price load complete through : 2026-12-02\\n!! us_equity_v1.1 is behind\\n"
    run = subprocess.run(
        ["bash", str(MONITOR), "factors"],
        env=_env(tmp_path, STUB_STATUS_OUT=out),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 1
    assert "factors: us_equity_v1.1 is behind" in run.stdout

    clean = "Price load complete through : 2026-12-02\\n"
    run = subprocess.run(
        ["bash", str(MONITOR), "factors"],
        env=_env(tmp_path, STUB_STATUS_OUT=clean),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stdout
