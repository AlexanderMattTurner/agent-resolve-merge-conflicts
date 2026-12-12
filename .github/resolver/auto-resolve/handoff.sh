#!/usr/bin/env bash
# kcov-exclude: a GitHub Actions step body that no test runs: it reads the runner's context
#   — GITHUB_*, a job-scoped GH_TOKEN, an actions/ working directory — or provisions the
#   runner itself, so it has no entry point off a runner.
# Auto-resolve merge conflicts — HANDOFF step. Runs when PREPARE found conflicted
# paths no later stage of this workflow can resolve, and comments + fails loud
# BEFORE any LLM cost is spent.
# Only paths without a textual merge or a generator reach this step.
set -euo pipefail

_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=.github/resolver/lib/pr-labels.bash
source "$_SCRIPT_DIR/../lib/pr-labels.bash"
# shellcheck source=.github/resolver/lib/step-output.bash
source "$_SCRIPT_DIR/../lib/step-output.bash"
# shellcheck source=.github/resolver/lib-ci-retry.sh
source "$_SCRIPT_DIR/../lib-ci-retry.sh"
# shellcheck source=.github/resolver/lib/pr-status-comment.bash
source "$_SCRIPT_DIR/../lib/pr-status-comment.bash"

: "${PR:?PR required}"
: "${BASE_REF:?BASE_REF required}"
: "${UNRESOLVABLE:?UNRESOLVABLE required}"
base_name="$(pr_status_comment_base_name)"

read -ra unmergeable <<<"$UNRESOLVABLE"
body="⚠️ **Cannot auto-resolve the merge conflict with \`${base_name}\`**"
body+=$'\n\nThese files cannot be merged textually (lockfile/binary):\n\n'
for f in "${unmergeable[@]}"; do
  body+="- \`${f}\`"$'\n'
done
body+=$'\nResolve by hand: merge `'"${base_name}"$'` locally and re-run the tool that owns each file (e.g. `pnpm install --lockfile-only` / `uv lock` after merging the manifests), then push the merge commit.\n\nAuto-resolve is now labelled `'"${PR_LABEL_AUTO_RESOLVE_BLOCKED}"$'` on this PR and will skip it. That verdict comes from this branch\'s own `.gitattributes`, which is the copy `git merge` read — a push that lets these paths merge textually retires it; otherwise retrying would only re-spend on the same refusal. Remove the label to re-enable it.'

# The verdict REPLACES this run's "working on it" comment, so the PR carries one
# auto-resolve comment that always states the current answer.
pr_status_comment_set "$PR" "$body"

apply_blocked_label "$PR" "$PR_LABEL_AUTO_RESOLVE_BLOCKED" Auto-resolve

# The verdict this run published, for outcome.py: this conflict is now a human's.
step_output "published=handoff"

echo "::error::unmergeable conflict(s) with ${BASE_REF}: ${unmergeable[*]} — no textual resolution exists and no resolve-generated rule owns these paths; a human must re-derive them and push the merge."
exit 1
