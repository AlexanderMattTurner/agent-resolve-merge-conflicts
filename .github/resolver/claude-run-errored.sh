#!/usr/bin/env bash
# kcov-exclude: a GitHub Actions step body with a behavioral suite: the suite runs the real
#   script as `bash <script>` against stubbed CLIs on PATH, so the branches are asserted but
#   no run is ever traced.
# Decide whether a claude-code-action attempt failed hard enough to retry on the
# fallback credential. claude-code-action exits 0 even on an is_error run, so the
# step `outcome` cannot distinguish a dead/expired token from a real result — the
# execution log is the only signal. errored=true on a missing/empty log (a crash)
# OR is_error true. A caller setting REQUIRE_REVIEW also needs a structured verdict.
# checks/claude-execution.py gates the final attempt. This script fails the step
# only with no log while GitHub's allowance is empty.
#
# Also emits zero_cost=true when the run billed nothing (total_cost_usd == 0, or a
# missing/empty log where no inference ran): a PROVEN zero-billed failure the
# caller may retry for free on the SAME credential (the auto-resolver's same-token
# retry). A genuine run that tried and failed on the work itself carries a cost, so
# zero_cost=false there and the caller does not burn a paid retry. Callers that
# only need the retry decision read errored and ignore zero_cost.
#
# Two more flags say the next credential meets the same answer, so the ladder stops.
# Each is false unless the fan-out aggregate sets it. wall_clock_only: every errored
# shard died at the timeout. content_refusal: every errored shard was refused by a
# content classifier, which reads the prompt and not the credential.
#
# It also BILLS the log to METRICS.md's Claude-usage ledger. This decider follows every
# resolver rung, so billing here measures every Claude surface with no per-workflow wiring.
set -euo pipefail

# The composite runs this step before the next attempt can replace the log.
if [[ -n "${CLAUDE_RUNG:-}" ]]; then
  trace_args=()
  if [[ -n "${REVIEW_TRACE:-}" ]]; then
    trace_args+=(-a "$REVIEW_TRACE")
  fi
  if ! /usr/bin/python3 -I "$(dirname "${BASH_SOURCE[0]}")/trace-claude-attempt.py" 2>/dev/null |
    tee "${trace_args[@]}"; then
    echo "::warning::Could not trace the Claude attempt." >&2
  fi
fi

errored=true
zero_cost=true
wall_clock_only=false
content_refusal=false
if [[ -n "${EXECUTION_FILE:-}" && -s "$EXECUTION_FILE" ]]; then
  # Never fails the decision: a missing metric point costs less than a refused
  # merge resolution. Its stdout is discarded rather than kept — nothing below
  # reads the recorder's chatter, and a kept stdout beside `|| true` is what
  # makes a real failure look like an answer. Its stderr still reaches the log.
  /usr/bin/python3 "$(dirname "${BASH_SOURCE[0]}")/record-claude-usage.py" \
    "$EXECUTION_FILE" >/dev/null || true
  result_jq='if type == "array" then (map(select(.type == "result")) | last) else . end'
  if ! jq -e "${result_jq} | .is_error == true" "$EXECUTION_FILE" >/dev/null; then
    if [[ "${REQUIRE_REVIEW:-}" == "true" ]] &&
      ! jq -ef "$(dirname "${BASH_SOURCE[0]}")/merge-review.jq" "$EXECUTION_FILE" >/dev/null; then
      echo "::warning::The reviewer must read the delta and return a nonblank structured_output.review. This attempt failed." >&2
    else
      errored=false
    fi
  fi
  if ! jq -e "${result_jq} | .total_cost_usd == 0" "$EXECUTION_FILE" >/dev/null; then
    zero_cost=false
  fi
  if jq -e "${result_jq} | .wall_clock_only == true" "$EXECUTION_FILE" >/dev/null; then
    wall_clock_only=true
  fi
  if jq -e "${result_jq} | .content_refusal == true" "$EXECUTION_FILE" >/dev/null; then
    content_refusal=true
  fi
else
  # No log: a dead credential and a GitHub refusal both leave none. An empty GH_TOKEN
  # allowance refused the action's first call and refuses every other credential, so fail
  # with GitHub's error. A reset time a bucket reports is slept out; with none, a wait is a
  # guess that every later rung would repeat in a fresh process, so stop instead.
  probe_refusal=""
  probe_said=""
  probe_err_file=$(mktemp)
  # `-i` puts the status line and headers on stdout, where the reset time is. Stderr
  # stays out of that stream so its text cannot corrupt the header parse.
  if ! probe_out=$(gh api -i rate_limit 2>"$probe_err_file"); then
    probe_refusal="$probe_out"
    # One line for the `::error::` annotation: gh's own message, else the body after the headers.
    probe_said=$(tr -d '\r' <"$probe_err_file" | tr '\n' ' ')
    if [[ -z "${probe_said//[[:space:]]/}" ]]; then
      probe_said=$(tr -d '\r' <<<"$probe_out" | sed '1,/^$/d' | tr '\n' ' ')
    fi
  fi
  rm -f "$probe_err_file"
  # Helper lines: exhausted, seconds to wait (empty: stop), reason, reset readable.
  # allow-path-shadowed-interpreter: macOS's /usr/bin/python3 is 3.9, too old for the helper.
  if ! verdict=$(python3 "$(dirname "${BASH_SOURCE[0]}")/_gh_rate_limit.py" 0 "$probe_refusal"); then
    verdict="false"
  fi
  exhausted=$(sed -n 1p <<<"$verdict")
  wait_secs=$(sed -n 2p <<<"$verdict")
  why=$(sed -n 3p <<<"$verdict")
  reset_readable=$(sed -n 4p <<<"$verdict")
  if [[ "$exhausted" == "true" && "$reset_readable" == "true" && -n "$wait_secs" ]]; then
    echo "$why" >&2
    sleep "$wait_secs"
  elif [[ "$exhausted" == "true" ]]; then
    [[ "$reset_readable" == "true" ]] || why="No bucket reports when the allowance resets. GitHub said: ${probe_said}"
    echo "::error::GitHub refused this attempt before any model ran, and no Claude credential changes that, so the credential ladder stops. ${why}" >&2
    exit 1
  fi
fi
{
  echo "errored=${errored}"
  echo "zero_cost=${zero_cost}"
  echo "wall_clock_only=${wall_clock_only}"
  echo "content_refusal=${content_refusal}"
} >>"$GITHUB_OUTPUT"
