#!/usr/bin/env bash
# forecast_update.sh -- the nightly forecast step (ADR 0043, VM-A12). The
# fafnir-forecasts unit runs it at 23:10 New York time, after fafnir-dq; the
# crontab chains it after the DQ sweep the same way.
#
# All of the deciding is `fafnir forecast nightly` (src/fafnir/forecast/nightly.py),
# where it is tested: the preflight (no forecast directory on the root filesystem),
# which origins to compute (after each production model's last designated origin,
# up to the latest session whose price load is complete), that the deployed norn
# computes the production version, then norn compute, the load, the checks and
# retention. This script only keeps two runs from overlapping, tells the step how
# tonight's DQ sweep ended, puts the night's summary in the log as one line, and
# passes the exit status on:
#
#   0  loaded; nothing to do; no production model yet
#   1-4  the step stopped: an alert. doc/operations.md, "A failed nightly forecast
#      run", says what each means and what to do.
#
# The forecast step never blocks the price load or the factor step: by the time it
# runs, both are done. A missed night is caught up by the next, which computes from
# the last designated origin, not from "today".
#
# Usage (systemd or cron, with the env file loaded): scripts/forecast_update.sh
set -uo pipefail          # NOT -e: the step's exit status is the result

LOG_DIR=$(fafnir config get log_dir) || {
    echo "!! cannot read [general] log_dir -- the forecast step did not start."
    exit 1
}
mkdir -p "${LOG_DIR}" || exit 1

# One step at a time. Under systemd the unit cannot overlap itself; a hand-run
# `forecast_update.sh` during the night's could, and two runs of one night would
# both compute it.
exec 9>"${LOG_DIR}/forecast_update.lock"
if ! flock -n 9; then
    echo "!! another forecast step holds ${LOG_DIR}/forecast_update.lock -- not starting a second."
    exit 1
fi

# How tonight's DQ sweep ended. A failed sweep does not stop the step: the inputs'
# flags are read as they stand, and the summary says so (ADR 0043, Consequences).
# Tonight's means the unit's last run ended within the last 12 hours; one that
# last ran yesterday, or no unit at all (cron), is not_run. FAFNIR_DQ_SWEEP
# overrides both.
dq_sweep="${FAFNIR_DQ_SWEEP:-}"
if [ -z "${dq_sweep}" ]; then
    dq_sweep="not_run"
    if command -v systemctl >/dev/null 2>&1; then
        result=$(systemctl show -p Result --value fafnir-dq.service 2>/dev/null || true)
        exited=$(systemctl show -p ExecMainExitTimestamp --value fafnir-dq.service 2>/dev/null || true)
        ended=$(date -d "${exited:-never}" +%s 2>/dev/null || echo 0)
        if [ -n "${exited}" ] && [ $(( $(date +%s) - ended )) -lt 43200 ]; then
            case "${result}" in
                success) dq_sweep="succeeded" ;;
                "")      dq_sweep="not_run" ;;
                *)       dq_sweep="failed" ;;
            esac
        fi
    fi
fi

HISTORY="${LOG_DIR}/forecast-nightly.jsonl"
before=0
[ -f "${HISTORY}" ] && before=$(wc -l < "${HISTORY}")

echo "==> forecast_update started $(date -u +%Y-%m-%dT%H:%M:%SZ) (dq sweep: ${dq_sweep})"
rc=0
fafnir forecast nightly --dq-sweep "${dq_sweep}" || rc=$?

# The night's summary on one line, for the journal and the log: only if tonight's
# run wrote one, never last night's line passed off as tonight's.
after=0
[ -f "${HISTORY}" ] && after=$(wc -l < "${HISTORY}")
if [ "${after}" -gt "${before}" ]; then
    echo "SUMMARY $(tail -n 1 "${HISTORY}")"
else
    echo "!! no summary was written tonight (${HISTORY})."
fi

if [ "${rc}" -eq 0 ]; then
    echo "==> forecast_update finished"
else
    echo "!! the forecast step stopped (exit ${rc}): see ${LOG_DIR}/forecast-nightly.json"
    echo "!! and doc/operations.md, \"A failed nightly forecast run\"."
fi
exit "${rc}"
