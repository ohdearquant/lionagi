### Added

- `li stats host` and the MCP read verb `stats.host` report the 1, 5 and 15 minute load
  averages and, on macOS, the kernel's memory pressure level (normal, warning or critical) of
  the machine they run on. Both are read in process, so the command starts no other process.
  A figure that cannot be read says why (`unsupported_platform`, `unreadable` or
  `unrecognized`) instead of reporting a value.
