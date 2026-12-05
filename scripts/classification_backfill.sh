#!/usr/bin/env bash
# classification_backfill.sh -- run fafnir's EDGAR classification backfill
# (ADR 0028) in the background, out of the nightly's way.
#
# Usage (as an operator with sudo, from anywhere; doc/operations.md, "Industry
# classification"):
#   scripts/classification_backfill.sh start      launch it, or resume where it stopped
#   scripts/classification_backfill.sh stop       stop it cleanly; a later start resumes
#   scripts/classification_backfill.sh status     state, progress, rate, the last runs
#   scripts/classification_backfill.sh log [N]    the worker's last N log lines (40)
#   scripts/classification_backfill.sh --help     this text
#
# What runs: a transient systemd unit, fafnir-classification-backfill, as the
# fafnir user with the daily's environment file, log directory and hardening.
# Its worker runs `fafnir ingest classification --backfill` (watermark-driven,
# 1993Q1 up to the last complete quarter; the nightly covers the current one),
# then `--rebuild` once to build every security's intervals from all headers.
#
# Out of the nightly's way:
#   * Before each launch, the worker waits until fafnir-daily and fafnir-dq are
#     idle, neither has a queued job, neither timer fires within 30 minutes, and
#     that has held for three checks in a row (DQ starts a second after the daily).
#   * While the loader runs, the worker checks the same every 20 s. When the
#     nightly comes due, it interrupts the loader (SIGINT), waits out the
#     nightly, and resumes by itself afterwards.
#   * A daily started by hand is caught by the same check: the worker
#     interrupts the loader within 20 s and waits it out. The unit has no
#     Conflicts=fafnir-daily.service: systemd would stop the whole worker,
#     paused or not, every night at the daily's start, and nothing would
#     resume it (2026-12-05).
#
# Stopping is safe at any point. `stop` (and every interruption) sends SIGINT:
# the loader unwinds, its run is marked failed ("KeyboardInterrupt"), and every
# header batch already committed (200 a commit) stays. A stop during a build
# rolls that build back whole. Quarters finish into the watermark; a restart
# re-reads the current quarter's index and skips the headers already landed.
# Do NOT `kill -9` it: that leaves the run row at 'started'.
#
# EDGAR errors: a filing the SEC will not serve after the loader's retries ends the
# run with exit 75. A run that landed new headers is retried a minute later and
# resets the count; runs that landed nothing wait 10 minutes, and six in a row end
# the worker (`start` resumes).
#
# The unit runs a copy of this file, installed by `start` under the state
# directory: bash reads a script as it runs, so a deploy that rewrote the checkout's
# copy under a running worker could break it.
#
# Needs: sudo (systemd-run, systemctl, and reading fafnir's state and log);
# fafnir >= 3.18.1, which reads EDGAR's 403 for a missing file as absence.
#
# The CB_* environment variables below exist for test/scripts/
# test_classification_backfill.py, which runs the worker against stubs; an
# operator never sets them.

set -uo pipefail

UNIT=fafnir-classification-backfill
FAFNIR=${CB_FAFNIR:-/opt/fafnir/.venv/bin/fafnir}
PY=${CB_PY:-/opt/fafnir/.venv/bin/python}
STATE_DIR=${CB_STATE_DIR:-/var/lib/fafnir/classification-backfill}
LOG=${CB_LOG:-/var/log/fafnir/classification-backfill.log}
SYSTEMCTL=${CB_SYSTEMCTL:-systemctl}
SUDO=${CB_SUDO:-sudo}
POLL=${CB_POLL:-20}                  # seconds between checks
LEAD=${CB_LEAD:-1800}                # stand clear this long before a nightly timer
QUIET_CHECKS=${CB_QUIET_CHECKS:-3}   # consecutive clear checks before a launch
MAX_TEMPFAIL=${CB_MAX_TEMPFAIL:-6}   # exit-75 runs in a row that landed nothing
TEMPFAIL_WAIT=${CB_TEMPFAIL_WAIT:-600}   # wait after one of those
PROGRESS_WAIT=${CB_PROGRESS_WAIT:-60}    # wait after an exit-75 run that landed headers
MIN_VERSION=3.18.1
NIGHTLY_UNITS="fafnir-daily.service fafnir-dq.service"
NIGHTLY_TIMERS="fafnir-daily.timer fafnir-dq.timer"
FIRST_QUARTER=1993Q1
WORKER_COPY=$STATE_DIR/classification_backfill.sh
STATE=$STATE_DIR/state
HISTORY=$STATE_DIR/history.tsv

# Read by the worker (as fafnir, in the unit) and by `status` (through sudo):
# fafnir's own config and connection, so the DSN resolves as the CLI's does.
read -r -d '' DBPY <<'PYEOF'
from fafnir.config import get_config
from fafnir.db.connection import Database

def clean(v):
    return "" if v is None else str(v).replace("\n", " ").replace("|", "/")

with Database(get_config().dsn) as db:
    # cur_q: headers filed after the watermark (the quarter being worked on);
    # last_q: headers filed in the watermark's own quarter (the last one finished).
    row = db.fetchone("""
        WITH wm AS (
            SELECT (SELECT last_loaded_date FROM ops.load_watermark
                     WHERE source = 'edgar' AND endpoint = 'filing-headers'
                       AND security_id = 0) AS d
        )
        SELECT wm.d AS watermark,
               (SELECT count(*) FROM landing.edgar_filing_header) AS headers,
               (SELECT count(DISTINCT cik) FROM landing.edgar_filing_header) AS ciks,
               (SELECT count(*) FROM landing.edgar_filing_header
                 WHERE fetched_at > now() - interval '15 minutes') AS last15,
               (SELECT count(*) FROM landing.edgar_filing_header h
                 WHERE wm.d IS NULL OR h.filing_date > wm.d) AS cur_q,
               (SELECT count(*) FROM landing.edgar_filing_header h
                 WHERE h.filing_date >= date_trunc('quarter', wm.d)
                   AND h.filing_date <= wm.d) AS last_q
          FROM wm
    """)
    for k, v in row.items():
        print(f"{k}={clean(v)}")
    # Every column named: fetchall returns dicts, and two unnamed to_char()
    # columns share one key, which shifted every later field (fixed in 3.20.1).
    runs = db.fetchall("""
        SELECT ingestion_run_id AS id, params->>'mode' AS mode, status,
               to_char(started_at AT TIME ZONE 'UTC', 'MM-DD HH24:MI') AS started,
               to_char(finished_at AT TIME ZONE 'UTC', 'MM-DD HH24:MI') AS finished,
               rows_inserted AS landed, symbols_requested AS chosen,
               left(error_message, 100) AS err
          FROM ops.ingestion_run
         WHERE source = 'edgar' AND endpoint = 'filing-headers'
         ORDER BY ingestion_run_id DESC LIMIT 3
    """)
    for i, r in enumerate(runs, 1):
        print(f"run{i}=" + "|".join(clean(v) for v in r.values()))
PYEOF

# --------------------------------------------------------------------------- helpers

die() { echo "classification_backfill: $*" >&2; exit 1; }
utc() { date -u '+%F %T UTC'; }

quarter_of() {  # YYYY-MM-DD -> YYYYQn
    local y=${1:0:4} m=$((10#${1:5:2}))
    echo "${y}Q$(( (m - 1) / 3 + 1 ))"
}
next_quarter() {
    local y=${1%Q*} q=${1#*Q}
    if (( q == 4 )); then echo "$((y + 1))Q1"; else echo "${y}Q$((q + 1))"; fi
}
last_complete_quarter() {  # the loader's default --to
    local y m q
    y=$(date -u +%Y); m=$((10#$(date -u +%m))); q=$(( (m - 1) / 3 + 1 ))
    if (( q == 1 )); then echo "$((y - 1))Q4"; else echo "${y}Q$((q - 1))"; fi
}
qindex() { local y=${1%Q*} q=${1#*Q}; echo $(( (y - 1993) * 4 + q - 1 )); }

# Fills WM HEADERS CIKS LAST15 CURQ LASTQ RUN1..RUN3 from the database.
# $1 = how to run python.
read_db() {
    local out k v
    WM="" HEADERS="" CIKS="" LAST15="" CURQ="" LASTQ="" RUN1="" RUN2="" RUN3=""
    out=$("$@" -I -c "$DBPY" 2>&1) || { DB_ERROR=$(tail -n 1 <<<"$out"); return 1; }
    while IFS='=' read -r k v; do
        case $k in
            watermark) WM=$v ;; headers) HEADERS=$v ;; ciks) CIKS=$v ;;
            last15) LAST15=$v ;; cur_q) CURQ=$v ;; last_q) LASTQ=$v ;;
            run1) RUN1=$v ;; run2) RUN2=$v ;; run3) RUN3=$v ;;
        esac
    done <<<"$out"
}

# Prints why the nightly is (about to be) busy, and succeeds; fails when clear.
nightly_busy() {
    local u s t next epoch now job
    now=$(date +%s)
    for u in $NIGHTLY_UNITS; do
        s=$($SYSTEMCTL show -p ActiveState --value "$u" 2>/dev/null)
        case $s in
            active|activating|deactivating|reloading|refreshing)
                echo "$u is $s"; return 0 ;;
        esac
    done
    job=$($SYSTEMCTL list-jobs --no-legend --plain 2>/dev/null \
          | awk '$2 ~ /^fafnir-(daily|dq)\.service$/ {print $2; exit}')
    if [ -n "$job" ]; then echo "$job has a queued job"; return 0; fi
    for t in $NIGHTLY_TIMERS; do
        next=$($SYSTEMCTL show -p NextElapseUSecRealtime --value "$t" 2>/dev/null)
        [ -n "$next" ] && [ "$next" != "n/a" ] || continue
        epoch=$(date -d "$next" +%s 2>/dev/null) || continue
        if (( epoch - now < LEAD )); then
            echo "$t fires at $(date -u -d "@$epoch" '+%a %H:%M UTC')"; return 0
        fi
    done
    return 1
}

# --------------------------------------------------------------------------- worker
# Runs inside the unit, as fafnir. Never run by hand.

LAST_STATE=""
set_state() {  # phase detail
    local tmp=$STATE.tmp
    { echo "phase=$1"; echo "detail=$2"; echo "since=$(utc)"; echo "pid=$$"; } >"$tmp" \
        && mv -f "$tmp" "$STATE"
    if [ "$1 $2" != "$LAST_STATE" ]; then echo "$(utc) [$1] $2"; LAST_STATE="$1 $2"; fi
}
record_run() {  # mode rc note
    printf '%s\t%s\t%s\t%s\t%s\n' "$RUN_STARTED" "$(utc)" "$1" "$2" "$3" >>"$HISTORY"
}
nap() { sleep "$1" & wait $! 2>/dev/null; kill $! 2>/dev/null; return 0; }

wait_quiet() {
    local clear=0 why
    while (( clear < QUIET_CHECKS )); do
        (( STOP )) && return 1
        if why=$(nightly_busy); then
            clear=0; set_state paused "waiting for the nightly: $why"
        else
            clear=$((clear + 1))
            [ "${LAST_STATE%% *}" = paused ] && set_state waiting "nightly clear; confirming"
        fi
        (( clear < QUIET_CHECKS )) && nap "$POLL"
    done
    (( ! STOP ))
}

# Runs the loader with "$@", interrupting it if the nightly comes due.
# Sets RC, and PREEMPTED to the reason when it was interrupted for the nightly.
run_loader() {
    local why rc
    PREEMPTED=""
    RUN_STARTED=$(utc)
    "$FAFNIR" ingest classification "$@" --json >"$STATE_DIR/last-result.json" &
    CHILD=$!
    while kill -0 "$CHILD" 2>/dev/null; do
        nap "$POLL"
        (( STOP )) && break
        if why=$(nightly_busy); then
            PREEMPTED=$why
            set_state pausing "interrupting the loader: $why"
            kill -INT -- "-$CHILD" 2>/dev/null || kill -INT "$CHILD" 2>/dev/null
            break
        fi
    done
    # A trapped signal ends `wait` early; wait again until the loader is gone.
    while :; do
        wait "$CHILD" 2>/dev/null; rc=$?
        kill -0 "$CHILD" 2>/dev/null || break
    done
    RC=$rc
}

worker() {
    # Job control: without it bash starts background jobs with SIGINT ignored,
    # and the loader would never see the interrupt that lets it unwind cleanly.
    set -m
    STOP=0
    trap 'STOP=1' INT TERM HUP
    umask 027
    mkdir -p "$STATE_DIR"
    local target before before_headers tempfails=0 from gained
    echo "$(utc) worker started, pid $$, fafnir $("$FAFNIR" --version 2>/dev/null)"
    while (( ! STOP )); do
        wait_quiet || break
        if ! read_db "$PY"; then
            set_state failed "could not read the database: $DB_ERROR"; exit 1
        fi
        target=$(last_complete_quarter)
        before=$WM before_headers=${HEADERS:-0}

        if [ -n "$WM" ] && [[ ! "$(quarter_of "$WM")" < "$target" ]]; then
            set_state rebuilding "every quarter through $target landed; building intervals (--rebuild)"
            run_loader --rebuild
            record_run rebuild "$RC" "$PREEMPTED"
            (( STOP )) && break
            if (( RC == 0 )); then
                set_state done "backfill complete through $target; intervals rebuilt"
                exit 0
            fi
            [ -n "$PREEMPTED" ] && continue
            set_state failed "the rebuild exited $RC; see the log"; exit 1
        fi

        if [ -n "$WM" ]; then from=$(next_quarter "$(quarter_of "$WM")"); else from=$FIRST_QUARTER; fi
        set_state running "backfill $from .. $target"
        run_loader --backfill
        record_run backfill "$RC" "$PREEMPTED"
        (( STOP )) && break
        if (( RC == 0 )); then
            tempfails=0
            read_db "$PY" || { set_state failed "could not read the database: $DB_ERROR"; exit 1; }
            if [ "$WM" = "$before" ]; then
                set_state failed "the loader exited 0 but the watermark stayed at ${WM:-none}"; exit 1
            fi
            continue
        fi
        [ -n "$PREEMPTED" ] && continue
        if (( RC == 75 )); then
            # One filing that EDGAR would not serve after the loader's own retries
            # ends the run, often hours into a quarter. A run that landed headers
            # made progress: retry soon and reset the count. Only runs that landed
            # nothing count towards giving up (EDGAR really down, or one filing
            # that never answers).
            read_db "$PY" || { set_state failed "could not read the database: $DB_ERROR"; exit 1; }
            gained=$(( ${HEADERS:-0} - before_headers ))
            if (( gained > 0 )); then
                tempfails=0
                set_state waiting "a filing went unanswered (exit 75) after $gained new headers; retrying in $((PROGRESS_WAIT / 60)) min"
                nap "$PROGRESS_WAIT"
                continue
            fi
            tempfails=$((tempfails + 1))
            if (( tempfails >= MAX_TEMPFAIL )); then
                set_state failed "EDGAR unreachable $tempfails times in a row with no headers landed (exit 75)"; exit 1
            fi
            set_state waiting "EDGAR unreachable (exit 75), nothing landed; retry $tempfails/$MAX_TEMPFAIL in $((TEMPFAIL_WAIT / 60)) min"
            nap "$TEMPFAIL_WAIT"
            continue
        fi
        set_state failed "the loader exited $RC; see the log"
        exit 1
    done
    set_state stopped "stopped by SIGINT: the stop command, or systemd because fafnir-daily started"
    exit 0
}

# --------------------------------------------------------------------------- operator commands

unit_active() { $SYSTEMCTL is-active --quiet "$UNIT"; }
as_fafnir() { (cd / && $SUDO -u fafnir -H "$@"); }

cmd_start() {
    if unit_active; then echo "Already running."; echo; cmd_status; return 0; fi
    local ver
    ver=$(as_fafnir "$FAFNIR" --version 2>/dev/null) || die "cannot run $FAFNIR as fafnir"
    if [ "$(printf '%s\n%s\n' "$MIN_VERSION" "$ver" | sort -V | head -n 1)" != "$MIN_VERSION" ]; then
        die "fafnir $ver is older than $MIN_VERSION (EDGAR 403 handling); deploy first"
    fi
    if $SUDO test -f "$STATE" && $SUDO grep -qx 'phase=done' "$STATE"; then
        echo "The backfill is already complete:"; cmd_status; return 0
    fi
    $SUDO install -d -o fafnir -g fafnir -m 0750 "$STATE_DIR" || die "cannot create $STATE_DIR"
    $SUDO install -o fafnir -g fafnir -m 0750 "$0" "$WORKER_COPY" || die "cannot install the worker"
    $SUDO systemctl reset-failed "$UNIT" 2>/dev/null
    $SUDO systemd-run --quiet --unit="$UNIT" \
        --description="fafnir classification backfill (EDGAR filing headers)" \
        --uid=fafnir --gid=fafnir --working-directory=/opt/fafnir \
        -p EnvironmentFile=/etc/fafnir/fafnir.env \
        --setenv=FAFNIR_LOG_DIR=/var/log/fafnir \
        -p StandardOutput="append:$LOG" -p StandardError="append:$LOG" \
        -p KillSignal=SIGINT -p TimeoutStopSec=180 \
        -p Nice=10 -p MemoryMax=2G -p CollectMode=inactive-or-failed \
        -p NoNewPrivileges=yes -p ProtectSystem=full -p ProtectHome=read-only \
        -p PrivateTmp=yes \
        "$WORKER_COPY" _worker || die "systemd-run failed"
    sleep 3
    if ! unit_active; then
        echo "The unit stopped straight away. Last log lines:"; $SUDO tail -n 15 "$LOG"; exit 1
    fi
    echo "Started $UNIT. Follow it with:  $0 status   (or: sudo tail -f $LOG)"
    echo; cmd_status
}

cmd_stop() {
    if ! unit_active; then echo "Not running."; echo; cmd_status; return 0; fi
    echo "Stopping (SIGINT: the loader commits what it has and marks its run failed)..."
    $SUDO systemctl stop "$UNIT" || die "systemctl stop failed"
    echo "Stopped. 'start' resumes from the last finished quarter, skipping landed headers."
    echo; cmd_status
}

cmd_status() {
    local active since pid phase="" detail="" psince="" target total ndone=0 cur pct rate
    active=$($SYSTEMCTL show -p ActiveState --value "$UNIT" 2>/dev/null)
    target=$(last_complete_quarter)
    total=$(( $(qindex "$target") + 1 ))

    if $SUDO test -f "$STATE"; then
        while IFS='=' read -r k v; do
            case $k in phase) phase=$v ;; detail) detail=$v ;; since) psince=$v ;; esac
        done < <($SUDO cat "$STATE")
    fi

    echo "Classification backfill: EDGAR filing headers, $FIRST_QUARTER .. $target ($(utc))"
    if [ "$active" = active ] || [ "$active" = deactivating ]; then
        since=$($SYSTEMCTL show -p ActiveEnterTimestamp --value "$UNIT")
        pid=$($SYSTEMCTL show -p MainPID --value "$UNIT")
        echo "  Service    $active since $since (worker pid $pid)"
    else
        echo "  Service    not running"
    fi
    if [ -n "$phase" ]; then
        echo "  Worker     $phase: $detail (since $psince)"
        if [ "$active" != active ] && [[ $phase =~ ^(running|paused|pausing|waiting|rebuilding)$ ]]; then
            echo "             !! the unit is gone but the worker never recorded a stop:"
            echo "                it was killed (out of memory, kill -9, or a reboot). Start it again."
        fi
    else
        echo "  Worker     never started"
    fi

    if ! read_db as_fafnir "$PY"; then
        echo "  Database   unreadable: $DB_ERROR"; return 0
    fi
    if [ -n "$WM" ]; then
        ndone=$(( $(qindex "$(quarter_of "$WM")") + 1 ))
        (( ndone > total )) && ndone=$total
        cur="through $(quarter_of "$WM")"
        (( ndone < total )) && cur="$cur; working on $(next_quarter "$(quarter_of "$WM")")"
    else
        cur="none yet; working on $FIRST_QUARTER"
    fi
    if (( ndone < total )) && [ -n "$CURQ" ]; then
        cur="$cur ($(printf "%'d" "$CURQ") headers so far)"
    fi
    pct=$(( 100 * ndone / total ))
    echo "  Quarters   $ndone of $total complete ($pct%), $cur"
    rate=$(awk -v n="${LAST15:-0}" 'BEGIN { printf "%.1f", n / 900 }')
    printf "  Headers    %'d landed for %'d CIKs; %'d in the last 15 min (%s/s)\n" \
        "${HEADERS:-0}" "${CIKS:-0}" "${LAST15:-0}" "$rate"
    # A floor, not a forecast: every quarter left priced at the size of the last
    # one finished. EDGAR grew for years after 1993, so later quarters are larger.
    if (( ndone < total && ${LASTQ:-0} > 0 && ${LAST15:-0} > 0 )); then
        LC_NUMERIC=C awk -v q="$(quarter_of "$WM")" -v per="$LASTQ" -v cur="${CURQ:-0}" \
            -v left="$(( total - ndone ))" -v n="$LAST15" 'BEGIN {
            h = left * per - cur; if (h < 0) h = 0
            hrs = h / (n / 900) / 3600
            days = hrs >= 48 ? sprintf(" (~%.0f days)", hrs / 24) : ""
            printf "  Estimate   at least ~%.0f h%s of fetching left at this rate: %d quarters at\n", hrs, days, left
            printf "             %s'"'"'s %d headers each, and later quarters are larger; plus about\n", q, per
            printf "             2.5 h of nightly pause per weekday\n" }'
    fi

    local r id mode st started finished landed chosen err label="Runs"
    for r in "$RUN1" "$RUN2" "$RUN3"; do
        [ -n "$r" ] || continue
        IFS='|' read -r id mode st started finished landed chosen err <<<"$r"
        err=${err%: }; [ "$err" = KeyboardInterrupt ] && err="interrupted"
        if [ "$st" = started ]; then
            printf "  %-10s #%s %s %s since %s: %'d landed so far, %'d filings chosen\n" \
                "$label" "$id" "$mode" running "$started" "$landed" "$chosen"
        else
            printf "  %-10s #%s %s %s %s..%s: %'d landed%s\n" "$label" "$id" "$mode" "$st" \
                "$started" "${finished#* }" "$landed" "${err:+ ($err)}"
        fi
        label=""
    done
    if [ "$phase" != done ]; then
        echo "  Rebuild    pending: runs once, after the last quarter (~10 min)"
    fi
    local why
    if why=$(nightly_busy); then
        echo "  Nightly    busy or due: $why"
    else
        echo "  Nightly    clear; daily next at $($SYSTEMCTL show -p NextElapseUSecRealtime --value fafnir-daily.timer)"
    fi
    echo "  Log        sudo tail -f $LOG"
}

cmd_log() { $SUDO tail -n "${1:-40}" "$LOG"; }

usage() { sed -n '2,/^$/{s/^# \{0,1\}//;p}' "$0"; }

case ${1:-} in
    start)   cmd_start ;;
    stop)    cmd_stop ;;
    status)  cmd_status ;;
    log)     cmd_log "${2:-40}" ;;
    _worker) worker ;;
    -h|--help) usage ;;
    *) echo "usage: $(basename "$0") start | stop | status | log [N] | --help" >&2; exit 2 ;;
esac
