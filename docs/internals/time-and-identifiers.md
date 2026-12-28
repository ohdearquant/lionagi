# Time

`lionagi.ln.concurrency.current_time()` is the clock of the running event loop, in
seconds. The deadline of a `CancelScope` is a time of that clock.

`lionagi.testing.helpers.assert_eventually` measures its polling timeout with a
monotonic clock. Wall-clock adjustments do not change the timeout; its polling
uses asyncio.

`lionagi.ln.coerce_created_at` accepts datetime objects, numeric epoch seconds
and timestamp strings. Naive datetime objects and naive ISO strings are read
as UTC; an existing timezone offset is retained. A trailing `Z` or `z` and
fractional seconds are normalized before ISO parsing.
Fractions are padded or truncated to microseconds. Numeric strings take precedence
over ISO parsing: `"20250101"` means epoch seconds, not January 1, 2025.
Booleans are not timestamps and raise `ValueError`. Out-of-range numeric strings
also raise `ValueError`, including platforms that report `OverflowError` or `OSError`.
