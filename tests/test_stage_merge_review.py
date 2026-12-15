"""Exercise the workflow's handoff from the SDK result to the review artifact."""

import json
import os
import subprocess

import pytest
import yaml

from tests._merge_review_events import read_events
from tests._helpers import REPO_ROOT

WORKFLOW = REPO_ROOT / ".github/workflows/merge-delta-review.yaml"
STEPS = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["review"]["steps"]
STAGE = next(step for step in STEPS if step.get("id") == "stage_review")


def stage(tmp_path, result, *, deltas="true", outcome="success"):
    execution = tmp_path / "execution.json"
    execution.write_text(json.dumps([*read_events(tmp_path), result]), encoding="utf-8")
    output = tmp_path / "outputs"
    # The node sanitizer has its own suite. Simulate a stripped invisible character.
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "sanitize-pr-input.mjs").write_text(
        'import fs from "node:fs"; process.stdout.write(fs.readFileSync(0,"utf8").replaceAll("\\u200b",""));',
        encoding="utf-8",
    )
    run = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", STAGE["run"]],
        env={
            **os.environ,
            "RESOLVER_SCRIPTS": str(scripts),
            "RESOLVER_DIR": str(REPO_ROOT / ".github/resolver"),
            "EXECUTION_FILE": str(execution),
            "HAD_DELTAS": deltas,
            "REVIEW_OUTCOME": outcome,
            "RUNNER_TEMP": str(tmp_path),
            "STAGE_DIR": str(tmp_path),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        check=False,
        text=True,
    )
    return run, output.read_text(encoding="utf-8") if output.exists() else ""


def successful(review):
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "structured_output": {"review": review},
    }


def test_stage_writes_the_sanitized_verdict_without_model_file_access(tmp_path):
    run, output = stage(tmp_path, successful("- abc123 file.py:4 lost a check.\u200b"))
    assert run.returncode == 0, run.stderr
    assert output.strip() == "has_review=true"
    review = tmp_path / "merge-review.md"
    assert (
        review.read_text(encoding="utf-8").strip() == "- abc123 file.py:4 lost a check."
    )


@pytest.mark.parametrize(
    "result,outcome",
    [
        ({"type": "result", "is_error": False, "result": "I am done"}, "success"),
        (successful(" \t\n"), "success"),
        (successful("\u200b"), "success"),
        (successful(True), "success"),
        (successful("old verdict"), "failure"),
        (dict(successful("old verdict"), is_error=True), "success"),
    ],
)
def test_no_verdict_fails_before_publish(tmp_path, result, outcome):
    run, output = stage(tmp_path, result, outcome=outcome)
    assert run.returncode != 0
    assert "has_review=true" not in output
    assert not (tmp_path / "merge-review.md").exists()


def test_no_deltas_needs_no_review(tmp_path):
    run, output = stage(tmp_path, {}, deltas="false", outcome="skipped")
    assert run.returncode == 0
    assert output.strip() == "has_review=false"
