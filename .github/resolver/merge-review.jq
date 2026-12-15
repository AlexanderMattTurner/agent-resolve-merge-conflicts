# A successful result can arrive without a single tool call. Match a Read
# of the rendered delta to its own successful reply in this execution.
def read_delta:
  ($ENV.RUNNER_TEMP + "/pr-input/merge-delta.txt") as $delta
  | [.[] | select(.type == "assistant") | .message.content[]?
     | select(.type == "tool_use" and .name == "Read" and .input.file_path == $delta)
     | .id | strings | select(length > 0)] as $calls
  | any(.[] | select(.type == "user") | .message.content[]?;
        .type == "tool_result" and (.is_error | not)
        and (.tool_use_id as $id | $calls | index($id) != null));

select(type == "array")
| if read_delta then . else error("No successful Read of the rendered merge delta") end
| map(select(.type == "result")) | last
| select(.subtype == "success" and .is_error == false)
| .structured_output.review
| strings
| select(test("[^[:space:]]"))
