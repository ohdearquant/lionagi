### Fixed

- **A tool that is cancelled while its caller is not has failed, and the program is told so.** It happens when a tool awaits a task that something else cancelled. `operate` had a `CancelledError` object among its `action_responses`, `act` gave such objects back for the other calls of the list too, and with `strategy="sequential"` it ended the program's own task. Now the call has a response whose output is an error that says it may have done its work, as `run` has it, the other calls go on, and `suppress_errors=False` raises a `RuntimeError`.
