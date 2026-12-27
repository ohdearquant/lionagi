# Internals Reference — operations

Protocol contracts of `lionagi/operations/` that are too long for an inline comment. Source
pointers back to here read `# See docs/internals/providers.md#<anchor>`.

## Flow-stream driver task

**`operations/flow.py`**

`flow_stream()` needs a detached task for its driver coroutine so the generator can
yield events as they arrive. A task group cannot hold it: a generator must not yield
inside a task group's `async with`, because the consumer may close it early. The driver is
stopped through `driver_cancel_scope`.
