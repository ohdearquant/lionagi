### Changed

- **The arguments of a tool call are checked once, when the tool is about to run.** They were checked up to three times. A call that leaves out a required argument is told `invalid arguments: a: Field required`, where it was told that the arguments must match the function schema. With `suppress_errors=False` it raises `ActionGovernanceDeniedError`, where it raised `ValueError`; so does a call whose arguments do not fit the tool's `request_options`.
- A call's request and its result are stored next to each other, as the call ends. With several calls at once, all requests could come before the first result.
- A tool makes the pydantic model of its arguments once. It was made twice when the tool was registered and again for each `Branch.run`.

### Removed

- `strict_func_call`, `required_fields` and `minimum_acceptable_fields` of `Tool`. A call with an argument the function does not take, or without one it needs, is always refused.
