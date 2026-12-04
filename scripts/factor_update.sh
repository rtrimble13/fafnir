#!/usr/bin/env bash
# factor_update.sh -- the nightly factor step (ADR 0029 §3, M10). The fafnir-factors
# unit runs it after fafnir-daily and before fafnir-dq; the crontab chains it the
# same way.
#
# All of the deciding is `fafnir factor nightly` (src/fafnir/factor/nightly.py),
# where it is tested: which sessions to compute (after the production model's last
# promoted session, up to the latest session whose price load is complete), that
# the deployed fu computes the production version, then fu compute, the load and
# fu diagnose. This script only keeps two runs from overlapping, puts the night's
# summary in the log as one line, and passes the exit status on:
#
#   0  loaded; loaded with a diagnostic threshold breached (in the summary and the
#      morning email; the load is kept); nothing to do; no production model yet
#   1-4  the step stopped: an alert. doc/operations.md, "A failed nightly factor
#      run", says what each means and what to do.
#
# The factor step never blocks the price load: by the time it runs, the night's
# prices, actions and fundamentals are in. A missed night is caught up by the next,
# which computes from the last promoted session, not from "today".
#
# Usage (systemd or cron, with the env file loaded): scripts/factor_update.sh
set -uo pipefail          # NOT -e: the step's exit status is the result

LOG_DIR=$(fafnir config get log_dir) || {
    echo "!! cannot read [general] log_dir -- the factor step did not start."
    exit 1
}
mkdir -p "${LOG_DIR}" || exit 1

# One step at a time. Under systemd the unit cannot overlap itself; a hand-run
# `factor_update.sh` during the night's could, and two loads of one night would
# both compute it.
exec 9>"${LOG_DIR}/factor_update.lock"
if ! flock -n 9; then
    echo "!! another factor step holds ${LOG_DIR}/factor_update.lock -- not starting a second."
    exit 1
fi

HISTORY="${LOG_DIR}/factor-nightly.jsonl"
before=0
[ -f "${HISTORY}" ] && before=$(wc -l < "${HISTORY}")

echo "==> factor_update started $(date -u +%Y-%m-%dT%H:%M:%SZ)"
rc=0
fafnir factor nightly || rc=$?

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
    echo "==> factor_update finished"
else
    echo "!! the factor step stopped (exit ${rc}): see ${LOG_DIR}/factor-nightly.json"
    echo "!! and doc/operations.md, \"A failed nightly factor run\"."
fi
exit "${rc}"
