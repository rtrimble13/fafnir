"""
`scripts/classification_backfill.sh`: the EDGAR classification backfill's worker
yields to the nightly, resumes after it, stops cleanly, and reports its state.

The worker runs for real under bash against stubs: a `fafnir` that lands one
quarter a second into a file standing in for the watermark (and unwinds on SIGINT
as the CLI does, printing "Aborted!"), a database reader, a `systemctl` whose
`fafnir-daily.service` is busy while a file exists, and a `sudo` that runs its
command as the caller. No systemd unit, database or network. One integration
test runs `status` against a real database, for the query the stub stands in for.
"""

from __future__ import annotations

import os
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "classification_backfill.sh"

# The loader. Lands quarters after the watermark up to 2026Q3, one a second.
# MOCK_BUSY_AFTER_FIRST: once the first quarter lands, the daily "starts" (once).
# MOCK_EARLY_RC: exit with this code before landing anything.
# MOCK_LAND_THEN_75: the first N calls land 100 headers each, then exit 75 (a
#   filing EDGAR would not serve, hours into a quarter).
# MOCK_RC: the exit code after landing everything.
FAFNIR = r"""#!/usr/bin/env python3
import os, sys, time
M = os.environ["MOCK"]
if "--version" in sys.argv:
    print("3.20.0"); sys.exit(0)
with open(f"{M}/calls", "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
open(f"{M}/loader.pid", "w").write(str(os.getpid()))
try:
    if "--rebuild" in sys.argv:
        time.sleep(1); print("{}"); sys.exit(0)
    n = int(os.environ.get("MOCK_LAND_THEN_75", "0"))
    if n and len(open(f"{M}/calls").read().splitlines()) <= n:
        h = f"{M}/headers"
        landed = int(open(h).read()) if os.path.exists(h) else 0
        open(h, "w").write(str(landed + 100))
        sys.exit(75)
    if os.environ.get("MOCK_EARLY_RC"):
        sys.exit(int(os.environ["MOCK_EARLY_RC"]))
    ends = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}
    first = True
    while True:
        wm = open(f"{M}/wm").read().strip()
        y, q = int(wm[:4]), (int(wm[5:7]) - 1) // 3 + 1
        y, q = (y + 1, 1) if q == 4 else (y, q + 1)
        if (y, q) > (2026, 3):
            break
        time.sleep(1)
        open(f"{M}/wm", "w").write(f"{y}-{ends[q]}")
        once = f"{M}/busy.once"
        if first and os.environ.get("MOCK_BUSY_AFTER_FIRST") and not os.path.exists(once):
            open(once, "w").close()  # one night
            open(f"{M}/busy", "w").close()
        first = False
    print("{}"); sys.exit(int(os.environ.get("MOCK_RC", "0")))
except KeyboardInterrupt:
    print("Aborted!", file=sys.stderr); sys.exit(1)
"""

DBREAD = """#!/bin/sh
echo "watermark=$(cat "$MOCK/wm")"
if [ -f "$MOCK/headers" ]; then echo "headers=$(cat "$MOCK/headers")"
else echo "headers=${MOCK_HEADERS:-0}"; fi
echo "ciks=12345"; echo "last15=6912"
[ -n "${MOCK_CURQ:-}" ] && echo "cur_q=$MOCK_CURQ"
[ -n "${MOCK_LASTQ:-}" ] && echo "last_q=$MOCK_LASTQ"
[ -n "${MOCK_RUN1:-}" ] && echo "run1=$MOCK_RUN1"
exit 0
"""

# The daily is busy while $MOCK/busy exists; after it has said so three times,
# the night is over and the file goes.
SYSTEMCTL = """#!/bin/sh
case "$*" in
  *is-active*fafnir-classification-backfill*) [ -e "$MOCK/unit" ] ;;
  *ActiveState*fafnir-classification-backfill*)
      if [ -e "$MOCK/unit" ]; then echo active; else echo inactive; fi ;;
  *ActiveEnterTimestamp*) echo "Fri 2026-12-04 16:00:02 UTC" ;;
  *MainPID*) echo 41234 ;;
  *ActiveState*fafnir-daily.service*)
      if [ -e "$MOCK/busy" ]; then
          echo x >> "$MOCK/busy.seen"; echo active
          [ "$(wc -l < "$MOCK/busy.seen")" -ge 3 ] && rm -f "$MOCK/busy"
      else echo inactive; fi ;;
  *ActiveState*) echo inactive ;;
  *list-jobs*) : ;;
  *NextElapseUSecRealtime*) echo "Mon 2099-01-05 03:30:00 UTC" ;;
  *) echo "unexpected systemctl $*" >&2; exit 1 ;;
esac
"""

# The worker runs to the last complete quarter. It asks the year and the month on
# their own: answer those as of 2026-12, the loader's 2026Q3 above, and pass every
# other question to the real date.
DATE = """#!/bin/sh
case "$*" in
  "-u +%Y") echo 2026 ;;
  "-u +%m") echo 12 ;;
  *) PATH="$REAL_PATH" exec date "$@" ;;
esac
"""

SUDO = """#!/bin/sh
[ "$1" = -u ] && shift 2
[ "$1" = -H ] && shift
exec "$@"
"""


@pytest.fixture
def env(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("fafnir", FAFNIR),
        ("py", DBREAD),
        ("systemctl", SYSTEMCTL),
        ("sudo", SUDO),
        ("date", DATE),
    ):
        p = bin_dir / name
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "state").mkdir()
    (tmp_path / "wm").write_text("2025-12-31\n")
    e = dict(os.environ)
    e.update(
        MOCK=str(tmp_path),
        REAL_PATH=e["PATH"],
        PATH=f"{bin_dir}{os.pathsep}{e['PATH']}",
        CB_FAFNIR=str(bin_dir / "fafnir"),
        CB_PY=str(bin_dir / "py"),
        CB_SYSTEMCTL=str(bin_dir / "systemctl"),
        CB_SUDO=str(bin_dir / "sudo"),
        CB_STATE_DIR=str(tmp_path / "state"),
        CB_LOG=str(tmp_path / "unit.log"),
        CB_POLL="0.3",
        CB_QUIET_CHECKS="2",
        CB_LEAD="600",
        CB_TEMPFAIL_WAIT="1",
        CB_MAX_TEMPFAIL="3",
        # printf's %'d groups thousands by locale (CI runs in C, without).
        LC_ALL="C",
    )
    return e


def _start(env, **extra):
    log = open(Path(env["MOCK"]) / "worker.log", "w")
    return subprocess.Popen(
        ["bash", str(SCRIPT), "_worker"],
        env={**env, **extra},
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )


def _state(env) -> dict:
    p = Path(env["CB_STATE_DIR"]) / "state"
    if not p.exists():
        return {}
    return dict(
        line.split("=", 1) for line in p.read_text().splitlines() if "=" in line
    )


def _until(cond, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


def _calls(env) -> list[str]:
    p = Path(env["MOCK"]) / "calls"
    return p.read_text().splitlines() if p.exists() else []


def _log(env) -> str:
    return (Path(env["MOCK"]) / "worker.log").read_text()


def _finish(proc, timeout=40):
    try:
        return proc.wait(timeout=timeout)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)


def _systemd_stop(env, proc):
    """What `systemctl stop` does with KillSignal=SIGINT: SIGINT to every process
    of the unit, the worker and the loader alike."""
    proc.send_signal(signal.SIGINT)
    pid = Path(env["MOCK"]) / "loader.pid"
    if pid.exists():
        try:
            os.kill(int(pid.read_text()), signal.SIGINT)
        except ProcessLookupError:
            pass


def test_help_and_unknown_commands(env):
    done = subprocess.run(
        ["bash", str(SCRIPT), "--help"], env=env, capture_output=True, text=True
    )
    assert done.returncode == 0
    assert done.stdout.startswith("classification_backfill.sh -- run fafnir's")
    assert "scripts/classification_backfill.sh stop" in done.stdout
    done = subprocess.run(
        ["bash", str(SCRIPT), "bogus"], env=env, capture_output=True, text=True
    )
    assert done.returncode == 2 and "usage:" in done.stderr


def test_it_yields_to_the_nightly_resumes_and_rebuilds(env):
    proc = _start(env, MOCK_BUSY_AFTER_FIRST="1")
    assert _finish(proc) == 0, _log(env)
    log = _log(env)
    # The loader was interrupted with SIGINT and unwound: job control is on, so a
    # background loader does not start with SIGINT ignored.
    assert "[pausing] interrupting the loader: fafnir-daily.service is active" in log
    assert "Aborted!" in log
    assert "[paused] waiting for the nightly" in log
    assert _calls(env) == [
        "ingest classification --backfill --json",
        "ingest classification --backfill --json",
        "ingest classification --rebuild --json",
    ]
    assert (Path(env["MOCK"]) / "wm").read_text().strip() == "2026-09-30"
    assert _state(env)["phase"] == "done"
    history = (Path(env["CB_STATE_DIR"]) / "history.tsv").read_text().splitlines()
    assert [h.split("\t")[2:4] for h in history] == [
        ["backfill", "1"],
        ["backfill", "0"],
        ["rebuild", "0"],
    ]
    assert history[0].split("\t")[4] == "fafnir-daily.service is active"


def test_a_stop_mid_run_lets_the_loader_unwind(env):
    proc = _start(env)
    assert _until(lambda: _state(env).get("phase") == "running" and _calls(env))
    time.sleep(1.3)  # a quarter lands
    _systemd_stop(env, proc)
    assert _finish(proc) == 0, _log(env)
    assert "Aborted!" in _log(env)
    assert _state(env)["phase"] == "stopped"
    assert (Path(env["MOCK"]) / "wm").read_text().strip() in (
        "2026-03-31",
        "2026-06-30",
    )
    assert len(_calls(env)) == 1


def test_a_stop_while_paused_launches_nothing(env):
    (Path(env["MOCK"]) / "busy").write_text("")
    # Keep the daily busy: the stub clears it after three looks, so look less.
    (Path(env["MOCK"]) / "busy.seen").write_text("")
    proc = _start(env, CB_POLL="5")
    assert _until(lambda: _state(env).get("phase") == "paused")
    _systemd_stop(env, proc)
    assert _finish(proc) == 0
    assert _state(env)["phase"] == "stopped" and _calls(env) == []


def test_edgar_unreachable_is_retried_then_given_up(env):
    proc = _start(env, MOCK_EARLY_RC="75")
    assert _finish(proc) == 1
    assert len(_calls(env)) == 3
    assert "nothing landed; retry 2/3" in _log(env)
    assert _state(env)["detail"] == (
        "EDGAR unreachable 3 times in a row with no headers landed (exit 75)"
    )


def test_exit_75_after_progress_is_retried_without_counting(env):
    # Four runs in a row each land headers and then meet a filing EDGAR will not
    # serve: more than the cap of three, yet none counts, and the fifth finishes.
    # (2026-12-04: six such runs in 1994 ended the first real backfill.)
    proc = _start(env, MOCK_LAND_THEN_75="4", CB_PROGRESS_WAIT="1")
    assert _finish(proc) == 0
    calls = _calls(env)
    assert [c.split()[2] for c in calls] == ["--backfill"] * 5 + ["--rebuild"]
    assert _log(env).count("after 100 new headers") == 4
    assert _state(env)["phase"] == "done"


def test_a_fault_stops_the_worker_at_once(env):
    proc = _start(env, MOCK_EARLY_RC="1")
    assert _finish(proc) == 1
    assert len(_calls(env)) == 1
    assert _state(env)["phase"] == "failed"


def test_a_clean_exit_that_moves_nothing_is_a_failure_not_a_loop(env):
    proc = _start(env, MOCK_EARLY_RC="0")
    assert _finish(proc) == 1
    assert len(_calls(env)) == 1
    assert "the watermark stayed at 2025-12-31" in _state(env)["detail"]


def _status(env, **extra):
    done = subprocess.run(
        ["bash", str(SCRIPT), "status"],
        env={**env, **extra},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_status_while_running(env):
    m = Path(env["MOCK"])
    (m / "unit").write_text("")
    (m / "wm").write_text("2001-06-30\n")
    (Path(env["CB_STATE_DIR"]) / "state").write_text(
        "phase=running\ndetail=backfill 2001Q3 .. 2026Q3\nsince=2026-12-04 16:04:11 UTC\npid=1\n"
    )
    out = _status(
        env,
        MOCK_HEADERS="183224",
        MOCK_CURQ="1200",
        MOCK_LASTQ="5000",
        MOCK_RUN1="1902|backfill|started|12-04 16:04||41200|47310|",
    )
    assert "Service    active since Fri 2026-12-04 16:00:02 UTC" in out
    assert "Worker     running: backfill 2001Q3 .. 2026Q3" in out
    assert "through 2001Q2; working on 2001Q3 (1200 headers so far)" in out
    assert "#1902 backfill running since 12-04 16:04" in out
    # 101 quarters left at 2001Q2's 5,000, less 1,200 landed, at 6,912/900 a second.
    assert (
        "Estimate   at least ~18 h of fetching left at this rate: 101 quarters" in out
    )
    assert "2001Q2's 5000 headers each" in out
    assert "Nightly    clear" in out


def test_status_reads_a_finished_run_field_by_field(env):
    (Path(env["MOCK"]) / "wm").write_text("1994-09-30\n")
    out = _status(
        env,
        MOCK_RUN1="1875|backfill|failed|12-04 18:22|12-04 18:37|1600|1807|"
        "TransientSourceError: x",
    )
    assert (
        "#1875 backfill failed 12-04 18:22..18:37: 1600 landed "
        "(TransientSourceError: x)"
    ) in out


def test_status_names_a_worker_that_was_killed(env):
    (Path(env["MOCK"]) / "wm").write_text("\n")
    (Path(env["CB_STATE_DIR"]) / "state").write_text(
        "phase=running\ndetail=backfill 1993Q1 .. 2026Q3\nsince=x\npid=1\n"
    )
    out = _status(env)
    assert "Service    not running" in out
    assert "the unit is gone but the worker never recorded a stop" in out
    assert "none yet; working on 1993Q1" in out


def test_status_before_the_first_start(env):
    (Path(env["MOCK"]) / "wm").write_text("\n")
    out = _status(env)
    assert "Worker     never started" in out
    assert "Quarters   0 of" in out


@pytest.mark.integration
def test_status_against_the_database(env, db):
    """The real query, through `status`: each run's fields land where they belong.
    (Before 3.20.1 two unnamed to_char() columns shared one key and the start time,
    landed count and chosen count each showed the next field's value.)"""
    import sys

    db.execute("""
        INSERT INTO ops.load_watermark (source, endpoint, security_id, last_loaded_date)
        VALUES ('edgar', 'filing-headers', 0, '1994-09-30')
        """)
    run_id = db.fetchval("""
        INSERT INTO ops.ingestion_run (source, endpoint, params, status,
                    started_at, finished_at, rows_inserted, symbols_requested,
                    error_message)
        VALUES ('edgar', 'filing-headers', '{"mode": "backfill"}', 'failed',
                '2026-12-04 18:22:14+00', '2026-12-04 18:37:58+00', 1600, 1807,
                'TransientSourceError: no answer after retries (HTTP 502)')
        RETURNING ingestion_run_id
        """)
    for cik, acc, filed in (
        ("0000000001", "0000000001-94-000001", "1994-08-01"),
        ("0000000002", "0000000002-94-000001", "1994-09-30"),
        ("0000000003", "0000000003-94-000001", "1994-10-03"),
        ("0000000001", "0000000001-94-000002", "1994-06-30"),
    ):
        db.execute(
            """
            INSERT INTO landing.edgar_filing_header
                   (cik, accession_no, form_type, filing_date, sic_code,
                    header_layout, ingestion_run_id)
            VALUES (%s, %s, '10-Q', %s, '1311', 'legacy', %s)
            """,
            (cik, acc, filed, run_id),
        )
    out = _status(
        env,
        CB_PY=sys.executable,
        FAFNIR_DSN=os.environ["FAFNIR_TEST_DSN"],
    )
    assert "Database" not in out, out
    assert "7 of 135 complete (5%), through 1994Q3; working on 1994Q4 (1 headers" in out
    assert "Headers    4 landed for 3 CIKs; 4 in the last 15 min" in out
    assert (
        f"#{run_id} backfill failed 12-04 18:22..18:37: 1600 landed "
        "(TransientSourceError: no answer after retries (HTTP 502))"
    ) in out
    assert "1994Q3's 2 headers each" in out
