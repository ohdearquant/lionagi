# Running synchronous callables in worker threads

`lionagi.ln.concurrency.run_sync` runs a callable in a thread of the event loop's
default executor and returns its result. Positional arguments and ordinary keyword
arguments are passed to the callable. Exceptions propagate to the waiting caller.
Context variables are copied into the worker; changes to those variables in the
worker do not update the caller's context. Argument objects are not deep-copied.

```python
from pathlib import Path

from lionagi.ln.concurrency import CapacityLimiter, run_sync

text = await run_sync(Path("notes.txt").read_text, encoding="utf-8")
limiter = CapacityLimiter(4)
result = await run_sync(blocking_function, "input", limiter=limiter)
```

The default executor has `min(32, os.cpu_count() + 4)` threads, and a call beyond
that waits for one. `loop.set_default_executor` gives the loop another executor.

The keyword-only controls belong to the offload:

- `abandon_on_cancel=False` makes a cancelled caller wait for a callable that has
  started. Then the caller is cancelled, and what the callable returned or raised is
  dropped. A caller cancelled before the callable starts leaves at once, and the
  callable never runs.
- `abandon_on_cancel=True` lets a cancelled caller stop waiting. The callable has a
  thread of its own, which runs on, and its later result or exception is ignored.
  This option does not stop the function or undo its effects. `asyncio.run` returns
  without the thread, and Python waits for it before the program ends.
- `limiter` is a `lionagi.ln.concurrency.CapacityLimiter`, and the call holds one of
  its tokens while the caller waits. It is not a hard bound on the threads that run:
  an abandoned call gives its token back while its thread goes on.

`abandon_on_cancel` accepts only `bool` values. Other values raise `TypeError`
before a worker starts; they are not coerced through their truth value.

It makes no difference what cancels the caller: `Task.cancel()`, a `CancelScope` or
`asyncio.timeout`. A cancel scope of AnyIO repeats its cancellation until the caller
has left, so the event loop is busy with that until the callable ends.

## Callable keyword names

Direct `run_sync` calls reserve `abandon_on_cancel` and `limiter`. To supply
either name to the callable itself, prebind it with `functools.partial`:

```python
from functools import partial

bound = partial(
    blocking_function,
    limiter="a business argument",
    abandon_on_cancel="another business argument",
)
result = await run_sync(bound, "input")
```

Every other keyword is an argument of the callable.

Batch processing through `alcall` prebinds its target arguments before offloading. Their
callable keyword arguments therefore keep their existing meaning, including
names that match offload controls. Async targets continue to receive those
arguments directly. Set offload controls through a direct `run_sync` call
when that policy is needed; passing them as batch business
arguments does not change cancellation or thread admission.
