"""Behavior tests for .github/resolver/claude-run-errored.sh — the retry-decision
helper that decides whether a claude-code-action attempt failed hard enough to
retry on the next credential rung. It reads the execution log (the only signal,
since the action exits 0 even on is_error) and writes errored=true/false plus
zero_cost=true/false to GITHUB_OUTPUT; it fails the step only on no log plus an empty
GitHub allowance.

Drives the real script as a subprocess and asserts the GITHUB_OUTPUT values, with `gh`
and `sleep` stubbed on PATH.

# covers: .github/resolver/claude-run-errored.sh, .github/resolver/trace-claude-attempt.py
"""

import json
import os
import shlex
import subprocess
import time
from pathlib import Path

import pytest

from tests._gh_stub import refusal_body
from tests._merge_review_events import read_events
from tests._helpers import REPO_ROOT, write_exe

SCRIPT = REPO_ROOT / ".github" / "resolver" / "claude-run-errored.sh"


REFUSAL = "API rate limit exceeded for installation"


def stub_cli(
    tmp_path: Path,
    *,
    remaining: int | None = None,
    reset_in: int = 1800,
    refusal: str = "",
    reset_header: bool = False,
) -> None:
    """Stub `gh api rate_limit` (`remaining` requests, else a refusal) and a logging `sleep`."""
    core = {"limit": 5000, "remaining": remaining, "reset": int(time.time()) + reset_in}
    refused = refusal_body(refusal, reset_epoch=core["reset"] if reset_header else None)
    reply = (
        refused
        if refusal
        else "echo 'gh: authentication required' >&2; exit 1"
        if remaining is None
        else f"echo {shlex.quote(json.dumps({'resources': {'core': core}}))}"
    )
    write_exe(tmp_path / "bin" / "gh", f"#!/usr/bin/env bash\n{reply}\n")
    sleep_log = tmp_path / "sleeps"
    write_exe(
        tmp_path / "bin" / "sleep", f'#!/usr/bin/env bash\necho "$1" >>"{sleep_log}"\n'
    )


def sleeps(tmp_path: Path) -> list[str]:
    log = tmp_path / "sleeps"
    return log.read_text(encoding="utf-8").split() if log.exists() else []


def decide(tmp_path: Path, **env_overrides: str) -> subprocess.CompletedProcess[str]:
    """Run the real script with EXECUTION_FILE scrubbed, against `stub_cli`'s stubs."""
    if not (tmp_path / "bin" / "gh").exists():
        stub_cli(tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "EXECUTION_FILE"}
    env["GITHUB_OUTPUT"] = str(tmp_path / "github_output")
    env["PATH"] = f"{tmp_path / 'bin'}{os.pathsep}{env['PATH']}"
    env.update(env_overrides)
    return subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False
    )


def run_decider(tmp_path: Path, **env_overrides: str) -> dict[str, str]:
    """Run the decider; return the recorded outputs (errored, zero_cost)."""
    proc = decide(tmp_path, **env_overrides)
    assert proc.returncode == 0, proc.stderr
    lines = (tmp_path / "github_output").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line)


def write_log(tmp_path: Path, payload: object) -> Path:
    log = tmp_path / "execution.json"
    log.write_text(json.dumps(payload), encoding="utf-8")
    return log


def test_unset_execution_file_is_errored(tmp_path: Path) -> None:
    # No log ⇒ a crash that never reached the model: errored AND provably free.
    out = run_decider(tmp_path)
    assert out["errored"] == "true"
    assert out["zero_cost"] == "true"


def test_missing_file_is_errored(tmp_path: Path) -> None:
    out = run_decider(tmp_path, EXECUTION_FILE=str(tmp_path / "absent.json"))
    assert out["errored"] == "true"
    assert out["zero_cost"] == "true"


def test_empty_file_is_errored(tmp_path: Path) -> None:
    empty = tmp_path / "empty.json"
    empty.write_text("", encoding="utf-8")
    out = run_decider(tmp_path, EXECUTION_FILE=str(empty))
    assert out["errored"] == "true"
    assert out["zero_cost"] == "true"


def test_is_error_true_zero_cost_is_errored_and_free(tmp_path: Path) -> None:
    # is_error with no billed inference: retryable, and free to retry (same token).
    log = write_log(tmp_path, {"type": "result", "is_error": True, "total_cost_usd": 0})
    out = run_decider(tmp_path, EXECUTION_FILE=str(log))
    assert out["errored"] == "true"
    assert out["zero_cost"] == "true"


def test_is_error_true_with_cost_is_errored_not_free(tmp_path: Path) -> None:
    # A run that spent real money before erroring is retryable only on a DISTINCT
    # credential — zero_cost=false so the same-token free retry does not fire.
    log = write_log(
        tmp_path, {"type": "result", "is_error": True, "total_cost_usd": 0.2}
    )
    out = run_decider(tmp_path, EXECUTION_FILE=str(log))
    assert out["errored"] == "true"
    assert out["zero_cost"] == "false"


def test_is_error_false_is_not_errored(tmp_path: Path) -> None:
    log = write_log(
        tmp_path, {"type": "result", "is_error": False, "total_cost_usd": 0.1}
    )
    out = run_decider(tmp_path, EXECUTION_FILE=str(log))
    assert out["errored"] == "false"
    assert out["zero_cost"] == "false"


def test_array_form_last_result_wins(tmp_path: Path) -> None:
    log = write_log(
        tmp_path,
        [
            {"type": "system", "subtype": "init"},
            {"type": "result", "is_error": False, "total_cost_usd": 0.1},
        ],
    )
    out = run_decider(tmp_path, EXECUTION_FILE=str(log))
    assert out["errored"] == "false"
    assert out["zero_cost"] == "false"


def test_is_error_absent_is_not_errored(tmp_path: Path) -> None:
    # A result with no is_error field is not an error run, so no retry.
    log = write_log(tmp_path, {"type": "result", "total_cost_usd": 0.5})
    out = run_decider(tmp_path, EXECUTION_FILE=str(log))
    assert out["errored"] == "false"
    assert out["zero_cost"] == "false"


def test_a_log_means_github_is_never_asked_for_its_budget(tmp_path: Path) -> None:
    stub_cli(tmp_path, remaining=0)
    log = write_log(tmp_path, {"type": "result", "is_error": True, "total_cost_usd": 0})
    assert run_decider(tmp_path, EXECUTION_FILE=str(log))["errored"] == "true"
    assert sleeps(tmp_path) == []


@pytest.mark.parametrize(
    ("stub", "said"),
    [
        ({"remaining": 0}, "core rate limit is exhausted"),
        ({"refusal": f"gh: {REFUSAL}. (HTTP 403)"}, REFUSAL),
    ],
    ids=["reset 30 min away", "refused budget read, no reset known"],
)
def test_an_empty_github_allowance_stops_the_ladder_at_once(
    tmp_path: Path, stub: dict, said: str
) -> None:
    # A refused `GET /rate_limit` gives no reset time, and each rung's fresh process would
    # restart a guessed wait: stop without sleeping.
    stub_cli(tmp_path, **stub)
    proc = decide(tmp_path)
    assert proc.returncode == 1
    assert "::error::GitHub refused this attempt before any model ran" in proc.stderr
    assert said in proc.stderr
    assert not (tmp_path / "github_output").exists()
    assert sleeps(tmp_path) == []


def test_a_refusal_whose_headers_carry_the_reset_is_slept_out(tmp_path: Path) -> None:
    # The probe's `x-ratelimit-reset` header is the reset time; the wording names none.
    stub_cli(
        tmp_path, refusal=f"gh: {REFUSAL}. (HTTP 403)", reset_header=True, reset_in=30
    )
    assert run_decider(tmp_path)["errored"] == "true"
    (slept,) = sleeps(tmp_path)
    assert 25 <= int(slept) <= 40


def test_a_reset_inside_the_allowed_wait_is_slept_out(tmp_path: Path) -> None:
    stub_cli(tmp_path, remaining=0, reset_in=30)
    assert run_decider(tmp_path)["errored"] == "true"
    (slept,) = sleeps(tmp_path)
    assert 25 <= int(slept) <= 40


@pytest.mark.parametrize("remaining", [40, None], ids=["requests left", "unreadable"])
def test_a_github_allowance_that_is_not_empty_leaves_the_ladder_running(
    tmp_path: Path, remaining: int | None
) -> None:
    stub_cli(tmp_path, remaining=remaining)
    assert run_decider(tmp_path)["errored"] == "true"
    assert sleeps(tmp_path) == []


@pytest.mark.parametrize(
    "stderr_line", [f"gh: {REFUSAL}. (HTTP 403)", ""], ids=["gh stderr", "body only"]
)
def test_the_stop_annotation_is_one_line_naming_githubs_message(
    tmp_path: Path, stderr_line: str
) -> None:
    # `::error::` annotations end at the first newline, so the probe's status line,
    # headers and body must not reach it; the message must survive on that one line.
    body = json.dumps({"message": REFUSAL})
    stderr = f"echo {shlex.quote(stderr_line)} >&2; " if stderr_line else ""
    write_exe(
        tmp_path / "bin" / "gh",
        "#!/usr/bin/env bash\n"
        f"printf 'HTTP/2.0 403 Forbidden\\r\\nx-github-request-id: abc\\r\\n\\r\\n'; "
        f"echo {shlex.quote(body)}; {stderr}exit 1\n",
    )
    write_exe(tmp_path / "bin" / "sleep", "#!/usr/bin/env bash\n")
    proc = decide(tmp_path)
    assert proc.returncode == 1
    (annotation,) = [ln for ln in proc.stderr.splitlines() if "::error::" in ln]
    assert REFUSAL in annotation
    assert "x-github-request-id" not in proc.stderr
    assert "HTTP/2.0" not in proc.stderr


def test_attempt_trace_pairs_results_without_exposing_inputs(tmp_path: Path) -> None:
    private = "SECRET\n::error::secret"
    calls = [
        {"type": "tool_use", "id": private, "name": "Read", "input": private},
        {"type": "tool_use", "id": "b", "name": "Bash"},
        {"type": "tool_use", "id": "c", "name": private},
    ]
    replies = [
        {"type": "tool_result", "tool_use_id": "b", "is_error": True},
        {"type": "tool_result", "tool_use_id": private, "content": private},
    ]
    log = write_log(
        tmp_path,
        [
            {"type": "assistant", "message": {"content": calls, "error": private}},
            {"type": "user", "message": {"content": replies}},
            {
                "type": "assistant",
                "error": "rate_limit",
                "message": {"content": [{"type": "thinking", "thinking": private}]},
            },
            {
                "type": "result",
                "is_error": True,
                "subtype": "error_max_turns",
                "result": private,
                "errors": [private],
                "num_turns": 3,
                "permission_denials": [
                    {"tool_name": "Bash", "tool_use_id": "b", "tool_input": private}
                ],
            },
        ],
    )
    proc = decide(tmp_path, EXECUTION_FILE=str(log), CLAUDE_RUNG="2")
    assert proc.returncode == 0
    assert "SECRET" not in proc.stdout + proc.stderr
    events = [json.loads(line) for line in proc.stdout.splitlines()]
    assert events and all(event["rung"] == 2 for event in events)
    assert [(e["event"], e.get("call"), e.get("tool")) for e in events] == [
        ("call", 1, "Read"),
        ("call", 2, "Bash"),
        ("call", 3, "other"),
        ("error", 2, "Bash"),
        ("ok", 1, "Read"),
        ("assistant_error", None, None),
        ("denial", 2, "Bash"),
        ("result", None, None),
        ("unanswered", 3, "other"),
    ]
    assert events[5]["kind"] == "rate_limit"
    assert events[7]["kind"] == "error_max_turns"
    assert events[7]["turns"] == 3


@pytest.mark.parametrize(
    ("payload", "event"),
    [
        ("", "missing_log"),
        ("{broken", "invalid_log"),
        ("[]", "missing_result"),
        ('{"type":"result","subtype":"success","is_error":false}', "result"),
    ],
)
def test_every_attempt_reports_its_outcome(
    tmp_path: Path, payload: str, event: str
) -> None:
    log = tmp_path / "execution.json"
    log.write_text(payload, encoding="utf-8")
    proc = decide(tmp_path, EXECUTION_FILE=str(log), CLAUDE_RUNG="1")
    assert proc.returncode == 0
    trace = json.loads(proc.stdout)
    assert trace["event"] == event
    if event == "result":
        assert trace["kind"] == "success"
        assert trace["is_error"] is False


@pytest.mark.parametrize("review", [None, 1, {}, "", " \t\n"])
def test_only_review_callers_retry_a_missing_verdict(
    tmp_path: Path, review: object
) -> None:
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "structured_output": {"review": review},
    }
    log = write_log(tmp_path, [*read_events(tmp_path), result])
    assert run_decider(tmp_path, EXECUTION_FILE=str(log))["errored"] == "false"
    proc = decide(
        tmp_path,
        EXECUTION_FILE=str(log),
        REQUIRE_REVIEW="true",
        RUNNER_TEMP=str(tmp_path),
    )
    assert proc.returncode == 0
    assert "structured_output.review" in proc.stderr
    assert (
        "errored=true"
        in (tmp_path / "github_output").read_text(encoding="utf-8").splitlines()[-4:]
    )


def test_review_reads_the_last_result(tmp_path: Path) -> None:
    result = {"type": "result", "subtype": "success", "is_error": False}
    reviewed = {**result, "structured_output": {"review": "OK"}}
    for events, expected in [
        ([reviewed, result], "true"),
        ([result, reviewed], "false"),
    ]:
        log = write_log(tmp_path, [*read_events(tmp_path), *events])
        assert (
            run_decider(
                tmp_path,
                EXECUTION_FILE=str(log),
                REQUIRE_REVIEW="true",
                RUNNER_TEMP=str(tmp_path),
            )["errored"]
            == expected
        )


def test_trace_reports_action_denial_summary_without_raw_names(tmp_path: Path) -> None:
    result = {
        "type": "result",
        "is_error": True,
        "api_error_status": 429,
        "permission_denials_count": 3,
        "permission_denied_tools": ["Read", "SECRET"],
        "subtype": "SECRET",
        "num_turns": "SECRET",
    }
    log = write_log(tmp_path, result)
    proc = decide(tmp_path, EXECUTION_FILE=str(log), CLAUDE_RUNG="3")
    assert proc.returncode == 0
    assert "SECRET" not in proc.stdout + proc.stderr
    first, second, summary = map(json.loads, proc.stdout.splitlines())
    assert (first["tool"], second["tool"]) == ("Read", "other")
    assert summary["denials"] == 3
    assert summary["api_status"] == 429


@pytest.mark.parametrize(
    ("review", "state"), [(None, "missing"), (" \n", "blank"), ("SECRET", "present")]
)
def test_trace_identifies_review_reads_without_paths(
    tmp_path: Path, review, state: str
) -> None:
    calls = [
        {"type": "tool_use", "name": "Read", "input": {"file_path": f"/SECRET/{name}"}}
        for name in ("merge-delta.txt", "claude-merge-delta-review.md", "SECRET")
    ]
    calls.append({"type": "tool_use", "name": "Workflow"})
    log = write_log(
        tmp_path,
        [
            {"type": "assistant", "message": {"content": calls}},
            {"type": "result", "structured_output": {"review": review}},
        ],
    )
    proc = decide(tmp_path, EXECUTION_FILE=str(log), CLAUDE_RUNG="3")
    assert proc.returncode == 0
    assert "SECRET" not in proc.stdout + proc.stderr
    events = list(map(json.loads, proc.stdout.splitlines()))
    assert [e["target"] for e in events[:3]] == [
        "merge-delta.txt",
        "reviewer_prompt",
        "other",
    ]
    assert events[3]["tool"] == "Workflow"
    assert events[4]["structured_review"] == state


def test_retry_preserves_all_attempts_in_the_download(tmp_path: Path) -> None:
    trace = tmp_path / "attempts.jsonl"
    for rung in ("1", "2"):
        log = write_log(
            tmp_path, {"type": "result", "result": "SECRET", "is_error": rung == "1"}
        )
        run = decide(
            tmp_path, EXECUTION_FILE=str(log), CLAUDE_RUNG=rung, REVIEW_TRACE=str(trace)
        )
        assert run.returncode == 0
    content = trace.read_text(encoding="utf-8")
    assert "SECRET" not in content
    assert [
        (entry["rung"], entry["is_error"])
        for entry in map(json.loads, content.splitlines())
    ] == [(1, True), (2, False)]


def test_review_retries_without_a_successful_read_of_the_rendered_delta(tmp_path):
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "structured_output": {"review": "No suspicious changes."},
    }
    for events in [
        [],
        read_events(tmp_path, failed=True),
        read_events(tmp_path, filename="another.txt"),
        read_events(tmp_path, reply_id="unrelated"),
        read_events(tmp_path)[:1],
    ]:
        log = write_log(tmp_path, [*events, result])
        assert (
            run_decider(
                tmp_path,
                EXECUTION_FILE=str(log),
                REQUIRE_REVIEW="true",
                RUNNER_TEMP=str(tmp_path),
            )["errored"]
            == "true"
        )
