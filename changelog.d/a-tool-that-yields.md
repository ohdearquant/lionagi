### Fixed

- **A tool that yields runs.** A function with `yield` in it, async or not, gives its result as the list of what it yielded. Calling it only made a
  generator: nothing in its body ran, the call was recorded as done, and the model read `<generator object ...>`.
