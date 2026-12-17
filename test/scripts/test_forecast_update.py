"""The nightly forecast step's shell around ``fafnir forecast nightly`` (ADR 0043).

The deciding is tested in test/fafnir/test_forecast_nightly.py. Here the script
runs for real under bash with a stub ``fafnir`` (and a stub ``systemctl``) first on
PATH, and what is checked is the plumbing an operator relies on: the step's exit
status passed on unchanged, tonight's summary in the log and never last night's, no
second step while one runs, how tonight's DQ sweep ended passed to the step, and
the units ordered after the sweep under their memory cap and timeout.
"""

from __future__ import annotations

import fcntl
import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
FORECAST_UPDATE = REPO_ROOT / "scripts" / "forecast_update.sh"
INSTALL_TIMERS = REPO_ROOT / "scripts" / "install_timers.sh"
MONITOR = REPO_ROOT / "scripts" / "monitor.sh"

STUB = """#!/usr/bin/env bash
echo "$*" >> "$STUB_CALLS"
case "$*" in
    "config get log_dir") echo "$STUB_LOG_DIR" ;;
    "forecast nightly"*)
        if [ -z "${STUB_NO_SUMMARY:-}" ]; then
            echo '{"status": "'"$STUB_STATUS"'", "exit_code": '"$STUB_RC"'}' \\
                >> "$STUB_LOG_DIR/forecast-nightly.jsonl"
        fi
        exit "$STUB_RC"
        ;;
    forecast\\ status*) printf '%b' "$STUB_STATUS_OUT" ;;
esac
"""

SYSTEMCTL = """#!/usr/bin/env bash
case "$*" in
    *"-p Result "*) echo "$STUB_DQ_RESULT" ;;
    *"-p ExecMainExitTimestamp "*) echo "$STUB_DQ_EXITED" ;;
esac
"""


def _stub(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, text in (("fafnir", STUB), ("systemctl", SYSTEMCTL)):
        stub = bin_dir / name
        stub.write_text(text)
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
        STUB_DQ_RESULT="success",
        STUB_DQ_EXITED="",
        STUB_STATUS_OUT="",
        FAFNIR_ENV_FILE=str(tmp_path / "absent.env"),
    )
    env.pop("FAFNIR_DQ_SWEEP", None)
    env.update(extra)
    return env


def _forecast_update(tmp_path, **extra):
    return subprocess.run(
        ["bash", str(FORECAST_UPDATE)],
        env=_env(tmp_path, **extra),
        capture_output=True,
        text=True,
        timeout=60,
    )


def _calls(tmp_path) -> list[str]:
    return (tmp_path / "calls").read_text().splitlines()


@pytest.mark.parametrize("rc", ["0", "1", "2", "3", "4"])
def test_the_steps_exit_status_is_passed_on(tmp_path, rc):
    run = _forecast_update(tmp_path, STUB_RC=rc, STUB_STATUS="x")
    assert run.returncode == int(rc)
    assert _calls(tmp_path) == [
        "config get log_dir",
        "forecast nightly --dq-sweep not_run",
    ]
    if rc == "0":
        assert "==> forecast_update finished" in run.stdout
    else:
        assert f"the forecast step stopped (exit {rc})" in run.stdout


def test_tonights_summary_goes_in_the_log_and_never_last_nights(tmp_path):
    run = _forecast_update(tmp_path, STUB_STATUS="nothing_to_do")
    assert 'SUMMARY {"status": "nothing_to_do"' in run.stdout
    # A night that wrote nothing (killed, say) must not repeat the last line.
    run = _forecast_update(tmp_path, STUB_NO_SUMMARY="1", STUB_RC="1")
    assert "SUMMARY" not in run.stdout
    assert "no summary was written tonight" in run.stdout


def test_a_second_step_does_not_start_while_one_runs(tmp_path):
    env = _env(tmp_path)
    lock = Path(env["STUB_LOG_DIR"]) / "forecast_update.lock"
    with lock.open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run = subprocess.run(
            ["bash", str(FORECAST_UPDATE)], env=env, capture_output=True, text=True
        )
    assert run.returncode == 1
    assert "another forecast step holds" in run.stdout
    assert not any("forecast nightly" in c for c in _calls(tmp_path))


@pytest.mark.parametrize(
    "result, exited, sweep",
    [
        ("success", "now", "succeeded"),
        ("exit-code", "now", "failed"),
        ("timeout", "now", "failed"),
        # The unit last ran yesterday: tonight's sweep did not run.
        ("success", "26 hours ago", "not_run"),
        # Never ran (an empty timestamp).
        ("success", "", "not_run"),
    ],
)
def test_tonights_sweep_is_passed_to_the_step(tmp_path, result, exited, sweep):
    stamp = ""
    if exited:
        stamp = subprocess.run(
            ["date", "-d", exited, "+%a %Y-%m-%d %H:%M:%S %Z"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    run = _forecast_update(tmp_path, STUB_DQ_RESULT=result, STUB_DQ_EXITED=stamp)
    assert run.returncode == 0, run.stdout
    assert f"forecast nightly --dq-sweep {sweep}" in _calls(tmp_path)


def test_the_operator_can_name_the_sweep(tmp_path):
    _forecast_update(tmp_path, FAFNIR_DQ_SWEEP="failed")
    assert "forecast nightly --dq-sweep failed" in _calls(tmp_path)


def test_the_unit_runs_after_the_sweep_under_its_cap_and_timeout(tmp_path):
    run = subprocess.run(
        ["bash", str(INSTALL_TIMERS), "--dry-run", "--force", "dq", "forecasts"],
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
        u for u in units if u.startswith("/etc/systemd/system/fafnir-forecasts.service")
    )
    timer = next(
        u for u in units if u.startswith("/etc/systemd/system/fafnir-forecasts.timer")
    )
    assert "After=postgresql.service fafnir-dq.service" in service
    directives = [line for line in service.splitlines() if not line.startswith("#")]
    assert "Wants=postgresql.service" in directives
    assert not [line for line in directives if line.startswith("Requires=")]
    assert "MemoryMax=2G" in service and "TimeoutStartSec=30min" in service
    assert f"ExecStart={REPO_ROOT}/scripts/forecast_update.sh" in service
    assert "/forecasts.log" in service
    # After fafnir-dq's latest start (23:00 + 300 s), with no jitter of its own.
    assert "OnCalendar=Mon..Fri 23:10 America/New_York" in timer
    assert "RandomizedDelaySec=0" in timer


def test_the_default_set_and_cron_include_the_forecast_step():
    text = INSTALL_TIMERS.read_text()
    assert "ALL_SHORT=(daily factors regime dq forecasts " in text
    cron = [
        line
        for line in (REPO_ROOT / "etc" / "crontab.example").read_text().splitlines()
        if "forecast_update.sh" in line and not line.lstrip().startswith("#")
    ]
    (entry,) = cron
    # Chained after the sweep with `;`, as systemd's After= without Requires=.
    between = entry[entry.index("run_dq_checks.sh") : entry.index("forecast_update")]
    assert ";" in between and "&&" not in between


def test_the_monitor_reports_each_problem_the_status_finds(tmp_path):
    out = (
        "Price load complete through : 2027-01-29\\n"
        "!! us_vol_v1@1's latest origin is 2027-01-27, 2 session(s) behind\\n"
    )
    run = subprocess.run(
        ["bash", str(MONITOR), "forecasts"],
        env=_env(tmp_path, STUB_STATUS_OUT=out),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 1
    assert "forecasts: us_vol_v1@1's latest origin is 2027-01-27" in run.stdout
    assert "forecast status --disk-warn-pct 85" in _calls(tmp_path)

    clean = "Price load complete through : 2027-01-29\\nProduction models : none\\n"
    run = subprocess.run(
        ["bash", str(MONITOR), "forecasts"],
        env=_env(tmp_path, STUB_STATUS_OUT=clean),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stdout


def test_the_nightly_report_collects_the_forecast_step():
    facts = (REPO_ROOT / "scripts" / "collect_facts.sh").read_text()
    assert 'section "FORECASTS"' in facts and "fafnir-forecasts" in facts
    report = (REPO_ROOT / "scripts" / "nightly_report.sh").read_text()
    assert "FORECASTS section and fafnir-forecasts'" in report
