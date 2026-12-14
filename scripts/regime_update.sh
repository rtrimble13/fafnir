#!/usr/bin/env bash
# regime_update.sh -- the nightly regime step (ADR 0036 §4, EI-14). The
# fafnir-regime unit runs it after fafnir-daily and before fafnir-dq; the crontab
# chains it the same way.
#
# All of the deciding is `fafnir regime nightly` (src/fafnir/regime/nightly.py),
# where it is tested: whether [regime] model_file is set and is the published
# version fafnir loaded, which as-of dates to compute (each date the input
# composite's usable vintage changed after the model's last run, up to today),
# then fu regime compute and the load, one date at a time. This script only keeps
# two runs from overlapping, puts the night's summary in the log as one line, and
# passes the exit status on:
#
#   0  loaded; nothing to do (most nights: no composite gained a vintage); no
#      model file set yet
#   1-4  the step stopped: an alert. doc/operations.md, "The nightly regime step",
#      says what each means and what to do.
#
# The regime step never blocks the price or indicator load: by the time it runs,
# the night's load is in. A missed night is caught up by the next, which computes
# from the model's last run, not from "today".
#
# Usage (systemd or cron, with the env file loaded): scripts/regime_update.sh
set -uo pipefail          # NOT -e: the step's exit status is the result

LOG_DIR=$(fafnir config get log_dir) || {
    echo "!! cannot read [general] log_dir -- the regime step did not start."
    exit 1
}
mkdir -p "${LOG_DIR}" || exit 1

# One step at a time. Under systemd the unit cannot overlap itself; a hand-run
# `regime_update.sh` during the night's could, and two loads of one date would
# race for its row.
exec 9>"${LOG_DIR}/regime_update.lock"
if ! flock -n 9; then
    echo "!! another regime step holds ${LOG_DIR}/regime_update.lock -- not starting a second."
    exit 1
fi

HISTORY="${LOG_DIR}/regime-nightly.jsonl"
before=0
[ -f "${HISTORY}" ] && before=$(wc -l < "${HISTORY}")

echo "==> regime_update started $(date -u +%Y-%m-%dT%H:%M:%SZ)"
rc=0
fafnir regime nightly || rc=$?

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
    echo "==> regime_update finished"
else
    echo "!! the regime step stopped (exit ${rc}): see ${LOG_DIR}/regime-nightly.json"
    echo "!! and doc/operations.md, \"The nightly regime step\"."
fi
exit "${rc}"
