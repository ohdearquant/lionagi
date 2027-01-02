### Changed

- A chunk of a `StreamResponse` in `lionagi.testing` has its text and nothing else: `{"type": "text", "content": "..."}`.
  A chunk of another type is refused. It was taken, and the model's reply came without it and without a word. A tool
  call is a `ToolCallResponse`, and an error an `ErrorResponse`.

### Removed

- The fields of `StreamChunkSpec` nothing read: `tool_name`, `tool_id`, `tool_input`, `tool_output`, `is_error`,
  `is_delta` and `metadata`.
- `RecordedCall.headers`, which was always empty, and `RecordedCall.when_index`, which was always `None`.
  `matched_by` says which condition an answer was given for.
