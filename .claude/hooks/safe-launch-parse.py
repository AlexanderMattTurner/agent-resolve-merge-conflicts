"""Extract tool_name and absolute target path from a PreToolUse payload.

Used by safe-launch.sh when the wrapped hook fails to parse, to decide
whether the in-flight tool call is a self-repair edit on a hook file.

Reads the PreToolUse JSON from stdin and prints two lines: tool_name,
then the absolute file path (or an empty line if none). safe-launch reads
those two lines by position, so a value holding a newline would shift the
field below it: a payload naming ".claude/hooks/x\\nBash" as the tool name,
or a Write targeting ".claude/hooks/x\\n/../../../target" as the path,
would each hand safe-launch a field its own payload never had. Such a
value, or one that is not a string, prints nothing. On any parse failure,
or if the parsed JSON is not an object, it also prints nothing, so
safe-launch falls through to the fail-safe "ask" default.
"""

import json
import os
import sys


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def main() -> None:
    if len(sys.argv) != 2:
        return
    project_dir = sys.argv[1]
    try:
        data = json.loads(sys.stdin.read())
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    name = _string(data.get("tool_name"))
    tool_input = data.get("tool_input")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    path = _string(tool_input.get("file_path") or tool_input.get("notebook_path"))
    # MultiEdit carries an array of edits; use the first entry's file_path.
    if not path and name == "MultiEdit":
        edits = tool_input.get("edits")
        if isinstance(edits, list) and edits and isinstance(edits[0], dict):
            first = edits[0].get("file_path")
            path = first if isinstance(first, str) else ""
    if path and not os.path.isabs(path):
        path = os.path.join(project_dir, path)
    # This refusal is what stops a newline-split path from passing safe-launch's
    # containment check on its first half.
    if any(c in name or c in path for c in ("\n", "\r")):
        return
    print(name)
    print(path)


if __name__ == "__main__":
    main()
