"""SDK events produced by a reviewer reading the renderer's output."""


def read_events(root, *, filename="merge-delta.txt", failed=False, reply_id="read"):
    request = {
        "type": "tool_use",
        "name": "Read",
        "id": "read",
        "input": {"file_path": str(root / "pr-input" / filename)},
    }
    reply = {"type": "tool_result", "tool_use_id": reply_id, "is_error": failed}
    return [
        {"type": "assistant", "message": {"content": [request]}},
        {"type": "user", "message": {"content": [reply]}},
    ]
