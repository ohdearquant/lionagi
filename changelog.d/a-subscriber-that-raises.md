### Fixed

- A function on the bus that raises is logged as a warning with its traceback, the first time it does. It was only in `bus.errors`, so a
  handler with a mistake in it did nothing and nobody was told. What it raises still stops nothing.
