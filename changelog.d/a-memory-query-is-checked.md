### Fixed

- `MemoryQuery` refuses a field it does not have and a negative `limit`. A misspelled field was left out, so the search gave items it should
  not have, and a limit of `-1` gave all but the last.
