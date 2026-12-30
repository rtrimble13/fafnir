#!/usr/bin/env bash
# Has a pull request already tested exactly the files on this commit?
#
#   .github/scripts/already_tested.sh WORKFLOW_FILE      e.g. ci.yml
#
# True when this commit merged a pull request, its files are the files of the pull
# request's last commit (main had nothing the branch lacked), and WORKFLOW_FILE
# passed there. The same tests on this commit would only repeat that run.
# Anything else, a question GitHub did not answer included, is false: run them.
#
# Writes tested=true|false to $GITHUB_OUTPUT. Needs GITHUB_REPOSITORY, GITHUB_SHA
# and GH_TOKEN, which must read contents, actions and pull requests.
set -uo pipefail

workflow="$1"
repo="repos/${GITHUB_REPOSITORY}"

answer() {
  echo "$2" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
  echo "tested=$1" | tee -a "${GITHUB_OUTPUT:-/dev/null}"
  exit 0
}
unanswered="GitHub did not answer, so the tests run."

pull="$(gh api "${repo}/commits/${GITHUB_SHA}/pulls" --jq \
  "[.[] | select(.merged_at != null and .merge_commit_sha == \"${GITHUB_SHA}\")][0] |
   select(. != null) | \"\(.number) \(.head.sha)\"")" || answer false "${unanswered}"
[[ -n "${pull}" ]] || answer false "No pull request merged as this commit, so the tests run."
read -r number head <<< "${pull}"

here="$(gh api "${repo}/git/commits/${GITHUB_SHA}" --jq .tree.sha)" || answer false "${unanswered}"
there="$(gh api "${repo}/git/commits/${head}" --jq .tree.sha)" || answer false "${unanswered}"
[[ -n "${here}" && "${here}" == "${there}" ]] ||
  answer false "main had moved on since #${number} was tested, so the tests run on the result."

passed="$(gh api --method GET "${repo}/actions/workflows/${workflow}/runs" \
  -f head_sha="${head}" -f event=pull_request -f status=success --jq .total_count)" ||
  answer false "${unanswered}"
[[ "${passed}" =~ ^[1-9][0-9]*$ ]] ||
  answer false "${workflow} had not passed on #${number}, so the tests run."

answer true "#${number} tested exactly these files, and ${workflow} passed there: not run again."
