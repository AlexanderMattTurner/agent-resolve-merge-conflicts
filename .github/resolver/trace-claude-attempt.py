"""Print one JSON record per Claude tool event without logging payloads or IDs."""

import json
import os
from pathlib import Path

TOOLS = {
    "Read",
    "Workflow",
    "Write",
    "Edit",
    "Bash",
    "Grep",
    "Glob",
    "Agent",
    "Task",
    "StructuredOutput",
    "ToolSearch",
    "TodoWrite",
    "WebFetch",
    "WebSearch",
}
KINDS = {
    "success",
    "error_during_execution",
    "error_max_turns",
    "error_max_budget_usd",
    "error_max_structured_output_retries",
    "authentication_failed",
    "billing_error",
    "rate_limit",
    "invalid_request",
    "server_error",
    "unknown",
    "overloaded_error",
    "api_error",
    "authentication_error",
    "rate_limit_error",
    "invalid_request_error",
    "permission_error",
}


def known(value: object, choices: set[str]) -> str:
    return value if isinstance(value, str) and value in choices else "other"


def read_target(payload: object) -> str:
    path = payload.get("file_path") if isinstance(payload, dict) else None
    name = Path(path).name if isinstance(path, str) else ""
    return {
        "merge-delta.txt": "merge-delta.txt",
        "claude-merge-delta-review.md": "reviewer_prompt",
    }.get(name, "other")


def review_state(output: object) -> str:
    review = output.get("review") if isinstance(output, dict) else None
    if not isinstance(review, str):
        return "missing"
    return "present" if review.strip() else "blank"


def count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 1_000_000 else None


def records(value: object) -> list[dict]:
    return (
        [item for item in value if isinstance(item, dict)]
        if isinstance(value, list)
        else []
    )


def trace(rung: int, path: Path) -> None:
    def emit(event: str, **fields: object) -> None:
        print(json.dumps({"rung": rung, "event": event, **fields}))

    if not path.is_file() or not path.stat().st_size:
        emit("missing_log")
        return
    try:
        document = json.loads(path.read_bytes())
    except (ValueError, RecursionError):
        emit("invalid_log")
        return

    # A result can arrive out of order. Keep the SDK identifiers local and
    # use the call sequence number throughout the public log.
    calls: dict[str, int] = {}
    tools: dict[int, str] = {}
    pending: set[int] = set()
    saw_result = False

    def outcome(event: str, block: dict) -> None:
        identifier = block.get("tool_use_id")
        number = calls.get(identifier) if isinstance(identifier, str) else None
        tool = tools[number] if number else known(block.get("tool_name"), TOOLS)
        emit(event, call=number, tool=tool)
        if number:
            pending.discard(number)

    for entry in records(document if isinstance(document, list) else [document]):
        role = entry.get("type")
        if role == "result":
            saw_result = True
            denials = records(entry.get("permission_denials"))
            names = entry.get("permission_denied_tools")
            if not denials and isinstance(names, list):
                denials = [{"tool_name": name} for name in names]
            for denial in denials:
                outcome("denial", denial)
            errors = entry.get("errors")
            status = count(entry.get("api_error_status"))
            error = entry.get("is_error")
            emit(
                "result",
                kind=known(entry.get("subtype"), KINDS),
                is_error=error if isinstance(error, bool) else None,
                turns=count(entry.get("num_turns")),
                structured_review=review_state(entry.get("structured_output")),
                denials=count(entry.get("permission_denials_count")) or len(denials),
                errors=len(errors) if isinstance(errors, list) else 0,
                api_status=status if status and 400 <= status < 600 else None,
            )
            continue
        if role in ("assistant", "error") and entry.get("error"):
            error = entry["error"]
            kind = error.get("type") if isinstance(error, dict) else error
            emit(
                "assistant_error" if role == "assistant" else "api_error",
                kind=known(kind, KINDS),
            )
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        for block in records(message.get("content")):
            if role == "assistant" and block.get("type") == "tool_use":
                number = len(tools) + 1
                identifier = block.get("id")
                if isinstance(identifier, str):
                    calls[identifier] = number
                tools[number] = known(block.get("name"), TOOLS)
                pending.add(number)
                fields = (
                    {"target": read_target(block.get("input"))}
                    if tools[number] == "Read"
                    else {}
                )
                emit("call", call=number, tool=tools[number], **fields)
            elif role == "user" and block.get("type") == "tool_result":
                outcome("error" if block.get("is_error") else "ok", block)
    for number in sorted(pending):
        emit("unanswered", call=number, tool=tools[number])
    if not saw_result:
        emit("missing_result")


if __name__ == "__main__":
    trace(int(os.environ["CLAUDE_RUNG"]), Path(os.environ.get("EXECUTION_FILE", "")))
