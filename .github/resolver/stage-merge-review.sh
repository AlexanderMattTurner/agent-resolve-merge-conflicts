#!/usr/bin/env bash
# Only the workflow writes the artifact. On failure the publisher still needs
# the renderer's SHA list, so never leave partial output in the upload directory.
set -euo pipefail

if [[ "$HAD_DELTAS" == false ]]; then
  echo "has_review=false" >>"$GITHUB_OUTPUT"
  exit 0
fi

if [[ "$HAD_DELTAS" != true || "$REVIEW_OUTCOME" != success || ! -s "$EXECUTION_FILE" ]]; then
  echo "::error::No successful merge review execution. See the attempt diagnostics." >&2
  exit 1
fi

review=$(mktemp)
trap 'rm -f "$review"' EXIT
if ! jq -erf "$RESOLVER_DIR/merge-review.jq" "$EXECUTION_FILE" |
  node "$RESOLVER_SCRIPTS/sanitize-pr-input.mjs" >"$review" ||
  ! grep -q '[^[:space:]]' "$review"; then
  echo "::error::The merge reviewer returned no usable verdict after sanitization." >&2
  exit 1
fi
mv "$review" "$STAGE_DIR/merge-review.md"
echo "has_review=true" >>"$GITHUB_OUTPUT"
