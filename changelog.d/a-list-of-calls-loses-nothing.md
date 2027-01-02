### Changed

- **`Execution.add_error` is gone.** `execution.error = error` does what it did: nothing ever gave an execution a second error, so the group of up to a hundred had no use. An `ExceptionGroup` is written with every group inside it, where the hundredth level was the last, and a `BaseExceptionGroup` is now written with its members too.

### Fixed

- **`lcall` raises an `InterruptedError` like any other error.** It gave back the results up to that item as if they were all, without the `output_` options.
- **`alcall` raises the cancellation of a call, as `asyncio.gather` does.** When a call was cancelled and `alcall` was not, it gave back a list of `CancelledError` objects, one also for each of the calls it had cancelled because of that. With `return_exceptions=True` the error stands in the place of its item, as before.
- **`alcall` waits for what a function returns to be awaited.** A plain function that returns a coroutine, such as `lambda item: fetch(item)`, gave a list of coroutines that nobody had awaited. `retry_timeout` and the tries hold for the whole call.
- **`AlcallParams(retry_default=None)` gives `None` for an item whose tries all failed,** as `alcall` does. It raised the error.
- **`extract_json` reads a fence that is followed by nothing but spaces at once.** A model that wrote an opening fence for JSON and then 4,000 spaces held the program for ten seconds, and the time grew with the cube of their number.
