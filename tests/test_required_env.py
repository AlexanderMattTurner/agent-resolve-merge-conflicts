"""Smoke tests: every new GitHub-glue script must exit non-zero (with a clear
message) when a required env var is unset. This catches the regression where
a workflow change silently drops an env var, leaving the script to misbehave
on an empty value."""

import subprocess
import sys
from pathlib import Path

import pytest

from tests._helpers import REPO_ROOT

SCRIPTS = REPO_ROOT / ".github" / "scripts"

# (script, required env vars, vars to scrub from inherited environment)
CASES = [
    # auto-approve-skipped-pr.sh requires PR and GH_REPO
    ("auto-approve-skipped-pr.sh", ["PR", "GH_REPO"]),
    # check-token-scope.sh requires TOKEN
    ("check-token-scope.sh", ["TOKEN"]),
    # check-existing-security-pr.sh requires GH_TOKEN and DEFAULT_BRANCH
    ("check-existing-security-pr.sh", ["GH_TOKEN", "DEFAULT_BRANCH"]),
    # list-dependabot-prs.sh requires GH_TOKEN
    ("list-dependabot-prs.sh", ["GH_TOKEN"]),
    # fetch-security-report.sh requires GH_TOKEN and REPO
    ("fetch-security-report.sh", ["GH_TOKEN", "REPO"]),
    # template-sync.sh requires GITHUB_OUTPUT
    ("template-sync.sh", ["GITHUB_OUTPUT"]),
    # template-sync-marker-gate.sh requires BASE_SHA, CONFLICT_FILES and GITHUB_TOKEN
    ("template-sync-marker-gate.sh", ["BASE_SHA", "CONFLICT_FILES", "GITHUB_TOKEN"]),
    # cancel-pr-runs.sh requires REPO, HEAD_REF, HEAD_SHA, GH_TOKEN
    ("cancel-pr-runs.sh", ["REPO", "HEAD_REF", "HEAD_SHA", "GH_TOKEN"]),
    # PR-review suite (claude-review.yaml's skipped-PR note and the gate)
    ("note-skipped-review.sh", ["PR", "GH_REPO"]),
    ("consume-review-gate-recheck.sh", ["GH_REPO", "PR"]),
    ("review-findings-merge-gate-batch.sh", ["GH_REPO", "GH_TOKEN", "MG_REF"]),
    # merge-delta reviewer + remerge-diff report suite
    (
        "prepare-merge-delta-input.sh",
        ["PR", "PR_INPUT_DIR", "GH_REPO", "RESOLVER_SCRIPTS"],
    ),
    (
        "post-merge-delta-review.sh",
        ["RESOLVER_DIR", "PR", "GH_REPO", "PR_INPUT_DIR", "RESOLVER_SCRIPTS"],
    ),
    ("precommit-range-base.sh", ["GITHUB_REPOSITORY", "GITHUB_BASE_REF", "GH_TOKEN"]),
    # merge-bot-arm.sh runs with the App's token, so a dropped var must fail loud
    ("merge-bot-arm.sh", ["GH_REPO", "PR_NUMBER", "BOT_LOGIN", "EVENT_ACTION"]),
]

# The resolver is rooted outside .github/scripts: the reusable workflow clones it
# from its own repository, so nothing copies it in beside the glue scripts above.
RESOLVER = REPO_ROOT / ".github" / "resolver"

RESOLVER_CASES = [
    # auto-resolve: the resolving job bundles, the landing job pushes, and the
    # self-review reads its prompts from the trusted base worktree
    ("auto-resolve/bundle.py", ["HEAD_REF", "BASE_REF", "PR", "BUNDLE_DIR"]),
    (
        "auto-resolve/land.sh",
        [
            "HEAD_REF",
            "BASE_REF",
            "PR",
            "GITHUB_TOKEN",
            "BUNDLE_DIR",
            "AUTO_RESOLVE_SELF_REVIEW",
        ],
    ),
    ("auto-resolve/self_review.py", ["BASE_WORKTREE"]),
    ("claude-conflict-resolve.sh", ["CLAUDE_CODE_OAUTH_TOKEN"]),
    ("remerge-diff-report.py", ["BASE_SHA", "HEAD_SHA"]),
    # the labeler ships with the resolver: it is what applies the label the
    # resolver triggers on, so a caller gets both from one clone
    ("label-merge-conflicts.sh", ["GH_TOKEN", "REPO"]),
]


def _assert_refuses_without_env(
    path: Path, script: str, required_vars: list[str], cwd: Path
) -> None:
    # Run with all required vars scrubbed so the script's `${VAR:?…}` guard (or,
    # for a Python script, its bare `os.environ[...]` lookup) fires.
    interpreter = [sys.executable] if script.endswith(".py") else ["bash"]
    env = {"PATH": "/usr/bin:/bin"}
    result = subprocess.run(
        [*interpreter, str(path)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0, (
        f"{script} should exit non-zero with no env vars set, got 0"
    )
    # The unset variable should appear in stderr (bash's `${VAR:?msg}` syntax
    # prints "VAR: msg" — at minimum one of the required names must be cited).
    err = result.stderr
    assert any(var in err for var in required_vars), (
        f"{script} stderr should mention one of {required_vars}: {err}"
    )


@pytest.mark.parametrize("script, required_vars", CASES, ids=[c[0] for c in CASES])
def test_script_exits_when_required_var_missing(
    tmp_path: Path, script: str, required_vars: list[str]
) -> None:
    _assert_refuses_without_env(SCRIPTS / script, script, required_vars, tmp_path)


@pytest.mark.parametrize(
    "script, required_vars", RESOLVER_CASES, ids=[c[0] for c in RESOLVER_CASES]
)
def test_resolver_script_exits_when_required_var_missing(
    tmp_path: Path, script: str, required_vars: list[str]
) -> None:
    _assert_refuses_without_env(RESOLVER / script, script, required_vars, tmp_path)
