# The SDK can log many events. Never reuse a previous answer after a failure.
if type == "array" then map(select(.type == "result")) | last else . end
| select(.type == "result" and .subtype == "success" and .is_error == false)
| .structured_output.review
| strings
| select(test("[^[:space:]]"))
